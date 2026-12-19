"""Unit tests for basalt_flex_governor.config strict fail-closed validation."""
from __future__ import annotations

import json
import math
import tempfile
import unittest
from pathlib import Path

from basalt_flex_governor.config import GovernorConfig, load_config

REPO_ROOT = Path(__file__).resolve().parents[1]


class TestGovernorConfig(unittest.TestCase):
    def test_defaults_valid(self) -> None:
        cfg = GovernorConfig()
        self.assertEqual(cfg.interval_s, 0.5)
        self.assertEqual(cfg.fresh_ms, 100.0)
        self.assertFalse(cfg.dry_run)
        self.assertFalse(cfg.enable_vram_guard)
        self.assertEqual(cfg.mid_grow_width_mib, 64)
        self.assertEqual(cfg.io_budget_mib_per_min, 256)

    def test_example_config_file_loads(self) -> None:
        example_path = REPO_ROOT / "configs" / "rtx5070_32gb_example.json"
        cfg = load_config(example_path)
        self.assertEqual(cfg.max_ram_budget_mib, 12288)
        self.assertEqual(cfg.ram_shrink_trigger_mib, 3072)

    def test_rejects_unknown_keys(self) -> None:
        with self.assertRaisesRegex(ValueError, "unknown configuration key"):
            GovernorConfig.from_dict({"not_a_real_key": 123})

    def test_rejects_bool_in_numeric_fields(self) -> None:
        with self.assertRaises(ValueError):
            GovernorConfig(interval_s=True)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            GovernorConfig(max_ram_budget_mib=True)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            GovernorConfig(gpu_index=False)  # type: ignore[arg-type]

    def test_rejects_nan_and_inf(self) -> None:
        for bad in (math.nan, math.inf, -math.inf):
            with self.assertRaises(ValueError):
                GovernorConfig(interval_s=bad)
            with self.assertRaises(ValueError):
                GovernorConfig(fresh_ms=bad)
            with self.assertRaises(ValueError):
                GovernorConfig(shrink_cooldown_s=bad)

    def test_rejects_negative_and_out_of_range(self) -> None:
        with self.assertRaises(ValueError):
            GovernorConfig(interval_s=0.01)
        with self.assertRaises(ValueError):
            GovernorConfig(fresh_ms=0.0)
        with self.assertRaises(ValueError):
            GovernorConfig(ram_shrink_trigger_mib=-1)
        with self.assertRaises(ValueError):
            GovernorConfig(shrink_consecutive_ticks=0)
        with self.assertRaises(ValueError):
            GovernorConfig(io_budget_mib_per_min=32)

    def test_seals_256_mib_width_in_v01(self) -> None:
        with self.assertRaises(ValueError):
            GovernorConfig(mid_grow_width_mib=256)
        with self.assertRaises(ValueError):
            GovernorConfig(wide_width_mib=256)
        with self.assertRaises(ValueError):
            GovernorConfig(mid_grow_width_mib=96)

    def test_rejects_hysteresis_inversion(self) -> None:
        with self.assertRaisesRegex(ValueError, "hysteresis"):
            GovernorConfig(ram_shrink_trigger_mib=6144, ram_idle_grow_floor_mib=6144)
        with self.assertRaisesRegex(ValueError, "hysteresis"):
            GovernorConfig(commit_shrink_trigger_mib=7000, commit_grow_floor_mib=6144)

    def test_rejects_monotonicity_violations(self) -> None:
        with self.assertRaises(ValueError):
            GovernorConfig(base_vram_reserve_mib=4096, vram_max_reserve_mib=2048)
        with self.assertRaises(ValueError):
            GovernorConfig(backoff_base_s=60.0, backoff_max_s=30.0)
        with self.assertRaises(ValueError):
            GovernorConfig(startup_timeout_s=120.0, startup_load_timeout_s=60.0)
        with self.assertRaises(ValueError):
            GovernorConfig(startup_load_timeout_s=4000.0)
        with self.assertRaises(ValueError):
            GovernorConfig(shrink_reissue_interval_s=-1.0)

    def test_with_overrides_validates_and_rejects_unknown(self) -> None:
        cfg = GovernorConfig().with_overrides(dry_run=True, wide_width_mib=0)
        self.assertTrue(cfg.dry_run)
        self.assertEqual(cfg.wide_width_mib, 0)
        with self.assertRaises(ValueError):
            cfg.with_overrides(unknown_override=1)

    def test_load_config_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad.json"
            p.write_text("{not valid json", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "invalid JSON"):
                load_config(p)
            p2 = Path(tmp) / "array.json"
            p2.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "JSON object"):
                load_config(p2)


if __name__ == "__main__":
    unittest.main()
