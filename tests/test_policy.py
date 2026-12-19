"""Unit tests for P0..P3 policy, 4-axis floors, spec=8 intersection, hysteresis, backoff, trim, and unknown lock."""
from __future__ import annotations

import unittest
from typing import Any

from basalt_flex_governor.client import HttpResponse
from basalt_flex_governor.config import GovernorConfig
from basalt_flex_governor.policy import PolicyEngine, reserve_mib
from basalt_flex_governor.sensors import HostSample


def _make_host(
    now: float = 100.0,
    *,
    ram_free: float = 16000.0,
    ram_total: float = 32768.0,
    commit_free: float = 20000.0,
    commit_limit: float = 40960.0,
    vram_free: float | None = 4096.0,
    vram_total: float | None = 12288.0,
    ram_age_s: float = 0.01,
    vram_age_s: float = 0.01,
) -> HostSample:
    return HostSample(
        ram_free_mib=ram_free,
        ram_total_mib=ram_total,
        commit_free_mib=commit_free,
        commit_limit_mib=commit_limit,
        vram_free_mib=vram_free,
        vram_total_mib=vram_total,
        vram_source="nvml" if vram_free is not None else "unavailable",
        ram_started_at=now - ram_age_s,
        vram_started_at=(now - vram_age_s) if vram_free is not None else None,
    )


def _make_status(
    *,
    in_flight: int = 0,
    engine_id: str = "1001.1",
    ram_resident: int = 2048,
    ram_fixed: int = 512,
    ram_dynamic: int = 1536,
    ram_ssd_experts: int = 12,
    ram_pending_free: int = 0,
    ram_stranded: int = 0,
    grow_reserved: int = 0,
    mid_decode: bool = True,
    mid_decode_grow: bool = True,
    mid_decode_grow_spec: bool = False,
    grow_widths: list[int] | None = None,
    request_epoch: int | None = 10,
    slot_epoch: int | None = 20,
    dxgi_known: int = 1,
    dxgi_allowance: int = 4096,
    vram_elastic: bool = True,
    vram_evict: bool = True,
    vram_pending: dict[str, Any] | None = None,
    ram_pending: dict[str, Any] | None = None,
    last_grow: dict[str, Any] | None = None,
    expert_switching: bool = False,
) -> dict[str, Any]:
    return {
        "loaded": True,
        "loading": False,
        "asleep": False,
        "external_sleep": False,
        "expert_switching": expert_switching,
        "activity": {"in_flight": in_flight},
        "ram": {
            "elastic": True,
            "mid_decode": mid_decode,
            "mid_decode_grow": mid_decode_grow,
            "mid_decode_grow_spec": mid_decode_grow_spec,
            "grow_widths_mib": grow_widths if grow_widths is not None else [64, 128, 256],
            "engine_id": engine_id,
            "request_epoch": request_epoch,
            "slot_epoch": slot_epoch,
            "grow_reserved_mib": grow_reserved,
            "last_grow": last_grow,
            "ram_resident_mib": ram_resident,
            "ram_fixed_mib": ram_fixed,
            "ram_dynamic_mib": ram_dynamic,
            "ram_pending_free_mib": ram_pending_free,
            "ram_stranded_mib": ram_stranded,
            "ram_ssd_experts": ram_ssd_experts,
            "dxgi_known": dxgi_known,
            "dxgi_allowance_mib": dxgi_allowance,
            "pending": ram_pending,
        },
        "vram": {
            "elastic": vram_elastic,
            "evict": vram_evict,
            "pending": vram_pending,
        },
    }


def _resp(code: int, data: dict[str, Any] | None = None, error: str | None = None) -> HttpResponse:
    return HttpResponse(status_code=code, data=data, raw_text="", error=error, started_at=0.0, elapsed_ms=1.0)


class TestPolicyEngine(unittest.TestCase):
    def test_reserve_mib_matches_engine_formula(self) -> None:
        self.assertEqual(reserve_mib(64), 386)
        self.assertEqual(reserve_mib(128), 452)
        self.assertEqual(reserve_mib(256), 584)

    def test_p0_emergency_shrink_requires_consecutive_ticks_and_triggers_cooldown(self) -> None:
        cfg = GovernorConfig(shrink_consecutive_ticks=2, shrink_cooldown_s=60.0)
        pol = PolicyEngine(cfg)
        st = _make_status(in_flight=1, ram_resident=4096, ram_fixed=512, ram_dynamic=3584)

        # Tick 1 under pressure: should not fire yet (and also should not grow because ram_free < floor)
        a1 = pol.evaluate(100.0, _make_host(100.0, ram_free=2500.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(a1.kind, "noop")

        # Tick 2 under pressure: P0 mid-decode shrink fires!
        a2 = pol.evaluate(100.5, _make_host(100.5, ram_free=2500.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(a2.kind, "ram_mid_shrink")
        self.assertEqual(a2.priority, "P0")
        # deficit = 3072 - 2500 = 572, + 512 margin = 1084 -> target = 4096 - 1084 = 3012
        self.assertEqual(a2.payload["resident_budget_mib"], 3012)
        self.assertTrue(a2.payload["mid_decode"])
        self.assertEqual(a2.payload["step_mib"], 512)
        pol.on_action_result(100.5, a2, _resp(200, {"status": "ok", "actual_mib": 3012}))

        # Immediately after recovery, grow must be suppressed for 60 s cooldown
        st_idle = _make_status(in_flight=0)
        a3 = pol.evaluate(130.0, _make_host(130.0, ram_free=16000.0), st_idle, auth_enabled=True, is_loopback=True)
        self.assertEqual(a3.kind, "noop")
        self.assertEqual(a3.reason, "shrink_cooldown")

        # After cooldown expires (and past OS trim settle window), idle grow is allowed
        a4 = pol.evaluate(166.0, _make_host(166.0, ram_free=16000.0), st_idle, auth_enabled=True, is_loopback=True)
        self.assertEqual(a4.kind, "ram_idle_grow")
        self.assertEqual(a4.priority, "P2")

    def test_p0_beats_p1_vram_guard_and_ignores_os_trim_settling(self) -> None:
        cfg = GovernorConfig(enable_vram_guard=True, shrink_consecutive_ticks=2, vram_low_consecutive_ticks=2)
        pol = PolicyEngine(cfg)
        st = _make_status(in_flight=0, ram_resident=4096, ram_fixed=512, ram_dynamic=3584)

        # Trigger an OS trim spike first (+2000 MiB jump -> sets trim_settle_until = 105.5)
        pol.evaluate(100.0, _make_host(100.0, ram_free=8000.0, vram_free=4096.0), st, auth_enabled=True, is_loopback=True)
        pol.evaluate(100.5, _make_host(100.5, ram_free=10000.0, vram_free=4096.0), st, auth_enabled=True, is_loopback=True)
        self.assertGreater(pol.trim_settle_until, 100.5)

        # Now both RAM pressure and VRAM pressure happen during trim settle window
        pol.evaluate(101.0, _make_host(101.0, ram_free=2000.0, vram_free=500.0), st, auth_enabled=True, is_loopback=True)
        act = pol.evaluate(101.5, _make_host(101.5, ram_free=2000.0, vram_free=500.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(act.kind, "ram_idle_shrink")
        self.assertEqual(act.priority, "P0")

    def test_p1_vram_guard_evict_holds_ram_grow_until_regrown(self) -> None:
        cfg = GovernorConfig(
            enable_vram_guard=True,
            vram_low_water_mib=1024,
            vram_regrow_margin_mib=1536,
            vram_low_consecutive_ticks=3,
            vram_regrow_hold_s=30.0,
            base_vram_reserve_mib=1536,
            vram_step_mib=512,
        )
        pol = PolicyEngine(cfg)
        st = _make_status(in_flight=0)

        # 2 ticks of low VRAM: not yet
        pol.evaluate(10.0, _make_host(10.0, vram_free=800.0), st, auth_enabled=True, is_loopback=True)
        pol.evaluate(10.5, _make_host(10.5, vram_free=800.0), st, auth_enabled=True, is_loopback=True)
        # 3rd tick: P1 vram_evict fires
        a_ev = pol.evaluate(11.0, _make_host(11.0, vram_free=800.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(a_ev.kind, "vram_evict")
        self.assertEqual(a_ev.priority, "P1")
        self.assertEqual(a_ev.payload["reserve_mib"], 2048)
        self.assertEqual(a_ev.payload["evict"], "auto")
        pol.on_action_result(11.0, a_ev, _resp(200, {"status": "ok", "reserve_mib": 2048}))

        # While current_vram_reserve_mib > base, RAM grow must be held (vram_regrow_pending)
        a_hold = pol.evaluate(20.0, _make_host(20.0, vram_free=3000.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(a_hold.kind, "noop")
        self.assertEqual(a_hold.reason, "vram_regrow_pending")

        # After 30s sustained headroom (>= 1024 + 1536 = 2560), P1 vram_regrow fires
        a_reg = pol.evaluate(50.5, _make_host(50.5, vram_free=3000.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(a_reg.kind, "vram_regrow")
        self.assertEqual(a_reg.payload["reserve_mib"], 1536)
        pol.on_action_result(50.5, a_reg, _resp(200, {"status": "ok", "reserve_mib": 1536}))

        # Now RAM grow is allowed again
        a_grow = pol.evaluate(65.0, _make_host(65.0, vram_free=3000.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(a_grow.kind, "ram_idle_grow")

    def test_p3_spec8_strict_width_intersection_64_only(self) -> None:
        cfg = GovernorConfig(min_grow_interval_s=15.0, wide_width_mib=128, wide_min_streak=2)
        pol = PolicyEngine(cfg)
        st = _make_status(
            in_flight=1,
            mid_decode_grow=False,
            mid_decode_grow_spec=True,
            grow_widths=[64, 128],  # even if engine lists 128, spec=8 intersection must keep 64 only
        )

        # Even after 3 high-utilization applies, DFlash2 spec=8 must stay strictly 64 MiB
        t = 100.0
        for _ in range(3):
            act = pol.evaluate(t, _make_host(t, ram_free=24000.0, commit_free=30000.0), st, auth_enabled=True, is_loopback=True)
            self.assertEqual(act.kind, "ram_mid_grow")
            self.assertEqual(act.payload["delta_mib"], 64)
            pol.on_action_result(t, act, _resp(200, {**act.payload, "id": 1, "status": "applied", "added_bytes": 60 << 20}))
            t += 20.0

        # If engine does not advertise 64 in grow_widths_mib, intersection is empty -> HOLD
        st_no64 = _make_status(
            in_flight=1,
            mid_decode_grow=False,
            mid_decode_grow_spec=True,
            grow_widths=[128],
        )
        act_none = pol.evaluate(t, _make_host(t), st_no64, auth_enabled=True, is_loopback=True)
        self.assertEqual(act_none.kind, "noop")
        self.assertEqual(act_none.reason, "no_common_grow_width")

    def test_p3_spec0_wide_128_promotion_and_256_sealed(self) -> None:
        cfg = GovernorConfig(min_grow_interval_s=15.0, wide_width_mib=128, wide_min_streak=3, io_budget_mib_per_min=512)
        pol = PolicyEngine(cfg)
        st = _make_status(in_flight=1, mid_decode_grow=True, mid_decode_grow_spec=False, grow_widths=[64, 128, 256])

        t = 100.0
        for _ in range(3):
            act = pol.evaluate(t, _make_host(t, ram_free=24000.0, commit_free=30000.0), st, auth_enabled=True, is_loopback=True)
            self.assertEqual(act.kind, "ram_mid_grow")
            self.assertEqual(act.payload["delta_mib"], 64)
            pol.on_action_result(t, act, _resp(200, {**act.payload, "id": 1, "status": "applied", "added_bytes": 48 << 20}))
            t += 20.0

        # 4th grow promotes to 128 MiB (never 256)
        act4 = pol.evaluate(t, _make_host(t, ram_free=24000.0, commit_free=30000.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(act4.kind, "ram_mid_grow")
        self.assertEqual(act4.payload["delta_mib"], 128)

        # With wide_width_mib=0, 128 promotion is disabled
        cfg_no_wide = GovernorConfig(min_grow_interval_s=15.0, wide_width_mib=0, wide_min_streak=1)
        pol2 = PolicyEngine(cfg_no_wide)
        a1 = pol2.evaluate(100.0, _make_host(100.0, ram_free=24000.0, commit_free=30000.0), st, auth_enabled=True, is_loopback=True)
        pol2.on_action_result(100.0, a1, _resp(200, {**a1.payload, "id": 1, "status": "applied", "added_bytes": 60 << 20}))
        a2 = pol2.evaluate(120.0, _make_host(120.0, ram_free=24000.0, commit_free=30000.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(a2.payload["delta_mib"], 64)

    def test_p3_four_axis_safety_floors(self) -> None:
        cfg = GovernorConfig(mid_grow_extra_margin_mib=512)
        # For delta=64: reserve=386, extra=512
        # RAM req = 6144 + 386 + 512 = 7042
        # Commit req (limit=40960 -> guard=1638.4) = 1638.4 + 4096 + 386 + 512 = 6632.4
        # VRAM req = 1024 + 256 = 1280
        # DXGI req = 64 + 256 + 256 = 576
        st_ok = _make_status(in_flight=1, dxgi_known=1, dxgi_allowance=576)

        # RAM just below -> floor_ram
        pol = PolicyEngine(cfg)
        a = pol.evaluate(100.0, _make_host(100.0, ram_free=7041.0, commit_free=7000.0, vram_free=1500.0), st_ok, auth_enabled=True, is_loopback=True)
        self.assertEqual(a.kind, "noop")
        self.assertEqual(a.reason, "floor_ram")

        # Commit just below -> floor_commit
        pol = PolicyEngine(cfg)
        a = pol.evaluate(100.0, _make_host(100.0, ram_free=7100.0, commit_free=6632.0, vram_free=1500.0), st_ok, auth_enabled=True, is_loopback=True)
        self.assertEqual(a.kind, "noop")
        self.assertEqual(a.reason, "floor_commit")

        # VRAM just below -> floor_vram
        pol = PolicyEngine(cfg)
        a = pol.evaluate(100.0, _make_host(100.0, ram_free=7100.0, commit_free=7000.0, vram_free=1279.0), st_ok, auth_enabled=True, is_loopback=True)
        self.assertEqual(a.kind, "noop")
        self.assertEqual(a.reason, "floor_vram")

        # DXGI just below -> floor_dxgi
        pol = PolicyEngine(cfg)
        st_low_dxgi = _make_status(in_flight=1, dxgi_known=1, dxgi_allowance=575)
        a = pol.evaluate(100.0, _make_host(100.0, ram_free=7100.0, commit_free=7000.0, vram_free=1500.0), st_low_dxgi, auth_enabled=True, is_loopback=True)
        self.assertEqual(a.kind, "noop")
        self.assertEqual(a.reason, "floor_dxgi")

        # Exact boundaries pass
        pol = PolicyEngine(cfg)
        a = pol.evaluate(100.0, _make_host(100.0, ram_free=7042.0, commit_free=6633.0, vram_free=1280.0), st_ok, auth_enabled=True, is_loopback=True)
        self.assertEqual(a.kind, "ram_mid_grow")

    def test_p3_io_budget_rolling_60s(self) -> None:
        cfg = GovernorConfig(min_grow_interval_s=10.0, io_budget_mib_per_min=128)
        pol = PolicyEngine(cfg)
        st = _make_status(in_flight=1)

        # Two 64 MiB applies inside 60 s consume 128 MiB budget
        for t in (100.0, 115.0):
            act = pol.evaluate(t, _make_host(t), st, auth_enabled=True, is_loopback=True)
            self.assertEqual(act.kind, "ram_mid_grow")
            pol.on_action_result(t, act, _resp(200, {**act.payload, "id": 1, "status": "applied", "added_bytes": 40 << 20}))

        # Third at t=130 must be blocked by io_budget_exceeded
        act3 = pol.evaluate(130.0, _make_host(130.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(act3.kind, "noop")
        self.assertEqual(act3.reason, "io_budget_exceeded")

        # Once t=161 (> 100 + 60), first 64 MiB ages out -> allowed again
        act4 = pol.evaluate(161.0, _make_host(161.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(act4.kind, "ram_mid_grow")

    def test_p3_exponential_backoff_and_unsupported_lock(self) -> None:
        cfg = GovernorConfig(min_grow_interval_s=1.0, backoff_base_s=15.0, backoff_max_s=120.0)
        pol = PolicyEngine(cfg)
        st = _make_status(in_flight=1, engine_id="500.1")

        expected_delays = [15.0, 30.0, 60.0, 120.0, 120.0]
        t = 100.0
        for expected in expected_delays:
            act = pol.evaluate(t, _make_host(t), st, auth_enabled=True, is_loopback=True)
            self.assertEqual(act.kind, "ram_mid_grow")
            res = pol.on_action_result(t, act, _resp(409, {"status": "refused", "reason": "floor"}))
            self.assertEqual(res["backoff_s"], expected)
            # Inside backoff window: held
            held = pol.evaluate(t + expected - 0.5, _make_host(t + expected - 0.5), st, auth_enabled=True, is_loopback=True)
            self.assertEqual(held.reason, "mid_grow_backoff")
            t += expected + 0.1

        # Applied resets backoff
        act_ok = pol.evaluate(t, _make_host(t), st, auth_enabled=True, is_loopback=True)
        pol.on_action_result(t, act_ok, _resp(200, {**act_ok.payload, "id": 1, "status": "applied", "added_bytes": 32 << 20}))
        self.assertEqual(pol.mid_grow_backoff_level, 0)

        # 409 unsupported disables P3 for current engine_id only
        t += 20.0
        act_u = pol.evaluate(t, _make_host(t), st, auth_enabled=True, is_loopback=True)
        pol.on_action_result(t, act_u, _resp(409, {"status": "unsupported"}))
        held_u = pol.evaluate(t + 200.0, _make_host(t + 200.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(held_u.reason, "unsupported_for_engine")

        # Engine restart (new engine_id) re-enables evaluation
        st_new = _make_status(in_flight=1, engine_id="500.2")
        act_new = pol.evaluate(t + 205.0, _make_host(t + 205.0), st_new, auth_enabled=True, is_loopback=True)
        self.assertEqual(act_new.kind, "ram_mid_grow")

    def test_p3_unknown_503_lock_and_recovery(self) -> None:
        cfg = GovernorConfig(min_grow_interval_s=5.0)
        pol = PolicyEngine(cfg)
        st = _make_status(in_flight=1, engine_id="700.1", request_epoch=7, slot_epoch=9)

        act = pol.evaluate(100.0, _make_host(100.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(act.kind, "ram_mid_grow")
        pol.on_action_result(100.0, act, _resp(503, {"status": "unknown", "reason": "no_reply"}))
        self.assertIsNotNone(pol.unknown_lock)

        # Still locked while grow_reserved_mib > 0
        st_res = _make_status(in_flight=1, engine_id="700.1", request_epoch=7, slot_epoch=9, grow_reserved=386)
        h1 = pol.evaluate(110.0, _make_host(110.0), st_res, auth_enabled=True, is_loopback=True)
        self.assertEqual(h1.reason, "unknown_grow_lock")

        # Still locked if grow_reserved_mib == 0 but last_grow is still "unknown"
        st_unk = _make_status(
            in_flight=1,
            engine_id="700.1",
            request_epoch=7,
            slot_epoch=9,
            grow_reserved=0,
            last_grow={"id": 1, "engine_id": "700.1", "request_epoch": 7, "slot_epoch": 9, "delta_mib": 64, "status": "unknown"},
        )
        h2 = pol.evaluate(115.0, _make_host(115.0), st_unk, auth_enabled=True, is_loopback=True)
        self.assertEqual(h2.reason, "unknown_grow_lock")

        # Recovers once grow_reserved_mib == 0 and last_grow shows terminal status for the exact ticket
        st_done = _make_status(
            in_flight=1,
            engine_id="700.1",
            request_epoch=7,
            slot_epoch=9,
            grow_reserved=0,
            last_grow={"id": 1, "engine_id": "700.1", "request_epoch": 7, "slot_epoch": 9, "delta_mib": 64, "status": "applied"},
        )
        # Recovered at t=120 (records IO and min_grow_interval), next grow allowed after min_grow_interval
        h3 = pol.evaluate(120.0, _make_host(120.0), st_done, auth_enabled=True, is_loopback=True)
        self.assertIsNone(pol.unknown_lock)
        self.assertEqual(h3.reason, "min_grow_interval")

        act_next = pol.evaluate(126.0, _make_host(126.0), st_done, auth_enabled=True, is_loopback=True)
        self.assertEqual(act_next.kind, "ram_mid_grow")

    def test_os_trim_spike_delays_grow_until_settled(self) -> None:
        cfg = GovernorConfig(trim_spike_mib=1024, trim_settle_s=5.0)
        pol = PolicyEngine(cfg)
        st = _make_status(in_flight=0)

        # Baseline tick (low enough not to grow yet)
        a0 = pol.evaluate(100.0, _make_host(100.0, ram_free=6200.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(a0.kind, "noop")

        # Sudden +2000 MiB spike -> held by os_trim_settling
        a1 = pol.evaluate(100.5, _make_host(100.5, ram_free=8200.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(a1.kind, "noop")
        self.assertEqual(a1.reason, "os_trim_settling")

        # Still settling at t=105.0
        a2 = pol.evaluate(105.0, _make_host(105.0, ram_free=8200.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(a2.reason, "os_trim_settling")

        # Settled at t=105.6 -> idle grow proceeds
        a3 = pol.evaluate(105.6, _make_host(105.6, ram_free=8200.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(a3.kind, "ram_idle_grow")

    def test_p3_blocked_without_auth_or_loopback(self) -> None:
        pol = PolicyEngine(GovernorConfig())
        st = _make_status(in_flight=1)
        a_no_auth = pol.evaluate(100.0, _make_host(100.0), st, auth_enabled=False, is_loopback=True)
        self.assertEqual(a_no_auth.reason, "auth_disabled")
        a_remote = pol.evaluate(100.5, _make_host(100.5), st, auth_enabled=True, is_loopback=False)
        self.assertEqual(a_remote.reason, "non_loopback")

    def test_p3_connect_refused_uses_backoff_while_ambiguous_errors_lock(self) -> None:
        cfg = GovernorConfig(min_grow_interval_s=1.0, backoff_base_s=15.0, backoff_max_s=120.0)
        st = _make_status(in_flight=1, engine_id="701.1")

        # G-03: connect_refused (pre-connection) -> exponential backoff only, NO unknown_lock
        pol = PolicyEngine(cfg)
        act = pol.evaluate(100.0, _make_host(100.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(act.kind, "ram_mid_grow")
        summary = pol.on_action_result(100.0, act, _resp(0, None, error="connect_refused"))
        self.assertIsNone(pol.unknown_lock)
        self.assertEqual(summary["backoff_s"], 15.0)
        held = pol.evaluate(105.0, _make_host(105.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(held.reason, "mid_grow_backoff")

        # After backoff expires, can retry immediately without status confirmation
        act_retry = pol.evaluate(116.0, _make_host(116.0), st, auth_enabled=True, is_loopback=True)
        self.assertEqual(act_retry.kind, "ram_mid_grow")

        # Post-send reset (connection_error), timeout, and 503 unknown MUST enter unknown_lock
        for err_resp in (
            _resp(0, None, error="timeout"),
            _resp(0, None, error="connection_error:peer reset"),
            _resp(503, {"status": "unknown", "reason": "no_reply"}),
        ):
            pol_lock = PolicyEngine(cfg)
            a = pol_lock.evaluate(100.0, _make_host(100.0), st, auth_enabled=True, is_loopback=True)
            res = pol_lock.on_action_result(100.0, a, err_resp)
            self.assertIsNotNone(pol_lock.unknown_lock, f"expected unknown_lock for {err_resp}")
            self.assertTrue(res.get("unknown_locked"))


if __name__ == "__main__":
    unittest.main()
