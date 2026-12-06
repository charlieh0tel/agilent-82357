"""Agilent 82357A and 82357B USB/GPIB adapters in user space, on pyusb.

No kernel module and no linux-gpib library.  Here are the adapter's USB
side (finding one, uploading its firmware) and Link, its protocol:
registers, bus commands under ATN, and bus bytes.

Tried on an 82357A and an 82357B, each with a Keithley 2015 at address
22: queries (about 100 a second), readings, the
error queue, a serial poll, a refused command, a read with nothing to say
(a timeout, then settle() and the next query answered), replies of 48 to
3200 bytes, among them ones that end on a whole packet (64 bytes on the
A, 512 on the B, the flags then in a packet of their own), and reads
ended by a count one short of a packet and of a whole packet, with the
rest read after.  Each was opened many times over.  Tried too through
the pyvisa backend (highlevel's docstring has what), and through the
command: find, load-firmware with both adapters at once and the package's
own files, query --serial.  Each adapter says a serial number of its
own.  The fake adapter (pyvisa_agilent82357.testing) is made from the
same reading of the sources.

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
The files, Intel HEX, are the images in Agilent's Windows driver
14.2.10005.0: `82357a.hex` (82357A) and `82357b.hex` (82357B).  They are
package data, in firmware/ beside this module (its NOTICE has their
source and checksums), and are what is uploaded (firmware_path()).
Both images end below their model's RAM, and their code addresses the CPUCS given
here: 0x7Fxx registers in the 82357A's, 0xE6xx in the 82357B's.  The
upload is the EZ-USB download to
RAM: vendor request 0xA0 writes memory at the address in wValue; 1 written
to the CPUCS register holds the 8051 in reset, each HEX record is written,
0 releases it, and the adapter leaves the bus and comes back.  CPUCS is at
0x7F92 in the 82357A (fxload's default type, the first EZ-USB FX) and at
0xE600 in the 82357B (an FX2; fxload `-t fx2`).  The 82357B comes back
from its first upload still without firmware, at a new bus address, and
takes a second.  The upload needs no claim of the device, so two
processes could upload at once; each upload is made holding an exclusive
flock(2) on the device's file in /dev/bus/usb (LibusbBus.guard()), held,
as are the 82357B's second device's, until the adapter has its firmware.
A process that waited for it finds the device gone and the adapter at
its port ready, and uploads nothing.  Only
processes that use this module take the lock.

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
  written in bytes 2 to 5.  Bit 0 of the state byte is set when the write
  ends and cleared by any bulk-out packet, so a write-end packet with it
  clear is an earlier write's, left in the interrupt endpoint's one
  buffer: the write goes on, and the next packet is waited for (logged).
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
as the deadline passes holds the whole reply if they end on a short
packet: the firmware sends a read's bytes in full packets as they come,
and ends the reply with a short one.  Else it is aborted and is a
timeout: whether a zero-length packet ended a whole reply cannot be
told, as an abort with no read going on answers nothing, as does one
answered late.  A timed-out read or write raises
pyvisa.errors.VisaIOError with StatusCode.error_timeout, which is what a
pyvisa resource raises.  Within timeouts_as_visa() so does any other USB
transfer that times out (a register command, a read's request).  A
register command that times out, or takes a reply not its own, may have
its reply still to come: before the next one, bulk in is read and what
it holds dropped, until it holds nothing for LATE_REPLY_TIMEOUT_MS.  An abort
that itself fails after a timeout is logged, and the timeout is what is
raised.  Any other USB error (the adapter unplugged, a stalled endpoint)
is raised as pyusb's usb.core.USBError.  So is one in asking an adapter's
configuration: it is given one only when pyusb says it has none (an
error with no errno), as configured again it answers no bulk command.
A timeout is a whole number of ms, above 0, which to libusb is none.

Letting go of the bus.  An instrument left addressed to talk takes ATN
going false as its turn to talk, and the adapter lets go of ATN when its
9914 is reset: a Keithley 2015 with nothing to say queued -420, "Query
UNTERMINATED", and beeped at every close.  So idle() sends untalk and
unlisten first, and start() does before it resets a 9914 that reads as
running, as one left up by a process that ended with no idle() does.
With that, 60 sessions of open, query and close on each adapter left no
error, also when a session ended in a serial poll, a device clear, a go
to local, REN off and on, or a write.  The untalk fails, and that is
logged at debug level, on a bus with no instrument (no acceptor) and
when the 9914 is in reset, whose running bit in the hardware register
reads set even after idle().

After the bring-up.  start() ends with a pause of BUS_SETTLE_S, 100 ms,
before any instrument is addressed.  A process killed outright (SIGKILL,
or SIGTERM with no handler) leaves the adapter up, and the next bring-up
resets the 9914, so that REN falls and rises and IFC pulses.  A Keithley
2015 addressed at once after that took nothing for one 1.5 s timeout in
22 of 46 trials, at times leaving -420 or -410; in none of 40 with a
pause of 50 ms or more, and in none of 48 with the 100 ms, half on
each model.  The killed
process leaves nothing stale in the adapter (the status request and both
IN endpoints read empty), and untalking after each read did not help.

Several adapters.  An adapter with firmware has a USB serial-number
string: the firmware's, 10 characters it takes from the adapter's EEPROM,
"US12345678" if the EEPROM has none (docs/agilent_82357_protocol.md),
which tells no adapter from another.
One without firmware has no such string, and all of a model are then
alike but for the USB port they are in.  find_adapters() has the string
of each adapter that has its firmware from the host where it keeps it:
Linux read it when the adapter was plugged in, and it is in sysfs
(SYSFS_USB, `<bus>-<ports>/serial`, taken only if `devnum` there is the
device's address).  So numbering the boards asks nothing of an adapter,
one in use by another process included.  Only where that is not there is
the adapter asked, by a control request on a handle of its own that
claims and configures nothing.  An adapter is followed through
an upload by its port: it comes back at the port it left, at an address
no device had.  ready_adapters() uploads to every adapter that has no
firmware, so that each has a serial number.

Not here: service requests (a serial poll reads one instrument's status
byte, but nothing waits for SRQ), parallel poll, secondary
addresses, telling a write to an address with no
listener from a write that timed out.  The interrupt endpoint is read only
for a write's completion.

Seen on both adapters: the USB IDs and endpoints, in both states; the
upload (one for the 82357A, two for the 82357B, back on the bus within 2 s
of each and taking commands at once); the bring-up, the interface clear
and remote enable; addressing by command bytes under ATN, after which the
adapter talks and listens; EOI ending a read, and a read ended by its
count; a serial poll; a read that times out, and the next operation.

The Linux agilent_82357a module, if loaded, holds the adapter: it is
detached here.  A USB error from the request that releases the CPU after
an upload is logged and the adapter waited for all the same, as fxload
lets a device that has gone pass.
"""

import errno
import fcntl
import logging
import math
import os
import time
from collections.abc import Iterator, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager
from dataclasses import dataclass, replace
from enum import StrEnum
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any, Protocol

import pyvisa
import usb.core
import usb.util
from pyvisa.constants import StatusCode

logger = logging.getLogger(__name__)

# Where Linux keeps what it read of each USB device, by bus and ports.
SYSFS_USB = Path("/sys/bus/usb/devices")
# Where Linux has a file for each USB device, by bus and address.
USB_DEVICE_FILES = Path("/dev/bus/usb")

MS_PER_S = 1000

VENDOR_ID = 0x0957
# Bulk in, both models.
BULK_IN = 0x82
# The adapter's one interface.
INTERFACE = 0
# The package's directory of the files it comes with.
_BUNDLED_FIRMWARE = "firmware"
# The serial-number string the firmware says when the adapter's EEPROM
# holds none.
PLACEHOLDER_SERIAL = "US12345678"
# How long an adapter may be off the bus after an upload.
REENUMERATION_TIMEOUT_S = 10.0
REENUMERATION_POLL_S = 0.1
# How long past its re-enumerations another process's upload may hold
# the device, s.
UPLOAD_LOCK_MARGIN_S = 5.0
# The adapter's own primary address; HP's controllers are at 21.
DEFAULT_ADDRESS = 21
# The highest primary address; 31 is unlisten and untalk.
MAX_ADDRESS = 30
# The most bytes asked of the adapter in one read of a message.
READ_CHUNK = 16384
# A bulk-in transfer for a read's reply is a whole number of these: a
# multiple of both bulk packet sizes, 64 and the high-speed 82357B's 512.
REPLY_BLOCK = 512
# A full bulk packet at full speed, bytes; the high-speed one, 512, is a
# multiple of it.
FULL_SPEED_PACKET = 64
# Timeouts of the reference, ms: a register command and its reply, a
# register read's reply, a control request, the reply an abort releases.
REGISTER_TIMEOUT_MS = 1000
REGISTER_READ_TIMEOUT_MS = 10000
CONTROL_TIMEOUT_MS = 100
ABORT_REPLY_TIMEOUT_MS = 100
# How long bulk in is read for a register command's late reply, ms, and
# the most packets taken so.
LATE_REPLY_TIMEOUT_MS = 100
LATE_REPLY_PACKETS = 8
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
# How long instruments are given after the bring-up before they are
# addressed.
BUS_SETTLE_S = 0.1
# How long the untalk and unlisten before the bus is let go may take.
UNADDRESS_TIMEOUT_MS = 500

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
# A status reply's state byte, and its bit for the last read or write
# having finished: set when it ends, cleared by any bulk OUT packet.
_STATUS_STATE = 0
_FINISHED = 0x01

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
LISTEN = 0x20
TALK = 0x40
UNLISTEN = 0x3F
UNTALK = 0x5F
GO_TO_LOCAL = 0x01
SELECTED_DEVICE_CLEAR = 0x04
GROUP_EXECUTE_TRIGGER = 0x08
LOCAL_LOCKOUT = 0x11
SERIAL_POLL_ENABLE = 0x18
SERIAL_POLL_DISABLE = 0x19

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
    # The firmware file, in the package's firmware directory.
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
    firmware_name="82357a.hex",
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
    firmware_name="82357b.hex",
    uploads=2,
)
MODELS = (MODEL_A, MODEL_B)


class UsbDevice(Protocol):
    """What this module uses of a pyusb device."""

    idVendor: int
    idProduct: int
    bus: int
    address: int
    # The ports from the root hub down to the device; None where the
    # backend cannot say.
    port_numbers: tuple[int, ...] | None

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

    def serial(self, device: UsbDevice) -> str | None:
        """The device's serial-number string; None if it has none or it
        cannot be read."""

    def claim(self, device: UsbDevice) -> None:
        """Make the device ready for bulk transfers."""

    def release(self, device: UsbDevice) -> None:
        """Give up the device."""

    def guard(
        self, device: UsbDevice, timeout_s: float
    ) -> AbstractContextManager[None]:
        """Within, no other process that guards the device does.  Raises
        FileNotFoundError if the device has left the bus or is leaving it,
        AdapterError if another process holds it past `timeout_s`."""


def _serial_the_host_keeps(device: Any) -> str | None:
    """The serial-number string Linux read when the device was plugged in
    and keeps in sysfs, so that nothing is asked of an adapter only to
    number the boards; None where there is no such file, or it is another
    device's."""
    ports = device.port_numbers
    if not ports:
        return None
    kept = SYSFS_USB / f"{device.bus}-{'.'.join(map(str, ports))}"
    try:
        if int((kept / "devnum").read_text()) != device.address:
            return None
        return (kept / "serial").read_text().strip() or None
    except (OSError, ValueError):
        return None


class LibusbBus:
    """The host's USB devices, through pyusb."""

    def devices(self) -> Sequence[UsbDevice]:
        return list(usb.core.find(find_all=True, idVendor=VENDOR_ID))

    def serial(self, device: Any) -> str | None:
        if (kept := _serial_the_host_keeps(device)) is not None:
            return kept
        try:
            serial: str | None = device.serial_number
        except (usb.core.USBError, ValueError) as error:
            # ValueError is pyusb's for a device whose strings it may not
            # read (no permission).
            logger.warning(
                "USB bus %d address %d: serial number not read: %s",
                device.bus,
                device.address,
                error,
            )
            return None
        finally:
            # The request opened the device.
            usb.util.dispose_resources(device)
        return serial

    def claim(self, device: Any) -> None:
        try:
            if device.is_kernel_driver_active(INTERFACE):
                logger.info("detaching the kernel's driver from the adapter")
                device.detach_kernel_driver(INTERFACE)
        except NotImplementedError:
            logger.info("this platform has no kernel driver to detach")
        try:
            device.get_active_configuration()
        except usb.core.USBError as error:
            # Only an adapter that has no configuration is given one: set
            # again, an 82357A answers no command (seen on one).  pyusb
            # says that with no errno; a failed request has one, and is
            # raised.
            if error.errno is not None:
                raise
            device.set_configuration()

    def release(self, device: Any) -> None:
        usb.util.dispose_resources(device)

    @contextmanager
    def guard(self, device: Any, timeout_s: float) -> Iterator[None]:
        path = USB_DEVICE_FILES / f"{device.bus:03d}" / f"{device.address:03d}"
        try:
            descriptor = os.open(path, os.O_RDONLY)
        except OSError as error:
            # A device leaving the bus can still have its file, which
            # then fails to open with ENODEV (Linux usbdev_open()).
            if error.errno == errno.ENODEV:
                raise FileNotFoundError(errno.ENODEV, error.strerror, path) from error
            raise
        try:
            deadline = time.monotonic() + timeout_s
            waited = False
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise AdapterError(
                            f"USB bus {device.bus} address {device.address}:"
                            f" another process held it {timeout_s:g} s"
                        ) from None
                    if not waited:
                        logger.info(
                            "USB bus %d address %d: waiting for another process",
                            device.bus,
                            device.address,
                        )
                        waited = True
                    time.sleep(REENUMERATION_POLL_S)
            yield
        finally:
            # Closing it lets go of the lock.
            os.close(descriptor)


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
    # The USB serial-number string; None without firmware, and if unread.
    serial: str | None = None

    @property
    def named(self) -> bool:
        """Whether the adapter has a serial number of its own: one that is
        read and is not the firmware's placeholder."""
        return self.serial not in (None, PLACEHOLDER_SERIAL)

    @property
    def path(self) -> tuple[int, ...]:
        """Where the adapter is plugged in: its USB bus, then the ports
        from the root hub down, if the backend says."""
        return (self.device.bus, *(self.device.port_numbers or ()))

    def __str__(self) -> str:
        bus, *ports = self.path
        return (
            f"{self.model.name}, {self.state},"
            + self._serial_said()
            + f" USB bus {bus}"
            + (f" port {'.'.join(map(str, ports))}" if ports else "")
            + f" address {self.device.address}"
        )

    def _serial_said(self) -> str:
        if self.state is State.BARE:
            return ""
        if self.serial is None:
            return " serial not read,"
        if self.serial == PLACEHOLDER_SERIAL:
            return f" serial {self.serial} (the firmware's placeholder),"
        return f" serial {self.serial},"


def _scan(bus: UsbBus, model: Model | None = None) -> list[FoundAdapter]:
    """Every adapter on the bus, of `model` alone if given; no serial
    number is read."""
    return [
        FoundAdapter(*known, device)
        for device in bus.devices()
        if device.idVendor == VENDOR_ID
        and (known := _model(device.idProduct))
        and model in (None, known[0])
    ]


def find_adapters(
    *, bus: UsbBus | None = None, model: Model | None = None
) -> list[FoundAdapter]:
    """Every adapter on the bus, with or without firmware; of `model`
    alone if given.  The serial number of each that has firmware is
    read."""
    bus = bus or LibusbBus()
    return [_identified(bus, found) for found in _scan(bus, model)]


def _identified(bus: UsbBus, found: FoundAdapter) -> FoundAdapter:
    """The adapter with its serial number, if it has its firmware."""
    if found.state is State.BARE:
        return found
    return replace(found, serial=bus.serial(found.device))


@dataclass(frozen=True)
class HexRecord:
    """Bytes of an Intel HEX file and the address they load at."""

    address: int
    data: bytes


def parse_intel_hex(text: str) -> list[HexRecord]:
    """The data records of an Intel HEX file, in its order.  Raises
    ValueError for a malformed line, a bad checksum, a record that is
    neither data nor the end, anything after the end, no end and no
    data."""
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
    if not records:
        raise ValueError("no data records")
    return records


def _bundled_firmware() -> Traversable:
    """The directory of the firmware files the package comes with."""
    return files(__package__) / _BUNDLED_FIRMWARE


def firmware_path(model: Model) -> Traversable:
    """The model's firmware file, the one the package comes with.  Raises
    FirmwareNotFound."""
    path = _bundled_firmware() / model.firmware_name
    if not path.is_file():
        raise FirmwareNotFound(f"no {model.name} firmware at {path}")
    return path


def firmware_records(model: Model) -> list[HexRecord]:
    path = firmware_path(model)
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


def _addresses(bus: UsbBus) -> set[tuple[int, int]]:
    """The USB bus and address of every device that may be an adapter."""
    return {(device.bus, device.address) for device in bus.devices()}


def _reenumerated(
    bus: UsbBus, old: FoundAdapter, before: set[tuple[int, int]]
) -> FoundAdapter:
    """The adapter once it is back on the bus: at the port it left, at an
    address none of the devices `before` the upload had."""
    deadline = time.monotonic() + REENUMERATION_TIMEOUT_S
    while True:
        for found in _scan(bus, old.model):
            address = (found.device.bus, found.device.address)
            if found.path == old.path and address not in before:
                return _identified(bus, found)
        if time.monotonic() >= deadline:
            raise AdapterError(
                f"{old.model.name}: not back on the bus"
                f" {REENUMERATION_TIMEOUT_S:g} s after the firmware upload"
            )
        time.sleep(REENUMERATION_POLL_S)


def _with_firmware(bus: UsbBus, found: FoundAdapter) -> FoundAdapter:
    """The adapter with its firmware: uploaded if it has none, as many
    times as the model takes, each upload waited for until the adapter is
    back on the bus.  Each device is held by bus.guard() from before its
    upload until the adapter has its firmware, so a process that waited
    for one finds the adapter ready and uploads nothing; a device gone
    from the bus by then is not uploaded to, and the adapter at its port
    is gone on with.  The device is given up after each upload, even one
    that fails.
    Raises AdapterError if it does not come back, comes back without
    firmware after this process's uploads, another process holds it too
    long, or it went while waited for and USB gives no ports to find it
    by; FirmwareNotFound."""
    if found.state is State.READY:
        return found
    model = found.model
    records = firmware_records(model)
    timeout_s = model.uploads * REENUMERATION_TIMEOUT_S + UPLOAD_LOCK_MARGIN_S
    uploads = 0
    with ExitStack() as guards:
        while found.state is State.BARE:
            if uploads == model.uploads:
                raise AdapterError(f"{found} after {model.uploads} uploads")
            address = (found.device.bus, found.device.address)
            try:
                guards.enter_context(bus.guard(found.device, timeout_s))
            except FileNotFoundError:
                before = set()
            else:
                before = _addresses(bus)
            if address in before:
                logger.info("%s: uploading firmware", found)
                try:
                    _upload(found.device, model, records)
                finally:
                    bus.release(found.device)
                uploads += 1
                found = _reenumerated(bus, found, before)
                continue
            if found.device.port_numbers is None:
                # Every adapter is then at the bus alone.
                raise AdapterError(
                    f"{found}: left the bus while waited for, and USB gives"
                    " no ports, so it cannot be told from other adapters"
                )
            found = _reenumerated(bus, found, {address})
    return found


def ready_adapters(*, bus: UsbBus | None = None) -> list[FoundAdapter]:
    """Every adapter on the bus, each with its firmware and so its serial
    number: uploaded, one adapter at a time, to each that has none.  The
    file is firmware_path()'s.  Raises as an upload does."""
    bus = bus or LibusbBus()
    return [_with_firmware(bus, found) for found in find_adapters(bus=bus)]


def _timeout() -> pyvisa.errors.VisaIOError:
    """What a pyvisa resource raises for a timeout."""
    return pyvisa.errors.VisaIOError(StatusCode.error_timeout)


@contextmanager
def timeouts_as_visa() -> Iterator[None]:
    """A USB transfer within that times out raises pyvisa's timeout."""
    try:
        yield
    except usb.core.USBTimeoutError as error:
        raise _timeout() from error


def _reply_size(count: int) -> int:
    """The bytes to ask of bulk in for the reply to a read of `count`: more
    than the count and the flags byte, so that the transfer ends on the
    reply's short packet, and whole packets."""
    return ((count + 1) // REPLY_BLOCK + 1) * REPLY_BLOCK


@dataclass(frozen=True)
class Deadline:
    """When an operation is to be done by."""

    # On time.monotonic()'s clock.
    at: float

    @classmethod
    def after(cls, timeout_s: float) -> "Deadline":
        return cls(time.monotonic() + timeout_s)

    def passed(self) -> bool:
        return time.monotonic() >= self.at

    def raise_if_passed(self) -> None:
        """Before a step: raise pyvisa's timeout if the deadline has passed,
        so the step sends nothing."""
        if self.passed():
            raise _timeout()

    def left_ms(self) -> int:
        """What is left, as a USB transfer takes a timeout: whole ms,
        rounded up, and at least 1, since 0 to libusb is none."""
        return max(math.ceil((self.at - time.monotonic()) * MS_PER_S), 1)


# What a bus operation raises when it fails.
_BUS_ERRORS = (AdapterError, pyvisa.errors.VisaIOError, usb.core.USBError)


def _unaddress_deadline() -> Deadline:
    """For the bus commands that leave nobody addressed after an
    operation, which have their own time even if it timed out."""
    return Deadline.after(UNADDRESS_TIMEOUT_MS / MS_PER_S)


def describe_ending(flags: int) -> str:
    """A transfer's flags, with what each says."""
    said = [name for flag, name in _ENDINGS.items() if flags & flag]
    return f"flags {flags:#04x} ({', '.join(said) or 'none known'})"


def _error_name(code: int) -> str:
    return f"error {code} ({_ERRORS.get(code, 'unknown')})"


class Link:
    """The adapter's protocol: registers, bus commands, bus bytes."""

    def __init__(self, device: UsbDevice, model: Model) -> None:
        self.device = device
        self.model = model
        # The adapter's own primary address, once start() has set it.
        self.address = DEFAULT_ADDRESS
        # The hardware control register's value while in use.
        self.hardware = 0
        # Whether a register command's reply may yet come: the command
        # timed out, or the reply taken was another's.
        self._reply_pending = False

    def _drop_late_reply(self) -> None:
        """Take and drop what bulk in holds, until it holds nothing for
        LATE_REPLY_TIMEOUT_MS: else the next command would take a late
        reply for its own, and, the same command, not know it."""
        for _ in range(LATE_REPLY_PACKETS):
            try:
                late = self.device.read(
                    BULK_IN, _REGISTER_REPLY_SIZE, LATE_REPLY_TIMEOUT_MS
                )
            except usb.core.USBTimeoutError:
                self._reply_pending = False
                return
            logger.warning("dropped a late reply: %s", bytes(late).hex(" ") or "empty")
        raise AdapterError(
            f"bulk in still answers after {LATE_REPLY_PACKETS} late packets"
        )

    def _exchange(self, request: bytes, reply_timeout_ms: int) -> bytes:
        """A register command and its reply, without the two-byte header."""
        if self._reply_pending:
            self._drop_late_reply()
        command = request[0]
        try:
            self.device.write(self.model.bulk_out, request, REGISTER_TIMEOUT_MS)
            reply = bytes(
                self.device.read(BULK_IN, _REGISTER_REPLY_SIZE, reply_timeout_ms)
            )
        except usb.core.USBTimeoutError:
            self._reply_pending = True
            raise
        if len(reply) < 2 or reply[0] != ~command & 0xFF:
            self._reply_pending = True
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
        was = self.read_register(_HARDWARE)
        if was & _HW_9914_RUNNING:
            # Left up by a process that ended without idle(): the reset
            # below lets go of ATN, so nobody is left addressed first.
            self._unaddress()
        held = was & ~_HW_LOW_BITS
        running = held | _HW_9914_RUNNING | _HW_NO_PARALLEL_POLL
        self.write_registers((_HARDWARE, held), (_HARDWARE, running))
        self.write_registers(*_SETUP_9914, (_T1, t1), (_ADDRESS, address), *_SETUP_REST)
        self.address = address
        self.hardware = running | _HW_SYSTEM_CONTROLLER
        self.write_registers((_AUXILIARY, _REQUEST_CONTROL), (_HARDWARE, self.hardware))
        self.interface_clear()
        self.remote_enable(True)
        # Instruments see IFC, and REN fall and rise if the adapter was up
        # (left so by a process that was killed): a Keithley 2015 addressed
        # at once took nothing for 1.5 s about every other time, and never
        # after 50 ms.
        time.sleep(BUS_SETTLE_S)

    def interface_clear(self) -> None:
        """Pulse IFC."""
        self.auxiliary(_INTERFACE_CLEAR | _SET)
        time.sleep(INTERFACE_CLEAR_S)
        self.auxiliary(_INTERFACE_CLEAR)

    def remote_enable(self, asserted: bool) -> None:
        """Assert REN, or release it."""
        self.auxiliary(_REMOTE_ENABLE | _SET if asserted else _REMOTE_ENABLE)

    def set_address(self, address: int) -> None:
        """Give the adapter another primary address of its own."""
        self.write_registers((_ADDRESS, address))
        self.address = address

    def _unaddress(self) -> None:
        """Untalk and unlisten, before the adapter lets go of ATN.  An
        instrument left addressed to talk takes ATN going false as its
        turn to talk: a Keithley 2015 with nothing to say queued -420,
        "Query UNTERMINATED", at every close, and at times stopped taking
        bus commands for a while.  A failure is logged at debug level
        and is usual: a bus with no instrument takes no command, nor
        does a 9914 in reset.  What follows resets the 9914 in any
        case."""
        try:
            self.command(bytes([UNTALK, UNLISTEN]), deadline=_unaddress_deadline())
        except _BUS_ERRORS as error:
            logger.debug("untalk and unlisten failed: %s", error)

    def idle(self) -> None:
        """Nobody left addressed, then the 9914 in reset, interrupts and
        LEDs off."""
        self._unaddress()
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

    def _write_ended(self, deadline: Deadline) -> None:
        """Read interrupt packets until one says a write ended.  Raises
        usb.core.USBTimeoutError if none does by the deadline."""
        done = False
        while not done:
            if deadline.passed():
                raise usb.core.USBTimeoutError("no write completion")
            packet = self.device.read(
                self.model.interrupt_in, _INTERRUPT_SIZE, deadline.left_ms()
            )
            done = bool(len(packet) and packet[0] & _WRITE_COMPLETE)

    def _take_write_end(self) -> None:
        """After a write was aborted: take the write-end packet the
        firmware still sends, which the next write would take for its
        own.  Logged if none comes: the adapter may never have had the
        write."""
        try:
            self._write_ended(Deadline.after(WRITE_END_TIMEOUT_MS / MS_PER_S))
        except usb.core.USBTimeoutError:
            logger.warning("no write-end packet after an aborted write")

    def _put(self, data: bytes, flags: int, deadline: Deadline) -> None:
        """Bytes onto the bus; returns once the adapter says all are out.
        A timeout aborts the write and raises pyvisa's timeout."""
        request = (
            bytes([_WRITE_BUS, 0, 0, flags | _WRITE_NO_ADDRESS])
            + len(data).to_bytes(4, "little")
            + data
        )
        try:
            self.device.write(self.model.bulk_out, request, deadline.left_ms())
            self._write_ended(deadline)
            status = self._status()
            while not status[_STATUS_STATE] & _FINISHED:
                # The write-end packet was an earlier write's, left in the
                # interrupt endpoint's one buffer: this write goes on.
                logger.warning("a write-end packet before the write ended; ignored")
                self._write_ended(deadline)
                status = self._status()
        except usb.core.USBTimeoutError as error:
            logger.debug("write of %d bytes timed out; aborting", len(data))
            with self._recovering():
                self.abort(flush=False)
                self._take_write_end()
            raise _timeout() from error
        if (written := int.from_bytes(status[_STATUS_COUNT], "little")) != len(data):
            raise AdapterError(
                f"{written} of {len(data)} bytes written to the bus,"
                f" {describe_ending(status[_STATUS_FLAGS])},"
                f" state {status[_STATUS_STATE]:#04x}"
            )

    def _status(self) -> bytes:
        """The status of the last read or write: state, flags, count."""
        status = bytes(
            self.device.ctrl_transfer(
                _VENDOR_IN, _TRANSFER, _STATUS, 0, _STATUS_SIZE, CONTROL_TIMEOUT_MS
            )
        )
        if len(status) != _STATUS_SIZE:
            raise AdapterError(f"write status answered {status.hex(' ') or 'nothing'}")
        return status

    def command(self, codes: bytes, *, deadline: Deadline) -> None:
        """Bus commands, with ATN."""
        deadline.raise_if_passed()
        self.auxiliary(_TAKE_CONTROL)
        for _ in range(ATN_POLLS):
            if self.read_register(_ADDRESS_STATUS) & _ATN:
                break
        else:
            raise AdapterError("ATN not asserted after taking control")
        self._put(codes, _WRITE_ATN | _WRITE_SLOW, deadline)

    def listen(self, address: int, *more: int, deadline: Deadline) -> None:
        """Address the instrument at `address` to listen and the adapter
        to talk, then send the bus commands `more`."""
        self.command(
            bytes([UNLISTEN, TALK | self.address, LISTEN | address, *more]),
            deadline=deadline,
        )

    def talk(self, address: int, *, deadline: Deadline) -> None:
        """Address the instrument at `address` to talk and the adapter to
        listen."""
        self.command(
            bytes([UNLISTEN, LISTEN | self.address, TALK | address]),
            deadline=deadline,
        )

    def serial_poll(self, address: int, *, deadline: Deadline) -> int:
        """The status byte of the instrument at `address`, by an IEEE 488.1
        serial poll: unlisten, the adapter to listen, serial poll enable
        and the instrument to talk; one byte read; serial poll disable and
        untalk, in a time of their own (UNADDRESS_TIMEOUT_MS), sent also
        when the rest fails, the enabling included: it may have reached
        the bus.  If they fail then too, that is logged at debug level,
        as usual on a bus with no instrument at `address` (see
        `_unaddress`), and the first failure is what is raised.  Bit 6
        (0x40) is set if the instrument was requesting service, and the
        poll ends the request."""
        try:
            self.command(
                bytes(
                    [
                        UNLISTEN,
                        LISTEN | self.address,
                        SERIAL_POLL_ENABLE,
                        TALK | address,
                    ]
                ),
                deadline=deadline,
            )
            data, ended = self.receive(1, end_character=None, deadline=deadline)
        except _BUS_ERRORS:
            try:
                self._end_poll()
            except _BUS_ERRORS as error:
                logger.debug("ending the serial poll failed: %s", error)
            raise
        self._end_poll()
        if len(data) != 1:
            raise AdapterError(
                f"GPIB address {address}: a serial poll read {len(data)}"
                f" bytes, ended with {describe_ending(ended)}"
            )
        return data[0]

    def _end_poll(self) -> None:
        self.command(
            bytes([SERIAL_POLL_DISABLE, UNTALK]), deadline=_unaddress_deadline()
        )

    def send(self, data: bytes, *, deadline: Deadline, eoi: bool = True) -> None:
        """Data to the addressed listeners, EOI with the last byte unless
        `eoi` is false."""
        deadline.raise_if_passed()
        self.auxiliary(_STANDBY)
        self._put(data, _WRITE_EOI if eoi else 0, deadline)

    def receive(
        self, count: int, *, end_character: int | None, deadline: Deadline
    ) -> tuple[bytes, int]:
        """Up to `count` bytes from the addressed talker, until EOI or
        `end_character`, and what ended them (ENDED_BY_*).  A timeout
        aborts the read, drops what it had and raises pyvisa's timeout.
        Raises AdapterError if the adapter was not addressed to listen, or
        the read was aborted."""
        deadline.raise_if_passed()
        flags = _READ_NO_ADDRESS
        if end_character is not None:
            flags |= _READ_UNTIL_CHARACTER
        request = (
            bytes([_READ_BUS, 0, 0, flags])
            + count.to_bytes(4, "little")
            + bytes([end_character or 0])
        )
        self.auxiliary(_STANDBY)
        self.device.write(self.model.bulk_out, request, deadline.left_ms())
        try:
            reply = bytes(
                self.device.read(BULK_IN, _reply_size(count), deadline.left_ms())
            )
        except usb.core.USBTimeoutError as error:
            with self._recovering():
                self._abandon_read(count)
                self.auxiliary(_TAKE_CONTROL)
            raise _timeout() from error
        # pyusb raises nothing for a transfer that timed out with bytes in
        # hand, which may be part of the reply: its last byte would be
        # taken for the flags.  Only a short packet ends a whole reply,
        # at either speed, when the length is not a multiple of the
        # full-speed packet.
        if deadline.passed() and not len(reply) % FULL_SPEED_PACKET:
            with self._recovering():
                self._abandon_read(count)
                self.auxiliary(_TAKE_CONTROL)
            raise _timeout()
        # The reference takes control after every read, for the 9914's
        # address status to be valid.
        self.auxiliary(_TAKE_CONTROL)
        if not reply:
            raise AdapterError("a bus read answered nothing")
        # Aborted, by an abort request or a USB suspend, the read may have
        # ended anywhere, whatever else the flags say.
        if reply[-1] & (ENDED_BY_ABORT | ADDRESSING_UNFINISHED | NOT_ADDRESSED):
            raise AdapterError(f"a bus read ended with {describe_ending(reply[-1])}")
        return reply[:-1], reply[-1]

    def _abandon_read(self, count: int) -> None:
        """After a read's transfer timed out: abort the read and drop the
        reply that frees, if one comes."""
        self.abort(flush=True)
        try:
            dropped = self.device.read(
                BULK_IN, _reply_size(count), ABORT_REPLY_TIMEOUT_MS
            )
        except usb.core.USBTimeoutError:
            logger.warning("no reply to the abort of a read; aborting again")
            self.abort(flush=False)
            return
        logger.debug("read timed out; dropped %d bytes", max(len(dropped) - 1, 0))
