"""A fake 82357A or 82357B behind a fake USB bus, for tests of code that
uses the backend, with no adapter:

    bus = FakeBus(MODEL_B)
    bus.instruments[22] = FakeInstrument(lambda message: b"ACME,1\\n")
    with installed(bus):
        manager = pyvisa.ResourceManager("@agilent82357")
        ...

Made from the same reading of the protocol as pyvisa_agilent82357.adapter
(its module docstring gives the sources), so it checks the driver against
that reading, not against an adapter.
"""

import errno
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from typing import Any
from unittest.mock import patch
from weakref import WeakValueDictionary

import usb.core
from pyvisa.highlevel import VisaLibraryBase

from pyvisa_agilent82357 import adapter, highlevel
from pyvisa_agilent82357.adapter import (
    BULK_IN,
    ENDED_BY_ABORT,
    ENDED_BY_CHARACTER,
    ENDED_BY_COUNT,
    ENDED_BY_EOI,
    FULL_SPEED_PACKET,
    NOT_ADDRESSED,
    VENDOR_ID,
    Model,
    UsbDevice,
)

# bmRequestType of a vendor request, to and from the device.
VENDOR_OUT = 0x40
VENDOR_IN = 0xC0
# EZ-USB's write to RAM, and the firmware's request with its two wValues.
WRITE_RAM = 0xA0
TRANSFER = 0x04
ABORT = 0xA0
STATUS = 0xB0
# Bulk commands.
WRITE_BUS = 0x01
READ_BUS = 0x03
WRITE_REGISTERS = 0x04
READ_REGISTERS = 0x05
# Registers: the 9914's auxiliary command (written) and address status
# (read), the firmware's hardware control.
AUXILIARY = 3
ADDRESS_STATUS = 2
HARDWARE = 0x0A
# Auxiliary commands that move ATN, and its bit in the address status.
STANDBY = 0x0B
TAKE_CONTROL = 0x0C
ATN = 0x20
# The auxiliary command that ends the 9914's chip reset; with SET, that
# begins it.  The hardware control register's bit for the 9914 out of its
# hardware reset.
CHIP_RESET = 0x00
HW_9914_RUNNING = 0x01
# Auxiliary commands that release IFC and REN; with SET, that assert them.
INTERFACE_CLEAR = 0x0F
REMOTE_ENABLE = 0x10
SET = 0x80
# The hardware control register at power-up; an arbitrary value.
HARDWARE_AT_RESET = 0xA8
# Flags of a bus write and of a bus read.
WRITE_EOI = 0x01
WRITE_SLOW = 0x04
WRITE_ATN = 0x10
READ_UNTIL_CHARACTER = 0x04
# A status reply's state byte: a transfer has finished.
FINISHED = 0x01
# An interrupt packet's first byte saying a write ended; the flags follow.
WRITE_ENDED = 0x02
# The register holding the adapter's own address.
OWN_ADDRESS = 4
# The write-end packet of an aborted write, none of its bytes written, and
# how long an interrupt transfer must wait to get it, ms.
WRITE_ABORTED = bytes([WRITE_ENDED, ENDED_BY_ABORT, 0, 0, 0, 0, 0, 0])
WRITE_END_WAIT_MS = 50
# Bus commands.
LISTEN = 0x20
TALK = 0x40
UNLISTEN = 0x3F
UNTALK = 0x5F
GO_TO_LOCAL = 0x01
SELECTED_DEVICE_CLEAR = 0x04
GROUP_EXECUTE_TRIGGER = 0x08
LOCAL_LOCKOUT = 0x11
DEVICE_CLEAR = 0x14
SERIAL_POLL_ENABLE = 0x18
SERIAL_POLL_DISABLE = 0x19
# The status byte's bit saying the instrument requests service.
REQUESTING_SERVICE = 0x40
ADDRESSES = range(31)
# The USB address a fake bus gives its first device.
FIRST_ADDRESS = 5
# The USB bus every fake device is on, and the port of a bus's first.
USB_BUS = 1
FIRST_PORT = 1
# The serial number of a fake bus's first adapter.
FIRST_SERIAL = "MY00000001"


def timed_out() -> Exception:
    error: Exception = usb.core.USBTimeoutError("timed out")
    return error


class FakeInstrument:
    """An instrument on the fake GPIB.  Each message it hears goes to
    `answer`, whose reply, if any, it says next, EOI on its last byte.  A
    serial poll reads `status_byte` and ends its request for service.
    `clears`, `triggers` and `locals` count the device clears, group
    execute triggers and go-to-locals it took."""

    def __init__(self, answer: Callable[[bytes], bytes | None] | None = None) -> None:
        self.answer = answer
        # Every message heard, in order.
        self.heard: list[bytes] = []
        # Messages waiting to be read.
        self.output: deque[bytes] = deque()
        self.clears = 0
        self.triggers = 0
        self.locals = 0
        self.status_byte = 0

    def hear(self, message: bytes) -> None:
        self.heard.append(message)
        if self.answer and (reply := self.answer(message)) is not None:
            self.output.append(reply)

    def clear(self) -> None:
        self.clears += 1
        self.output.clear()


class FakeAdapter:
    """An adapter as a pyusb device: the EZ-USB loader while it has no
    firmware, the firmware's commands once it has.

    A read's reply that fills whole bulk packets (`packet` bytes each) is
    followed by a zero-length packet, which stays for the next bulk-in
    transfer unless this one asked for more than the reply.

    As the firmware does, it sends data only after it saw its own talk
    address, and reads only after its own listen address, in command bytes
    written with the slow flag; otherwise the transfer ends at once with
    NOT_ADDRESSED and nothing goes over the bus.

    `instruments` are on its bus by primary address.  Bus commands are
    taken only if there is an instrument, any, to accept them, and with ATN,
    which a 9914 in either of its resets does not assert.  Without an
    acceptor they never complete.  A write to an address
    with no instrument never completes; aborted, it ends with a write-end
    packet that says so, which comes only to an interrupt transfer that
    waits WRITE_END_WAIT_MS.  A read with nothing to read never
    answers, until it is aborted.

    With `late_part`, whole packets of bytes, a read's transfer times out
    with that many bytes of the message handed over and the adapter still
    reading: the rest comes at the abort.  With `ends_late`, a reply is
    whole but its transfer ends only as it times out.  Either, and a
    transfer that times out, tells `elapse` the time that took, s.
    With `gone_at_release`, the loader's request that lets the CPU run
    fails, the adapter having left the bus.  `serial` is its serial-number
    string, which it has only with its firmware.
    """

    idVendor = VENDOR_ID

    def __init__(
        self,
        model: Model,
        *,
        ready: bool,
        address: int = FIRST_ADDRESS,
        released: Callable[[], None] | None = None,
        instruments: dict[int, FakeInstrument] | None = None,
        serial: str | None = None,
        port_numbers: tuple[int, ...] | None = (FIRST_PORT,),
    ) -> None:
        self.model = model
        self.ready = ready
        self.idProduct = model.ready_id if ready else model.bare_id
        self.bus = USB_BUS
        self.address = address
        self.port_numbers = port_numbers
        # The serial-number string, which only the firmware has.
        self.serial_number = serial if ready else None
        # Called when the loader lets the CPU run.
        self._released = released
        self.instruments = {} if instruments is None else instruments
        # Loader: each (address, bytes) written to RAM while the CPU was
        # held, and each value written to CPUCS.
        self.ram: list[tuple[int, bytes]] = []
        self.cpucs: list[int] = []
        # Firmware: each (register, value) written, in order.
        self.register_writes: list[tuple[int, int]] = []
        self.registers: dict[int, int] = {HARDWARE: HARDWARE_AT_RESET}
        self.atn = False
        # The 9914 held by its chip reset auxiliary command.
        self.chip_reset = False
        # REN, the pulses of IFC, and the local lockouts sent.
        self.ren = False
        self.interface_clears = 0
        self.lockouts = 0
        # Each run of bus commands, and each (data, EOI) sent.
        self.commands: list[bytes] = []
        self.sent: list[tuple[bytes, bool]] = []
        # Each bus read asked for: (count, flags, end character).
        self.reads: list[tuple[int, int, int]] = []
        # wIndex of each abort.
        self.aborts: list[int] = []
        self.listeners: set[int] = set()
        self.talker: int | None = None
        # Between serial poll enable and disable.
        self.serial_poll = False
        # The message being read from the talker, not yet all taken.
        self._saying = b""
        # A bus read that has not answered: (count, flags, end character).
        self._pending: tuple[int, int, int] | None = None
        self._bulk_in: deque[bytes] = deque()
        self._interrupts: deque[bytes] = deque()
        # Count and flags of the last write, and the status's finished
        # bit: set when a read or write ends, cleared by a bulk OUT packet
        # and by reading the status.
        self._written = 0
        self._flags = 0
        self._finished = False
        # The firmware's own note of being addressed to talk and to listen.
        self.talking = False
        self.listening = False
        self.late_part = 0
        # A write is on the bus and has not ended.
        self._writing = False
        # The write-end packet of an aborted write, not yet taken.
        self._aborted_write: bytes | None = None
        self.packet = FULL_SPEED_PACKET
        self.gone_at_release = False
        # Bulk commands sent during a read or write, and so not taken.
        self.refused = 0
        self.ends_late = False
        # Called with the seconds a transfer that timed out took.
        self.elapse: Callable[[float], None] | None = None

    def ctrl_transfer(
        self,
        bmRequestType: int,
        bRequest: int,
        wValue: int = 0,
        wIndex: int = 0,
        data_or_wLength: Any = None,
        timeout: int | None = None,
    ) -> Any:
        assert timeout
        if not self.ready:
            assert (bmRequestType, bRequest, wIndex) == (VENDOR_OUT, WRITE_RAM, 0)
            return self._load(wValue, bytes(data_or_wLength))
        assert (bmRequestType, bRequest) == (VENDOR_IN, TRANSFER)
        if wValue == STATUS:
            # Six bytes, however many are asked for.
            assert data_or_wLength >= 6
            state = FINISHED if self._finished else 0
            self._finished = False
            return bytes([state, self._flags]) + self._written.to_bytes(4, "little")
        assert wValue == ABORT and data_or_wLength == 2
        self.aborts.append(wIndex)
        if self._writing:
            self._writing = False
            self._aborted_write = WRITE_ABORTED
        if self._pending is not None and wIndex:
            self._bulk_in.append(bytes([ENDED_BY_ABORT]))
            self._saying = b""
        self._pending = None
        return bytes([~ABORT & 0xFF, 0])

    def _load(self, address: int, data: bytes) -> int:
        if address == self.model.cpucs:
            self.cpucs.append(data[0])
            if self.cpucs[-2:] == [1, 0] and self._released:
                self._released()
                if self.gone_at_release:
                    raise usb.core.USBError("No such device", errno=errno.ENODEV)
        else:
            assert self.cpucs[-1:] == [1], "RAM written while the CPU runs"
            self.ram.append((address, data))
        return len(data)

    def write(self, endpoint: int, data: bytes, timeout: int | None = None) -> int:
        assert self.ready and timeout and endpoint == self.model.bulk_out
        if self._pending is not None or self._writing:
            # The firmware takes no command until a read or write has
            # ended: the endpoint NAKs.
            self.refused += 1
            self._elapse(timeout)
            raise timed_out()
        command, body = data[0], data[1:]
        self._finished = False
        if command == WRITE_REGISTERS:
            pairs = body[1:]
            assert len(pairs) == 2 * body[0] <= 62
            for register, value in zip(pairs[::2], pairs[1::2], strict=True):
                self._write_register(register, value)
            self._bulk_in.append(bytes([~command & 0xFF, 0]))
        elif command == READ_REGISTERS:
            assert len(body) == 1 + body[0]
            values = bytes(self._read_register(register) for register in body[1:])
            self._bulk_in.append(bytes([~command & 0xFF, 0]) + values)
        elif command == WRITE_BUS:
            flags, count = body[2], int.from_bytes(body[3:7], "little")
            assert count == len(body[7:])
            self._write_bus(body[7:], flags)
        elif command == READ_BUS:
            assert len(body) == 8
            self._pending = (int.from_bytes(body[3:7], "little"), body[2], body[7])
            self.reads.append(self._pending)
            if not self.listening:
                self._pending = None
                self._bulk_in.append(bytes([NOT_ADDRESSED]))
        else:
            raise AssertionError(f"bulk command {command:#04x}")
        return len(data)

    def _write_register(self, register: int, value: int) -> None:
        self.register_writes.append((register, value))
        if register != AUXILIARY:
            self.registers[register] = value
        elif value == CHIP_RESET | SET:
            self.chip_reset = True
            self.atn = False
        elif value == CHIP_RESET:
            self.chip_reset = False
        elif value == TAKE_CONTROL:
            # A 9914 in reset, the chip's or the hardware's, takes no
            # control.
            self.atn = self.running
        elif value == STANDBY:
            self.atn = False
        elif value & ~SET == REMOTE_ENABLE:
            self.ren = bool(value & SET)
        elif value == INTERFACE_CLEAR | SET:
            # The instruments are unaddressed; the firmware's own note of
            # talking and listening is not its 9914's, and stays.
            self.interface_clears += 1
            self.listeners.clear()
            self.talker = None

    @property
    def running(self) -> bool:
        """The 9914 is out of both of its resets."""
        return bool(self.registers[HARDWARE] & HW_9914_RUNNING) and not self.chip_reset

    def _read_register(self, register: int) -> int:
        if register == ADDRESS_STATUS:
            return ATN if self.atn else 0
        return self.registers[register]

    def _write_bus(self, data: bytes, flags: int) -> None:
        if flags & WRITE_ATN:
            assert self.atn, "bus commands without ATN"
            self.commands.append(data)
            if not self.instruments:
                # No acceptor: the first byte is never taken.
                self._writing = True
                return
            for code in data:
                self._command(code)
            if flags & WRITE_SLOW:
                own = self.registers.get(OWN_ADDRESS)
                self.talking = self.talker == own
                self.listening = own in self.listeners
        elif not self.talking:
            self._end_write(0, NOT_ADDRESSED)
            return
        else:
            assert not self.atn, "data with ATN"
            eoi = bool(flags & WRITE_EOI)
            self.sent.append((data, eoi))
            heard = [a for a in self.listeners if a in self.instruments]
            if not heard:
                self._writing = True
                return
            for address in heard:
                self.instruments[address].hear(data)
        self._end_write(len(data), ENDED_BY_COUNT)

    def _end_write(self, written: int, flags: int) -> None:
        self._written, self._flags = written, flags
        self._finished = True
        self._interrupts.append(
            bytes([WRITE_ENDED, flags]) + written.to_bytes(4, "little") + b"\0\0"
        )

    def _command(self, code: int) -> None:
        if code == UNLISTEN:
            self.listeners.clear()
        elif code & ~0x1F == LISTEN:
            self.listeners.add(code & 0x1F)
        elif code == UNTALK:
            self.talker = None
        elif code == SERIAL_POLL_ENABLE:
            self.serial_poll = True
        elif code == SERIAL_POLL_DISABLE:
            self.serial_poll = False
        elif code & ~0x1F == TALK:
            if self.talker != code & 0x1F:
                self._saying = b""
            self.talker = code & 0x1F
        elif code in (SELECTED_DEVICE_CLEAR, DEVICE_CLEAR):
            cleared = ADDRESSES if code == DEVICE_CLEAR else self.listeners
            for address in self.instruments.keys() & cleared:
                self.instruments[address].clear()
                if address == self.talker:
                    self._saying = b""
        elif code == GROUP_EXECUTE_TRIGGER:
            for address in self.listeners & self.instruments.keys():
                self.instruments[address].triggers += 1
        elif code == GO_TO_LOCAL:
            for address in self.listeners & self.instruments.keys():
                self.instruments[address].locals += 1
        elif code == LOCAL_LOCKOUT:
            self.lockouts += 1
        else:
            raise AssertionError(f"bus command {code:#04x}")

    def _answer_read(self) -> bytes | None:
        """The reply to the pending read, if the talker has anything."""
        assert self._pending is not None and not self.atn
        count, flags, character = self._pending
        talker = self.instruments.get(self.talker) if self.talker is not None else None
        if self.serial_poll:
            if talker is None:
                return None
            assert count == 1, "a serial poll reads one byte"
            status = talker.status_byte
            talker.status_byte &= ~REQUESTING_SERVICE
            self._pending = None
            return bytes([status, ENDED_BY_COUNT])
        if not self._saying and talker and talker.output:
            self._saying = talker.output.popleft()
        if not self._saying:
            return None
        data = self._saying[:count]
        ended = 0
        if flags & READ_UNTIL_CHARACTER and character in data:
            data = data[: data.index(character) + 1]
            ended |= ENDED_BY_CHARACTER
        self._saying = self._saying[len(data) :]
        if not self._saying:
            ended |= ENDED_BY_EOI
        if len(data) == count:
            ended |= ENDED_BY_COUNT
        self._pending = None
        return data + bytes([ended])

    def read(
        self, endpoint: int, size_or_buffer: int, timeout: int | None = None
    ) -> Any:
        assert self.ready and timeout
        if endpoint == self.model.interrupt_in:
            if self._interrupts:
                return self._interrupts.popleft()
            if self._aborted_write is None or timeout < WRITE_END_WAIT_MS:
                self._elapse(timeout)
                raise timed_out()
            packet, self._aborted_write = self._aborted_write, None
            return packet
        assert endpoint == BULK_IN
        # Only a read with room for the reply takes it.
        if (
            not self._bulk_in
            and self._pending is not None
            and size_or_buffer > self._pending[0]
        ):
            if (part := self._late_part()) is not None:
                self._elapse(timeout)
                return part
            if (reply := self._answer_read()) is not None:
                self._bulk_in.append(reply)
                if self.ends_late:
                    self._elapse(timeout)
        if not self._bulk_in:
            self._elapse(timeout)
            raise timed_out()
        assert len(self._bulk_in[0]) <= size_or_buffer
        reply = self._bulk_in.popleft()
        if reply and len(reply) % self.packet == 0 and len(reply) == size_or_buffer:
            self._bulk_in.appendleft(b"")
        return reply

    def _elapse(self, timeout_ms: int) -> None:
        if self.elapse:
            self.elapse(timeout_ms / 1000)

    def _late_part(self) -> bytes | None:
        """The first `late_part` bytes of the talker's message, if it has
        more than that; the read stays pending."""
        talker = self.instruments.get(self.talker) if self.talker is not None else None
        if not self.late_part or self.serial_poll or talker is None:
            return None
        # The firmware hands bytes over in full packets as they come.
        assert self.late_part % self.packet == 0
        if not self._saying and talker.output:
            self._saying = talker.output.popleft()
        if len(self._saying) <= self.late_part:
            return None
        part, self._saying = (
            self._saying[: self.late_part],
            self._saying[self.late_part :],
        )
        return part

    @property
    def unread(self) -> int:
        """Bulk-in replies and interrupt packets nobody took."""
        return (
            len(self._bulk_in)
            + len(self._interrupts)
            + (self._aborted_write is not None)
        )


class FakePort:
    """A USB port of a fake bus with an adapter in it, which leaves and
    comes back at the bus's next address when its loader lets the CPU run:
    with firmware after `uploads_needed` uploads, the model's count unless
    given, and after `absent` polls of the bus.  With `returns` false it
    never comes back.  `instruments`, by primary address, are on its GPIB."""

    def __init__(
        self,
        bus: "FakeBus",
        model: Model,
        *,
        port_numbers: tuple[int, ...] | None,
        serial: str | None,
        ready: bool = True,
        absent: int = 2,
        returns: bool = True,
        uploads_needed: int | None = None,
    ) -> None:
        self._bus = bus
        self.model = model
        self.port_numbers = port_numbers
        self.serial = serial
        self.uploads_needed = (
            model.uploads if uploads_needed is None else uploads_needed
        )
        self.instruments: dict[int, FakeInstrument] = {}
        self.absent = absent
        self.returns = returns
        self.uploads = 0
        # Every device there has been in the port, the latest last.
        self.history: list[FakeAdapter] = []
        # Polls of the bus still to answer with nothing.
        self._away = 0
        self._present = True
        self._plug(ready)

    def _plug(self, ready: bool) -> None:
        self.history.append(
            FakeAdapter(
                self.model,
                ready=ready,
                address=self._bus.next_address(),
                released=self._unplug,
                instruments=self.instruments,
                serial=self.serial,
                port_numbers=self.port_numbers,
            )
        )

    def _unplug(self) -> None:
        self.uploads += 1
        self._away = self.absent
        self._present = self.returns
        self._plug(self.uploads >= self.uploads_needed)

    def uploaded_elsewhere(self) -> None:
        """Another process's upload to the adapter: it leaves and comes
        back, as from one of this process's."""
        self._unplug()

    @property
    def adapter(self) -> FakeAdapter:
        return self.history[-1]

    def poll(self) -> FakeAdapter | None:
        """The adapter, if it is on the bus at this poll of it."""
        if not self._present:
            return None
        if self._away:
            self._away -= 1
            return None
        return self.adapter


class FakeBus:
    """A USB bus with an adapter in its first port (FakePort, which the
    keywords are for), and one in another port for each add().  `adapter`,
    `history`, `instruments` and `uploads` are the first port's."""

    def __init__(
        self, model: Model, *, serial: str | None = FIRST_SERIAL, **port: Any
    ) -> None:
        self.model = model
        # USB addresses given so far.
        self._plugged = 0
        self.ports: list[FakePort] = []
        self.claimed: list[UsbDevice] = []
        self.released: list[UsbDevice] = []
        # Every device guarded, in order.
        self.guarded: list[UsbDevice] = []
        # Each guard's start and end: ("held" or "let go", the device).
        self.guards: list[tuple[str, UsbDevice]] = []
        # What another process does while the next guard waits for it.
        self.meanwhile: Callable[[], None] | None = None
        self.add(model, serial=serial, **port)

    def add(self, model: Model, *, serial: str | None, **port: Any) -> FakePort:
        """Another adapter, in the next port."""
        self.ports.append(
            FakePort(
                self,
                model,
                port_numbers=(FIRST_PORT + len(self.ports),),
                serial=serial,
                **port,
            )
        )
        return self.ports[-1]

    def next_address(self) -> int:
        self._plugged += 1
        return FIRST_ADDRESS + self._plugged - 1

    @property
    def adapter(self) -> FakeAdapter:
        return self.ports[0].adapter

    @property
    def history(self) -> list[FakeAdapter]:
        return self.ports[0].history

    @property
    def instruments(self) -> dict[int, FakeInstrument]:
        return self.ports[0].instruments

    @property
    def uploads(self) -> int:
        return self.ports[0].uploads

    def devices(self) -> Sequence[UsbDevice]:
        return [device for port in self.ports if (device := port.poll())]

    def serial(self, device: UsbDevice) -> str | None:
        assert isinstance(device, FakeAdapter)
        return device.serial_number

    def claim(self, device: UsbDevice) -> None:
        self.claimed.append(device)

    def release(self, device: UsbDevice) -> None:
        self.released.append(device)

    @contextmanager
    def guard(self, device: UsbDevice, timeout_s: float) -> Iterator[None]:
        """Raises FileNotFoundError for a device a later one has replaced
        in its port, as its file is gone."""
        if all(device is not port.adapter for port in self.ports):
            raise FileNotFoundError(f"USB address {device.address}")
        self.guarded.append(device)
        self.guards.append(("held", device))
        if self.meanwhile:
            meanwhile, self.meanwhile = self.meanwhile, None
            meanwhile()
        try:
            yield
        finally:
            self.guards.append(("let go", device))


# The waits for a real adapter, s, which the fake needs none of.
_WAITS = ("REENUMERATION_POLL_S", "INTERFACE_CLEAR_S", "BUS_SETTLE_S")


@contextmanager
def installed(bus: FakeBus) -> Iterator[FakeBus]:
    """Within, the backend and the command use `bus` for USB and skip the
    waits for a real adapter.  A resource manager is to be opened within
    and closed before its end: pyvisa keeps one library for each library
    path, and a fresh registry of them is used within."""
    with ExitStack() as stack:
        for module in (adapter, highlevel):
            stack.enter_context(patch.object(module, "LibusbBus", lambda: bus))
        for wait in _WAITS:
            stack.enter_context(patch.object(adapter, wait, 0.0))
        stack.enter_context(
            patch.object(VisaLibraryBase, "_registry", WeakValueDictionary())
        )
        yield bus
