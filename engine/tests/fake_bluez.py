"""
A stand-in for BlueZ with one virtual LetraTag 200B, for testing the engine on
Linux without a printer or a Bluetooth adapter.

It claims `org.bluez` on the bus named by DBUS_SYSTEM_BUS_ADDRESS (point that at a
private dbus-daemon, never the real system bus) and mimics the BlueZ behaviours the
engine has to cope with:

  - a connection outlives the process that opened it
  - a connected printer stops advertising, so a scan can't see it
  - discovery can end by itself, after which StopDiscovery fails
  - StartNotify fails with InProgress if the same client is already subscribed

Every state change and every decoded print job is written to stdout as a JSON line.
Run `python fake_bluez.py --help` for the options.
"""

import argparse
import asyncio
import json
import os

from dbus_fast import BusType, DBusError
from dbus_fast.aio import MessageBus
from dbus_fast.constants import PropertyAccess
from dbus_fast.service import ServiceInterface, dbus_property, method

UUID = "be3dd65{}-2b3d-42f1-99c1-f0f749dd0678"
MAC = "DC:54:75:AA:BB:CC"
ADAPTER_PATH = "/org/bluez/hci0"
DEVICE_PATH = f"{ADAPTER_PATH}/dev_{MAC.replace(':', '_')}"
SERVICE_PATH = f"{DEVICE_PATH}/service0028"
READ = PropertyAccess.READ


def log(**fields):
    print(json.dumps(fields), flush=True)


class Adapter(ServiceInterface):
    def __init__(self, world, powered):
        super().__init__("org.bluez.Adapter1")
        self.world, self.powered = world, powered

    @dbus_property(access=READ)
    def Address(self) -> "s":
        return "00:11:22:33:44:55"

    @dbus_property(access=READ)
    def Powered(self) -> "b":
        return self.powered

    @method()
    def SetDiscoveryFilter(self, properties: "a{sv}"):
        pass

    @method()
    async def StartDiscovery(self):
        self.world.start_discovery()

    @method()
    async def StopDiscovery(self):
        self.world.stop_discovery()
        if self.world.lost:
            raise DBusError("org.bluez.Error.Failed", "No discovery started")


class Device(ServiceInterface):
    def __init__(self, world, name):
        super().__init__("org.bluez.Device1")
        self.world, self.title = world, name
        self.connected = self.resolved = False
        self.rssi = -55

    @dbus_property(access=READ)
    def Address(self) -> "s":
        return MAC

    @dbus_property(access=READ)
    def Alias(self) -> "s":
        return self.title

    @dbus_property(access=READ)
    def Name(self) -> "s":
        return self.title

    @dbus_property(access=READ)
    def Adapter(self) -> "o":
        return ADAPTER_PATH

    @dbus_property(access=READ)
    def UUIDs(self) -> "as":
        return [UUID.format(0)]

    @dbus_property(access=READ)
    def RSSI(self) -> "n":
        return self.rssi

    @dbus_property(access=READ)
    def Paired(self) -> "b":
        return False

    @dbus_property(access=READ)
    def Connected(self) -> "b":
        return self.connected

    @dbus_property(access=READ)
    def ServicesResolved(self) -> "b":
        return self.resolved

    @method()
    async def Connect(self):
        await asyncio.sleep(0.05)
        self.world.set_connected(True)

    @method()
    async def Disconnect(self):
        self.world.set_connected(False)


class Service(ServiceInterface):
    def __init__(self):
        super().__init__("org.bluez.GattService1")

    @dbus_property(access=READ)
    def UUID(self) -> "s":
        return UUID.format(0)

    @dbus_property(access=READ)
    def Primary(self) -> "b":
        return True

    @dbus_property(access=READ)
    def Device(self) -> "o":
        return DEVICE_PATH


class Characteristic(ServiceInterface):
    def __init__(self, world, number, flags):
        super().__init__("org.bluez.GattCharacteristic1")
        self.world, self.number, self.flags = world, number, flags
        self.notifying = False
        self.value = b""

    @dbus_property(access=READ)
    def UUID(self) -> "s":
        return UUID.format(self.number)

    @dbus_property(access=READ)
    def Service(self) -> "o":
        return SERVICE_PATH

    @dbus_property(access=READ)
    def Flags(self) -> "as":
        return self.flags

    @dbus_property(access=READ)
    def MTU(self) -> "q":
        return 517

    @dbus_property(access=READ)
    def Value(self) -> "ay":
        return self.value

    @method()
    def WriteValue(self, value: "ay", options: "a{sv}"):
        self.world.received(bytes(value))

    @method()
    def StartNotify(self):
        if self.notifying:
            raise DBusError("org.bluez.Error.InProgress", "In Progress")
        self.notifying = True

    @method()
    def StopNotify(self):
        self.notifying = False


class World:
    def __init__(self, bus, options):
        self.bus = bus
        self.adapter = Adapter(self, not options.unpowered)
        self.device = Device(self, options.name)
        self.mute = options.mute
        self.lose = options.lose_discovery
        self.lost = False
        self.service = Service()
        self.write = Characteristic(self, 1, ["write"])
        self.reply = Characteristic(self, 2, ["notify"])
        self.known = False
        self.advertiser = None
        self.job = []

    # ----- advertising ----------------------------------------------------

    def start_discovery(self):
        self.stop_discovery()
        self.lost = self.lose is not None
        if self.lose == "early":
            self.lose = None  # only the first time
            return
        self.advertiser = asyncio.get_running_loop().create_task(self._advertise())

    def stop_discovery(self):
        if self.advertiser:
            self.advertiser.cancel()
            self.advertiser = None

    async def _advertise(self):
        while True:
            await asyncio.sleep(0.2)
            if self.device.connected:
                continue
            self.add_device()
            self.device.rssi = -54 if self.device.rssi == -55 else -55
            self.device.emit_properties_changed({"RSSI": self.device.rssi})

    def add_device(self):
        if not self.known:
            self.known = True
            self.bus.export(DEVICE_PATH, self.device)

    # ----- connection -----------------------------------------------------

    def set_connected(self, on):
        if self.device.connected == on:
            return
        self.add_device()
        gatt = [
            (SERVICE_PATH, self.service),
            (f"{SERVICE_PATH}/char0029", self.write),
            (f"{SERVICE_PATH}/char002b", self.reply),
        ]
        self.device.connected = self.device.resolved = on
        self.reply.notifying = False
        self.job = []
        if on:
            for path, interface in gatt:
                self.bus.export(path, interface)
        self.device.emit_properties_changed({"Connected": on, "ServicesResolved": on})
        if not on:
            for path, interface in reversed(gatt):
                self.bus.unexport(path, interface)
        log(event="connected" if on else "disconnected")

    # ----- printing -------------------------------------------------------

    def received(self, chunk):
        self.job.append(chunk)
        header = self.job[0]
        length = int.from_bytes(header[4:8], "little")
        body = b"".join(c[1:] for c in self.job[1:])
        if len(body) < length + 2:
            return
        self.job = []
        ok = (
            header[:4] == bytes([255, 240, 18, 52])
            and header[8] == sum(header[:8]) & 0xFF
            and body[length:] == bytes([18, 52])
        )
        at = body.index(b"\x1bD") + 4
        width = int.from_bytes(body[at:at + 4], "little")
        height = int.from_bytes(body[at + 4:at + 8], "little")
        raster = body[at + 8:at + 8 + width * height // 8]
        log(event="printed", valid=ok, width=width, height=height, raster=raster.hex())
        if not self.mute:
            asyncio.get_running_loop().create_task(self._send_status())

    async def _send_status(self):
        for code in (1, 0):  # "printing", then "success"
            await asyncio.sleep(0.05)
            if self.reply.notifying:
                self.reply.value = bytes([27, ord("R"), code])
                self.reply.emit_properties_changed({"Value": self.reply.value})


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--name", default="Letratag " + MAC.replace(":", ""))
    parser.add_argument("--connected", action="store_true", help="start with a leftover connection")
    parser.add_argument("--unpowered", action="store_true", help="Bluetooth switched off")
    parser.add_argument("--mute", action="store_true", help="never answer a print job")
    parser.add_argument(
        "--lose-discovery", choices=["early", "late"],
        help="early: the first discovery ends before finding anything; late: each ends after finding the printer",
    )
    options = parser.parse_args()
    if "DBUS_SYSTEM_BUS_ADDRESS" not in os.environ:
        parser.error("set DBUS_SYSTEM_BUS_ADDRESS to a private bus first")

    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    world = World(bus, options)
    bus.export(ADAPTER_PATH, world.adapter)
    if options.connected:
        world.set_connected(True)
    await bus.request_name("org.bluez")
    log(event="ready")
    await bus.wait_for_disconnect()


if __name__ == "__main__":
    asyncio.run(main())
