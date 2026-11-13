#!/usr/bin/env python3
"""Read-only Sigen Modbus/TCP diagnostic.

This tool sends read-only Modbus requests only; it has no write implementation.
The default function-03 surface includes mode, power limits, Backup SoC and cutoffs.
--telemetry adds function-04 plant power/SoC/available-limit reads. Each read has
its own acquisition times; the report is not an atomic device snapshot.

Optionally pass --ha-url and provide HA_TOKEN in the environment to record the
state/absence of HA control and (with --telemetry) power entities alongside raw
Modbus results.  HTTP calls are GET-only.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import socket
import struct
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Register:
    """One explicitly approved holding-register diagnostic read."""

    name: str
    address: int
    count: int
    scale: int
    signed: bool = False


REGISTERS = (
    Register("remote_ems_enable", 40029, 1, 1),
    Register("remote_ems_mode", 40031, 1, 1),
    Register("max_charge_kw", 40032, 2, 1000),
    Register("max_discharge_kw", 40034, 2, 1000),
    Register("backup_soc_pct", 40046, 1, 10),
    Register("charge_cutoff_pct", 40047, 1, 10),
    Register("discharge_cutoff_pct", 40048, 1, 10),
)

# Sigenergy plant running-info space uses function 04, not function 03.
# Source: Sigenergy Modbus protocol V2.7 / integration register definitions:
# https://github.com/TypQxQ/Sigenergy-Local-Modbus/blob/main/custom_components/sigen/modbusregisterdefinitions.py
TELEMETRY_REGISTERS = (
    Register("ems_work_mode", 30003, 1, 1),
    Register("grid_sensor_status", 30004, 1, 1),
    Register("grid_power_kw", 30005, 2, 1000, signed=True),  # +import, -export
    Register("on_off_grid_status", 30009, 1, 1),
    Register("soc_pct", 30014, 1, 10),
    Register("pv_power_kw", 30035, 2, 1000, signed=True),
    Register("battery_power_kw", 30037, 2, 1000, signed=True),  # +charge, -discharge
    Register("available_charge_kw", 30047, 2, 1000),
    Register("available_discharge_kw", 30049, 2, 1000),
    Register("rated_capacity_kwh", 30083, 2, 100),
    Register("reported_charge_cutoff_pct", 30085, 1, 10),
    Register("reported_discharge_cutoff_pct", 30086, 1, 10),
)

HA_CONTROL_ENTITIES = (
    "switch.sigen_plant_remote_ems_controlled_by_home_assistant",
    "select.sigen_plant_remote_ems_control_mode",
    "number.sigen_plant_ess_max_charging_limit",
    "number.sigen_plant_ess_max_discharging_limit",
    "number.sigen_plant_ess_backup_state_of_charge",
    "number.sigen_plant_ess_charge_cut_off_state_of_charge",
    "number.sigen_plant_ess_discharge_cut_off_state_of_charge",
)

HA_TELEMETRY_ENTITIES = (
    "sensor.sigen_plant_battery_state_of_charge", "sensor.sigen_plant_battery_power",
    "sensor.sigen_plant_pv_power", "sensor.sigen_plant_consumed_power",
    "sensor.sigen_plant_grid_import_power", "sensor.sigen_plant_grid_export_power",
    "sensor.sigen_plant_ems_work_mode",
)


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    chunks: list[bytes] = []
    while count:
        chunk = sock.recv(count)
        if not chunk:
            raise RuntimeError("Modbus peer closed the connection before the complete response")
        chunks.append(chunk)
        count -= len(chunk)
    return b"".join(chunks)


def read_holding(host: str, port: int, unit: int, address: int, count: int) -> list[int]:
    """Perform one Modbus/TCP function-03 holding-register read, and nothing else."""
    return _read_registers(host, port, unit, address, count, function=0x03)


def read_input(host: str, port: int, unit: int, address: int, count: int) -> list[int]:
    """Perform one read-only function-04 plant telemetry request."""
    return _read_registers(host, port, unit, address, count, function=0x04)


def _read_registers(
    host: str, port: int, unit: int, address: int, count: int, *, function: int,
) -> list[int]:
    if function not in (0x03, 0x04):
        raise ValueError("only read functions 03 and 04 are permitted")
    transaction_id = 9
    request = struct.pack(">HHHBBHH", transaction_id, 0, 6, unit, function, address, count)
    with socket.create_connection((host, port), timeout=8) as sock:
        sock.sendall(request)
        header = _recv_exact(sock, 7)
        returned_tid, protocol_id, length, returned_unit = struct.unpack(">HHHB", header)
        if not 2 <= length <= 254:
            raise RuntimeError("invalid Modbus/TCP response length")
        pdu = _recv_exact(sock, length - 1)

    if (returned_tid, protocol_id, returned_unit) != (transaction_id, 0, unit):
        raise RuntimeError("unexpected Modbus/TCP response header")
    if not pdu:
        raise RuntimeError("empty Modbus PDU")
    if pdu[0] & 0x80:
        code = pdu[1] if len(pdu) > 1 else None
        raise RuntimeError(f"Modbus exception response {code} for register {address}")
    if (len(pdu) != 2 + count * 2 or pdu[0] != function or pdu[1] != count * 2):
        raise RuntimeError(f"unexpected read payload for register {address}")
    return list(struct.unpack(">" + "H" * count, pdu[2:]))


def decode_registers(
    raw: dict[int, list[int]], registers: tuple[Register, ...] = REGISTERS,
) -> dict[str, dict[str, Any]]:
    """Decode approved raw register words without inferring actuator state."""
    result: dict[str, dict[str, Any]] = {}
    for register in registers:
        words = raw[register.address]
        integer = words[0] if register.count == 1 else (words[0] << 16) | words[1]
        if register.signed and integer & (1 << (register.count * 16 - 1)):
            integer -= 1 << (register.count * 16)
        result[register.name] = {
            "address": register.address,
            "raw": integer,
            "value": integer / register.scale,
            "words": words,
        }
    return result


def collect_registers(
    host: str, port: int, unit: int, *, telemetry: bool = False,
) -> dict[str, dict[str, Any]]:
    """One bounded pass; unavailable registers do not discard other evidence."""
    result = {}
    registers = TELEMETRY_REGISTERS if telemetry else REGISTERS
    read = read_input if telemetry else read_holding
    for register in registers:
        started = dt.datetime.now(dt.UTC).isoformat()
        try:
            raw = read(host, port, unit, register.address, register.count)
            value = decode_registers({register.address: raw}, (register,))[register.name]
        except (OSError, RuntimeError, ValueError) as exc:
            # Exception text may contain endpoint details; retain only its type.
            value = {"address": register.address, "error": type(exc).__name__}
        result[register.name] = {
            **value, "read_started_at": started,
            "read_completed_at": dt.datetime.now(dt.UTC).isoformat(),
        }
    return result


def read_ha_entities(
    ha_url: str, token: str, *, telemetry: bool = False,
) -> dict[str, dict[str, Any]]:
    """GET HA state only; missing entities are expected when controls are disabled."""
    base = ha_url.rstrip("/") + "/api/states/"
    headers = {"Authorization": f"Bearer {token}"}
    results: dict[str, dict[str, Any]] = {}
    for entity_id in (*HA_CONTROL_ENTITIES, *(HA_TELEMETRY_ENTITIES if telemetry else ())):
        started = dt.datetime.now(dt.UTC).isoformat()
        request = urllib.request.Request(base + entity_id, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                payload = json.load(response)
            results[entity_id] = {
                "state": payload["state"],
                "last_updated": payload["last_updated"],
                "last_reported": payload.get("last_reported"),
            }
        except urllib.error.HTTPError as error:
            if error.code == 404:
                results[entity_id] = {"state": "absent_or_disabled", "http_status": 404}
            else:
                results[entity_id] = {"state": "http_error", "http_status": error.code}
        except (OSError, ValueError, KeyError) as error:
            results[entity_id] = {"state": "read_error", "error": type(error).__name__}
        results[entity_id].update(
            read_started_at=started, read_completed_at=dt.datetime.now(dt.UTC).isoformat(),
        )
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True, help="Sigen Modbus/TCP host")
    parser.add_argument("--port", type=int, default=502)
    parser.add_argument("--unit", type=int, default=247)
    parser.add_argument("--telemetry", action="store_true",
                        help="also read independent plant telemetry with function 04")
    parser.add_argument("--ha-url", help="optional HA base URL; requires HA_TOKEN")
    args = parser.parse_args()

    token = os.environ.get("HA_TOKEN")
    if args.ha_url and not token:
        parser.error("HA_TOKEN must be set when --ha-url is used")
    report: dict[str, Any] = {
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "modbus": {"host": args.host, "port": args.port, "unit": args.unit,
                   "functions": ["0x03", "0x04"] if args.telemetry else ["0x03"]},
        "raw_function_03": collect_registers(args.host, args.port, args.unit),
        "snapshot_atomic": False,
        "ha_timestamp_warning": "REST may cache unchanged last_reported; not source liveness",
    }
    if args.telemetry:
        report["raw_function_04"] = collect_registers(
            args.host, args.port, args.unit, telemetry=True,
        )
    if args.ha_url:
        assert token is not None
        report["ha_control_entities"] = read_ha_entities(
            args.ha_url, token, telemetry=args.telemetry,
        )
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
