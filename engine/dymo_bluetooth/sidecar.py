"""
Long-running stdio JSON-RPC bridge around the dymo_bluetooth engine.

The desktop app (Tauri/Rust) spawns this process once and keeps it alive, so a
Bluetooth connection can persist across calls and the print loop can stream
progress. Communication is newline-delimited JSON, one object per line:

  Request:  {"id": <int>, "method": <str>, "params": {...}}
  Response: {"id": <int>, "result": {...}}  |  {"id": <int>, "error": {"message": <str>}}
  Event:    {"event": <str>, ...}            (no id; unsolicited, e.g. print progress)

stdout carries ONLY protocol JSON. Everything human-readable goes to stderr, so
the host can keep the two streams cleanly separated.

Methods
-------
  ping                                  -> {"ok": true, "version": <str>}
  scan    {timeout?, ensure_mac?}       -> {"printers": [{address, name, rssi}]}
  connect {address}                     -> {"connected": true, "address", "name"}
  disconnect                            -> {"connected": false}
  print   {png_base64, stretch?,        -> {"code": <0-7>, "name": <str>}
           address?}
      emits: {"event":"print_stage", "stage":"rasterizing"|"sending"}
             {"event":"print_progress", "sent", "total", "percent"}

The frontend is the single source of truth for pixels: it bakes text, padding and
invert into the 30px-tall PNG it sends here, so the sidecar only thresholds it to a
Canvas and applies the horizontal `stretch` before handing it to the print head.
That keeps the live preview byte-for-byte identical to what is printed.
"""

import asyncio
import base64
import json
import sys
import threading
import traceback
from io import BytesIO
from typing import Any, Dict, List, Optional

VERSION = "0.1.0"


def _log(*args: Any) -> None:
    """Diagnostics go to stderr only — stdout is reserved for protocol JSON."""
    print("[sidecar]", *args, file=sys.stderr, flush=True)


def _explain(exc: Exception) -> str:
    """Turns the Bluetooth setup problems people run into on Linux into plain words."""
    text = str(exc) or exc.__class__.__name__
    if sys.platform != "linux":
        return text
    if "No powered Bluetooth adapters" in text:
        return "Bluetooth is turned off. Turn it on and try again."
    if "No Bluetooth adapters" in text:
        return "No Bluetooth adapter found on this computer."
    dbus_error = getattr(exc, "dbus_error", "")
    if dbus_error == "org.freedesktop.DBus.Error.AccessDenied":
        return "This user isn't allowed to use Bluetooth. Adding it to the 'bluetooth' group may help."
    if (
        isinstance(exc, (FileNotFoundError, ConnectionRefusedError))  # no system D-Bus
        or dbus_error in (
            "org.freedesktop.DBus.Error.ServiceUnknown",
            "org.freedesktop.DBus.Error.NameHasNoOwner",
            "org.freedesktop.systemd1.NoSuchUnit",
        )
    ):
        return (
            "The Bluetooth service (BlueZ) isn't running. Install the 'bluez' package, then run: "
            "sudo systemctl enable --now bluetooth"
        )
    return text


class Sidecar:
    def __init__(self) -> None:
        # Lazily imported so an `import error` surfaces as a clean JSON error
        # rather than killing the process before the host can read it.
        self._printer = None
        self._devices: Dict[str, Any] = {}
        self._out_lock = threading.Lock()

    # ----- wire I/O -------------------------------------------------------

    def _write(self, obj: Dict[str, Any]) -> None:
        line = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
        with self._out_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def _event(self, event: str, **fields: Any) -> None:
        payload = {"event": event}
        payload.update(fields)
        self._write(payload)

    # ----- methods --------------------------------------------------------

    async def _scan(self, timeout: int, ensure_mac: bool) -> List[Dict[str, Any]]:
        from dymo_bluetooth.bluetooth import (
            bluez_connected_printers, is_espressif, is_letratag, scan_devices,
        )

        found: Dict[str, Dict[str, Any]] = {}
        for device in await bluez_connected_printers():
            self._devices[device.address] = device
            found[device.address] = {
                "address": device.address,
                "name": device.name or "DYMO LetraTag 200B",
                "rssi": None,
            }
        if found:
            return list(found.values())

        def match(device: Any) -> bool:
            if not is_letratag(device):
                return False
            if ensure_mac and sys.platform != "darwin":
                try:
                    return is_espressif(device.address)
                except Exception:  # noqa: BLE001
                    pass
            return True

        for device, adv in await scan_devices(match, timeout):
            self._devices[device.address] = device
            found[device.address] = {
                "address": device.address,
                "name": device.name or "DYMO LetraTag 200B",
                "rssi": getattr(adv, "rssi", None),
            }
        return list(found.values())

    async def _connect(self, address: str) -> Dict[str, Any]:
        from dymo_bluetooth.bluetooth import Printer, bluez_connected_printers, scan_devices

        if not address:
            raise ValueError("connect requires an 'address'")
        # Drop any prior connection first.
        if self._printer is not None:
            try:
                await self._printer.disconnect()
            except Exception as exc:  # noqa: BLE001
                _log("disconnect-before-connect failed:", exc)
        for device in await bluez_connected_printers():
            self._devices[device.address] = device
        device = self._devices.get(address)

        async def by_address() -> Any:
            # Bleak would do this search itself, but its version fails when BlueZ ends
            # the discovery early (see scan_devices).
            if sys.platform != "linux":
                return Printer.from_address(address)
            nearby = await scan_devices(lambda d: d.address.upper() == address.upper(), 10)
            if not nearby:
                raise RuntimeError("The printer wasn't found. Make sure it's on and nearby.")
            return Printer(nearby[0][0])

        try:
            printer = Printer(device) if device is not None else await by_address()
            await printer.connect()
        except Exception as exc:  # noqa: BLE001
            # A cached scan handle can go stale (WinRT especially); fall back to a
            # plain address connection before giving up.
            if device is None:
                raise
            _log(f"connect via cached device failed ({exc!r}); retrying by address")
            printer = await by_address()
            await printer.connect()
        self._printer = printer
        return {"connected": True, "address": printer.address, "name": "DYMO LetraTag 200B"}

    async def _disconnect(self) -> Dict[str, Any]:
        if self._printer is not None:
            try:
                await self._printer.disconnect()
            finally:
                self._printer = None
        return {"connected": False}

    async def _print(self, params: Dict[str, Any]) -> Dict[str, Any]:
        from PIL import Image
        from dymo_bluetooth.bluetooth import convert_image_to_canvas

        raw = params.get("png_base64") or ""
        if "," in raw[:64] and raw.lstrip().startswith("data:"):
            raw = raw.split(",", 1)[1]
        png = base64.b64decode(raw)
        stretch = int(params.get("stretch", 2) or 1)
        address = params.get("address") or (self._printer.address if self._printer is not None else None)

        self._event("print_stage", stage="rasterizing")
        image = Image.open(BytesIO(png))
        # The PNG is already 1-bit black/white (the frontend thresholded it), so no
        # dithering — black pixels become ink.
        canvas = convert_image_to_canvas(image, dither=False, trim=False)
        if stretch and stretch != 1:
            canvas = canvas.stretch(stretch)

        def on_progress(sent: int, total: int) -> None:
            self._event(
                "print_progress",
                sent=sent,
                total=total,
                percent=round(sent * 100 / total) if total else 100,
            )

        async def attempt() -> Dict[str, Any]:
            self._event("print_stage", stage="sending")
            result = await self._printer.print(canvas, on_progress=on_progress)
            return {"code": result.value, "name": result.name}

        # The LetraTag drops idle BLE links, so a connection from the Connect screen
        # may be dead by print time (WinRT then reports "Could not get GATT services:
        # Unreachable"). Try the current link; on ANY failure, reconnect fresh and
        # retry once — matching the engine's connect-then-print pattern.
        try:
            if self._printer is None or not self._printer.is_connected:
                if not address:
                    raise RuntimeError("Printer is not connected")
                await self._connect(address)
            return await attempt()
        except Exception as exc:  # noqa: BLE001
            _log(f"print failed ({exc!r}); reconnecting and retrying")
            if not address:
                raise
            await asyncio.sleep(0.4)
            await self._connect(address)
            return await attempt()

    async def _dispatch(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if method == "ping":
            return {"ok": True, "version": VERSION, "platform": sys.platform}
        if method == "scan":
            printers = await self._scan(
                int(params.get("timeout", 5)),
                bool(params.get("ensure_mac", False)),
            )
            return {"printers": printers}
        if method == "connect":
            return await self._connect(params.get("address", ""))
        if method == "disconnect":
            return await self._disconnect()
        if method == "print":
            return await self._print(params)
        raise ValueError(f"unknown method: {method!r}")

    async def _handle(self, line: str) -> None:
        try:
            msg = json.loads(line)
        except Exception as exc:  # noqa: BLE001
            self._write({"id": None, "error": {"message": f"invalid JSON: {exc}"}})
            return
        rid = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}
        try:
            result = await self._dispatch(method, params)
            self._write({"id": rid, "result": result})
        except Exception as exc:  # noqa: BLE001
            _log("error handling", method, "->", repr(exc))
            _log(traceback.format_exc())
            self._write({"id": rid, "error": {"message": _explain(exc)}})

    async def serve(self) -> None:
        loop = asyncio.get_running_loop()
        queue: "asyncio.Queue[Optional[str]]" = asyncio.Queue()
        closed = asyncio.Event()

        def reader() -> None:
            # Blocking stdin reads live on their own thread; lines are handed to the
            # asyncio loop. This is the portable way to read a pipe on Windows, where
            # loop.add_reader() is unavailable on the Proactor loop.
            try:
                for raw in sys.stdin:
                    loop.call_soon_threadsafe(queue.put_nowait, raw)
            finally:
                loop.call_soon_threadsafe(closed.set)
                loop.call_soon_threadsafe(queue.put_nowait, None)

        threading.Thread(target=reader, name="stdin-reader", daemon=True).start()
        self._event("ready", version=VERSION)
        _log(f"ready (v{VERSION}, {sys.platform})")

        while True:
            line = await queue.get()
            if line is None:
                break
            line = line.strip()
            if not line:
                continue
            # Don't let a printer that never answers keep this process (and, on Linux,
            # the Bluetooth connection) alive after the app has quit.
            handling = asyncio.ensure_future(self._handle(line))
            quitting = asyncio.ensure_future(closed.wait())
            await asyncio.wait({handling, quitting}, return_when=asyncio.FIRST_COMPLETED)
            quitting.cancel()
            if not handling.done():
                handling.cancel()
                await asyncio.wait({handling}, timeout=2)
        _log("stdin closed, exiting")
        try:
            await asyncio.wait_for(self._disconnect(), timeout=5)
        except Exception as exc:  # noqa: BLE001
            _log("disconnect on exit failed:", repr(exc))


def main() -> None:
    try:
        sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001
        pass
    try:
        asyncio.run(Sidecar().serve())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
