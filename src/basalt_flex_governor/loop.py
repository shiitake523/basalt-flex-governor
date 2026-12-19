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
from basalt_flex_governor.sensors import HostSample, HostSensorProbe, _is_fresh


class JsonlLogger:
    """Append-only UTF-8 / LF JSONL event writer."""

    def __init__(self, path: str | Path | None, *, secret: str | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self._secret = secret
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
            if self._secret:
                record = self._redact(record)
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            self._fp.write(line + "\n")
            self._fp.flush()
        return record

    def _redact(self, value: Any) -> Any:
        if isinstance(value, str) and self._secret:
            return value.replace(self._secret, "***")
        if isinstance(value, dict):
            return {self._redact(k): self._redact(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self._redact(v) for v in value]
        return value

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
        if isinstance(client, BasaltClient):
            client.before_post = self._can_post

        self.last_host_sample: HostSample | None = None
        self._engine_ready_emitted = False
        self._loop_started_at: float | None = None
        self._startup_wall_started_at: float | None = None
        self._child_handled = False
        self._worker: threading.Thread | None = None
        self._outcome: tuple[Action, HttpResponse, HostSample] | None = None
        self._death_key = None
        self._dead_engine = None
        self._was_loaded = False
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
            fault = self.child_process.check_engine_log_fault() or self.child_process.fault_info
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
        if isinstance(getattr(self.client, "api_key", None), str) and self.client.api_key:
            msg = msg.replace(self.client.api_key, "***")
        self._stderr.write(msg + "\n")
        self._stderr.flush()
        if self.child_process is not None:
            self.child_process.terminate_tree()
            self._child_handled = True
        return EXIT_CODE_RAM_GROW_FAULT

    def _check_startup_timeout(self, now: float, *, loading: bool = False) -> int | None:
        if self.mode != "run" or self._engine_ready_emitted:
            return None
        if self._startup_wall_started_at is None:
            self._startup_wall_started_at = now
        total_elapsed = now - self._startup_wall_started_at
        if total_elapsed >= self.config.startup_load_timeout_s:
            self.logger.emit(
                "startup_load_timeout",
                mode=self.mode,
                elapsed_s=round(total_elapsed, 3),
                startup_load_timeout_s=self.config.startup_load_timeout_s,
                url=self.client.base_url,
            )
            self._stderr.write(
                f"[governor] error: engine exceeded total startup/load timeout of "
                f"{self.config.startup_load_timeout_s}s (url={self.client.base_url}); terminating child tree.\n"
            )
            self._stderr.flush()
            if self.child_process is not None:
                self.child_process.terminate_tree()
                self._child_handled = True
            return 1
        if loading:
            # Defer startup timeout while the engine actively reports loading=True
            # (bounded overall by startup_load_timeout_s).
            self._loop_started_at = now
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
        detected_out, fault = self._fault_evidence()
        if rc == EXIT_CODE_RAM_GROW_FAULT or detected_out:
            return self._trigger_fault_86(exit_code=rc, fault=fault, trigger="child_process_exit")

        self.logger.emit("engine_exit", mode=self.mode, pid=self.child_process.pid, exit_code=rc)
        return rc

    def _fault_evidence(self) -> tuple[bool, RamGrowFaultInfo | None]:
        child = self.child_process
        if child is None:
            return False, None
        deadline = time.monotonic() + 0.5
        while True:
            detected, fault = child.detect_output_fault()
            fault = fault or child.check_engine_log_fault()
            if detected or fault or child.poll() == EXIT_CODE_RAM_GROW_FAULT:
                return True, fault
            if time.monotonic() >= deadline or self.stop_event.wait(0.05):
                return False, None

    def _death_notice(self, ticket: dict) -> int | None:
        key = (ticket.get("engine_id"), ticket.get("id"))
        if key == self._death_key:
            return None
        self._death_key = key
        detected, fault = self._fault_evidence()
        if detected:
            return self._trigger_fault_86(exit_code=86, fault=fault, trigger="engine_death")
        self._dead_engine = ticket.get("engine_id") or self.policy.last_engine_id
        self.logger.emit("engine_child_exit_unconfirmed", engine_id=self._dead_engine)
        return None

    def _check_process_liveness(self) -> int | None:
        if self.child_process is not None:
            rc = self.child_process.poll()
            if rc is not None:
                return self._handle_child_exit(rc)
            detected_out, fault = self.child_process.detect_output_fault()
            if not detected_out and self._engine_ready_emitted:
                fault = self.child_process.check_engine_log_fault()
                detected_out = fault is not None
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

    def _can_post(self) -> bool:
        return ((self.child_process is None or self.child_process.poll() is None)
                and (self.pid_watcher is None or self.pid_watcher.is_alive())
                and not self.stop_event.is_set())

    def _fresh(self, host: HostSample, started: float, action: Action) -> bool:
        now = self._clock()
        return (_is_fresh(started, now, self.config.status_fresh_ms)
                and host.validate(now, self.config.fresh_ms, require_vram=action.priority in ("P1", "P3"))[0])

    def _post_grow(self, action: Action, host: HostSample, started: float) -> None:
        # Only the main thread owns policy and log state. Publish after the HTTP call.
        if not self._fresh(host, started, action) or not self._can_post():
            return
        try:
            resp = self._dispatch_action(action)
        except Exception:
            resp = HttpResponse(0, None, "", "worker_error", self._clock(), 0)
        if resp.error != "post_cancelled":
            self._outcome = action, resp, host

    def _events(self) -> None:
        while self.policy.events:
            name, fields = self.policy.events.popleft()
            self.logger.emit(name, **fields)

    def _record(self, action: Action, resp: HttpResponse, host: HostSample) -> int | None:
        summary = self.policy.on_action_result(self._clock(), action, resp)
        self._events()
        self.logger.emit(_ACTION_EVENT_MAP[action.kind], **summary, reason=action.reason,
                         payload=action.payload, response=resp.data,
                         elapsed_ms=round(resp.elapsed_ms, 2), host=host.to_summary())
        if action.kind == "ram_mid_grow" and resp.data and resp.data.get("reason") == "child_exit":
            return self._death_notice({**resp.data, **action.payload})
        return None

    def _collect_grow(self) -> int | None:
        if self._worker is None or self._worker.is_alive():
            return None
        self._worker.join()
        self._worker = None
        result, self._outcome = self._outcome, None
        if result is None:
            self._emit_hold(self._clock(), "grow_cancelled_before_send")
        else:
            if result[0].payload["engine_id"] == self.policy.last_engine_id:
                return self._record(*result)
            self.logger.emit("obsolete_grow_result", engine_id=result[0].payload["engine_id"])
        return None

    def step_once(self) -> int | None:
        """Execute one control tick. Returns an integer exit code if the loop should stop."""
        exit_rc = self._check_process_liveness()
        if exit_rc is not None:
            return exit_rc

        now = self._clock()
        if self._loop_started_at is None:
            self._loop_started_at = now
        if self._startup_wall_started_at is None:
            self._startup_wall_started_at = now

        if self.mode == "run" and (self.child_process is None or not self.child_process.ready.is_set()):
            self.policy.interrupt_observation()
            return self._check_startup_timeout(now)
        rc = self._collect_grow()
        if rc is not None or self.stop_event.is_set():
            return rc
        status_resp = self.client.get_status()
        if status_resp.status_code != 200 or not status_resp.ok or status_resp.data is None:
            self.policy.interrupt_observation()
            reason = f"status_unavailable:http_{status_resp.status_code}:{status_resp.error or 'error'}"
            self._emit_hold(now, reason)
            return self._check_startup_timeout(self._clock())

        status = status_resp.data
        ram = status.get("ram") if isinstance(status.get("ram"), dict) else {}

        if not _is_fresh(status_resp.started_at, self._clock(), self.config.status_fresh_ms):
            self.policy.interrupt_observation()
            self._emit_hold(now, "status_stale")
            return self._check_startup_timeout(self._clock())
        last_grow = ram.get("last_grow")
        loaded = status.get("loaded") is True and status.get("loading") is False
        if isinstance(last_grow, dict) and last_grow.get("reason") == "child_exit":
            rc = self._death_notice({"engine_id": ram.get("engine_id"), **last_grow})
            if rc is not None:
                return rc
        elif self._was_loaded and status.get("loaded") is False:
            detected, fault = self._fault_evidence()
            if detected:
                return self._trigger_fault_86(exit_code=86, fault=fault, trigger="loaded_false")
        self._was_loaded = loaded
        if self._dead_engine and self._dead_engine == ram.get("engine_id"):
            self.policy.interrupt_observation()
            self._emit_hold(now, "await_engine_change")
            return self._check_startup_timeout(self._clock())
        if not self._engine_ready_emitted and loaded and isinstance(ram.get("engine_id"), str) and ram["engine_id"]:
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
        timeout_rc = self._check_startup_timeout(self._clock(), loading=status.get("loading") is True)
        if timeout_rc is not None:
            return timeout_rc

        host = self.probe.sample(status=status, status_started_at=status_resp.started_at)
        self.last_host_sample = host
        eval_now = self._clock()

        if not _is_fresh(status_resp.started_at, eval_now, self.config.status_fresh_ms):
            self.policy.interrupt_observation()
            self._emit_hold(eval_now, "status_stale")
            return None
        action = self.policy.evaluate(
            eval_now,
            host,
            status,
            auth_enabled=self.auth_enabled,
            is_loopback=self.client.is_loopback,
            pending_grow=self._worker is not None,
        )
        self._events()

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

        if not self._fresh(host, status_resp.started_at, action) or not self._can_post():
            self.policy.interrupt_observation()
            self._emit_hold(self._clock(), "cancelled_before_send")
            return None
        if action.kind == "ram_mid_grow":
            self.policy.last_grow_ticket = dict(action.payload)
            self._worker = threading.Thread(target=self._post_grow, name="gov-grow", daemon=True,
                                            args=(action, host, status_resp.started_at))
            self._worker.start()
            return None
        resp = self._dispatch_action(action)
        if resp.error == "post_cancelled":
            return None
        return self._record(action, resp, host)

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
        self._startup_wall_started_at = self._loop_started_at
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
            self.stop_event.set()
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
