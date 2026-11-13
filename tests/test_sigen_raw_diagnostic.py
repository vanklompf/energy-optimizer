"""Tests for the operator-run read-only Sigen Modbus diagnostic."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "tools" / "sigen_raw_diagnostic.py"


def _load_module():
    assert SCRIPT.is_file(), "read-only diagnostic script has not been restored"
    spec = importlib.util.spec_from_file_location("sigen_raw_diagnostic", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _Socket:
    def __init__(self, response: bytes) -> None:
        self.response = response
        self.sent: list[bytes] = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def recv(self, count: int) -> bytes:
        chunk, self.response = self.response[:count], self.response[count:]
        return chunk


def test_read_holding_uses_function_03_and_decodes_u32(monkeypatch: pytest.MonkeyPatch) -> None:
    """The diagnostic must issue exactly one read-only function-03 request."""
    module = _load_module()
    # Transaction=9, protocol=0, length=7, unit=247, function=03, byte-count=4,
    # followed by U32 8800 as two big-endian words.
    socket = _Socket(bytes.fromhex("000900000007f7030400002260"))
    monkeypatch.setattr(module.socket, "create_connection", lambda *_args, **_kw: socket)

    assert module.read_holding("192.0.2.10", 502, 247, 40032, 2) == [0, 8800]
    assert socket.sent == [bytes.fromhex("000900000006f7039c600002")]


def test_decode_report_includes_backup_reserve_in_narrow_control_surface() -> None:
    """The supported diagnostic surface is intentionally narrow and read-only."""
    module = _load_module()
    assert [(r.name, r.address, r.count, r.scale) for r in module.REGISTERS] == [
        ("remote_ems_enable", 40029, 1, 1),
        ("remote_ems_mode", 40031, 1, 1),
        ("max_charge_kw", 40032, 2, 1000),
        ("max_discharge_kw", 40034, 2, 1000),
        ("backup_soc_pct", 40046, 1, 10),
        ("charge_cutoff_pct", 40047, 1, 10),
        ("discharge_cutoff_pct", 40048, 1, 10),
    ]
    report = module.decode_registers(
        {
            40029: [0],
            40031: [1],
            40032: [0, 8800],
            40034: [0, 9600],
            40046: [100],
            40047: [1000],
            40048: [0],
        }
    )
    assert report == {
        "remote_ems_enable": {"address": 40029, "raw": 0, "value": 0.0, "words": [0]},
        "remote_ems_mode": {"address": 40031, "raw": 1, "value": 1.0, "words": [1]},
        "max_charge_kw": {"address": 40032, "raw": 8800, "value": 8.8, "words": [0, 8800]},
        "max_discharge_kw": {"address": 40034, "raw": 9600, "value": 9.6, "words": [0, 9600]},
        "backup_soc_pct": {"address": 40046, "raw": 100, "value": 10.0, "words": [100]},
        "charge_cutoff_pct": {"address": 40047, "raw": 1000, "value": 100.0, "words": [1000]},
        "discharge_cutoff_pct": {"address": 40048, "raw": 0, "value": 0.0, "words": [0]},
    }


def test_telemetry_uses_function_04_and_signed_power(monkeypatch):
    module = _load_module()
    socket = _Socket(bytes.fromhex("000900000007f70404fffffc18"))
    monkeypatch.setattr(module.socket, "create_connection", lambda *_args, **_kw: socket)
    words = module.read_input("192.0.2.10", 502, 247, 30037, 2)
    register = next(r for r in module.TELEMETRY_REGISTERS if r.name == "battery_power_kw")
    value = module.decode_registers({30037: words}, (register,))[register.name]
    assert value["value"] == -1.0
    assert socket.sent == [bytes.fromhex("000900000006f70475550002")]
    assert {r.address for r in module.TELEMETRY_REGISTERS} == {
        30003, 30004, 30005, 30009, 30014, 30035, 30037, 30047, 30049, 30083, 30085, 30086,
    }


def test_partial_read_failure_preserves_other_values_and_times(monkeypatch):
    module = _load_module()

    def read(_host, _port, _unit, address, count):
        if address == 40046:
            raise TimeoutError("private endpoint detail")
        return [0] * count

    monkeypatch.setattr(module, "read_holding", read)
    values = module.collect_registers("192.0.2.10", 502, 247)
    assert values["backup_soc_pct"]["error"] == "TimeoutError"
    assert "private" not in str(values)
    assert values["charge_cutoff_pct"]["value"] == 0
    assert all(value["read_started_at"] <= value["read_completed_at"] for value in values.values())


def test_reader_refuses_write_functions_before_connecting(monkeypatch):
    module = _load_module()

    def connect(*args, **kwargs):
        pytest.fail("a write function must never reach the network")

    monkeypatch.setattr(module.socket, "create_connection", connect)
    with pytest.raises(ValueError, match="only read"):
        module._read_registers("192.0.2.10", 502, 247, 40029, 1, function=6)


@pytest.mark.parametrize("telemetry", [True, False])
def test_cli_telemetry_is_opt_in_and_reports_non_atomic_reads(monkeypatch, capsys, telemetry):
    module = _load_module()
    calls = []

    def collect(host, port, unit, *, telemetry=False):
        calls.append(telemetry)
        return {}

    monkeypatch.setattr(module, "collect_registers", collect)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--host", "192.0.2.10",
                                     *(["--telemetry"] if telemetry else [])])
    assert module.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert calls == ([False, True] if telemetry else [False])
    assert report["snapshot_atomic"] is False
    assert ("raw_function_04" in report) is telemetry
    assert report["modbus"]["functions"] == (["0x03", "0x04"] if telemetry else ["0x03"])
