"""Real Windows Job Object, PID watcher, and exit code 86 diagnostic tests."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from basalt_flex_governor.client import BasaltClient
from basalt_flex_governor.config import GovernorConfig
from basalt_flex_governor.loop import GovernorLoop, JsonlLogger
from basalt_flex_governor.policy import PolicyEngine
from basalt_flex_governor.process_win import (
    EXIT_CODE_RAM_GROW_FAULT,
    ManagedProcess,
    PidWatcher,
    format_exit_86_diagnostic,
    inspect_engine_log_for_fault,
    parse_engine_exited_86,
    parse_engine_log_path,
    parse_ram_grow_fault,
)
from basalt_flex_governor.sensors import HostSample, HostSensorProbe


class _DummyMem:
    def read(self):
        return (16000.0, 32768.0, 20000.0, 40960.0, time.monotonic())


class _DummyNvml:
    available = False
    load_error = "stub"

    def read(self):
        return None

    def close(self) -> None:
        pass


class TestProcessWin(unittest.TestCase):
    def test_parse_ram_grow_fault_and_diagnostic_format(self) -> None:
        parsed = parse_ram_grow_fault("2026-01-01 RAM_GROW_FAULT stage=post_publish code=12\n")
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.stage, "post_publish")
        self.assertEqual(parsed.code, 12)
        self.assertIsNone(parse_ram_grow_fault("normal engine log line"))

        sample = HostSample(
            ram_free_mib=12000.0,
            ram_total_mib=32768.0,
            commit_free_mib=15000.0,
            commit_limit_mib=40960.0,
            vram_free_mib=3000.0,
            vram_total_mib=12288.0,
            vram_source="nvml",
            ram_started_at=10.0,
            vram_started_at=10.0,
        )
        text = format_exit_86_diagnostic(
            exit_code=86,
            fault_info=parsed,
            last_grow_ticket={"engine_id": "99.1", "request_epoch": 3, "slot_epoch": 4, "delta_mib": 64},
            last_host_sample=sample,
        )
        self.assertIn("exit code 86", text)
        self.assertIn("stage=post_publish code=12", text)
        self.assertIn("engine_id=99.1", text)
        self.assertIn("NOT auto-restart", text)

    @unittest.skipUnless(sys.platform == "win32", "Windows-only Job Object tree termination test")
    def test_real_windows_job_object_kills_grandchild_on_close(self) -> None:
        # Child spawns a long-sleeping grandchild and prints its PID on stdout.
        child_script = (
            "import subprocess, sys, time; "
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            "print(f'GRANDCHILD_PID={gc.pid}', flush=True); "
            "time.sleep(60)"
        )
        grandchild_pid_holder: list[int] = []
        ready_evt = threading.Event()

        def on_stdout(line: str) -> None:
            if line.startswith("GRANDCHILD_PID="):
                grandchild_pid_holder.append(int(line.split("=", 1)[1].strip()))
                ready_evt.set()

        managed = ManagedProcess(
            [sys.executable, "-c", child_script],
            on_stdout_line=on_stdout,
            forward_output=False,
        )
        gc_watcher: PidWatcher | None = None
        try:
            self.assertTrue(ready_evt.wait(timeout=10.0), "grandchild PID was not reported in time")
            gc_pid = grandchild_pid_holder[0]
            gc_watcher = PidWatcher(gc_pid)
            self.assertTrue(gc_watcher.is_alive())

            # Closing/terminating ManagedProcess closes the Job Object (KILL_ON_JOB_CLOSE),
            # which must terminate both child and grandchild with zero leftovers.
            managed.terminate_tree(grace_s=0.5)

            deadline = time.monotonic() + 5.0
            while gc_watcher.is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertFalse(gc_watcher.is_alive(), f"grandchild PID {gc_pid} survived Job Object close")
            self.assertIsNotNone(managed.poll())
        finally:
            if gc_watcher is not None:
                if gc_watcher.is_alive():
                    subprocess.run(
                        ["taskkill", "/PID", str(gc_watcher.pid), "/F"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                gc_watcher.close()
            managed.terminate_tree(grace_s=0.2)

    @unittest.skipUnless(sys.platform == "win32", "Windows-only PID watcher test")
    def test_pid_watcher_monitors_exit_without_killing_target(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            watcher = PidWatcher(proc.pid)
            self.assertTrue(watcher.is_alive())
            self.assertIsNone(watcher.exit_code())
            # Closing the watcher must NOT terminate the target process.
            watcher.close()
            time.sleep(0.1)
            self.assertIsNone(proc.poll())

            # Re-attach and verify exit code propagation once the target terminates.
            with PidWatcher(proc.pid) as watcher2:
                proc.terminate()
                proc.wait(timeout=5.0)
                deadline = time.monotonic() + 3.0
                while watcher2.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(watcher2.is_alive())
                self.assertIsNotNone(watcher2.exit_code())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3.0)

    def test_exit_code_86_diagnostic_and_propagation_in_loop(self) -> None:
        fault_script = (
            "import sys, time; "
            "time.sleep(0.1); "
            "sys.stderr.write('RAM_GROW_FAULT stage=dma_sync code=42\\n'); "
            "sys.stderr.flush(); "
            "sys.exit(86)"
        )
        managed = ManagedProcess([sys.executable, "-c", fault_script], forward_output=False)
        stderr_buf = io.StringIO()
        cfg = GovernorConfig(interval_s=0.05)
        policy = PolicyEngine(cfg)
        policy.last_grow_ticket = {"engine_id": "42.1", "request_epoch": 5, "slot_epoch": 6, "delta_mib": 64}
        probe = HostSensorProbe(memory_reader=_DummyMem(), nvml_reader=_DummyNvml())
        client = BasaltClient("http://127.0.0.1:1", timeout_s=0.2)

        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "fault86.jsonl"
            with JsonlLogger(log_path) as logger:
                loop = GovernorLoop(
                    config=cfg,
                    client=client,
                    probe=probe,
                    policy=policy,
                    logger=logger,
                    mode="run",
                    auth_enabled=True,
                    child_process=managed,
                    stderr=stderr_buf,
                )
                rc = loop.run(install_signals=False)

            self.assertEqual(rc, EXIT_CODE_RAM_GROW_FAULT)
            diag = stderr_buf.getvalue()
            self.assertIn("RAM_GROW_FAULT", diag)
            self.assertIn("stage=dma_sync code=42", diag)
            self.assertIn("engine_id=42.1", diag)

            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            fault_events = [e for e in events if e["event"] == "ram_grow_fault_86"]
            self.assertEqual(len(fault_events), 1)
            self.assertEqual(fault_events[0]["fault_stage"], "dma_sync")
            self.assertEqual(fault_events[0]["fault_code"], 42)
            self.assertFalse(fault_events[0]["auto_restart"])

    def test_engine_log_inspection_respects_start_offset_and_parsers(self) -> None:
        self.assertEqual(parse_engine_log_path("[server] engine log: ./logs/engine.log\n"), "./logs/engine.log")
        self.assertIsNone(parse_engine_log_path("[server] ready http://127.0.0.1:8080/v1"))
        self.assertTrue(parse_engine_exited_86("[server] warning: the engine exited (code 86), restarting"))
        self.assertFalse(parse_engine_exited_86("[server] warning: the engine exited (code 1)"))

        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "engine.log"
            old_line = "12-18 10:00:00 RAM_GROW_FAULT stage=stale_old code=1\n"
            log_file.write_text(old_line, encoding="utf-8")
            start_offset = log_file.stat().st_size

            # Pre-existing fault before start_offset must be ignored
            self.assertIsNone(inspect_engine_log_for_fault(log_file, start_offset=start_offset))

            # Append new fault after start_offset -> must be detected
            with log_file.open("a", encoding="utf-8") as fp:
                fp.write("12-19 10:05:00 RAM_GROW_FAULT stage=publish code=5\n")
            found = inspect_engine_log_for_fault(log_file, start_offset=start_offset)
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found.stage, "publish")
            self.assertEqual(found.code, 5)

            # Missing file returns None safely
            self.assertIsNone(inspect_engine_log_for_fault(Path(tmp) / "nonexistent.log", start_offset=0))

    def test_g5_close_swallows_timeout_expired_and_preserves_exit_86(self) -> None:
        from unittest.mock import patch

        fault_script = (
            "import sys; "
            "sys.stderr.write('RAM_GROW_FAULT stage=close_test code=7\\n'); "
            "sys.stderr.flush(); "
            "sys.exit(86)"
        )
        managed = ManagedProcess([sys.executable, "-B", "-c", fault_script], forward_output=False)
        managed.wait(timeout=5.0)
        # Simulate proc.poll() returning None and proc.wait() raising TimeoutExpired during close()
        with patch.object(managed.proc, "poll", return_value=None), \
                patch.object(managed.proc, "wait", side_effect=subprocess.TimeoutExpired("child", 2.0)):
            managed.close()  # Must not raise

        # Also verify loop.run() preserves exit code 86 even when close() encounters TimeoutExpired
        managed2 = ManagedProcess([sys.executable, "-B", "-c", fault_script], forward_output=False)
        managed2.wait(timeout=5.0)
        cfg = GovernorConfig(interval_s=0.05)
        probe = HostSensorProbe(memory_reader=_DummyMem(), nvml_reader=_DummyNvml())
        client = BasaltClient("http://127.0.0.1:1", timeout_s=0.2)
        orig_wait = managed2.proc.wait
        with patch.object(managed2.proc, "wait", side_effect=subprocess.TimeoutExpired("child", 2.0)):
            with JsonlLogger(None) as logger:
                loop = GovernorLoop(
                    config=cfg,
                    client=client,
                    probe=probe,
                    policy=PolicyEngine(cfg),
                    logger=logger,
                    mode="run",
                    auth_enabled=True,
                    child_process=managed2,
                    stderr=io.StringIO(),
                )
                rc = loop.run(install_signals=False)
        managed2.proc.wait = orig_wait
        self.assertEqual(rc, EXIT_CODE_RAM_GROW_FAULT)

    def test_g6_engine_log_cursor_detects_fault_preceding_16kib_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_file = Path(tmp) / "engine.log"
            log_file.write_text("initial line\n", encoding="utf-8")
            child = ManagedProcess([sys.executable, "-B", "-c", "print('ok')"], forward_output=False)
            self.addCleanup(child.close)
            child.wait(timeout=5.0)
            child._record_line_signals(f"[server] engine log: {log_file}")
            start_off = child.engine_log_info[1]
            self.assertGreater(start_off, 0)

            # Append >16 KiB in a single tick: fault near the front, >16 KiB of normal log lines after it
            noise = ("12-20 00:00:00 normal info log line padding 0123456789abcdef\n") * 300
            self.assertGreater(len(noise.encode("utf-8")), 16384)
            with log_file.open("a", encoding="utf-8") as fp:
                fp.write("12-20 00:00:00 RAM_GROW_FAULT stage=cursor_check code=19\n")
                fp.write(noise)

            found = child.check_engine_log_fault()
            self.assertIsNotNone(found)
            assert found is not None
            self.assertEqual(found.stage, "cursor_check")
            self.assertEqual(found.code, 19)
            self.assertGreater(child.engine_log_info[1], start_off + 16384)


if __name__ == "__main__":
    unittest.main()
