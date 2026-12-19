"""End-to-end mock integration tests for run, attach, doctor, dry-run, and auth policies."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from unittest import mock as unittest_mock

from basalt_flex_governor.cli import (
    _build_parser,
    _load_effective_config,
    detect_loopback_url_from_line,
    main as cli_main,
    resolve_run_auth,
    resolve_url_from_child_cmd,
    write_restricted_key_file,
)
from basalt_flex_governor.client import BasaltClient
from basalt_flex_governor.config import GovernorConfig
from basalt_flex_governor.doctor import run_doctor
from basalt_flex_governor.loop import GovernorLoop, JsonlLogger
from basalt_flex_governor.policy import PolicyEngine
from basalt_flex_governor.process_win import EXIT_CODE_RAM_GROW_FAULT, ManagedProcess, PidWatcher
from basalt_flex_governor.sensors import HostSensorProbe


class _MutableSensors:
    def __init__(self) -> None:
        self.ram_free = 16000.0
        self.ram_total = 32768.0
        self.commit_free = 20000.0
        self.commit_limit = 40960.0
        self.vram_free = 4096.0
        self.vram_total = 12288.0

    def read_mem(self):
        return (self.ram_free, self.ram_total, self.commit_free, self.commit_limit, time.monotonic())

    def read_vram(self):
        return (self.vram_free, self.vram_total, time.monotonic())


class _MemAdapter:
    def __init__(self, s: _MutableSensors) -> None:
        self._s = s

    def read(self):
        return self._s.read_mem()


class _NvmlAdapter:
    available = True
    load_error = None

    def __init__(self, s: _MutableSensors) -> None:
        self._s = s

    def read(self):
        return self._s.read_vram()

    def close(self) -> None:
        pass


class _StatefulMockBasalt:
    def __init__(self, *, api_key: str | None = "local-test-token") -> None:
        self.api_key = api_key
        self.loaded = True
        self.loading = False
        self.last_grow: dict[str, Any] | None = None
        self.in_flight = 0
        self.ram_resident = 2048
        self.ram_fixed = 512
        self.ram_ssd_experts = 10
        self.posts: list[tuple[str, dict[str, Any]]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                pass

            def _send(self, code: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _auth(self) -> bool:
                if not outer.api_key:
                    return True
                if self.headers.get("Authorization") == f"Bearer {outer.api_key}":
                    return True
                self._send(401, {"error": {"type": "authentication_error", "message": "unauthorized"}})
                return False

            def do_GET(self) -> None:
                if not self._auth():
                    return
                if self.path == "/v1/status":
                    self._send(
                        200,
                        {
                            "service": "basalt",
                            "model": "demo-mock",
                            "loaded": outer.loaded,
                            "loading": outer.loading,
                            "asleep": False,
                            "external_sleep": False,
                            "expert_switching": False,
                            "activity": {"in_flight": outer.in_flight},
                            "ram": {
                                "elastic": True,
                                "mid_decode": True,
                                "mid_decode_grow": False,
                                "mid_decode_grow_spec": True,
                                "grow_widths_mib": [64],
                                "engine_id": "8800.1",
                                "request_epoch": 11 if outer.in_flight == 1 else None,
                                "slot_epoch": 22 if outer.in_flight == 1 else None,
                                "grow_reserved_mib": 0,
                                "last_grow": outer.last_grow,
                                "ram_resident_mib": outer.ram_resident,
                                "ram_fixed_mib": outer.ram_fixed,
                                "ram_dynamic_mib": max(0, outer.ram_resident - outer.ram_fixed),
                                "ram_pending_free_mib": 0,
                                "ram_stranded_mib": 0,
                                "ram_ssd_experts": outer.ram_ssd_experts,
                                "dxgi_known": 1,
                                "dxgi_allowance_mib": 4096,
                                "pending": None,
                            },
                            "vram": {"elastic": True, "evict": True, "pending": None},
                            "machine": {"gpu": {"name": "MockGPU", "used_mib": 8192, "total_mib": 12288}},
                        },
                    )
                    return
                self._send(404, {"error": {"message": "not found"}})

            def do_POST(self) -> None:
                if not self._auth():
                    return
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
                outer.posts.append((self.path, body))
                if self.path == "/v1/ram":
                    outer.ram_resident = int(body["resident_budget_mib"])
                    self._send(200, {"status": "ok", "resident_budget_mib": outer.ram_resident})
                    return
                if self.path == "/v1/ram/grow":
                    delta = int(body["delta_mib"])
                    outer.ram_resident += delta
                    self._send(200, {"status": "applied", "delta_mib": delta, "added_bytes": delta << 20})
                    return
                self._send(404, {"error": {"message": "not found"}})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2.0)


class TestE2EMock(unittest.TestCase):
    def test_e2e_scaling_cycle_idle_grow_mid_grow_and_emergency_shrink(self) -> None:
        mock = _StatefulMockBasalt(api_key="local-test-token")
        sensors = _MutableSensors()
        cfg = GovernorConfig(
            interval_s=0.05,
            idle_grow_interval_s=0.5,
            min_grow_interval_s=1.0,
            shrink_consecutive_ticks=2,
            shrink_cooldown_s=60.0,
        )
        probe = HostSensorProbe(memory_reader=_MemAdapter(sensors), nvml_reader=_NvmlAdapter(sensors))
        client = BasaltClient(mock.url, api_key="local-test-token")
        policy = PolicyEngine(cfg)

        try:
            with tempfile.TemporaryDirectory() as tmp:
                log_path = Path(tmp) / "e2e.jsonl"
                with JsonlLogger(log_path) as logger:
                    loop = GovernorLoop(
                        config=cfg,
                        client=client,
                        probe=probe,
                        policy=policy,
                        logger=logger,
                        mode="attach",
                        auth_enabled=True,
                    )
                    # Tick 1: Idle -> P2 idle grow (+512 MiB => 2560)
                    loop.step_once()
                    self.assertEqual(mock.ram_resident, 2560)

                    # Switch to decoding (in_flight=1) -> P3 mid-decode grow (spec=8 => +64 MiB => 2624)
                    mock.in_flight = 1
                    loop.step_once()
                    self.assertEqual(mock.ram_resident, 2624)

                    # Simulate severe RAM pressure for 2 consecutive ticks -> P0 mid_decode shrink
                    sensors.ram_free = 2500.0
                    loop.step_once()
                    self.assertEqual(mock.ram_resident, 2624)  # 1st pressure tick: not yet
                    loop.step_once()
                    self.assertLess(mock.ram_resident, 2624)  # 2nd pressure tick: shrunk!

                events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
                names = [e["event"] for e in events]
                self.assertIn("engine_ready", names)
                self.assertIn("ram_idle_grow_result", names)
                self.assertIn("ram_mid_grow_result", names)
                self.assertIn("ram_mid_shrink_result", names)
                self.assertEqual(
                    [p[0] for p in mock.posts],
                    ["/v1/ram", "/v1/ram/grow", "/v1/ram"],
                )
        finally:
            mock.close()

    def test_e2e_dry_run_sends_zero_posts(self) -> None:
        mock = _StatefulMockBasalt(api_key="local-test-token")
        sensors = _MutableSensors()
        cfg = GovernorConfig(interval_s=0.05, dry_run=True)
        probe = HostSensorProbe(memory_reader=_MemAdapter(sensors), nvml_reader=_NvmlAdapter(sensors))
        client = BasaltClient(mock.url, api_key="local-test-token")
        policy = PolicyEngine(cfg)

        try:
            with tempfile.TemporaryDirectory() as tmp:
                log_path = Path(tmp) / "dry.jsonl"
                with JsonlLogger(log_path) as logger:
                    loop = GovernorLoop(
                        config=cfg,
                        client=client,
                        probe=probe,
                        policy=policy,
                        logger=logger,
                        mode="attach",
                        auth_enabled=True,
                    )
                    loop.step_once()
                    mock.in_flight = 1
                    loop.step_once()

                self.assertEqual(len(mock.posts), 0)
                events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
                dry_events = [e for e in events if e["event"] == "dry_run_action"]
                self.assertGreaterEqual(len(dry_events), 2)
        finally:
            mock.close()

    def test_doctor_read_only_ok_and_auth_fail(self) -> None:
        mock = _StatefulMockBasalt(api_key="doc-secret")
        sensors = _MutableSensors()
        probe = HostSensorProbe(memory_reader=_MemAdapter(sensors), nvml_reader=_NvmlAdapter(sensors))
        try:
            buf_ok = io.StringIO()
            rc_ok = run_doctor(
                url=mock.url,
                api_key="doc-secret",
                config=GovernorConfig(),
                json_output=True,
                probe=probe,
                stdout=buf_ok,
            )
            self.assertEqual(rc_ok, 0)
            rep = json.loads(buf_ok.getvalue())
            self.assertTrue(rep["ok"])
            self.assertTrue(rep["checks"]["http"]["capabilities"]["mid_grow_usable"])
            self.assertEqual(len(mock.posts), 0)

            buf_fail = io.StringIO()
            rc_fail = run_doctor(
                url=mock.url,
                api_key=None,
                config=GovernorConfig(),
                json_output=True,
                probe=probe,
                stdout=buf_fail,
            )
            self.assertEqual(rc_fail, 1)
            self.assertEqual(len(mock.posts), 0)
        finally:
            mock.close()

    @unittest.skipUnless(sys.platform == "win32", "Windows-only run/attach subprocess lifecycle tests")
    def test_e2e_run_and_attach_process_lifecycle_coupling(self) -> None:
        # 1. `run` mode: child exits with code 3 -> governor propagates exit code 3 cleanly
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "run.jsonl"
            err_buf = io.StringIO()
            rc = cli_main(
                [
                    "run",
                    "--interval-s",
                    "0.05",
                    "--log-jsonl",
                    str(log_path),
                    "--",
                    sys.executable,
                    "-c",
                    "import sys, time; time.sleep(0.15); sys.exit(3)",
                ],
                stderr=err_buf,
            )
            self.assertEqual(rc, 3)
            self.assertIn("POST /v1/ram/grow (mid-decode RAM grow) is disabled", err_buf.getvalue())
            events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(e["event"] == "engine_exit" and e["exit_code"] == 3 for e in events))

        # 2. `attach` mode: watch external PID; exits with 0 as soon as target PID stops
        target = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.25)"])
        try:
            with tempfile.TemporaryDirectory() as tmp:
                log_path = Path(tmp) / "attach.jsonl"
                err_buf = io.StringIO()
                rc_attach = cli_main(
                    [
                        "attach",
                        "--url",
                        "http://127.0.0.1:1",
                        "--pid",
                        str(target.pid),
                        "--interval-s",
                        "0.05",
                        "--dry-run",
                        "--log-jsonl",
                        str(log_path),
                    ],
                    stderr=err_buf,
                )
                self.assertEqual(rc_attach, 0)
                events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
                self.assertTrue(any(e["event"] == "engine_exit" and e["pid"] == target.pid for e in events))
        finally:
            if target.poll() is None:
                target.kill()
                target.wait(timeout=3.0)

    def test_auth_policy_and_url_resolution(self) -> None:
        # Unauthenticated default: child command untouched, warning emitted
        cmd, key, notes = resolve_run_auth(
            child_cmd=["basalt.exe", "serve", "model.basalt", "--port", "9090"],
            cli_api_key=None,
            auto_api_key=False,
            write_key_file=None,
            env={},
        )
        self.assertIsNone(key)
        self.assertNotIn("--api-key", cmd)
        self.assertTrue(any("disabled" in n for n in notes))
        self.assertEqual(resolve_url_from_child_cmd(cmd), "http://127.0.0.1:9090")

        # 0.0.0.0 normalized to 127.0.0.1; :: normalized to [::1]
        self.assertEqual(
            resolve_url_from_child_cmd(["basalt.exe", "serve", "--host", "0.0.0.0", "--port", "8081"]),
            "http://127.0.0.1:8081",
        )
        self.assertEqual(
            resolve_url_from_child_cmd(["basalt.exe", "serve", "--host", "::", "--port", "8082"]),
            "http://[::1]:8082",
        )
        # G-02: only `[server] ready  http://<loopback>:<port>/v1 ...` is captured
        self.assertEqual(
            detect_loopback_url_from_line(
                "[server] ready  http://127.0.0.1:18080/v1  openai+anthropic  stats http://127.0.0.1:18080/"
            ),
            "http://127.0.0.1:18080",
        )
        self.assertIsNone(detect_loopback_url_from_line("[server] listening on http://127.0.0.1:9999/"))
        self.assertIsNone(detect_loopback_url_from_line("random log mentioning http://127.0.0.1:9999"))
        self.assertIsNone(detect_loopback_url_from_line("[server] ready  http://192.168.1.5:18080/v1"))

        # BASALT_API_KEY forwarded explicitly
        cmd_env, key_env, notes_env = resolve_run_auth(
            child_cmd=["basalt.exe", "serve", "model.basalt"],
            cli_api_key=None,
            auto_api_key=False,
            write_key_file=None,
            env={"BASALT_API_KEY": "env-secret-value-12345"},
        )
        self.assertEqual(key_env, "env-secret-value-12345")
        self.assertIn("--api-key", cmd_env)
        # Raw secret must never appear verbatim in console notes
        self.assertFalse(any("env-secret-value-12345" in n for n in notes_env))

        # --auto-api-key + --write-key-file
        with tempfile.TemporaryDirectory() as tmp:
            kf = Path(tmp) / "auto.key"
            cmd_auto, key_auto, notes_auto = resolve_run_auth(
                child_cmd=["basalt.exe", "serve", "model.basalt"],
                cli_api_key=None,
                auto_api_key=True,
                write_key_file=str(kf),
                env={},
            )
            assert key_auto is not None
            self.assertGreaterEqual(len(key_auto), 24)
            self.assertEqual(kf.read_text(encoding="utf-8").strip(), key_auto)
            self.assertFalse(any(key_auto in n for n in notes_auto))

        # Conflicting keys -> ValueError
        with self.assertRaises(ValueError):
            resolve_run_auth(
                child_cmd=["basalt.exe", "serve", "--api-key", "k1"],
                cli_api_key="k2",
                auto_api_key=False,
                write_key_file=None,
                env={},
            )
        with self.assertRaises(ValueError):
            resolve_run_auth(
                child_cmd=["basalt.exe", "serve", "--api-key", "k1"],
                cli_api_key=None,
                auto_api_key=True,
                write_key_file=None,
                env={},
            )

    def test_g01_two_stage_engine_log_fault_and_stale_offset_filtering(self) -> None:
        mock = _StatefulMockBasalt(api_key="tok")
        sensors = _MutableSensors()
        probe = HostSensorProbe(memory_reader=_MemAdapter(sensors), nvml_reader=_NvmlAdapter(sensors))
        client = BasaltClient(mock.url, api_key="tok")
        cfg = GovernorConfig(interval_s=0.05)

        try:
            with tempfile.TemporaryDirectory() as tmp:
                engine_log = Path(tmp) / "engine.log"
                # Pre-existing old fault from a previous run (before start_offset)
                engine_log.write_text("12-18 09:00:00 RAM_GROW_FAULT stage=old_run code=99\n", encoding="utf-8")

                log_ready = threading.Event()
                # Child mimics basalt.exe serve (stays alive after reporting engine log path)
                child_code = (
                    "import sys, time; "
                    f"print('[server] engine log: {engine_log.as_posix()}', flush=True); "
                    "time.sleep(60)"
                )
                child = ManagedProcess(
                    [sys.executable, "-c", child_code],
                    on_stdout_line=lambda line: log_ready.set() if "engine log:" in line else None,
                    forward_output=False,
                )
                try:
                    self.assertTrue(log_ready.wait(timeout=5.0))
                    deadline = time.monotonic() + 2.0
                    while child.engine_log_info[0] is None and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertIsNotNone(child.engine_log_info[0])
                    self.assertGreater(child.engine_log_info[1], 0)

                    err_buf = io.StringIO()
                    jsonl_path = Path(tmp) / "two_stage.jsonl"
                    with JsonlLogger(jsonl_path) as logger:
                        loop = GovernorLoop(
                            config=cfg,
                            client=client,
                            probe=probe,
                            policy=PolicyEngine(cfg),
                            logger=logger,
                            mode="run",
                            auth_enabled=True,
                            child_process=child,
                            stderr=err_buf,
                        )
                        # Tick 1: engine becomes ready
                        self.assertIsNone(loop.step_once())

                        # Tick 2: loaded transitions to False WITHOUT a new fault after start_offset -> no false positive
                        mock.loaded = False
                        self.assertIsNone(loop.step_once())
                        self.assertIsNone(child.poll())

                        # Now append a fresh RAM_GROW_FAULT after start_offset and report child_exit on /v1/status
                        with engine_log.open("a", encoding="utf-8") as fp:
                            fp.write("12-19 22:00:00 RAM_GROW_FAULT stage=publish code=5\n")
                        mock.last_grow = {"status": "unknown", "reason": "child_exit"}

                        rc = loop.step_once()
                        self.assertEqual(rc, EXIT_CODE_RAM_GROW_FAULT)

                    # Child Python server tree must have been terminated cleanly
                    self.assertIsNotNone(child.poll())
                    self.assertIn("stage=publish code=5", err_buf.getvalue())
                    events = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines()]
                    fault_evts = [e for e in events if e["event"] == "ram_grow_fault_86"]
                    self.assertEqual(len(fault_evts), 1)
                    self.assertEqual(fault_evts[0]["fault_stage"], "publish")
                    self.assertEqual(fault_evts[0]["fault_code"], 5)

                    # Attach mode: detects child_exit -> exits 86 WITHOUT killing the watched target
                    if sys.platform == "win32":
                        ext_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
                        try:
                            with PidWatcher(ext_proc.pid) as watcher:
                                err_attach = io.StringIO()
                                with JsonlLogger(None) as nolog:
                                    attach_loop = GovernorLoop(
                                        config=cfg,
                                        client=client,
                                        probe=probe,
                                        policy=PolicyEngine(cfg),
                                        logger=nolog,
                                        mode="attach",
                                        auth_enabled=True,
                                        pid_watcher=watcher,
                                        stderr=err_attach,
                                    )
                                    rc_att = attach_loop.step_once()
                                    self.assertEqual(rc_att, EXIT_CODE_RAM_GROW_FAULT)
                                    self.assertIn("RAM_GROW_FAULT", err_attach.getvalue())
                            # Attached target must still be alive
                            self.assertIsNone(ext_proc.poll())
                        finally:
                            if ext_proc.poll() is None:
                                ext_proc.kill()
                                ext_proc.wait(timeout=3.0)
                finally:
                    child.terminate_tree(grace_s=0.3)
        finally:
            mock.close()

    def test_g04_write_restricted_key_file_fail_closed_and_real_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Mock icacls failure -> file MUST be unlinked and OSError raised
            fail_path = Path(tmp) / "fail.key"
            fake_proc = subprocess.CompletedProcess(args=["icacls"], returncode=5, stdout="", stderr="access denied")
            with unittest_mock.patch("basalt_flex_governor.cli.subprocess.run", return_value=fake_proc):
                if sys.platform == "win32":
                    with self.assertRaises(OSError):
                        write_restricted_key_file(fail_path, "top-secret-key")
                    self.assertFalse(fail_path.exists())

            # 2. Real Windows write succeeds and writes the key after ACL lock
            ok_path = Path(tmp) / "ok.key"
            written = write_restricted_key_file(ok_path, "valid-generated-secret")
            self.assertEqual(written, ok_path)
            self.assertEqual(ok_path.read_text(encoding="utf-8").strip(), "valid-generated-secret")

    def test_g05_startup_timeout_in_run_mode(self) -> None:
        now_box = [100.0]

        def fake_clock() -> float:
            return now_box[0]

        cfg = GovernorConfig(interval_s=0.1, startup_timeout_s=5.0)
        child = ManagedProcess([sys.executable, "-c", "import time; time.sleep(60)"], forward_output=False)
        sensors = _MutableSensors()
        probe = HostSensorProbe(memory_reader=_MemAdapter(sensors), nvml_reader=_NvmlAdapter(sensors), clock=fake_clock)
        # Unreachable client triggers status_unavailable until startup_timeout_s elapses
        client = BasaltClient("http://127.0.0.1:1", timeout_s=0.2, clock=fake_clock)
        err_buf = io.StringIO()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                log_path = Path(tmp) / "timeout.jsonl"
                with JsonlLogger(log_path, clock=fake_clock) as logger:
                    loop = GovernorLoop(
                        config=cfg,
                        client=client,
                        probe=probe,
                        policy=PolicyEngine(cfg),
                        logger=logger,
                        mode="run",
                        auth_enabled=False,
                        child_process=child,
                        clock=fake_clock,
                        stderr=err_buf,
                    )
                    # Tick at t=100.0 (start) -> not timed out
                    self.assertIsNone(loop.step_once())
                    self.assertIsNone(child.poll())

                    # Advance mock clock past startup_timeout_s (t=105.5) -> timeout fires
                    now_box[0] = 105.5
                    rc = loop.step_once()
                    self.assertEqual(rc, 1)

                self.assertIsNotNone(child.poll())
                self.assertIn("did not become ready within 5.0s", err_buf.getvalue())
                events = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
                self.assertTrue(any(e["event"] == "startup_timeout" for e in events))
        finally:
            child.terminate_tree(grace_s=0.3)

    def test_g06_run_adopts_child_vram_reserve_unless_config_explicit(self) -> None:
        parser = _build_parser()

        # 1. Without --config, child --vram-reserve-mib 2048 is adopted as base_vram_reserve_mib
        args_no_cfg = parser.parse_args(["run"])
        cfg1 = _load_effective_config(
            args_no_cfg,
            child_cmd=["basalt.exe", "serve", "m.basalt", "--vram-reserve-mib", "2048"],
        )
        self.assertEqual(cfg1.base_vram_reserve_mib, 2048)

        # 2. With --config explicitly specifying base_vram_reserve_mib, config wins
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "explicit.json"
            cfg_file.write_text(json.dumps({"base_vram_reserve_mib": 1024}), encoding="utf-8")
            args_with_cfg = parser.parse_args(["run", "--config", str(cfg_file)])
            cfg2 = _load_effective_config(
                args_with_cfg,
                child_cmd=["basalt.exe", "serve", "m.basalt", "--vram-reserve-mib", "2048"],
            )
            self.assertEqual(cfg2.base_vram_reserve_mib, 1024)

            # 3. With --config that omits base_vram_reserve_mib, child value is adopted
            cfg_file2 = Path(tmp) / "partial.json"
            cfg_file2.write_text(json.dumps({"vram_max_reserve_mib": 4096}), encoding="utf-8")
            args_partial = parser.parse_args(["run", "--config", str(cfg_file2)])
            cfg3 = _load_effective_config(
                args_partial,
                child_cmd=["basalt.exe", "serve", "m.basalt", "--vram-reserve-mib", "2560"],
            )
            self.assertEqual(cfg3.base_vram_reserve_mib, 2560)

            # 4. Child --vram-reserve-mib exceeding vram_max_reserve_mib fails closed with ValueError
            with self.assertRaises(ValueError):
                _load_effective_config(
                    args_partial,
                    child_cmd=["basalt.exe", "serve", "m.basalt", "--vram-reserve-mib", "8192"],
                )


if __name__ == "__main__":
    unittest.main()
