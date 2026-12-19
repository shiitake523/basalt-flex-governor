"""Host memory and GPU VRAM sensors with start-timestamp freshness checks."""
from __future__ import annotations

import ctypes
import math
import os
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable

_MIB = float(1 << 20)


def _is_valid_nonneg_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and (not isinstance(value, int) or value.bit_length() <= 64)
        and math.isfinite(float(value))
        and float(value) >= 0.0
    )


def _is_fresh(started_at: Any, now: float, fresh_ms: float) -> bool:
    if isinstance(started_at, bool) or not isinstance(started_at, (int, float)):
        return False
    ts = float(started_at)
    if not math.isfinite(ts) or not math.isfinite(now) or ts <= 0.0 or ts > now:
        return False
    return (now - ts) * 1000.0 <= fresh_ms


@dataclass(frozen=True)
class HostSample:
    """Single point-in-time host sensor snapshot with acquisition start timestamps."""

    ram_free_mib: float | None
    ram_total_mib: float | None
    commit_free_mib: float | None
    commit_limit_mib: float | None
    vram_free_mib: float | None
    vram_total_mib: float | None
    vram_source: str  # "nvml" | "status_fallback" | "unavailable"
    ram_started_at: float
    vram_started_at: float | None
    error: str | None = None

    def validate(self, now: float, fresh_ms: float, *, require_vram: bool = False) -> tuple[bool, str | None]:
        """Validate numeric consistency and start-timestamp freshness (fail-closed)."""
        if self.error:
            return False, f"sensor_error:{self.error}"
        if not _is_fresh(self.ram_started_at, now, fresh_ms):
            return False, "ram_stale_or_invalid_timestamp"

        for field_name, val in (
            ("ram_free_mib", self.ram_free_mib),
            ("ram_total_mib", self.ram_total_mib),
            ("commit_free_mib", self.commit_free_mib),
            ("commit_limit_mib", self.commit_limit_mib),
        ):
            if not _is_valid_nonneg_number(val):
                return False, f"invalid_{field_name}"

        assert self.ram_free_mib is not None and self.ram_total_mib is not None
        assert self.commit_free_mib is not None and self.commit_limit_mib is not None

        if self.ram_total_mib <= 0.0 or self.ram_free_mib > self.ram_total_mib:
            return False, "inconsistent_ram_bounds"
        if self.commit_limit_mib <= 0.0 or self.commit_free_mib > self.commit_limit_mib:
            return False, "inconsistent_commit_bounds"

        if require_vram:
            if not _is_fresh(self.vram_started_at, now, fresh_ms):
                return False, "vram_stale_or_invalid_timestamp"
            if not _is_valid_nonneg_number(self.vram_free_mib):
                return False, "invalid_vram_free_mib"
            if not _is_valid_nonneg_number(self.vram_total_mib):
                return False, "invalid_vram_total_mib"
            assert self.vram_free_mib is not None and self.vram_total_mib is not None
            if self.vram_total_mib <= 0.0 or self.vram_free_mib > self.vram_total_mib:
                return False, "inconsistent_vram_bounds"

        return True, None

    def to_summary(self) -> dict[str, Any]:
        return {
            "ram_free_mib": round(self.ram_free_mib, 1) if self.ram_free_mib is not None else None,
            "ram_total_mib": round(self.ram_total_mib, 1) if self.ram_total_mib is not None else None,
            "commit_free_mib": round(self.commit_free_mib, 1) if self.commit_free_mib is not None else None,
            "commit_limit_mib": round(self.commit_limit_mib, 1) if self.commit_limit_mib is not None else None,
            "vram_free_mib": round(self.vram_free_mib, 1) if self.vram_free_mib is not None else None,
            "vram_total_mib": round(self.vram_total_mib, 1) if self.vram_total_mib is not None else None,
            "vram_source": self.vram_source,
            "error": self.error,
        }


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class Win32MemoryReader:
    """Reads host physical RAM and commit limits via Win32 GlobalMemoryStatusEx."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._fn = None
        if sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            fn = kernel32.GlobalMemoryStatusEx
            fn.argtypes = [ctypes.POINTER(_MEMORYSTATUSEX)]
            fn.restype = ctypes.c_int
            self._fn = fn

    @property
    def available(self) -> bool:
        return self._fn is not None

    def read(self) -> tuple[float, float, float, float, float]:
        """Return (ram_free_mib, ram_total_mib, commit_free_mib, commit_limit_mib, started_at)."""
        started_at = self._clock()
        if self._fn is None:
            raise OSError("GlobalMemoryStatusEx is only available on Windows")
        stat = _MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        ok = self._fn(ctypes.byref(stat))
        if not ok:
            err = ctypes.get_last_error()
            raise OSError(f"GlobalMemoryStatusEx failed with Win32 error {err}")
        return (
            float(stat.ullAvailPhys) / _MIB,
            float(stat.ullTotalPhys) / _MIB,
            float(stat.ullAvailPageFile) / _MIB,
            float(stat.ullTotalPageFile) / _MIB,
            started_at,
        )


class _NvmlMemory(ctypes.Structure):
    _fields_ = [
        ("total", ctypes.c_ulonglong),
        ("free", ctypes.c_ulonglong),
        ("used", ctypes.c_ulonglong),
    ]


class NvmlReader:
    """Graceful ctypes wrapper around nvml.dll (never raises on missing driver/GPU)."""

    def __init__(self, gpu_index: int = 0, clock: Callable[[], float] = time.monotonic) -> None:
        self._gpu_index = gpu_index
        self._clock = clock
        self._lib: Any = None
        self._dev: ctypes.c_void_p | None = None
        self._get_mem: Any = None
        self._initialized = False
        self.load_error: str | None = None
        self._init_nvml()

    @property
    def available(self) -> bool:
        return self._lib is not None and self._dev is not None and self._get_mem is not None

    def _candidate_paths(self) -> list[str]:
        if sys.platform != "win32":
            return ["libnvidia-ml.so.1", "libnvidia-ml.so"]
        candidates: list[str] = []
        windir = os.environ.get("WINDIR")
        if windir:
            sys32 = os.path.join(windir, "System32", "nvml.dll")
            if os.path.exists(sys32):
                candidates.append(sys32)
        candidates.append("nvml.dll")
        progfiles = os.environ.get("ProgramFiles")
        if progfiles:
            nvsmi = os.path.join(progfiles, "NVIDIA Corporation", "NVSMI", "nvml.dll")
            if os.path.exists(nvsmi):
                candidates.append(nvsmi)
        return candidates

    def _init_nvml(self) -> None:
        lib = None
        last_err: str | None = None
        for path in self._candidate_paths():
            try:
                lib = ctypes.CDLL(path)
                break
            except OSError as exc:
                last_err = str(exc)
        if lib is None:
            self.load_error = last_err or "nvml library not found"
            return
        try:
            init_fn = getattr(lib, "nvmlInit_v2", None) or getattr(lib, "nvmlInit")
            init_fn.argtypes = []
            init_fn.restype = ctypes.c_int
            rc = init_fn()
            if rc != 0:
                self.load_error = f"nvmlInit failed (code {rc})"
                return
            self._initialized = True
            self._lib = lib

            get_handle = getattr(lib, "nvmlDeviceGetHandleByIndex_v2", None) or getattr(
                lib, "nvmlDeviceGetHandleByIndex"
            )
            get_handle.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
            get_handle.restype = ctypes.c_int
            dev = ctypes.c_void_p()
            rc = get_handle(ctypes.c_uint(self._gpu_index), ctypes.byref(dev))
            if rc != 0 or not dev.value:
                self.load_error = f"nvmlDeviceGetHandleByIndex({self._gpu_index}) failed (code {rc})"
                return

            get_mem = getattr(lib, "nvmlDeviceGetMemoryInfo")
            get_mem.argtypes = [ctypes.c_void_p, ctypes.POINTER(_NvmlMemory)]
            get_mem.restype = ctypes.c_int

            self._dev = dev
            self._get_mem = get_mem
            self.load_error = None
        except (AttributeError, OSError) as exc:
            self.load_error = str(exc)
        finally:
            if self._initialized and not self.available:
                self.close()

    def read(self) -> tuple[float, float, float] | None:
        """Return (vram_free_mib, vram_total_mib, started_at) or None on failure."""
        if not self.available:
            return None
        started_at = self._clock()
        mem = _NvmlMemory()
        try:
            rc = self._get_mem(self._dev, ctypes.byref(mem))
        except OSError:
            return None
        if rc != 0 or mem.total == 0 or mem.free > mem.total:
            return None
        return float(mem.free) / _MIB, float(mem.total) / _MIB, started_at

    def close(self) -> None:
        if self._initialized and self._lib is not None:
            try:
                shutdown = getattr(self._lib, "nvmlShutdown", None)
                if shutdown is not None:
                    shutdown()
            except OSError:
                pass
        self._initialized = False
        self._dev = None
        self._get_mem = None
        self._lib = None


def _extract_status_vram(status: dict[str, Any] | None) -> tuple[float, float] | None:
    """Fallback GPU memory reading from /v1/status machine.gpu (total_mib - used_mib)."""
    if not isinstance(status, dict):
        return None
    machine = status.get("machine")
    if not isinstance(machine, dict):
        return None
    gpu = machine.get("gpu")
    if not isinstance(gpu, dict):
        return None
    total = gpu.get("total_mib")
    used = gpu.get("used_mib")
    if not (_is_valid_nonneg_number(total) and _is_valid_nonneg_number(used)):
        return None
    total_f = float(total)
    used_f = float(used)
    if total_f <= 0.0 or used_f > total_f:
        return None
    return total_f - used_f, total_f


class HostSensorProbe:
    """Combines Win32 memory readings and NVML (with optional /v1/status fallback)."""

    def __init__(
        self,
        *,
        gpu_index: int = 0,
        memory_reader: Any | None = None,
        nvml_reader: Any | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self.memory_reader = memory_reader if memory_reader is not None else Win32MemoryReader(clock=clock)
        self.nvml_reader = nvml_reader if nvml_reader is not None else NvmlReader(gpu_index=gpu_index, clock=clock)

    def sample(
        self,
        *,
        status: dict[str, Any] | None = None,
        status_started_at: float | None = None,
    ) -> HostSample:
        """Capture one host snapshot. Never raises; failures populate HostSample.error."""
        try:
            ram_free, ram_total, commit_free, commit_limit, ram_started = self.memory_reader.read()
        except Exception as exc:  # fail-closed
            return HostSample(
                ram_free_mib=None,
                ram_total_mib=None,
                commit_free_mib=None,
                commit_limit_mib=None,
                vram_free_mib=None,
                vram_total_mib=None,
                vram_source="unavailable",
                ram_started_at=self._clock(),
                vram_started_at=None,
                error=str(exc),
            )

        vram_free: float | None = None
        vram_total: float | None = None
        vram_started: float | None = None
        vram_source = "unavailable"

        nvml_reading = None
        try:
            nvml_reading = self.nvml_reader.read()
        except Exception:
            nvml_reading = None

        if nvml_reading is not None:
            vram_free, vram_total, vram_started = nvml_reading
            vram_source = "nvml"
        else:
            fallback = _extract_status_vram(status)
            if fallback is not None:
                vram_free, vram_total = fallback
                vram_started = status_started_at if status_started_at is not None else ram_started
                vram_source = "status_fallback"

        return HostSample(
            ram_free_mib=ram_free,
            ram_total_mib=ram_total,
            commit_free_mib=commit_free,
            commit_limit_mib=commit_limit,
            vram_free_mib=vram_free,
            vram_total_mib=vram_total,
            vram_source=vram_source,
            ram_started_at=ram_started,
            vram_started_at=vram_started,
            error=None,
        )

    def close(self) -> None:
        close_fn = getattr(self.nvml_reader, "close", None)
        if callable(close_fn):
            close_fn()
