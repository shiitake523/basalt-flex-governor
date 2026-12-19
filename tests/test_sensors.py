"""Unit tests for host memory & NVML sensors and start-timestamp freshness checks."""
from __future__ import annotations

import math
import sys
import time
import unittest

from basalt_flex_governor.sensors import HostSample, HostSensorProbe, Win32MemoryReader


class _StubMemReader:
    def __init__(self, result=None, exc: Exception | None = None) -> None:
        self._result = result
        self._exc = exc

    def read(self):
        if self._exc is not None:
            raise self._exc
        return self._result


class _StubNvmlReader:
    def __init__(self, result=None, available: bool = False) -> None:
        self._result = result
        self.available = available
        self.load_error = None if available else "stub unavailable"

    def read(self):
        return self._result

    def close(self) -> None:
        pass


class TestHostSensors(unittest.TestCase):
    def _good_sample(self, now: float = 100.0) -> HostSample:
        return HostSample(
            ram_free_mib=16000.0,
            ram_total_mib=32768.0,
            commit_free_mib=20000.0,
            commit_limit_mib=40960.0,
            vram_free_mib=4096.0,
            vram_total_mib=12288.0,
            vram_source="nvml",
            ram_started_at=now - 0.02,
            vram_started_at=now - 0.01,
        )

    def test_valid_fresh_sample_passes(self) -> None:
        sample = self._good_sample(now=100.0)
        ok, err = sample.validate(now=100.0, fresh_ms=100.0, require_vram=True)
        self.assertTrue(ok)
        self.assertIsNone(err)

    def test_rejects_stale_ram_and_vram_start_timestamps(self) -> None:
        sample = self._good_sample(now=100.0)
        # Age is 120 ms > 100 ms
        ok, err = sample.validate(now=100.101, fresh_ms=100.0, require_vram=False)
        self.assertFalse(ok)
        self.assertEqual(err, "ram_stale_or_invalid_timestamp")

        stale_vram = HostSample(
            ram_free_mib=16000.0,
            ram_total_mib=32768.0,
            commit_free_mib=20000.0,
            commit_limit_mib=40960.0,
            vram_free_mib=4096.0,
            vram_total_mib=12288.0,
            vram_source="nvml",
            ram_started_at=99.98,
            vram_started_at=99.80,
        )
        ok_ram, _ = stale_vram.validate(now=100.0, fresh_ms=100.0, require_vram=False)
        self.assertTrue(ok_ram)
        ok_vram, err_vram = stale_vram.validate(now=100.0, fresh_ms=100.0, require_vram=True)
        self.assertFalse(ok_vram)
        self.assertEqual(err_vram, "vram_stale_or_invalid_timestamp")

    def test_rejects_future_or_zero_timestamp(self) -> None:
        future = HostSample(
            ram_free_mib=16000.0,
            ram_total_mib=32768.0,
            commit_free_mib=20000.0,
            commit_limit_mib=40960.0,
            vram_free_mib=4096.0,
            vram_total_mib=12288.0,
            vram_source="nvml",
            ram_started_at=100.5,
            vram_started_at=100.0,
        )
        ok, _ = future.validate(now=100.0, fresh_ms=100.0)
        self.assertFalse(ok)

    def test_rejects_nan_inf_negative_and_inconsistent_bounds(self) -> None:
        cases = [
            {"ram_free_mib": math.nan},
            {"commit_free_mib": math.inf},
            {"ram_free_mib": -1.0},
            {"commit_free_mib": 50000.0, "commit_limit_mib": 40960.0},
            {"ram_free_mib": 40000.0, "ram_total_mib": 32768.0},
            {"ram_total_mib": 0.0, "ram_free_mib": 0.0},
            {"ram_free_mib": True},  # bool disguised as int
        ]
        base = self._good_sample(now=100.0).__dict__
        for patch in cases:
            s = HostSample(**{**base, **patch})
            ok, _ = s.validate(now=100.0, fresh_ms=100.0, require_vram=False)
            self.assertFalse(ok, f"expected invalid for patch={patch}")

    def test_nvml_fallback_to_status_machine_gpu(self) -> None:
        probe = HostSensorProbe(
            memory_reader=_StubMemReader((16000.0, 32768.0, 20000.0, 40960.0, 50.0)),
            nvml_reader=_StubNvmlReader(None, available=False),
            clock=lambda: 50.01,
        )
        status = {"machine": {"gpu": {"name": "MockGPU", "used_mib": 8000, "total_mib": 12288}}}
        sample = probe.sample(status=status, status_started_at=49.99)
        self.assertEqual(sample.vram_source, "status_fallback")
        self.assertEqual(sample.vram_free_mib, 4288.0)
        self.assertEqual(sample.vram_total_mib, 12288.0)
        self.assertEqual(sample.vram_started_at, 49.99)
        ok, err = sample.validate(now=50.01, fresh_ms=100.0, require_vram=True)
        self.assertTrue(ok, err)

    def test_nvml_unavailable_without_status_fails_closed_for_vram(self) -> None:
        probe = HostSensorProbe(
            memory_reader=_StubMemReader((16000.0, 32768.0, 20000.0, 40960.0, 50.0)),
            nvml_reader=_StubNvmlReader(None, available=False),
            clock=lambda: 50.01,
        )
        sample = probe.sample(status={})
        self.assertEqual(sample.vram_source, "unavailable")
        self.assertIsNone(sample.vram_free_mib)
        self.assertTrue(sample.validate(now=50.01, fresh_ms=100.0, require_vram=False)[0])
        self.assertFalse(sample.validate(now=50.01, fresh_ms=100.0, require_vram=True)[0])

    def test_memory_reader_exception_fails_closed(self) -> None:
        probe = HostSensorProbe(
            memory_reader=_StubMemReader(exc=OSError("simulated Win32 failure")),
            nvml_reader=_StubNvmlReader(None, available=False),
            clock=lambda: 50.0,
        )
        sample = probe.sample()
        self.assertIsNotNone(sample.error)
        ok, err = sample.validate(now=50.0, fresh_ms=100.0)
        self.assertFalse(ok)
        self.assertIn("sensor_error", err or "")

    @unittest.skipUnless(sys.platform == "win32", "Windows-only GlobalMemoryStatusEx test")
    def test_real_win32_global_memory_status_ex(self) -> None:
        reader = Win32MemoryReader()
        self.assertTrue(reader.available)
        t_before = time.monotonic()
        ram_free, ram_total, commit_free, commit_limit, started_at = reader.read()
        t_after = time.monotonic()
        self.assertGreaterEqual(started_at, t_before)
        self.assertLessEqual(started_at, t_after)
        self.assertGreater(ram_total, 256.0)
        self.assertGreaterEqual(ram_free, 0.0)
        self.assertLessEqual(ram_free, ram_total)
        self.assertGreater(commit_limit, 256.0)
        self.assertLessEqual(commit_free, commit_limit)


if __name__ == "__main__":
    unittest.main()
