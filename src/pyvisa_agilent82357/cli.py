"""Agilent 82357A and 82357B USB/GPIB adapters from the command line: find
them, upload their firmware, find the instruments on a bus, send one
command to an instrument.

The command is `agilent_82357`, and `python -m pyvisa_agilent82357`.  Its
`scan` and `query` go through the pyvisa backend (highlevel), as a
program does with `pyvisa.ResourceManager("@agilent82357")`.  `scan`
serial polls each primary address but the adapter's own: an instrument
that answers is there.  An instrument that does not do serial polls
(IEEE 488.1 SR0) is not found, a poll ends a request for service, and
an instrument may answer at more than one address (the HP 8753A also at
its address XOR 1, which passes through to its own bus).  Unless told
not to, `scan` then asks each that answered for its IEEE 488.2
identification, `*IDN?`, which an instrument older than 488.2 may take
as an error.  The adapter's USB side and protocol are adapter, whose
docstring has the sources and what was tried on the adapters.
"""

import argparse
import errno
import logging
import sys

import pyvisa
import usb.core
from pyvisa.constants import StatusCode
from pyvisa.resources import GPIBInstrument, GPIBInterface

from pyvisa_agilent82357.adapter import (
    MAX_ADDRESS,
    MS_PER_S,
    AdapterError,
    FirmwareNotFound,
    State,
    find_adapters,
    ready_adapters,
)
from pyvisa_agilent82357.highlevel import BACKEND, BOARDS_VARIABLE, number_boards

logger = logging.getLogger(__name__)

# The command's name, also when run as `python -m pyvisa_agilent82357`.
_PROG = "agilent_82357"
# The board `scan` and `query` take unless told.
_BOARD = 0
# How long `scan` waits for each address's status byte unless told, in
# seconds: an instrument answers a serial poll in milliseconds.
_SCAN_TIMEOUT_S = 0.2
# What to check, by the errno of a USB error.
_USB_HINTS = {
    errno.EACCES: "README.md has the udev rule",
    errno.EBUSY: "another process has the adapter",
}
# What `scan` asks each instrument it finds, and how long it waits for
# the answer, in seconds.
_IDENTIFY = "*IDN?"
_IDENTIFY_TIMEOUT_S = 2.0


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
    paths = {adapter.path for adapter in bare}
    for adapter in ready_adapters():
        if adapter.path in paths:
            print(adapter)
    return 0


def _which(args: argparse.Namespace) -> tuple[pyvisa.ResourceManager, int, str]:
    """A resource manager, the board number in it of the adapter that
    `--board` or `--serial` names, and that adapter as messages name it."""
    if args.serial is None:
        board, where, boards = args.board, f"GPIB{args.board}", ""
    else:
        # The adapter of that serial number as the one board there is.
        board, where = _BOARD, f"serial {args.serial}"
        boards = f"GPIB{_BOARD}={args.serial}"
    return pyvisa.ResourceManager(boards + BACKEND), board, where


def _add_which(verb: argparse.ArgumentParser) -> None:
    """`--board` and `--serial`, which _which() reads."""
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


def _scan(args: argparse.Namespace) -> int:
    manager, board, where = _which(args)
    found = 0
    try:
        interface = manager.open_resource(f"GPIB{board}::INTFC")
        assert isinstance(interface, GPIBInterface)
        own = interface.primary_address
        for address in range(MAX_ADDRESS + 1):
            if address == own:
                continue
            resource = manager.open_resource(
                f"GPIB{board}::{address}::INSTR", timeout=args.timeout * MS_PER_S
            )
            assert isinstance(resource, GPIBInstrument)
            try:
                status = resource.read_stb()
            except pyvisa.errors.VisaIOError as error:
                if error.error_code != StatusCode.error_timeout:
                    raise
                continue
            finally:
                resource.close()
            found += 1
            line = f"{where} address {address}: status byte 0x{status:02X}"
            if args.identify:
                try:
                    line += ", " + _ask(
                        manager, board, address, _IDENTIFY, _IDENTIFY_TIMEOUT_S
                    )
                except _Unanswered as error:
                    line += f", {error}"
            print(line)
    finally:
        manager.close()
    if not found:
        print(
            f"{where}: no address answered a serial poll in {args.timeout:g} s",
            file=sys.stderr,
        )
    return 0 if found else 1


class _Unanswered(Exception):
    """A command no instrument took (no listener at the address) or that
    was not answered in time; the text says which."""


def _ask(
    manager: pyvisa.ResourceManager,
    board: int,
    address: int,
    command: str,
    timeout_s: float,
) -> str:
    """The answer to `command` of the instrument at `address`, stripped.
    Raises _Unanswered on a timeout."""
    resource = manager.open_resource(
        f"GPIB{board}::{address}::INSTR",
        timeout=timeout_s * MS_PER_S,
        write_termination="",
    )
    assert isinstance(resource, GPIBInstrument)
    # A command nobody takes is a timeout too: no listener at the address.
    said = "taken"
    try:
        resource.write(command)
        said = "answered"
        return resource.read().strip()
    except pyvisa.errors.VisaIOError as error:
        if error.error_code != StatusCode.error_timeout:
            raise
        raise _Unanswered(f"{command!r} not {said} in {timeout_s:g} s") from error
    finally:
        resource.close()


def _query(args: argparse.Namespace) -> int:
    manager, board, where = _which(args)
    try:
        print(_ask(manager, board, args.address, args.command, args.timeout))
    except _Unanswered as error:
        print(f"{where} address {args.address}: {error}", file=sys.stderr)
        return 1
    finally:
        manager.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog=_PROG,
        description="An Agilent 82357A or 82357B USB/GPIB adapter, by pyusb.",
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
    verb.set_defaults(act=_load_firmware)
    verb = verbs.add_parser(
        "scan",
        help="serial poll every primary address but the adapter's own, through"
        " the pyvisa backend, and print each that answers, with its status"
        f" byte and its answer to {_IDENTIFY}; uploads firmware to every"
        " adapter without it, resets the bus (IFC)",
    )
    _add_which(verb)
    verb.add_argument(
        "--timeout",
        type=float,
        default=_SCAN_TIMEOUT_S,
        metavar="S",
        help=f"for each address; default {_SCAN_TIMEOUT_S:g}",
    )
    verb.add_argument(
        "--identify",
        action=argparse.BooleanOptionalAction,
        default=True,
        help=f"ask each instrument found {_IDENTIFY}, in"
        f" {_IDENTIFY_TIMEOUT_S:g} s (default)",
    )
    verb.set_defaults(act=_scan)
    verb = verbs.add_parser(
        "query",
        help="send one command to one address and print the answer, through"
        " the pyvisa backend; uploads firmware to every adapter without it,"
        " resets the bus (IFC), sends no device clear",
    )
    verb.add_argument("address", type=int, help="primary address")
    verb.add_argument("command")
    _add_which(verb)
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
        hint = _USB_HINTS.get(error.errno)
        print(f"USB: {error}" + (f" ({hint})" if hint else ""), file=sys.stderr)
        return 1
    except OSError as error:
        # pyvisa's, for a library it could not make: a malformed
        # BOARDS_VARIABLE.
        print(error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
