"""Annotated listings of the Agilent 82357A and 82357B firmware.

Runs dis51 (the 8051 disassembler, Debian package dis51) on a firmware
image and applies an annotation file to its listing: entry points, names
for code, RAM, register and bit addresses, comments, and the tables the
Keil C51 switch helper reads, which dis51 takes for code.

    uv run python tools/agilent_82357_listing.py tools/agilent_82357a.toml
    uv run python tools/agilent_82357_listing.py tools/agilent_82357b.toml

The annotation files and docs/agilent_82357_protocol.md say what the
firmware does; the listing is how to check them.
"""

import argparse
import re
import subprocess
import sys
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ee_instruments.agilent_82357 import parse_intel_hex

DISASSEMBLER = "dis51"
# Where a relative `hex` in an annotation file is taken from.
_REPOSITORY = Path(__file__).resolve().parent.parent

# Opcodes whose second byte is a bit address.
_BIT_OPCODES = frozenset(
    {0x10, 0x20, 0x30, 0x72, 0x82, 0x92, 0xA0, 0xA2, 0xB0, 0xB2, 0xC2, 0xD2}
)
# Direct and bit addresses from here up belong to special function registers.
_SFR_BASE = 0x80
# Bit addresses below _SFR_BASE are bits of the RAM bytes from here.
_BIT_RAM_BASE = 0x20
_BITS_PER_BYTE = 8
# The names dis51 prints for the four classic port registers, which the
# EZ-USB parts use otherwise.
_PORT_NAMES = {0x80: "P0", 0x90: "P1", 0xA0: "P2", 0xB0: "P3"}
# A switch table entry: a 16-bit target, then the 8-bit case value.  A zero
# target ends the table; the 16-bit default target follows it.
_CASE_ENTRY_SIZE = 3
_WORD_SIZE = 2
_RET = 0x22
# The most data bytes in an Intel HEX record written here, and the record
# that ends a file.
_HEX_RECORD_SIZE = 16
_HEX_END_RECORD = ":00000001FF"

# A dis51 -l line holding bytes: address, bytes, text.
_CODE_LINE = re.compile(r"^  ([0-9A-F]{4}) ([0-9A-F]+)\s+(.*?)\s*$")
_LABEL_LINE = re.compile(r"^(L\d{4}):$")
_LABEL = re.compile(r"\bL\d{4}\b")
_DPTR_LOAD = re.compile(r"^MOV DPTR, #([0-9A-F]+)h$")
# Columns the instruction text is padded to before a comment.
_TEXT_WIDTH = 28


@dataclass(frozen=True)
class JumpTable:
    """A table of jump instructions reached by `JMP @A+DPTR` or, in the
    EZ-USB autovector table, by the chip replacing a jump's low byte."""

    address: int
    count: int
    # Bytes from one jump to the next.
    stride: int


@dataclass
class Annotations:
    """What an annotation file says of an image."""

    hex_path: Path
    # Code addresses to start from besides the reset vector.
    entries: list[int] = field(default_factory=list)
    jump_tables: list[JumpTable] = field(default_factory=list)
    # Where the switch tables are (the address after the helper's call).
    case_tables: list[int] = field(default_factory=list)
    # Names: of code, XDATA, direct (RAM and register) and bit addresses.
    labels: dict[int, str] = field(default_factory=dict)
    xdata: dict[int, str] = field(default_factory=dict)
    direct: dict[int, str] = field(default_factory=dict)
    bits: dict[int, str] = field(default_factory=dict)
    # Comments by code address: on the line, and in a block before it.
    comments: dict[int, str] = field(default_factory=dict)
    blocks: dict[int, str] = field(default_factory=dict)


def _by_address(table: Mapping[str, Any]) -> dict[int, str]:
    """A TOML table keyed by addresses as strings ("0x1A35")."""
    return {int(key, 0): str(value) for key, value in table.items()}


def load_annotations(path: Path) -> Annotations:
    """Read an annotation file."""
    with path.open("rb") as file:
        raw = tomllib.load(file)
    hex_path = Path(raw["hex"])
    return Annotations(
        hex_path=hex_path if hex_path.is_absolute() else _REPOSITORY / hex_path,
        entries=[int(entry) for entry in raw.get("entries", [])],
        jump_tables=[
            JumpTable(int(t["address"]), int(t["count"]), int(t["stride"]))
            for t in raw.get("jump_table", [])
        ],
        case_tables=[int(address) for address in raw.get("case_tables", [])],
        labels=_by_address(raw.get("labels", {})),
        xdata=_by_address(raw.get("xdata", {})),
        direct=_by_address(raw.get("direct", {})),
        bits=_by_address(raw.get("bits", {})),
        comments=_by_address(raw.get("comments", {})),
        blocks=_by_address(raw.get("blocks", {})),
    )


def load_image(path: Path) -> dict[int, int]:
    """An Intel HEX file as address -> byte."""
    image: dict[int, int] = {}
    for record in parse_intel_hex(path.read_text(encoding="ascii")):
        for offset, byte in enumerate(record.data):
            image[record.address + offset] = byte
    return image


def _word(image: Mapping[int, int], address: int) -> int:
    return image[address] << 8 | image[address + 1]


@dataclass(frozen=True)
class CaseTable:
    """A switch table as read from the image."""

    address: int
    # (case value, target), in the table's order.
    cases: tuple[tuple[int, int], ...]
    default: int

    @property
    def end(self) -> int:
        """The address after the table."""
        return self.address + len(self.cases) * _CASE_ENTRY_SIZE + 2 * _WORD_SIZE

    @property
    def targets(self) -> list[int]:
        return [target for _, target in self.cases] + [self.default]


def read_case_table(image: Mapping[int, int], address: int) -> CaseTable:
    """The switch table at `address`."""
    cases = []
    position = address
    while (target := _word(image, position)) != 0:
        cases.append((image[position + _WORD_SIZE], target))
        position += _CASE_ENTRY_SIZE
    return CaseTable(address, tuple(cases), _word(image, position + _WORD_SIZE))


def entry_points(annotations: Annotations, tables: Sequence[CaseTable]) -> list[int]:
    """Every address dis51 is to start from."""
    entries = {0, *annotations.entries}
    for jump_table in annotations.jump_tables:
        entries |= {
            jump_table.address + index * jump_table.stride
            for index in range(jump_table.count)
        }
    for table in tables:
        entries |= set(table.targets)
    return sorted(entries)


def _token(value: int) -> str:
    """A number as dis51 prints an address operand: 5Ah, 0D8h."""
    digits = f"{value:X}"
    return f"{'0' if digits[0].isalpha() else ''}{digits}h"


def bit_name(annotations: Annotations, bit: int) -> str:
    """A bit address by name, or as its byte and bit number."""
    if name := annotations.bits.get(bit):
        return name
    if bit >= _SFR_BASE:
        byte = bit - bit % _BITS_PER_BYTE
    else:
        byte = _BIT_RAM_BASE + bit // _BITS_PER_BYTE
    name = annotations.direct.get(byte, f"{byte:02X}h")
    return f"{name}.{bit % _BITS_PER_BYTE}"


def _operands(annotations: Annotations, raw: bytes, text: str) -> str:
    """Instruction text with its bit or direct addresses named."""
    mnemonic, _, operands = text.partition(" ")
    if not operands:
        return text
    if raw[0] in _BIT_OPCODES:
        bit = raw[1]
        port = _PORT_NAMES.get(bit - bit % _BITS_PER_BYTE)
        printed = f"{port}\\.{bit % _BITS_PER_BYTE}" if port else _token(bit)
        pattern = re.compile(rf"(?<![#\w]){printed}(?!\w)")
        return f"{mnemonic} {pattern.sub(bit_name(annotations, bit), operands, 1)}"
    for value in raw[1:]:
        if name := annotations.direct.get(value):
            printed = _PORT_NAMES.get(value, _token(value))
            pattern = re.compile(rf"(?<![#\w]){printed}(?![\w.])")
            operands = pattern.sub(name, operands)
    return f"{mnemonic} {operands}"


def _label_addresses(lines: Sequence[str]) -> dict[str, int]:
    """dis51's labels, each with the address of the line after it."""
    addresses: dict[str, int] = {}
    pending: list[str] = []
    for line in lines:
        if label := _LABEL_LINE.match(line):
            pending.append(label.group(1))
        elif code := _CODE_LINE.match(line):
            for name in pending:
                addresses[name] = int(code.group(1), 16)
            pending.clear()
    return addresses


def annotate(
    lines: Sequence[str], annotations: Annotations, tables: Sequence[CaseTable]
) -> list[str]:
    """dis51's listing with the annotations applied."""
    label_addresses = _label_addresses(lines)
    table_starts = {table.address: table for table in tables}

    def code_name(address: int) -> str:
        return annotations.labels.get(address, f"L_{address:04X}")

    def renamed(match: re.Match[str]) -> str:
        return code_name(label_addresses[match.group(0)])

    def formatted(address: int, raw: str, text: str, comment: str) -> str:
        line = f"  {address:04X} {raw:<6}  {text}"
        return f"{line:<{_TEXT_WIDTH + 15}}; {comment}" if comment else line

    # Addresses to label though dis51 does not: it labels only what its
    # own code refers to.
    named = set(annotations.labels)
    for table in tables:
        named |= set(table.targets)
    for jump_table in annotations.jump_tables:
        named |= {
            jump_table.address + index * jump_table.stride
            for index in range(jump_table.count)
        }
    out: list[str] = []
    labeled: set[int] = set()
    skip_until = 0
    for line in lines:
        if label := _LABEL_LINE.match(line):
            address = label_addresses.get(label.group(1))
            if address is not None and address not in labeled:
                labeled.add(address)
                if block := annotations.blocks.get(address):
                    out.append("")
                    out.extend(f"; {part}".rstrip() for part in block.splitlines())
                out.append(f"{code_name(address)}:")
            continue
        code = _CODE_LINE.match(line)
        if code is None:
            out.append(line)
            continue
        address = int(code.group(1), 16)
        if address < skip_until:
            continue
        if (found := table_starts.get(address)) is not None:
            for index, (value, target) in enumerate(found.cases):
                where = found.address + index * _CASE_ENTRY_SIZE
                text = f"CASE {_token(value)}, {code_name(target)}"
                out.append(formatted(where, "", text, ""))
            where = found.end - 2 * _WORD_SIZE
            out.append(formatted(where, "", f"DEFAULT {code_name(found.default)}", ""))
            skip_until = found.end
            continue
        raw, text = code.group(2), code.group(3)
        if address not in labeled and address in named:
            labeled.add(address)
            if block := annotations.blocks.get(address):
                out.append("")
                out.extend(f"; {part}".rstrip() for part in block.splitlines())
            out.append(f"{code_name(address)}:")
        comment = annotations.comments.get(address, "")
        if not text.startswith("DB "):
            text = _operands(annotations, bytes.fromhex(raw), text)
            text = _LABEL.sub(renamed, text)
            if not comment and (load := _DPTR_LOAD.match(text)):
                comment = annotations.xdata.get(int(load.group(1), 16), "")
        out.append(formatted(address, raw, text, comment))
    return out


def intel_hex(image: Mapping[int, int]) -> str:
    """An image as Intel HEX, a record for each run of up to 16 bytes."""
    records = []
    addresses = sorted(image)
    while addresses:
        start = addresses[0]
        size = 1
        while (
            size < _HEX_RECORD_SIZE
            and size < len(addresses)
            and addresses[size] == start + size
        ):
            size += 1
        data = bytes(image[address] for address in addresses[:size])
        record = bytes([size, start >> 8, start & 0xFF, 0]) + data
        records.append(f":{record.hex().upper()}{-sum(record) & 0xFF:02X}")
        addresses = addresses[size:]
    return "\n".join([*records, _HEX_END_RECORD, ""])


def disassemble(
    image: Mapping[int, int], entries: Sequence[int], tables: Sequence[CaseTable]
) -> list[str]:
    """dis51's listing of an image from the given entry points.  dis51
    takes a switch table for the code its call returns to, and goes on
    past the table's end out of step, so the tables are handed to it as
    RET instructions; annotate() prints them from the image."""
    blanked = dict(image)
    for table in tables:
        blanked.update(dict.fromkeys(range(table.address, table.end), _RET))
    result = subprocess.run(
        [DISASSEMBLER, "-l", *(str(entry) for entry in entries)],
        input=intel_hex(blanked),
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.splitlines()


def listing(annotations: Annotations) -> list[str]:
    """The annotated listing of the image an annotation file names."""
    image = load_image(annotations.hex_path)
    tables = [read_case_table(image, address) for address in annotations.case_tables]
    lines = disassemble(image, entry_points(annotations, tables), tables)
    return annotate(lines, annotations, tables)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("annotations", type=Path, help="annotation file (TOML)")
    parser.add_argument(
        "-o", "--output", type=Path, help="listing file (default: stdout)"
    )
    args = parser.parse_args(argv)
    text = "\n".join(listing(load_annotations(args.annotations))) + "\n"
    if args.output is None:
        sys.stdout.write(text)
    else:
        args.output.write_text(text, encoding="ascii")
    return 0


if __name__ == "__main__":
    sys.exit(main())
