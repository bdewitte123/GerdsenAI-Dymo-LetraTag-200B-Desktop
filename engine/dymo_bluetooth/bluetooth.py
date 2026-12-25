import asyncio
from io import BytesIO
from pathlib import Path
from sys import stderr, platform
from PIL import Image, ImageChops
from bleak import BleakScanner, BleakClient
from bleak.exc import BleakError
from typing import Callable, List, Tuple, TYPE_CHECKING
from dymo_bluetooth.printer import Canvas, Result, command_print

if TYPE_CHECKING:
    from bleak.backends.device import BLEDevice
    from bleak.backends.scanner import AdvertisementData
    from bleak.backends.characteristic import BleakGATTCharacteristic


SERVICE_UUID = "be3dd650-{uuid}-42f1-99c1-f0f749dd0678".format(uuid = "2b3d")
PRINT_REQUEST_UUID = "be3dd651-{uuid}-42f1-99c1-f0f749dd0678".format(uuid = "2b3d")
PRINT_REPLY_UUID = "be3dd652-{uuid}-42f1-99c1-f0f749dd0678".format(uuid = "2b3d")

# Not used in the actual vendor app.
UNKNOWN_UUID = "be3dd653-{uuid}-42f1-99c1-f0f749dd0678".format(uuid = "2b3d")


def is_espressif(input_mac: str):
    """
    Returns True if given MAC address is from Espressif Inc.
    """
    mac_blocks = [
        "58:CF:79",
        "DC:54:75", # confirmed in #2
        "34:85:18", # confirmed in #4
    ]
    check_mac = int(input_mac.replace(":", ""), base = 16)
    for mac in mac_blocks:
        start_block = int(mac.replace(":", ""), base = 16) << 24
        end_block = start_block + (1 << 24) # Exclusive
        if (check_mac >= start_block) and (check_mac < end_block):
            return True
    return False


def is_letratag(device: "BLEDevice") -> bool:
    """
    Returns True if a device found by a scan for SERVICE_UUID is a LetraTag.
    """
    # On Linux the name is BlueZ's alias, which can be changed by the user and can
    # be missing from the first advertisement. The service UUID that the scan already
    # filters on is specific to this printer, so it is enough by itself.
    if platform == "linux":
        return True
    name = device.name or ""
    if not name.startswith("Letratag"):
        return False
    return platform == "darwin" or name.endswith(device.address.replace(":", ""))


async def bluez_connected_printers() -> List["BLEDevice"]:
    """
    Returns the printers that BlueZ is already connected to (always empty on other
    systems than Linux).

    BlueZ keeps a connection open when the program that made it crashes, and a
    connected printer doesn't advertise, so neither a scan nor connecting by address
    can find it until it drops the link by itself.
    """
    if platform != "linux":
        return []
    from bleak.backends.device import BLEDevice
    from dbus_fast import BusType, Message, MessageType, unpack_variants
    from dbus_fast.aio import MessageBus

    bus = MessageBus(bus_type = BusType.SYSTEM)
    try:
        await bus.connect()
        reply = await bus.call(Message(
            destination = "org.bluez",
            path = "/",
            interface = "org.freedesktop.DBus.ObjectManager",
            member = "GetManagedObjects"
        ))
    finally:
        bus.disconnect()
    if (reply is None) or (reply.message_type != MessageType.METHOD_RETURN):
        return []
    printers = []
    for path, interfaces in unpack_variants(reply.body[0]).items():
        props = interfaces.get("org.bluez.Device1", {})
        if props.get("Connected") and (SERVICE_UUID in props.get("UUIDs", [])):
            details = {"path": path, "props": props}
            printers.append(BLEDevice(props["Address"], props.get("Alias"), details))
    return printers


class Printer:
    def __init__(self, impl: "BLEDevice") -> None:
        self._impl = impl
        self._client = BleakClient(self._impl)

    @classmethod
    def from_address(cls, address: str) -> "Printer":
        """
        Constructs a Printer directly from a Bluetooth address (or, on macOS, a
        CoreBluetooth peripheral UUID) without a prior scan. Useful for reconnecting
        to a printer that was paired in a previous session.
        """
        self = cls.__new__(cls)
        self._impl = address
        self._client = BleakClient(address)
        return self

    @property
    def address(self) -> str:
        """The Bluetooth address (or CoreBluetooth UUID) of this printer."""
        impl = self._impl
        return impl if isinstance(impl, str) else impl.address

    @property
    def is_connected(self) -> bool:
        return self._client.is_connected

    async def connect(self):
        if self._client.is_connected:
            return
        await self._client.connect()
    
    async def disconnect(self):
        if not self._client.is_connected:
            return
        await self._client.disconnect()

    async def print(self, canvas: Canvas, on_progress = None):
        """
        Prints the given canvas. If `on_progress` is supplied, it is called as
        `on_progress(sent, total)` after each GATT write so callers can surface a
        progress bar (`sent` counts the header + every chunk).
        """
        if not self._client.is_connected:
            raise Exception("Printer is not connected!")
        print_request: "BleakGATTCharacteristic" = self._client.services.get_characteristic(PRINT_REQUEST_UUID) # type: ignore # noqa: E501
        print_reply: "BleakGATTCharacteristic" = self._client.services.get_characteristic(PRINT_REPLY_UUID) # type: ignore # noqa: E501
        future: asyncio.Future[Result] = asyncio.Future()
        should_discard: bool = False
        # Printer sends two messages, first is the PRINTING, and second one is the
        # printing result. So we discard the first message.
        async def reply_get(_, data: bytearray): # noqa: E501
            nonlocal should_discard
            result = Result.from_bytes(data)
            if (not should_discard) and (result.value in [0, 1]):
                should_discard = True
                return
            # This is the second reply, which holds the actual status code.
            if not future.done():
                future.set_result(result)
        await self._client.start_notify(print_reply, reply_get)
        try:
            chunks = list(command_print(canvas))
            total = len(chunks)
            for index, chunk in enumerate(chunks, start = 1):
                await self._client.write_gatt_char(print_request, chunk, True)
                if on_progress is not None:
                    on_progress(index, total)
            return await future
        finally:
            # Without this, printing again on the same connection fails on BlueZ, as
            # it allows only one subscription per client.
            try:
                await self._client.stop_notify(print_reply)
            except Exception: # The link is already gone, and the subscription with it.
                pass


async def scan_devices(
    match: Callable[["BLEDevice"], bool], timeout: float
) -> List[Tuple["BLEDevice", "AdvertisementData"]]:
    """
    Scans until at least one device that offers the printer's service matches, or the
    timeout has been reached. Returns the matching devices.
    """
    # BlueZ can end a discovery by itself, for example when the adapter resets. Nothing
    # tells us until we stop the scan, so if nothing was found by then, scan once more.
    for _ in range(2):
        scanner = BleakScanner(service_uuids = [SERVICE_UUID])
        ended_early = False
        waited = 0.0
        await scanner.start()
        try:
            while True:
                # TODO: In some cases, advetisement data may be non-null, containing
                # additional metadata about printer state but it is not implemented yet.
                seen = scanner.discovered_devices_and_advertisement_data.values()
                found = [(device, adv) for device, adv in seen if match(device)]
                if found or (waited >= timeout):
                    break
                await asyncio.sleep(0.5)
                waited += 0.5
        finally:
            try:
                await scanner.stop()
            except BleakError as exc:
                if "No discovery started" not in str(exc):
                    raise
                ended_early = True
        if found or (not ended_early):
            return found
    raise BleakError(
        "Bluetooth stopped searching before the printer was found. " +
        "Turn Bluetooth off and on again, then retry."
    )


async def discover_printers(max_timeout: int = 5, ensure_mac: bool = False) -> List[Printer]:
    """
    Searches for printers nearby and returns a list of Printer objects. If no printer
    has found in the initial search, waits for scanning until the max timeout has been 
    reached.
    """
    printers: List[Printer] = [Printer(x) for x in await bluez_connected_printers()]
    if printers:
        return printers

    def match(device: "BLEDevice") -> bool:
        if not is_letratag(device):
            return False
        if ensure_mac and (not is_espressif(device.address)):
            print(
                f"A possible printer is found, but its MAC {device.address} isn't whitelisted, " +
                "thus ignored. If it isn't right, either disable MAC checking or open a issue.",
                file = stderr
            )
            return False
        return True

    return [Printer(device) for device, _ in await scan_devices(match, max_timeout)]


def convert_image_to_canvas(
    image: Image.Image, 
    dither: bool = True,
    trim: bool = False
):
    """
    Converts an Pillow Image to a Canvas object.
    """
    output = image.convert("1", dither = \
        Image.Dither.FLOYDSTEINBERG if dither else Image.Dither.NONE
    )
    # If trim is enabled, discard trailing and leading blank lines.
    if trim:
        mask = Image.new("1", output.size, color = 255)
        diff = ImageChops.difference(output, mask)
        output = output.crop(diff.getbbox(alpha_only = False))
    # Convert image to pixel array.
    canvas = Canvas()
    # Shrink the image from the center if it exceeds the print height,
    # or max printable width.
    if (output.height > canvas.height):
        start_y = int(output.height / 2) - int(canvas.height / 2)
        output = output.crop(
            (0, start_y, output.width, start_y + canvas.height)
        )
    for w in range(output.width):
        for h in range(output.height):
            pixel = output.getpixel((w, h, ))
            canvas.set_pixel(w, h, not pixel)
    return canvas


def create_image(path: Path, dither: bool = True):
    """
    Converts an image file in given path to Canvas.
    """
    buffer = BytesIO()
    with path.open("rb") as op:
        buffer.write(op.read())
    buffer.seek(0)
    image = Image.open(buffer)
    return convert_image_to_canvas(image, dither)


def create_code_128(text: str):
    """
    Creates a Code 128 barcode and dumps to Canvas.
    """
    try:
        from barcode import Code128 # type: ignore
        from barcode.writer import ImageWriter # type: ignore
    except ModuleNotFoundError:
        raise Exception("This method requires 'python-barcode' to be installed.")
    imwrite = ImageWriter()
    imwrite.dpi = 200
    code = Code128(text, writer = imwrite)
    return convert_image_to_canvas(code.render(text = ""), dither = False, trim = True)
