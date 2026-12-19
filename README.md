# basalt-flex-governor

External, fail-closed RAM/VRAM elastic scaling governor for [`basalt-flex`](https://github.com/shiitake523/basalt-flex) on Windows 11 x64.

> Japanese guide: [README_JA.md](README_JA.md)

## Purpose & Relationship with `basalt-flex`

`basalt-flex` (commit `77ac93929` and later) implements fail-closed memory control primitives inside the engine—idle RAM resizing (`POST /v1/ram`), mid-decode RAM shrinking (`POST /v1/ram` with `mid_decode: true`), mid-decode RAM growth (`POST /v1/ram/grow`), and elastic VRAM reserve adjustment (`POST /v1/vram`)—while intentionally keeping autonomous scaling policies outside the engine.

`basalt-flex-governor` is an independent companion supervisor that:

1. **Requires zero engine modifications**: talks strictly to the public HTTP API (`/v1/status`, `/v1/ram`, `/v1/ram/grow`, `/v1/vram`).
2. **Couples process lifecycles cleanly**: wraps `basalt.exe serve ...` in a Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`), or attaches to an existing server PID in `attach` mode.
3. **Prioritizes emergency shrink (P0)**. The loopback restriction applies only to P3. P1 and P3 require direct NVML measurements.
4. **No third-party Python runtime packages**. Uses Python 3.12+ standard library and Win32 / NVML. Builds and editable installs require `setuptools>=77.0.0`.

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

The child starts suspended and resumes after assignment to a Windows Job Object. Closing the governor terminates processes in the job. The governor propagates the direct child’s exit code. HTTP waits for a loopback `[server] ready` line from the child. An explicit `--url` must match that origin.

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

Reports HTTP reachability, engine loading, host RAM, direct NVML and P3 capability separately. Sends no POSTs. A normal pass requires working RAM measurements, successful HTTP and a loaded engine. `--skip-http` checks only the host.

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

The server requires authentication on control endpoints when a key is configured. A child `--api-key-file` cannot be combined with another key source.

1. **Explicit key (`--api-key` in child command, governor `--api-key`, or `BASALT_API_KEY`)**: full control enabled (idle grow, mid-decode `RAM_MID` shrink, mid-decode `/v1/ram/grow`, and optional VRAM guard).
2. **`--auto-api-key`** requires other key sources to be unset. With `--write-key-file <path>`, the governor creates a new user-only file and passes its path via `--api-key-file`. Existing files are rejected. Without a file, the key appears in the child command line.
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
- P1 and P3 use only direct NVML. Cached `machine.gpu` is diagnostic. Default age limits are 100 ms for host measurements and 1,000 ms from the start of status retrieval (`status_fresh_ms`).
- One P3 worker allows P0 evaluation during the server’s wait of up to 120 seconds. The client defaults to `grow_http_timeout_s=35`. An unknown result blocks growth until the engine changes or a matching terminal ticket has zero reservation. With no expected ID, expiry requires zero reservation, no ID advance, an ended epoch and at least 35 seconds since submission.
- `run` reports 86 on direct child exit 86, server output `the engine exited (code 86)`, or a new `RAM_GROW_FAULT` in the tracked log generation. A lone `child_exit` is unconfirmed. HTTP alone cannot establish a silent nested engine’s exit code. `attach` never terminates its target.

## License

MIT — see [LICENSE](LICENSE).
