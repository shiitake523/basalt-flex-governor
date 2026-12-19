"""Configuration schema and strict fail-closed validation."""
from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from typing import Any

# Optional human-readable metadata keys allowed in JSON config files.
_METADATA_KEYS = frozenset({"description", "notes"})

_ALLOWED_BASE_WIDTHS = (64,)
_ALLOWED_WIDE_WIDTHS = (0, 128)


def _check_bool(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name}: expected bool, got {type(value).__name__} ({value!r})")
    return value


def _check_int(name: str, value: Any, *, min_value: int, max_value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name}: expected int, got {type(value).__name__} ({value!r})")
    if value < min_value or value > max_value:
        raise ValueError(f"{name}: expected {min_value}..{max_value}, got {value}")
    return value


def _check_float(name: str, value: Any, *, min_value: float, max_value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name}: expected finite number, got {type(value).__name__} ({value!r})")
    try:
        fval = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name}: out of range") from exc
    if not math.isfinite(fval):
        raise ValueError(f"{name}: expected finite number, got {value!r}")
    if fval < min_value or fval > max_value:
        raise ValueError(f"{name}: expected {min_value}..{max_value}, got {fval}")
    return fval


@dataclass(frozen=True)
class GovernorConfig:
    """Validated runtime configuration for basalt-flex-governor."""

    # Loop, freshness, and transport
    interval_s: float = 0.5
    status_fresh_ms: float = 1000.0
    fresh_ms: float = 100.0
    dry_run: bool = False
    http_timeout_s: float = 5.0
    grow_http_timeout_s: float = 35.0
    startup_timeout_s: float = 120.0
    startup_load_timeout_s: float = 900.0
    gpu_index: int = 0

    # P0: Emergency RAM / commit shrink
    ram_shrink_trigger_mib: int = 3072
    commit_shrink_trigger_mib: int = 4096
    shrink_recovery_margin_mib: int = 512
    shrink_consecutive_ticks: int = 2
    shrink_step_mib: int = 512
    shrink_reissue_interval_s: float = 3.0
    shrink_cooldown_s: float = 60.0

    # P1: Opt-in VRAM pressure guard
    enable_vram_guard: bool = False
    vram_low_water_mib: int = 1024
    vram_regrow_margin_mib: int = 1536
    vram_low_consecutive_ticks: int = 3
    vram_step_mib: int = 512
    base_vram_reserve_mib: int = 1536
    vram_max_reserve_mib: int = 6144
    vram_evict_margin_mib: int = 512
    vram_regrow_hold_s: float = 30.0

    # P2: Idle RAM grow
    enable_idle_grow: bool = True
    max_ram_budget_mib: int = 12288
    ram_idle_grow_floor_mib: int = 6144
    commit_grow_floor_mib: int = 6144
    idle_step_mib: int = 512
    idle_grow_interval_s: float = 10.0
    idle_dxgi_margin_mib: int = 512

    # P3: Mid-decode RAM grow (/v1/ram/grow)
    enable_mid_grow: bool = True
    mid_grow_width_mib: int = 64
    wide_width_mib: int = 128
    wide_min_streak: int = 3
    wide_min_use_pct: float = 50.0
    wide_refuse_window_s: float = 300.0
    wide_extra_headroom_mib: int = 1024
    mid_grow_extra_margin_mib: int = 512
    min_grow_interval_s: float = 15.0
    io_budget_mib_per_min: int = 256
    backoff_base_s: float = 15.0
    backoff_max_s: float = 120.0

    # OS working-set trim settling and log throttling
    trim_spike_mib: int = 1024
    trim_settle_s: float = 5.0
    hold_log_interval_s: float = 5.0

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Fail-closed validation of types, ranges, finiteness, and cross-field invariants."""
        object.__setattr__(self, "interval_s", _check_float("interval_s", self.interval_s, min_value=0.05, max_value=60.0))
        object.__setattr__(self, "fresh_ms", _check_float("fresh_ms", self.fresh_ms, min_value=10.0, max_value=5000.0))
        _check_float("status_fresh_ms", self.status_fresh_ms, min_value=10, max_value=5000)
        _check_bool("dry_run", self.dry_run)
        object.__setattr__(
            self, "http_timeout_s", _check_float("http_timeout_s", self.http_timeout_s, min_value=0.2, max_value=60.0)
        )
        object.__setattr__(
            self,
            "grow_http_timeout_s",
            _check_float("grow_http_timeout_s", self.grow_http_timeout_s, min_value=1.0, max_value=180.0),
        )
        object.__setattr__(
            self,
            "startup_timeout_s",
            _check_float("startup_timeout_s", self.startup_timeout_s, min_value=1.0, max_value=600.0),
        )
        object.__setattr__(
            self,
            "startup_load_timeout_s",
            _check_float("startup_load_timeout_s", self.startup_load_timeout_s, min_value=1.0, max_value=3600.0),
        )
        _check_int("gpu_index", self.gpu_index, min_value=0, max_value=64)

        _check_int("ram_shrink_trigger_mib", self.ram_shrink_trigger_mib, min_value=256, max_value=1048576)
        _check_int("commit_shrink_trigger_mib", self.commit_shrink_trigger_mib, min_value=256, max_value=2097152)
        _check_int("shrink_recovery_margin_mib", self.shrink_recovery_margin_mib, min_value=0, max_value=16384)
        _check_int("shrink_consecutive_ticks", self.shrink_consecutive_ticks, min_value=1, max_value=60)
        _check_int("shrink_step_mib", self.shrink_step_mib, min_value=64, max_value=16384)
        object.__setattr__(
            self,
            "shrink_reissue_interval_s",
            _check_float("shrink_reissue_interval_s", self.shrink_reissue_interval_s, min_value=0.0, max_value=300.0),
        )
        object.__setattr__(
            self,
            "shrink_cooldown_s",
            _check_float("shrink_cooldown_s", self.shrink_cooldown_s, min_value=0.0, max_value=3600.0),
        )

        _check_bool("enable_vram_guard", self.enable_vram_guard)
        _check_int("vram_low_water_mib", self.vram_low_water_mib, min_value=128, max_value=65536)
        _check_int("vram_regrow_margin_mib", self.vram_regrow_margin_mib, min_value=128, max_value=65536)
        _check_int("vram_low_consecutive_ticks", self.vram_low_consecutive_ticks, min_value=1, max_value=60)
        _check_int("vram_step_mib", self.vram_step_mib, min_value=64, max_value=16384)
        _check_int("base_vram_reserve_mib", self.base_vram_reserve_mib, min_value=0, max_value=65536)
        _check_int("vram_max_reserve_mib", self.vram_max_reserve_mib, min_value=0, max_value=131072)
        _check_int("vram_evict_margin_mib", self.vram_evict_margin_mib, min_value=0, max_value=16384)
        object.__setattr__(
            self,
            "vram_regrow_hold_s",
            _check_float("vram_regrow_hold_s", self.vram_regrow_hold_s, min_value=1.0, max_value=3600.0),
        )

        _check_bool("enable_idle_grow", self.enable_idle_grow)
        _check_int("max_ram_budget_mib", self.max_ram_budget_mib, min_value=256, max_value=1048576)
        _check_int("ram_idle_grow_floor_mib", self.ram_idle_grow_floor_mib, min_value=512, max_value=1048576)
        _check_int("commit_grow_floor_mib", self.commit_grow_floor_mib, min_value=512, max_value=2097152)
        _check_int("idle_step_mib", self.idle_step_mib, min_value=64, max_value=16384)
        object.__setattr__(
            self,
            "idle_grow_interval_s",
            _check_float("idle_grow_interval_s", self.idle_grow_interval_s, min_value=0.5, max_value=3600.0),
        )
        _check_int("idle_dxgi_margin_mib", self.idle_dxgi_margin_mib, min_value=0, max_value=16384)

        _check_bool("enable_mid_grow", self.enable_mid_grow)
        _check_int("mid_grow_width_mib", self.mid_grow_width_mib, min_value=64, max_value=128)
        if self.mid_grow_width_mib not in _ALLOWED_BASE_WIDTHS:
            raise ValueError(
                f"mid_grow_width_mib: initial width must be 64 (256 MiB is sealed), "
                f"got {self.mid_grow_width_mib}"
            )
        _check_int("wide_width_mib", self.wide_width_mib, min_value=0, max_value=128)
        if self.wide_width_mib not in _ALLOWED_WIDE_WIDTHS:
            raise ValueError(
                f"wide_width_mib: v0.1 allows only {_ALLOWED_WIDE_WIDTHS} (0 disables wide tier), "
                f"got {self.wide_width_mib}"
            )
        _check_int("wide_min_streak", self.wide_min_streak, min_value=1, max_value=100)
        object.__setattr__(
            self,
            "wide_min_use_pct",
            _check_float("wide_min_use_pct", self.wide_min_use_pct, min_value=0.0, max_value=100.0),
        )
        object.__setattr__(
            self,
            "wide_refuse_window_s",
            _check_float("wide_refuse_window_s", self.wide_refuse_window_s, min_value=0.0, max_value=86400.0),
        )
        _check_int("wide_extra_headroom_mib", self.wide_extra_headroom_mib, min_value=0, max_value=32768)
        _check_int("mid_grow_extra_margin_mib", self.mid_grow_extra_margin_mib, min_value=0, max_value=16384)
        object.__setattr__(
            self,
            "min_grow_interval_s",
            _check_float("min_grow_interval_s", self.min_grow_interval_s, min_value=1.0, max_value=3600.0),
        )
        _check_int("io_budget_mib_per_min", self.io_budget_mib_per_min, min_value=64, max_value=4096)
        object.__setattr__(
            self,
            "backoff_base_s",
            _check_float("backoff_base_s", self.backoff_base_s, min_value=1.0, max_value=600.0),
        )
        object.__setattr__(
            self,
            "backoff_max_s",
            _check_float("backoff_max_s", self.backoff_max_s, min_value=1.0, max_value=3600.0),
        )

        _check_int("trim_spike_mib", self.trim_spike_mib, min_value=128, max_value=65536)
        object.__setattr__(
            self, "trim_settle_s", _check_float("trim_settle_s", self.trim_settle_s, min_value=0.0, max_value=300.0)
        )
        object.__setattr__(
            self,
            "hold_log_interval_s",
            _check_float("hold_log_interval_s", self.hold_log_interval_s, min_value=0.0, max_value=3600.0),
        )

        # Cross-field hysteresis and monotonicity invariants
        if self.ram_idle_grow_floor_mib <= self.ram_shrink_trigger_mib:
            raise ValueError(
                f"ram_idle_grow_floor_mib ({self.ram_idle_grow_floor_mib}) must be greater than "
                f"ram_shrink_trigger_mib ({self.ram_shrink_trigger_mib}) to preserve hysteresis"
            )
        if self.commit_grow_floor_mib <= self.commit_shrink_trigger_mib:
            raise ValueError(
                f"commit_grow_floor_mib ({self.commit_grow_floor_mib}) must be greater than "
                f"commit_shrink_trigger_mib ({self.commit_shrink_trigger_mib}) to preserve hysteresis"
            )
        # Lowest possible P3 floors (64 MiB, minimum commit guard).
        if self.enable_mid_grow and (
            self.ram_shrink_trigger_mib >= 6144 + 386 + self.mid_grow_extra_margin_mib
            or self.commit_shrink_trigger_mib >= 1536 + 4096 + 386 + self.mid_grow_extra_margin_mib
        ):
            raise ValueError("P0 thresholds violate P3 safety floor hysteresis")
        if self.vram_max_reserve_mib < self.base_vram_reserve_mib:
            raise ValueError(
                f"vram_max_reserve_mib ({self.vram_max_reserve_mib}) must be >= "
                f"base_vram_reserve_mib ({self.base_vram_reserve_mib})"
            )
        if self.backoff_max_s < self.backoff_base_s:
            raise ValueError(
                f"backoff_max_s ({self.backoff_max_s}) must be >= backoff_base_s ({self.backoff_base_s})"
            )
        if self.startup_load_timeout_s < self.startup_timeout_s:
            raise ValueError(
                f"startup_load_timeout_s ({self.startup_load_timeout_s}) must be >= "
                f"startup_timeout_s ({self.startup_timeout_s})"
            )

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> GovernorConfig:
        """Build and validate a GovernorConfig from a JSON-compatible dictionary."""
        if not isinstance(raw, dict):
            raise ValueError("configuration root must be a JSON object")
        valid_fields = {f.name for f in fields(cls)}
        unknown = sorted(set(raw.keys()) - valid_fields - _METADATA_KEYS)
        if unknown:
            raise ValueError(f"unknown configuration key(s): {', '.join(unknown)}")
        if "description" in raw and not isinstance(raw["description"], str):
            raise ValueError("description: expected str")
        if "notes" in raw:
            notes = raw["notes"]
            if not (isinstance(notes, str) or (isinstance(notes, list) and all(isinstance(x, str) for x in notes))):
                raise ValueError("notes: expected str or list of str")
        kwargs = {k: v for k, v in raw.items() if k in valid_fields}
        return cls(**kwargs)

    def with_overrides(self, **overrides: Any) -> GovernorConfig:
        """Return a new validated GovernorConfig with non-None overrides applied."""
        filtered = {k: v for k, v in overrides.items() if v is not None}
        if not filtered:
            return self
        valid_fields = {f.name for f in fields(self)}
        unknown = sorted(set(filtered.keys()) - valid_fields)
        if unknown:
            raise ValueError(f"unknown configuration override(s): {', '.join(unknown)}")
        return replace(self, **filtered)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def load_config_with_keys(path: str | Path) -> tuple[GovernorConfig, frozenset[str]]:
    """Load and strictly validate a JSON config file, returning (config, explicit_keys)."""
    cfg_path = Path(path)
    try:
        text = cfg_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"failed to read config file {cfg_path}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON in config file {cfg_path}: {exc}") from exc
    cfg = GovernorConfig.from_dict(data)
    return cfg, frozenset(data.keys())


def load_config(path: str | Path) -> GovernorConfig:
    """Load and strictly validate a JSON config file."""
    cfg, _ = load_config_with_keys(path)
    return cfg
