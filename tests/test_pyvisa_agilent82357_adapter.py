import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

import pytest
import pyvisa
import usb.core
from fake_agilent_82357 import (
    ABORT,
    AUXILIARY,
    FIRST_ADDRESS,
    FIRST_PORT,
    FIRST_SERIAL,
    FULL_SPEED_PACKET,
    HARDWARE,
    HARDWARE_AT_RESET,
    LISTEN,
    REQUESTING_SERVICE,
    SELECTED_DEVICE_CLEAR,
    SERIAL_POLL_DISABLE,
    SERIAL_POLL_ENABLE,
    STANDBY,
    TAKE_CONTROL,
    TALK,
    UNLISTEN,
    UNTALK,
    USB_BUS,
    WRITE_END_WAIT_MS,
    FakeAdapter,
    FakeBus,
    FakeInstrument,
)
from fake_scpi import FakeResource
from pyvisa.constants import StatusCode
from pyvisa.highlevel import VisaLibraryBase

from ee_instruments import agilent_82357
from ee_instruments.agilent_82357 import (
    Agilent82357,
    GpibResource,
    main,
    parse_resource_name,
)
from ee_instruments.scpi import MS_PER_S, Resource, ScpiInstrument
from pyvisa_agilent82357 import adapter as adapter_module
from pyvisa_agilent82357 import highlevel
from pyvisa_agilent82357.adapter import (
    DEFAULT_ADDRESS,
    FIRMWARE_VARIABLE,
    MODEL_A,
    MODEL_B,
    MODELS,
    PLACEHOLDER_SERIAL,
    READ_CHUNK,
    AdapterError,
    FirmwareNotFound,
    HexRecord,
    Model,
    State,
    find_adapters,
    firmware_path,
    load_firmware,
    parse_intel_hex,
    ready_adapters,
)
from pyvisa_agilent82357.highlevel import BOARDS_VARIABLE

# The instrument's primary address, and its resource.
ADDRESS = 11
RESOURCE = f"GPIB0::{ADDRESS}::INSTR"
# Where the package's own firmware files are.
BUNDLED = Path(adapter_module.__file__).parent / "firmware"
# Parts of what `find` prints.
PLACEHOLDER = "(the firmware's placeholder)"
AT_PORT_3 = "USB bus 1 port 3 address 7"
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


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter_module, "REENUMERATION_POLL_S", 0.0)
    monkeypatch.setattr(adapter_module, "INTERFACE_CLEAR_S", 0.0)
    monkeypatch.setattr(adapter_module, "BUS_SETTLE_S", 0.0)


@pytest.fixture
def firmware(tmp_path: Path) -> Path:
    path = tmp_path / "firmware.hex"
    path.write_text(FIRMWARE)
    return path


def opened(
    model: Model = MODEL_A,
) -> tuple[FakeAdapter, FakeInstrument, GpibResource]:
    """A ready adapter with an instrument at ADDRESS, and its resource."""
    bus = FakeBus(model)
    instrument = bus.instruments[ADDRESS] = FakeInstrument()
    resource = Agilent82357(bus=bus).open_resource(RESOURCE)
    return bus.adapter, instrument, resource


def test_parse_intel_hex() -> None:
    assert parse_intel_hex(FIRMWARE) == RECORDS
    assert parse_intel_hex("\r\n".join(FIRMWARE.split()) + "\r\n\r\n") == RECORDS
    assert parse_intel_hex(":00000001FF") == []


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
    ],
)
def test_parse_intel_hex_refuses(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_intel_hex(text)


@pytest.mark.parametrize(
    ("name", "address"),
    [
        ("GPIB0::11::INSTR", 11),
        ("gpib0::0::instr", 0),
        ("GPIB::30::INSTR", 30),
        ("GPIB0::7", 7),
    ],
)
def test_parse_resource_name(name: str, address: int) -> None:
    assert parse_resource_name(name) == address


@pytest.mark.parametrize(
    "name",
    [
        "GPIB1::11::INSTR",
        "GPIB0::31::INSTR",
        "GPIB0::11::1::INSTR",
        "GPIB0::-1::INSTR",
        "GPIB0::INSTR",
        "TCPIP::e5810a::gpib0,11::INSTR",
        "GPIB0::11::INTFC",
    ],
)
def test_parse_resource_name_refuses(name: str) -> None:
    with pytest.raises(ValueError, match="GPIB0::<address>::INSTR|primary address"):
        parse_resource_name(name)


@pytest.mark.parametrize("model", MODELS)
def test_find_adapters(model: Model) -> None:
    for ready, state in ((False, State.BARE), (True, State.READY)):
        (found,) = find_adapters(FakeBus(model, ready=ready))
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
    (found,) = find_adapters(bus)
    assert (found.serial, found.path, found.named) == (None, (USB_BUS,), False)
    assert str(found) == (
        f"82357A, ready, serial not read, USB bus 1 address {FIRST_ADDRESS}"
    )


def test_the_firmware_s_placeholder_is_no_serial_of_an_adapter_s_own() -> None:
    (found,) = find_adapters(FakeBus(MODEL_B, serial=PLACEHOLDER_SERIAL))
    assert (found.serial, found.named) == ("US12345678", False)
    assert str(found) == (
        "82357B, ready, serial US12345678 (the firmware's placeholder),"
        f" USB bus 1 port 1 address {FIRST_ADDRESS}"
    )
    (bare,) = find_adapters(FakeBus(MODEL_B, ready=False))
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


def test_a_device_whose_ports_are_not_known_is_asked(sysfs: Path) -> None:
    kept(sysfs, devnum="17\n", serial="MY64433027\n")
    device = PluggedIn(port_numbers=None)
    assert adapter_module.LibusbBus().serial(device) == "ASKED"
    assert device.asked == 1


def test_find_adapters_reads_the_serial_of_each_with_firmware() -> None:
    bus = FakeBus(MODEL_B, serial="MY2")
    bus.add(MODEL_B, serial="MY1", ready=False)
    bus.add(MODEL_A, serial="MY0")
    assert [(a.model, a.state, a.serial, a.path) for a in find_adapters(bus)] == [
        (MODEL_B, State.READY, "MY2", (USB_BUS, 1)),
        (MODEL_B, State.BARE, None, (USB_BUS, 2)),
        (MODEL_A, State.READY, "MY0", (USB_BUS, 3)),
    ]
    assert [a.serial for a in find_adapters(bus, MODEL_A)] == ["MY0"]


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
    found = ready_adapters(firmware, bus=bus)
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
    assert find_adapters(bus) == []


def test_firmware_path(
    tmp_path: Path, firmware: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    named = tmp_path / MODEL_B.firmware_name
    named.write_text(FIRMWARE)
    assert firmware_path(MODEL_B, firmware) == firmware
    assert firmware_path(MODEL_B, tmp_path) == named
    monkeypatch.setenv(FIRMWARE_VARIABLE, str(tmp_path))
    assert firmware_path(MODEL_B) == named
    monkeypatch.delenv(FIRMWARE_VARIABLE)
    bundled = firmware_path(MODEL_B)
    assert bundled.name == MODEL_B.firmware_name
    assert bundled == BUNDLED / MODEL_B.firmware_name
    monkeypatch.setattr(adapter_module, "_BUNDLED_FIRMWARE", "absent")
    monkeypatch.setattr(adapter_module, "FIRMWARE_DIRS", (tmp_path / "no", tmp_path))
    assert firmware_path(MODEL_B) == named


def test_firmware_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FIRMWARE_VARIABLE, raising=False)
    monkeypatch.setattr(adapter_module, "_BUNDLED_FIRMWARE", "absent")
    monkeypatch.setattr(adapter_module, "FIRMWARE_DIRS", (tmp_path,))
    bus = FakeBus(MODEL_A, ready=False)
    with pytest.raises(FirmwareNotFound, match="82357a_fw.hex in https://github.com"):
        load_firmware(bus=bus)
    assert bus.adapter.cpucs == []


def test_upload_82357a(firmware: Path) -> None:
    bus = FakeBus(MODEL_A, ready=False)
    bare = bus.adapter
    found = load_firmware(firmware, bus=bus)
    assert bare.cpucs == [1, 0]
    assert bare.ram == [(r.address, r.data) for r in RECORDS]
    assert bus.released == [bare]
    assert (found.state, found.device) == (State.READY, bus.adapter)
    assert found.device.address == FIRST_ADDRESS + 1


def test_upload_when_the_adapter_leaves_before_it_answers(firmware: Path) -> None:
    bus = FakeBus(MODEL_A, ready=False)
    bare = bus.adapter
    bare.gone_at_release = True
    found = load_firmware(firmware, bus=bus)
    assert bare.cpucs == [1, 0]
    assert (found.state, found.device) == (State.READY, bus.adapter)


def test_upload_82357b_takes_two(firmware: Path) -> None:
    bus = FakeBus(MODEL_B, ready=False)
    found = load_firmware(firmware, bus=bus)
    first, second, ready = bus.history
    assert first.ram == second.ram == [(r.address, r.data) for r in RECORDS]
    assert first.cpucs == second.cpucs == [1, 0]
    assert bus.released == [first, second]
    assert (found.state, found.device) == (State.READY, ready)


def test_upload_not_needed() -> None:
    bus = FakeBus(MODEL_B)
    assert load_firmware(bus=bus).device is bus.adapter
    assert bus.uploads == 0


def test_upload_never_comes_back(
    firmware: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(adapter_module, "REENUMERATION_TIMEOUT_S", 0.01)
    with pytest.raises(AdapterError, match="not back on the bus"):
        load_firmware(firmware, bus=FakeBus(MODEL_A, ready=False, returns=False))


def test_upload_leaves_it_bare(firmware: Path) -> None:
    bus = FakeBus(MODEL_B, ready=False, uploads_needed=3)
    with pytest.raises(AdapterError, match="no firmware.*after 2 uploads"):
        load_firmware(firmware, bus=bus)


def test_upload_refuses_external_memory(tmp_path: Path) -> None:
    path = tmp_path / "big.hex"
    path.write_text(":011B4000AAFA\n:00000001FF\n")
    bus = FakeBus(MODEL_A, ready=False)
    with pytest.raises(ValueError, match="beyond the 82357A's RAM"):
        load_firmware(path, bus=bus)
    assert bus.adapter.cpucs == []


def test_two_adapters() -> None:
    bus = FakeBus(MODEL_A)
    both = [bus.adapter, FakeAdapter(MODEL_B, ready=True, address=9)]
    bus.devices = lambda: both  # type: ignore[method-assign]
    with pytest.raises(AdapterError, match="2 adapters found"):
        Agilent82357(bus=bus).open_resource(RESOURCE)
    with Agilent82357(model=MODEL_A, bus=bus) as manager:
        manager.open_resource(RESOURCE)
    assert bus.claimed == [bus.adapter]
    with pytest.raises(AdapterError, match="no 82357B found"):
        find_one = FakeBus(MODEL_A)
        Agilent82357(model=MODEL_B, bus=find_one).open_resource(RESOURCE)


def test_an_upload_waits_for_its_own_model(firmware: Path) -> None:
    bus = FakeBus(MODEL_A, ready=False)
    other = FakeAdapter(MODEL_B, ready=True, address=99)
    alone = bus.devices
    bus.devices = lambda: [other, *alone()]  # type: ignore[method-assign]
    found = load_firmware(firmware, model=MODEL_A, bus=bus)
    assert (found.model, found.state) == (MODEL_A, State.READY)


def test_no_adapter() -> None:
    bus = FakeBus(MODEL_A)
    bus.devices = list  # type: ignore[method-assign]
    with pytest.raises(AdapterError, match="no 82357A or 82357B found"):
        Agilent82357(bus=bus).open_resource(RESOURCE)


@pytest.mark.parametrize("model", MODELS)
def test_bring_up(model: Model) -> None:
    bus = FakeBus(model)
    adapter = bus.adapter
    with Agilent82357(address=3, bus=bus) as manager:
        assert adapter.register_writes == []
        resource = manager.open_resource(RESOURCE)
        assert isinstance(resource, Resource)
        assert bus.claimed == [adapter]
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
        manager.open_resource("GPIB0::12::INSTR")
        assert len(adapter.register_writes) == count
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
    assert bus.released == [adapter]
    assert adapter.unread == 0


def test_close_leaves_nobody_addressed() -> None:
    bus = FakeBus(MODEL_A)
    instrument = bus.instruments[ADDRESS] = FakeInstrument()
    instrument.output.append(b"+1\n")
    adapter = bus.adapter
    with Agilent82357(bus=bus) as manager:
        assert manager.open_resource(RESOURCE).read() == "+1\n"
        # The instrument is left addressed to talk.
        assert adapter.talker == ADDRESS
        count = len(adapter.register_writes)
    assert adapter.commands == [TO_TALK, UNADDRESS]
    assert [adapter.talker, adapter.listeners] == [None, set()]
    # Before the 9914 is put in reset, which lets go of ATN.
    assert adapter.register_writes[count : count + 2] == [
        (AUXILIARY, TAKE_CONTROL),
        (AUXILIARY, CHIP_RESET_ON),
    ]
    assert adapter.unread == 0


def test_an_untalk_nobody_takes_is_logged_at_debug_and_close_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    bus = FakeBus(MODEL_B)
    with Agilent82357(bus=bus) as manager:
        manager.open_resource(RESOURCE)
    (record,) = [r for r in caplog.records if "untalk and unlisten failed" in r.message]
    assert record.levelno == logging.DEBUG
    assert not [r for r in caplog.records if r.levelno > logging.INFO]
    adapter = bus.adapter
    assert adapter.aborts == [0]
    assert not adapter.registers[HARDWARE] & 0x01
    assert bus.released == [adapter]
    assert adapter.unread == 0


def test_an_adapter_left_up_is_unaddressed_before_its_9914_is_reset() -> None:
    bus = FakeBus(MODEL_A)
    instrument = bus.instruments[ADDRESS] = FakeInstrument()
    instrument.output.extend([b"+1\n", b"+2\n"])
    adapter = bus.adapter
    # A process that ends with no close: the adapter up, the instrument
    # addressed to talk.
    assert Agilent82357(bus=bus).open_resource(RESOURCE).read() == "+1\n"
    count = len(adapter.register_writes)
    running = adapter.registers[HARDWARE]
    assert running & 0x01
    with Agilent82357(bus=bus) as manager:
        resource = manager.open_resource(RESOURCE)
        assert adapter.commands == [TO_TALK, UNADDRESS]
        assert adapter.register_writes[count : count + 3] == [
            (AUXILIARY, TAKE_CONTROL),
            (HARDWARE, running & ~0x07),
            (HARDWARE, (running & ~0x07) | 0x01 | 0x04),
        ]
        assert resource.read() == "+2\n"
    assert adapter.unread == 0


def test_a_running_bit_read_from_a_9914_in_reset_does_not_stop_the_bring_up(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    adapter, instrument, resource = opened()
    assert resource._link is not None
    resource._link.idle()
    # As an adapter reads after idle(): the bit set, the 9914 in reset.
    adapter.registers[HARDWARE] |= 0x01
    caplog.clear()
    commands = len(adapter.commands)
    resource._link.start(DEFAULT_ADDRESS)
    assert "untalk and unlisten failed: ATN not asserted" in caplog.text
    assert not [r for r in caplog.records if r.levelno > logging.DEBUG]
    assert len(adapter.commands) == commands
    resource.write("*RST")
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
    with Agilent82357(bus=bus) as manager:
        resource = manager.open_resource(RESOURCE)
        brought_up = len(adapter.register_writes)
        assert adapter.register_writes[-1] == (AUXILIARY, REN_ON)
        resource.write("*RST")
        # Opening another resource does not bring up, nor pause, again.
        manager.open_resource("GPIB0::12::INSTR")
    # IFC is held, and then the pause, after REN and before any command.
    assert sleeps == [(0.001, brought_up - 2, 0), (0.1, brought_up, 0)]


def test_open_uploads_first(firmware: Path) -> None:
    bus = FakeBus(MODEL_B, ready=False)
    Agilent82357(firmware, bus=bus).open_resource(RESOURCE)
    assert bus.uploads == 2
    assert bus.claimed == [bus.adapter]
    assert bus.adapter.register_writes


def test_open_resource_refuses() -> None:
    manager = Agilent82357(bus=FakeBus(MODEL_A))
    with pytest.raises(ValueError, match="the adapter's own address"):
        manager.open_resource(f"GPIB0::{DEFAULT_ADDRESS}::INSTR")
    with pytest.raises(TypeError, match="unknown settings"):
        manager.open_resource(RESOURCE, chunk_size=1)
    with pytest.raises(ValueError, match="primary address 31"):
        Agilent82357(address=31, bus=FakeBus(MODEL_A))


def test_open_resource_settings() -> None:
    resource = Agilent82357(bus=FakeBus(MODEL_A)).open_resource(
        RESOURCE, read_termination="\n", write_termination="\r\n", timeout=500
    )
    assert resource.read_termination == "\n"
    assert resource.write_termination == "\r\n"
    assert resource.timeout == 500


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


def test_write_termination() -> None:
    adapter, instrument, resource = opened()
    resource.write_termination = "\n"
    assert resource.write("CF?;") == 5
    assert instrument.heard == [b"CF?;\n"]
    assert resource.write("") == 1
    resource.write_termination = ""
    assert resource.write("") == 0
    assert instrument.heard == [b"CF?;\n", b"\n"]


def test_write_to_no_listener_times_out() -> None:
    resource = Agilent82357(bus=FakeBus(MODEL_A)).open_resource(RESOURCE)
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.write("*RST")
    assert raised.value.error_code == StatusCode.error_timeout


def test_write_timeout_aborts() -> None:
    bus = FakeBus(MODEL_A)
    resource = Agilent82357(bus=bus).open_resource(RESOURCE, timeout=50)
    with pytest.raises(pyvisa.errors.VisaIOError):
        resource.write("*RST")
    assert bus.adapter.aborts == [0]
    # The aborted write's own write-end packet is taken.
    assert bus.adapter.unread == 0
    bus.instruments[ADDRESS] = instrument = FakeInstrument()
    resource.write("*CLS")
    assert instrument.heard == [b"*CLS"]


def test_an_aborted_write_with_no_write_end_packet_is_logged(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    bus = FakeBus(MODEL_A)
    resource = Agilent82357(bus=bus).open_resource(RESOURCE, timeout=50)
    monkeypatch.setattr(adapter_module, "WRITE_END_TIMEOUT_MS", WRITE_END_WAIT_MS - 1)
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.write("*RST")
    assert raised.value.error_code == StatusCode.error_timeout
    assert "no write-end packet" in caplog.text


def test_a_write_with_the_adapter_not_addressed_says_so() -> None:
    adapter, instrument, resource = opened()
    # Commands that name another talker than the adapter.
    assert resource._link is not None
    resource._link.address = DEFAULT_ADDRESS + 1
    with pytest.raises(AdapterError, match="0 of 4 bytes .* not addressed"):
        resource.write("*RST")
    assert instrument.heard == []
    assert adapter.unread == 0


def test_a_read_with_the_adapter_not_addressed_says_so() -> None:
    adapter, instrument, resource = opened()
    instrument.output.append(b"+1\n")
    assert resource._link is not None
    resource._link.address = DEFAULT_ADDRESS + 1
    with pytest.raises(AdapterError, match="0x80 .the adapter is not addressed"):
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


def test_read_longer_than_a_chunk(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agilent_82357, "READ_CHUNK", 4)
    adapter, instrument, resource = opened()
    instrument.output.append(b"0123456789")
    instrument.output.append(b"abcd")
    assert resource.read() == "0123456789"
    assert [count for count, _, _ in adapter.reads] == [4, 4, 4]
    assert adapter.commands == [TO_TALK]
    assert resource.read() == "abcd"


def test_read_bytes() -> None:
    adapter, instrument, resource = opened()
    instrument.output.extend([b"#3", b"abcdef"])
    assert resource.read_bytes(5) == b"#3abc"
    assert adapter.reads == [(5, NO_ADDRESS, 0), (3, NO_ADDRESS, 0)]
    assert resource.read_bytes(3) == b"def"
    assert resource.read_bytes(0) == b""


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


def test_a_transfer_that_times_out_part_way_is_a_timeout(clock: Clock) -> None:
    adapter, instrument, resource = opened()
    adapter.elapse = clock.elapse
    adapter.late_part = 4
    # Its fourth byte would read as flags saying an end character.
    instrument.output.append(b"+12\n345\n")
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.read()
    assert raised.value.error_code == StatusCode.error_timeout
    assert adapter.aborts == [FLUSH]
    assert adapter.register_writes[-1] == (AUXILIARY, TAKE_CONTROL)
    assert adapter.unread == 0
    adapter.late_part = 0
    instrument.output.append(b"next\n")
    assert resource.read() == "next\n"


def test_a_whole_reply_whose_transfer_ends_late_is_taken(clock: Clock) -> None:
    adapter, instrument, resource = opened()
    adapter.elapse = clock.elapse
    adapter.ends_late = True
    instrument.output.append(b"+1.5\n")
    assert resource.read() == "+1.5\n"
    # Nothing was left to abort: asked to flush, then aborted outright.
    assert adapter.aborts == [FLUSH, 0]
    assert adapter.register_writes[-1] == (AUXILIARY, TAKE_CONTROL)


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
    # No instrument is there, so the write never completes.
    resource.address = ADDRESS + 1
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.write("to nobody listening")
    assert raised.value.error_code == StatusCode.error_timeout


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
    monkeypatch: pytest.MonkeyPatch, act: Callable[[GpibResource], object]
) -> None:
    adapter, _, resource = opened()

    def no_bulk_out(*args: object, **kwargs: object) -> int:
        raise usb.core.USBTimeoutError("timed out")

    monkeypatch.setattr(adapter, "write", no_bulk_out)
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        act(resource)
    assert raised.value.error_code == StatusCode.error_timeout


def test_a_bring_up_that_fails_gives_up_the_device(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = FakeBus(MODEL_A)

    def no_bulk_out(*args: object, **kwargs: object) -> int:
        raise usb.core.USBError("Pipe error")

    monkeypatch.setattr(bus.adapter, "write", no_bulk_out)
    manager = Agilent82357(bus=bus)
    with pytest.raises(usb.core.USBError):
        manager.open_resource(RESOURCE)
    assert bus.claimed == bus.released == [bus.adapter]
    monkeypatch.undo()
    assert manager.open_resource(RESOURCE).address == ADDRESS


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


@pytest.mark.parametrize("timeout", [0.0, -1.0, float("inf"), float("nan")])
def test_unbounded_timeout_refused(timeout: float) -> None:
    _, _, resource = opened()
    resource.timeout = timeout
    with pytest.raises(ValueError, match="not a finite positive number"):
        resource.read()


def test_clear() -> None:
    adapter, instrument, resource = opened()
    instrument.output.append(b"stale")
    resource.clear()
    assert adapter.commands == [TO_LISTEN + bytes([SELECTED_DEVICE_CLEAR])]
    assert instrument.clears == 1
    assert adapter.sent == []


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
    bus = FakeBus(MODEL_A)
    # Another instrument takes the commands; none is at ADDRESS.
    bus.instruments[ADDRESS + 1] = FakeInstrument()
    resource = Agilent82357(bus=bus).open_resource(RESOURCE)
    with pytest.raises(pyvisa.errors.VisaIOError) as raised:
        resource.read_stb()
    assert raised.value.error_code == StatusCode.error_timeout
    adapter = bus.adapter
    assert adapter.commands == [POLL, END_POLL]
    assert adapter.aborts == [FLUSH]
    assert not adapter.serial_poll
    assert adapter.unread == 0


def test_closed_resource() -> None:
    adapter, _, resource = opened()
    resource.close()
    with pytest.raises(AdapterError, match="GPIB address 11: closed"):
        resource.write("*RST")
    assert adapter.commands == []


def test_adapter_error_code() -> None:
    adapter, _, resource = opened()
    adapter.write = lambda endpoint, data, timeout=None: len(data)  # type: ignore[method-assign]
    adapter._bulk_in.append(bytes([0xFB, 3]))
    with pytest.raises(AdapterError, match=r"error 3 \(invalid register\)"):
        resource.write("*RST")
    adapter._bulk_in.append(bytes([0x00, 0]))
    with pytest.raises(AdapterError, match="command 0x04 answered 00 00"):
        resource.write("*RST")


def scpi_on_gpib(scpi: FakeResource) -> FakeInstrument:
    """A fake SCPI instrument as an instrument on the fake GPIB."""

    def answer(message: bytes) -> bytes | None:
        scpi.write(message.decode())
        return scpi.output.popleft().encode() + b"\n" if scpi.output else None

    instrument = FakeInstrument(answer)
    instrument.clear = scpi.clear  # type: ignore[method-assign]
    return instrument


@pytest.mark.parametrize("model", MODELS)
def test_scpi_instrument_end_to_end(model: Model, firmware: Path) -> None:
    bus = FakeBus(model, ready=False)
    scpi = FakeResource(idn="HEWLETT-PACKARD,34401A,0,11-5-2")
    scpi.errors.append('-113,"Undefined header"')
    bus.instruments[ADDRESS] = scpi_on_gpib(scpi)
    with (
        Agilent82357(firmware, bus=bus) as manager,
        ScpiInstrument(manager, RESOURCE) as instrument,
    ):
        assert instrument.inst is not None
        assert instrument.inst.timeout == ScpiInstrument.TIMEOUT_S * MS_PER_S
        assert scpi.clears == 2
        assert scpi.written == ["SYST:ERR?", "SYST:ERR?", "*CLS"]
        assert instrument.identity() == "HEWLETT-PACKARD,34401A,0,11-5-2"
        instrument.set("VOLT:RANG 10")
        assert instrument.query("VOLT:RANG?") == "10"
        scpi.silent.add("READ?")
        with pytest.raises(TimeoutError, match="GPIB0::11::INSTR: READ?"):
            instrument.query("READ?")
        instrument.settle()
        assert instrument.identity() == "HEWLETT-PACKARD,34401A,0,11-5-2"
    assert bus.adapter.unread == 0
    assert bus.released[-1] is bus.adapter


def test_main_find(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bus = FakeBus(MODEL_B, ready=False)
    monkeypatch.setattr(adapter_module, "LibusbBus", lambda: bus)
    assert main(["find"]) == 0
    assert capsys.readouterr().out == (
        f"no board yet: 82357B, no firmware, USB bus 1 port 1 address {FIRST_ADDRESS}\n"
    )
    # Ready adapters have the default numbering's board numbers: by serial
    # number, then those with none of their own by port.
    bus.add(MODEL_A, serial="MY5")
    bus.add(MODEL_B, serial=PLACEHOLDER_SERIAL)
    bus.add(MODEL_B, serial="MY3")
    bus.add(MODEL_A, serial=None)
    assert main(["find"]) == 0
    printed = capsys.readouterr()
    assert printed.out.splitlines() == [
        "no board yet: 82357B, no firmware, USB bus 1 port 1 address 5",
        "GPIB1: 82357A, ready, serial MY5, USB bus 1 port 2 address 6",
        f"GPIB2: 82357B, ready, serial US12345678 {PLACEHOLDER}, {AT_PORT_3}",
        "GPIB0: 82357B, ready, serial MY3, USB bus 1 port 4 address 8",
        "GPIB3: 82357A, ready, serial not read, USB bus 1 port 5 address 9",
    ]
    assert "they may change when the others have it" in printed.err
    assert bus.uploads == 0
    monkeypatch.setattr(bus, "devices", list)
    assert main(["find"]) == 1
    assert "no 82357A or 82357B found" in capsys.readouterr().err


def test_main_load_firmware(
    firmware: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bus = FakeBus(MODEL_B, ready=False)
    monkeypatch.setattr(adapter_module, "LibusbBus", lambda: bus)
    assert main(["load-firmware", str(tmp_path / "absent.hex")]) == 1
    assert "linux-gpib distributes it" in capsys.readouterr().err
    monkeypatch.setenv(FIRMWARE_VARIABLE, str(tmp_path / "absent.hex"))
    assert main(["load-firmware"]) == 1
    assert "absent.hex" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["load-firmware", "--model", "82357B", str(firmware)])
    capsys.readouterr()
    assert main(["load-firmware", str(firmware)]) == 0
    assert capsys.readouterr().out == (
        f"82357B, ready, serial {FIRST_SERIAL}, USB bus 1 port 1"
        f" address {FIRST_ADDRESS + 2}\n"
    )
    assert main(["load-firmware"]) == 0
    printed = capsys.readouterr()
    assert (printed.out, printed.err) == ("", "no adapter is without firmware\n")
    monkeypatch.setattr(bus, "devices", list)
    assert main(["load-firmware"]) == 1
    assert "no 82357A or 82357B found" in capsys.readouterr().err


def test_main_load_firmware_uploads_to_every_adapter_without_it(
    firmware: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bus = FakeBus(MODEL_B, serial="MY2", ready=False)
    ready = bus.add(MODEL_B, serial="MY3")
    other = bus.add(MODEL_A, serial="MY1", ready=False)
    monkeypatch.setattr(adapter_module, "LibusbBus", lambda: bus)
    monkeypatch.delenv(FIRMWARE_VARIABLE, raising=False)
    # One model's file is not uploaded to the other model.
    assert main(["load-firmware", str(firmware)]) == 1
    assert "is one model's firmware, and adapters of both" in capsys.readouterr().err
    assert (bus.uploads, other.uploads) == (0, 0)
    # The package's own files, each model its own.
    assert main(["load-firmware"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "82357B, ready, serial MY2, USB bus 1 port 1 address 9",
        "82357A, ready, serial MY1, USB bus 1 port 3 address 10",
    ]
    assert (bus.uploads, ready.uploads, other.uploads) == (2, 0, 1)
    assert bus.history[0].ram != other.history[0].ram


def test_main_query(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bus = FakeBus(MODEL_A, serial="MY2")
    scpi = FakeResource(idn="HP8560E,002,H03")
    bus.instruments[ADDRESS] = scpi_on_gpib(scpi)
    monkeypatch.setattr(highlevel, "LibusbBus", lambda: bus)
    # pyvisa keeps one library for each library path.
    monkeypatch.setattr(VisaLibraryBase, "_registry", WeakValueDictionary())
    monkeypatch.delenv(BOARDS_VARIABLE, raising=False)
    assert main(["query", str(ADDRESS), "*IDN?"]) == 0
    assert capsys.readouterr().out == "HP8560E,002,H03\n"
    assert scpi.written == ["*IDN?"]
    assert scpi.clears == 0
    assert bus.released == [bus.adapter]
    scpi.silent.add("ID?;")
    assert main(["query", "--timeout", "0.05", str(ADDRESS), "ID?;"]) == 1
    assert "GPIB0 address 11: 'ID?;' not answered in 0.05 s" in capsys.readouterr().err
    assert main(["query", "--timeout", "0.05", "5", "ID?;"]) == 1
    assert "GPIB0 address 5: 'ID?;' not taken in 0.05 s" in capsys.readouterr().err
    assert main(["query", "31", "*IDN?"]) == 1
    assert "primary address 31" in capsys.readouterr().err
    assert main(["query", "--board", "1", str(ADDRESS), "*IDN?"]) == 1
    assert "no adapter is GPIB1.  Found: GPIB0: 82357A" in capsys.readouterr().err
    # A second adapter, with an earlier serial number, is board 0.
    other = bus.add(MODEL_B, serial="MY1", ready=False)
    other.instruments[ADDRESS] = scpi_on_gpib(FakeResource(idn="KEITHLEY,2015"))
    assert main(["query", str(ADDRESS), "*IDN?"]) == 0
    assert capsys.readouterr().out == "KEITHLEY,2015\n"
    assert main(["query", "--board", "1", str(ADDRESS), "*IDN?"]) == 0
    assert capsys.readouterr().out == "HP8560E,002,H03\n"
    monkeypatch.setenv(BOARDS_VARIABLE, "GPIB5=MY2")
    assert main(["query", "--board", "5", str(ADDRESS), "*IDN?"]) == 0
    assert capsys.readouterr().out == "HP8560E,002,H03\n"
    # By serial number, whatever the variable assigns.
    assert main(["query", "--serial", "MY1", str(ADDRESS), "*IDN?"]) == 0
    assert capsys.readouterr().out == "KEITHLEY,2015\n"
    assert main(["query", "--serial", "MY2", "--timeout", "0.05", "5", "X"]) == 1
    assert "serial MY2 address 5: 'X' not taken" in capsys.readouterr().err
    assert main(["query", "--serial", "MY9", str(ADDRESS), "*IDN?"]) == 1
    assert "no adapter is GPIB0 (serial number MY9)" in capsys.readouterr().err
    assert main(["query", "--serial", PLACEHOLDER_SERIAL, "22", "*IDN?"]) == 1
    assert "is not an adapter's own serial number" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["query", "--serial", "MY1", "--board", "1", "22", "*IDN?"])
    assert "not allowed with argument" in capsys.readouterr().err
    monkeypatch.setenv(BOARDS_VARIABLE, "MY2")
    assert main(["query", str(ADDRESS), "*IDN?"]) == 1
    assert "'MY2' is not a board assignment" in capsys.readouterr().err


def test_write_raw_sends_bytes_as_they_are_with_no_termination() -> None:
    adapter, instrument, resource = opened()
    resource.write_termination = "\n"
    block = b"#A\x00\x02\x0a\x0d"
    assert resource.write_raw(block) == len(block)
    assert adapter.sent == [(block, True)]
    assert instrument.heard == [block]


@pytest.mark.parametrize("model", MODELS)
def test_the_firmware_the_package_comes_with_parses_and_fits_its_model(
    model: Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(FIRMWARE_VARIABLE, raising=False)
    # Raises for a record beyond the model's RAM.
    records = adapter_module.firmware_records(model, None)
    assert sum(len(record.data) for record in records) > 1000
    assert max(r.address + len(r.data) for r in records) <= model.ram_end
