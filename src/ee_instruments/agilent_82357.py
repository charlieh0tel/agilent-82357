"""Agilent 82357A and 82357B USB/GPIB adapters: an opener and a command.

Agilent82357 opens resources as a pyvisa resource manager does, so a
driver built on scpi.MessageInstrument takes it in the manager's place:
`HP8560E(Agilent82357(), "GPIB0::11::INSTR")`.  A timed-out read or write
raises pyvisa.errors.VisaIOError (error_timeout), as a pyvisa resource
does, so MessageInstrument.read() raises TimeoutError and scpi's settle()
takes it as it takes a pyvisa resource's.

The adapter's USB side and protocol are pyvisa_agilent82357.adapter, whose
docstring has the sources, what was tried on the adapters and what is
still to check.  The command's `query` goes through the pyvisa backend,
pyvisa_agilent82357.highlevel; Agilent82357 does not.
"""

import argparse
import logging
import re
import sys
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Self

import pyvisa
import usb.core
from pyvisa.constants import StatusCode
from pyvisa.resources import GPIBInstrument

from ee_instruments.scpi import MS_PER_S
from pyvisa_agilent82357.adapter import (
    DEFAULT_ADDRESS,
    DEFAULT_TIMEOUT_MS,
    ENDED_BY_CHARACTER,
    ENDED_BY_EOI,
    FIRMWARE_VARIABLE,
    READ_CHUNK,
    SELECTED_DEVICE_CLEAR,
    AdapterError,
    FirmwareNotFound,
    LibusbBus,
    Link,
    Model,
    State,
    UsbBus,
    checked_address,
    describe_ending,
    find_adapters,
    load_firmware,
    ready_adapters,
    timeouts_as_visa,
    whole_ms,
)
from pyvisa_agilent82357.highlevel import BOARDS_VARIABLE, number_boards

logger = logging.getLogger(__name__)

_RESOURCE_NAME = re.compile(r"GPIB(\d*)::(\d+)(?:::INSTR)?", re.IGNORECASE)
# The one board Agilent82357 has, and the command's default.
_BOARD = 0
# pyvisa's name for the backend, as a ResourceManager takes it.
_BACKEND = "@agilent82357"


def parse_resource_name(resource_name: str) -> int:
    """The primary address in `GPIB0::<address>::INSTR`; the board number
    and `::INSTR` may be left out.  Raises ValueError for anything else,
    a secondary address included."""
    match = _RESOURCE_NAME.fullmatch(resource_name.strip())
    if not match or int(match[1] or _BOARD) != _BOARD:
        raise ValueError(
            f"{resource_name!r}: not a resource of the form GPIB0::<address>::INSTR"
        )
    return checked_address(int(match[2]))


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

    def __init__(self, link: Link, address: int) -> None:
        self._link: Link | None = link
        self.address = address
        self.timeout = DEFAULT_TIMEOUT_MS
        self.read_termination = ""
        self.write_termination = ""
        self.encoding = "ascii"

    def _open(self) -> tuple[Link, int]:
        if self._link is None:
            raise AdapterError(f"GPIB address {self.address}: closed")
        return self._link, whole_ms(self.timeout)

    def write(self, message: str) -> int:
        return self.write_raw((message + self.write_termination).encode(self.encoding))

    def write_raw(self, message: bytes) -> int:
        """Send the bytes as they are, the last with EOI."""
        link, timeout_ms = self._open()
        if not message:
            return 0
        with timeouts_as_visa():
            link.listen(self.address, timeout_ms)
            link.send(message, timeout_ms)
        return len(message)

    def read(self) -> str:
        with timeouts_as_visa():
            return self._read()

    def _read(self) -> str:
        link, timeout_ms = self._open()
        ending = self.read_termination.encode(self.encoding)
        link.talk(self.address, timeout_ms)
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
                    f" ended with {describe_ending(ended)}"
                )
        return bytes(message).removesuffix(ending).decode(self.encoding)

    def read_bytes(self, count: int) -> bytes:
        with timeouts_as_visa():
            return self._read_bytes(count)

    def _read_bytes(self, count: int) -> bytes:
        link, timeout_ms = self._open()
        link.talk(self.address, timeout_ms)
        taken = bytearray()
        while len(taken) < count:
            data, ended = link.receive(count - len(taken), None, timeout_ms)
            taken += data
            if not data and not ended & ENDED_BY_EOI:
                raise AdapterError(
                    f"GPIB address {self.address}: a read of no bytes"
                    f" ended with {describe_ending(ended)}"
                )
        return bytes(taken)

    def clear(self) -> None:
        link, timeout_ms = self._open()
        with timeouts_as_visa():
            link.listen(self.address, timeout_ms, SELECTED_DEVICE_CLEAR)

    def read_stb(self) -> int:
        """The status byte, by a serial poll (Link.serial_poll())."""
        link, timeout_ms = self._open()
        with timeouts_as_visa():
            return link.serial_poll(self.address, timeout_ms)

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
        self.address = checked_address(address)
        self._bus = bus or LibusbBus()
        self._link: Link | None = None

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _started(self) -> Link:
        if self._link is None:
            found = load_firmware(self.firmware, model=self.model, bus=self._bus)
            with ExitStack() as stack:
                # Given up again if the bring-up fails.
                stack.callback(self._bus.release, found.device)
                self._bus.claim(found.device)
                link = Link(found.device, found.model)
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
        resource = GpibResource(self._started(), address)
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
    ready = [adapter for adapter in found if adapter.state is State.READY]
    # Board number of each by the default numbering, by its place in `found`.
    boards = {
        found.index(adapter): board
        for board, adapter in number_boards(ready, {}).items()
    }
    for place, adapter in enumerate(found):
        board = f"GPIB{boards[place]}" if place in boards else "no board yet"
        print(f"{board}: {adapter}")
    if not found:
        print("no 82357A or 82357B found", file=sys.stderr)
    elif ready and len(ready) < len(found):
        print(
            "the board numbers are of the adapters that have firmware; they"
            " may change when the others have it",
            file=sys.stderr,
        )
    return 0 if found else 1


def _load_firmware(args: argparse.Namespace) -> int:
    found = find_adapters()
    bare = [adapter for adapter in found if adapter.state is State.BARE]
    if not found:
        print("no 82357A or 82357B found", file=sys.stderr)
        return 1
    if not bare:
        print("no adapter is without firmware", file=sys.stderr)
        return 0
    models = {adapter.model.name for adapter in bare}
    if len(models) > 1 and args.file is not None and not args.file.is_dir():
        raise ValueError(
            f"{args.file} is one model's firmware, and adapters of both"
            f" models have none ({', '.join(sorted(models))}); give the"
            " directory of both files, or no file"
        )
    paths = {adapter.path for adapter in bare}
    for adapter in ready_adapters(args.file):
        if adapter.path in paths:
            print(adapter)
    return 0


def _query(args: argparse.Namespace) -> int:
    if args.serial is None:
        board, where, boards = args.board, f"GPIB{args.board}", ""
    else:
        # The adapter of that serial number as the one board there is.
        board, where = _BOARD, f"serial {args.serial}"
        boards = f"GPIB{_BOARD}={args.serial}"
    manager = pyvisa.ResourceManager(boards + _BACKEND)
    try:
        resource = manager.open_resource(
            f"GPIB{board}::{args.address}::INSTR",
            timeout=args.timeout * MS_PER_S,
            write_termination="",
        )
        assert isinstance(resource, GPIBInstrument)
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
                f"{where} address {args.address}: {args.command!r}"
                f" not {said} in {args.timeout:g} s",
                file=sys.stderr,
            )
            return 1
    finally:
        manager.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="An Agilent 82357A or 82357B USB/GPIB adapter, by pyusb."
    )
    verbs = parser.add_subparsers(metavar="VERB", required=True)
    verb = verbs.add_parser(
        "find",
        help="list the adapters: each one's board number as the pyvisa"
        " backend numbers them by default, model, state, serial number and"
        " USB port",
    )
    verb.set_defaults(act=_find)
    verb = verbs.add_parser(
        "load-firmware",
        help="upload the firmware to every adapter that has none, and print"
        " each once it is ready, with its serial number",
    )
    verb.add_argument(
        "file",
        type=Path,
        nargs="?",
        help="Intel HEX file, or the directory of both models' files (default"
        f" ${FIRMWARE_VARIABLE}, then the files the package comes with)",
    )
    verb.set_defaults(act=_load_firmware)
    verb = verbs.add_parser(
        "query",
        help="send one command to one address and print the answer, through"
        " the pyvisa backend; uploads firmware to every adapter without it,"
        " resets the bus (IFC), sends no device clear",
    )
    verb.add_argument("address", type=int, help="primary address")
    verb.add_argument("command")
    which = verb.add_mutually_exclusive_group()
    which.add_argument(
        "--board",
        type=int,
        default=_BOARD,
        metavar="N",
        help="which adapter: GPIB<N> of the pyvisa backend, which numbers the"
        f" adapters by serial number, or as ${BOARDS_VARIABLE} says (default"
        f" {_BOARD}); `find` prints the numbers",
    )
    which.add_argument(
        "--serial",
        metavar="S",
        help="which adapter, by its USB serial number, as `find` prints it",
    )
    verb.add_argument(
        "--timeout", type=float, default=10.0, metavar="S", help="default 10"
    )
    verb.set_defaults(act=_query)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        return int(args.act(args))
    except (
        AdapterError,
        FirmwareNotFound,
        ValueError,
        pyvisa.errors.VisaIOError,
    ) as error:
        print(error, file=sys.stderr)
        return 1
    except usb.core.USBError as error:
        print(f"USB: {error} (README.md has the udev rule)", file=sys.stderr)
        return 1
    except OSError as error:
        # pyvisa's, for a library it could not make: a malformed
        # BOARDS_VARIABLE.
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
