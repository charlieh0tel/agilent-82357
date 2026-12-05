"""The agilent_82357 command (pyvisa_agilent82357.cli), on the fake
adapter."""

import errno
import runpy
from pathlib import Path
from weakref import WeakValueDictionary

import pytest
import usb.core
from pyvisa.highlevel import VisaLibraryBase, get_wrapper_class

from pyvisa_agilent82357 import WRAPPER_CLASS, cli, highlevel
from pyvisa_agilent82357 import adapter as adapter_module
from pyvisa_agilent82357.adapter import (
    DEFAULT_ADDRESS,
    MAX_ADDRESS,
    MODEL_A,
    MODEL_B,
    PLACEHOLDER_SERIAL,
)
from pyvisa_agilent82357.cli import main
from pyvisa_agilent82357.highlevel import BACKEND, BOARDS_VARIABLE
from pyvisa_agilent82357.testing import (
    FIRST_ADDRESS,
    FIRST_SERIAL,
    REQUESTING_SERVICE,
    FakeBus,
    FakeInstrument,
)

# The instrument's primary address.
ADDRESS = 11
# Parts of what `find` prints.
PLACEHOLDER = "(the firmware's placeholder)"
AT_PORT_3 = "USB bus 1 port 3 address 7"
# Two data records and the end, as a firmware file.
FIRMWARE = ":03000000020B2FC1\n:0400100001020304E2\n:00000001FF\n"


def identified(idn: str, silent: set[bytes]) -> FakeInstrument:
    """An instrument that answers `idn`, a line feed after it, to every
    message it hears but those in `silent`."""
    return FakeInstrument(
        lambda heard: None if heard in silent else idn.encode() + b"\n"
    )


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter_module, "REENUMERATION_POLL_S", 0.0)
    monkeypatch.setattr(adapter_module, "INTERFACE_CLEAR_S", 0.0)
    monkeypatch.setattr(adapter_module, "BUS_SETTLE_S", 0.0)


@pytest.fixture
def firmware(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A directory standing for the package's own, of FIRMWARE for each
    model."""
    directory = tmp_path / "firmware"
    directory.mkdir()
    for model in (MODEL_A, MODEL_B):
        (directory / model.firmware_name).write_text(FIRMWARE)
    monkeypatch.setattr(adapter_module, "_bundled_firmware", lambda: directory)
    return directory


def test_main_find(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bus = FakeBus(MODEL_B, ready=False)
    monkeypatch.setattr(adapter_module, "LibusbBus", lambda: bus)
    assert main(["find"]) == 0
    assert capsys.readouterr().out == (
        f"no board yet: 82357B, no firmware, USB bus 1 port 1 address {FIRST_ADDRESS}\n"
    )
    # Ready adapters have the default numbering's board numbers: by serial
    # number, then those with none of their own by port.
    bus.add(MODEL_A, serial="MY5")
    bus.add(MODEL_B, serial=PLACEHOLDER_SERIAL)
    bus.add(MODEL_B, serial="MY3")
    bus.add(MODEL_A, serial=None)
    assert main(["find"]) == 0
    printed = capsys.readouterr()
    assert printed.out.splitlines() == [
        "no board yet: 82357B, no firmware, USB bus 1 port 1 address 5",
        "GPIB1: 82357A, ready, serial MY5, USB bus 1 port 2 address 6",
        f"GPIB2: 82357B, ready, serial US12345678 {PLACEHOLDER}, {AT_PORT_3}",
        "GPIB0: 82357B, ready, serial MY3, USB bus 1 port 4 address 8",
        "GPIB3: 82357A, ready, serial not read, USB bus 1 port 5 address 9",
    ]
    assert "they may change when the others have it" in printed.err
    assert bus.uploads == 0
    monkeypatch.setattr(bus, "devices", list)
    assert main(["find"]) == 1
    assert "no 82357A or 82357B found" in capsys.readouterr().err


def test_main_load_firmware(
    firmware: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bus = FakeBus(MODEL_B, ready=False)
    monkeypatch.setattr(adapter_module, "LibusbBus", lambda: bus)
    (firmware / MODEL_B.firmware_name).unlink()
    monkeypatch.setattr(adapter_module, "FIRMWARE_DIRS", (tmp_path / "absent",))
    assert main(["load-firmware"]) == 1
    assert "linux-gpib distributes it" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["load-firmware", "--model", "82357B"])
    with pytest.raises(SystemExit):
        main(["load-firmware", str(tmp_path)])
    capsys.readouterr()
    (firmware / MODEL_B.firmware_name).write_text(FIRMWARE)
    assert main(["load-firmware"]) == 0
    assert capsys.readouterr().out == (
        f"82357B, ready, serial {FIRST_SERIAL}, USB bus 1 port 1"
        f" address {FIRST_ADDRESS + 2}\n"
    )
    assert main(["load-firmware"]) == 0
    printed = capsys.readouterr()
    assert (printed.out, printed.err) == ("", "no adapter is without firmware\n")
    monkeypatch.setattr(bus, "devices", list)
    assert main(["load-firmware"]) == 1
    assert "no 82357A or 82357B found" in capsys.readouterr().err


def test_main_load_firmware_uploads_to_every_adapter_without_it(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bus = FakeBus(MODEL_B, serial="MY2", ready=False)
    ready = bus.add(MODEL_B, serial="MY3")
    other = bus.add(MODEL_A, serial="MY1", ready=False)
    monkeypatch.setattr(adapter_module, "LibusbBus", lambda: bus)
    # The package's own files, each model its own.
    assert main(["load-firmware"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "82357B, ready, serial MY2, USB bus 1 port 1 address 9",
        "82357A, ready, serial MY1, USB bus 1 port 3 address 10",
    ]
    assert (bus.uploads, ready.uploads, other.uploads) == (2, 0, 1)
    assert bus.history[0].ram != other.history[0].ram


def test_main_query(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bus = FakeBus(MODEL_A, serial="MY2")
    # Messages the instruments do not answer.
    silent: set[bytes] = set()
    instrument = bus.instruments[ADDRESS] = identified("HP8560E,002,H03", silent)
    monkeypatch.setattr(highlevel, "LibusbBus", lambda: bus)
    # pyvisa keeps one library for each library path.
    monkeypatch.setattr(VisaLibraryBase, "_registry", WeakValueDictionary())
    monkeypatch.delenv(BOARDS_VARIABLE, raising=False)
    assert main(["query", str(ADDRESS), "*IDN?"]) == 0
    assert capsys.readouterr().out == "HP8560E,002,H03\n"
    assert instrument.heard == [b"*IDN?"]
    assert instrument.clears == 0
    assert bus.released == [bus.adapter]
    silent.add(b"ID?;")
    assert main(["query", "--timeout", "0.05", str(ADDRESS), "ID?;"]) == 1
    assert "GPIB0 address 11: 'ID?;' not answered in 0.05 s" in capsys.readouterr().err
    assert main(["query", "--timeout", "0.05", "5", "ID?;"]) == 1
    assert "GPIB0 address 5: 'ID?;' not taken in 0.05 s" in capsys.readouterr().err
    assert main(["query", "31", "*IDN?"]) == 1
    assert "primary address 31" in capsys.readouterr().err
    assert main(["query", "--board", "1", str(ADDRESS), "*IDN?"]) == 1
    assert "no adapter is GPIB1.  Found: GPIB0: 82357A" in capsys.readouterr().err
    # A second adapter, with an earlier serial number, is board 0.
    other = bus.add(MODEL_B, serial="MY1", ready=False)
    other.instruments[ADDRESS] = identified("KEITHLEY,2015", silent)
    assert main(["query", str(ADDRESS), "*IDN?"]) == 0
    assert capsys.readouterr().out == "KEITHLEY,2015\n"
    assert main(["query", "--board", "1", str(ADDRESS), "*IDN?"]) == 0
    assert capsys.readouterr().out == "HP8560E,002,H03\n"
    monkeypatch.setenv(BOARDS_VARIABLE, "GPIB5=MY2")
    assert main(["query", "--board", "5", str(ADDRESS), "*IDN?"]) == 0
    assert capsys.readouterr().out == "HP8560E,002,H03\n"
    # By serial number, whatever the variable assigns.
    assert main(["query", "--serial", "MY1", str(ADDRESS), "*IDN?"]) == 0
    assert capsys.readouterr().out == "KEITHLEY,2015\n"
    assert main(["query", "--serial", "MY2", "--timeout", "0.05", "5", "X"]) == 1
    assert "serial MY2 address 5: 'X' not taken" in capsys.readouterr().err
    assert main(["query", "--serial", "MY9", str(ADDRESS), "*IDN?"]) == 1
    assert "no adapter is GPIB0 (serial number MY9)" in capsys.readouterr().err
    assert main(["query", "--serial", PLACEHOLDER_SERIAL, "22", "*IDN?"]) == 1
    assert "is not an adapter's own serial number" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        main(["query", "--serial", "MY1", "--board", "1", "22", "*IDN?"])
    assert "not allowed with argument" in capsys.readouterr().err
    monkeypatch.setenv(BOARDS_VARIABLE, "MY2")
    assert main(["query", str(ADDRESS), "*IDN?"]) == 1
    assert "'MY2' is not a board assignment" in capsys.readouterr().err


def test_main_scan(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bus = FakeBus(MODEL_A, serial="MY2")
    # At the lowest and highest addresses, the highest older than *IDN?,
    # and one requesting service.
    first = bus.instruments[0] = identified("KEITHLEY,2015", set())
    last = bus.instruments[MAX_ADDRESS] = FakeInstrument()
    requesting = bus.instruments[ADDRESS] = identified("HP8560E,002,H03", set())
    requesting.status_byte = REQUESTING_SERVICE | 0x01
    # At the adapter's own address: never polled.
    own = bus.instruments[DEFAULT_ADDRESS] = identified("OWN", set())
    monkeypatch.setattr(highlevel, "LibusbBus", lambda: bus)
    monkeypatch.setattr(VisaLibraryBase, "_registry", WeakValueDictionary())
    monkeypatch.setattr(cli, "_IDENTIFY_TIMEOUT_S", 0.01)
    monkeypatch.delenv(BOARDS_VARIABLE, raising=False)
    assert main(["scan", "--timeout", "0.01"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "GPIB0 address 0: status byte 0x00, KEITHLEY,2015",
        f"GPIB0 address {ADDRESS}: status byte 0x41, HP8560E,002,H03",
        (
            f"GPIB0 address {MAX_ADDRESS}: status byte 0x00,"
            " '*IDN?' not answered in 0.01 s"
        ),
    ]
    assert first.heard == last.heard == requesting.heard == [b"*IDN?"]
    assert own.heard == []
    # The poll ended the request for service.
    assert requesting.status_byte == 0x01
    assert bus.released == [bus.adapter]
    assert main(["scan", "--no-identify", "--timeout", "0.01"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "GPIB0 address 0: status byte 0x00",
        f"GPIB0 address {ADDRESS}: status byte 0x01",
        f"GPIB0 address {MAX_ADDRESS}: status byte 0x00",
    ]
    assert first.heard == [b"*IDN?"]
    assert main(["scan", "--serial", "MY2", "--no-identify", "--timeout", "0.01"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == (
        "serial MY2 address 0: status byte 0x00"
    )
    bus.instruments.clear()
    assert main(["scan", "--timeout", "0.01"]) == 1
    printed = capsys.readouterr()
    assert (printed.out, printed.err) == (
        "",
        "GPIB0: no address answered a serial poll in 0.01 s\n",
    )
    assert main(["scan", "--board", "1"]) == 1
    assert "no adapter is GPIB1" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("number", "printed"),
    [
        (
            errno.EACCES,
            f"USB: [Errno {errno.EACCES}] denied (README.md has the udev rule)\n",
        ),
        (
            errno.EBUSY,
            f"USB: [Errno {errno.EBUSY}] busy (another process has the adapter)\n",
        ),
        (errno.EIO, f"USB: [Errno {errno.EIO}] failed\n"),
    ],
)
def test_main_usb_error_hint(
    number: int,
    printed: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bus = FakeBus(MODEL_A, serial="MY2")
    # What claiming the adapter says, as the USB error's text.
    text = {errno.EACCES: "denied", errno.EBUSY: "busy", errno.EIO: "failed"}

    def refuse(device: object) -> None:
        raise usb.core.USBError(text[number], errno=number)

    monkeypatch.setattr(bus, "claim", refuse)
    monkeypatch.setattr(highlevel, "LibusbBus", lambda: bus)
    monkeypatch.setattr(VisaLibraryBase, "_registry", WeakValueDictionary())
    monkeypatch.delenv(BOARDS_VARIABLE, raising=False)
    assert main(["query", str(ADDRESS), "*IDN?"]) == 1
    assert capsys.readouterr().err.endswith(printed)


def test_python_m_runs_the_command(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.argv", ["pyvisa_agilent82357", "--help"])
    with pytest.raises(SystemExit) as exit_:
        runpy.run_module("pyvisa_agilent82357", run_name="__main__")
    assert exit_.value.code == 0
    printed = capsys.readouterr().out
    assert printed.startswith("usage: agilent_82357 ")
    assert "load-firmware" in printed


def test_backend_is_the_name_pyvisa_finds_the_package_by() -> None:
    assert get_wrapper_class(BACKEND.removeprefix("@")) is WRAPPER_CLASS
