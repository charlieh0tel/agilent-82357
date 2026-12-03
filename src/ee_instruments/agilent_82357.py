"""Agilent 82357A and 82357B USB/GPIB adapters in user space, on pyusb.

No kernel module and no linux-gpib library.  Agilent82357 opens resources
as a pyvisa resource manager does, so a driver built on scpi.MessageInstrument
takes it in the manager's place: `HP8560E(Agilent82357(), "GPIB0::11::INSTR")`.

Tried on an 82357B with a Keithley 2015 at address 22, through
keithley_2015: queries (about 100 a second), readings, the error queue, a
serial poll, a refused command, a read with nothing to say (a timeout,
then settle() and the next query answered), replies of 496 to 3200 bytes,
one of exactly 512 (a whole packet of data, the flags in a packet of
their own), and reads ended by a count of 511 and of 512 with the rest
read after.  Tried on an 82357A with no instrument on the bus only: the
firmware upload, the bring-up, register reads, and a write, a read, a
serial poll and a device clear to an address nobody is at, each a timeout
after which the adapter answers again; no byte has gone to or come from an
instrument through an 82357A.  The rest is run only against a fake adapter
(tests/fake_agilent_82357.py), made from the same reading of the sources.

Sources.  Agilent publishes no description of the adapter's USB protocol.
Everything here about it is the protocol as the linux-gpib agilent_82357a
driver uses it (Linux drivers/gpib/agilent_82357a/, GPL-2.0), read for its
facts; no code is taken from it.  The firmware upload is as fxload does it
(ezusb.c) and as the README beside the firmware says
(https://github.com/fmhess/linux_gpib_firmware, agilent_82357a/).  The 9914
register numbers and auxiliary commands are the TMS9914A's; the bus command
bytes are IEEE 488.1's.  docs/agilent_82357_protocol.md is the protocol as
the two firmware images implement it, read from their code; what is said
here to be the firmware's is from it.

USB IDs, vendor 0x0957:

- 82357A: 0x0007 without firmware, 0x0107 with; bulk out 0x04, interrupt
  in 0x86.
- 82357B: 0x0518 without firmware, 0x0718 with; bulk out 0x06, interrupt
  in 0x88.
- Both: bulk in 0x82.

Firmware.  The adapter has none until it is uploaded, at every power-up.
The files are linux-gpib's, from the firmware repository above:
`82357a_fw.hex` (82357A) and `measat_releaseX1.8.hex` (82357B), Intel HEX.
Copies are in third_party/keysight/ (third_party/NOTICE has their source
and checksums); they are not installed with the package, so the file or
its directory is given, or named by AGILENT_82357_FIRMWARE.  Both images
end below their model's RAM, and their code addresses the CPUCS given
here: 0x7Fxx registers in the 82357A's, 0xE6xx in the 82357B's.  The
upload is the EZ-USB download to
RAM: vendor request 0xA0 writes memory at the address in wValue; 1 written
to the CPUCS register holds the 8051 in reset, each HEX record is written,
0 releases it, and the adapter leaves the bus and comes back.  CPUCS is at
0x7F92 in the 82357A (fxload's default type, the first EZ-USB FX) and at
0xE600 in the 82357B (an FX2; fxload `-t fx2`).  The 82357B comes back
from its first upload still without firmware, at a new bus address, and
takes a second.

Protocol.  A command is one bulk-out transfer; its reply is one bulk-in
transfer whose first byte is the command's complement and whose second is
an error code, 0 for none.

- 0x04 writes registers: a count, then (register, value) pairs.
- 0x05 reads registers: a count, then the registers; the values follow the
  error code.
- 0x01 writes bus bytes: two address bytes (unused here), flags, the count
  as 32 bits, least significant byte first, then the bytes.  It has no
  bulk-in reply: completion is bit 1 of the first byte of an interrupt-in
  packet, and vendor request 0x04 with wValue 0xB0 then answers 6 bytes,
  the firmware's: a state byte, the transfer's flags, and the count
  written in bytes 2 to 5.
- 0x03 reads bus bytes: two address bytes (unused), flags, the count as 32
  bits, the end character.  The reply is the bytes, then one byte of flags
  saying what ended the read (EOI 0x01, end character 0x08, abort 0x10,
  count 0x20, the firmware's own addressing unfinished 0x40, the adapter
  not addressed 0x80).  The same flags are in a write's status.  Write
  flag 0x02 and read flag 0x01, which the reference sets, are tested by
  neither firmware and are not sent.  The firmware sends the bytes in
  full packets as they come
  and always ends the reply with a short packet: a zero-length one when
  the bytes and the flags byte fill their last packet.  So a reply is
  asked for with room to spare (_reply_size()), for the transfer to end on
  that short packet and take it; asked for at exactly the count and one,
  the zero-length packet would stay, to be the next command's reply.
- Vendor request 0x04 with wValue 0xA0 aborts a transfer; wIndex 1 makes a
  read hand over what it has.  It answers 0x5F and an error code.

Registers 0 to 7 are the TMS9914A's; 0x0A, 0x0B, 0x0D and 0x0E are the
firmware's (hardware control, LEDs, protocol control, T1 delay).  Register
0x0C, which the reference writes to reset the adapter, does nothing in
either firmware, and nothing else resets it: the bring-up's own writes
are what set its state, the auxiliary commands 0x09 and 0x0A among them,
which clear the firmware's own note of listening and talking.  The adapter
is always system controller, with a primary address only, and compares all
8 bits of an end character.

The adapter has no timeout of its own: a read lasts until the USB transfer
times out, and then the transfer is aborted, what was read is dropped and
the bus is free for the next operation.  A transfer that hands over bytes
as it times out is aborted too, and is a timeout if the adapter was still
reading.  A timed-out read or write raises
pyvisa.errors.VisaIOError with StatusCode.error_timeout, which is what a
pyvisa resource raises, so MessageInstrument.read() raises TimeoutError.
So does any other USB transfer of a resource's that times out (a register
command, a read's request), and scpi's settle() takes it as it takes a
pyvisa resource's.  An abort that itself fails after a timeout is logged,
and the timeout is what is raised.  Any other USB error (the adapter
unplugged, a stalled endpoint) is raised as pyusb's usb.core.USBError.
Every wait is bounded: a timeout that is not a finite positive number is
refused.

Not here: service requests (a serial poll reads one instrument's status
byte, but nothing waits for SRQ), parallel poll, secondary
addresses, more than one adapter, telling a write to an address with no
listener from a write that timed out.  The interrupt endpoint is read only
for a write's completion.

To check on a real adapter, none of it tried:

- the USB IDs and endpoints of both models, in both states;
- the upload: CPUCS at 0x7F92 for the 82357A; that the 82357B takes
  exactly two; how long the adapter is off the bus (REENUMERATION_TIMEOUT_S);
  whether it takes commands as soon as it is back; whether the request that
  releases the CPU fails as the adapter leaves (a USB error from it is
  logged and the adapter waited for all the same, as fxload lets a device
  that has gone pass);
- bring-up: the register writes of _SETUP_9914, _SETUP_REST and
  idle(), the interface
  clear and remote enable, the adapter's own address (21 here);
- addressing: bus commands are sent as bytes under ATN and the adapter is
  told not to address (flag 0x08 in a write, 0x02 in a read), as the
  reference does.  The firmware watches command bytes written with flags
  0x10 and 0x04 for its own talk and listen address, and sends data only
  when it saw the first and reads only when it saw the second; that it
  then talks and listens on the bus;
- EOI: sent with the last byte of a write (flag 0x01); a read ended by it
  (always: the firmware tests no flag for it); a read ended by an end
  character; a read ended by its count;
- a reply whose bytes and flags byte fill whole USB packets (a read of 63
  bytes ended by its count): that a zero-length packet follows, as the
  firmware's code has it;
- a serial poll: that a read of one byte after serial poll enable hands
  over the status byte, whether or not the instrument sends EOI with it,
  and that the bus is as before after serial poll disable and untalk;
- a read that times out: that the abort's reply is one bulk-in transfer
  within ABORT_REPLY_TIMEOUT_MS, and that the next operation works;
- a bulk-in transfer that ends only as it times out: pyusb hands over what
  arrived (usb/backend/libusb1.py) and raises nothing, and the firmware
  sends full packets before the read ends, so a reply that comes at or
  after the timeout is followed by an abort, as a timeout is.  If the
  abort frees a reply, the adapter was still reading and the read timed
  out; if it frees none, what came is the whole reply, its short packet
  having come as the timeout passed.  That an abort with nothing in
  progress does no harm;
- a write's completion packet: after an aborted write the firmware still
  sends one, with the abort flag, and it is waited for
  (WRITE_END_TIMEOUT_MS) and dropped; that none is left over from an aborted
  write, and that unread packets (a read's completion, a service request)
  do no harm;
- the T1 delay (T1_NS), which the reference sets to 800 ns; IEEE 488.1's
  is 2000 ns;
- the Linux agilent_82357a module, if loaded, holds the adapter: it is
  detached here.
"""

import argparse
import logging
import math
import os
import re
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, Self

import pyvisa
import usb.core
import usb.util
from pyvisa.constants import StatusCode

from ee_instruments.scpi import MS_PER_S

logger = logging.getLogger(__name__)

VENDOR_ID = 0x0957
# Bulk in, both models.
BULK_IN = 0x82
# The adapter's one interface.
INTERFACE = 0
# Where the firmware file is looked for when no path is given: a file, or a
# directory holding the files under linux-gpib's names.
FIRMWARE_VARIABLE = "AGILENT_82357_FIRMWARE"
# Where linux-gpib's udev rules look for the files.
FIRMWARE_DIRS = (
    Path("/usr/local/share/usb/agilent_82357a"),
    Path("/usr/share/usb/agilent_82357a"),
)
FIRMWARE_SOURCE = "https://github.com/fmhess/linux_gpib_firmware (agilent_82357a/)"
# How long an adapter may be off the bus after an upload.
REENUMERATION_TIMEOUT_S = 10.0
REENUMERATION_POLL_S = 0.1
# The adapter's own primary address; HP's controllers are at 21.
DEFAULT_ADDRESS = 21
# The highest primary address; 31 is unlisten and untalk.
MAX_ADDRESS = 30
# A resource's timeout until it is set, ms; pyvisa's.
DEFAULT_TIMEOUT_MS = 2000.0
# The most bytes asked of the adapter in one read of a message.
READ_CHUNK = 16384
# A bulk-in transfer for a read's reply is a whole number of these: a
# multiple of both bulk packet sizes, 64 and the high-speed 82357B's 512.
REPLY_BLOCK = 512
# Timeouts of the reference, ms: a register command and its reply, a
# register read's reply, a control request, the reply an abort releases.
REGISTER_TIMEOUT_MS = 1000
REGISTER_READ_TIMEOUT_MS = 10000
CONTROL_TIMEOUT_MS = 100
ABORT_REPLY_TIMEOUT_MS = 100
# A firmware upload's requests, ms.
UPLOAD_TIMEOUT_MS = 1000
# The write-end packet the firmware sends after an aborted write is waited
# for this long, ms.
WRITE_END_TIMEOUT_MS = 100
# Held with IFC asserted (IEEE 488.1 asks 100 us).
INTERFACE_CLEAR_S = 0.001
# The T1 delay the reference sets, and the register's step and range.
T1_NS = 800
T1_STEP_NS = 21
T1_BITS = range(0x11, 0x73)
# Address status readings taken for ATN before giving up.
ATN_POLLS = 10

# bmRequestType: vendor, to and from the device.
_VENDOR_OUT = 0x40
_VENDOR_IN = 0xC0
# EZ-USB's own request: write RAM at wValue.
_WRITE_RAM = 0xA0
_CPU_HELD = 1
_CPU_RUNNING = 0
# The firmware's request, and its wValue for an abort and for the status of
# the last write; an abort's wIndex to make a read hand over what it has.
_TRANSFER = 0x04
_ABORT = 0xA0
_STATUS = 0xB0
_FLUSH = 0x01
_ABORT_REPLY_SIZE = 2
_STATUS_SIZE = 6
# Where the count written is in a status reply.
_STATUS_COUNT = slice(2, 6)

# Bulk commands; a reply begins with the command's complement.
_WRITE_BUS = 0x01
_READ_BUS = 0x03
_WRITE_REGISTERS = 0x04
_READ_REGISTERS = 0x05
# The most a register reply holds.
_REGISTER_REPLY_SIZE = 0x20
_MAX_REGISTER_WRITES = 31

# Flags of a bus write.
_WRITE_EOI = 0x01
_WRITE_SLOW = 0x04
_WRITE_NO_ADDRESS = 0x08
_WRITE_ATN = 0x10
# Flags of a bus read; EOI ends one whatever they are.
_READ_NO_ADDRESS = 0x02
_READ_UNTIL_CHARACTER = 0x04
# What ended a transfer: a bus read's reply's last byte, and the second
# byte of a write's status.
ENDED_BY_EOI = 0x01
ENDED_BY_CHARACTER = 0x08
ENDED_BY_ABORT = 0x10
ENDED_BY_COUNT = 0x20
ADDRESSING_UNFINISHED = 0x40
NOT_ADDRESSED = 0x80
# Flag -> what it says, for messages.
_ENDINGS = {
    ENDED_BY_EOI: "EOI",
    ENDED_BY_CHARACTER: "end character",
    ENDED_BY_ABORT: "aborted",
    ENDED_BY_COUNT: "count reached",
    ADDRESSING_UNFINISHED: "the adapter's addressing did not finish",
    NOT_ADDRESSED: "the adapter is not addressed",
}
# Where the flags are in a status reply.
_STATUS_FLAGS = 1

# Interrupt packet: its size, and the bit of its first byte for a write done.
_INTERRUPT_SIZE = 8
_WRITE_COMPLETE = 0x02

# Error codes in a reply.
_NO_ERROR = 0
_FLUSHING = 6
_ERRORS = {
    1: "invalid command",
    2: "invalid parameter",
    3: "invalid register",
    4: "bus read failed",
    5: "bus write failed",
    6: "flushing",
    7: "already flushing",
    8: "unsupported",
    9: "other",
}

# TMS9914A registers, as written.
_MASK_0 = 0
_MASK_1 = 1
_AUXILIARY = 3
_ADDRESS = 4
_SERIAL_POLL = 5
_PARALLEL_POLL = 6
# TMS9914A registers, as read.
_ADDRESS_STATUS = 2
# The firmware's registers.
_HARDWARE = 0x0A
_LEDS = 0x0B
_PROTOCOL = 0x0D
_T1 = 0x0E

# TMS9914A auxiliary commands; _SET with one sets what it otherwise clears.
_SET = 0x80
_CHIP_RESET = 0x00
_RELEASE_DAC_HOLDOFF = 0x01
_HOLDOFF_ON_END = 0x04
_NEW_BYTE_AVAILABLE_FALSE = 0x05
_LISTEN_ONLY = 0x09
_TALK_ONLY = 0x0A
_STANDBY = 0x0B
_TAKE_CONTROL = 0x0C
_PARALLEL_POLL_REQUEST = 0x0E
_INTERFACE_CLEAR = 0x0F
_REMOTE_ENABLE = 0x10
_REQUEST_CONTROL = 0x11
_SHORT_T1 = 0x15
_VERY_SHORT_T1 = 0x17
_REQUEST_SERVICE_2 = 0x18
# Interrupt masks: byte out and byte in; service request.
_BYTE_OUT_AND_IN = 0x30
_SERVICE_REQUEST = 0x02
# Address status: ATN is asserted.
_ATN = 0x20
# Hardware control: the 9914 out of reset, system controller, no parallel
# poll; the low bits the adapter's own setting is replaced in.
_HW_9914_RUNNING = 0x01
_HW_SYSTEM_CONTROLLER = 0x02
_HW_NO_PARALLEL_POLL = 0x04
_HW_LOW_BITS = 0x07
# LEDs: the fail LED, and the firmware driving them.
_FAIL_LED = 0x20
_FIRMWARE_LEDS = 0x01
_WRITE_COMPLETE_INTERRUPT = 0x01

# IEEE 488.1 bus commands.
_LISTEN = 0x20
_TALK = 0x40
_UNLISTEN = 0x3F
_UNTALK = 0x5F
_SELECTED_DEVICE_CLEAR = 0x04
_SERIAL_POLL_ENABLE = 0x18
_SERIAL_POLL_DISABLE = 0x19

# (register, value) writes, in order: the fail LED on until the setup is
# done, then the 9914 and the firmware set up, but for the T1 delay and the
# adapter's own address, which go between the two halves.
_SETUP_9914 = (
    (_LEDS, _FAIL_LED),
    *(
        (_AUXILIARY, command)
        for command in (
            _NEW_BYTE_AVAILABLE_FALSE,
            _HOLDOFF_ON_END,
            _TALK_ONLY,
            _LISTEN_ONLY,
            _REQUEST_SERVICE_2,
            _RELEASE_DAC_HOLDOFF,
            _PARALLEL_POLL_REQUEST,
            _SHORT_T1,
            _VERY_SHORT_T1,
        )
    ),
)
_SETUP_REST = (
    (_PARALLEL_POLL, 0),
    (_SERIAL_POLL, 0),
    (_PROTOCOL, _WRITE_COMPLETE_INTERRUPT),
    (_MASK_0, _BYTE_OUT_AND_IN),
    (_MASK_1, _SERVICE_REQUEST),
    (_AUXILIARY, _CHIP_RESET),
    (_LEDS, _FIRMWARE_LEDS),
)
# The adapter idle, after the 9914 and the hardware control register are
# put in reset.
_IDLE = ((_PROTOCOL, 0), (_MASK_0, 0), (_MASK_1, 0), (_LEDS, 0))

_RESOURCE_NAME = re.compile(r"GPIB(\d*)::(\d+)(?:::INSTR)?", re.IGNORECASE)
# The one board there is.
_BOARD = 0
# Intel HEX record types.
_HEX_DATA = 0
_HEX_END = 1
# Bytes of a HEX record around its data: count, address (2), type, checksum.
_HEX_OVERHEAD = 5


class AdapterError(RuntimeError):
    """The adapter is absent, or answered what the protocol does not allow."""


class FirmwareNotFound(FileNotFoundError):
    """No firmware file for an adapter that needs one."""


class State(StrEnum):
    """Whether an adapter has its firmware."""

    BARE = "no firmware"
    READY = "ready"


@dataclass(frozen=True, kw_only=True)
class Model:
    """What differs between the two adapters."""

    name: str
    # Product ID without firmware, and with.
    bare_id: int
    ready_id: int
    bulk_out: int
    interrupt_in: int
    # Address of the register that holds the CPU in reset.
    cpucs: int
    # End of the RAM the built-in loader writes.
    ram_end: int
    # The firmware file, as linux-gpib names it.
    firmware_name: str
    # Uploads it takes to come up with firmware.
    uploads: int


MODEL_A = Model(
    name="82357A",
    bare_id=0x0007,
    ready_id=0x0107,
    bulk_out=0x04,
    interrupt_in=0x86,
    cpucs=0x7F92,
    ram_end=0x1B40,
    firmware_name="82357a_fw.hex",
    uploads=1,
)
MODEL_B = Model(
    name="82357B",
    bare_id=0x0518,
    ready_id=0x0718,
    bulk_out=0x06,
    interrupt_in=0x88,
    cpucs=0xE600,
    ram_end=0x2000,
    firmware_name="measat_releaseX1.8.hex",
    uploads=2,
)
MODELS = (MODEL_A, MODEL_B)


class UsbDevice(Protocol):
    """What this module uses of a pyusb device."""

    idVendor: int
    idProduct: int
    bus: int
    address: int

    def ctrl_transfer(
        self,
        bmRequestType: int,
        bRequest: int,
        wValue: int = 0,
        wIndex: int = 0,
        data_or_wLength: Any = None,
        timeout: int | None = None,
    ) -> Any: ...

    def write(self, endpoint: int, data: bytes, timeout: int | None = None) -> int: ...

    def read(
        self, endpoint: int, size_or_buffer: int, timeout: int | None = None
    ) -> Any: ...


class UsbBus(Protocol):
    """Where adapters are found; LibusbBus is the real one."""

    def devices(self) -> Sequence[UsbDevice]:
        """The devices that may be adapters, in either state."""

    def claim(self, device: UsbDevice) -> None:
        """Make the device ready for bulk transfers."""

    def release(self, device: UsbDevice) -> None:
        """Give up the device."""


class LibusbBus:
    """The host's USB devices, through pyusb."""

    def devices(self) -> Sequence[UsbDevice]:
        return list(usb.core.find(find_all=True, idVendor=VENDOR_ID))

    def claim(self, device: Any) -> None:
        try:
            if device.is_kernel_driver_active(INTERFACE):
                logger.info("detaching the kernel's driver from the adapter")
                device.detach_kernel_driver(INTERFACE)
        except NotImplementedError:
            logger.info("this platform has no kernel driver to detach")
        try:
            device.get_active_configuration()
        except usb.core.USBError:
            # Only an adapter that has no configuration is given one: set
            # again, an 82357A answers no command (seen on one).
            device.set_configuration()

    def release(self, device: Any) -> None:
        usb.util.dispose_resources(device)


def _model(product_id: int) -> tuple[Model, State] | None:
    for model in MODELS:
        if product_id == model.bare_id:
            return model, State.BARE
        if product_id == model.ready_id:
            return model, State.READY
    return None


@dataclass(frozen=True)
class FoundAdapter:
    """An adapter on the bus."""

    model: Model
    state: State
    device: UsbDevice

    def __str__(self) -> str:
        return (
            f"{self.model.name}, {self.state},"
            f" USB bus {self.device.bus} address {self.device.address}"
        )


def find_adapters(
    bus: UsbBus | None = None, model: Model | None = None
) -> list[FoundAdapter]:
    """Every adapter on the bus, with or without firmware; of `model`
    alone if given."""
    return [
        FoundAdapter(*known, device)
        for device in (bus or LibusbBus()).devices()
        if device.idVendor == VENDOR_ID
        and (known := _model(device.idProduct))
        and model in (None, known[0])
    ]


def _only_adapter(bus: UsbBus, model: Model | None) -> FoundAdapter:
    found = find_adapters(bus, model)
    if not found:
        raise AdapterError(f"no {model.name if model else '82357A or 82357B'} found")
    if len(found) > 1:
        raise AdapterError(
            f"{len(found)} adapters found; one of a model at a time, the model"
            " given if there are both: " + "; ".join(str(adapter) for adapter in found)
        )
    return found[0]


@dataclass(frozen=True)
class HexRecord:
    """Bytes of an Intel HEX file and the address they load at."""

    address: int
    data: bytes


def parse_intel_hex(text: str) -> list[HexRecord]:
    """The data records of an Intel HEX file, in its order.  Raises
    ValueError for a malformed line, a bad checksum, a record that is
    neither data nor the end, anything after the end, and no end."""
    records: list[HexRecord] = []
    ended = False
    for number, line in enumerate(text.splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        if ended:
            raise ValueError(f"line {number}: after the end record")
        if not line.startswith(":"):
            raise ValueError(f"line {number}: no leading colon")
        try:
            raw = bytes.fromhex(line[1:])
        except ValueError as error:
            raise ValueError(f"line {number}: not hexadecimal") from error
        if len(raw) < _HEX_OVERHEAD or len(raw) != raw[0] + _HEX_OVERHEAD:
            raise ValueError(f"line {number}: wrong length")
        if sum(raw) % 256:
            raise ValueError(f"line {number}: bad checksum")
        kind, data = raw[3], raw[4:-1]
        if kind == _HEX_END:
            ended = True
        elif kind == _HEX_DATA:
            records.append(HexRecord(int.from_bytes(raw[1:3], "big"), data))
        else:
            raise ValueError(f"line {number}: record type {kind} not supported")
    if not ended:
        raise ValueError("no end record")
    return records


def firmware_path(model: Model, firmware: Path | None = None) -> Path:
    """The model's firmware file: `firmware`, else what FIRMWARE_VARIABLE
    names, else the first in FIRMWARE_DIRS.  A directory stands for the
    file of linux-gpib's name in it.  Raises FirmwareNotFound."""
    if firmware is not None:
        places = [firmware]
    elif variable := os.environ.get(FIRMWARE_VARIABLE):
        places = [Path(variable)]
    else:
        places = list(FIRMWARE_DIRS)
    files = [p / model.firmware_name if p.is_dir() else p for p in places]
    for file in files:
        if file.is_file():
            return file
    raise FirmwareNotFound(
        f"no {model.name} firmware at {', '.join(str(f) for f in files)}."
        f"  linux-gpib distributes it as {model.firmware_name} in"
        f" {FIRMWARE_SOURCE}; give its path or set {FIRMWARE_VARIABLE}"
    )


def _firmware_records(model: Model, firmware: Path | None) -> list[HexRecord]:
    path = firmware_path(model, firmware)
    try:
        records = parse_intel_hex(path.read_text(encoding="ascii"))
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from error
    for record in records:
        if record.address + len(record.data) > model.ram_end:
            raise ValueError(
                f"{path}: {len(record.data)} bytes at {record.address:#06x} are"
                f" beyond the {model.name}'s RAM, which ends at {model.ram_end:#06x}"
            )
    return records


def _upload(device: UsbDevice, model: Model, records: Sequence[HexRecord]) -> None:
    """Hold the CPU in reset, write each record to RAM, release the CPU.
    A USB error from the release is logged, not raised: the adapter may
    leave the bus before it answers, and whether it took the firmware shows
    when it comes back."""

    def write_ram(address: int, data: bytes) -> None:
        sent = device.ctrl_transfer(
            _VENDOR_OUT, _WRITE_RAM, address, 0, data, UPLOAD_TIMEOUT_MS
        )
        if sent != len(data):
            raise AdapterError(
                f"upload: {sent} of {len(data)} bytes written at {address:#06x}"
            )

    write_ram(model.cpucs, bytes([_CPU_HELD]))
    for record in records:
        write_ram(record.address, record.data)
    try:
        write_ram(model.cpucs, bytes([_CPU_RUNNING]))
    except usb.core.USBError as error:
        logger.info("%s: releasing the CPU: %s", model.name, error)


def _reenumerated(bus: UsbBus, old: FoundAdapter) -> FoundAdapter:
    """The adapter once it is back on the bus at another address."""
    was = (old.device.bus, old.device.address)
    deadline = time.monotonic() + REENUMERATION_TIMEOUT_S
    while True:
        for found in find_adapters(bus, old.model):
            if (found.device.bus, found.device.address) != was:
                return found
        if time.monotonic() >= deadline:
            raise AdapterError(
                f"{old.model.name}: not back on the bus"
                f" {REENUMERATION_TIMEOUT_S:g} s after the firmware upload"
            )
        time.sleep(REENUMERATION_POLL_S)


def load_firmware(
    firmware: Path | None = None,
    *,
    model: Model | None = None,
    bus: UsbBus | None = None,
) -> FoundAdapter:
    """The one adapter on the bus (of `model`, if given: one of each may
    then be on it), with its firmware: uploaded if it has
    none, as many times as the model takes, each upload waited for until
    the adapter is back on the bus.  The file is firmware_path()'s.
    Raises AdapterError unless there is exactly one adapter, and if it
    does not come back or comes back without firmware; FirmwareNotFound."""
    bus = bus or LibusbBus()
    found = _only_adapter(bus, model)
    if found.state is State.READY:
        return found
    model = found.model
    records = _firmware_records(model, firmware)
    for _ in range(model.uploads):
        logger.info("%s: uploading firmware", found)
        _upload(found.device, model, records)
        bus.release(found.device)
        found = _reenumerated(bus, found)
        if found.state is State.READY:
            return found
    raise AdapterError(f"{found} after {model.uploads} uploads")


def parse_resource_name(resource_name: str) -> int:
    """The primary address in `GPIB0::<address>::INSTR`; the board number
    and `::INSTR` may be left out.  Raises ValueError for anything else,
    a secondary address included."""
    match = _RESOURCE_NAME.fullmatch(resource_name.strip())
    if not match or int(match[1] or _BOARD) != _BOARD:
        raise ValueError(
            f"{resource_name!r}: not a resource of the form GPIB0::<address>::INSTR"
        )
    return _checked_address(int(match[2]))


def _checked_address(address: int) -> int:
    if not 0 <= address <= MAX_ADDRESS:
        raise ValueError(f"primary address {address} is not in 0 to {MAX_ADDRESS}")
    return address


def _timeout() -> pyvisa.errors.VisaIOError:
    """What a pyvisa resource raises for a timeout."""
    return pyvisa.errors.VisaIOError(StatusCode.error_timeout)


@contextmanager
def _timeouts_as_visa() -> Iterator[None]:
    """A USB transfer within that times out raises pyvisa's timeout."""
    try:
        yield
    except usb.core.USBTimeoutError as error:
        raise _timeout() from error


def _whole_ms(timeout_ms: float) -> int:
    """A timeout for a USB transfer, where 0 would be no timeout."""
    if not math.isfinite(timeout_ms) or timeout_ms <= 0:
        raise ValueError(f"timeout {timeout_ms!r} ms: not a finite positive number")
    return math.ceil(timeout_ms)


def _reply_size(count: int) -> int:
    """The bytes to ask of bulk in for the reply to a read of `count`: more
    than the count and the flags byte, so that the transfer ends on the
    reply's short packet, and whole packets."""
    return ((count + 1) // REPLY_BLOCK + 1) * REPLY_BLOCK


def _ending(flags: int) -> str:
    """A transfer's flags, with what each says."""
    said = [name for flag, name in _ENDINGS.items() if flags & flag]
    return f"flags {flags:#04x} ({', '.join(said) or 'none known'})"


def _error_name(code: int) -> str:
    return f"error {code} ({_ERRORS.get(code, 'unknown')})"


class _Link:
    """The adapter's protocol: registers, bus commands, bus bytes."""

    def __init__(self, device: UsbDevice, model: Model) -> None:
        self.device = device
        self.model = model
        # The hardware control register's value while in use.
        self.hardware = 0

    def _exchange(self, request: bytes, reply_timeout_ms: int) -> bytes:
        """A register command and its reply, without the two-byte header."""
        self.device.write(self.model.bulk_out, request, REGISTER_TIMEOUT_MS)
        reply = bytes(self.device.read(BULK_IN, _REGISTER_REPLY_SIZE, reply_timeout_ms))
        command = request[0]
        if len(reply) < 2 or reply[0] != ~command & 0xFF:
            raise AdapterError(
                f"command {command:#04x} answered {reply.hex(' ') or 'nothing'}"
            )
        if reply[1] != _NO_ERROR:
            raise AdapterError(f"command {command:#04x}: {_error_name(reply[1])}")
        return reply[2:]

    def write_registers(self, *writes: tuple[int, int]) -> None:
        assert len(writes) <= _MAX_REGISTER_WRITES
        pairs = bytes(byte for write in writes for byte in write)
        self._exchange(
            bytes([_WRITE_REGISTERS, len(writes)]) + pairs, REGISTER_TIMEOUT_MS
        )

    def read_register(self, register: int) -> int:
        values = self._exchange(
            bytes([_READ_REGISTERS, 1, register]), REGISTER_READ_TIMEOUT_MS
        )
        if not values:
            raise AdapterError(f"register {register:#04x}: no value in the reply")
        return values[0]

    def auxiliary(self, command: int) -> None:
        self.write_registers((_AUXILIARY, command))

    def start(self, address: int) -> None:
        """Set the adapter up at `address`, make it system controller,
        pulse IFC and assert REN."""
        t1 = min(max(round(T1_NS / T1_STEP_NS), T1_BITS.start), T1_BITS.stop - 1)
        # The 9914 through its hardware reset and out of it first: held in
        # it, as idle() leaves it, it takes none of the setup (seen on an
        # 82357A, which then never asserted ATN).
        held = self.read_register(_HARDWARE) & ~_HW_LOW_BITS
        running = held | _HW_9914_RUNNING | _HW_NO_PARALLEL_POLL
        self.write_registers((_HARDWARE, held), (_HARDWARE, running))
        self.write_registers(*_SETUP_9914, (_T1, t1), (_ADDRESS, address), *_SETUP_REST)
        self.hardware = running | _HW_SYSTEM_CONTROLLER
        self.write_registers((_AUXILIARY, _REQUEST_CONTROL), (_HARDWARE, self.hardware))
        self.auxiliary(_INTERFACE_CLEAR | _SET)
        time.sleep(INTERFACE_CLEAR_S)
        self.auxiliary(_INTERFACE_CLEAR)
        self.auxiliary(_REMOTE_ENABLE | _SET)

    def idle(self) -> None:
        """The 9914 in reset, interrupts and LEDs off."""
        self.hardware &= ~_HW_9914_RUNNING
        self.write_registers(
            (_AUXILIARY, _CHIP_RESET | _SET), (_HARDWARE, self.hardware), *_IDLE
        )

    def abort(self, *, flush: bool) -> None:
        """End the transfer in progress; with `flush`, a read then hands
        over what it has as its reply."""
        reply = bytes(
            self.device.ctrl_transfer(
                _VENDOR_IN,
                _TRANSFER,
                _ABORT,
                _FLUSH if flush else 0,
                _ABORT_REPLY_SIZE,
                CONTROL_TIMEOUT_MS,
            )
        )
        if len(reply) != _ABORT_REPLY_SIZE or reply[0] != ~_ABORT & 0xFF:
            raise AdapterError(f"abort answered {reply.hex(' ') or 'nothing'}")
        if reply[1] != _NO_ERROR and not (flush and reply[1] == _FLUSHING):
            raise AdapterError(f"abort: {_error_name(reply[1])}")

    @contextmanager
    def _recovering(self) -> Iterator[None]:
        """What is done within after a transfer timed out: if it fails
        too, that is logged, and the timeout is still what is raised."""
        try:
            yield
        except (AdapterError, usb.core.USBError) as error:
            logger.warning("recovery after a timeout failed: %s", error)

    def _write_ended(self, timeout_ms: int) -> None:
        """Read interrupt packets until one says a write ended.  Raises
        usb.core.USBTimeoutError if none does within the timeout."""
        deadline = time.monotonic() + timeout_ms / MS_PER_S
        done = False
        while not done:
            left_ms = math.ceil((deadline - time.monotonic()) * MS_PER_S)
            if left_ms <= 0:
                raise usb.core.USBTimeoutError("no write completion")
            packet = self.device.read(self.model.interrupt_in, _INTERRUPT_SIZE, left_ms)
            done = bool(len(packet) and packet[0] & _WRITE_COMPLETE)

    def _take_write_end(self) -> None:
        """After a write was aborted: take the write-end packet the
        firmware still sends, which the next write would take for its
        own.  Logged if none comes: the adapter may never have had the
        write."""
        try:
            self._write_ended(WRITE_END_TIMEOUT_MS)
        except usb.core.USBTimeoutError:
            logger.warning("no write-end packet after an aborted write")

    def _put(self, data: bytes, flags: int, timeout_ms: int) -> None:
        """Bytes onto the bus; returns once the adapter says all are out.
        A timeout aborts the write and raises pyvisa's timeout."""
        request = (
            bytes([_WRITE_BUS, 0, 0, flags | _WRITE_NO_ADDRESS])
            + len(data).to_bytes(4, "little")
            + data
        )
        try:
            deadline = time.monotonic() + timeout_ms / MS_PER_S
            self.device.write(self.model.bulk_out, request, timeout_ms)
            left_ms = math.ceil((deadline - time.monotonic()) * MS_PER_S)
            self._write_ended(left_ms)
        except usb.core.USBTimeoutError as error:
            logger.debug("write of %d bytes timed out; aborting", len(data))
            with self._recovering():
                self.abort(flush=False)
                self._take_write_end()
            raise _timeout() from error
        status = bytes(
            self.device.ctrl_transfer(
                _VENDOR_IN, _TRANSFER, _STATUS, 0, _STATUS_SIZE, CONTROL_TIMEOUT_MS
            )
        )
        if len(status) != _STATUS_SIZE:
            raise AdapterError(f"write status answered {status.hex(' ') or 'nothing'}")
        if (written := int.from_bytes(status[_STATUS_COUNT], "little")) != len(data):
            raise AdapterError(
                f"{written} of {len(data)} bytes written to the bus,"
                f" {_ending(status[_STATUS_FLAGS])}"
            )

    def command(self, codes: bytes, timeout_ms: int) -> None:
        """Bus commands, with ATN."""
        self.auxiliary(_TAKE_CONTROL)
        for _ in range(ATN_POLLS):
            if self.read_register(_ADDRESS_STATUS) & _ATN:
                break
        else:
            raise AdapterError("ATN not asserted after taking control")
        self._put(codes, _WRITE_ATN | _WRITE_SLOW, timeout_ms)

    def send(self, data: bytes, timeout_ms: int) -> None:
        """Data to the addressed listeners, EOI with the last byte."""
        self.auxiliary(_STANDBY)
        self._put(data, _WRITE_EOI, timeout_ms)

    def receive(
        self, count: int, end_character: int | None, timeout_ms: int
    ) -> tuple[bytes, int]:
        """Up to `count` bytes from the addressed talker, until EOI or
        `end_character`, and what ended them (ENDED_BY_*).  A timeout
        aborts the read, drops what it had and raises pyvisa's timeout.
        Raises AdapterError if the adapter was not addressed to listen."""
        flags = _READ_NO_ADDRESS
        if end_character is not None:
            flags |= _READ_UNTIL_CHARACTER
        request = (
            bytes([_READ_BUS, 0, 0, flags])
            + count.to_bytes(4, "little")
            + bytes([end_character or 0])
        )
        self.auxiliary(_STANDBY)
        self.device.write(self.model.bulk_out, request, timeout_ms)
        deadline = time.monotonic() + timeout_ms / MS_PER_S
        try:
            reply = bytes(self.device.read(BULK_IN, _reply_size(count), timeout_ms))
        except usb.core.USBTimeoutError as error:
            with self._recovering():
                self._abandon_read(count)
                self.auxiliary(_TAKE_CONTROL)
            raise _timeout() from error
        # pyusb raises nothing for a transfer that timed out with bytes in
        # hand; they are the whole reply only if no read is left to abort.
        if time.monotonic() >= deadline and self._abandon_read(count):
            self.auxiliary(_TAKE_CONTROL)
            raise _timeout()
        # The reference takes control after every read, for the 9914's
        # address status to be valid.
        self.auxiliary(_TAKE_CONTROL)
        if not reply:
            raise AdapterError("a bus read answered nothing")
        if reply[-1] & (ADDRESSING_UNFINISHED | NOT_ADDRESSED):
            raise AdapterError(f"a bus read ended with {_ending(reply[-1])}")
        return reply[:-1], reply[-1]

    def _abandon_read(self, count: int) -> bool:
        """After a read's transfer timed out: abort the read and drop the
        reply that frees.  False if it freed none: no read was in
        progress."""
        self.abort(flush=True)
        try:
            dropped = self.device.read(
                BULK_IN, _reply_size(count), ABORT_REPLY_TIMEOUT_MS
            )
        except usb.core.USBTimeoutError:
            logger.warning("no reply to the abort of a read; aborting again")
            self.abort(flush=False)
            return False
        logger.debug("read timed out; dropped %d bytes", max(len(dropped) - 1, 0))
        return True


class GpibResource:
    """One instrument at a primary address: a scpi.Resource.

    write() sends the message and the write termination with EOI on the
    last byte.  read() reads to EOI, or to the last character of the read
    termination if there is one, and returns the message without the
    termination.  read_bytes() reads exactly its count, across EOI.  The
    timeout, ms, bounds each transfer; when it passes, the read or write
    is aborted and pyvisa.errors.VisaIOError (error_timeout) raised.
    clear() is a selected device clear.  read_stb() is a serial poll.
    close() sends nothing.
    """

    def __init__(self, link: _Link, address: int, own_address: int) -> None:
        self._link: _Link | None = link
        self.address = address
        self._own_address = own_address
        self.timeout = DEFAULT_TIMEOUT_MS
        self.read_termination = ""
        self.write_termination = ""
        self.encoding = "ascii"

    def _open(self) -> tuple[_Link, int]:
        if self._link is None:
            raise AdapterError(f"GPIB address {self.address}: closed")
        return self._link, _whole_ms(self.timeout)

    def _listen(self, link: _Link, timeout_ms: int, *more: int) -> None:
        """Address the instrument to listen and the adapter to talk."""
        link.command(
            bytes(
                [_UNLISTEN, _TALK | self._own_address, _LISTEN | self.address, *more]
            ),
            timeout_ms,
        )

    def _talk(self, link: _Link, timeout_ms: int) -> None:
        """Address the instrument to talk and the adapter to listen."""
        link.command(
            bytes([_UNLISTEN, _LISTEN | self._own_address, _TALK | self.address]),
            timeout_ms,
        )

    def write(self, message: str) -> int:
        return self.write_raw((message + self.write_termination).encode(self.encoding))

    def write_raw(self, message: bytes) -> int:
        """Send the bytes as they are, the last with EOI."""
        link, timeout_ms = self._open()
        if not message:
            return 0
        with _timeouts_as_visa():
            self._listen(link, timeout_ms)
            link.send(message, timeout_ms)
        return len(message)

    def read(self) -> str:
        with _timeouts_as_visa():
            return self._read()

    def _read(self) -> str:
        link, timeout_ms = self._open()
        ending = self.read_termination.encode(self.encoding)
        self._talk(link, timeout_ms)
        message = bytearray()
        while True:
            data, ended = link.receive(
                READ_CHUNK, ending[-1] if ending else None, timeout_ms
            )
            message += data
            if ended & (ENDED_BY_EOI | ENDED_BY_CHARACTER):
                break
            if len(data) != READ_CHUNK:
                raise AdapterError(
                    f"GPIB address {self.address}: a read of {len(data)} bytes"
                    f" ended with {_ending(ended)}"
                )
        return bytes(message).removesuffix(ending).decode(self.encoding)

    def read_bytes(self, count: int) -> bytes:
        with _timeouts_as_visa():
            return self._read_bytes(count)

    def _read_bytes(self, count: int) -> bytes:
        link, timeout_ms = self._open()
        self._talk(link, timeout_ms)
        taken = bytearray()
        while len(taken) < count:
            data, ended = link.receive(count - len(taken), None, timeout_ms)
            taken += data
            if not data and not ended & ENDED_BY_EOI:
                raise AdapterError(
                    f"GPIB address {self.address}: a read of no bytes"
                    f" ended with {_ending(ended)}"
                )
        return bytes(taken)

    def clear(self) -> None:
        link, timeout_ms = self._open()
        with _timeouts_as_visa():
            self._listen(link, timeout_ms, _SELECTED_DEVICE_CLEAR)

    def read_stb(self) -> int:
        """The status byte, by an IEEE 488.1 serial poll: unlisten, the
        adapter to listen, serial poll enable and the instrument to talk;
        one byte read; serial poll disable and untalk, sent also when the
        read fails.  Bit 6 (0x40) is set if the instrument was requesting
        service, and the poll ends the request."""
        with _timeouts_as_visa():
            return self._read_stb()

    def _read_stb(self) -> int:
        link, timeout_ms = self._open()
        link.command(
            bytes(
                [
                    _UNLISTEN,
                    _LISTEN | self._own_address,
                    _SERIAL_POLL_ENABLE,
                    _TALK | self.address,
                ]
            ),
            timeout_ms,
        )
        try:
            data, ended = link.receive(1, None, timeout_ms)
        finally:
            link.command(bytes([_SERIAL_POLL_DISABLE, _UNTALK]), timeout_ms)
        if len(data) != 1:
            raise AdapterError(
                f"GPIB address {self.address}: a serial poll read {len(data)}"
                f" bytes, ended with {_ending(ended)}"
            )
        return data[0]

    def close(self) -> None:
        self._link = None


class Agilent82357:
    """The one 82357A or 82357B on the host (of `model`, if given, where
    there is one of each), as system controller of its
    bus: a scpi.ResourceOpener, in a pyvisa resource manager's place.

    The first open_resource() finds the adapter, uploads its firmware if
    it has none (load_firmware(); `firmware` is the file, or its
    directory), sets it up, takes system control at primary address
    `address`, pulses IFC and asserts REN.  close() idles the adapter and
    gives up the USB device; use as a context manager, or close().
    """

    def __init__(
        self,
        firmware: Path | None = None,
        *,
        address: int = DEFAULT_ADDRESS,
        model: Model | None = None,
        bus: UsbBus | None = None,
    ) -> None:
        self.firmware = firmware
        self.model = model
        self.address = _checked_address(address)
        self._bus = bus or LibusbBus()
        self._link: _Link | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _started(self) -> _Link:
        if self._link is None:
            found = load_firmware(self.firmware, model=self.model, bus=self._bus)
            with ExitStack() as stack:
                # Given up again if the bring-up fails.
                stack.callback(self._bus.release, found.device)
                self._bus.claim(found.device)
                link = _Link(found.device, found.model)
                link.start(self.address)
                stack.pop_all()
            logger.info("%s: system controller at address %d", found, self.address)
            self._link = link
        return self._link

    def open_resource(self, resource_name: str, **kwargs: Any) -> GpibResource:
        """The instrument `GPIB0::<address>::INSTR`.  Keywords set the
        resource's `timeout`, `read_termination` and `write_termination`."""
        address = parse_resource_name(resource_name)
        if address == self.address:
            raise ValueError(f"{resource_name}: {address} is the adapter's own address")
        if unknown := set(kwargs) - {
            "timeout",
            "read_termination",
            "write_termination",
        }:
            raise TypeError(f"{resource_name}: unknown settings {sorted(unknown)}")
        resource = GpibResource(self._started(), address, self.address)
        for name, value in kwargs.items():
            setattr(resource, name, value)
        return resource

    def close(self) -> None:
        if self._link is not None:
            link, self._link = self._link, None
            try:
                link.idle()
            finally:
                self._bus.release(link.device)


def _find(args: argparse.Namespace) -> int:
    found = find_adapters()
    for adapter in found:
        print(adapter)
    if not found:
        print("no 82357A or 82357B found", file=sys.stderr)
    return 0 if found else 1


def _load_firmware(args: argparse.Namespace) -> int:
    print(load_firmware(args.file, model=args.model))
    return 0


def _query(args: argparse.Namespace) -> int:
    with Agilent82357(args.firmware, model=args.model) as adapter:
        resource = adapter.open_resource(
            f"GPIB{_BOARD}::{args.address}::INSTR", timeout=args.timeout * MS_PER_S
        )
        # A command nobody takes is a timeout too: no listener at the address.
        said = "taken"
        try:
            resource.write(args.command)
            said = "answered"
            print(resource.read().strip())
        except pyvisa.errors.VisaIOError as error:
            if error.error_code != StatusCode.error_timeout:
                raise
            print(
                f"address {args.address}: {args.command!r} not {said}"
                f" in {args.timeout:g} s",
                file=sys.stderr,
            )
            return 1
    return 0


def _add_model(verb: argparse.ArgumentParser) -> None:
    by_name = {model.name: model for model in MODELS}
    verb.add_argument(
        "--model",
        type=by_name.__getitem__,
        choices=MODELS,
        metavar="|".join(by_name),
        help="which adapter, where there is one of each",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="An Agilent 82357A or 82357B USB/GPIB adapter, by pyusb."
        "  Tried on an 82357B with one instrument; on an 82357A with none."
    )
    verbs = parser.add_subparsers(metavar="VERB", required=True)
    verb = verbs.add_parser("find", help="list the adapters and whether each is ready")
    verb.set_defaults(act=_find)
    verb = verbs.add_parser(
        "load-firmware", help="upload the firmware to an adapter that has none"
    )
    verb.add_argument(
        "file", type=Path, help=f"Intel HEX file, or its directory; {FIRMWARE_SOURCE}"
    )
    _add_model(verb)
    verb.set_defaults(act=_load_firmware)
    verb = verbs.add_parser(
        "query",
        help="send one command to one address and print the answer;"
        " resets the bus (IFC), sends no device clear",
    )
    verb.add_argument("address", type=int, help="primary address")
    verb.add_argument("command")
    verb.add_argument(
        "--firmware",
        type=Path,
        metavar="FILE",
        help=f"for an adapter without firmware (default ${FIRMWARE_VARIABLE},"
        f" then {FIRMWARE_DIRS[0]})",
    )
    verb.add_argument(
        "--timeout", type=float, default=10.0, metavar="S", help="default 10"
    )
    _add_model(verb)
    verb.set_defaults(act=_query)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        return int(args.act(args))
    except (AdapterError, FirmwareNotFound, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    except usb.core.USBError as error:
        print(f"USB: {error} (README.md has the udev rule)", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
