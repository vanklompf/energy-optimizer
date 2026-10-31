"""Deterministic user-facing explanations for mode-level plans."""

from __future__ import annotations

from dataclasses import dataclass

from .mode_optimiser import Mode, ModeStepResult

EPS = 1e-3


@dataclass(slots=True)
class Decision:
    action: str
    power_kw: float
    target_soc_pct: float
    reason: str
    reason_codes: tuple[str, ...] = ()


def classify_next_action(
    steps: list[ModeStepResult],
    *,
    buy_price: float | None = None,
    sell_price: float | None = None,
    future_max_buy: float | None = None,
    future_max_sell: float | None = None,
) -> Decision:
    if not steps:
        return Decision("idle", 0.0, 0.0, "No plan available", ())

    step = steps[0]
    dt_hours = step.dt_hours or 0.25
    if step.mode is Mode.GRID_CHARGE:
        action = "grid_charge"
        energy = step.commanded_battery_kwh
        detail = f" at {buy_price:.2f} PLN/kWh" if buy_price is not None else ""
        later = (
            f"; expected later use above {future_max_buy:.2f}"
            if future_max_buy is not None
            else ""
        )
        reason = f"Grid-charge{detail}: cheap now vs later{later}"
    elif step.mode is Mode.PV_EXPORT:
        action = "pv_export"
        energy = 0.0
        reason = (
            "Export actual PV surplus in native self-consumption: temporarily cap charging "
            "at entry SoC; no forced battery discharge or fixed export-power target"
        )
    elif step.mode is Mode.EXPORT:
        action = "export"
        energy = step.commanded_battery_kwh
        detail = f" at {sell_price:.2f} PLN/kWh" if sell_price is not None else ""
        reason = f"Export from battery{detail}: sell value exceeds hold value plus losses"
    elif step.battery_charge_kwh > EPS:
        action = "charge"
        energy = step.battery_charge_kwh
        reason = "Native maximum self-consumption: forecast PV surplus charges the battery"
    elif step.battery_discharge_kwh > EPS:
        action = "discharge"
        energy = step.battery_discharge_kwh
        reason = "Native maximum self-consumption: battery serves forecast site demand"
    else:
        action = "idle"
        energy = 0.0
        reason = "Native maximum self-consumption: no exceptional battery action"
        if (
            future_max_sell is not None
            and sell_price is not None
            and future_max_sell > sell_price
        ):
            reason = "Native maximum self-consumption; higher export value is expected later"
    return Decision(
        action=action,
        power_kw=round(energy / dt_hours, 3),
        target_soc_pct=round(step.soc_pct_end, 1),
        reason=reason,
        reason_codes=step.reason_codes,
    )
