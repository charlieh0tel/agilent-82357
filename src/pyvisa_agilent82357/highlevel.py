"""A pyvisa backend for the Agilent 82357A and 82357B USB/GPIB adapters.

`pyvisa.ResourceManager("@agilent82357")` opens `GPIB<board>::<address>::INSTR`
as pyvisa's GPIBInstrument and `GPIB<board>::INTFC` as its GPIBInterface, over
adapter.Link.

Tried on an 82357A and an 82357B, each with a Keithley 2015 at address
22, through pyvisa's own resource manager, GPIBInstrument and
GPIBInterface: write, read and query; read_raw to EOI and in 8-byte
chunks; read_stb; clear; a read that times out (VI_ERROR_TMO) and the
next query; about 95 queries a second; send_ifc; group_execute_trigger
and assert_trigger, each a fresh reading; resources closed and opened
again; both adapters open at once; boards assigned by serial number, in
the argument and in AGILENT_82357_BOARDS.  Each adapter said a serial
number of its own.  Seen at the Keithley's front panel, on the 82357B:
REM on after a query, off after control_ren(address_gtl), off after REN
was released and on again after it was asserted, staying on across a
resource closed and opened again, and off with no beep when the manager
closed.  An R&S SMB100A at address 28 on the 82357B was used too.  On
the 82357A, an HP 53132A and an HP 8753A on one bus, each queried from a
thread of its own at once; a second process's open of the adapter while
the first had it: USBError, errno EBUSY.

Boards.  The board number names an adapter.

- Unless told otherwise, the adapters are numbered from 0 in the order of
  their USB serial-number strings.  After them, in the order of their USB
  bus and ports, come those with no serial number of their own: one whose
  EEPROM holds none, which says the firmware's placeholder "US12345678",
  and one whose string cannot be read.  The numbers of the first kind do
  not change with the port an adapter is in or the order they were
  plugged in; those of the second do.  All change when an adapter with an
  earlier serial number is added or removed.
- The part of the ResourceManager argument before `@` gives each board its
  serial number: `"GPIB0=MY64433027,GPIB1=MY51234567@agilent82357"`.  With
  nothing before `@`, the environment variable AGILENT_82357_BOARDS is
  read in the same form.  Only the boards named are then there.  The
  placeholder cannot be assigned, as it names no one adapter, nor can a
  serial number that two adapters say.  A malformed assignment raises
  ValueError (OSError, pyvisa's, when it is the variable's).
- An adapter without firmware has no serial number: which board it is
  cannot be known before the upload, nor which of two of a model it is.
  So whenever the adapters are looked for (a board's first open, and
  list_resources()), firmware is first uploaded to every adapter that has
  none, whichever board was asked for, and the numbers are given after.
  The file is adapter.firmware_path()'s: the package's own.
- A board keeps its adapter from its first session until the resource
  manager is closed, whatever is plugged in or taken out meanwhile; an
  adapter taken out and put back has no firmware, and is that board again
  only after the manager is closed.

Sessions.  The first session on a board claims the adapter, sets it up as
system controller at primary address 21, pulses IFC and asserts REN.  A
bring-up that fails idles the adapter as far as it can and gives it up.  The
adapter then stays up, REN asserted, until the resource manager is closed:
every later session on the board shares the link, and one opened after
all were closed sends no bring-up and no IFC.  Closing a session sends
nothing.  Closing the resource manager closes every session, puts each
adapter's 9914 in reset (REN falls) and gives up the USB devices.  A
manager never closed is closed by pyvisa at interpreter exit, or when it
is collected; should neither happen (the library was used with no
manager, or pyvisa's close failed part-way), a weakref.finalize on the
library does the same when the library is collected and at exit.  It is a
finalize and not an atexit function because it holds no reference to the
library, so a library dropped earlier is shut down then, and it runs once.

Threads.  Each board has a lock: a call waits for another thread's on
the same board, and a call on another board goes on.  Opening, closing
and listing take the library's lock, and a board's bring-up holds it, so
a call waits for one going on.  Closing a session or the manager waits
for the call going on on its board; a call that was waiting on a session
closed meanwhile fails with VI_ERROR_INV_OBJECT.  A query is two calls,
a write and a read; another thread's calls between them to another
instrument are fine, because the read addresses its instrument again.
Two threads' queries to one instrument are not: write A, write B, read
B, read A gives each the other's answer, so they need a lock of the
caller's.

A process killed outright runs none of that: SIGKILL, and SIGTERM where
the program has no handler for it (Python's default ends the process with
no cleanup; a library installs no signal handler).  The adapter is then
left up, REN asserted and the instruments in remote.  The next bring-up
copes: it unaddresses the bus, resets the 9914 (REN falls and rises, IFC
pulses) and pauses before anyone is addressed (adapter's docstring has
what was seen).

What each call sends, `own` being the adapter's address:

- write: UNL, own talk address, the listen address; the bytes, EOI on the
  last unless `send_end` is false.  Nothing for no bytes.
- read: UNL, own listen address, the talk address; bytes until EOI
  (success), the termination character if `read_termination` is set
  (success_termination_character_read), or the count
  (success_max_count_read).  A read that follows one ended by its count,
  on the same session with nothing between, not even a read that failed,
  does not address again.
- clear: the listen addressing, then SDC.  assert_trigger: then GET.
- read_stb: a serial poll (adapter.Link.serial_poll()).
- control_ren on an INSTR: REN asserted for the asrt modes and released
  for the deassert modes; LLO for the llo modes; the listen addressing for
  the address modes; the listen addressing and GTL for address_gtl and
  deassert_gtl (before REN is released).  On an INTFC only asrt, deassert
  and asrt_llo, as VISA has it.
- INTFC send_ifc: IFC pulsed.  send_command: the bytes with ATN.
  group_execute_trigger: pyvisa's own bytes through send_command.  write
  and read: as an INSTR's, with no addressing.
- INTFC primary_address: the adapter's own address, which may be set.

Timeouts.  `timeout` bounds an operation's bus transfers together: a
read's addressing and every READ_CHUNK of it, a write's addressing and
its bytes, a serial poll up to its end.  A step not begun by then raises
the timeout and sends nothing.  A register command has a time of its
own (REGISTER_TIMEOUT_MS, REGISTER_READ_TIMEOUT_MS), not cut short by
the timeout, so that its reply is not left to be taken for the next
one's; so do the serial poll disable and untalk that end a poll
(UNADDRESS_TIMEOUT_MS).  A read or
write that times out is aborted, what it read is dropped, and it raises
VisaIOError VI_ERROR_TMO.  An infinite timeout (None, inf) is a wait of
INFINITE_TIMEOUT_MS, 24.8 days, during which Python takes no Ctrl-C: the
wait is one libusb call.  A timeout of 0 (immediate) is 1 ms.

Attributes.  Kept per session: VI_ATTR_TMO_VALUE, VI_ATTR_TERMCHAR,
VI_ATTR_TERMCHAR_EN, VI_ATTR_SEND_END_EN.  Read: VI_ATTR_RSRC_NAME,
VI_ATTR_RSRC_CLASS, VI_ATTR_RM_SESSION, VI_ATTR_INTF_TYPE,
VI_ATTR_INTF_NUM, VI_ATTR_INTF_INST_NAME, VI_ATTR_GPIB_PRIMARY_ADDR,
VI_ATTR_GPIB_SECONDARY_ADDR (none), VI_ATTR_GPIB_REN_STATE (as last
driven), VI_ATTR_IO_PROT (normal), VI_ATTR_TRIG_ID (software),
VI_ATTR_RSRC_LOCK_STATE (none), VI_ATTR_SUPPRESS_END_EN (false), and on an
INTFC VI_ATTR_GPIB_CIC_STATE and VI_ATTR_GPIB_SYS_CNTRL_STATE (true).
Setting one of these to the value it has succeeds; to another it is
VI_ERROR_NSUP_ATTR_STATE.  Any other attribute is VI_ERROR_NSUP_ATTR.

Errors.  A status VISA has is raised as pyvisa's VisaIOError, with what
was wrong after pyvisa's text: VI_ERROR_TMO, VI_ERROR_INV_RSRC_NAME,
VI_ERROR_RSRC_NFOUND (no adapter is that board; not a GPIB resource),
VI_ERROR_NSUP_OPER, VI_ERROR_INV_OBJECT (a closed session).  What VISA has
no status for is raised as it is: adapter.AdapterError (the adapter
answered what the protocol does not allow), adapter.FirmwareNotFound,
usb.core.USBError (no permission, an adapter unplugged, an adapter
another process has: one process at a time).

list_resources() lists each board's `GPIB<n>::INTFC` and no instrument:
finding listeners would drive every bus, and needs the NDAC line, which
Link does not read.  So the default query, `?*::INSTR`, matches nothing;
`list_resources("?*")` lists the boards.

Not here: secondary addresses (refused at open), locks, events and
service requests (wait_for_srq), control_atn, pass_control, the line
states other than REN, VI_ATTR_GPIB_READDR_EN and VI_ATTR_GPIB_UNADDR_EN
(every write and read addresses, and nothing unaddresses after).
"""

import logging
import os
import re
import threading
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from dataclasses import dataclass, field
from functools import wraps
from importlib.metadata import version
from itertools import count
from typing import Any, Concatenate, NoReturn, ParamSpec, TypeVar
from weakref import finalize

import usb.core
from pyvisa import attributes, constants, rname
from pyvisa.constants import (
    AccessModes,
    InterfaceType,
    IOProtocol,
    LineState,
    RENLineOperation,
    ResourceAttribute,
    StatusCode,
    TriggerProtocol,
)
from pyvisa.errors import VisaIOError
from pyvisa.highlevel import VisaLibraryBase
from pyvisa.typing import VISAEventContext, VISARMSession, VISASession
from pyvisa.util import DebugInfo, LibraryPath

from pyvisa_agilent82357.adapter import (
    DEFAULT_ADDRESS,
    ENDED_BY_CHARACTER,
    ENDED_BY_EOI,
    GO_TO_LOCAL,
    GROUP_EXECUTE_TRIGGER,
    LOCAL_LOCKOUT,
    MAX_ADDRESS,
    MS_PER_S,
    PLACEHOLDER_SERIAL,
    READ_CHUNK,
    SELECTED_DEVICE_CLEAR,
    AdapterError,
    Deadline,
    FoundAdapter,
    LibusbBus,
    Link,
    UsbBus,
    describe_ending,
    ready_adapters,
    timeouts_as_visa,
)

logger = logging.getLogger(__name__)

# pyvisa's name for this backend, as a ResourceManager takes it.
BACKEND = "@agilent82357"
# The distribution this package is installed as.
DISTRIBUTION = "agilent-82357"
# Names each board's serial number when the ResourceManager argument has
# nothing before `@`.
BOARDS_VARIABLE = "AGILENT_82357_BOARDS"
# The library path that stands for the default numbering.
BY_SERIAL = "by-serial"
# One assignment of a board: its number and the adapter's serial number.
_ASSIGNMENT = re.compile(r"GPIB(\d+)=([^\s,=]+)", re.IGNORECASE)
# What a USB transfer waits for an infinite VISA timeout, ms: the most a
# signed 32-bit count holds.
INFINITE_TIMEOUT_MS = 2**31 - 1
# And for an immediate one: 0 would be no timeout to libusb.
IMMEDIATE_TIMEOUT_MS = 1
# The largest termination character.
_MAX_CHARACTER = 0xFF

_T = TypeVar("_T")
_P = ParamSpec("_P")

# The REN modes that assert REN, release it, send local lockout, address
# the instrument to listen, and send it go to local.
_REN_ASSERTED = {
    RENLineOperation.asrt,
    RENLineOperation.asrt_address,
    RENLineOperation.asrt_llo,
    RENLineOperation.asrt_address_llo,
}
_REN_RELEASED = {RENLineOperation.deassert, RENLineOperation.deassert_gtl}
_REN_LOCKOUT = {RENLineOperation.asrt_llo, RENLineOperation.asrt_address_llo}
_REN_ADDRESSED = {RENLineOperation.asrt_address, RENLineOperation.asrt_address_llo}
_REN_TO_LOCAL = {RENLineOperation.deassert_gtl, RENLineOperation.address_gtl}
# The modes an INTFC takes.
_REN_OF_INTERFACE = {
    RENLineOperation.asrt,
    RENLineOperation.deassert,
    RENLineOperation.asrt_llo,
}


def parse_boards(text: str) -> dict[int, str]:
    """`GPIB0=MY64433027,GPIB1=US12345678` as board number -> serial
    number; nothing for BY_SERIAL, the default numbering.  Raises
    ValueError for anything else, and for a board or a serial number given
    twice."""
    if text == BY_SERIAL:
        return {}
    boards: dict[int, str] = {}
    for part in text.split(","):
        match = _ASSIGNMENT.fullmatch(part.strip())
        if not match:
            raise ValueError(
                f"{text!r}: {part!r} is not a board assignment of the form"
                f" GPIB<n>=<serial number>; several are separated by commas,"
                f" and {BY_SERIAL!r} or nothing numbers the adapters by"
                " serial number"
            )
        board, serial = int(match[1]), match[2]
        if serial == PLACEHOLDER_SERIAL:
            raise ValueError(
                f"{text!r}: {serial} is not an adapter's own serial number:"
                " the firmware says it for every adapter whose EEPROM holds"
                " none.  Such an adapter is told from another only by its"
                f" USB port, which {BY_SERIAL!r} numbers it by"
            )
        if board in boards:
            raise ValueError(f"{text!r}: GPIB{board} is assigned twice")
        if serial in boards.values():
            raise ValueError(f"{text!r}: serial number {serial} is assigned twice")
        boards[board] = serial
    return boards


def board_order(adapters: Iterable[FoundAdapter]) -> list[FoundAdapter]:
    """The adapters in the order of the default numbering: those with a
    serial number of their own by it, then the others (the firmware's
    placeholder, or none read) by USB bus and ports."""
    return sorted(
        adapters,
        key=lambda a: (0, a.serial or "", a.path) if a.named else (1, "", a.path),
    )


def number_boards(
    adapters: Iterable[FoundAdapter], serials: dict[int, str]
) -> dict[int, FoundAdapter]:
    """Board number -> its adapter: as `serials` (parse_boards()) assigns
    them, those of its boards whose adapter is there; with no `serials`,
    all in board_order().  Raises AdapterError for a serial number that
    two adapters say."""
    ordered = board_order(adapters)
    if not serials:
        return dict(enumerate(ordered))
    boards = {}
    for board, serial in serials.items():
        said = [adapter for adapter in ordered if adapter.serial == serial]
        if len(said) > 1:
            raise AdapterError(
                f"GPIB{board}: {len(said)} adapters say serial number"
                f" {serial}: {'; '.join(map(str, said))}.  Only the"
                " default numbering tells them apart"
            )
        if said:
            boards[board] = said[0]
    return boards


class _Refused(Exception):
    """An operation VISA has an error status for."""

    def __init__(self, status: StatusCode, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass
class _Board:
    """An adapter brought up, and what the sessions on it share."""

    number: int
    found: FoundAdapter
    link: Link
    # REN, as last driven; Link.start() asserts it.
    remote: bool = True
    # The session whose last read ended by its count, with nothing on the
    # bus since: its next read goes on without addressing.
    reading: int | None = None
    # Held through each call on the board's sessions, and through its
    # shutdown.
    lock: threading.RLock = field(default_factory=threading.RLock)


def _shut_down(bus: UsbBus, boards: dict[int, _Board]) -> None:
    """Idle each board's adapter and give up its USB device, each whatever
    the others raise, and forget the boards."""
    with ExitStack() as stack:
        for board in boards.values():
            stack.enter_context(board.lock)
            stack.callback(bus.release, board.found.device)
            stack.callback(_idle, board.link)
        boards.clear()


def _idle(link: Link) -> None:
    with timeouts_as_visa():
        link.idle()


def _idle_after_failure(link: Link) -> None:
    """Idle an adapter whose bring-up failed, which may have left IFC or
    REN asserted; a failure is logged, so that the bring-up's is raised."""
    try:
        _idle(link)
    except (AdapterError, VisaIOError, usb.core.USBError) as error:
        logger.warning("idling the adapter after its bring-up failed: %s", error)


class _Session:
    """What a GPIB INSTR session and an INTFC session share.  Each method
    is the library call of its name; one that a kind of session does not
    have raises _Refused."""

    # pyvisa's key for the kind of session.
    kind: tuple[InterfaceType, str]

    def __init__(
        self,
        board: _Board,
        handle: int,
        parsed: rname.ResourceName,
        manager: VISARMSession,
    ) -> None:
        self.board = board
        self.handle = handle
        # Set, holding the board's lock, when the session is closed.
        self.closed = False
        self.name = str(parsed)
        # Attribute -> its value, for those kept here.
        self._kept: dict[ResourceAttribute, Any] = {
            attribute: attributes.AttributesByID[attribute].default
            for attribute in (
                ResourceAttribute.timeout_value,
                ResourceAttribute.termchar,
                ResourceAttribute.termchar_enabled,
                ResourceAttribute.send_end_enabled,
            )
        }
        # Attribute -> the one value it has.
        self._fixed: dict[ResourceAttribute, Any] = {
            ResourceAttribute.resource_manager_session: manager,
            ResourceAttribute.resource_name: self.name,
            ResourceAttribute.resource_class: parsed.resource_class,
            ResourceAttribute.interface_type: InterfaceType.gpib,
            ResourceAttribute.interface_number: board.number,
            ResourceAttribute.interface_instrument_name: (
                f"GPIB{board.number} ({board.found})"
            ),
            ResourceAttribute.gpib_secondary_address: constants.VI_NO_SEC_ADDR,
            ResourceAttribute.io_prot: IOProtocol.normal,
            ResourceAttribute.trigger_id: constants.VI_TRIG_SW,
            ResourceAttribute.resource_lock_state: AccessModes.no_lock,
        }

    def _deadline(self) -> Deadline:
        """The VISA timeout from now, as the link takes it."""
        timeout: int = self._kept[ResourceAttribute.timeout_value]
        if timeout == constants.VI_TMO_IMMEDIATE:
            timeout = IMMEDIATE_TIMEOUT_MS
        return Deadline.after(min(timeout, INFINITE_TIMEOUT_MS) / MS_PER_S)

    def _link(self) -> Link:
        """The link, for an operation that is not a read going on."""
        self.board.reading = None
        return self.board.link

    def _refuse(self, what: str) -> NoReturn:
        raise _Refused(
            StatusCode.error_nonsupported_operation,
            f"{self.name}: {what} is not supported",
        )

    def _checked(self, attribute: ResourceAttribute) -> Any:
        """pyvisa's description of the attribute, if this kind of session
        has it."""
        described = attributes.AttributesByID.get(attribute)
        if described is None or not described.in_resource(self.kind):
            raise _Refused(
                StatusCode.error_nonsupported_attribute,
                f"{self.name}: no attribute {attribute!r}",
            )
        return described

    def get_attribute(self, attribute: ResourceAttribute) -> Any:
        described = self._checked(attribute)
        if attribute in self._kept:
            return self._kept[attribute]
        if attribute in self._fixed:
            return self._fixed[attribute]
        if attribute == ResourceAttribute.gpib_primary_address:
            return self._primary_address()
        if attribute == ResourceAttribute.gpib_ren_state:
            return LineState.asserted if self.board.remote else LineState.unasserted
        raise _Refused(
            StatusCode.error_nonsupported_attribute,
            f"{self.name}: {described.visa_name} is not supported",
        )

    def set_attribute(self, attribute: ResourceAttribute, state: Any) -> None:
        described = self._checked(attribute)
        if not described.write:
            raise _Refused(
                StatusCode.error_attribute_read_only,
                f"{self.name}: {described.visa_name} is read only",
            )
        refused = _Refused(
            StatusCode.error_nonsupported_attribute_state,
            f"{self.name}: {described.visa_name} cannot be {state!r}",
        )
        if attribute == ResourceAttribute.timeout_value:
            if not isinstance(state, int) or not (
                constants.VI_TMO_IMMEDIATE <= state <= constants.VI_TMO_INFINITE
            ):
                raise refused
            self._kept[attribute] = state
        elif attribute == ResourceAttribute.termchar:
            if not isinstance(state, int) or not 0 <= state <= _MAX_CHARACTER:
                raise refused
            self._kept[attribute] = state
        elif attribute in self._kept:
            self._kept[attribute] = bool(state)
        elif attribute in self._fixed:
            if state != self._fixed[attribute]:
                raise refused
        elif attribute == ResourceAttribute.gpib_primary_address:
            if not isinstance(state, int) or not 0 <= state <= MAX_ADDRESS:
                raise refused
            self._set_primary_address(state, refused)
        else:
            raise _Refused(
                StatusCode.error_nonsupported_attribute,
                f"{self.name}: {described.visa_name} is not supported",
            )

    def _primary_address(self) -> int:
        raise NotImplementedError

    def _set_primary_address(self, address: int, refused: _Refused) -> None:
        raise NotImplementedError

    def _address_to_talk(self, link: Link, *, deadline: Deadline) -> None:
        """Before a read."""
        raise NotImplementedError

    def _address_to_listen(self, link: Link, *more: int, deadline: Deadline) -> None:
        """Before a write; then the bus commands `more`."""
        raise NotImplementedError

    def read(self, size: int) -> tuple[bytes, StatusCode]:
        if size <= 0:
            self._refuse(f"a read of {size} bytes")
        board, link = self.board, self.board.link
        deadline = self._deadline()
        # Given up before addressing: addressing that fails part way may
        # have changed the talker.
        continuing, board.reading = board.reading == self.handle, None
        if not continuing:
            self._address_to_talk(link, deadline=deadline)
        end_character = (
            self._kept[ResourceAttribute.termchar]
            if self._kept[ResourceAttribute.termchar_enabled]
            else None
        )
        taken = bytearray()
        while True:
            data, ended = link.receive(
                min(size - len(taken), READ_CHUNK),
                end_character=end_character,
                deadline=deadline,
            )
            taken += data
            if ended & ENDED_BY_EOI:
                return bytes(taken), StatusCode.success
            if ended & ENDED_BY_CHARACTER:
                return bytes(taken), StatusCode.success_termination_character_read
            if len(taken) >= size:
                board.reading = self.handle
                return bytes(taken), StatusCode.success_max_count_read
            if not data:
                raise AdapterError(
                    f"{self.name}: a read of no bytes ended with"
                    f" {describe_ending(ended)}"
                )

    def write(self, data: bytes) -> int:
        link = self._link()
        if not data:
            return 0
        deadline = self._deadline()
        self._address_to_listen(link, deadline=deadline)
        link.send(
            data,
            deadline=deadline,
            eoi=self._kept[ResourceAttribute.send_end_enabled],
        )
        return len(data)

    def clear(self) -> None:
        self._refuse("a device clear")

    def read_stb(self) -> int:
        self._refuse("a serial poll")

    def assert_trigger(self, protocol: TriggerProtocol) -> None:
        self._refuse("a trigger")

    def gpib_command(self, data: bytes) -> int:
        self._refuse("bus commands")

    def gpib_send_ifc(self) -> None:
        self._refuse("an interface clear")

    def gpib_control_ren(self, mode: RENLineOperation) -> None:
        try:
            mode = RENLineOperation(mode)
        except ValueError:
            raise _Refused(
                StatusCode.error_invalid_mode, f"{self.name}: no REN mode {mode!r}"
            ) from None
        if mode not in self._ren_modes():
            self._refuse(f"REN mode {mode.name}")
        link, deadline = self._link(), self._deadline()
        if mode in _REN_ASSERTED:
            link.remote_enable(True)
            self.board.remote = True
        if mode in _REN_LOCKOUT:
            link.command(bytes([LOCAL_LOCKOUT]), deadline=deadline)
        if mode in _REN_ADDRESSED:
            self._address_to_listen(link, deadline=deadline)
        if mode in _REN_TO_LOCAL:
            self._address_to_listen(link, GO_TO_LOCAL, deadline=deadline)
        if mode in _REN_RELEASED:
            link.remote_enable(False)
            self.board.remote = False

    def _ren_modes(self) -> Iterable[RENLineOperation]:
        raise NotImplementedError


class _InstrumentSession(_Session):
    """`GPIB<board>::<address>::INSTR`."""

    kind = (InterfaceType.gpib, "INSTR")

    def __init__(
        self,
        board: _Board,
        handle: int,
        parsed: rname.GPIBInstr,
        manager: VISARMSession,
        address: int,
    ) -> None:
        super().__init__(board, handle, parsed, manager)
        self.address = address
        self._fixed[ResourceAttribute.gpib_primary_address] = address
        self._fixed[ResourceAttribute.suppress_end_enabled] = constants.VI_FALSE

    def _address_to_talk(self, link: Link, *, deadline: Deadline) -> None:
        link.talk(self.address, deadline=deadline)

    def _address_to_listen(self, link: Link, *more: int, deadline: Deadline) -> None:
        link.listen(self.address, *more, deadline=deadline)

    def clear(self) -> None:
        self._address_to_listen(
            self._link(), SELECTED_DEVICE_CLEAR, deadline=self._deadline()
        )

    def read_stb(self) -> int:
        return self._link().serial_poll(self.address, deadline=self._deadline())

    def assert_trigger(self, protocol: TriggerProtocol) -> None:
        if protocol != TriggerProtocol.default:
            self._refuse(f"trigger protocol {protocol!r}")
        self._address_to_listen(
            self._link(), GROUP_EXECUTE_TRIGGER, deadline=self._deadline()
        )

    def _ren_modes(self) -> Iterable[RENLineOperation]:
        return RENLineOperation


class _InterfaceSession(_Session):
    """`GPIB<board>::INTFC`."""

    kind = (InterfaceType.gpib, "INTFC")

    def __init__(
        self,
        board: _Board,
        handle: int,
        parsed: rname.GPIBIntfc,
        manager: VISARMSession,
    ) -> None:
        super().__init__(board, handle, parsed, manager)
        self._fixed[ResourceAttribute.gpib_cic_state] = constants.VI_TRUE
        self._fixed[ResourceAttribute.gpib_system_controller] = constants.VI_TRUE

    def _primary_address(self) -> int:
        return self.board.link.address

    def _set_primary_address(self, address: int, refused: _Refused) -> None:
        self._link().set_address(address)

    def _address_to_talk(self, link: Link, *, deadline: Deadline) -> None:
        """An interface's read is of whoever was addressed to talk."""

    def _address_to_listen(self, link: Link, *more: int, deadline: Deadline) -> None:
        """An interface's write is to whoever was addressed to listen."""

    def gpib_command(self, data: bytes) -> int:
        if data:
            self._link().command(data, deadline=self._deadline())
        return len(data)

    def gpib_send_ifc(self) -> None:
        self._link().interface_clear()

    def _ren_modes(self) -> Iterable[RENLineOperation]:
        return _REN_OF_INTERFACE


def _locked(
    method: Callable[Concatenate["Agilent82357Library", _P], _T],
) -> Callable[Concatenate["Agilent82357Library", _P], _T]:
    """The library's method, called holding its lock."""

    @wraps(method)
    def locked(
        self: "Agilent82357Library", /, *args: _P.args, **kwargs: _P.kwargs
    ) -> _T:
        with self._lock:
            return method(self, *args, **kwargs)

    return locked


class Agilent82357Library(VisaLibraryBase):
    """pyvisa's library for the adapters; the module docstring describes
    it.  The library path is the boards' assignment (parse_boards())."""

    @staticmethod
    def get_library_paths() -> Iterable[LibraryPath]:
        """What stands for the library path when none is given: the
        boards' assignment in BOARDS_VARIABLE, else the default
        numbering."""
        if assignment := os.environ.get(BOARDS_VARIABLE):
            return (LibraryPath(assignment, "environment variable"),)
        return (LibraryPath(BY_SERIAL, "default"),)

    @staticmethod
    def get_debug_info() -> DebugInfo:
        return {
            "Version": version(DISTRIBUTION),
            "Adapters": "Agilent 82357A and 82357B, on pyusb",
            BOARDS_VARIABLE: os.environ.get(BOARDS_VARIABLE, "not set"),
        }

    def _init(self) -> None:
        # Board number -> serial number, if assigned; else none.
        self._serials = parse_boards(self.library_path)
        self._bus: UsbBus = LibusbBus()
        # Board number -> the board, for those brought up.
        self._boards: dict[int, _Board] = {}
        # Should close() never shut them down.
        finalize(self, _shut_down, self._bus, self._boards)
        # Handle -> session, and the handles of resource managers.
        self._sessions: dict[int, _Session] = {}
        self._managers: set[int] = set()
        self._handles = count(1)
        # Held through each change to the boards and the sessions, and
        # each look at them.
        self._lock = threading.RLock()

    def _fail(
        self,
        session: VISARMSession | VISASession | VISAEventContext | None,
        status: StatusCode,
        detail: str,
    ) -> NoReturn:
        """Record the error status and raise pyvisa's error for it, with
        `detail` after its text."""
        try:
            self.handle_return_value(session, status)
        except VisaIOError as error:
            if detail:
                error.args = (f"{error.args[0]}  {detail}",)
            raise
        raise AssertionError(f"{status!r} is not an error status")

    def _on(self, session: int, act: Callable[[_Session], _T]) -> _T:
        """What `act` returns of the session's object.  A refusal, and a
        transfer that timed out, is recorded and raised as pyvisa's
        error."""
        handle = VISASession(session)
        with self._lock:
            opened = self._sessions.get(session)
        if opened is None:
            self._fail(handle, StatusCode.error_invalid_object, "no such session")
        with opened.board.lock:
            if opened.closed:
                self._fail(handle, StatusCode.error_invalid_object, "closed")
            try:
                with timeouts_as_visa():
                    return act(opened)
            except _Refused as refused:
                self._fail(handle, refused.status, refused.detail)
            except VisaIOError as error:
                self._fail(handle, StatusCode(error.error_code), "")

    def _adapters(self) -> tuple[dict[int, FoundAdapter], list[FoundAdapter]]:
        """Board number -> its adapter, and every adapter on the bus now,
        each with firmware (uploaded here to any that had none)."""
        found = ready_adapters(bus=self._bus)
        return number_boards(found, self._serials), found

    def _board(self, number: int, resource_name: str) -> _Board:
        """The board, brought up if it has not been."""
        if number in self._boards:
            return self._boards[number]
        adapters, every = self._adapters()
        if number not in adapters:
            numbers = {id(adapter): board for board, adapter in adapters.items()}
            there = "; ".join(
                (f"GPIB{numbers[id(a)]}: " if id(a) in numbers else "no board: ")
                + str(a)
                for a in board_order(every)
            )
            wanted = unnamed = ""
            if number in self._serials:
                wanted = f" (serial number {self._serials[number]})"
                if not all(adapter.named for adapter in every):
                    unnamed = (
                        ".  An adapter with no serial number of its own cannot"
                        f" be assigned a board; {BY_SERIAL!r} numbers it by its"
                        " USB port"
                    )
            self._fail(
                None,
                StatusCode.error_resource_not_found,
                f"{resource_name}: no adapter is GPIB{number}{wanted}."
                f"  Found: {there or 'none'}{unnamed}",
            )
        found = adapters[number]
        for board in self._boards.values():
            used = board.found.device
            if (used.bus, used.address) == (found.device.bus, found.device.address):
                raise AdapterError(
                    f"{resource_name}: {found} is up as GPIB{board.number}:"
                    " the adapters on the bus changed, and so the numbers;"
                    " close the resource manager for the new ones"
                )
        with ExitStack() as stack:
            # Given up again if the bring-up fails.
            stack.callback(self._bus.release, found.device)
            self._bus.claim(found.device)
            link = Link(found.device, found.model)
            stack.callback(_idle_after_failure, link)
            with timeouts_as_visa():
                link.start(DEFAULT_ADDRESS)
            stack.pop_all()
        logger.info(
            "GPIB%d: %s: system controller at address %d",
            number,
            found,
            DEFAULT_ADDRESS,
        )
        board = self._boards[number] = _Board(number, found, link)
        return board

    @_locked
    def open_default_resource_manager(self) -> tuple[VISARMSession, StatusCode]:
        handle = VISARMSession(next(self._handles))
        self._managers.add(handle)
        return handle, self.handle_return_value(handle, StatusCode.success)

    def _check_manager(self, session: VISARMSession) -> None:
        if session not in self._managers:
            self._fail(session, StatusCode.error_invalid_object, "no such manager")

    @_locked
    def open(
        self,
        session: VISARMSession,
        resource_name: str,
        access_mode: AccessModes = AccessModes.no_lock,
        open_timeout: int | None = constants.VI_TMO_IMMEDIATE,
    ) -> tuple[VISASession, StatusCode]:
        """A session on the resource; the board's first brings the adapter
        up.  `open_timeout` is not used."""
        self._check_manager(session)
        try:
            parsed = rname.parse_resource_name(resource_name)
        except rname.InvalidResourceName as error:
            self._fail(session, StatusCode.error_invalid_resource_name, str(error))
        if not isinstance(parsed, rname.GPIBInstr | rname.GPIBIntfc):
            self._fail(
                session,
                StatusCode.error_resource_not_found,
                f"{resource_name}: not GPIB<board>::<address>::INSTR"
                " or GPIB<board>::INTFC",
            )
        if access_mode != AccessModes.no_lock:
            self._fail(
                session,
                StatusCode.error_nonsupported_operation,
                f"{resource_name}: locks are not supported",
            )
        try:
            number = int(parsed.board)
            address = (
                int(parsed.primary_address)
                if isinstance(parsed, rname.GPIBInstr)
                else None
            )
        except ValueError:
            self._fail(
                session,
                StatusCode.error_invalid_resource_name,
                f"{resource_name}: the board and the address are numbers",
            )
        if address is not None and not 0 <= address <= MAX_ADDRESS:
            self._fail(
                session,
                StatusCode.error_invalid_resource_name,
                f"{resource_name}: primary address {address} is not in 0 to"
                f" {MAX_ADDRESS}",
            )
        if isinstance(parsed, rname.GPIBInstr) and parsed.secondary_address is not None:
            self._fail(
                session,
                StatusCode.error_nonsupported_operation,
                f"{resource_name}: secondary addresses are not supported",
            )
        if address is not None and address == self._own_address(number):
            self._fail(
                session,
                StatusCode.error_resource_not_found,
                f"{resource_name}: {address} is the adapter's own address",
            )
        board = self._board(number, resource_name)
        handle = next(self._handles)
        opened: _Session
        if isinstance(parsed, rname.GPIBInstr):
            assert address is not None
            opened = _InstrumentSession(board, handle, parsed, session, address)
        else:
            opened = _InterfaceSession(board, handle, parsed, session)
        self._sessions[handle] = opened
        return VISASession(handle), self.handle_return_value(
            VISASession(handle), StatusCode.success
        )

    def _own_address(self, number: int) -> int:
        """The primary address of the board's adapter, or the one it will
        be brought up at."""
        if number in self._boards:
            return self._boards[number].link.address
        return DEFAULT_ADDRESS

    def _close_session(self, handle: int) -> None:
        opened = self._sessions.pop(handle)
        with opened.board.lock:
            opened.closed = True
            if opened.board.reading == handle:
                opened.board.reading = None

    @_locked
    def close(
        self, session: VISASession | VISAEventContext | VISARMSession
    ) -> StatusCode:
        """Close a session, which sends nothing.  Closing the last
        resource manager closes every session, idles every adapter brought
        up and gives up its USB device."""
        if session in self._managers:
            if len(self._managers) == 1:
                with ExitStack() as held:
                    for board in self._boards.values():
                        held.enter_context(board.lock)
                    for opened in self._sessions.values():
                        opened.closed = True
                    self._sessions.clear()
                    # If idling an adapter raises, the manager stays to be
                    # closed again, as pyvisa does when it is collected; the
                    # devices are given up by then, and nothing is left to
                    # do.
                    _shut_down(self._bus, self._boards)
            self._managers.discard(session)
        elif session in self._sessions:
            self._close_session(session)
        else:
            self._fail(session, StatusCode.error_invalid_object, "no such session")
        return self.handle_return_value(session, StatusCode.success)

    @_locked
    def list_resources(
        self, session: VISARMSession, query: str = "?*::INSTR"
    ) -> tuple[str, ...]:
        """`GPIB<n>::INTFC` of each board that matches `query`, a VISA
        resource expression.  No instrument is listed.  Firmware is
        uploaded to any adapter that has none."""
        self._check_manager(session)
        return rname.filter(
            (f"GPIB{board}::INTFC" for board in sorted(self._adapters()[0])), query
        )

    def read(self, session: VISASession, count: int) -> tuple[bytes, StatusCode]:
        data, status = self._on(session, lambda opened: opened.read(count))
        return data, self.handle_return_value(session, status)

    def write(self, session: VISASession, data: bytes) -> tuple[int, StatusCode]:
        written = self._on(session, lambda opened: opened.write(data))
        return written, self.handle_return_value(session, StatusCode.success)

    def clear(self, session: VISASession) -> StatusCode:
        self._on(session, lambda opened: opened.clear())
        return self.handle_return_value(session, StatusCode.success)

    def read_stb(self, session: VISASession) -> tuple[int, StatusCode]:
        status_byte = self._on(session, lambda opened: opened.read_stb())
        return status_byte, self.handle_return_value(session, StatusCode.success)

    def assert_trigger(
        self, session: VISASession, protocol: TriggerProtocol
    ) -> StatusCode:
        self._on(session, lambda opened: opened.assert_trigger(protocol))
        return self.handle_return_value(session, StatusCode.success)

    def gpib_command(
        self, session: VISASession, command_byte: bytes
    ) -> tuple[int, StatusCode]:
        written = self._on(session, lambda opened: opened.gpib_command(command_byte))
        return written, self.handle_return_value(session, StatusCode.success)

    def gpib_send_ifc(self, session: VISASession) -> StatusCode:
        self._on(session, lambda opened: opened.gpib_send_ifc())
        return self.handle_return_value(session, StatusCode.success)

    def gpib_control_ren(
        self, session: VISASession, mode: RENLineOperation
    ) -> StatusCode:
        self._on(session, lambda opened: opened.gpib_control_ren(mode))
        return self.handle_return_value(session, StatusCode.success)

    def get_attribute(
        self,
        session: VISASession | VISAEventContext | VISARMSession,
        attribute: constants.ResourceAttribute | constants.EventAttribute,
    ) -> tuple[Any, StatusCode]:
        state = self._on(
            session,
            lambda opened: opened.get_attribute(attribute),  # type: ignore[arg-type]
        )
        return state, self.handle_return_value(session, StatusCode.success)

    def set_attribute(
        self,
        session: VISASession,
        attribute: constants.ResourceAttribute,
        attribute_state: Any,
    ) -> StatusCode:
        self._on(
            session, lambda opened: opened.set_attribute(attribute, attribute_state)
        )
        return self.handle_return_value(session, StatusCode.success)

    def _unsupported(self, session: VISASession, what: str) -> NoReturn:
        self._fail(
            session, StatusCode.error_nonsupported_operation, f"{what} not supported"
        )

    def lock(
        self,
        session: VISASession,
        lock_type: constants.Lock,
        timeout: int,
        requested_key: str | None = None,
    ) -> tuple[str, StatusCode]:
        self._unsupported(session, "locks are")

    def unlock(self, session: VISASession) -> StatusCode:
        self._unsupported(session, "locks are")

    def enable_event(
        self,
        session: VISASession,
        event_type: constants.EventType,
        mechanism: constants.EventMechanism,
        context: None = None,
    ) -> StatusCode:
        self._unsupported(session, "events are")

    def disable_event(
        self,
        session: VISASession,
        event_type: constants.EventType,
        mechanism: constants.EventMechanism,
    ) -> StatusCode:
        """Nothing to disable: a resource's close() asks, so not raised."""
        return StatusCode.error_nonsupported_operation

    def discard_events(
        self,
        session: VISASession,
        event_type: constants.EventType,
        mechanism: constants.EventMechanism,
    ) -> StatusCode:
        """Nothing to discard: a resource's close() asks, so not raised."""
        return StatusCode.error_nonsupported_operation
