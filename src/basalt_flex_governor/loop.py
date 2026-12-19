"""Single-threaded control loop, structured JSONL logger, and graceful shutdown."""
from __future__ import annotations

import json
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TextIO

from basalt_flex_governor.client import BasaltClient, HttpResponse
from basalt_flex_governor.config import GovernorConfig
from basalt_flex_governor.policy import Action, PolicyEngine
from basalt_flex_governor.process_win import (
    EXIT_CODE_RAM_GROW_FAULT,
    ManagedProcess,
    PidWatcher,
    RamGrowFaultInfo,
    build_exit_86_event,
    format_exit_86_diagnostic,
)
from basalt_flex_governor.sensors import HostSample, HostSensorProbe


class JsonlLogger:
    """Append-only UTF-8 / LF JSONL event writer."""

    def __init__(self, path: str | Path | None, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.path = Path(path) if path is not None else None
        self._clock = clock
        self._fp: TextIO | None = None
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fp = self.path.open("a", encoding="utf-8", newline="\n")

    def emit(self, event: str, **fields: Any) -> dict[str, Any]:
        record: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "mono_s": round(self._clock(), 6),
            "event": event,
            **fields,
        }
        if self._fp is not None:
            self._fp.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
            self._fp.flush()
        return record

    def close(self) -> None:
        if self._fp is not None:
            try:
                self._fp.close()
            finally:
                self._fp = None

    def __enter__(self) -> JsonlLogger:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


_ACTION_EVENT_MAP = {
    "ram_mid_grow": "ram_mid_grow_result",
    "ram_mid_shrink": "ram_mid_shrink_result",
    "ram_idle_shrink": "ram_idle_shrink_result",
    "ram_idle_grow": "ram_idle_grow_result",
    "vram_evict": "vram_resize_result",
    "vram_regrow": "vram_resize_result",
}


class GovernorLoop:
    """Coordinates status polling, host sensing, policy evaluation, and lifecycle coupling."""

    def __init__(
        self,
        *,
        config: GovernorConfig,
        client: BasaltClient,
        probe: HostSensorProbe,
        policy: PolicyEngine,
        logger: JsonlLogger,
        mode: str,
        auth_enabled: bool,
        child_process: ManagedProcess | None = None,
        pid_watcher: PidWatcher | None = None,
        stop_event: threading.Event | None = None,
        clock: Callable[[], float] = time.monotonic,
        stderr: TextIO | None = None,
    ) -> None:
        self.config = config
        self.client = client
        self.probe = probe
        self.policy = policy
        self.logger = logger
        self.mode = mode
        self.auth_enabled = auth_enabled
        self.child_process = child_process
        self.pid_watcher = pid_watcher
        self.stop_event = stop_event if stop_event is not None else threading.Event()
        self._clock = clock
        self._stderr = stderr if stderr is not None else sys.stderr

        self.last_host_sample: HostSample | None = None
        self._engine_ready_emitted = False
        self._loop_started_at: float | None = None
        self._child_handled = False
        self._last_hold_reason: str | None = None
        self._last_hold_at: float = -1e9

    def _emit_hold(self, now: float, reason: str, details: dict[str, Any] | None = None) -> None:
        if (
            reason != self._last_hold_reason
            or (now - self._last_hold_at) >= self.config.hold_log_interval_s
        ):
            self._last_hold_reason = reason
            self._last_hold_at = now
            self.logger.emit("decision_hold", reason=reason, details=details or {})

    def _trigger_fault_86(
        self,
        *,
        exit_code: int | None,
        fault: RamGrowFaultInfo | None,
        trigger: str,
    ) -> int:
        if fault is None and self.child_process is not None:
            fault = self.child_process.check_engine_log_fault()
        payload = build_exit_86_event(
            exit_code=exit_code,
            fault_info=fault,
            last_grow_ticket=self.policy.last_grow_ticket,
            last_host_sample=self.last_host_sample,
        )
        self.logger.emit("ram_grow_fault_86", trigger=trigger, **payload)
        msg = format_exit_86_diagnostic(
            exit_code=exit_code,
            fault_info=fault,
            last_grow_ticket=self.policy.last_grow_ticket,
            last_host_sample=self.last_host_sample,
        )
        self._stderr.write(msg + "\n")
        self._stderr.flush()
        if self.child_process is not None:
            self.child_process.terminate_tree()
            self._child_handled = True
        return EXIT_CODE_RAM_GROW_FAULT

    def _check_startup_timeout(self, now: float) -> int | None:
        if self.mode != "run" or self._engine_ready_emitted:
            return None
        if self._loop_started_at is None:
            self._loop_started_at = now
            return None
        elapsed = now - self._loop_started_at
        if elapsed < self.config.startup_timeout_s:
            return None
        self.logger.emit(
            "startup_timeout",
            mode=self.mode,
            elapsed_s=round(elapsed, 3),
            startup_timeout_s=self.config.startup_timeout_s,
            url=self.client.base_url,
        )
        self._stderr.write(
            f"[governor] error: engine did not become ready within {self.config.startup_timeout_s}s "
            f"(url={self.client.base_url}); terminating child tree.\n"
        )
        self._stderr.flush()
        if self.child_process is not None:
            self.child_process.terminate_tree()
            self._child_handled = True
        return 1

    def _handle_child_exit(self, rc: int) -> int:
        assert self.child_process is not None
        # Give reader threads a brief moment to capture trailing RAM_GROW_FAULT / engine log lines.
        self.child_process.close()
        self._child_handled = True
        detected_out, fault = self.child_process.detect_output_fault()
        if fault is None:
            fault = self.child_process.check_engine_log_fault()
        if rc == EXIT_CODE_RAM_GROW_FAULT or detected_out or fault is not None:
            return self._trigger_fault_86(exit_code=rc, fault=fault, trigger="child_process_exit")

        self.logger.emit("engine_exit", mode=self.mode, pid=self.child_process.pid, exit_code=rc)
        return rc

    def _check_process_liveness(self) -> int | None:
        if self.child_process is not None:
            rc = self.child_process.poll()
            if rc is not None:
                return self._handle_child_exit(rc)
            detected_out, fault = self.child_process.detect_output_fault()
            if detected_out:
                return self._trigger_fault_86(
                    exit_code=EXIT_CODE_RAM_GROW_FAULT,
                    fault=fault,
                    trigger="child_output",
                )
        if self.pid_watcher is not None and not self.pid_watcher.is_alive():
            rc = self.pid_watcher.exit_code()
            self.logger.emit("engine_exit", mode=self.mode, pid=self.pid_watcher.pid, exit_code=rc)
            return 0
        return None

    def _dispatch_action(self, action: Action) -> HttpResponse:
        p = action.payload
        if action.kind == "ram_mid_shrink":
            return self.client.post_ram_shrink_mid(
                resident_budget_mib=int(p["resident_budget_mib"]),
                step_mib=int(p["step_mib"]),
                engine_id=str(p["engine_id"]),
            )
        if action.kind in ("ram_idle_shrink", "ram_idle_grow"):
            return self.client.post_ram_idle(
                resident_budget_mib=int(p["resident_budget_mib"]),
                engine_id=str(p["engine_id"]),
            )
        if action.kind == "ram_mid_grow":
            return self.client.post_ram_grow(
                engine_id=str(p["engine_id"]),
                request_epoch=int(p["request_epoch"]),
                slot_epoch=int(p["slot_epoch"]),
                delta_mib=int(p["delta_mib"]),
            )
        if action.kind in ("vram_evict", "vram_regrow"):
            return self.client.post_vram(
                reserve_mib=p.get("reserve_mib"),
                engine_id=str(p["engine_id"]),
                evict=p.get("evict"),
                margin_mib=p.get("margin_mib"),
            )
        raise ValueError(f"unsupported action kind: {action.kind}")

    def step_once(self) -> int | None:
        """Execute one control tick. Returns an integer exit code if the loop should stop."""
        exit_rc = self._check_process_liveness()
        if exit_rc is not None:
            return exit_rc

        now = self._clock()
        if self._loop_started_at is None:
            self._loop_started_at = now

        status_resp = self.client.get_status()
        if not status_resp.ok or status_resp.data is None:
            reason = f"status_unavailable:http_{status_resp.status_code}:{status_resp.error or 'error'}"
            self._emit_hold(now, reason)
            return self._check_startup_timeout(self._clock())

        status = status_resp.data
        ram = status.get("ram") if isinstance(status.get("ram"), dict) else {}

        # G-01: two-stage server detection (ram.last_grow.reason == "child_exit")
        last_grow = ram.get("last_grow")
        if isinstance(last_grow, dict) and last_grow.get("reason") == "child_exit":
            fault = self.child_process.check_engine_log_fault() if self.child_process is not None else None
            return self._trigger_fault_86(
                exit_code=EXIT_CODE_RAM_GROW_FAULT,
                fault=fault,
                trigger="status_last_grow_child_exit",
            )

        if not self._engine_ready_emitted and status.get("loaded") and not status.get("loading"):
            self._engine_ready_emitted = True
            self.logger.emit(
                "engine_ready",
                model=status.get("model"),
                engine_id=ram.get("engine_id"),
                ram_elastic=ram.get("elastic"),
                mid_decode=ram.get("mid_decode"),
                mid_decode_grow=ram.get("mid_decode_grow"),
                mid_decode_grow_spec=ram.get("mid_decode_grow_spec"),
                grow_widths_mib=ram.get("grow_widths_mib"),
            )
        elif self._engine_ready_emitted and status.get("loaded") is False:
            # Only trigger fault exit if engine.log has a RAM_GROW_FAULT after start_offset.
            fault = self.child_process.check_engine_log_fault() if self.child_process is not None else None
            if fault is not None:
                return self._trigger_fault_86(
                    exit_code=EXIT_CODE_RAM_GROW_FAULT,
                    fault=fault,
                    trigger="loaded_false_engine_log",
                )

        timeout_rc = self._check_startup_timeout(self._clock())
        if timeout_rc is not None:
            return timeout_rc

        host = self.probe.sample(status=status, status_started_at=status_resp.started_at)
        self.last_host_sample = host
        eval_now = self._clock()

        action = self.policy.evaluate(
            eval_now,
            host,
            status,
            auth_enabled=self.auth_enabled,
            is_loopback=self.client.is_loopback,
        )

        if action.kind == "noop":
            self._emit_hold(eval_now, action.reason, action.details)
            return None

        self._last_hold_reason = None

        if self.config.dry_run:
            self.logger.emit(
                "dry_run_action",
                action=action.kind,
                priority=action.priority,
                reason=action.reason,
                payload=action.payload,
                details=action.details,
                host=host.to_summary(),
            )
            return None

        resp = self._dispatch_action(action)
        done_now = self._clock()
        result_summary = self.policy.on_action_result(done_now, action, resp)
        event_name = _ACTION_EVENT_MAP.get(action.kind, "action_result")
        self.logger.emit(
            event_name,
            **result_summary,
            reason=action.reason,
            payload=action.payload,
            response=resp.data,
            elapsed_ms=round(resp.elapsed_ms, 2),
            host=host.to_summary(),
        )
        if (
            action.kind == "ram_mid_grow"
            and isinstance(resp.data, dict)
            and resp.data.get("reason") == "child_exit"
        ):
            fault = self.child_process.check_engine_log_fault() if self.child_process is not None else None
            return self._trigger_fault_86(
                exit_code=EXIT_CODE_RAM_GROW_FAULT,
                fault=fault,
                trigger="grow_response_child_exit",
            )
        return None

    def _sleep_interruptible(self, duration_s: float) -> None:
        if duration_s <= 0.0:
            return
        deadline = self._clock() + duration_s
        while not self.stop_event.is_set():
            rem = deadline - self._clock()
            if rem <= 0.0:
                break
            self.stop_event.wait(timeout=min(0.1, rem))

    def run(self, *, max_ticks: int | None = None, install_signals: bool = True) -> int:
        """Run the control loop until child/target exits, stop_event is set, or max_ticks reached."""
        self._loop_started_at = self._clock()
        self.logger.emit(
            "governor_start",
            mode=self.mode,
            url=self.client.base_url,
            is_loopback=self.client.is_loopback,
            auth_enabled=self.auth_enabled,
            dry_run=self.config.dry_run,
            interval_s=self.config.interval_s,
            child_pid=self.child_process.pid if self.child_process else None,
            watch_pid=self.pid_watcher.pid if self.pid_watcher else None,
        )

        prev_handlers: dict[int, Any] = {}
        if install_signals and threading.current_thread() is threading.main_thread():
            def _on_signal(_signum: int, _frame: Any) -> None:
                self.stop_event.set()

            for sig_name in ("SIGINT", "SIGTERM"):
                sig = getattr(signal, sig_name, None)
                if sig is not None:
                    try:
                        prev_handlers[sig] = signal.getsignal(sig)
                        signal.signal(sig, _on_signal)
                    except (OSError, ValueError):
                        pass

        exit_code = 0
        ticks = 0
        try:
            while not self.stop_event.is_set():
                tick_start = self._clock()
                rc = self.step_once()
                if rc is not None:
                    exit_code = rc
                    break
                ticks += 1
                if max_ticks is not None and ticks >= max_ticks:
                    break
                elapsed = self._clock() - tick_start
                self._sleep_interruptible(self.config.interval_s - elapsed)
        except KeyboardInterrupt:
            self.stop_event.set()
        finally:
            for sig, handler in prev_handlers.items():
                try:
                    signal.signal(sig, handler)
                except (OSError, ValueError):
                    pass

            if self.child_process is not None and not self._child_handled and self.child_process.poll() is None:
                self.child_process.terminate_tree()
                self.logger.emit(
                    "engine_exit",
                    mode=self.mode,
                    pid=self.child_process.pid,
                    exit_code=self.child_process.poll(),
                    terminated_by_governor=True,
                )
            elif self.child_process is not None:
                self.child_process.close()

            if self.pid_watcher is not None:
                self.pid_watcher.close()

        return exit_code
