"""Fail-closed P0..P3 scaling policy, 4-axis safety floors, hysteresis, backoff, and unknown-ticket lock."""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from basalt_flex_governor.client import HttpResponse
from basalt_flex_governor.config import GovernorConfig
from basalt_flex_governor.sensors import HostSample

_MIB = 1 << 20
_UNIT = 2 << 20
_LOADER_BOUND = 256 * _MIB + 128 * 1024
_MARGIN = 64 * _MIB

# v0.1 sealed widths: 256 MiB is intentionally excluded in v0.1.
_V01_ALLOWED_PLAIN_WIDTHS = frozenset({64, 128})
_V01_ALLOWED_SPEC_WIDTHS = frozenset({64})


def reserve_mib(delta_mib: int) -> int:
    """Match basalt-flex serve/engine/ram_grow.py reserve_mib (64->386, 128->452, 256->584)."""
    if isinstance(delta_mib, bool) or not isinstance(delta_mib, int) or delta_mib <= 0:
        raise ValueError(f"delta_mib must be a positive int, got {delta_mib!r}")
    alloc = (delta_mib * _MIB + _UNIT - 1) // _UNIT * _UNIT
    raw = alloc + (alloc + 35) // 36 + _LOADER_BOUND + _MARGIN
    return (raw + _MIB - 1) // _MIB


def _opt_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _opt_nonneg_int(value: Any) -> int | None:
    v = _opt_int(value)
    if v is None or v < 0:
        return None
    return v


def _opt_pos_int(value: Any) -> int | None:
    v = _opt_int(value)
    if v is None or v <= 0:
        return None
    return v


def _get_in_flight(status: dict[str, Any]) -> int | None:
    activity = status.get("activity")
    if not isinstance(activity, dict):
        return None
    return _opt_nonneg_int(activity.get("in_flight"))


def check_mid_grow_floors(
    *,
    host: HostSample,
    dxgi_known: int | None,
    dxgi_allowance_mib: int | None,
    delta_mib: int,
    extra_margin_mib: int,
) -> tuple[bool, str | None, dict[str, float]]:
    """Verify the engine's 4-axis safety floor plus governor extra safety margins."""
    assert host.ram_free_mib is not None
    assert host.commit_free_mib is not None
    assert host.commit_limit_mib is not None
    assert host.vram_free_mib is not None

    res = reserve_mib(delta_mib)
    ram_req = 6144.0 + res + extra_margin_mib
    commit_guard = max(host.commit_limit_mib / 25.0, 1536.0)
    commit_req = commit_guard + 4096.0 + res + extra_margin_mib
    vram_req = 1024.0 + 256.0
    dxgi_req = float(delta_mib + 256 + 256)

    thresholds = {
        "reserve_mib": float(res),
        "ram_req_mib": round(ram_req, 1),
        "commit_req_mib": round(commit_req, 1),
        "vram_req_mib": round(vram_req, 1),
        "dxgi_req_mib": round(dxgi_req, 1),
    }

    if host.ram_free_mib < ram_req:
        return False, "floor_ram", thresholds
    if host.commit_free_mib < commit_req:
        return False, "floor_commit", thresholds
    if host.vram_free_mib < vram_req:
        return False, "floor_vram", thresholds
    if dxgi_known != 1 or dxgi_allowance_mib is None or dxgi_allowance_mib < dxgi_req:
        return False, "floor_dxgi", thresholds
    return True, None, thresholds


@dataclass(frozen=True)
class Action:
    """Single decision produced per governor control tick."""

    kind: str  # noop | ram_mid_shrink | ram_idle_shrink | vram_evict | vram_regrow | ram_idle_grow | ram_mid_grow
    priority: str  # P0 | P1 | P2 | P3 | HOLD
    payload: dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)


class PolicyEngine:
    """Stateful, deterministic P0..P3 control policy."""

    def __init__(self, config: GovernorConfig) -> None:
        self.config = config
        self.last_engine_id: str | None = None

        # P0 shrink state
        self.shrink_pressure_ticks: int = 0
        self.shrink_cooldown_until: float = 0.0

        # OS working-set trim detector
        self.prev_ram_free_mib: float | None = None
        self.trim_settle_until: float = 0.0

        # P1 VRAM guard state
        self.vram_low_ticks: int = 0
        self.vram_high_since: float | None = None
        self.current_vram_reserve_mib: int = config.base_vram_reserve_mib

        # P2 idle grow state
        self.last_idle_grow_at: float = -math.inf

        # P3 mid-decode grow state
        self.last_mid_grow_at: float = -math.inf
        self.io_history: deque[tuple[float, int]] = deque()
        self.mid_grow_backoff_level: int = 0
        self.mid_grow_backoff_until: float = 0.0
        self.mid_grow_unsupported_engine_id: str | None = None
        self.unknown_lock: dict[str, Any] | None = None
        self.wide_applied_streak: int = 0
        self.last_mid_grow_refused_at: float = -math.inf
        self.last_grow_ticket: dict[str, Any] | None = None

    def _on_engine_change(self, new_engine_id: str) -> None:
        self.last_engine_id = new_engine_id
        self.unknown_lock = None
        self.mid_grow_backoff_level = 0
        self.mid_grow_backoff_until = 0.0
        self.wide_applied_streak = 0
        self.vram_low_ticks = 0
        self.vram_high_since = None
        self.current_vram_reserve_mib = self.config.base_vram_reserve_mib
        self.shrink_pressure_ticks = 0

    def _prune_io_history(self, now: float) -> int:
        while self.io_history and (now - self.io_history[0][0]) > 60.0:
            self.io_history.popleft()
        return sum(delta for _, delta in self.io_history)

    def _maybe_clear_unknown_lock(self, now: float, ram: dict[str, Any], engine_id: str) -> None:
        if self.unknown_lock is None:
            return
        if self.unknown_lock.get("engine_id") != engine_id:
            self.unknown_lock = None
            return
        grow_reserved = _opt_nonneg_int(ram.get("grow_reserved_mib"))
        if grow_reserved != 0:
            return
        last_grow = ram.get("last_grow")
        if not isinstance(last_grow, dict):
            return
        terminal = last_grow.get("status")
        if terminal not in ("applied", "refused", "stale"):
            return
        if (
            last_grow.get("engine_id") == self.unknown_lock.get("engine_id")
            and last_grow.get("request_epoch") == self.unknown_lock.get("request_epoch")
            and last_grow.get("slot_epoch") == self.unknown_lock.get("slot_epoch")
            and last_grow.get("delta_mib") == self.unknown_lock.get("delta_mib")
        ):
            if terminal == "applied":
                delta = int(self.unknown_lock["delta_mib"])
                self.io_history.append((now, delta))
                self.last_mid_grow_at = now
                self.mid_grow_backoff_level = 0
                self.mid_grow_backoff_until = 0.0
            else:
                self.last_mid_grow_refused_at = now
                self.wide_applied_streak = 0
            self.unknown_lock = None

    def evaluate(
        self,
        now: float,
        host: HostSample,
        status: dict[str, Any],
        *,
        auth_enabled: bool,
        is_loopback: bool,
    ) -> Action:
        """Evaluate one tick strictly in priority order: P0 -> P1 -> P2 -> P3."""
        if not isinstance(status, dict):
            return Action("noop", "HOLD", reason="invalid_status_payload")
        if (
            not status.get("loaded")
            or status.get("loading")
            or status.get("asleep")
            or status.get("external_sleep")
        ):
            return Action("noop", "HOLD", reason="engine_not_ready")

        ram = status.get("ram")
        if not isinstance(ram, dict):
            return Action("noop", "HOLD", reason="missing_ram_status")
        engine_id = ram.get("engine_id")
        if not isinstance(engine_id, str) or not engine_id:
            return Action("noop", "HOLD", reason="missing_engine_id")

        if self.last_engine_id != engine_id:
            self._on_engine_change(engine_id)

        self._maybe_clear_unknown_lock(now, ram, engine_id)

        vram_info = status.get("vram") if isinstance(status.get("vram"), dict) else {}
        in_flight = _get_in_flight(status)
        if in_flight is None:
            return Action("noop", "HOLD", reason="missing_activity_in_flight")

        # Validate host RAM/commit sensors (fail-closed)
        ok_ram, ram_err = host.validate(now, self.config.fresh_ms, require_vram=False)
        if not ok_ram:
            return Action("noop", "HOLD", reason=f"host_sensor_invalid:{ram_err}")

        assert host.ram_free_mib is not None
        assert host.commit_free_mib is not None
        assert host.commit_limit_mib is not None

        # Detect sudden Windows working-set trim spikes (blocks grow only, never P0 shrink)
        if (
            self.prev_ram_free_mib is not None
            and (host.ram_free_mib - self.prev_ram_free_mib) >= self.config.trim_spike_mib
        ):
            self.trim_settle_until = max(self.trim_settle_until, now + self.config.trim_settle_s)
        self.prev_ram_free_mib = host.ram_free_mib

        # ------------------------------------------------------------------ P0: Emergency RAM / Commit Shrink
        ram_dynamic = _opt_nonneg_int(ram.get("ram_dynamic_mib")) or 0
        ram_resident = _opt_nonneg_int(ram.get("ram_resident_mib")) or 0
        ram_fixed = _opt_nonneg_int(ram.get("ram_fixed_mib")) or 0

        ram_pressure = host.ram_free_mib < self.config.ram_shrink_trigger_mib
        commit_pressure = host.commit_free_mib < self.config.commit_shrink_trigger_mib

        if ram_dynamic > 0 and (ram_pressure or commit_pressure):
            self.shrink_pressure_ticks += 1
        else:
            self.shrink_pressure_ticks = 0

        if self.shrink_pressure_ticks >= self.config.shrink_consecutive_ticks:
            if not ram.get("elastic"):
                return Action("noop", "HOLD", reason="p0_ram_not_elastic")
            ram_deficit = max(0.0, self.config.ram_shrink_trigger_mib - host.ram_free_mib)
            commit_deficit = max(0.0, self.config.commit_shrink_trigger_mib - host.commit_free_mib)
            shrink_delta = int(math.ceil(max(ram_deficit, commit_deficit) + self.config.shrink_recovery_margin_mib))
            target = max(ram_fixed, ram_resident - shrink_delta)
            if target < ram_resident:
                details = {
                    "ram_free_mib": round(host.ram_free_mib, 1),
                    "commit_free_mib": round(host.commit_free_mib, 1),
                    "ram_resident_mib": ram_resident,
                    "ram_fixed_mib": ram_fixed,
                    "shrink_delta_mib": shrink_delta,
                    "in_flight": in_flight,
                }
                if in_flight > 0:
                    if not ram.get("mid_decode"):
                        return Action("noop", "HOLD", reason="p0_mid_decode_unsupported", details=details)
                    return Action(
                        kind="ram_mid_shrink",
                        priority="P0",
                        payload={
                            "resident_budget_mib": target,
                            "mid_decode": True,
                            "step_mib": self.config.shrink_step_mib,
                            "engine_id": engine_id,
                        },
                        reason="emergency_memory_pressure_mid_decode",
                        details=details,
                    )
                return Action(
                    kind="ram_idle_shrink",
                    priority="P0",
                    payload={
                        "resident_budget_mib": target,
                        "if_idle": True,
                        "engine_id": engine_id,
                    },
                    reason="emergency_memory_pressure_idle",
                    details=details,
                )

        # ------------------------------------------------------------------ P1: Opt-in VRAM Guard
        vram_regrow_pending = False
        if self.config.enable_vram_guard:
            vram_regrow_pending = (
                self.current_vram_reserve_mib > self.config.base_vram_reserve_mib
                or vram_info.get("pending") is not None
            )
            if (
                vram_info.get("elastic")
                and vram_info.get("pending") is None
                and not status.get("expert_switching")
            ):
                vram_ok, _ = host.validate(now, self.config.fresh_ms, require_vram=True)
                if vram_ok and host.vram_free_mib is not None:
                    evict_mode = "auto" if vram_info.get("evict") else None
                    evict_margin = self.config.vram_evict_margin_mib if vram_info.get("evict") else None
                    if host.vram_free_mib < self.config.vram_low_water_mib:
                        self.vram_low_ticks += 1
                        self.vram_high_since = None
                        if (
                            self.vram_low_ticks >= self.config.vram_low_consecutive_ticks
                            and self.current_vram_reserve_mib < self.config.vram_max_reserve_mib
                        ):
                            next_reserve = min(
                                self.config.vram_max_reserve_mib,
                                self.current_vram_reserve_mib + self.config.vram_step_mib,
                            )
                            payload: dict[str, Any] = {
                                "reserve_mib": next_reserve,
                                "engine_id": engine_id,
                            }
                            if evict_mode is not None:
                                payload["evict"] = evict_mode
                                payload["margin_mib"] = evict_margin
                            return Action(
                                kind="vram_evict",
                                priority="P1",
                                payload=payload,
                                reason="vram_pressure_evict",
                                details={
                                    "vram_free_mib": round(host.vram_free_mib, 1),
                                    "prev_reserve_mib": self.current_vram_reserve_mib,
                                    "next_reserve_mib": next_reserve,
                                },
                            )
                    elif host.vram_free_mib >= self.config.vram_low_water_mib + self.config.vram_regrow_margin_mib:
                        self.vram_low_ticks = 0
                        if self.current_vram_reserve_mib > self.config.base_vram_reserve_mib:
                            if self.vram_high_since is None:
                                self.vram_high_since = now
                            elif (now - self.vram_high_since) >= self.config.vram_regrow_hold_s:
                                next_reserve = max(
                                    self.config.base_vram_reserve_mib,
                                    self.current_vram_reserve_mib - self.config.vram_step_mib,
                                )
                                payload = {
                                    "reserve_mib": next_reserve,
                                    "engine_id": engine_id,
                                }
                                if evict_mode is not None:
                                    payload["evict"] = evict_mode
                                    payload["margin_mib"] = evict_margin
                                return Action(
                                    kind="vram_regrow",
                                    priority="P1",
                                    payload=payload,
                                    reason="vram_headroom_regrow",
                                    details={
                                        "vram_free_mib": round(host.vram_free_mib, 1),
                                        "prev_reserve_mib": self.current_vram_reserve_mib,
                                        "next_reserve_mib": next_reserve,
                                    },
                                )
                    else:
                        self.vram_low_ticks = 0
                        self.vram_high_since = None

        # ------------------------------------------------------------------ Shared Grow Gates (P2 & P3)
        if now < self.shrink_cooldown_until:
            return Action("noop", "HOLD", reason="shrink_cooldown")
        if now < self.trim_settle_until:
            return Action("noop", "HOLD", reason="os_trim_settling")
        if self.unknown_lock is not None:
            return Action("noop", "HOLD", reason="unknown_grow_lock")
        if vram_regrow_pending:
            return Action("noop", "HOLD", reason="vram_regrow_pending")
        if status.get("expert_switching"):
            return Action("noop", "HOLD", reason="expert_switching")
        if ram.get("pending") is not None:
            return Action("noop", "HOLD", reason="ram_pending")
        if vram_info.get("pending") is not None:
            return Action("noop", "HOLD", reason="vram_pending")
        if (_opt_nonneg_int(ram.get("ram_pending_free_mib")) or 0) != 0:
            return Action("noop", "HOLD", reason="ram_pending_free_nonzero")
        if (_opt_nonneg_int(ram.get("ram_stranded_mib")) or 0) != 0:
            return Action("noop", "HOLD", reason="ram_stranded_nonzero")
        if (_opt_nonneg_int(ram.get("ram_ssd_experts")) or 0) <= 0:
            return Action("noop", "HOLD", reason="no_ssd_experts")
        if ram_resident >= self.config.max_ram_budget_mib:
            return Action("noop", "HOLD", reason="at_max_ram_budget")

        dxgi_known = _opt_int(ram.get("dxgi_known"))
        dxgi_allowance = _opt_nonneg_int(ram.get("dxgi_allowance_mib"))

        # ------------------------------------------------------------------ P2: Idle RAM Grow
        if in_flight == 0:
            if not self.config.enable_idle_grow:
                return Action("noop", "HOLD", reason="idle_grow_disabled")
            if not ram.get("elastic"):
                return Action("noop", "HOLD", reason="ram_not_elastic")
            if (now - self.last_idle_grow_at) < self.config.idle_grow_interval_s:
                return Action("noop", "HOLD", reason="idle_grow_interval")
            step = min(self.config.idle_step_mib, self.config.max_ram_budget_mib - ram_resident)
            if step <= 0:
                return Action("noop", "HOLD", reason="at_max_ram_budget")
            if host.ram_free_mib < self.config.ram_idle_grow_floor_mib + step:
                return Action("noop", "HOLD", reason="idle_floor_ram")
            if host.commit_free_mib < self.config.commit_grow_floor_mib + step:
                return Action("noop", "HOLD", reason="idle_floor_commit")
            if dxgi_known != 1 or dxgi_allowance is None or dxgi_allowance < step + self.config.idle_dxgi_margin_mib:
                return Action("noop", "HOLD", reason="idle_floor_dxgi")
            target = min(self.config.max_ram_budget_mib, ram_resident + step)
            return Action(
                kind="ram_idle_grow",
                priority="P2",
                payload={
                    "resident_budget_mib": target,
                    "if_idle": True,
                    "engine_id": engine_id,
                },
                reason="idle_headroom_grow",
                details={
                    "step_mib": step,
                    "ram_free_mib": round(host.ram_free_mib, 1),
                    "commit_free_mib": round(host.commit_free_mib, 1),
                    "dxgi_allowance_mib": dxgi_allowance,
                },
            )

        # ------------------------------------------------------------------ P3: Mid-Decode RAM Grow (/v1/ram/grow)
        if in_flight != 1:
            return Action("noop", "HOLD", reason="multi_in_flight")
        if not self.config.enable_mid_grow:
            return Action("noop", "HOLD", reason="mid_grow_disabled")
        if not auth_enabled:
            return Action("noop", "HOLD", reason="auth_disabled")
        if not is_loopback:
            return Action("noop", "HOLD", reason="non_loopback")
        if self.mid_grow_unsupported_engine_id == engine_id:
            return Action("noop", "HOLD", reason="unsupported_for_engine")

        plain_cap = bool(ram.get("mid_decode_grow"))
        spec_cap = bool(ram.get("mid_decode_grow_spec"))
        if not (plain_cap or spec_cap):
            return Action("noop", "HOLD", reason="mid_grow_not_capable")

        request_epoch = _opt_pos_int(ram.get("request_epoch"))
        slot_epoch = _opt_pos_int(ram.get("slot_epoch"))
        if request_epoch is None or slot_epoch is None:
            return Action("noop", "HOLD", reason="missing_epoch")

        if (_opt_nonneg_int(ram.get("grow_reserved_mib")) or 0) != 0:
            return Action("noop", "HOLD", reason="grow_reserved_nonzero")
        if now < self.mid_grow_backoff_until:
            return Action("noop", "HOLD", reason="mid_grow_backoff")
        if (now - self.last_mid_grow_at) < self.config.min_grow_interval_s:
            return Action("noop", "HOLD", reason="min_grow_interval")

        # Require fresh, valid VRAM reading for P3 4-axis floor check
        vram_ok, vram_err = host.validate(now, self.config.fresh_ms, require_vram=True)
        if not vram_ok:
            return Action("noop", "HOLD", reason=f"vram_sensor_invalid:{vram_err}")

        raw_widths = ram.get("grow_widths_mib")
        engine_widths = {
            w for w in (raw_widths if isinstance(raw_widths, list) else []) if type(w) is int and w in (64, 128, 256)
        }
        # Fail-closed width intersection: DFlash2 spec=8 is strictly 64 MiB only.
        if spec_cap:
            allowed_widths = sorted(_V01_ALLOWED_SPEC_WIDTHS & engine_widths)
        else:
            allowed_widths = sorted(_V01_ALLOWED_PLAIN_WIDTHS & engine_widths)
        if not allowed_widths:
            return Action("noop", "HOLD", reason="no_common_grow_width")

        remaining_budget = self.config.max_ram_budget_mib - ram_resident
        used_io = self._prune_io_history(now)

        # Select candidate width (spec=8 strictly 64; spec=0 defaults to 64 with optional promoted 128)
        chosen_width: int | None = None
        if spec_cap:
            chosen_width = 64
        else:
            want_wide = False
            if self.config.mid_grow_width_mib == 128 and 128 in allowed_widths:
                want_wide = True
            elif (
                self.config.wide_width_mib == 128
                and 128 in allowed_widths
                and self.wide_applied_streak >= self.config.wide_min_streak
                and (now - self.last_mid_grow_refused_at) >= self.config.wide_refuse_window_s
            ):
                wide_ok, _, _ = check_mid_grow_floors(
                    host=host,
                    dxgi_known=dxgi_known,
                    dxgi_allowance_mib=dxgi_allowance,
                    delta_mib=128,
                    extra_margin_mib=self.config.mid_grow_extra_margin_mib + self.config.wide_extra_headroom_mib,
                )
                want_wide = wide_ok

            if want_wide and remaining_budget >= 128 and (used_io + 128) <= self.config.io_budget_mib_per_min:
                chosen_width = 128
            elif 64 in allowed_widths:
                chosen_width = 64
            elif 128 in allowed_widths:
                chosen_width = 128

        if chosen_width is None:
            return Action("noop", "HOLD", reason="no_common_grow_width")
        if chosen_width > remaining_budget:
            return Action("noop", "HOLD", reason="exceeds_max_ram_budget")
        if (used_io + chosen_width) > self.config.io_budget_mib_per_min:
            return Action("noop", "HOLD", reason="io_budget_exceeded")

        ok_floors, floor_reason, thresholds = check_mid_grow_floors(
            host=host,
            dxgi_known=dxgi_known,
            dxgi_allowance_mib=dxgi_allowance,
            delta_mib=chosen_width,
            extra_margin_mib=self.config.mid_grow_extra_margin_mib,
        )
        # If 128 failed base floor (e.g. mid_grow_width_mib=128), gracefully step down to 64 if allowed.
        if not ok_floors and chosen_width == 128 and not spec_cap and 64 in allowed_widths:
            if 64 <= remaining_budget and (used_io + 64) <= self.config.io_budget_mib_per_min:
                ok_64, reason_64, thresholds_64 = check_mid_grow_floors(
                    host=host,
                    dxgi_known=dxgi_known,
                    dxgi_allowance_mib=dxgi_allowance,
                    delta_mib=64,
                    extra_margin_mib=self.config.mid_grow_extra_margin_mib,
                )
                if ok_64:
                    chosen_width = 64
                    ok_floors = True
                    floor_reason = None
                    thresholds = thresholds_64
                else:
                    floor_reason = reason_64
                    thresholds = thresholds_64

        if not ok_floors:
            return Action("noop", "HOLD", reason=floor_reason or "floor_failed", details=thresholds)

        return Action(
            kind="ram_mid_grow",
            priority="P3",
            payload={
                "engine_id": engine_id,
                "request_epoch": request_epoch,
                "slot_epoch": slot_epoch,
                "delta_mib": chosen_width,
            },
            reason="mid_decode_headroom_grow",
            details={
                **thresholds,
                "spec_mode": spec_cap,
                "used_io_60s_mib": used_io,
            },
        )

    def on_action_result(self, now: float, action: Action, response: HttpResponse) -> dict[str, Any]:
        """Update policy state from the engine's HTTP response to a dispatched action."""
        data = response.data if isinstance(response.data, dict) else {}
        status_str = data.get("status")
        summary: dict[str, Any] = {
            "action": action.kind,
            "priority": action.priority,
            "http_status": response.status_code,
            "api_status": status_str,
            "error": response.error,
        }

        if action.kind in ("ram_mid_shrink", "ram_idle_shrink"):
            self.shrink_pressure_ticks = 0
            if response.status_code in (200, 202):
                self.shrink_cooldown_until = max(self.shrink_cooldown_until, now + self.config.shrink_cooldown_s)
                summary["cooldown_until_mono"] = round(self.shrink_cooldown_until, 3)
            return summary

        if action.kind in ("vram_evict", "vram_regrow"):
            self.vram_low_ticks = 0
            self.vram_high_since = None
            if response.status_code in (200, 202) and isinstance(action.payload.get("reserve_mib"), int):
                self.current_vram_reserve_mib = action.payload["reserve_mib"]
                summary["current_vram_reserve_mib"] = self.current_vram_reserve_mib
            return summary

        if action.kind == "ram_idle_grow":
            self.last_idle_grow_at = now
            return summary

        if action.kind == "ram_mid_grow":
            self.last_grow_ticket = dict(action.payload)
            if response.status_code == 200 and status_str == "applied":
                delta = int(action.payload["delta_mib"])
                self.last_mid_grow_at = now
                self.io_history.append((now, delta))
                self.mid_grow_backoff_level = 0
                self.mid_grow_backoff_until = 0.0

                added_bytes = data.get("added_bytes")
                if type(added_bytes) is int and added_bytes > 0:
                    use_pct = (added_bytes / float(delta << 20)) * 100.0
                    summary["use_pct"] = round(use_pct, 2)
                    if use_pct >= self.config.wide_min_use_pct:
                        self.wide_applied_streak += 1
                    else:
                        self.wide_applied_streak = 0
                else:
                    self.wide_applied_streak = 0
                return summary

            # Pre-connection refusal means the request never reached the server: exponential backoff only.
            if response.status_code == 0 and response.error == "connect_refused":
                self.wide_applied_streak = 0
                self.last_mid_grow_refused_at = now
                delay = min(self.config.backoff_max_s, self.config.backoff_base_s * (2 ** self.mid_grow_backoff_level))
                self.mid_grow_backoff_level += 1
                self.mid_grow_backoff_until = now + delay
                summary["backoff_s"] = delay
                return summary

            # 503 unknown, timeout, or post-send transport ambiguity: lock until /v1/status confirms completion.
            if response.status_code == 503 or status_str == "unknown" or response.error == "timeout" or response.status_code == 0:
                self.unknown_lock = {
                    **action.payload,
                    "sent_at": now,
                    "reason": response.error or status_str or f"http_{response.status_code}",
                }
                self.wide_applied_streak = 0
                summary["unknown_locked"] = True
                return summary

            if response.status_code == 409 and status_str == "unsupported":
                self.mid_grow_unsupported_engine_id = str(action.payload["engine_id"])
                self.wide_applied_streak = 0
                summary["disabled_for_engine"] = True
                return summary

            # 409 refused/busy/stale or 403 -> exponential backoff
            self.wide_applied_streak = 0
            self.last_mid_grow_refused_at = now
            delay = min(self.config.backoff_max_s, self.config.backoff_base_s * (2 ** self.mid_grow_backoff_level))
            self.mid_grow_backoff_level += 1
            self.mid_grow_backoff_until = now + delay
            summary["backoff_s"] = delay
            return summary

        return summary
