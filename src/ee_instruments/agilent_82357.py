"""Agilent 82357A and 82357B USB/GPIB adapters from the command line: find
them, upload their firmware, send one command to an instrument.

A driver is given pyvisa's resource manager for the adapters' backend,
pyvisa_agilent82357: `HP8560E(pyvisa.ResourceManager("@agilent82357"),
"GPIB0::11::INSTR")`.  The command's `query` goes through it too.  The
adapter's USB side and protocol are pyvisa_agilent82357.adapter, whose
docstring has the sources, what was tried on the adapters and what is
still to check.
"""

import argparse
import logging
import sys
from pathlib import Path

import pyvisa
import usb.core
from pyvisa.constants import StatusCode
from pyvisa.resources import GPIBInstrument

from ee_instruments.scpi import MS_PER_S
from pyvisa_agilent82357.adapter import (
    FIRMWARE_VARIABLE,
    AdapterError,
    FirmwareNotFound,
    State,
    find_adapters,
    ready_adapters,
)
from pyvisa_agilent82357.highlevel import BOARDS_VARIABLE, number_boards

logger = logging.getLogger(__name__)

# The board `query` takes unless told.
_BOARD = 0
# pyvisa's name for the backend, as a ResourceManager takes it.
_BACKEND = "@agilent82357"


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
