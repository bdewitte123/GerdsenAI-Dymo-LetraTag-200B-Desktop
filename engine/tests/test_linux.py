"""
End-to-end tests of the sidecar on Linux, against a virtual printer (fake_bluez.py)
on a private D-Bus. Needs `dbus-daemon` and the engine's Python dependencies.

  python -m unittest discover -s engine/tests -v

Set SIDECAR=/path/to/dymo-sidecar to test a frozen binary instead of the source.
"""

import base64
import json
import os
import select
import subprocess
import sys
import tempfile
import time
import unittest
from io import BytesIO
from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent
MAC = "DC:54:75:AA:BB:CC"

BUS_CONFIG = """<busconfig>
<listen>unix:tmpdir=/tmp</listen><auth>EXTERNAL</auth>
<policy context="default">
<allow send_destination="*" eavesdrop="true"/><allow eavesdrop="true"/><allow own="*"/>
</policy></busconfig>"""


class Lines:
    """A child process read line by line as JSON, with a deadline."""

    def __init__(self, args, env, **kwargs):
        self.proc = subprocess.Popen(args, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, **kwargs)
        self.buffer = b""

    def next(self, timeout=15):
        deadline = time.monotonic() + timeout
        while b"\n" not in self.buffer:
            ready, _, _ = select.select([self.proc.stdout], [], [], max(0, deadline - time.monotonic()))
            if not ready:
                raise TimeoutError("no output")
            data = os.read(self.proc.stdout.fileno(), 65536)
            if not data:
                raise EOFError("process ended")
            self.buffer += data
        line, self.buffer = self.buffer.split(b"\n", 1)
        return json.loads(line)

    def until(self, timeout=15, **match):
        while True:
            message = self.next(timeout)
            if all(message.get(k) == v for k, v in match.items()):
                return message

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self.proc.stdin.close()
        self.proc.stdout.close()


@unittest.skipUnless(sys.platform == "linux", "Linux only")
class LinuxTests(unittest.TestCase):
    def setUp(self):
        with tempfile.NamedTemporaryFile("w", suffix=".conf") as config:
            config.write(BUS_CONFIG)
            config.flush()
            self.bus = subprocess.Popen(
                ["dbus-daemon", f"--config-file={config.name}", "--nofork", "--print-address"],
                stdout=subprocess.PIPE,
            )
            address = self.bus.stdout.readline().decode().strip()
        self.addCleanup(self.bus.stdout.close)
        self.addCleanup(self.bus.wait)
        self.addCleanup(self.bus.kill)
        self.env = {**os.environ, "DBUS_SYSTEM_BUS_ADDRESS": address, "PYTHONPATH": str(HERE.parent)}
        self.ids = 0

    def printer(self, *options):
        fake = Lines([sys.executable, str(HERE / "fake_bluez.py"), *options], self.env)
        self.addCleanup(fake.close)
        fake.until(event="ready")
        return fake

    def sidecar(self):
        frozen = os.environ.get("SIDECAR")
        args = [frozen] if frozen else [sys.executable, "-m", "dymo_bluetooth.sidecar"]
        sidecar = Lines(args, self.env, stderr=None if os.environ.get("VERBOSE") else subprocess.DEVNULL)
        self.addCleanup(sidecar.close)
        sidecar.until(event="ready")
        return sidecar

    def send(self, sidecar, method, **params):
        self.ids += 1
        request = {"id": self.ids, "method": method, "params": params}
        sidecar.proc.stdin.write(json.dumps(request).encode() + b"\n")
        sidecar.proc.stdin.flush()
        return self.ids

    def call(self, sidecar, method, **params):
        reply = sidecar.until(timeout=30, id=self.send(sidecar, method, **params))
        self.assertNotIn("error", reply)
        return reply["result"]

    @staticmethod
    def label(width=40):
        image = Image.new("1", (width, 30), 1)
        for x in range(width):
            image.putpixel((x, x % 30), 0)
        out = BytesIO()
        image.save(out, "PNG")
        return base64.b64encode(out.getvalue()).decode()

    def test_scan_connect_print(self):
        printer, sidecar = self.printer(), self.sidecar()
        found = self.call(sidecar, "scan", timeout=3)["printers"]
        self.assertEqual([p["address"] for p in found], [MAC])
        self.assertTrue(self.call(sidecar, "connect", address=MAC)["connected"])
        # Wide enough for more than one 500-byte chunk.
        self.assertEqual(self.call(sidecar, "print", png_base64=self.label(300), stretch=2)["name"], "SUCCESS")
        job = printer.until(event="printed")
        self.assertTrue(job["valid"])
        self.assertEqual((job["width"], job["height"]), (600, 32))
        # One black pixel per source column, each doubled by the stretch.
        self.assertEqual(bin(int(job["raster"], 16)).count("1"), 600)

    def test_second_label_reuses_the_connection(self):
        printer, sidecar = self.printer(), self.sidecar()
        self.call(sidecar, "connect", address=MAC)
        printer.until(event="connected")
        for _ in range(2):
            self.call(sidecar, "print", png_base64=self.label())
            self.assertEqual(printer.next()["event"], "printed")

    def test_quitting_releases_the_printer(self):
        printer, sidecar = self.printer(), self.sidecar()
        self.call(sidecar, "connect", address=MAC)
        sidecar.proc.stdin.close()
        printer.until(event="disconnected", timeout=5)
        self.assertEqual(sidecar.proc.wait(10), 0)

    def test_quitting_while_waiting_for_the_printer(self):
        printer, sidecar = self.printer("--mute"), self.sidecar()
        self.send(sidecar, "print", png_base64=self.label(), address=MAC)
        printer.until(event="printed")
        sidecar.proc.stdin.close()
        printer.until(event="disconnected", timeout=5)
        self.assertEqual(sidecar.proc.wait(10), 0)

    def test_leftover_connection_is_found_by_scan(self):
        self.printer("--connected")
        sidecar = self.sidecar()
        found = self.call(sidecar, "scan", timeout=2)["printers"]
        self.assertEqual([p["address"] for p in found], [MAC])
        self.call(sidecar, "connect", address=MAC)
        self.assertEqual(self.call(sidecar, "print", png_base64=self.label())["name"], "SUCCESS")

    def test_leftover_connection_is_reused_by_address(self):
        self.printer("--connected")
        self.assertTrue(self.call(self.sidecar(), "connect", address=MAC)["connected"])

    def test_discovery_that_ends_by_itself(self):
        for when in ("early", "late"):
            with self.subTest(when):
                fake, sidecar = self.printer("--lose-discovery", when), self.sidecar()
                found = self.call(sidecar, "scan", timeout=1)["printers"]
                self.assertEqual([p["address"] for p in found], [MAC])
                self.call(sidecar, "connect", address=MAC)
                self.assertEqual(self.call(sidecar, "print", png_base64=self.label())["name"], "SUCCESS")
                fake.close()

    def test_discovery_that_ends_while_connecting_by_address(self):
        for when in ("early", "late"):
            with self.subTest(when):
                fake, sidecar = self.printer("--lose-discovery", when), self.sidecar()
                self.assertTrue(self.call(sidecar, "connect", address=MAC)["connected"])
                fake.close()

    def test_renamed_printer_is_still_found(self):
        self.printer("--name", "Workshop labels")
        found = self.call(self.sidecar(), "scan", timeout=2)["printers"]
        self.assertEqual([p["name"] for p in found], ["Workshop labels"])

    def test_bluetooth_problems_are_explained(self):
        for options, text in ((["--unpowered"], "Bluetooth is turned off"), (None, "Bluetooth service")):
            with self.subTest(text):
                fake = self.printer(*options) if options else None
                sidecar = self.sidecar()
                reply = sidecar.until(id=self.send(sidecar, "scan", timeout=1))
                self.assertIn(text, reply["error"]["message"])
                if fake:
                    fake.close()


if __name__ == "__main__":
    unittest.main()
