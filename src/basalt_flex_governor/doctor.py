"""Read-only environment and basalt-flex API capability diagnostics (`doctor`)."""
from __future__ import annotations

import json
import platform
import sys
import time
from typing import Any, TextIO

from basalt_flex_governor.client import BasaltClient, is_loopback_url
from basalt_flex_governor.config import GovernorConfig
from basalt_flex_governor.sensors import HostSensorProbe


def run_doctor(
    *,
    url: str,
    api_key: str | None,
    config: GovernorConfig,
    skip_http: bool = False,
    json_output: bool = False,
    probe: HostSensorProbe | None = None,
    client: BasaltClient | None = None,
    stdout: TextIO | None = None,
) -> int:
    """Inspect Win32 memory APIs, NVML availability, and basalt-flex /v1/status without mutating state."""
    out = stdout if stdout is not None else sys.stdout
    owns_probe = probe is None
    sensor_probe = probe if probe is not None else HostSensorProbe(gpu_index=config.gpu_index)
    http_client = (
        client
        if client is not None
        else BasaltClient(url, api_key=api_key, timeout_s=config.http_timeout_s)
    )

    try:
        checks: dict[str, Any] = {
            "platform": {
                "system": platform.system(),
                "release": platform.release(),
                "python": platform.python_version(),
                "ok": sys.version_info >= (3, 12),
            }
        }
        overall_ok = bool(checks["platform"]["ok"])

        # 1. HTTP probe (GET /v1/status only; zero mutating POSTs)
        status_data: dict[str, Any] | None = None
        status_started_at: float | None = None
        loopback = is_loopback_url(url)
        if skip_http:
            checks["http"] = {"skipped": True, "url": url, "is_loopback": loopback}
        else:
            resp = http_client.get_status()
            status_started_at = resp.started_at
            if resp.ok and resp.status_code == 200 and isinstance(resp.data, dict):
                status_data = resp.data
                ram = status_data.get("ram") if isinstance(status_data.get("ram"), dict) else {}
                vram = status_data.get("vram") if isinstance(status_data.get("vram"), dict) else {}
                checks["http"] = {
                    "ok": True,
                    "url": url,
                    "is_loopback": loopback,
                    "status_code": resp.status_code,
                    "elapsed_ms": round(resp.elapsed_ms, 2),
                    "auth_configured": bool(api_key),
                    "loaded": status_data.get("loaded") is True,
                    "loading": status_data.get("loading") is not False,
                    "engine_id": ram.get("engine_id"),
                    "capabilities": {
                        "ram_elastic": ram.get("elastic") is True,
                        "ram_mid_decode": ram.get("mid_decode") is True,
                        "ram_mid_decode_grow": ram.get("mid_decode_grow") is True,
                        "ram_mid_decode_grow_spec": ram.get("mid_decode_grow_spec") is True,
                        "grow_widths_mib": ram.get("grow_widths_mib"),
                        "dxgi_known": ram.get("dxgi_known"),
                        "vram_elastic": vram.get("elastic") is True,
                        "vram_evict": vram.get("evict") is True,
                        "mid_grow_usable": bool(
                            api_key
                            and loopback
                            and config.enable_mid_grow
                            and ram.get("elastic") is True and ram.get("mid_decode") is True
                            and isinstance(ram.get("engine_id"), str) and ram["engine_id"]
                            and status_data.get("asleep") is False and status_data.get("external_sleep") is False
                            and ((ram.get("mid_decode_grow") is True and ram.get("mid_decode_grow_spec") is False)
                                 or (ram.get("mid_decode_grow_spec") is True and ram.get("mid_decode_grow") is False))
                            and isinstance(ram.get("grow_widths_mib"), list) and 64 in ram["grow_widths_mib"]
                        ),
                    },
                }
            else:
                overall_ok = False
                hint = (
                    "authentication required: pass --api-key or set BASALT_API_KEY"
                    if resp.status_code == 401
                    else "verify basalt.exe serve is running and reachable at --url"
                )
                checks["http"] = {
                    "ok": False,
                    "url": url,
                    "is_loopback": loopback,
                    "status_code": resp.status_code,
                    "error": resp.error,
                    "hint": hint,
                }

        # 2. Host memory & NVML probe
        sample = sensor_probe.sample(status=status_data, status_started_at=status_started_at)
        now = time.monotonic()
        ram_ok, ram_err = sample.validate(now, config.fresh_ms, require_vram=False)
        vram_ok, vram_err = sample.validate(now, config.fresh_ms, require_vram=True)
        if not ram_ok:
            overall_ok = False

        checks["sensors"] = {
            "ram_ok": ram_ok,
            "ram_error": ram_err,
            "vram_ok": vram_ok,
            "vram_error": vram_err,
            "nvml_available": bool(getattr(sensor_probe.nvml_reader, "available", False)),
            "nvml_load_error": getattr(sensor_probe.nvml_reader, "load_error", None),
            "sample": sample.to_summary(),
        }

        http = checks["http"]
        loaded = http.get("loaded") is True and http.get("loading") is False
        direct = vram_ok and sample.vram_source == "nvml"
        caps = http.get("capabilities", {})
        usable = bool(loaded and ram_ok and direct and caps.get("mid_grow_usable"))
        if caps:
            usable = usable and status_started_at is not None and 0 <= now - status_started_at <= config.status_fresh_ms / 1000
            caps["mid_grow_usable"] = usable
        checks.update(http_reachable=None if skip_http else http.get("status_code", 0) > 0,
                      engine_loaded=loaded, host_ram_ok=ram_ok, nvml_vram_ok=direct, mid_grow_usable=usable)
        overall_ok = overall_ok and (skip_http or loaded)
        result = {"ok": overall_ok, "checks": checks}
        if json_output:
            out.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        else:
            out.write(f"[doctor] overall={'OK' if overall_ok else 'FAIL'}\n")
            for key in ("http_reachable", "engine_loaded", "host_ram_ok", "nvml_vram_ok", "mid_grow_usable"):
                out.write(f"[doctor] {key}={checks[key]}\n")
            p = checks["platform"]
            out.write(f"[doctor] platform: {p['system']} {p['release']} / Python {p['python']} (ok={p['ok']})\n")
            s = checks["sensors"]
            sm = s["sample"]
            out.write(
                f"[doctor] host memory: ok={s['ram_ok']} "
                f"ram_free={sm['ram_free_mib']}/{sm['ram_total_mib']} MiB "
                f"commit_free={sm['commit_free_mib']}/{sm['commit_limit_mib']} MiB"
                + (f" error={s['ram_error']}" if s["ram_error"] else "")
                + "\n"
            )
            out.write(
                f"[doctor] gpu vram: ok={s['vram_ok']} source={sm['vram_source']} "
                f"nvml_available={s['nvml_available']} "
                f"vram_free={sm['vram_free_mib']}/{sm['vram_total_mib']} MiB"
                + (f" note={s['nvml_load_error']}" if s["nvml_load_error"] else "")
                + "\n"
            )
            h = checks["http"]
            if h.get("skipped"):
                out.write(f"[doctor] http: skipped (url={h['url']}, loopback={h['is_loopback']})\n")
            elif h.get("ok"):
                caps = h["capabilities"]
                out.write(
                    f"[doctor] http: OK ({h['status_code']}, {h['elapsed_ms']} ms, loopback={h['is_loopback']}, "
                    f"loaded={h['loaded']}, engine_id={h['engine_id']})\n"
                )
                out.write(
                    f"[doctor] capabilities: ram_elastic={caps['ram_elastic']} mid_decode={caps['ram_mid_decode']} "
                    f"mid_decode_grow={caps['ram_mid_decode_grow']} mid_decode_grow_spec={caps['ram_mid_decode_grow_spec']} "
                    f"widths={caps['grow_widths_mib']} dxgi_known={caps['dxgi_known']} "
                    f"vram_elastic={caps['vram_elastic']} vram_evict={caps['vram_evict']} "
                    f"mid_grow_usable={caps['mid_grow_usable']}\n"
                )
            else:
                out.write(
                    f"[doctor] http: FAIL (url={h['url']}, status={h['status_code']}, error={h['error']}) "
                    f"- {h['hint']}\n"
                )
        out.flush()
        return 0 if overall_ok else 1
    finally:
        if owns_probe:
            sensor_probe.close()
