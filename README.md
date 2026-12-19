# basalt-flex-governor

External, fail-closed RAM/VRAM elastic scaling governor for [`basalt-flex`](https://github.com/shiitake523/basalt-flex) on Windows 11 x64.

> Japanese guide: [README_JA.md](README_JA.md)

## Purpose & Relationship with `basalt-flex`

`basalt-flex` (commit `77ac93929` and later) implements fail-closed memory control primitives inside the engine—idle RAM resizing (`POST /v1/ram`), mid-decode RAM shrinking (`POST /v1/ram` with `mid_decode: true`), mid-decode RAM growth (`POST /v1/ram/grow`), and elastic VRAM reserve adjustment (`POST /v1/vram`)—while intentionally keeping autonomous scaling policies outside the engine.

`basalt-flex-governor` is an independent companion supervisor that:

1. **Requires zero engine modifications**: talks strictly to the public HTTP API (`/v1/status`, `/v1/ram`, `/v1/ram/grow`, `/v1/vram`).
2. **Couples process lifecycles cleanly**: wraps `basalt.exe serve ...` in a Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`), or attaches to an existing server PID in `attach` mode.
3. **Operates fail-closed with hysteresis**: invalid or stale host sensor readings (`> 100 ms`), non-loopback targets, or `503 unknown` growth replies immediately halt expansion; emergency memory shrinking (P0) always takes highest priority.
4. **Has zero third-party dependencies**: runs on Python 3.12+ standard library and Win32/NVML `ctypes` only.

## Installation

Python 3.12+ on Windows 11 x64 is required.

```powershell
python -m pip install -e .
```

Or run directly from the source tree without installation:

```powershell
$env:PYTHONPATH = ".\src"
python -m basalt_flex_governor --help
```

## Subcommands

### 1. `run` (Recommended)

Launches `basalt.exe serve ...` inside a Windows Job Object. Closing the governor terminates the child process tree cleanly; if the child exits, the governor exits immediately and propagates its exit code (including dedicated diagnostics for exit code `86` / `RAM_GROW_FAULT`).

```powershell
$env:BASALT_API_KEY = "your-local-secret"
basalt-flex-governor run --config .\configs\rtx5070_32gb_example.json --log-jsonl .\gov.jsonl -- `
  .\bin\basalt.exe serve .\models\model.basalt --alias demo --api-key $env:BASALT_API_KEY `
  --max-running 1 --max-context 65536 --kv int8 --drafter dflash2 --spec 8 --suffix-draft 0 `
  --resident-experts --resident-budget-gib 1.0 --vram-elastic --vram-reserve-mib 1536 `
  --exp "elastic_kv_vram=1,ram_mid_grow=1,ram_mid_grow_spec=1,ram_grow_bg=2,ram_grow_bg_min_use_pct=25"
```

### 2. `attach`

Supervises an already-running `basalt-flex` server. When `--pid` is specified, the governor monitors that PID via Win32 `OpenProcess` / `WaitForSingleObject` and exits automatically once the engine stops (stopping the governor does **not** kill the attached engine).

```powershell
basalt-flex-governor attach --url http://127.0.0.1:8080 --pid 12345 --dry-run
```

### 3. `doctor`

Read-only diagnostics for Win32 `GlobalMemoryStatusEx`, NVML (`nvml.dll`), loopback checks, and `GET /v1/status` capability discovery. Never sends mutating POST requests. Returns exit code `0` on pass, `1` if a requirement is missing.

```powershell
basalt-flex-governor doctor --url http://127.0.0.1:8080
basalt-flex-governor doctor --skip-http --json
```

### Dry-Run Mode (`--dry-run`)

Both `run` and `attach` support `--dry-run`. In dry-run mode, the governor evaluates every tick and logs `dry_run_action` events to JSONL without sending any mutating `POST` requests to the server.

```powershell
basalt-flex-governor run --dry-run --log-jsonl .\dryrun.jsonl -- .\bin\basalt.exe serve .\models\model.basalt
```

## Authentication Policy (`--api-key`)

In `basalt-flex`, enabling `--api-key` unlocks `POST /v1/ram/grow` while requiring Bearer authentication on all endpoints. To avoid silently breaking unauthenticated local clients:

1. **Explicit key (`--api-key` in child command, governor `--api-key`, or `BASALT_API_KEY`)**: full control enabled (idle grow, mid-decode `RAM_MID` shrink, mid-decode `/v1/ram/grow`, and optional VRAM guard).
2. **`--auto-api-key` (opt-in)**: generates a random key (`secrets.token_urlsafe(24)`), passes it to the child, masks it in console output, and optionally writes it to a user-restricted file via `--write-key-file <path>`.
3. **No key configured**: launches the child without authentication, logs a clear warning, and automatically disables `POST /v1/ram/grow` while keeping idle RAM grow, mid-decode `RAM_MID` shrink, and VRAM guard available.

## Control Priority & Safety Constraints

Evaluated strictly top-to-bottom on a single control loop (`interval_s = 0.5` default), at most one action per tick:

- **P0 — Emergency RAM / Commit Shrink**: triggers after consecutive low-memory ticks (`ram_free < 3072 MiB` or `commit_free < 4096 MiB`), issuing `mid_decode: true` shrink during inference or `if_idle: true` when idle, followed by a `60 s` grow cooldown. Never blocked by OS working-set trim settling.
- **P1 — VRAM Pressure Guard (opt-in, `--enable-vram-guard`)**: steps `reserve_mib` up under sustained low VRAM and gradually returns to `base_vram_reserve_mib` after sustained headroom (in `run` mode, `--vram-reserve-mib` from the child command is automatically adopted as `base_vram_reserve_mib` unless explicitly set in `--config`). Holds RAM growth while VRAM regrow is pending.
- **P2 — Idle RAM Grow**: expands `resident_budget_mib` (`if_idle: true`) when `in_flight == 0` and RAM, Commit, and DXGI margins all clear their floors.
- **P3 — Mid-Decode RAM Grow (`POST /v1/ram/grow`)**: requires loopback (`127.0.0.1`, `::1`, `localhost`), Bearer auth, single in-flight request, fresh sensors (`<= 100 ms`), 4-axis safety floor + governor extra margin (`+512 MiB`), rolling I/O budget (`<= 256 MiB / 60 s`), exponential backoff on `409`, and strict recovery lock on `503 unknown` / timeouts.
  - DFlash2 (`mid_decode_grow_spec: true`): width intersection is strictly `64 MiB` only.
  - Plain decode (`mid_decode_grow: true`): defaults to `64 MiB`, with optional promotion to `128 MiB` after sustained high-utilization applies and extra headroom. `256 MiB` is sealed in v0.1.

## Known Limitations (v0.1)

- Primary target is Windows 11 x64 (Win32 `GlobalMemoryStatusEx` and Job Objects).
- `nvml.dll` is optional; if unavailable, VRAM reads fall back to `/v1/status` `machine.gpu`, or fail-closed if absent.
- On engine exit code `86` (`RAM_GROW_FAULT`), the governor emits a diagnostic report and exits with code `86` without auto-restarting.

## License

MIT — see [LICENSE](LICENSE).
