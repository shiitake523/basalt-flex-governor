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


def _ticket_matches(ticket: dict, expected: dict) -> bool:
    return all(type(ticket.get(k)) is type(expected[k]) and ticket.get(k) == expected[k]
               for k in ("engine_id", "request_epoch", "slot_epoch", "delta_mib"))


class PolicyEngine:
    """Stateful, deterministic P0..P3 control policy."""

    def __init__(self, config: GovernorConfig) -> None:
        self.config = config
        self.last_engine_id: str | None = None

        self.events: deque[tuple[str, dict]] = deque()
        self.vram_requested_reserve_mib: int | None = None
        self.vram_backoff_until = 0.0
        self._vram_failure: str | None = None
        # P0 shrink state
        self.shrink_pressure_ticks: int = 0
        self.shrink_cooldown_until: float = 0.0
        self._last_shrink_sent_at: float = -math.inf
        self._last_shrink_target_mib: int | None = None
        self._last_shrink_raw_deficit_mib: float = 0.0
        self._pending_shrink_raw_deficit_mib: float | None = None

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
        # Trim history and emergency cooldown describe the host, not the engine.
        self.last_engine_id = new_engine_id
        self.last_grow_ticket = None
        self.last_mid_grow_refused_at = self.last_mid_grow_at = self.last_idle_grow_at = -math.inf
        self.mid_grow_unsupported_engine_id = None
        self.io_history.clear()
        self.vram_requested_reserve_mib = None
        self.vram_backoff_until = 0.0
        self._vram_failure = None
        self.unknown_lock = None
        self.mid_grow_backoff_level = 0
        self.mid_grow_backoff_until = 0.0
        self.wide_applied_streak = 0
        self.vram_low_ticks = 0
        self.vram_high_since = None
        self.current_vram_reserve_mib = self.config.base_vram_reserve_mib
        self.shrink_pressure_ticks = 0
        self._last_shrink_sent_at = -math.inf
        self._last_shrink_target_mib = None
        self._last_shrink_raw_deficit_mib = 0.0
        self._pending_shrink_raw_deficit_mib = None

    def _prune_io_history(self, now: float) -> int:
        while self.io_history and (now - self.io_history[0][0]) > 60.0:
            self.io_history.popleft()
        return sum(delta for _, delta in self.io_history)

    def interrupt_observation(self, *, vram_only: bool = False) -> None:
        if not vram_only:
            self.shrink_pressure_ticks = 0
        self.vram_low_ticks = 0
        self.vram_high_since = None

    def _backoff(self, now: float) -> float:
        self.wide_applied_streak = 0
        self.last_mid_grow_refused_at = now
        delay = min(self.config.backoff_max_s, self.config.backoff_base_s * 2 ** self.mid_grow_backoff_level)
        self.mid_grow_backoff_level = min(20, self.mid_grow_backoff_level + 1)
        self.mid_grow_backoff_until = now + delay
        return delay

    def _maybe_clear_unknown_lock(self, now: float, ram: dict, in_flight: int) -> None:
        lock = self.unknown_lock
        if lock is None or _opt_nonneg_int(ram.get("grow_reserved_mib")) != 0 or "last_grow" not in ram:
            return
        last = ram["last_grow"]
        if last is None:
            last = {}
            seq = 0
        elif isinstance(last, dict) and _opt_pos_int(last.get("id")) is not None:
            seq = last["id"]
        else:
            return
        expected = lock["expected_id"]
        previous = lock["prev_ticket_id"]
        epochs = tuple(_opt_pos_int(ram.get(k)) for k in ("request_epoch", "slot_epoch"))
        ended = in_flight == 0 or (None not in epochs and epochs != (lock["request_epoch"], lock["slot_epoch"]))
        if seq <= previous:
            if expected is None and ended and now - lock["sent_at"] >= 35.0:
                self.events.append(("unknown_expired_cleared", {"prev_ticket_id": previous}))
                self.unknown_lock = None
            return
        if (
            (expected is not None and seq > expected)
            or (
                expected is None
                and not _ticket_matches(last, lock)
                and last.get("status") in ("applied", "refused", "stale")
            )
        ):
            self.events.append(
                (
                    "unknown_superseded_cleared",
                    {
                        "prev_ticket_id": previous,
                        "expected_id": expected,
                        "observed_id": seq,
                    },
                )
            )
            self._backoff(now)
            self.unknown_lock = None
            return
        if (expected is not None and seq != expected) or not _ticket_matches(last, lock):
            return
        if last.get("status") == "applied":
            self.io_history.append((now, lock["delta_mib"]))
            self.last_mid_grow_at = now
            self.mid_grow_backoff_level = 0
            self.mid_grow_backoff_until = 0.0
        elif last.get("status") in ("refused", "stale"):
            self._backoff(now)
        else:
            return
        self.unknown_lock = None

    def _vram_error(self, now: float, reason: str) -> None:
        self.vram_requested_reserve_mib = None
        self.vram_backoff_until = now + self.config.backoff_base_s
        self.events.append(("vram_resize_error", {"reason": reason, "retry_at": self.vram_backoff_until}))

    def _sync_vram(self, now: float, info: dict) -> None:
        pending = info.get("pending")
        applied = info.get("applied")
        if isinstance(applied, dict) and "reserve_mib" in applied:
            value = applied["reserve_mib"]
            if value is None:
                value = self.config.base_vram_reserve_mib
            if _opt_nonneg_int(value) is not None:
                self.current_vram_reserve_mib = value
                if pending is None and self.vram_requested_reserve_mib == value:
                    self.vram_requested_reserve_mib = None
        # Public status retains the previous error until another resize succeeds.
        failure = repr((info.get("error"), info.get("partial"))) if info.get("error") or info.get("partial") else None
        if failure and (failure != self._vram_failure or (pending is None and self.vram_requested_reserve_mib is not None)):
            self._vram_error(now, "partial" if info.get("partial") else "engine_error")
        self._vram_failure = failure
        if pending is None and self.vram_requested_reserve_mib is not None and not failure:
            self._vram_error(now, "pending_disappeared")

    def evaluate(
        self,
        now: float,
        host: HostSample,
        status: dict[str, Any],
        *,
        auth_enabled: bool,
        is_loopback: bool,
        pending_grow: bool = False,
    ) -> Action:
        """Evaluate one tick strictly in priority order: P0 -> P1 -> P2 -> P3."""
        def invalid(reason: str) -> Action:
            self.interrupt_observation()
            return Action("noop", "HOLD", reason=reason)

        if not isinstance(status, dict):
            return invalid("invalid_status_payload")
        for key in ("loaded", "loading", "asleep", "external_sleep", "expert_switching"):
            if type(status.get(key)) is not bool:
                return invalid("invalid_status_field:" + key)
        if not status["loaded"] or status["loading"] or status["asleep"] or status["external_sleep"]:
            return invalid("engine_not_ready")
        ram, vram_info = status.get("ram"), status.get("vram")
        if not isinstance(ram, dict) or not isinstance(vram_info, dict):
            return invalid("missing_memory_status")
        engine_id = ram.get("engine_id")
        if not isinstance(engine_id, str) or not engine_id or len(engine_id) > 64:
            return invalid("missing_engine_id")
        in_flight = _get_in_flight(status)
        if in_flight is None:
            return invalid("missing_activity_in_flight")
        for key in ("ram_resident_mib", "ram_fixed_mib", "ram_dynamic_mib"):
            if _opt_nonneg_int(ram.get(key)) is None:
                return invalid("missing_or_invalid_ram_field:" + key)
        ram_resident, ram_fixed, ram_dynamic = (ram[k] for k in ("ram_resident_mib", "ram_fixed_mib", "ram_dynamic_mib"))
        if ram_fixed + ram_dynamic > ram_resident:
            return invalid("inconsistent_ram_bounds")
        if self.last_engine_id != engine_id:
            self._on_engine_change(engine_id)
        self._maybe_clear_unknown_lock(now, ram, in_flight)
        self._sync_vram(now, vram_info)
        ok_ram, ram_err = host.validate(now, self.config.fresh_ms, require_vram=False)
        if not ok_ram:
            return invalid(f"host_sensor_invalid:{ram_err}")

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
        ram_pressure = host.ram_free_mib < self.config.ram_shrink_trigger_mib
        commit_pressure = host.commit_free_mib < self.config.commit_shrink_trigger_mib

        if in_flight == 0 and (ram.get("pending") is not None or vram_info.get("pending") is not None):
            return invalid("resize_pending")
        if ram_pressure or commit_pressure:
            if ram.get("pending") is not None:
                self.shrink_pressure_ticks = 0
                self.interrupt_observation(vram_only=True)
                return Action("noop", "HOLD", reason="p0_shrink_pending")
            pending_free = _opt_nonneg_int(ram.get("ram_pending_free_mib")) or 0
            ram_deficit = max(0.0, self.config.ram_shrink_trigger_mib - host.ram_free_mib)
            commit_deficit = max(0.0, self.config.commit_shrink_trigger_mib - host.commit_free_mib)
            raw_deficit = max(ram_deficit, commit_deficit)
            net_deficit = raw_deficit - pending_free
            if pending_free > 0 and net_deficit <= 0.0:
                self.shrink_pressure_ticks = 0
                self.interrupt_observation(vram_only=True)
                return Action(
                    "noop",
                    "HOLD",
                    reason="p0_pending_free_draining",
                    details={
                        "raw_deficit_mib": round(raw_deficit, 1),
                        "pending_free_mib": pending_free,
                    },
                )
            if (
                self.config.shrink_reissue_interval_s > 0.0
                and (now - self._last_shrink_sent_at) < self.config.shrink_reissue_interval_s
                and raw_deficit <= self._last_shrink_raw_deficit_mib
            ):
                self.shrink_pressure_ticks = 0
                self.interrupt_observation(vram_only=True)
                return Action("noop", "HOLD", reason="p0_shrink_settling")
            if ram_dynamic > 0:
                self.shrink_pressure_ticks += 1
            else:
                self.shrink_pressure_ticks = 0
        else:
            pending_free = 0
            raw_deficit = 0.0
            net_deficit = 0.0
            self.shrink_pressure_ticks = 0

        if self.shrink_pressure_ticks:
            self.interrupt_observation(vram_only=True)
            if ram.get("elastic") is not True or (in_flight > 0 and ram.get("mid_decode") is not True):
                return invalid("p0_shrink_unsupported")
        if self.shrink_pressure_ticks >= self.config.shrink_consecutive_ticks and net_deficit > 0.0:
            shrink_delta = int(math.ceil(net_deficit + self.config.shrink_recovery_margin_mib))
            target = max(ram_fixed, ram_resident - shrink_delta)
            if target < ram_resident:
                self._pending_shrink_raw_deficit_mib = raw_deficit
                details = {
                    "ram_free_mib": round(host.ram_free_mib, 1),
                    "commit_free_mib": round(host.commit_free_mib, 1),
                    "ram_resident_mib": ram_resident,
                    "ram_fixed_mib": ram_fixed,
                    "raw_deficit_mib": round(raw_deficit, 1),
                    "pending_free_mib": pending_free,
                    "net_deficit_mib": round(net_deficit, 1),
                    "shrink_delta_mib": shrink_delta,
                    "in_flight": in_flight,
                }
                if in_flight > 0:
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
        if ram_pressure or commit_pressure:
            self.interrupt_observation(vram_only=True)
            return Action("noop", "HOLD", reason="p0_pressure_active")
        if any(type(vram_info.get(k)) is not bool for k in ("elastic", "evict")):
            return invalid("invalid_capability")
        if "pending" not in vram_info or vram_info["pending"] is not None:
            return invalid("vram_pending")
        if status["expert_switching"]:
            return invalid("expert_switching")
        if self.vram_requested_reserve_mib is not None or now < self.vram_backoff_until:
            return invalid("vram_pending_or_backoff")
        vram_regrow_pending = False
        if self.config.enable_vram_guard:
            if host.vram_source != "nvml" or not host.validate(now, self.config.fresh_ms, require_vram=True)[0]:
                return invalid("direct_nvml_required")
            vram_regrow_pending = self.current_vram_reserve_mib > self.config.base_vram_reserve_mib
            if not vram_info["elastic"]:
                self.interrupt_observation(vram_only=True)
            else:
                assert host.vram_free_mib is not None
                evict_mode = "auto" if vram_info["evict"] is True else None
                evict_margin = self.config.vram_evict_margin_mib if vram_info["evict"] is True else None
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
                        if now < max(self.shrink_cooldown_until, self.trim_settle_until):
                            self.vram_high_since = None
                            return Action("noop", "HOLD", reason="vram_regrow_cooldown")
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
        if pending_grow or self.unknown_lock is not None:
            return Action("noop", "HOLD", reason="unknown_grow_lock" if self.unknown_lock else "grow_in_progress")
        for key in ("ram_pending_free_mib", "ram_stranded_mib", "ram_ssd_experts", "grow_reserved_mib"):
            if _opt_nonneg_int(ram.get(key)) is None:
                return Action("noop", "HOLD", reason="missing_or_invalid_ram_field:" + key)
        if any(type(ram.get(k)) is not bool for k in ("elastic", "mid_decode", "mid_decode_grow", "mid_decode_grow_spec")):
            return Action("noop", "HOLD", reason="invalid_capability")
        if "pending" not in ram or ram["pending"] is not None:
            return Action("noop", "HOLD", reason="ram_pending")
        if ram["grow_reserved_mib"] != 0:
            return Action("noop", "HOLD", reason="grow_reserved_nonzero")
        if now < self.shrink_cooldown_until:
            return Action("noop", "HOLD", reason="shrink_cooldown")
        if now < self.trim_settle_until:
            return Action("noop", "HOLD", reason="os_trim_settling")
        if vram_regrow_pending:
            return Action("noop", "HOLD", reason="vram_regrow_pending")
        if ram["ram_pending_free_mib"] != 0:
            return Action("noop", "HOLD", reason="ram_pending_free_nonzero")
        if ram["ram_stranded_mib"] != 0:
            return Action("noop", "HOLD", reason="ram_stranded_nonzero")
        if ram["ram_ssd_experts"] <= 0:
            return Action("noop", "HOLD", reason="no_ssd_experts")
        if ram_resident >= self.config.max_ram_budget_mib:
            return Action("noop", "HOLD", reason="at_max_ram_budget")

        dxgi_known = _opt_int(ram.get("dxgi_known"))
        dxgi_allowance = _opt_nonneg_int(ram.get("dxgi_allowance_mib"))

        # ------------------------------------------------------------------ P2: Idle RAM Grow
        if in_flight == 0:
            if not self.config.enable_idle_grow:
                return Action("noop", "HOLD", reason="idle_grow_disabled")
            if ram.get("elastic") is not True:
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

        plain_cap = ram["mid_decode_grow"]
        spec_cap = ram["mid_decode_grow_spec"]
        if plain_cap == spec_cap or not ram["elastic"] or not ram["mid_decode"]:
            return Action("noop", "HOLD", reason="mid_grow_not_capable")
        last = ram.get("last_grow")
        prev_id = 0 if last is None else _opt_pos_int(last.get("id")) if isinstance(last, dict) else None
        if prev_id is None:
            return Action("noop", "HOLD", reason="invalid_last_grow")
        if host.vram_source != "nvml":
            return Action("noop", "HOLD", reason="direct_nvml_required")

        request_epoch = _opt_pos_int(ram.get("request_epoch"))
        slot_epoch = _opt_pos_int(ram.get("slot_epoch"))
        if request_epoch is None or slot_epoch is None or max(request_epoch, slot_epoch) >= 1 << 64:
            return Action("noop", "HOLD", reason="missing_epoch")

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
            if (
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
                "prev_ticket_id": prev_id,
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

        if action.kind in ("ram_mid_shrink", "ram_idle_shrink", "ram_idle_grow"):
            confirmed = response.ok and response.status_code == 200 and status_str == "ok" and (
                _opt_nonneg_int(data.get("actual_mib")) is not None
                or _opt_nonneg_int(data.get("resident_budget_mib")) == action.payload["resident_budget_mib"]
            )
            summary["confirmed"] = confirmed
            if action.kind == "ram_idle_grow":
                self.last_idle_grow_at = now
                return summary
            self.shrink_pressure_ticks = 0
            if confirmed or response.status_code in (0, 200, 202, 503, 504):
                self._last_shrink_sent_at = now
                self._last_shrink_target_mib = int(action.payload["resident_budget_mib"])
                raw_def = self._pending_shrink_raw_deficit_mib
                if raw_def is None:
                    raw_def = float(action.details.get("raw_deficit_mib", 0.0))
                self._last_shrink_raw_deficit_mib = raw_def
                self.shrink_cooldown_until = max(self.shrink_cooldown_until, now + self.config.shrink_cooldown_s)
                summary["cooldown_until_mono"] = round(self.shrink_cooldown_until, 3)
            self._pending_shrink_raw_deficit_mib = None
            return summary

        if action.kind in ("vram_evict", "vram_regrow"):
            self.vram_low_ticks = 0
            self.vram_high_since = None
            reserve = action.payload["reserve_mib"]
            matches = _opt_nonneg_int(data.get("reserve_mib")) == reserve
            if response.ok and matches and response.status_code == 200 and status_str == "ok":
                self.current_vram_reserve_mib = reserve
                self.vram_requested_reserve_mib = None
                summary["current_vram_reserve_mib"] = reserve
            elif response.ok and matches and response.status_code == 202 and status_str == "pending":
                self.vram_requested_reserve_mib = reserve
                summary["requested_reserve_mib"] = reserve
            else:
                error = data.get("error")
                partial = isinstance(error, dict) and error.get("partial") is True
                self._vram_error(now, "partial" if partial else "invalid_or_failed_resize")
            return summary

        if action.kind == "ram_mid_grow":
            self.last_grow_ticket = dict(action.payload)
            previous = action.details["prev_ticket_id"]
            seq = _opt_pos_int(data.get("id"))
            added = _opt_pos_int(data.get("added_bytes"))
            if (response.ok and response.status_code == 200 and status_str == "applied"
                    and seq is not None and seq > previous and _ticket_matches(data, action.payload)
                    and added is not None and added <= action.payload["delta_mib"] << 20):
                delta = int(action.payload["delta_mib"])
                self.last_mid_grow_at = now
                self.io_history.append((now, delta))
                self.mid_grow_backoff_level = 0
                self.mid_grow_backoff_until = 0.0

                use_pct = added * 100.0 / (delta << 20)
                summary["use_pct"] = round(use_pct, 2)
                self.wide_applied_streak = (
                    self.wide_applied_streak + 1 if use_pct >= self.config.wide_min_use_pct else 0
                )
            elif response.status_code == 409 and status_str == "unsupported":
                self.mid_grow_unsupported_engine_id = action.payload["engine_id"]
                self.wide_applied_streak = 0
                summary["disabled_for_engine"] = True
            elif (response.error == "connect_refused" or response.status_code in (400, 401, 403)
                  or (response.status_code == 409 and status_str in ("busy", "refused", "stale"))):
                summary["backoff_s"] = self._backoff(now)
            else:
                self.unknown_lock = {
                    **action.payload,
                    "prev_ticket_id": previous,
                    "expected_id": seq if response.status_code == 503 else None,
                    "sent_at": response.started_at if 0 < response.started_at <= now else now,
                }
                self.wide_applied_streak = 0
                summary["unknown_locked"] = True
        return summary
