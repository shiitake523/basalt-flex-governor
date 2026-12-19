"""CLI entry point for `basalt-flex-governor` (run / attach / doctor)."""
from __future__ import annotations

import argparse
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence, TextIO

from basalt_flex_governor import __version__
from basalt_flex_governor.client import BasaltClient, is_loopback_url
from basalt_flex_governor.config import GovernorConfig, load_config_with_keys
from basalt_flex_governor.doctor import run_doctor
from basalt_flex_governor.loop import GovernorLoop, JsonlLogger
from basalt_flex_governor.policy import PolicyEngine
from basalt_flex_governor.process_win import ManagedProcess, PidWatcher
from basalt_flex_governor.sensors import HostSensorProbe

_DEFAULT_URL = "http://127.0.0.1:8080"
_READY_URL_RE = re.compile(r"\[server\]\s+ready\s+(https?://[^\s/]+)(?:/|\s|$)")


def detect_loopback_url_from_line(line: str) -> str | None:
    """Detect a loopback base URL strictly from basalt-flex `[server] ready  http://...` lines."""
    match = _READY_URL_RE.search(line)
    if not match:
        return None
    candidate = match.group(1).rstrip("/")
    return candidate if is_loopback_url(candidate) else None


def resolve_child_vram_reserve(cmd: Sequence[str]) -> int | None:
    """Extract and validate `--vram-reserve-mib` from child command arguments, if present."""
    raw = extract_child_flag(cmd, "--vram-reserve-mib")
    if raw is None:
        return None
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"child --vram-reserve-mib: expected non-negative integer, got {raw!r}") from exc
    if value < 0:
        raise ValueError(f"child --vram-reserve-mib: expected non-negative integer, got {value}")
    return value


def mask_secret(secret: str) -> str:
    """Return a masked representation of a secret suitable for console logs."""
    if len(secret) <= 6:
        return "***"
    return f"{secret[:3]}...{secret[-3:]}"


def extract_child_flag(cmd: Sequence[str], flag: str) -> str | None:
    """Extract the last value of `--flag VALUE` or `--flag=VALUE` from a child command."""
    prefix = flag + "="
    found: str | None = None
    idx = 0
    while idx < len(cmd):
        tok = cmd[idx]
        if tok == flag and idx + 1 < len(cmd):
            found = cmd[idx + 1]
            idx += 2
            continue
        if tok.startswith(prefix):
            found = tok[len(prefix) :]
        idx += 1
    return found


def resolve_url_from_child_cmd(cmd: Sequence[str], explicit_url: str | None = None) -> str:
    """Derive the local HTTP base URL from `--url` or the child command's `--host` / `--port`."""
    if explicit_url:
        return explicit_url.rstrip("/")
    host = extract_child_flag(cmd, "--host") or "127.0.0.1"
    port_raw = extract_child_flag(cmd, "--port") or "8080"
    try:
        port = int(port_raw)
        if not 1 <= port <= 65535:
            port = 8080
    except ValueError:
        port = 8080

    h = host.strip().strip("[]")
    if h in ("0.0.0.0", ""):
        h = "127.0.0.1"
    elif h == "::":
        h = "::1"

    if ":" in h:
        return f"http://[{h}]:{port}"
    return f"http://{h}:{port}"


def write_restricted_key_file(path: str | Path, key: str) -> Path:
    """Create a user-restricted key file fail-closed: lock ACL before writing the secret."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.close(fd)

    try:
        if sys.platform == "win32":
            username = (os.environ.get("USERNAME") or "").strip()
            if not username:
                raise OSError("cannot restrict key file ACL: USERNAME environment variable is not set")
            domain = (os.environ.get("USERDOMAIN") or "").strip()
            account = f"{domain}\\{username}" if domain else username
            res = subprocess.run(
                ["icacls", str(target), "/inheritance:r", "/grant:r", f"{account}:(R,W)"],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            if res.returncode != 0:
                detail = (res.stderr or res.stdout or "").strip()
                raise OSError(f"icacls failed (exit {res.returncode}) while locking key file: {detail}")
        else:
            os.chmod(target, 0o600)

        target.write_text(key + "\n", encoding="utf-8", newline="\n")
    except Exception:
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def resolve_run_auth(
    *,
    child_cmd: Sequence[str],
    cli_api_key: str | None,
    auto_api_key: bool,
    write_key_file: str | None,
    env: dict[str, str] | None = None,
) -> tuple[list[str], str | None, list[str]]:
    """Resolve `run` mode authentication policy without silently breaking unauthenticated clients."""
    env_map = os.environ if env is None else env
    cmd = list(child_cmd)
    child_key = extract_child_flag(cmd, "--api-key")
    env_key = (env_map.get("BASALT_API_KEY") or "").strip() or None
    notes: list[str] = []

    if auto_api_key:
        if cli_api_key or child_key:
            raise ValueError("--auto-api-key cannot be combined with --api-key")
        generated = secrets.token_urlsafe(24)
        cmd.extend(["--api-key", generated])
        if write_key_file:
            written = write_restricted_key_file(write_key_file, generated)
            notes.append(
                f"[governor] auto-generated API key ({mask_secret(generated)}) passed to child "
                f"and saved to {written}"
            )
        else:
            notes.append(
                f"[governor] auto-generated API key ({mask_secret(generated)}) passed to child "
                "(use --write-key-file to export it for external clients)"
            )
        return cmd, generated, notes

    if write_key_file:
        raise ValueError("--write-key-file requires --auto-api-key")

    if cli_api_key and child_key and cli_api_key != child_key:
        raise ValueError("conflicting --api-key values supplied to governor and child command")

    if child_key:
        notes.append(f"[governor] using --api-key from child command ({mask_secret(child_key)}); full controls enabled")
        return cmd, child_key, notes

    if cli_api_key:
        cmd.extend(["--api-key", cli_api_key])
        notes.append(
            f"[governor] forwarding governor --api-key ({mask_secret(cli_api_key)}) to child command; "
            "full controls enabled"
        )
        return cmd, cli_api_key, notes

    if env_key:
        cmd.extend(["--api-key", env_key])
        notes.append(
            f"[governor] forwarding BASALT_API_KEY ({mask_secret(env_key)}) to child command; "
            "full controls enabled"
        )
        return cmd, env_key, notes

    # Unauthenticated mode: never inject a hidden key; disable POST /v1/ram/grow automatically.
    notes.append(
        "[governor] warning: --api-key is not set; POST /v1/ram/grow (mid-decode RAM grow) is disabled. "
        "Operating with idle RAM grow, mid-decode RAM_MID shrink, and VRAM controls only."
    )
    return cmd, None, notes


def _add_common_policy_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", default=None, help="Path to JSON configuration file")
    parser.add_argument("--log-jsonl", default=None, help="Path to append structured JSONL events")
    parser.add_argument("--dry-run", action="store_true", default=None, help="Evaluate and log without sending POSTs")
    parser.add_argument("--interval-s", type=float, default=None, help="Control loop interval in seconds")
    parser.add_argument("--max-ram-budget-mib", type=int, default=None, help="Upper RAM budget cap in MiB")
    parser.add_argument("--enable-vram-guard", action="store_true", default=None, help="Enable opt-in P1 VRAM guard")
    parser.add_argument("--wide-width-mib", type=int, default=None, help="Wide P3 width for spec=0 (0 or 128)")
    parser.add_argument("--no-idle-grow", action="store_true", help="Disable P2 idle RAM grow")
    parser.add_argument("--no-mid-grow", action="store_true", help="Disable P3 mid-decode RAM grow")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="basalt-flex-governor",
        description="External fail-closed RAM/VRAM elastic scaling governor for basalt-flex.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Launch basalt.exe serve under a Windows Job Object and govern it")
    _add_common_policy_args(p_run)
    p_run.add_argument("--url", default=None, help="Override base URL (default derived from child --host/--port)")
    p_run.add_argument("--api-key", default=None, help="API key for Bearer auth (or set BASALT_API_KEY)")
    p_run.add_argument("--auto-api-key", action="store_true", help="Generate a random API key and pass it to child")
    p_run.add_argument("--write-key-file", default=None, help="Write --auto-api-key value to a restricted file")

    p_attach = sub.add_parser("attach", help="Attach to an already-running basalt-flex server")
    _add_common_policy_args(p_attach)
    p_attach.add_argument("--url", default=_DEFAULT_URL, help=f"Base URL of basalt-flex (default: {_DEFAULT_URL})")
    p_attach.add_argument("--pid", type=int, default=None, help="Target process PID to watch (exit when PID exits)")
    p_attach.add_argument("--api-key", default=None, help="API key for Bearer auth (defaults to BASALT_API_KEY)")

    p_doc = sub.add_parser("doctor", help="Inspect Win32 memory APIs, NVML, and basalt-flex capabilities (read-only)")
    p_doc.add_argument("--config", default=None, help="Optional JSON configuration file")
    p_doc.add_argument("--url", default=_DEFAULT_URL, help=f"Base URL of basalt-flex (default: {_DEFAULT_URL})")
    p_doc.add_argument("--api-key", default=None, help="API key for Bearer auth (defaults to BASALT_API_KEY)")
    p_doc.add_argument("--skip-http", action="store_true", help="Skip HTTP /v1/status probe and check host sensors only")
    p_doc.add_argument("--json", action="store_true", dest="json_output", help="Emit JSON diagnostic report")
    return parser


def _split_child_argv(argv: Sequence[str]) -> tuple[list[str], list[str]]:
    """Split CLI arguments at the first `--` separator so child flags are never consumed by argparse."""
    argv_list = list(argv)
    if "--" in argv_list:
        idx = argv_list.index("--")
        return argv_list[:idx], argv_list[idx + 1 :]
    return argv_list, []


def _load_effective_config(
    args: argparse.Namespace,
    *,
    child_cmd: Sequence[str] | None = None,
) -> GovernorConfig:
    if getattr(args, "config", None):
        cfg, explicit_keys = load_config_with_keys(args.config)
    else:
        cfg, explicit_keys = GovernorConfig(), frozenset()

    overrides: dict[str, Any] = {}
    if (
        getattr(args, "command", None) == "run"
        and "base_vram_reserve_mib" not in explicit_keys
        and child_cmd
    ):
        child_vram = resolve_child_vram_reserve(child_cmd)
        if child_vram is not None:
            overrides["base_vram_reserve_mib"] = child_vram

    for key in ("dry_run", "interval_s", "max_ram_budget_mib", "enable_vram_guard", "wide_width_mib"):
        val = getattr(args, key, None)
        if val is not None:
            overrides[key] = val
    if getattr(args, "no_idle_grow", False):
        overrides["enable_idle_grow"] = False
    if getattr(args, "no_mid_grow", False):
        overrides["enable_mid_grow"] = False
    return cfg.with_overrides(**overrides)


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    gov_argv, child_cmd = _split_child_argv(raw_argv)

    parser = _build_parser()
    try:
        args = parser.parse_args(gov_argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        config = _load_effective_config(args, child_cmd=child_cmd)
    except ValueError as exc:
        err.write(f"[governor] configuration error: {exc}\n")
        err.flush()
        return 2

    if args.command == "doctor":
        api_key = args.api_key or (os.environ.get("BASALT_API_KEY") or "").strip() or None
        return run_doctor(
            url=args.url,
            api_key=api_key,
            config=config,
            skip_http=args.skip_http,
            json_output=args.json_output,
            stdout=out,
        )

    if args.command == "run":
        if not child_cmd:
            err.write("[governor] error: `run` requires a child command after `--` (e.g. run -- basalt.exe serve ...)\n")
            err.flush()
            return 2
        try:
            final_cmd, api_key, notes = resolve_run_auth(
                child_cmd=child_cmd,
                cli_api_key=args.api_key,
                auto_api_key=args.auto_api_key,
                write_key_file=args.write_key_file,
            )
        except ValueError as exc:
            err.write(f"[governor] authentication configuration error: {exc}\n")
            err.flush()
            return 2
        except OSError as exc:
            err.write(f"[governor] failed to write restricted API key file: {exc}\n")
            err.flush()
            return 1

        for line in notes:
            err.write(line + "\n")
        err.flush()

        base_url = resolve_url_from_child_cmd(final_cmd, explicit_url=args.url)
        client = BasaltClient(
            base_url,
            api_key=api_key,
            timeout_s=config.http_timeout_s,
            grow_timeout_s=config.grow_http_timeout_s,
        )

        def _maybe_adopt_url(line: str) -> None:
            if args.url is not None:
                return
            detected = detect_loopback_url_from_line(line)
            if detected:
                client.adopt_base_url_once(detected)

        try:
            child = ManagedProcess(final_cmd, on_stdout_line=_maybe_adopt_url, on_stderr_line=_maybe_adopt_url)
        except OSError as exc:
            err.write(f"[governor] failed to launch child process: {exc}\n")
            err.flush()
            return 1

        probe = HostSensorProbe(gpu_index=config.gpu_index)
        policy = PolicyEngine(config)
        try:
            with JsonlLogger(args.log_jsonl) as logger:
                loop = GovernorLoop(
                    config=config,
                    client=client,
                    probe=probe,
                    policy=policy,
                    logger=logger,
                    mode="run",
                    auth_enabled=bool(api_key),
                    child_process=child,
                    stderr=err,
                )
                return loop.run()
        finally:
            probe.close()

    if args.command == "attach":
        api_key = args.api_key or (os.environ.get("BASALT_API_KEY") or "").strip() or None
        if not api_key:
            err.write(
                "[governor] warning: --api-key is not set; POST /v1/ram/grow (mid-decode RAM grow) is disabled. "
                "Operating with idle RAM grow, mid-decode RAM_MID shrink, and VRAM controls only.\n"
            )
            err.flush()

        watcher: PidWatcher | None = None
        if args.pid is not None:
            try:
                watcher = PidWatcher(args.pid)
            except (OSError, ValueError) as exc:
                err.write(f"[governor] failed to attach to PID {args.pid}: {exc}\n")
                err.flush()
                return 1

        probe = HostSensorProbe(gpu_index=config.gpu_index)
        client = BasaltClient(
            args.url,
            api_key=api_key,
            timeout_s=config.http_timeout_s,
            grow_timeout_s=config.grow_http_timeout_s,
        )
        policy = PolicyEngine(config)
        try:
            with JsonlLogger(args.log_jsonl) as logger:
                loop = GovernorLoop(
                    config=config,
                    client=client,
                    probe=probe,
                    policy=policy,
                    logger=logger,
                    mode="attach",
                    auth_enabled=bool(api_key),
                    pid_watcher=watcher,
                    stderr=err,
                )
                return loop.run()
        finally:
            if watcher is not None:
                watcher.close()
            probe.close()

    return 2
