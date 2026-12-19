"""Counterexamples to the first milestone's control and lifecycle assumptions."""
from __future__ import annotations

import ctypes
import http.client
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

from basalt_flex_governor.cli import detect_loopback_url_from_line, main, resolve_run_auth, write_restricted_key_file
from basalt_flex_governor.doctor import run_doctor
from basalt_flex_governor.client import BasaltClient, is_loopback_url
from basalt_flex_governor.config import GovernorConfig
from basalt_flex_governor.loop import GovernorLoop, JsonlLogger
from basalt_flex_governor.policy import PolicyEngine
from basalt_flex_governor.process_win import ManagedProcess, WindowsJobObject
from test_e2e_mock import _MemAdapter, _MutableSensors, _NvmlAdapter, _StatefulMockBasalt
from basalt_flex_governor.sensors import HostSensorProbe, NvmlReader
from test_policy import _make_host, _make_status, _resp


def tick(policy, status, now=100.0, **sensors):
    return policy.evaluate(now, _make_host(now, **sensors), status, auth_enabled=True, is_loopback=True)


class SafetyPolicy(unittest.TestCase):
    def test_missing_or_corrupt_status(self):
        for flight in (0, 1):
            for key in ("ram_resident_mib", "ram_fixed_mib", "ram_dynamic_mib", "ram_stranded_mib",
                        "ram_pending_free_mib", "grow_reserved_mib", "ram_ssd_experts"):
                for value in (None, False, -1, "false", 0.5):
                    st = _make_status(in_flight=flight)
                    if value is None:
                        del st["ram"][key]
                    else:
                        st["ram"][key] = value
                    action = tick(PolicyEngine(GovernorConfig()), st)
                    self.assertEqual(action.reason, "missing_or_invalid_ram_field:" + key)
            st = _make_status(in_flight=flight)
            for group in (st, st["ram"], st["vram"]):
                for k, val in list(group.items()):
                    if type(val) is bool:
                        group[k] = "false"
                        self.assertEqual(tick(PolicyEngine(GovernorConfig()), st).priority, "HOLD", k)
                        group[k] = val
            st["ram"]["ram_fixed_mib"] = 9999
            self.assertEqual(tick(PolicyEngine(GovernorConfig()), st).reason, "inconsistent_ram_bounds")

    def test_ticket_id_and_expiry(self):
        for expected in (None, 2):
            p = PolicyEngine(GovernorConfig())
            st = _make_status(in_flight=1, last_grow={"id": 1})
            a = tick(p, st)
            last = {**a.payload, "id": 1, "status": "refused"}
            st["ram"]["last_grow"] = last
            resp = _resp(503, {"id": 2, "status": "unknown"}) if expected else _resp(0, error="timeout")
            p.on_action_result(100, a, resp)
            self.assertEqual(p.unknown_lock["expected_id"], expected)
            self.assertEqual(tick(p, st, 140).reason, "unknown_grow_lock")
            st["activity"]["in_flight"] = 0
            if expected:
                self.assertEqual(tick(p, st, 141).reason, "unknown_grow_lock")
                last["id"] = 2
                last["slot_epoch"] += 1
                self.assertEqual(tick(p, st, 142).reason, "unknown_grow_lock")
                last["slot_epoch"] -= 1
                tick(p, st, 143)
            else:
                st["ram"]["grow_reserved_mib"] = 386
                self.assertEqual(tick(p, st, 141).reason, "unknown_grow_lock")
                st["ram"]["grow_reserved_mib"] = 0
                tick(p, st, 142)
                self.assertEqual(p.events[0][0], "unknown_expired_cleared")
            self.assertIsNone(p.unknown_lock)

    def test_expiry_requires_35_seconds_and_changed_epoch(self):
        p = PolicyEngine(GovernorConfig())
        st = _make_status(in_flight=1)
        p.on_action_result(100, tick(p, st), _resp(0, error="timeout"))
        st["ram"]["request_epoch"] += 1
        self.assertEqual(tick(p, st, 134.99).reason, "unknown_grow_lock")
        self.assertEqual(tick(p, st, 135).priority, "P3")

    def test_direct_nvml_only(self):
        for guard in (False, True):
            p = PolicyEngine(GovernorConfig(enable_vram_guard=guard, vram_low_consecutive_ticks=1))
            host = replace(_make_host(vram_free=500 if guard else 4096), vram_source="status_fallback")
            a = p.evaluate(100, host, _make_status(in_flight=int(not guard)), auth_enabled=True, is_loopback=True)
            self.assertEqual(a.priority, "HOLD")

    def test_pending_vram_success_and_error(self):
        for error in (None, "refused"):
            p = PolicyEngine(GovernorConfig(enable_vram_guard=True, vram_low_consecutive_ticks=1))
            st = _make_status()
            a = tick(p, st, vram_free=200)
            p.on_action_result(100, a, _resp(202, {"status": "pending", "reserve_mib": 2048}))
            self.assertEqual(p.current_vram_reserve_mib, 1536)
            st["vram"]["pending"] = {"reserve_mib": 2048}
            self.assertEqual(tick(p, st, 101).priority, "HOLD")
            self.assertEqual(p.vram_requested_reserve_mib, 2048)
            st["vram"].update(pending=None, error=error, applied=None if error else {"reserve_mib": 2048})
            tick(p, st, 102)
            self.assertIsNone(p.vram_requested_reserve_mib)
            self.assertEqual(p.current_vram_reserve_mib, 1536 if error else 2048)
            if error:
                self.assertGreater(p.vram_backoff_until, 102)
                self.assertEqual(p.events[0][0], "vram_resize_error")
        p.on_action_result(120, a, _resp(400, {"error": {"partial": True}}))
        self.assertEqual(p.events[-1][1]["reason"], "partial")

    def test_width_and_pressure(self):
        with self.assertRaises(ValueError):
            GovernorConfig(mid_grow_width_mib=128)
        with self.assertRaises(ValueError):
            GovernorConfig(ram_shrink_trigger_mib=9000, ram_idle_grow_floor_mib=10000)
        for width in (0, 128):
            p = PolicyEngine(GovernorConfig(wide_width_mib=width))
            st = _make_status(in_flight=1, grow_widths=[128])
            self.assertEqual(tick(p, st).priority, "HOLD")
            self.assertEqual(tick(p, st, ram_free=2000).reason, "p0_pressure_active")
            self.assertEqual(tick(p, st, ram_free=2000).priority, "P0")

    def test_backoff_saturates_and_engine_resets(self):
        p = PolicyEngine(GovernorConfig())
        a = tick(p, _make_status(in_flight=1))
        for i in range(1100):
            summary = p.on_action_result(100 + 121 * i, a, _resp(409, {"status": "busy"}))
        self.assertEqual(summary["backoff_s"], 120)
        p.io_history.append((100, 64))
        p.shrink_cooldown_until = 200
        self.assertEqual(tick(p, _make_status(engine_id="new"), 101).reason, "shrink_cooldown")
        self.assertFalse(p.io_history)
        self.assertIsNone(p.last_grow_ticket)
        self.assertEqual(p.mid_grow_backoff_level, 0)

    def test_invalid_reply_and_interrupted_pressure(self):
        for resp in (_resp(200, {}), _resp(200, {"status": "applied"}), _resp(200, error="empty_body")):
            p = PolicyEngine(GovernorConfig())
            st = _make_status(in_flight=1)
            p.on_action_result(100, tick(p, st), resp)
            self.assertIsNotNone(p.unknown_lock)
            tick(p, st, 101, ram_free=1000)
            tick(p, st, 102, ram_age_s=5)
            self.assertEqual(tick(p, st, 103, ram_free=1000).priority, "HOLD")
            shrink = tick(p, st, 104, ram_free=1000)
            self.assertEqual(shrink.priority, "P0")
            p.on_action_result(104, shrink, _resp(504))
            self.assertEqual(p.shrink_cooldown_until, 164)


class BoundaryTests(unittest.TestCase):
    def test_origin_and_redirect(self):
        for host in ("localhost:99999", "localhost:bad", "user@localhost:80", "localhost:0",
                     "localhost?x", "localhost#", "localhost/other", "localhost:"):
            self.assertFalse(is_loopback_url("http://" + host))
        for line in ("prefix [server] ready http://localhost/v1", "[server] ready http://localhost/other"):
            self.assertIsNone(detect_loopback_url_from_line(line))
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                calls.append(self.path)
                self.send_response(302 if self.path != "/redirect" else 200)
                self.send_header("Location", "/redirect")
                self.end_headers()

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                c = BasaltClient(f"http://127.0.0.1:{server.server_port}", api_key="example")
                self.assertEqual(c.get_status().status_code, 302)
                self.assertEqual(calls, ["/v1/status"])
                with patch.object(c._opener, "open", side_effect=http.client.IncompleteRead(b"")):
                    self.assertEqual(c.get_status().status_code, 0)
            finally:
                server.shutdown()
                thread.join()

    def test_create_new_and_key_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_restricted_key_file(Path(tmp) / "new.key", "example")
            with self.assertRaises(FileExistsError):
                write_restricted_key_file(path, "second")
            self.assertEqual(path.read_text().strip(), "example")
            with self.assertRaises(ValueError):
                resolve_run_auth(child_cmd=["serve", "--api-key-file", str(path)], cli_api_key=None,
                                 auto_api_key=False, write_key_file=None, env={"BASALT_API_KEY": "other"})

    @unittest.skipUnless(sys.platform == "win32", "Windows security descriptor")
    def test_actual_protected_dacl(self):
        from basalt_flex_governor.win_native import adv, current_sid, _free
        with tempfile.TemporaryDirectory() as tmp:
            path = write_restricted_key_file(Path(tmp) / "test.key", "dummy")
            sd = ctypes.c_void_p()
            text = ctypes.c_wchar_p()
            self.assertEqual(adv.GetNamedSecurityInfoW(str(path), 1, 4, None, None, None, None, ctypes.byref(sd)), 0)
            try:
                self.assertTrue(adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                    sd, 1, 4, ctypes.byref(text), None))
                self.assertEqual(text.value, f"D:P(A;;FA;;;{current_sid()})")
            finally:
                _free(text)
                _free(sd)

    @unittest.skipUnless(sys.platform == "win32", "Windows suspended process")
    def test_failed_assignment_reaps_before_close(self):
        from basalt_flex_governor.win_native import win
        terminated = []

        def terminate(handle, rc):
            real(handle, rc)
            terminated.append(win.WaitForSingleObject(handle, 2000))

        real = win.TerminateProcess
        with patch.object(WindowsJobObject, "assign_process_handle", side_effect=OSError("assignment")), \
                patch.object(win, "TerminateProcess", side_effect=terminate), \
                patch("basalt_flex_governor.win_native._resume") as resume:
            with self.assertRaises(OSError):
                ManagedProcess([sys.executable, "-B", "-c", "import time; time.sleep(5)"])
            resume.assert_not_called()
        self.assertEqual(terminated, [0])

    @unittest.skipUnless(sys.platform == "win32", "Windows error paths")
    def test_failed_write_removes_only_new_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "export.key"
            with patch("basalt_flex_governor.win_native._write", side_effect=OSError("write failed")):
                with self.assertRaises(OSError):
                    write_restricted_key_file(path, "example")
            self.assertFalse(path.exists())

    @unittest.skipUnless(sys.platform == "win32", "Windows error paths")
    def test_resume_failure_terminates_suspended_process(self):
        from basalt_flex_governor.win_native import win
        with patch("basalt_flex_governor.win_native._resume", return_value=0xffffffff), \
                patch.object(win, "TerminateProcess", wraps=win.TerminateProcess) as terminate:
            with self.assertRaises(OSError):
                ManagedProcess([sys.executable, "-B", "-c", "import time;time.sleep(5)"])
            terminate.assert_called_once()

    def test_rotation_and_redaction(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()) as output:
            path = Path(tmp) / "engine.log"
            path.write_text("RAM_GROW_FAULT stage=old code=1" + " " * 512)
            child = ManagedProcess([sys.executable, "-B", "-c", "print('dummy-key')"], secret="dummy-key")
            self.addCleanup(child.close)
            child.wait(timeout=5)
            self.assertNotIn("dummy-key", output.getvalue())
            child._record_line_signals(f"[server] engine log: {path}")
            path.rename(path.with_suffix(".log.1"))
            path.write_text("normal\\n")
            self.assertIsNone(child.check_engine_log_fault())
            path.write_text("RAM_GROW_FAULT stage=new code=12\\n")
            self.assertEqual(child.check_engine_log_fault().stage, "new")

class LoopSafety(unittest.TestCase):
    def setUp(self):
        self.status = _make_status(in_flight=1)
        self.client = Mock(is_loopback=True)
        self.client.get_status.return_value = replace(_resp(200, self.status), started_at=100.0)
        self.cfg = GovernorConfig()
        self.log = Mock()
        self.probe = Mock()
        self.probe.sample.return_value = _make_host()

    def make_loop(self, child=None):
        return GovernorLoop(config=self.cfg, client=self.client, policy=PolicyEngine(self.cfg),
                            probe=self.probe, logger=self.log, mode="run" if child else "attach",
                            child_process=child, clock=lambda: 100.0, auth_enabled=True, stderr=io.StringIO())

    def test_child_exit_one_does_not_kill_server(self):
        code = ("import subprocess,sys,time; "
                "p=subprocess.run([sys.executable,'-B','-c','import sys;sys.exit(1)']); "
                "print(p.returncode,flush=True); time.sleep(10)")
        observed = threading.Event()
        child = ManagedProcess([sys.executable, "-B", "-c", code], forward_output=False,
                               on_stdout_line=lambda line: observed.set() if line.strip() == "1" else None)
        self.addCleanup(child.terminate_tree)
        self.assertTrue(observed.wait(5))
        loop = self.make_loop(child)
        loop.step_once()
        self.client.get_status.assert_not_called()
        child.ready.set()
        self.status["ram"]["last_grow"] = {"status": "unknown", "reason": "child_exit",
                                           "engine_id": self.status["ram"]["engine_id"], "id": 1}
        self.assertIsNone(loop.step_once())
        self.assertIsNone(child.poll())
        self.log.emit.assert_any_call("engine_child_exit_unconfirmed", engine_id=self.status["ram"]["engine_id"])
        self.client.post_ram_grow.assert_not_called()
        child._record_line_signals("[server] warning: the engine exited (code 86)")
        self.assertEqual(loop.step_once(), 86)
        self.assertIsNotNone(child.poll())

    def test_exit_code_without_stderr(self):
        child = ManagedProcess([sys.executable, "-B", "-c", "import sys;sys.exit(86)"])
        self.addCleanup(child.close)
        self.assertEqual(child.wait(timeout=5), 86)
        self.assertEqual(self.make_loop(child).step_once(), 86)

    def test_delayed_code_86_without_log(self):
        child = ManagedProcess([sys.executable, "-B", "-c",
                                "import time;time.sleep(0.15);print('the engine exited (code 86)',flush=True);time.sleep(5)"],
                               forward_output=False)
        self.addCleanup(child.terminate_tree)
        child.ready.set()
        self.status["ram"]["last_grow"] = {"status": "unknown", "reason": "child_exit", "id": 1}
        self.assertEqual(self.make_loop(child).step_once(), 86)

    def test_stale_status_or_stop_never_posts(self):
        loop = self.make_loop()
        self.client.get_status.return_value = replace(_resp(200, self.status), started_at=98.0)
        loop.step_once()
        self.probe.sample.assert_not_called()
        self.client.get_status.return_value = replace(_resp(200, self.status), started_at=100.0)
        self.status["activity"]["in_flight"] = 0
        self.probe.sample.side_effect = lambda **kwargs: loop.stop_event.set() or _make_host()
        loop.step_once()
        self.client.post_ram_idle.assert_not_called()
        self.assertIsNone(loop._worker)

    def test_three_second_grow_does_not_block_emergency(self):
        server = _StatefulMockBasalt()
        self.addCleanup(server.close)
        server.grow_delay = 3.0
        server.in_flight = 1
        sensors = _MutableSensors()
        probe = HostSensorProbe(memory_reader=_MemAdapter(sensors), nvml_reader=_NvmlAdapter(sensors))
        loop = GovernorLoop(config=self.cfg, client=BasaltClient(server.url, api_key=server.api_key),
                            policy=PolicyEngine(self.cfg), probe=probe, logger=JsonlLogger(None),
                            mode="attach", auth_enabled=True)
        loop.step_once()
        self.assertTrue(server.grow_started.wait(1))
        worker = loop._worker
        start = time.monotonic()
        loop.step_once()
        sensors.ram_free = 2000
        loop.step_once()
        loop.step_once()
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertTrue(worker.is_alive())
        self.assertEqual([path for path, _ in server.posts], ["/v1/ram/grow", "/v1/ram"])
        self.assertEqual(set(server.posts[0][1]), {"engine_id", "request_epoch", "slot_epoch", "delta_mib"})
        self.assertEqual(set(server.posts[1][1]), {"engine_id", "mid_decode", "step_mib", "resident_budget_mib"})
        self.assertIs(server.posts[1][1]["mid_decode"], True)
        worker.join(5)
        self.assertFalse(worker.is_alive())
        loop.step_once()
        self.assertEqual(len(loop.policy.io_history), 1)

    def test_unconfirmed_grow_response_waits_for_engine_change(self):
        loop = self.make_loop()
        action = tick(loop.policy, self.status)
        response = _resp(503, {**action.payload, "id": 2, "reason": "child_exit", "status": "unknown"})
        self.assertIsNone(loop._record(action, response, _make_host()))
        self.assertIsNone(loop.step_once())
        self.assertIsNotNone(loop.policy.unknown_lock)
        self.assertIsNone(loop._worker)
        self.status["ram"]["engine_id"] = "new"
        self.status["activity"]["in_flight"] = 0
        self.client.post_ram_idle.return_value = _resp(409, {"status": "busy"})
        loop.step_once()
        self.assertIsNone(loop.policy.unknown_lock)
        self.client.post_ram_idle.assert_called_once()

    def test_stop_at_transport_boundary(self):
        opener = Mock()
        client = BasaltClient("http://localhost", opener=opener)
        client.before_post = lambda: False
        result = client.post_ram_idle(resident_budget_mib=1000, engine_id="1.1")
        self.assertEqual(result.error, "post_cancelled")
        opener.open.assert_not_called()

    def test_doctor_unloaded_and_cached(self):
        self.status["loaded"] = False
        self.probe.sample.return_value = replace(_make_host(), vram_source="status_fallback")
        self.probe.nvml_reader = None
        output = io.StringIO()
        with patch("basalt_flex_governor.doctor.time.monotonic", return_value=100):
            rc = run_doctor(url="http://localhost", api_key="example", config=self.cfg,
                            client=self.client, probe=self.probe, json_output=True, stdout=output)
        self.assertEqual(rc, 1)
        checks = json.loads(output.getvalue())["checks"]
        self.assertTrue(checks["http_reachable"])
        self.assertTrue(checks["host_ram_ok"])
        for k in ("engine_loaded", "nvml_vram_ok", "mid_grow_usable"):
            self.assertFalse(checks[k])

    def test_nvml_partial_init_cleanup(self):
        lib = Mock()
        lib.nvmlInit_v2.return_value = 0
        lib.nvmlDeviceGetHandleByIndex_v2.return_value = 1
        with patch("ctypes.CDLL", return_value=lib):
            reader = NvmlReader()
            self.assertFalse(reader.available)
            reader.close()
        lib.nvmlShutdown.assert_called_once()

    def test_startup_exception_cleanup(self):
        with patch("basalt_flex_governor.cli.ManagedProcess") as child, \
                patch("basalt_flex_governor.cli.HostSensorProbe") as probe, \
                patch("basalt_flex_governor.cli.JsonlLogger", side_effect=OSError("unavailable")):
            self.assertEqual(main(["run", "--", "mock-child"], stderr=io.StringIO()), 1)
            probe.return_value.close.assert_called_once()
            child.return_value.terminate_tree.assert_called_once()

    def test_jsonl_secret_mask(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log.jsonl"
            with JsonlLogger(path, secret="demo-secret") as log:
                log.emit("response", nested={"error": ["Bearer demo-secret"]})
            raw = path.read_text()
            self.assertNotIn("demo-secret", raw)
            self.assertEqual(json.loads(raw)["nested"]["error"], ["Bearer ***"])

    def test_loading_true_defers_startup_timeout_until_loading_stops(self):
        now_box = [100.0]

        def clock():
            return now_box[0]

        cfg = GovernorConfig(startup_timeout_s=5.0)
        child = ManagedProcess([sys.executable, "-B", "-c", "import time; time.sleep(30)"], forward_output=False)
        self.addCleanup(child.terminate_tree)
        child.ready.set()

        status = _make_status(in_flight=0)
        status["loaded"] = False
        status["loading"] = True
        client = Mock(is_loopback=True)
        client.base_url = "http://127.0.0.1:18080"
        client.get_status.side_effect = lambda: replace(_resp(200, status), started_at=now_box[0])
        probe = Mock()
        probe.sample.side_effect = lambda **kwargs: _make_host(now_box[0])
        err_buf = io.StringIO()

        loop = GovernorLoop(
            config=cfg,
            client=client,
            policy=PolicyEngine(cfg),
            probe=probe,
            logger=self.log,
            mode="run",
            child_process=child,
            clock=clock,
            auth_enabled=True,
            stderr=err_buf,
        )

        # Still actively loading well past startup_timeout_s (5.0s) -> must NOT terminate.
        self.assertIsNone(loop.step_once())
        now_box[0] = 120.0
        self.assertIsNone(loop.step_once())
        now_box[0] = 250.0
        self.assertIsNone(loop.step_once())
        self.assertIsNone(child.poll())

        # Once loading stops while still unloaded (e.g. --lazy / failed load), timeout starts from that point.
        status["loading"] = False
        now_box[0] = 254.0
        self.assertIsNone(loop.step_once())
        self.assertIsNone(child.poll())

        now_box[0] = 255.1
        self.assertEqual(loop.step_once(), 1)
        self.assertIsNotNone(child.poll())
        self.assertIn("did not become ready within 5.0s", err_buf.getvalue())

    def test_g6_loading_true_exceeding_startup_load_timeout_terminates(self):
        now_box = [100.0]

        def clock():
            return now_box[0]

        cfg = GovernorConfig(startup_timeout_s=5.0, startup_load_timeout_s=30.0)
        child = ManagedProcess([sys.executable, "-B", "-c", "import time; time.sleep(30)"], forward_output=False)
        self.addCleanup(child.terminate_tree)
        child.ready.set()

        status = _make_status(in_flight=0)
        status["loaded"] = False
        status["loading"] = True
        client = Mock(is_loopback=True)
        client.base_url = "http://127.0.0.1:18080"
        client.get_status.side_effect = lambda: replace(_resp(200, status), started_at=now_box[0])
        probe = Mock()
        probe.sample.side_effect = lambda **kwargs: _make_host(now_box[0])
        err_buf = io.StringIO()

        loop = GovernorLoop(
            config=cfg,
            client=client,
            policy=PolicyEngine(cfg),
            probe=probe,
            logger=self.log,
            mode="run",
            child_process=child,
            clock=clock,
            auth_enabled=True,
            stderr=err_buf,
        )

        # Within startup_load_timeout_s (30.0s): deferred normally
        self.assertIsNone(loop.step_once())
        now_box[0] = 125.0
        self.assertIsNone(loop.step_once())
        self.assertIsNone(child.poll())

        # Exceeding startup_load_timeout_s (130.5 - 100.0 = 30.5 >= 30.0): must terminate with exit 1
        now_box[0] = 130.5
        self.assertEqual(loop.step_once(), 1)
        self.assertIsNotNone(child.poll())
        self.assertIn("30.0s", err_buf.getvalue())
        self.log.emit.assert_any_call(
            "startup_load_timeout",
            mode="run",
            elapsed_s=30.5,
            startup_load_timeout_s=30.0,
            url="http://127.0.0.1:18080",
        )
