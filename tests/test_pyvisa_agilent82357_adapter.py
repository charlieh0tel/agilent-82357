"""The adapters' USB side and protocol (pyvisa_agilent82357.adapter), on the
fake adapter: the link by itself, and through the backend's resources."""

import errno
import fcntl
import logging
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from weakref import WeakValueDictionary

import pytest
import pyvisa
import usb.core
from pyvisa.constants import StatusCode
from pyvisa.highlevel import VisaLibraryBase
from pyvisa.resources import GPIBInstrument

from pyvisa_agilent82357 import adapter as adapter_module
from pyvisa_agilent82357 import highlevel
from pyvisa_agilent82357.adapter import (
    BULK_IN,
    DEFAULT_ADDRESS,
    ENDED_BY_ABORT,
    ENDED_BY_COUNT,
    ENDED_BY_EOI,
    FULL_SPEED_PACKET,
    MODEL_A,
    MODEL_B,
    MODELS,
    MS_PER_S,
    PLACEHOLDER_SERIAL,
    READ_CHUNK,
    REPLY_BLOCK,
    AdapterError,
    Deadline,
    FirmwareNotFound,
    FoundAdapter,
    HexRecord,
    LibusbBus,
    Link,
    Model,
    State,
    find_adapters,
    firmware_path,
    parse_intel_hex,
    ready_adapters,
)
from pyvisa_agilent82357.highlevel import BOARDS_VARIABLE, Agilent82357Library
from pyvisa_agilent82357.testing import (
    ABORT,
    AUXILIARY,
    FIRST_ADDRESS,
    FIRST_PORT,
    FIRST_SERIAL,
    HARDWARE,
    HARDWARE_AT_RESET,
    LISTEN,
    REQUESTING_SERVICE,
    SERIAL_POLL_DISABLE,
    SERIAL_POLL_ENABLE,
    STANDBY,
    STATUS,
    TAKE_CONTROL,
    TALK,
    UNLISTEN,
    UNTALK,
    USB_BUS,
    WRITE_END_WAIT_MS,
    WRITE_ENDED,
    WRITE_REGISTERS,
    FakeAdapter,
    FakeBus,
    FakeInstrument,
)

# The instrument's primary address, and its resource.
ADDRESS = 11
RESOURCE = f"GPIB0::{ADDRESS}::INSTR"
# Where the package's own firmware files are.
BUNDLED = Path(adapter_module.__file__).parent / "firmware"
# A timeout for the link's transfers, ms.
TIMEOUT_S = 2.0
# Two data records and the end, as a firmware file.
FIRMWARE = ":03000000020B2FC1\n:0400100001020304E2\n:00000001FF\n"
RECORDS = [HexRecord(0x0000, b"\x02\x0b\x2f"), HexRecord(0x0010, b"\x01\x02\x03\x04")]
# Untalk and unlisten, sent before the adapter lets go of the bus.
UNADDRESS = bytes([UNTALK, UNLISTEN])
# Bus commands that address the instrument to listen, and to talk.
TO_LISTEN = bytes([UNLISTEN, TALK | DEFAULT_ADDRESS, LISTEN | ADDRESS])
TO_TALK = bytes([UNLISTEN, LISTEN | DEFAULT_ADDRESS, TALK | ADDRESS])
# The firmware's registers and values the bring-up is checked by.
LEDS = 0x0B
RESET_REG = 0x0C
PROTOCOL = 0x0D
ADDRESS_REG = 4
SYSTEM_CONTROLLER = 0x02
IFC_ON = 0x8F
IFC_OFF = 0x0F
REN_ON = 0x90
CHIP_RESET_ON = 0x80
FLUSH = 1
# A bus read's flags: the adapter is not to address.
NO_ADDRESS = 0x02
# And it ends on the end character.
UNTIL_CHARACTER = 0x04


# The fake USB buses of opened(), the latest the one the backend finds, and
# the resource managers it made, closed after the test.
BUSES: list[FakeBus] = []
MANAGERS: list[pyvisa.ResourceManager] = []


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(adapter_module, "REENUMERATION_POLL_S", 0.0)
    monkeypatch.setattr(adapter_module, "INTERFACE_CLEAR_S", 0.0)
    monkeypatch.setattr(adapter_module, "BUS_SETTLE_S", 0.0)
    monkeypatch.delenv(BOARDS_VARIABLE, raising=False)
    # pyvisa keeps one library, and its manager, for each library path.
    monkeypatch.setattr(VisaLibraryBase, "_registry", WeakValueDictionary())
    monkeypatch.setattr(highlevel, "LibusbBus", lambda: BUSES[-1])
    yield
    for manager in MANAGERS:
        # A test that breaks its adapter's transfers breaks the idling too.
        with suppress(pyvisa.errors.VisaIOError, AdapterError, usb.core.USBError):
            manager.close()
    MANAGERS.clear()
    BUSES.clear()


def opened(
    model: Model = MODEL_A,
) -> tuple[FakeAdapter, FakeInstrument, GPIBInstrument]:
    """A ready adapter with an instrument at ADDRESS, and the instrument's
    resource: pyvisa's, of the backend, which adds nothing to a write."""
    bus = FakeBus(model)
    BUSES.append(bus)
    instrument = bus.instruments[ADDRESS] = FakeInstrument()
    MANAGERS.append(pyvisa.ResourceManager("@agilent82357"))
    resource = MANAGERS[-1].open_resource(RESOURCE, write_termination="")
    assert isinstance(resource, GPIBInstrument)
    return bus.adapter, instrument, resource


def link_of(resource: GPIBInstrument) -> Link:
    """The link of the resource's board."""
    library = resource.visalib
    assert isinstance(library, Agilent82357Library)
    return library._boards[resource.interface_number].link


def started(
    model: Model = MODEL_A, address: int = DEFAULT_ADDRESS
) -> tuple[FakeAdapter, FakeInstrument, Link]:
    """A ready adapter with an instrument at ADDRESS, and a link brought
    up on it."""
    bus = FakeBus(model)
    instrument = bus.instruments[ADDRESS] = FakeInstrument()
    link = Link(bus.adapter, model)
    link.start(address)
    return bus.adapter, instrument, link


def read_message(link: Link) -> bytes:
    """Address the instrument to talk and read to EOI."""
    link.talk(ADDRESS, deadline=Deadline.after(TIMEOUT_S))
    data, ended = link.receive(
        READ_CHUNK, end_character=None, deadline=Deadline.after(TIMEOUT_S)
    )
    assert ended & ENDED_BY_EOI
    return data


def one_ready(*, bus: FakeBus) -> FoundAdapter:
    """The bus's one adapter, with firmware."""
    (found,) = ready_adapters(bus=bus)
    return found


@pytest.fixture
def firmware(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A directory standing for the package's own, of FIRMWARE for each
    model."""
    directory = tmp_path / "firmware"
    directory.mkdir()
    for model in MODELS:
        (directory / model.firmware_name).write_text(FIRMWARE)
    monkeypatch.setattr(adapter_module, "_bundled_firmware", lambda: directory)
    return directory


def test_parse_intel_hex() -> None:
    assert parse_intel_hex(FIRMWARE) == RECORDS
    assert parse_intel_hex("\r\n".join(FIRMWARE.split()) + "\r\n\r\n") == RECORDS


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("03000000020B2FC1\n:00000001FF\n", "line 1: no leading colon"),
        (":03000000020B2FC2\n:00000001FF\n", "line 1: bad checksum"),
        (":0300000002GG2FC1\n:00000001FF\n", "line 1: not hexadecimal"),
        (":03000000020BC1\n:00000001FF\n", "line 1: wrong length"),
        (":0000\n", "line 1: wrong length"),
        (":020000040800F2\n:00000001FF\n", "line 1: record type 4 not supported"),
        (":00000001FF\n:03000000020B2FC1\n", "line 2: after the end record"),
        (":03000000020B2FC1\n", "no end record"),
        (":00000001FF\n", "no data records"),
    ],
)
def test_parse_intel_hex_refuses(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_intel_hex(text)


@pytest.mark.parametrize("model", MODELS)
def test_find_adapters(model: Model) -> None:
    for ready, state in ((False, State.BARE), (True, State.READY)):
        (found,) = find_adapters(bus=FakeBus(model, ready=ready))
        assert (found.model, found.state) == (model, state)
        serial = f" serial {FIRST_SERIAL}," if ready else ""
        assert found.serial == (FIRST_SERIAL if ready else None)
        assert found.path == (USB_BUS, FIRST_PORT)
        assert str(found) == (
            f"{model.name}, {state},{serial} USB bus 1 port 1 address {FIRST_ADDRESS}"
        )


def test_an_adapter_with_no_ports_and_no_serial_says_so() -> None:
    bus = FakeBus(MODEL_A, serial=None)
    bus.adapter.port_numbers = None
    (found,) = find_adapters(bus=bus)
    assert (found.serial, found.path, found.named) == (None, (USB_BUS,), False)
    assert str(found) == (
        f"82357A, ready, serial not read, USB bus 1 address {FIRST_ADDRESS}"
    )


def test_the_firmware_s_placeholder_is_no_serial_of_an_adapter_s_own() -> None:
    (found,) = find_adapters(bus=FakeBus(MODEL_B, serial=PLACEHOLDER_SERIAL))
    assert (found.serial, found.named) == ("US12345678", False)
    assert str(found) == (
        "82357B, ready, serial US12345678 (the firmware's placeholder),"
        f" USB bus 1 port 1 address {FIRST_ADDRESS}"
    )
    (bare,) = find_adapters(bus=FakeBus(MODEL_B, ready=False))
    assert not bare.named


class PluggedIn:
    """A pyusb device as LibusbBus.serial() uses it: where it is, and its
    serial-number string, which counts the times it is asked for."""

    bus = 3
    address = 17

    def __init__(self, port_numbers: tuple[int, ...] | None = (2, 4)) -> None:
        self.port_numbers = port_numbers
        self.asked = 0

    @property
    def serial_number(self) -> str:
        self.asked += 1
        return "ASKED"


@pytest.fixture
def sysfs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty directory in sysfs's place; a device asked for its serial
    number is not disposed of for real."""
    monkeypatch.setattr(adapter_module, "SYSFS_USB", tmp_path)
    monkeypatch.setattr(usb.util, "dispose_resources", lambda device: None)
    return tmp_path


def kept(sysfs: Path, *, devnum: str, serial: str | None) -> None:
    """What the host keeps of the device at bus 3, ports 2.4."""
    directory = sysfs / "3-2.4"
    directory.mkdir()
    (directory / "devnum").write_text(devnum)
    if serial is not None:
        (directory / "serial").write_text(serial)


def test_the_serial_the_host_keeps_is_taken_and_the_device_not_asked(
    sysfs: Path,
) -> None:
    kept(sysfs, devnum="17\n", serial="MY64433027\n")
    device = PluggedIn()
    assert adapter_module.LibusbBus().serial(device) == "MY64433027"
    assert device.asked == 0


@pytest.mark.parametrize(
    ("devnum", "serial"),
    [
        # Nothing kept for the port.
        (None, None),
        # Another device's: this one came after.
        ("16\n", "MY64433027\n"),
        ("not a number\n", "MY64433027\n"),
        # No serial kept, and an empty one.
        ("17\n", None),
        ("17\n", "\n"),
    ],
)
def test_the_device_is_asked_where_the_host_keeps_no_serial_of_its(
    sysfs: Path, devnum: str | None, serial: str | None
) -> None:
    if devnum is not None:
        kept(sysfs, devnum=devnum, serial=serial)
    device = PluggedIn()
    assert adapter_module.LibusbBus().serial(device) == "ASKED"
    assert device.asked == 1


class Configurable:
    """A pyusb device as LibusbBus.claim() uses it: `configuration` is
    what asking for its configuration raises, if anything; set counts the
    times it is configured."""

    def __init__(self, configuration: usb.core.USBError | None) -> None:
        self.configuration = configuration
        self.set = 0

    def is_kernel_driver_active(self, interface: int) -> bool:
        raise NotImplementedError

    def get_active_configuration(self) -> None:
        if self.configuration is not None:
            raise self.configuration

    def set_configuration(self) -> None:
        self.set += 1


def test_an_unconfigured_adapter_is_configured() -> None:
    # pyusb's own error, with no errno.
    device = Configurable(usb.core.USBError("Configuration not set"))
    adapter_module.LibusbBus().claim(device)
    assert device.set == 1


def test_a_configured_adapter_is_not_configured_again() -> None:
    device = Configurable(None)
    adapter_module.LibusbBus().claim(device)
    assert device.set == 0


@pytest.mark.parametrize(
    "error",
    [
        usb.core.USBTimeoutError("Operation timed out", errno=errno.ETIMEDOUT),
        usb.core.USBError("Pipe error", errno=errno.EPIPE),
    ],
)
def test_a_failed_configuration_request_is_raised_not_taken_as_none(
    error: usb.core.USBError,
) -> None:
    device = Configurable(error)
    with pytest.raises(usb.core.USBError) as raised:
        adapter_module.LibusbBus().claim(device)
    assert raised.value is error
    assert device.set == 0


def test_a_device_whose_ports_are_not_known_is_asked(sysfs: Path) -> None:
    kept(sysfs, devnum="17\n", serial="MY64433027\n")
    device = PluggedIn(port_numbers=None)
    assert adapter_module.LibusbBus().serial(device) == "ASKED"
    assert device.asked == 1


def test_find_adapters_reads_the_serial_of_each_with_firmware() -> None:
    bus = FakeBus(MODEL_B, serial="MY2")
    bus.add(MODEL_B, serial="MY1", ready=False)
    bus.add(MODEL_A, serial="MY0")
    assert [(a.model, a.state, a.serial, a.path) for a in find_adapters(bus=bus)] == [
        (MODEL_B, State.READY, "MY2", (USB_BUS, 1)),
        (MODEL_B, State.BARE, None, (USB_BUS, 2)),
        (MODEL_A, State.READY, "MY0", (USB_BUS, 3)),
    ]
    assert [a.serial for a in find_adapters(bus=bus, model=MODEL_A)] == ["MY0"]


@pytest.mark.parametrize("ports_known", [True, False])
def test_ready_adapters_uploads_to_each_without_firmware(
    firmware: Path, ports_known: bool
) -> None:
    bus = FakeBus(MODEL_B, serial="MY2", ready=False)
    used = bus.add(MODEL_A, serial="MY3")
    other = bus.add(MODEL_B, serial="MY1", ready=False)
    if not ports_known:
        for port in bus.ports:
            port.port_numbers = port.adapter.port_numbers = None
    found = ready_adapters(bus=bus)
    assert [(a.model, a.state, a.serial) for a in found] == [
        (MODEL_B, State.READY, "MY2"),
        (MODEL_A, State.READY, "MY3"),
        (MODEL_B, State.READY, "MY1"),
    ]
    # Each is the device that came back at its own port.
    assert [a.device for a in found] == [port.adapter for port in bus.ports]
    assert (bus.uploads, used.uploads, other.uploads) == (2, 0, 2)
    assert bus.released == [*bus.history[:2], *other.history[:2]]
    assert ready_adapters(bus=bus) == found


def test_find_adapters_skips_other_products() -> None:
    bus = FakeBus(MODEL_A)
    bus.adapter.idProduct = 0x17B2
    assert find_adapters(bus=bus) == []


@pytest.mark.parametrize("model", MODELS)
def test_firmware_path(model: Model) -> None:
    assert firmware_path(model) == BUNDLED / model.firmware_name


def test_firmware_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter_module, "_BUNDLED_FIRMWARE", "absent")
    bus = FakeBus(MODEL_A, ready=False)
    with pytest.raises(FirmwareNotFound, match="no 82357A firmware at .*82357a.hex"):
        one_ready(bus=bus)
    assert bus.adapter.cpucs == []


def test_upload_82357a(firmware: Path) -> None:
    bus = FakeBus(MODEL_A, ready=False)
    bare = bus.adapter
    found = one_ready(bus=bus)
    assert bare.cpucs == [1, 0]
    assert bare.ram == [(r.address, r.data) for r in RECORDS]
    assert bus.released == [bare]
    assert (found.state, found.device) == (State.READY, bus.adapter)
    assert found.device.address == FIRST_ADDRESS + 1


def test_upload_when_the_adapter_leaves_before_it_answers(firmware: Path) -> None:
    bus = FakeBus(MODEL_A, ready=False)
    bare = bus.adapter
    bare.gone_at_release = True
    found = one_ready(bus=bus)
    assert bare.cpucs == [1, 0]
    assert (found.state, found.device) == (State.READY, bus.adapter)


def test_an_upload_that_fails_gives_up_the_device(
    firmware: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bus = FakeBus(MODEL_A, ready=False)
    bare = bus.adapter

    def pipe_error(*args: Any) -> int:
        raise usb.core.USBError("Pipe error")

    monkeypatch.setattr(bare, "ctrl_transfer", pipe_error)
    with pytest.raises(usb.core.USBError, match="Pipe error"):
        one_ready(bus=bus)
    assert bus.released == [bare]


def test_upload_82357b_takes_two(firmware: Path) -> None:
    bus = FakeBus(MODEL_B, ready=False)
    found = one_ready(bus=bus)
    first, second, ready = bus.history
    assert first.ram == second.ram == [(r.address, r.data) for r in RECORDS]
    assert first.cpucs == second.cpucs == [1, 0]
    assert bus.released == [first, second]
    assert bus.guarded == [first, second]
    # The first is held until the second has been uploaded to.
    assert bus.guards == [
        ("held", first),
        ("held", second),
        ("let go", second),
        ("let go", first),
    ]
    assert (found.state, found.device) == (State.READY, ready)


def test_no_upload_to_an_82357b_another_process_uploaded_to(
    firmware: Path,
) -> None:
    bus = FakeBus(MODEL_B, ready=False)
    port = bus.ports[0]

    def both_uploads() -> None:
        port.uploaded_elsewhere()
        port.uploaded_elsewhere()

    bus.meanwhile = both_uploads
    found = one_ready(bus=bus)
    assert all(device.cpucs == [] for device in bus.history)
    assert bus.guarded == [bus.history[0]]
    assert (found.state, found.device) == (State.READY, bus.adapter)


def test_no_upload_to_an_adapter_another_process_uploaded_to(
    firmware: Path,
) -> None:
    bus = FakeBus(MODEL_A, ready=False)
    bare = bus.adapter
    bus.meanwhile = bus.ports[0].uploaded_elsewhere
    found = one_ready(bus=bus)
    assert bare.cpucs == []
    assert bus.guarded == [bare]
    assert bus.released == []
    assert (found.state, found.device) == (State.READY, bus.adapter)


def test_the_82357b_s_second_upload_after_another_process_s_first(
    firmware: Path,
) -> None:
    bus = FakeBus(MODEL_B, ready=False)
    bus.meanwhile = bus.ports[0].uploaded_elsewhere
    found = one_ready(bus=bus)
    first, second, ready = bus.history
    assert (first.cpucs, second.cpucs) == ([], [1, 0])
    assert bus.guarded == [first, second]
    assert (found.state, found.device) == (State.READY, ready)


def test_an_adapter_another_process_uploaded_to_before_it_was_guarded(
    firmware: Path,
) -> None:
    bus = FakeBus(MODEL_A, serial="MY1", ready=False)
    other = bus.add(MODEL_A, serial="MY2", ready=False)
    # While this process uploads to the first.
    bus.meanwhile = other.uploaded_elsewhere
    found = ready_adapters(bus=bus)
    assert [(a.state, a.device) for a in found] == [
        (State.READY, bus.adapter),
        (State.READY, other.adapter),
    ]
    assert other.history[0].cpucs == []
    assert bus.guarded == [bus.history[0]]


def test_an_adapter_gone_while_waited_for_with_no_ports_known(
    firmware: Path,
) -> None:
    bus = FakeBus(MODEL_A, ready=False)
    port = bus.ports[0]
    port.port_numbers = port.adapter.port_numbers = None
    bus.meanwhile = port.uploaded_elsewhere
    with pytest.raises(AdapterError, match="cannot be told from other adapters"):
        one_ready(bus=bus)
    assert port.history[0].cpucs == []


@pytest.fixture
def device_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The file of USB_DEVICE, under a directory standing for
    /dev/bus/usb."""
    monkeypatch.setattr(adapter_module, "USB_DEVICE_FILES", tmp_path)
    path = tmp_path / "003" / "007"
    path.parent.mkdir()
    path.touch()
    return path


# The write-end packet of an earlier write of 3 bytes.
STALE_WRITE_END = bytes([WRITE_ENDED, ENDED_BY_COUNT, 3, 0, 0, 0, 0, 0])

# A device as the guard sees it: its bus and address alone.
USB_DEVICE = SimpleNamespace(bus=3, address=7)


@contextmanager
def flocked(path: Path) -> Iterator[int]:
    """Within, the file is locked as another process would lock it; the
    descriptor is closed (and the lock let go) at the end, if it is not
    yet."""
    descriptor = os.open(path, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield descriptor
    finally:
        with suppress(OSError):
            os.close(descriptor)


def test_the_guard_locks_the_device_s_file(device_file: Path) -> None:
    with (
        LibusbBus().guard(USB_DEVICE, 0.0),
        pytest.raises(BlockingIOError),
        flocked(device_file),
    ):
        pass
    with flocked(device_file):
        pass


def test_the_guard_waits_for_another_process(
    device_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with flocked(device_file) as held:
        # Each wait of the guard's; the first lets go of the lock.
        waits: list[float] = []

        def wait(seconds: float) -> None:
            waits.append(seconds)
            os.close(held)

        monkeypatch.setattr(time, "sleep", wait)
        with LibusbBus().guard(USB_DEVICE, 60.0):
            pass
    assert len(waits) == 1


def test_the_guard_gives_up(device_file: Path) -> None:
    with (
        flocked(device_file),
        pytest.raises(AdapterError, match="another process held it 0 s"),
        LibusbBus().guard(USB_DEVICE, 0.0),
    ):
        pass


def test_the_guard_of_a_device_gone(device_file: Path) -> None:
    device_file.unlink()
    with pytest.raises(FileNotFoundError), LibusbBus().guard(USB_DEVICE, 0.0):
        pass


def test_the_guard_of_a_device_leaving_the_bus(
    device_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def leaving(path: Path, flags: int) -> int:
        raise OSError(errno.ENODEV, os.strerror(errno.ENODEV), str(path))

    monkeypatch.setattr(os, "open", leaving)
    with pytest.raises(FileNotFoundError) as raised, LibusbBus().guard(USB_DEVICE, 0.0):
        pass
    assert raised.value.errno == errno.ENODEV


def test_the_guard_raises_another_error_opening_the_file(
    device_file: Path,
) -> None:
    device_file.chmod(0)
    with pytest.raises(PermissionError), LibusbBus().guard(USB_DEVICE, 0.0):
        pass


def test_upload_not_needed() -> None:
    bus = FakeBus(MODEL_B)
    assert one_ready(bus=bus).device is bus.adapter
    assert bus.uploads == 0


def test_upload_never_comes_back(
    firmware: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adapter_module, "REENUMERATION_TIMEOUT_S", 0.01)
    with pytest.raises(AdapterError, match="not back on the bus"):
        one_ready(bus=FakeBus(MODEL_A, ready=False, returns=False))


def test_upload_leaves_it_bare(firmware: Path) -> None:
    bus = FakeBus(MODEL_B, ready=False, uploads_needed=3)
    with pytest.raises(AdapterError, match="no firmware.*after 2 uploads"):
        one_ready(bus=bus)


def test_upload_refuses_external_memory(firmware: Path) -> None:
    (firmware / MODEL_A.firmware_name).write_text(":011B4000AAFA\n:00000001FF\n")
    bus = FakeBus(MODEL_A, ready=False)
    with pytest.raises(ValueError, match="beyond the 82357A's RAM"):
        one_ready(bus=bus)
    assert bus.adapter.cpucs == []


def test_an_upload_waits_for_its_own_adapter(firmware: Path) -> None:
    bus = FakeBus(MODEL_A, ready=False)
    other = FakeAdapter(MODEL_B, ready=True, address=99)
    alone = bus.devices
    bus.devices = lambda: [other, *alone()]  # type: ignore[method-assign]
    found = ready_adapters(bus=bus)
    assert [(a.model, a.state, a.device) for a in found] == [
        (MODEL_B, State.READY, other),
        (MODEL_A, State.READY, bus.adapter),
    ]


@pytest.mark.parametrize("model", MODELS)
def test_bring_up(model: Model) -> None:
    bus = FakeBus(model)
    adapter = bus.adapter
    link = Link(adapter, model)
    assert adapter.register_writes == []
    link.start(3)
    assert link.address == 3
    writes = adapter.register_writes
    # The 9914 through its hardware reset and out of it before anything
    # is written to it: held in reset it takes none of the setup.
    held = HARDWARE_AT_RESET & ~0x07
    assert writes[:3] == [
        (HARDWARE, held),
        (HARDWARE, held | 0x01 | 0x04),
        (LEDS, 0x20),
    ]
    # The register that resets nothing is left alone.
    assert RESET_REG not in [register for register, _ in writes]
    # Listen only and talk only off: the firmware's own flags cleared.
    assert (AUXILIARY, 0x09) in writes
    assert (AUXILIARY, 0x0A) in writes
    assert (0x0E, 38) in writes
    assert (ADDRESS_REG, 3) in writes
    assert (PROTOCOL, 0x01) in writes
    hardware = (HARDWARE_AT_RESET & ~0x07) | 0x01 | 0x04 | SYSTEM_CONTROLLER
    assert writes[-5:] == [
        (AUXILIARY, 0x11),
        (HARDWARE, hardware),
        (AUXILIARY, IFC_ON),
        (AUXILIARY, IFC_OFF),
        (AUXILIARY, REN_ON),
    ]
    count = len(writes)
    link.idle()
    # Untalk and unlisten, which nobody on this bus takes, then idle.
    assert adapter.commands == [UNADDRESS]
    assert adapter.register_writes[count:] == [
        (AUXILIARY, TAKE_CONTROL),
        (AUXILIARY, CHIP_RESET_ON),
        (HARDWARE, hardware & ~0x01),
        (PROTOCOL, 0),
        (0, 0),
        (1, 0),
        (LEDS, 0),
    ]
    assert adapter.unread == 0


def test_idle_leaves_nobody_addressed() -> None:
    adapter, instrument, link = started()
    instrument.output.append(b"+1\n")
    assert read_message(link) == b"+1\n"
    # The instrument is left addressed to talk.
    assert adapter.talker == ADDRESS
    count = len(adapter.register_writes)
    link.idle()
    assert adapter.commands == [TO_TALK, UNADDRESS]
    assert [adapter.talker, adapter.listeners] == [None, set()]
    # Before the 9914 is put in reset, which lets go of ATN.
    assert adapter.register_writes[count : count + 2] == [
        (AUXILIARY, TAKE_CONTROL),
        (AUXILIARY, CHIP_RESET_ON),
    ]
    assert adapter.unread == 0


def test_an_untalk_nobody_takes_is_logged_at_debug_and_idle_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    adapter, _, link = started(MODEL_B)
    adapter.instruments.clear()
    link.idle()
    (record,) = [r for r in caplog.records if "untalk and unlisten failed" in r.message]
    assert record.levelno == logging.DEBUG
    assert not [r for r in caplog.records if r.levelno > logging.INFO]
    assert adapter.aborts == [0]
    assert not adapter.registers[HARDWARE] & 0x01
    assert adapter.unread == 0


def test_an_adapter_left_up_is_unaddressed_before_its_9914_is_reset() -> None:
    # A process that ends with no idle(): the adapter up, the instrument
    # addressed to talk.
    adapter, instrument, left = started()
    instrument.output.extend([b"+1\n", b"+2\n"])
    assert read_message(left) == b"+1\n"
    count = len(adapter.register_writes)
    running = adapter.registers[HARDWARE]
    assert running & 0x01
    link = Link(adapter, MODEL_A)
    link.start(DEFAULT_ADDRESS)
    assert adapter.commands == [TO_TALK, UNADDRESS]
    assert adapter.register_writes[count : count + 3] == [
        (AUXILIARY, TAKE_CONTROL),
        (HARDWARE, running & ~0x07),
        (HARDWARE, (running & ~0x07) | 0x01 | 0x04),
    ]
    assert read_message(link) == b"+2\n"
    assert adapter.unread == 0


def test_a_running_bit_read_from_a_9914_in_reset_does_not_stop_the_bring_up(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    adapter, instrument, link = started()
    link.idle()
    # As an adapter reads after idle(): the bit set, the 9914 in reset.
    adapter.registers[HARDWARE] |= 0x01
    caplog.clear()
    commands = len(adapter.commands)
    link.start(DEFAULT_ADDRESS)
    assert "untalk and unlisten failed: ATN not asserted" in caplog.text
    assert not [r for r in caplog.records if r.levelno > logging.DEBUG]
    assert len(adapter.commands) == commands
    link.listen(ADDRESS, deadline=Deadline.after(TIMEOUT_S))
    link.send(b"*RST", deadline=Deadline.after(TIMEOUT_S))
    assert instrument.heard == [b"*RST"]
    assert adapter.unread == 0


def test_the_bring_up_ends_with_a_pause_before_anyone_is_addressed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = FakeBus(MODEL_A)
    bus.instruments[ADDRESS] = FakeInstrument()
    adapter = bus.adapter
    # Each sleep: its seconds, and the register writes and commands so far.
    sleeps: list[tuple[float, int, int]] = []
    monkeypatch.setattr(adapter_module, "INTERFACE_CLEAR_S", 0.001)
    monkeypatch.setattr(adapter_module, "BUS_SETTLE_S", 0.1)
    monkeypatch.setattr(
        time,
        "sleep",
        lambda seconds: sleeps.append(
            (seconds, len(adapter.register_writes), len(adapter.commands))
        ),
    )
    link = Link(adapter, MODEL_A)
    link.start(DEFAULT_ADDRESS)
    brought_up = len(adapter.register_writes)
    assert adapter.register_writes[-1] == (AUXILIARY, REN_ON)
    link.listen(ADDRESS, deadline=Deadline.after(TIMEOUT_S))
    link.send(b"*RST", deadline=Deadline.after(TIMEOUT_S))
    # IFC is held, and then the pause, after REN and before any command.
    assert sleeps == [(0.001, brought_up - 2, 0), (0.1, brought_up, 0)]


@pytest.mark.parametrize("model", MODELS)
def test_write(model: Model) -> None:
    adapter, instrument, resource = opened(model)
    before = len(adapter.register_writes)
    assert resource.write("*RST") == 4
    assert adapter.commands == [TO_LISTEN]
    assert adapter.sent == [(b"*RST", True)]
    assert instrument.heard == [b"*RST"]
    assert adapter.register_writes[before:] == [
        (AUXILIARY, TAKE_CONTROL),
        (AUXILIARY, STANDBY),
    ]
    assert adapter.unread == 0


def test_write_timeout_aborts() -> None:
    adapter, instrument, resource = opened()
    # Nobody at the address; another instrument takes the commands.
    adapter.instruments[ADDRESS + 1] = adapter.instruments.pop(ADDRESS)
    with pytest.raises(pyvisa.errors.VisaIOError):
        resource.write("*RST")
    assert adapter.aborts == [0]
    # The aborted write's own write-end packet is taken.
    assert adapter.unread == 0
    adapter.instruments[ADDRESS] = instrument
    resource.write("*CLS")
    assert instrument.heard == [b"*CLS"]


def test_an_aborted_write_with_no_write_end_packet_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, _, resource = opened()
    adapter.instruments[ADDRESS + 1] = adapter.instruments.pop(ADDRESS)
    monkeypatch.setattr(adapter_module, "WRITE_END_TIMEOUT_MS", WRITE_END_WAIT_MS - 1)
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.write("*RST")
    assert raised.value.error_code == StatusCode.error_timeout
    assert "no write-end packet" in caplog.text


def test_a_write_with_the_adapter_not_addressed_says_so() -> None:
    adapter, instrument, resource = opened()
    # Commands that name another talker than the adapter.
    link_of(resource).address = DEFAULT_ADDRESS + 1
    with pytest.raises(
        AdapterError, match=r"0 of 4 bytes .* not addressed\), state 0x01"
    ):
        resource.write("*RST")
    assert instrument.heard == []


@pytest.mark.parametrize("model", MODELS)
def test_a_stale_write_end_packet_is_not_taken_for_the_write_s(
    model: Model,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    adapter, instrument, resource = opened(model)
    # An earlier write's packet, left in the interrupt endpoint: each write
    # after it takes the one before's, until one is slow.
    adapter._interrupts.append(STALE_WRITE_END)
    # Slow: the data write waits for a listener, which comes only when the
    # host asks for an interrupt packet that is not there.
    adapter.instruments[ADDRESS + 1] = adapter.instruments.pop(ADDRESS)
    read = adapter.read

    def slow(endpoint: int, size: int, timeout: int | None = None) -> bytes:
        if endpoint == model.interrupt_in and not adapter._interrupts:
            adapter.instruments[ADDRESS] = instrument
            adapter._writing = False
            adapter._end_write(len(b"*RST"), ENDED_BY_COUNT)
        return bytes(read(endpoint, size, timeout))

    monkeypatch.setattr(adapter, "read", slow)
    resource.write("*RST")
    assert "a write-end packet before the write ended; ignored" in caplog.text
    assert adapter.unread == 0
    assert adapter.unread == 0


def test_a_read_with_the_adapter_not_addressed_says_so() -> None:
    adapter, instrument, resource = opened()
    instrument.output.append(b"+1\n")
    link_of(resource).address = DEFAULT_ADDRESS + 1
    with pytest.raises(AdapterError, match="0x80 .the adapter is not addressed"):
        resource.read()
    assert adapter.unread == 0


@pytest.mark.parametrize("ending", [ENDED_BY_EOI, ENDED_BY_COUNT])
def test_a_read_aborted_is_an_error_whatever_else_ended_it(
    ending: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, instrument, resource = opened()
    instrument.output.append(b"+1\n")
    read = adapter.read

    def aborted(endpoint: int, size: int, timeout: int | None = None) -> Any:
        reply = read(endpoint, size, timeout)
        if size < REPLY_BLOCK:
            return reply
        return reply[:-1] + bytes([ENDED_BY_ABORT | ending])

    monkeypatch.setattr(adapter, "read", aborted)
    with pytest.raises(AdapterError, match="aborted"):
        resource.read()
    assert adapter.unread == 0


@pytest.mark.parametrize(
    ("flags", "text"),
    [
        (0x10, "flags 0x10 (aborted)"),
        (0x21, "flags 0x21 (EOI, count reached)"),
        (0x50, "flags 0x50 (aborted, the adapter's addressing did not finish)"),
        (0x88, "flags 0x88 (end character, the adapter is not addressed)"),
        (0x02, "flags 0x02 (none known)"),
    ],
)
def test_flags_are_named(flags: int, text: str) -> None:
    assert adapter_module.describe_ending(flags) == text


def test_read_ended_by_eoi() -> None:
    adapter, instrument, resource = opened()
    instrument.output.append(b"+1.5E+00\n")
    assert resource.read() == "+1.5E+00\n"
    assert adapter.commands == [TO_TALK]
    assert adapter.reads == [(READ_CHUNK, NO_ADDRESS, 0)]
    assert adapter.register_writes[-2:] == [
        (AUXILIARY, STANDBY),
        (AUXILIARY, TAKE_CONTROL),
    ]
    assert adapter.unread == 0


def test_read_ended_by_termination() -> None:
    adapter, instrument, resource = opened()
    resource.read_termination = "\r\n"
    instrument.output.append(b"one\r\ntwo\r\n")
    assert resource.read() == "one"
    assert adapter.reads == [(READ_CHUNK, NO_ADDRESS | UNTIL_CHARACTER, ord("\n"))]
    assert resource.read() == "two"


@pytest.mark.parametrize("count", [FULL_SPEED_PACKET - 1, 2 * FULL_SPEED_PACKET - 1])
def test_a_reply_that_fills_its_packets_leaves_nothing_behind(count: int) -> None:
    adapter, instrument, resource = opened()
    message = bytes(range(count + 1))
    instrument.output.append(message)
    assert resource.read_bytes(count) == message[:count]
    assert adapter.unread == 0
    # The register commands of the next read's addressing get their own
    # replies, not a zero-length packet left behind.
    assert resource.read_bytes(1) == message[count:]


@pytest.mark.parametrize("count", [0, 1, 510, 511, 512, 16384])
def test_a_reply_is_asked_for_in_whole_packets_with_room(count: int) -> None:
    size = adapter_module._reply_size(count)
    assert size > count + 1
    assert size % 512 == 0
    assert size - (count + 1) <= 512


def test_read_timeout_aborts_and_recovers() -> None:
    adapter, instrument, resource = opened()
    resource.timeout = 50.0
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.read()
    assert raised.value.error_code == StatusCode.error_timeout
    assert adapter.aborts == [FLUSH]
    assert adapter.register_writes[-1] == (AUXILIARY, TAKE_CONTROL)
    assert adapter.unread == 0
    instrument.output.append(b"late")
    assert resource.read() == "late"
    with pytest.raises(pyvisa.errors.VisaIOError):
        resource.read_bytes(1)
    assert adapter.aborts == [FLUSH, FLUSH]


class Clock:
    """time.monotonic(), moved on by the fake adapter."""

    def __init__(self) -> None:
        self.now_s = 0.0

    def now(self) -> float:
        return self.now_s

    def elapse(self, seconds: float) -> None:
        self.now_s += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(time, "monotonic", clock.now)
    return clock


# A message whose first packet's last byte would read as flags saying an
# end character.
PACKET_THEN_MORE = b"+" * (FULL_SPEED_PACKET - 1) + b"\n" + b"345\n"


def test_a_transfer_that_times_out_part_way_is_a_timeout(clock: Clock) -> None:
    adapter, instrument, resource = opened()
    adapter.elapse = clock.elapse
    adapter.late_part = FULL_SPEED_PACKET
    instrument.output.append(PACKET_THEN_MORE)
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.read()
    assert raised.value.error_code == StatusCode.error_timeout
    assert adapter.aborts == [FLUSH]
    assert adapter.register_writes[-1] == (AUXILIARY, TAKE_CONTROL)
    assert adapter.unread == 0
    adapter.late_part = 0
    instrument.output.append(b"next\n")
    assert resource.read() == "next\n"


def test_a_whole_reply_whose_transfer_ends_late_on_a_short_packet_is_taken(
    clock: Clock,
) -> None:
    adapter, instrument, resource = opened()
    adapter.elapse = clock.elapse
    adapter.ends_late = True
    instrument.output.append(b"+1.5\n")
    assert resource.read() == "+1.5\n"
    assert adapter.aborts == []
    assert adapter.unread == 0


def test_a_whole_reply_of_whole_packets_ending_late_is_a_timeout(
    clock: Clock,
) -> None:
    adapter, instrument, resource = opened()
    adapter.elapse = clock.elapse
    adapter.ends_late = True
    # With its flags byte, a packet: its end cannot be told from part of
    # a reply.
    instrument.output.append(b"+" * (FULL_SPEED_PACKET - 2) + b"\n")
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.read()
    assert raised.value.error_code == StatusCode.error_timeout
    # Nothing was left to abort: asked to flush, then aborted outright.
    assert adapter.aborts == [FLUSH, 0]
    assert adapter.register_writes[-1] == (AUXILIARY, TAKE_CONTROL)
    adapter.ends_late = False
    instrument.output.append(b"next\n")
    assert resource.read() == "next\n"


def test_part_of_a_reply_and_no_answer_to_the_abort_is_a_timeout(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, instrument, resource = opened()
    adapter.elapse = clock.elapse
    adapter.late_part = FULL_SPEED_PACKET
    instrument.output.append(PACKET_THEN_MORE)
    read = adapter.read
    late: list[int] = []

    def slow_after_abort(endpoint: int, size: int, timeout: int | None = None) -> Any:
        # The reply the abort frees comes too late for the wait for it.
        if adapter.aborts and size >= REPLY_BLOCK and not late:
            late.append(size)
            raise usb.core.USBTimeoutError("Operation timed out")
        return read(endpoint, size, timeout)

    monkeypatch.setattr(adapter, "read", slow_after_abort)
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.read()
    assert raised.value.error_code == StatusCode.error_timeout
    assert adapter.aborts == [FLUSH, 0]


def test_an_abort_that_fails_does_not_hide_the_timeout(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, _, resource = opened()

    control = adapter.ctrl_transfer

    def no_abort(*args: Any) -> Any:
        if args[2] == ABORT:
            raise usb.core.USBError("Pipe error")
        return control(*args)

    monkeypatch.setattr(adapter, "ctrl_transfer", no_abort)
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.read()
    assert raised.value.error_code == StatusCode.error_timeout
    assert "recovery after a timeout failed" in caplog.text
    # No instrument is at the address, so the write never completes.
    adapter.instruments[ADDRESS + 1] = adapter.instruments.pop(ADDRESS)
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.write("to nobody listening")
    assert raised.value.error_code == StatusCode.error_timeout
    # The read the abort did not end is still in progress.
    assert adapter.refused


@pytest.mark.parametrize(
    "act",
    [
        lambda r: r.write("X"),
        lambda r: r.read(),
        lambda r: r.read_bytes(1),
        lambda r: r.clear(),
        lambda r: r.read_stb(),
    ],
)
def test_a_register_command_that_times_out_is_pyvisa_s_timeout(
    monkeypatch: pytest.MonkeyPatch, act: Callable[[GPIBInstrument], object]
) -> None:
    adapter, _, resource = opened()

    def no_bulk_out(*args: object, **kwargs: object) -> int:
        raise usb.core.USBTimeoutError("timed out")

    monkeypatch.setattr(adapter, "write", no_bulk_out)
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        act(resource)
    assert raised.value.error_code == StatusCode.error_timeout


def test_read_timeout_with_no_abort_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter, _, resource = opened()
    monkeypatch.setattr(adapter, "_bulk_in", NoAppend())
    with pytest.raises(pyvisa.errors.VisaIOError):
        resource.read()
    assert adapter.aborts == [FLUSH, 0]


class NoAppend(list[bytes]):
    """A reply queue that loses a read's replies, register replies kept."""

    def append(self, reply: bytes) -> None:
        if len(reply) > 1:
            super().append(reply)

    def popleft(self) -> bytes:
        return self.pop(0)


# Bus commands before and after a serial poll's byte.
POLL = bytes([UNLISTEN, LISTEN | DEFAULT_ADDRESS, SERIAL_POLL_ENABLE, TALK | ADDRESS])
END_POLL = bytes([SERIAL_POLL_DISABLE, UNTALK])


def test_read_stb_is_a_serial_poll() -> None:
    adapter, instrument, resource = opened()
    instrument.output.append(b"unread")
    instrument.status_byte = REQUESTING_SERVICE | 0x10
    assert resource.read_stb() == REQUESTING_SERVICE | 0x10
    assert adapter.commands == [POLL, END_POLL]
    assert adapter.reads == [(1, NO_ADDRESS, 0)]
    assert adapter.sent == []
    assert not adapter.serial_poll and adapter.talker is None
    # The poll ended the request, and took none of the output.
    assert resource.read_stb() == 0x10
    assert resource.read() == "unread"
    assert adapter.unread == 0


def test_read_stb_that_times_out_still_ends_the_poll() -> None:
    adapter, _, resource = opened()
    # Another instrument takes the commands; none is at ADDRESS.
    adapter.instruments[ADDRESS + 1] = adapter.instruments.pop(ADDRESS)
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.read_stb()
    assert raised.value.error_code == StatusCode.error_timeout
    assert adapter.commands == [POLL, END_POLL]
    assert adapter.aborts == [FLUSH]
    assert not adapter.serial_poll
    assert adapter.unread == 0


def test_read_stb_whose_enabling_fails_still_ends_the_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, _, resource = opened()
    control = adapter.ctrl_transfer
    failed: list[tuple[Any, ...]] = []

    def no_first_status(*args: Any) -> Any:
        # The enabling reached the bus; its status request fails.
        if args[2] == STATUS and not failed:
            failed.append(args)
            raise usb.core.USBError("Pipe error")
        return control(*args)

    monkeypatch.setattr(adapter, "ctrl_transfer", no_first_status)
    with pytest.raises(usb.core.USBError, match="Pipe error"):
        resource.read_stb()
    assert adapter.commands == [POLL, END_POLL]
    assert not adapter.serial_poll


def test_read_stb_whose_end_fails_too_raises_the_first_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, _, resource = opened()
    adapter.instruments[ADDRESS + 1] = adapter.instruments.pop(ADDRESS)
    write = adapter.write

    def no_end(endpoint: int, data: bytes, timeout: int | None = None) -> int:
        if data.endswith(END_POLL):
            raise usb.core.USBError("Pipe error")
        return write(endpoint, data, timeout)

    monkeypatch.setattr(adapter, "write", no_end)
    caplog.set_level(logging.DEBUG, logger="pyvisa_agilent82357")
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.read_stb()
    assert raised.value.error_code == StatusCode.error_timeout
    [record] = [r for r in caplog.records if "ending the serial poll" in r.message]
    assert record.levelno == logging.DEBUG
    assert "Pipe error" in record.message


def test_read_stb_that_times_out_ends_the_poll_in_its_own_time(clock: Clock) -> None:
    adapter, _, resource = opened()
    adapter.elapse = clock.elapse
    adapter.instruments[ADDRESS + 1] = adapter.instruments.pop(ADDRESS)
    with pytest.raises(pyvisa.errors.VisaIOError):
        resource.read_stb()
    # The read used up the VISA timeout; the poll was still ended, its
    # write not aborted.
    assert adapter.commands == [POLL, END_POLL]
    assert adapter.aborts == [FLUSH]
    assert not adapter.serial_poll


def test_one_timeout_bounds_a_read_of_many_chunks(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, instrument, resource = opened()
    write = adapter.write
    after_read = bytes([WRITE_REGISTERS, 1, AUXILIARY, TAKE_CONTROL])

    def slow(endpoint: int, data: bytes, timeout: int | None = None) -> int:
        written = write(endpoint, data, timeout)
        # The first chunk, taken whole, used the timeout up.
        if data == after_read and adapter.reads:
            clock.elapse(resource.timeout / MS_PER_S)
        return written

    monkeypatch.setattr(adapter, "write", slow)
    instrument.output.append(b"x" * (READ_CHUNK + 1))
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.read_bytes(READ_CHUNK + 1)
    assert raised.value.error_code == StatusCode.error_timeout
    # No second chunk was asked for.
    assert len(adapter.reads) == 1


def test_a_write_whose_addressing_used_the_timeout_up_sends_nothing(
    clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, instrument, resource = opened()
    control = adapter.ctrl_transfer

    def slow_status(*args: Any) -> Any:
        answer = control(*args)
        # The status that ends the addressing comes as the timeout ends.
        if args[2] == STATUS:
            clock.elapse(resource.timeout / MS_PER_S)
        return answer

    monkeypatch.setattr(adapter, "ctrl_transfer", slow_status)
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.write("*RST")
    assert raised.value.error_code == StatusCode.error_timeout
    assert adapter.commands == [
        bytes([UNLISTEN, TALK | DEFAULT_ADDRESS, LISTEN | ADDRESS])
    ]
    assert instrument.heard == []
    assert adapter.aborts == []


def test_a_deadline_is_whole_ms_left_rounded_up(clock: Clock) -> None:
    deadline = Deadline.after(1.0)
    assert deadline.left_ms() == 1000
    assert not deadline.passed()
    clock.elapse(0.0005)
    assert deadline.left_ms() == 1000
    clock.elapse(0.9990)
    assert deadline.left_ms() == 1
    assert not deadline.passed()


def test_a_deadline_passed_still_leaves_1_ms(clock: Clock) -> None:
    deadline = Deadline.after(0.001)
    clock.elapse(0.002)
    assert deadline.passed()
    # 0 ms to libusb is no timeout.
    assert deadline.left_ms() == 1


def test_a_register_reply_that_comes_late_is_dropped(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    adapter, instrument, resource = opened()
    read = adapter.read
    late: list[int] = []

    def slow_register_reply(
        endpoint: int, size: int, timeout: int | None = None
    ) -> Any:
        # The first register reply is not waited for long enough: it stays
        # on bulk in, for the next command to find.
        if endpoint == BULK_IN and size < REPLY_BLOCK and not late:
            late.append(size)
            raise usb.core.USBTimeoutError("Operation timed out")
        return read(endpoint, size, timeout)

    monkeypatch.setattr(adapter, "read", slow_register_reply)
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.write("*RST")
    assert raised.value.error_code == StatusCode.error_timeout
    assert adapter.unread == 1
    resource.write("*CLS")
    assert instrument.heard == [b"*CLS"]
    assert adapter.unread == 0
    assert "dropped a late reply" in caplog.text


def test_after_another_command_s_reply_its_own_is_dropped() -> None:
    adapter, instrument, resource = opened()
    adapter._bulk_in.append(bytes([0x00, 0]))
    with pytest.raises(AdapterError, match="command 0x04 answered 00 00"):
        resource.write("*RST")
    resource.write("*CLS")
    assert instrument.heard == [b"*CLS"]
    assert adapter.unread == 0


def test_bulk_in_that_does_not_empty_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, _, resource = opened()
    adapter._bulk_in.append(bytes([0x00, 0]))
    with pytest.raises(AdapterError):
        resource.write("*RST")
    monkeypatch.setattr(
        adapter, "read", lambda endpoint, size, timeout=None: bytes([0x00, 0])
    )
    with pytest.raises(AdapterError, match="still answers after 8 late packets"):
        resource.write("*CLS")


def test_adapter_error_code() -> None:
    adapter, _, resource = opened()
    adapter.write = lambda endpoint, data, timeout=None: len(data)  # type: ignore[method-assign]
    adapter._bulk_in.append(bytes([0xFB, 3]))
    with pytest.raises(AdapterError, match=r"error 3 \(invalid register\)"):
        resource.write("*RST")
    adapter._bulk_in.append(bytes([0x00, 0]))
    with pytest.raises(AdapterError, match="command 0x04 answered 00 00"):
        resource.write("*RST")


@pytest.mark.parametrize("model", MODELS)
def test_the_firmware_the_package_comes_with_parses_and_fits_its_model(
    model: Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Raises for a record beyond the model's RAM.
    records = adapter_module.firmware_records(model)
    assert sum(len(record.data) for record in records) > 1000
    assert max(r.address + len(r.data) for r in records) <= model.ram_end


# bMaxPower, in units of 2 mA, of the configuration descriptors (high and
# full speed) in each model's bundled image.
MAX_POWER_500_MA = 0xFA
CONFIGURATION_DESCRIPTORS = {MODEL_A: (0x10D9,), MODEL_B: (0x0F1C, 0x0F44)}


@pytest.mark.parametrize("model", MODELS)
def test_the_bundled_firmware_says_500_ma(model: Model) -> None:
    image = bytearray(model.ram_end)
    for record in adapter_module.firmware_records(model):
        image[record.address : record.address + len(record.data)] = record.data
    for address in CONFIGURATION_DESCRIPTORS[model]:
        descriptor = image[address : address + 9]
        assert descriptor[:2] == b"\x09\x02"
        assert descriptor[8] == MAX_POWER_500_MA
