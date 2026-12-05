"""The pyvisa backend, through pyvisa's own resource manager and resources,
on the fake adapter."""

import gc
import threading
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

import pytest
import pyvisa
from pyvisa import constants
from pyvisa.constants import (
    AccessModes,
    InterfaceType,
    LineState,
    RENLineOperation,
    ResourceAttribute,
    StatusCode,
)
from pyvisa.errors import InvalidSession, VisaIOError
from pyvisa.highlevel import VisaLibraryBase, get_wrapper_class, list_backends
from pyvisa.resources import GPIBInstrument, GPIBInterface
from usb.core import USBError

import pyvisa_agilent82357
from pyvisa_agilent82357 import adapter as adapter_module
from pyvisa_agilent82357 import highlevel
from pyvisa_agilent82357.adapter import (
    BULK_IN,
    DEFAULT_ADDRESS,
    MODEL_A,
    MODEL_B,
    PLACEHOLDER_SERIAL,
    REPLY_BLOCK,
    AdapterError,
    State,
    find_adapters,
)
from pyvisa_agilent82357.highlevel import (
    BOARDS_VARIABLE,
    BY_SERIAL,
    IMMEDIATE_TIMEOUT_MS,
    INFINITE_TIMEOUT_MS,
    Agilent82357Library,
    board_order,
    number_boards,
    parse_boards,
)
from pyvisa_agilent82357.testing import (
    AUXILIARY,
    GO_TO_LOCAL,
    GROUP_EXECUTE_TRIGGER,
    HARDWARE,
    INTERFACE_CLEAR,
    LISTEN,
    LOCAL_LOCKOUT,
    READ_UNTIL_CHARACTER,
    SELECTED_DEVICE_CLEAR,
    SERIAL_POLL_DISABLE,
    SERIAL_POLL_ENABLE,
    TAKE_CONTROL,
    TALK,
    UNLISTEN,
    UNTALK,
    WRITE_REGISTERS,
    FakeAdapter,
    FakeBus,
    FakeInstrument,
    installed,
)

BACKEND = "@agilent82357"
# The instrument's primary address, and its resource on board 0.
ADDRESS = 22
RESOURCE = f"GPIB0::{ADDRESS}::INSTR"
# Bus commands that address the instrument to listen, and to talk.
TO_LISTEN = bytes([UNLISTEN, TALK | DEFAULT_ADDRESS, LISTEN | ADDRESS])
TO_TALK = bytes([UNLISTEN, LISTEN | DEFAULT_ADDRESS, TALK | ADDRESS])
# The register holding the adapter's own address.
ADDRESS_REG = 4
# The firmware's registers and values an idled adapter is checked by.
LEDS = 0x0B
PROTOCOL = 0x0D
CHIP_RESET_ON = 0x80
HW_9914_RUNNING = 0x01


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter_module, "REENUMERATION_POLL_S", 0.0)
    monkeypatch.setattr(adapter_module, "INTERFACE_CLEAR_S", 0.0)
    monkeypatch.setattr(adapter_module, "BUS_SETTLE_S", 0.0)
    monkeypatch.delenv(BOARDS_VARIABLE, raising=False)
    # pyvisa keeps one library, and its manager, for each library path.
    monkeypatch.setattr(VisaLibraryBase, "_registry", WeakValueDictionary())


@pytest.fixture
def usb() -> Iterator[FakeBus]:
    """A fake USB bus with a ready 82357B, serial MY2, and an instrument
    at ADDRESS on its GPIB."""
    bus = FakeBus(MODEL_B, serial="MY2")
    bus.instruments[ADDRESS] = FakeInstrument()
    with installed(bus):
        yield bus


def test_the_testing_example() -> None:
    bus = FakeBus(MODEL_B)
    bus.instruments[22] = FakeInstrument(lambda message: b"ACME,1\n")
    with installed(bus):
        manager = pyvisa.ResourceManager("@agilent82357")
        try:
            instrument = manager.open_resource("GPIB0::22::INSTR")
            assert isinstance(instrument, GPIBInstrument)
            assert instrument.query("*IDN?") == "ACME,1\n"
        finally:
            manager.close()
    assert bus.instruments[22].heard == [b"*IDN?\r\n"]
    # The real bus again.
    assert isinstance(adapter_module.LibusbBus, type)


@contextmanager
def manager(boards: str = "") -> Iterator[pyvisa.ResourceManager]:
    opened = pyvisa.ResourceManager(boards + BACKEND)
    try:
        yield opened
    finally:
        opened.close()


@pytest.fixture
def rm(usb: FakeBus) -> Iterator[pyvisa.ResourceManager]:
    with manager() as opened:
        yield opened


@pytest.fixture
def instrument(rm: pyvisa.ResourceManager) -> GPIBInstrument:
    resource = rm.open_resource(RESOURCE, write_termination="")
    assert isinstance(resource, GPIBInstrument)
    return resource


@pytest.fixture
def interface(rm: pyvisa.ResourceManager) -> GPIBInterface:
    resource = rm.open_resource("GPIB0::INTFC")
    assert isinstance(resource, GPIBInterface)
    return resource


def status_of(raised: pytest.ExceptionInfo[VisaIOError]) -> int:
    return raised.value.error_code


def debug_info() -> dict[str, Any]:
    info = Agilent82357Library.get_debug_info()
    assert isinstance(info, dict)
    return info


def ren(resource: GPIBInstrument | GPIBInterface) -> LineState:
    return resource.remote_enabled


def test_pyvisa_finds_the_backend(usb: FakeBus) -> None:
    assert pyvisa_agilent82357.WRAPPER_CLASS is Agilent82357Library
    assert get_wrapper_class("agilent82357") is Agilent82357Library
    assert "agilent82357" in list_backends()
    assert debug_info()[BOARDS_VARIABLE] == "not set"
    pyproject = Path(__file__).parents[1] / "pyproject.toml"
    project = tomllib.loads(pyproject.read_text())["project"]
    assert debug_info()["Version"] == project["version"]
    with manager() as rm:
        assert isinstance(rm.visalib, Agilent82357Library)
        assert rm.visalib.library_path == BY_SERIAL
        assert pyvisa.ResourceManager(BACKEND) is rm
        # Nothing is looked for until a resource is.
        assert usb.claimed == []


def test_write_read_and_query(usb: FakeBus, instrument: GPIBInstrument) -> None:
    device = usb.instruments[ADDRESS]
    device.answer = lambda message: b"KEITHLEY,2015\n" if message == b"*IDN?" else None
    assert instrument.write("*RST") == 4
    assert usb.adapter.commands == [TO_LISTEN]
    assert usb.adapter.sent == [(b"*RST", True)]
    assert instrument.query("*IDN?") == "KEITHLEY,2015\n"
    assert usb.adapter.commands == [TO_LISTEN, TO_LISTEN, TO_TALK]
    assert instrument.last_status == StatusCode.success
    instrument.write_termination = "\r\n"
    instrument.write("*CLS")
    assert device.heard == [b"*RST", b"*IDN?", b"*CLS\r\n"]
    assert instrument.write("") == 2
    assert usb.adapter.unread == 0


def test_an_empty_write_sends_nothing(usb: FakeBus, instrument: GPIBInstrument) -> None:
    assert instrument.write_raw(b"") == 0
    assert usb.adapter.commands == []


def test_read_termination_ends_the_read(
    usb: FakeBus, instrument: GPIBInstrument
) -> None:
    usb.instruments[ADDRESS].output.append(b"+1.5\n+2.5\n")
    instrument.read_termination = "\n"
    assert instrument.read() == "+1.5"
    assert instrument.last_status == StatusCode.success_termination_character_read
    (_, flags, character), *_ = usb.adapter.reads
    assert (flags & READ_UNTIL_CHARACTER, character) == (READ_UNTIL_CHARACTER, 0x0A)
    assert instrument.read() == "+2.5"
    instrument.read_termination = None
    usb.instruments[ADDRESS].output.append(b"+3.5\n")
    assert instrument.read_raw() == b"+3.5\n"
    assert not usb.adapter.reads[-1][1] & READ_UNTIL_CHARACTER


def test_a_message_longer_than_a_read_goes_on_without_addressing(
    usb: FakeBus, instrument: GPIBInstrument
) -> None:
    usb.instruments[ADDRESS].output.extend([b"0123456789", b"next"])
    instrument.chunk_size = 4
    assert instrument.read_raw() == b"0123456789"
    assert [size for size, _, _ in usb.adapter.reads] == [4, 4, 4]
    assert usb.adapter.commands == [TO_TALK]
    # A read after the message's end addresses again.
    assert instrument.read_raw() == b"next"
    assert usb.adapter.commands == [TO_TALK, TO_TALK]
    assert usb.adapter.unread == 0


def test_another_operation_between_reads_of_a_message_addresses_again(
    usb: FakeBus, instrument: GPIBInstrument
) -> None:
    usb.instruments[ADDRESS].output.append(b"0123456789")
    assert instrument.read_bytes(4) == b"0123"
    assert instrument.last_status == StatusCode.success_max_count_read
    instrument.control_ren(RENLineOperation.asrt)
    assert instrument.read_bytes(6) == b"456789"
    assert usb.adapter.commands == [TO_TALK, TO_TALK]


def test_another_session_s_read_addresses_for_itself(
    usb: FakeBus, rm: pyvisa.ResourceManager, instrument: GPIBInstrument
) -> None:
    other_device = usb.instruments[9] = FakeInstrument()
    other = rm.open_resource("GPIB0::9::INSTR")
    assert isinstance(other, GPIBInstrument)
    usb.instruments[ADDRESS].output.append(b"0123456789")
    other_device.output.append(b"other")
    assert instrument.read_bytes(4) == b"0123"
    assert other.read_raw() == b"other"
    assert usb.adapter.commands[-1] == bytes(
        [UNLISTEN, LISTEN | DEFAULT_ADDRESS, TALK | 9]
    )


def test_another_session_s_failed_addressing_ends_a_read_going_on(
    usb: FakeBus,
    rm: pyvisa.ResourceManager,
    instrument: GPIBInstrument,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usb.instruments[9] = FakeInstrument()
    other = rm.open_resource("GPIB0::9::INSTR")
    assert isinstance(other, GPIBInstrument)
    usb.instruments[ADDRESS].output.append(b"0123456789")
    assert instrument.read_bytes(4) == b"0123"
    write = usb.adapter.write
    to_talk_9 = bytes([UNLISTEN, LISTEN | DEFAULT_ADDRESS, TALK | 9])

    def failing(endpoint: int, data: bytes, timeout: int | None = None) -> int:
        # The other session's talk address, which may yet reach the bus.
        if data.endswith(to_talk_9):
            raise USBError("Pipe error")
        return write(endpoint, data, timeout)

    monkeypatch.setattr(usb.adapter, "write", failing)
    with pytest.raises(USBError):
        other.read_raw()
    monkeypatch.setattr(usb.adapter, "write", write)
    assert instrument.read_bytes(6) == b"456789"
    assert usb.adapter.commands == [TO_TALK, TO_TALK]


def test_read_bytes_reads_across_messages(
    usb: FakeBus, instrument: GPIBInstrument
) -> None:
    usb.instruments[ADDRESS].output.extend([b"abc", b"defgh"])
    assert instrument.read_bytes(6) == b"abcdef"
    assert instrument.read_bytes(2) == b"gh"
    assert instrument.last_status == StatusCode.success


def test_a_read_larger_than_the_link_s_chunk(
    usb: FakeBus, instrument: GPIBInstrument, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(highlevel, "READ_CHUNK", 4)
    usb.instruments[ADDRESS].output.append(b"0123456789")
    assert instrument.read_bytes(10) == b"0123456789"
    assert [size for size, _, _ in usb.adapter.reads] == [4, 4, 2]
    assert usb.adapter.commands == [TO_TALK]


def test_write_raw_and_send_end(usb: FakeBus, instrument: GPIBInstrument) -> None:
    block = b"#A\x00\x02\x0a\x0d"
    assert instrument.send_end is True
    assert instrument.write_raw(block) == len(block)
    instrument.send_end = False
    assert instrument.send_end is False
    instrument.write_raw(b"more")
    assert usb.adapter.sent == [(block, True), (b"more", False)]


def test_clear_is_a_selected_device_clear(
    usb: FakeBus, instrument: GPIBInstrument
) -> None:
    usb.instruments[ADDRESS].output.append(b"stale")
    instrument.clear()
    assert usb.adapter.commands == [TO_LISTEN + bytes([SELECTED_DEVICE_CLEAR])]
    assert usb.instruments[ADDRESS].clears == 1


def test_read_stb_is_a_serial_poll(usb: FakeBus, instrument: GPIBInstrument) -> None:
    usb.instruments[ADDRESS].status_byte = 0x51
    assert instrument.read_stb() == 0x51
    assert instrument.stb == 0x11
    assert usb.adapter.commands[:2] == [
        bytes(
            [
                UNLISTEN,
                LISTEN | DEFAULT_ADDRESS,
                SERIAL_POLL_ENABLE,
                TALK | ADDRESS,
            ]
        ),
        bytes([SERIAL_POLL_DISABLE, UNTALK]),
    ]


def test_assert_trigger_is_a_group_execute_trigger(
    usb: FakeBus, instrument: GPIBInstrument
) -> None:
    instrument.assert_trigger()
    assert usb.adapter.commands == [TO_LISTEN + bytes([GROUP_EXECUTE_TRIGGER])]
    assert usb.instruments[ADDRESS].triggers == 1
    with pytest.raises(VisaIOError) as raised:
        instrument.visalib.assert_trigger(
            instrument.session, constants.TriggerProtocol.on
        )
    assert status_of(raised) == StatusCode.error_nonsupported_operation


def test_a_read_with_nothing_to_read_is_pyvisa_s_timeout(
    usb: FakeBus, instrument: GPIBInstrument
) -> None:
    with pytest.raises(VisaIOError) as raised:
        instrument.read()
    assert status_of(raised) == StatusCode.error_timeout
    assert instrument.last_status == StatusCode.error_timeout
    assert usb.adapter.aborts == [1]
    usb.instruments[ADDRESS].output.append(b"+1\n")
    assert instrument.read() == "+1\n"
    assert usb.adapter.unread == 0


def test_a_write_nobody_takes_is_pyvisa_s_timeout(
    usb: FakeBus, rm: pyvisa.ResourceManager
) -> None:
    nobody = rm.open_resource("GPIB0::5::INSTR")
    assert isinstance(nobody, GPIBInstrument)
    with pytest.raises(VisaIOError) as raised:
        nobody.write("*RST")
    assert status_of(raised) == StatusCode.error_timeout
    with pytest.raises(VisaIOError) as raised:
        nobody.read_stb()
    assert status_of(raised) == StatusCode.error_timeout
    assert usb.adapter.unread == 0


@pytest.mark.parametrize(
    ("timeout", "said", "waited_ms"),
    [
        (2500, 2500, 2500),
        (None, float("inf"), INFINITE_TIMEOUT_MS),
        (float("inf"), float("inf"), INFINITE_TIMEOUT_MS),
        (0, 0, IMMEDIATE_TIMEOUT_MS),
        (0.5, 0, IMMEDIATE_TIMEOUT_MS),
    ],
)
def test_the_timeout_bounds_each_usb_transfer(
    usb: FakeBus,
    instrument: GPIBInstrument,
    monkeypatch: pytest.MonkeyPatch,
    timeout: float | None,
    said: float,
    waited_ms: int,
) -> None:
    assert instrument.timeout == 2000
    instrument.timeout = timeout  # type: ignore[assignment]
    assert instrument.timeout == said
    # The timeout of each bulk-in transfer for a bus read's reply.
    waits: list[int | None] = []
    read = usb.adapter.read

    def reading(endpoint: int, size: int, timeout: int | None = None) -> Any:
        if endpoint == BULK_IN and size >= REPLY_BLOCK:
            waits.append(timeout)
        return read(endpoint, size, timeout)

    monkeypatch.setattr(usb.adapter, "read", reading)
    usb.instruments[ADDRESS].output.append(b"+1\n")
    assert instrument.read() == "+1\n"
    assert waits == [waited_ms]


def test_attributes_of_an_instrument(instrument: GPIBInstrument) -> None:
    assert instrument.resource_name == RESOURCE
    assert instrument.resource_class == "INSTR"
    assert instrument.interface_type == InterfaceType.gpib
    assert instrument.interface_number == 0
    assert instrument.primary_address == ADDRESS
    assert instrument.secondary_address == constants.VI_NO_SEC_ADDR
    assert ren(instrument) == LineState.asserted
    assert instrument.io_protocol == constants.IOProtocol.normal
    assert instrument.lock_state == AccessModes.no_lock
    assert "GPIB0 (82357B, ready, serial MY2" in instrument.get_visa_attribute(
        ResourceAttribute.interface_instrument_name
    )
    assert instrument.get_visa_attribute(ResourceAttribute.termchar) == 0x0A
    assert instrument.get_visa_attribute(ResourceAttribute.suppress_end_enabled) == 0
    info = instrument.resource_info
    assert (info.interface_board_number, info.resource_name) == (0, RESOURCE)


@pytest.mark.parametrize(
    ("attribute", "state", "status"),
    [
        # What it already is.
        (ResourceAttribute.io_prot, constants.IOProtocol.normal, StatusCode.success),
        (ResourceAttribute.suppress_end_enabled, False, StatusCode.success),
        (ResourceAttribute.termchar, 0x0D, StatusCode.success),
        # A value it cannot have.
        (
            ResourceAttribute.suppress_end_enabled,
            True,
            StatusCode.error_nonsupported_attribute_state,
        ),
        (
            ResourceAttribute.gpib_primary_address,
            3,
            StatusCode.error_nonsupported_attribute_state,
        ),
        (
            ResourceAttribute.termchar,
            256,
            StatusCode.error_nonsupported_attribute_state,
        ),
        (
            ResourceAttribute.timeout_value,
            -1,
            StatusCode.error_nonsupported_attribute_state,
        ),
        # Read only.
        (ResourceAttribute.interface_number, 1, StatusCode.error_attribute_read_only),
        (ResourceAttribute.gpib_ren_state, 1, StatusCode.error_attribute_read_only),
        # Not supported here, not an INSTR's, and not an attribute.
        (
            ResourceAttribute.gpib_readdress_enabled,
            True,
            StatusCode.error_nonsupported_attribute,
        ),
        (
            ResourceAttribute.asrl_baud_rate,
            9600,
            StatusCode.error_nonsupported_attribute,
        ),
        (0x3FFF9999, 1, StatusCode.error_nonsupported_attribute),
    ],
)
def test_setting_an_attribute(
    instrument: GPIBInstrument, attribute: ResourceAttribute, state: Any, status: int
) -> None:
    if status == StatusCode.success:
        assert instrument.set_visa_attribute(attribute, state) == status
        assert instrument.get_visa_attribute(attribute) == state
    else:
        with pytest.raises(VisaIOError) as raised:
            instrument.set_visa_attribute(attribute, state)
        assert status_of(raised) == status
        assert RESOURCE in str(raised.value)


@pytest.mark.parametrize(
    "attribute",
    [
        ResourceAttribute.gpib_readdress_enabled,
        ResourceAttribute.gpib_unadress_enable,
        ResourceAttribute.dma_allow_enabled,
        ResourceAttribute.gpib_cic_state,
        ResourceAttribute.asrl_baud_rate,
        0x3FFF9999,
    ],
)
def test_an_attribute_that_is_not_supported(
    instrument: GPIBInstrument, attribute: ResourceAttribute
) -> None:
    with pytest.raises(VisaIOError) as raised:
        instrument.get_visa_attribute(attribute)
    assert status_of(raised) == StatusCode.error_nonsupported_attribute
    assert instrument.last_status == StatusCode.error_nonsupported_attribute


def test_what_is_not_supported_says_so(instrument: GPIBInstrument) -> None:
    for act in (
        lambda: instrument.wait_for_srq(10),
        instrument.lock_excl,
        instrument.unlock,
        lambda: instrument.visalib.gpib_send_ifc(instrument.session),
        lambda: instrument.visalib.gpib_command(instrument.session, b"\x3f"),
    ):
        with pytest.raises(VisaIOError) as raised:
            act()
        assert status_of(raised) == StatusCode.error_nonsupported_operation
    with pytest.raises(VisaIOError, match="a read of 0 bytes") as raised:
        instrument.visalib.read(instrument.session, 0)
    assert status_of(raised) == StatusCode.error_nonsupported_operation


def test_control_ren_on_an_instrument(usb: FakeBus, instrument: GPIBInstrument) -> None:
    adapter, device = usb.adapter, usb.instruments[ADDRESS]
    assert adapter.ren
    instrument.control_ren(RENLineOperation.address_gtl)
    assert adapter.commands == [TO_LISTEN + bytes([GO_TO_LOCAL])]
    assert (device.locals, adapter.ren) == (1, True)
    instrument.control_ren(RENLineOperation.deassert_gtl)
    assert (device.locals, adapter.ren) == (2, False)
    assert ren(instrument) == LineState.unasserted
    instrument.control_ren(RENLineOperation.asrt_address)
    assert (adapter.ren, adapter.commands[-1]) == (True, TO_LISTEN)
    assert ren(instrument) == LineState.asserted
    instrument.control_ren(RENLineOperation.deassert)
    assert not adapter.ren
    count = len(adapter.commands)
    instrument.control_ren(RENLineOperation.asrt)
    assert (adapter.ren, len(adapter.commands)) == (True, count)
    instrument.control_ren(RENLineOperation.asrt_address_llo)
    assert adapter.commands[-2:] == [bytes([LOCAL_LOCKOUT]), TO_LISTEN]
    instrument.control_ren(RENLineOperation.asrt_llo)
    assert adapter.lockouts == 2
    with pytest.raises(VisaIOError) as raised:
        instrument.control_ren(99)
    assert status_of(raised) == StatusCode.error_invalid_mode


def test_an_interface(usb: FakeBus, interface: GPIBInterface) -> None:
    adapter = usb.adapter
    assert interface.resource_name == "GPIB0::INTFC"
    assert interface.interface_number == 0
    assert interface.is_controller_in_charge
    assert interface.is_system_controller
    assert interface.primary_address == DEFAULT_ADDRESS
    assert adapter.interface_clears == 1
    interface.send_ifc()
    assert adapter.interface_clears == 2
    interface.control_ren(RENLineOperation.deassert)
    assert not adapter.ren
    assert ren(interface) == LineState.unasserted
    interface.control_ren(RENLineOperation.asrt_llo)
    assert (adapter.ren, adapter.lockouts) == (True, 1)
    interface.control_ren(RENLineOperation.asrt)
    for mode in (RENLineOperation.address_gtl, RENLineOperation.asrt_address):
        with pytest.raises(VisaIOError) as raised:
            interface.control_ren(mode)
        assert status_of(raised) == StatusCode.error_nonsupported_operation
    for act in (interface.clear, interface.read_stb, interface.assert_trigger):
        with pytest.raises(VisaIOError) as raised:
            act()
        assert status_of(raised) == StatusCode.error_nonsupported_operation
    with pytest.raises(VisaIOError) as raised:
        interface.get_visa_attribute(ResourceAttribute.gpib_atn_state)
    assert status_of(raised) == StatusCode.error_nonsupported_attribute


def test_an_interface_sends_commands_and_data(
    usb: FakeBus, interface: GPIBInterface
) -> None:
    adapter, device = usb.adapter, usb.instruments[ADDRESS]
    assert interface.send_command(TO_LISTEN) == (len(TO_LISTEN), StatusCode.success)
    assert interface.send_command(b"") == (0, StatusCode.success)
    assert adapter.commands == [TO_LISTEN]
    interface.write_termination = ""
    interface.write("*IDN?")
    assert device.heard == [b"*IDN?"]
    device.output.append(b"KEITHLEY\n")
    interface.send_command(TO_TALK)
    assert interface.read() == "KEITHLEY\n"
    # Its writes and reads address nobody.
    assert adapter.commands == [TO_LISTEN, TO_TALK]


def test_group_execute_trigger(
    usb: FakeBus,
    rm: pyvisa.ResourceManager,
    interface: GPIBInterface,
    instrument: GPIBInstrument,
) -> None:
    other_device = usb.instruments[9] = FakeInstrument()
    idle = usb.instruments[10] = FakeInstrument()
    other = rm.open_resource("GPIB0::9::INSTR")
    assert isinstance(other, GPIBInstrument)
    interface.group_execute_trigger(instrument, other)
    assert usb.adapter.commands == [
        bytes(
            [
                TALK | DEFAULT_ADDRESS,
                UNLISTEN,
                LISTEN | ADDRESS,
                LISTEN | 9,
                GROUP_EXECUTE_TRIGGER,
            ]
        )
    ]
    assert [usb.instruments[ADDRESS].triggers, other_device.triggers] == [1, 1]
    assert idle.triggers == 0


def test_the_adapter_s_own_address_is_the_interface_s(
    usb: FakeBus, rm: pyvisa.ResourceManager, interface: GPIBInterface
) -> None:
    interface.primary_address = 5
    assert usb.adapter.register_writes[-1] == (ADDRESS_REG, 5)
    assert interface.primary_address == 5
    instrument = rm.open_resource(RESOURCE)
    assert isinstance(instrument, GPIBInstrument)
    instrument.write_raw(b"X")
    assert usb.adapter.commands == [bytes([UNLISTEN, TALK | 5, LISTEN | ADDRESS])]
    assert usb.instruments[ADDRESS].heard == [b"X"]
    with pytest.raises(VisaIOError) as raised:
        interface.set_visa_attribute(ResourceAttribute.gpib_primary_address, 31)
    assert status_of(raised) == StatusCode.error_nonsupported_attribute_state
    with pytest.raises(VisaIOError, match="5 is the adapter's own address") as raised:
        rm.open_resource("GPIB0::5::INSTR")
    assert status_of(raised) == StatusCode.error_resource_not_found


@pytest.mark.parametrize(
    ("resource", "status", "said"),
    [
        (
            "GPIB0::22::1::INSTR",
            StatusCode.error_nonsupported_operation,
            "secondary addresses are not supported",
        ),
        (
            "GPIB0::31::INSTR",
            StatusCode.error_invalid_resource_name,
            "primary address 31 is not in 0 to 30",
        ),
        (
            "GPIB0::x::INSTR",
            StatusCode.error_invalid_resource_name,
            "the board and the address are numbers",
        ),
        (
            f"GPIB0::{DEFAULT_ADDRESS}::INSTR",
            StatusCode.error_resource_not_found,
            "21 is the adapter's own address",
        ),
        (
            "GPIB1::22::INSTR",
            StatusCode.error_resource_not_found,
            "no adapter is GPIB1.  Found: GPIB0: 82357B, ready, serial MY2",
        ),
        (
            "TCPIP::192.0.2.1::INSTR",
            StatusCode.error_resource_not_found,
            "not GPIB<board>::<address>::INSTR or GPIB<board>::INTFC",
        ),
    ],
)
def test_a_resource_that_cannot_be_opened(
    usb: FakeBus, rm: pyvisa.ResourceManager, resource: str, status: int, said: str
) -> None:
    with pytest.raises(VisaIOError, match=said) as raised:
        rm.open_resource(resource)
    assert status_of(raised) == status
    # The adapter is not kept for a resource that did not open.
    assert usb.claimed == usb.released


def test_a_lock_at_open_is_refused(usb: FakeBus, rm: pyvisa.ResourceManager) -> None:
    with pytest.raises(VisaIOError, match="locks are not supported") as raised:
        rm.open_resource(RESOURCE, access_mode=AccessModes.exclusive_lock)
    assert status_of(raised) == StatusCode.error_nonsupported_operation
    assert usb.claimed == []


def test_no_adapter(usb: FakeBus, rm: pyvisa.ResourceManager) -> None:
    usb.ports.clear()
    assert rm.list_resources("?*") == ()
    with pytest.raises(VisaIOError, match="no adapter is GPIB0.  Found: none"):
        rm.open_resource(RESOURCE)


def test_sessions_on_a_board_share_its_link(
    usb: FakeBus, rm: pyvisa.ResourceManager
) -> None:
    adapter = usb.adapter
    first = rm.open_resource(RESOURCE)
    assert usb.claimed == [adapter]
    writes = len(adapter.register_writes)
    assert adapter.interface_clears == 1
    second = rm.open_resource("GPIB0::9::INSTR")
    interface = rm.open_resource("GPIB0::INTFC")
    assert first.session != second.session != interface.session
    # Not brought up again.
    assert usb.claimed == [adapter]
    assert len(adapter.register_writes) == writes
    assert sorted(r.resource_name for r in rm.list_opened_resources()) == [
        "GPIB0::22::INSTR",
        "GPIB0::9::INSTR",
        "GPIB0::INTFC",
    ]


def test_an_adapter_stays_up_until_the_manager_is_closed(usb: FakeBus) -> None:
    adapter = usb.adapter
    with manager() as rm:
        first = rm.open_resource(RESOURCE)
        writes = len(adapter.register_writes)
        first.close()
        # Closing the board's only session sends nothing: REN stays.
        assert (usb.released, len(adapter.register_writes)) == ([], writes)
        assert adapter.ren
        # And the next one opened brings nothing up and pulses no IFC.
        with rm.open_resource(RESOURCE, write_termination="") as again:
            assert isinstance(again, GPIBInstrument)
            again.write("X")
        assert usb.claimed == [adapter]
        assert adapter.interface_clears == 1
        assert usb.instruments[ADDRESS].heard == [b"X"]
        assert usb.released == []
        writes = len(adapter.register_writes)
    # Closing the manager idles the adapter and gives the device up.
    assert usb.released == [adapter]
    # Nobody is left addressed, then the 9914 is put in reset.
    assert adapter.commands[-1] == bytes([UNTALK, UNLISTEN])
    assert adapter.register_writes[writes:] == [
        (AUXILIARY, TAKE_CONTROL),
        (AUXILIARY, CHIP_RESET_ON),
        (HARDWARE, adapter.registers[HARDWARE]),
        (PROTOCOL, 0),
        (0, 0),
        (1, 0),
        (LEDS, 0),
    ]
    assert not adapter.registers[HARDWARE] & HW_9914_RUNNING
    assert adapter.unread == 0
    # A manager made after brings it up again.
    with manager() as rm:
        rm.open_resource(RESOURCE)
        assert usb.claimed == [adapter, adapter]
        assert adapter.interface_clears == 2
    assert usb.released == [adapter, adapter]


def test_closing_the_manager_idles_every_adapter_brought_up(usb: FakeBus) -> None:
    my0, my1, my2 = two_more(usb)
    with manager() as rm:
        rm.open_resource("GPIB2::INTFC").close()
        rm.open_resource("GPIB0::INTFC").close()
        assert usb.released == []
    assert sorted(usb.released, key=id) == sorted([my0, my2], key=id)
    for adapter in (my0, my2):
        assert not adapter.registers[HARDWARE] & HW_9914_RUNNING
    assert my1.register_writes == []


def test_a_manager_whose_close_failed_can_be_closed_again(
    usb: FakeBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    rm = pyvisa.ResourceManager(BACKEND)
    rm.open_resource(RESOURCE)

    def unplugged(endpoint: int, data: bytes, timeout: int | None = None) -> int:
        raise USBError("No such device")

    monkeypatch.setattr(usb.adapter, "write", unplugged)
    with pytest.raises(USBError):
        rm.close()
    # The device was given up all the same, and the next close has
    # nothing left to do.
    assert usb.released == [usb.adapter]
    rm.close()
    assert usb.released == [usb.adapter]


def test_a_manager_dropped_unclosed_idles_its_adapters(usb: FakeBus) -> None:
    rm = pyvisa.ResourceManager(BACKEND)
    rm.open_resource(RESOURCE)
    assert usb.released == []
    del rm
    gc.collect()
    assert usb.released == [usb.adapter]
    assert not usb.adapter.registers[HARDWARE] & HW_9914_RUNNING


def test_a_library_dropped_with_no_manager_closed_idles_its_adapters(
    usb: FakeBus,
) -> None:
    library = Agilent82357Library(BY_SERIAL)
    session, _ = library.open_default_resource_manager()
    library.open(session, RESOURCE)
    assert (usb.claimed, usb.released) == ([usb.adapter], [])
    del library
    gc.collect()
    assert usb.released == [usb.adapter]
    assert not usb.adapter.registers[HARDWARE] & HW_9914_RUNNING


def test_a_closed_resource_and_a_closed_manager(usb: FakeBus) -> None:
    with manager() as rm:
        instrument = rm.open_resource(RESOURCE)
        other = rm.open_resource("GPIB0::9::INSTR")
        manager_session = rm.session
        assert isinstance(instrument, GPIBInstrument)
        session = instrument.session
        instrument.close()
        with pytest.raises(InvalidSession):
            instrument.write("X")
        with pytest.raises(VisaIOError) as raised:
            rm.visalib.write(session, b"X")
        assert status_of(raised) == StatusCode.error_invalid_object
        with pytest.raises(VisaIOError) as raised:
            rm.visalib.close(session)
        assert status_of(raised) == StatusCode.error_invalid_object
        assert usb.released == []
    # Closing the manager closed the other, and the adapter.
    assert usb.released == [usb.adapter]
    with pytest.raises(InvalidSession):
        other.session  # noqa: B018
    with pytest.raises(VisaIOError) as raised:
        rm.visalib.open(manager_session, RESOURCE)
    assert status_of(raised) == StatusCode.error_invalid_object
    with pytest.raises(VisaIOError) as raised:
        rm.visalib.list_resources(manager_session)
    assert status_of(raised) == StatusCode.error_invalid_object


def test_a_bring_up_that_fails_gives_up_the_device(
    usb: FakeBus, rm: pyvisa.ResourceManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_answer(endpoint: int, data: bytes, timeout: int | None = None) -> int:
        return len(data)

    monkeypatch.setattr(usb.adapter, "write", no_answer)
    with pytest.raises(VisaIOError) as raised:
        rm.open_resource(RESOURCE)
    assert status_of(raised) == StatusCode.error_timeout
    assert usb.claimed == usb.released == [usb.adapter]
    monkeypatch.undo()
    assert usb.claimed == [usb.adapter]


def test_a_bring_up_that_fails_after_ifc_idles_the_adapter(
    usb: FakeBus, rm: pyvisa.ResourceManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    write = usb.adapter.write
    ifc_released = bytes([WRITE_REGISTERS, 1, AUXILIARY, INTERFACE_CLEAR])

    def ifc_stuck(endpoint: int, data: bytes, timeout: int | None = None) -> int:
        if data == ifc_released:
            raise USBError("Pipe error")
        return write(endpoint, data, timeout)

    monkeypatch.setattr(usb.adapter, "write", ifc_stuck)
    with pytest.raises(USBError, match="Pipe error"):
        rm.open_resource(RESOURCE)
    assert usb.adapter.chip_reset
    assert usb.claimed == usb.released == [usb.adapter]


def two_more(usb: FakeBus) -> tuple[FakeAdapter, FakeAdapter, FakeAdapter]:
    """Two more adapters on the bus, their serial numbers before the
    first's, each with an instrument at ADDRESS; the three in the order of
    their serial numbers."""
    my1 = usb.add(MODEL_A, serial="MY1")
    my0 = usb.add(MODEL_B, serial="MY0")
    for port in (my1, my0):
        port.instruments[ADDRESS] = FakeInstrument()
    return my0.adapter, my1.adapter, usb.adapter


def test_boards_are_numbered_by_serial_number(
    usb: FakeBus, rm: pyvisa.ResourceManager
) -> None:
    adapters = two_more(usb)
    assert rm.list_resources() == ()
    assert rm.list_resources("?*") == ("GPIB0::INTFC", "GPIB1::INTFC", "GPIB2::INTFC")
    assert rm.list_resources("GPIB[12]?*INTFC") == ("GPIB1::INTFC", "GPIB2::INTFC")
    assert usb.claimed == []
    # Kept: a resource nobody holds is closed, pyvisa's doing.
    instruments = []
    for board, adapter in enumerate(adapters):
        instrument = rm.open_resource(f"GPIB{board}::{ADDRESS}::INSTR")
        assert isinstance(instrument, GPIBInstrument)
        assert instrument.interface_number == board
        instrument.write_raw(b"to %d" % board)
        assert adapter.sent == [(b"to %d" % board, True)]
        instruments.append(instrument)
    assert usb.claimed == list(adapters)
    interface = rm.open_resource("GPIB1::INTFC")
    assert isinstance(interface, GPIBInterface)
    interface.send_ifc()
    assert [a.interface_clears for a in adapters] == [1, 2, 1]


def test_adapters_alike_in_serial_number_are_numbered_by_port(usb: FakeBus) -> None:
    usb.add(MODEL_B, serial=None)
    usb.add(MODEL_A, serial="MY2")
    usb.add(MODEL_B, serial=None)
    found = find_adapters(bus=usb)
    assert [found.index(a) for a in board_order(reversed(found))] == [0, 2, 1, 3]


def test_boards_assigned_by_serial_number(usb: FakeBus) -> None:
    my0, my1, my2 = two_more(usb)
    with manager("GPIB0=MY2,gpib7=MY0,GPIB3=MY9") as rm:
        assert rm.visalib.library_path == "GPIB0=MY2,gpib7=MY0,GPIB3=MY9"
        assert rm.list_resources("?*") == ("GPIB0::INTFC", "GPIB7::INTFC")
        rm.open_resource("GPIB7::INTFC")
        rm.open_resource(RESOURCE)
        assert usb.claimed == [my0, my2]
        with pytest.raises(
            VisaIOError,
            match=r"no adapter is GPIB3 \(serial number MY9\).  Found: GPIB7: .*MY0"
            ".*; no board: .*MY1.*; GPIB0: .*MY2.* address 5$",
        ) as raised:
            rm.open_resource("GPIB3::INTFC")
        assert status_of(raised) == StatusCode.error_resource_not_found
        with pytest.raises(VisaIOError, match="no adapter is GPIB1.  Found"):
            rm.open_resource("GPIB1::INTFC")


def test_boards_assigned_by_the_environment(
    usb: FakeBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, my1, _ = two_more(usb)
    monkeypatch.setenv(BOARDS_VARIABLE, "GPIB4=MY1")
    assert debug_info()[BOARDS_VARIABLE] == "GPIB4=MY1"
    with manager() as rm:
        assert rm.visalib.library_path == "GPIB4=MY1"
        assert rm.list_resources("?*") == ("GPIB4::INTFC",)
        rm.open_resource("GPIB4::22::INSTR")
        assert usb.claimed == [my1]
    # What is before the @ is used and not the variable.
    with manager("GPIB0=MY1") as rm:
        assert rm.list_resources("?*") == ("GPIB0::INTFC",)
    with manager(BY_SERIAL) as rm:
        assert len(rm.list_resources("?*")) == 3


@pytest.mark.parametrize(
    ("text", "boards"),
    [
        (BY_SERIAL, {}),
        ("GPIB0=MY64433027", {0: "MY64433027"}),
        (" gpib1=MY51234567 , GPIB0=MY1 ", {1: "MY51234567", 0: "MY1"}),
    ],
)
def test_parse_boards(text: str, boards: dict[int, str]) -> None:
    assert parse_boards(text) == boards


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("MY64433027", "'MY64433027' is not a board assignment"),
        ("GPIB0=", "'GPIB0=' is not a board assignment"),
        ("GPIB=MY1", "is not a board assignment"),
        ("GPIB0=MY1,", "'' is not a board assignment"),
        ("GPIB0=MY 1", "is not a board assignment"),
        ("GPIB0=MY1,GPIB0=MY2", "GPIB0 is assigned twice"),
        ("GPIB0=MY1,GPIB1=MY1", "serial number MY1 is assigned twice"),
        ("/usr/lib/libvisa.so", "is not a board assignment"),
        (
            "GPIB0=MY1,GPIB1=US12345678",
            "US12345678 is not an adapter's own serial number: the firmware",
        ),
    ],
)
def test_a_malformed_assignment_is_refused(
    usb: FakeBus, monkeypatch: pytest.MonkeyPatch, text: str, said: str
) -> None:
    with pytest.raises(ValueError, match=said):
        parse_boards(text)
    with pytest.raises(ValueError, match=said):
        pyvisa.ResourceManager(text + BACKEND)
    monkeypatch.setenv(BOARDS_VARIABLE, text)
    with pytest.raises(OSError, match=said):
        pyvisa.ResourceManager(BACKEND)


def test_a_serial_number_two_adapters_say_cannot_be_assigned(usb: FakeBus) -> None:
    usb.add(MODEL_B, serial="MY7")
    usb.add(MODEL_A, serial="MY7")
    with manager("GPIB0=MY7,GPIB1=MY2") as rm:
        with pytest.raises(AdapterError, match="2 adapters say serial number MY7"):
            rm.open_resource("GPIB1::INTFC")
        assert usb.claimed == []
    with manager() as rm:
        assert len(rm.list_resources("?*")) == 3
        rm.open_resource("GPIB2::INTFC")
        assert usb.claimed == [usb.ports[2].adapter]


def test_adapters_with_no_serial_of_their_own_are_numbered_last_by_port(
    usb: FakeBus,
) -> None:
    placeholder = usb.add(MODEL_B, serial=PLACEHOLDER_SERIAL)
    unread = usb.add(MODEL_A, serial=None)
    later = usb.add(MODEL_A, serial="ZZ9")
    found = find_adapters(bus=usb)
    assert [a.named for a in found] == [True, False, False, True]
    assert [a.device for a in board_order(reversed(found))] == [
        usb.adapter,
        later.adapter,
        placeholder.adapter,
        unread.adapter,
    ]
    assert number_boards(found, {}) == dict(enumerate(board_order(found)))
    with manager() as rm:
        assert len(rm.list_resources("?*")) == 4
        rm.open_resource("GPIB2::INTFC")
        assert usb.claimed == [placeholder.adapter]
    # Named, the others are boards; these two are not, and it says why.
    with (
        manager("GPIB0=MY2,GPIB1=MY9") as rm,
        pytest.raises(VisaIOError) as raised,
    ):
        rm.open_resource("GPIB1::INTFC")
    said = str(raised.value)
    assert "no board: 82357B, ready, serial US12345678 (the firmware's" in said
    assert "no board: 82357A, ready, serial not read," in said
    assert said.endswith(
        "An adapter with no serial number of its own cannot be assigned a"
        " board; 'by-serial' numbers it by its USB port"
    )


def test_adapters_without_firmware_are_uploaded_to_before_they_are_numbered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usb = FakeBus(MODEL_B, serial="MY2", ready=False)
    monkeypatch.setattr(highlevel, "LibusbBus", lambda: usb)
    usb.add(MODEL_A, serial="MY3")
    last = usb.add(MODEL_B, serial="MY1", ready=False)
    assert [a.state for a in find_adapters(bus=usb)].count(State.BARE) == 2
    with manager() as rm:
        rm.open_resource("GPIB2::INTFC")
        # Both took the package's own firmware, twice, as an 82357B does.
        assert (usb.uploads, last.uploads) == (2, 2)
        assert sum(len(data) for _, data in usb.history[0].ram) > 1000
        assert usb.history[0].ram == last.history[1].ram
        assert usb.claimed == [usb.ports[1].adapter]
        rm.open_resource("GPIB0::INTFC")
        assert usb.claimed[-1] is last.adapter
        assert rm.list_resources("?*") == (
            "GPIB0::INTFC",
            "GPIB1::INTFC",
            "GPIB2::INTFC",
        )
        assert (usb.uploads, last.uploads) == (2, 2)


def test_listing_uploads_too(monkeypatch: pytest.MonkeyPatch) -> None:
    usb = FakeBus(MODEL_A, serial="MY5", ready=False)
    monkeypatch.setattr(highlevel, "LibusbBus", lambda: usb)
    with manager("GPIB3=MY5") as rm:
        assert rm.list_resources("?*") == ("GPIB3::INTFC",)
        assert usb.uploads == 1


def test_a_board_keeps_its_adapter_when_the_numbers_change(usb: FakeBus) -> None:
    with manager() as rm:
        first = rm.open_resource(RESOURCE)
        assert isinstance(first, GPIBInstrument)
        earlier = usb.add(MODEL_A, serial="MY0")
        # Board 0 is still the adapter it was brought up on, also for a
        # session opened after all were closed.
        first.close()
        again = rm.open_resource(RESOURCE, write_termination="")
        assert isinstance(again, GPIBInstrument)
        again.write("X")
        assert usb.claimed == [usb.adapter]
        assert usb.adapter.sent == [(b"X", True)]
        # Board 1 is now that adapter too, and is refused.
        with pytest.raises(AdapterError, match="is up as GPIB0: the adapters"):
            rm.open_resource("GPIB1::INTFC")
    with manager() as rm:
        rm.open_resource("GPIB0::INTFC")
        assert usb.claimed[-1] is earlier.adapter


# How long a thread in the lock tests waits for another, at most: long
# past anything the fake does, short enough not to hang a broken test.
THREAD_WAIT_S = 5.0
# How long the lock tests give a thread that should be held up to get
# through anyway.
HELD_UP_S = 0.05
# How long a held-up write waits to be let go, at most: past a thread's
# wait, so that a thread wrongly held up by it fails its wait.
HOLD_S = 2 * THREAD_WAIT_S


class Held:
    """Holds up the write to an instrument: `on_bus` is set while it is
    on the bus, and `go` is set to let it end."""

    def __init__(self, instrument: FakeInstrument) -> None:
        self.on_bus, self.go = threading.Event(), threading.Event()
        instrument.answer = self._hold

    def _hold(self, message: bytes) -> None:
        self.on_bus.set()
        assert self.go.wait(HOLD_S)


class Caller(threading.Thread):
    """Calls `act` in a thread of its own, keeping whatever it raises, for
    the test to check."""

    def __init__(self, act: Callable[[], object]) -> None:
        super().__init__()
        self.act = act
        self.raised: Exception | None = None

    def run(self) -> None:
        try:
            self.act()
        except Exception as error:  # noqa: BLE001 - kept for the test to check
            self.raised = error

    def held_up(self) -> bool:
        self.join(HELD_UP_S)
        return self.is_alive()

    def ended(self) -> bool:
        self.join(THREAD_WAIT_S)
        return not self.is_alive()


def opened(rm: pyvisa.ResourceManager, name: str) -> GPIBInstrument:
    resource = rm.open_resource(name, write_termination="")
    assert isinstance(resource, GPIBInstrument)
    return resource


def test_a_call_waits_for_another_threads_on_the_board(
    usb: FakeBus, rm: pyvisa.ResourceManager
) -> None:
    held = Held(usb.instruments[ADDRESS])
    other = usb.instruments[ADDRESS + 1] = FakeInstrument()
    first = opened(rm, RESOURCE)
    second = opened(rm, f"GPIB0::{ADDRESS + 1}::INSTR")
    writes = [Caller(lambda: first.write("FIRST")), Caller(lambda: second.write("2"))]
    writes[0].start()
    assert held.on_bus.wait(THREAD_WAIT_S)
    writes[1].start()
    assert writes[1].held_up()
    assert other.heard == []
    held.go.set()
    assert all(write.ended() for write in writes)
    assert [write.raised for write in writes] == [None, None]
    assert usb.instruments[ADDRESS].heard == [b"FIRST"]
    assert other.heard == [b"2"]


def test_a_call_on_another_board_goes_on(usb: FakeBus) -> None:
    held = Held(usb.instruments[ADDRESS])
    # Board 1, by its later serial number.
    other = usb.add(MODEL_A, serial="MY3").instruments[ADDRESS] = FakeInstrument()
    with manager() as rm:
        first = opened(rm, RESOURCE)
        second = opened(rm, f"GPIB1::{ADDRESS}::INSTR")
        writes = [
            Caller(lambda: first.write("FIRST")),
            Caller(lambda: second.write("OTHER")),
        ]
        writes[0].start()
        assert held.on_bus.wait(THREAD_WAIT_S)
        writes[1].start()
        ended = writes[1].ended()
        held.go.set()
        assert ended
        assert writes[0].ended()
        assert [write.raised for write in writes] == [None, None]
        assert other.heard == [b"OTHER"]


def test_closing_the_manager_waits_for_the_call_going_on(
    usb: FakeBus, rm: pyvisa.ResourceManager
) -> None:
    held = Held(usb.instruments[ADDRESS])
    first = opened(rm, RESOURCE)
    write = Caller(lambda: first.write("FIRST"))
    write.start()
    assert held.on_bus.wait(THREAD_WAIT_S)
    closing = Caller(rm.close)
    closing.start()
    assert closing.held_up()
    assert usb.released == []
    held.go.set()
    assert write.ended() and closing.ended()
    assert write.raised is None and closing.raised is None
    assert usb.instruments[ADDRESS].heard == [b"FIRST"]
    assert usb.released == [usb.adapter]


def test_a_call_waiting_on_a_session_closed_meanwhile_fails(
    usb: FakeBus, rm: pyvisa.ResourceManager
) -> None:
    library = rm.visalib
    assert isinstance(library, Agilent82357Library)
    # Opened by the library, so that pyvisa does not close it again.
    session, _ = library.open(rm.session, RESOURCE)
    with library._boards[0].lock:
        write = Caller(lambda: library.write(session, b"LATE"))
        write.start()
        assert write.held_up()
        library.close(session)
    assert write.ended()
    assert isinstance(write.raised, VisaIOError)
    assert write.raised.error_code == StatusCode.error_invalid_object
    assert usb.instruments[ADDRESS].heard == []
