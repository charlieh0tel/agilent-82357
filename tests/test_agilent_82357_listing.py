"""Tests for tools/agilent_82357_listing.py."""

import shutil
from pathlib import Path

import pytest
from agilent_82357_listing import (
    DISASSEMBLER,
    Annotations,
    CaseTable,
    JumpTable,
    annotate,
    bit_name,
    entry_points,
    intel_hex,
    listing,
    load_annotations,
    load_image,
    read_case_table,
)

TOOLS = Path(__file__).resolve().parent.parent / "tools"
MODEL_FILES = ("agilent_82357a.toml", "agilent_82357b.toml")

# A switch table at 0x10: 3 -> 0x0123, 0x7E -> 0x0456, default 0x0789.
CASE_IMAGE = dict(
    enumerate(bytes.fromhex("0123 03 0456 7E 0000 0789".replace(" ", "")), start=0x10)
)
CASE_TABLE = CaseTable(0x10, ((0x03, 0x0123), (0x7E, 0x0456)), 0x0789)

# dis51 -l output: a call of the switch helper, its table (blanked), bit and
# register operands, and labeled routines.
DIS51 = """\
CSEG AT 0000h
  0000 020100		LJMP L0001

  000D 120200		LCALL L0002
  0010 22    		RET
  0011 22    		DB 022h
  0019 22    		DB 022h
  001A 300305		JNB 3h, L0001
  001D C2A8  		CLR EX0
L0001:
  0100 907FCD		MOV DPTR, #07FCDh
  0103 E50B  		MOV A, 0Bh
  0105 740B  		MOV A, #0Bh
  0107 5391EF		ANL 91h, #0EFh
  010A 85B01C		MOV 1Ch, P3
  010D D2B6  		SETB P3.6
  010F 22    		RET
L0002:
  0200 22    		RET
"""


def annotations(**fields: object) -> Annotations:
    return Annotations(hex_path=Path("unused.hex"), **fields)  # type: ignore[arg-type]


def test_read_case_table() -> None:
    table = read_case_table(CASE_IMAGE, 0x10)
    assert table == CASE_TABLE
    assert table.end == 0x1A
    assert table.targets == [0x0123, 0x0456, 0x0789]


def test_read_case_table_with_no_cases() -> None:
    image = dict(enumerate(bytes.fromhex("00000789"), start=0x20))
    table = read_case_table(image, 0x20)
    assert table.cases == ()
    assert table.default == 0x0789
    assert table.end == 0x24


def test_entry_points_are_reset_vectors_and_table_targets() -> None:
    notes = annotations(entries=[0x43, 0x03], jump_tables=[JumpTable(0x1500, 3, 4)])
    assert entry_points(notes, [CASE_TABLE]) == [
        0x0000,
        0x0003,
        0x0043,
        0x0123,
        0x0456,
        0x0789,
        0x1500,
        0x1504,
        0x1508,
    ]


def test_intel_hex_round_trip(tmp_path: Path) -> None:
    image = dict(enumerate(range(40), start=0x00F0)) | {0x2000: 0xAB}
    text = intel_hex(image)
    assert text.splitlines()[0] == ":1000F000000102030405060708090A0B0C0D0E0F88"
    assert text.splitlines()[-1] == ":00000001FF"
    path = tmp_path / "image.hex"
    path.write_text(text, encoding="ascii")
    assert load_image(path) == image


def test_bit_name() -> None:
    notes = annotations(bits={0x04: "abort"}, direct={0x21: "flags", 0xB0: "IOD"})
    assert bit_name(notes, 0x04) == "abort"
    assert bit_name(notes, 0x03) == "20h.3"
    assert bit_name(notes, 0x0F) == "flags.7"
    assert bit_name(notes, 0xB6) == "IOD.6"
    assert bit_name(notes, 0xE7) == "E0h.7"


def test_annotate() -> None:
    notes = annotations(
        labels={0x0100: "start", 0x0019: "table_end"},
        xdata={0x7FCD: "OUT4BC"},
        direct={0x0B: "xfer_flags", 0x91: "EXIF", 0xB0: "IOD"},
        bits={0x03: "end_seen"},
        comments={0x0103: "the flags", 0x0019: "data"},
        blocks={0x0100: "Start.\nSecond line."},
    )
    assert annotate(DIS51.splitlines(), notes, [CASE_TABLE]) == [
        "CSEG AT 0000h",
        "  0000 020100  LJMP start",
        "",
        "  000D 120200  LCALL L_0200",
        "  0010         CASE 3h, L_0123",
        "  0013         CASE 7Eh, L_0456",
        "  0016         DEFAULT L_0789",
        "  001A 300305  JNB end_seen, start",
        "  001D C2A8    CLR EX0",
        "",
        "; Start.",
        "; Second line.",
        "start:",
        "  0100 907FCD  MOV DPTR, #07FCDh           ; OUT4BC",
        "  0103 E50B    MOV A, xfer_flags           ; the flags",
        "  0105 740B    MOV A, #0Bh",
        "  0107 5391EF  ANL EXIF, #0EFh",
        "  010A 85B01C  MOV 1Ch, IOD",
        "  010D D2B6    SETB IOD.6",
        "  010F 22      RET",
        "L_0200:",
        "  0200 22      RET",
    ]


def test_annotate_labels_table_targets_and_named_data() -> None:
    lines = ["  0123 22    \t\tRET", "  0300 12    \t\tDB 012h "]
    notes = annotations(labels={0x0300: "device_descriptor"})
    assert annotate(lines, notes, [CASE_TABLE]) == [
        "L_0123:",
        "  0123 22      RET",
        "device_descriptor:",
        "  0300 12      DB 012h",
    ]


@pytest.mark.parametrize("name", MODEL_FILES)
def test_annotation_files_name_addresses_in_their_images(name: str) -> None:
    notes = load_annotations(TOOLS / name)
    image = load_image(notes.hex_path)
    for address in [*notes.labels, *notes.comments, *notes.case_tables]:
        assert address in image, f"{name}: 0x{address:04X} is not in the image"
    for table in notes.jump_tables:
        last = table.address + (table.count - 1) * table.stride
        assert table.address in image and last in image


@pytest.mark.skipif(shutil.which(DISASSEMBLER) is None, reason="dis51 not installed")
@pytest.mark.parametrize("name", MODEL_FILES)
def test_listing_reaches_every_named_routine(name: str) -> None:
    notes = load_annotations(TOOLS / name)
    lines = listing(notes)
    for label in notes.labels.values():
        assert f"{label}:" in lines
    # Every comment is on an instruction dis51 reached.
    for address, comment in notes.comments.items():
        assert any(
            line.startswith(f"  {address:04X} ") and line.endswith(f"; {comment}")
            for line in lines
        ), f"{name}: no line for the comment at 0x{address:04X}"
