# basalt-flex-governor

Windows 11 x64 環境で [`basalt-flex`](https://github.com/shiitake523/basalt-flex) の RAM / VRAM 弾性スケーリングを外部から fail-closed に監督するコンパニオンツールです。

> English guide: [README.md](README.md)

## 目的と `basalt-flex` との関係

`basalt-flex`（`77ac93929` 以降）は、アイドル時 RAM 伸縮（`POST /v1/ram`）、推論中 RAM 縮小（`POST /v1/ram` with `mid_decode: true`）、推論中 RAM 拡張（`POST /v1/ram/grow`）、弾性 VRAM リザーブ制御（`POST /v1/vram`）をエンジン側の厳格な安全床・帳簿付きで提供しつつ、「いつ・どれだけ増減するか」の自律判断ロジックは意図的にエンジン本体から分離しています。

`basalt-flex-governor` は、エンジン本体を一切改造せずに外部から制御する独立コンパニオンツールです：

1. **エンジン本体は無改造**：公開 HTTP API（`/v1/status`, `/v1/ram`, `/v1/ram/grow`, `/v1/vram`）のみを使用します。
2. **確実な起動・終了連動**：`run` モードでは Windows Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）で子プロセスツリーを結合し、`attach` モードでは既存エンジンの PID 終了を監視します。
3. **Fail-Closed ＆ ヒステリシス最優先**：センサー取得失敗・鮮度切れ（`> 100 ms`）・非ループバック URL・`503 unknown` 応答時は即座に拡張を停止し、緊急メモリ縮小（P0）を常に最優先します。
4. **外部パッケージ依存ゼロ**：Python 3.12+ の標準ライブラリおよび Win32 / NVML `ctypes` のみで動作します。

## インストール

Windows 11 x64 および Python 3.12+ が必要です。

```powershell
python -m pip install -e .
```

インストールせずソースツリーから直接実行することもできます：

```powershell
$env:PYTHONPATH = ".\src"
python -m basalt_flex_governor --help
```

## サブコマンド

### 1. `run`（推奨・基本）

`basalt.exe serve ...` を Windows Job Object 配下で起動・監視します。監督を終了すれば配下プロセスツリーも確実に終了し、逆にエンジンが終了すれば監督も終了コードを伝播して即終了します（終了コード `86` / `RAM_GROW_FAULT` 検出時は専用の重大診断を出力します）。

```powershell
$env:BASALT_API_KEY = "your-local-secret"
basalt-flex-governor run --config .\configs\rtx5070_32gb_example.json --log-jsonl .\gov.jsonl -- `
  .\bin\basalt.exe serve .\models\model.basalt --alias demo --api-key $env:BASALT_API_KEY `
  --max-running 1 --max-context 65536 --kv int8 --drafter dflash2 --spec 8 --suffix-draft 0 `
  --resident-experts --resident-budget-gib 1.0 --vram-elastic --vram-reserve-mib 1536 `
  --exp "elastic_kv_vram=1,ram_mid_grow=1,ram_mid_grow_spec=1,ram_grow_bg=2,ram_grow_bg_min_use_pct=25"
```

### 2. `attach`

既に起動している `basalt-flex` サーバーへ後付けで接続して監視・制御します。`--pid` を指定すると Win32 `OpenProcess` / `WaitForSingleObject` で対象 PID を監視し、エンジン終了と同時に監督も自動終了します（監督を終了しても既存エンジンは終了させません）。

```powershell
basalt-flex-governor attach --url http://127.0.0.1:8080 --pid 12345 --dry-run
```

### 3. `doctor`

変更 POST を一切送らず、Win32 `GlobalMemoryStatusEx`、NVML（`nvml.dll`）、ループバック判定、`GET /v1/status` の capability を単発診断します。正常時は終了コード `0`、要件不足時は `1` を返します。

```powershell
basalt-flex-governor doctor --url http://127.0.0.1:8080
basalt-flex-governor doctor --skip-http --json
```

### Dry-Run モード（`--dry-run`）

`run` / `attach` の両方で `--dry-run` を指定できます。変更系 `POST` を一切送信せず、各ティックの判断結果のみを JSONL（`dry_run_action` イベント）へ記録します。

```powershell
basalt-flex-governor run --dry-run --log-jsonl .\dryrun.jsonl -- .\bin\basalt.exe serve .\models\model.basalt
```

## 認証ポリシー（`--api-key`）

`basalt-flex` では `--api-key` を有効化すると `POST /v1/ram/grow` が解禁される一方、全エンドポイントで Bearer 認証が必須になります。無認証前提の既存クライアントを壊さないよう、以下の 3 経路を厳密に分離しています：

1. **明示キー指定（子コマンドの `--api-key`、監督の `--api-key`、または環境変数 `BASALT_API_KEY`）**：全機能（アイドル拡張・推論中 `RAM_MID` 縮小・推論中 `/v1/ram/grow`・任意の VRAM 制御）を有効化します。
2. **`--auto-api-key`（明示オプトイン）**：`secrets.token_urlsafe(24)` で一時キーを生成して子プロセスへ渡し、コンソールにはマスク表示のみ出力します。必要に応じて `--write-key-file <path>` で現ユーザー限定権限ファイルへ書き出せます。
3. **未指定（無認証起動）**：勝手にキーを注入せず無認証のまま起動し、起動警告を出して `POST /v1/ram/grow` を自動抑止します（アイドル時 RAM 拡張・推論中 `RAM_MID` 縮小・VRAM 制御は利用可能）。

## 制御優先順位と安全制約

単一制御ループ（既定 `interval_s = 0.5` 秒）で上から厳格に評価し、1 ティックにつき最大 1 アクションのみ実行します：

- **P0 — 緊急 RAM / Commit 縮小**：空き RAM（既定 `< 3072 MiB`）または空き Commit（既定 `< 4096 MiB`）の連続圧迫で発火。推論中なら `mid_decode: true`、アイドルなら `if_idle: true` で縮小し、`60 s` 間すべての拡張を抑止します。OS トリム沈静中でも止めません。
- **P1 — VRAM 圧迫退避・復帰（オプトイン：`--enable-vram-guard`）**：空き VRAM の連続低下で `reserve_mib` を段階加算し、十分な余裕が持続したら `base_vram_reserve_mib` へ段階復帰します（`run` モードでは `--config` に `base_vram_reserve_mib` が未指定の場合、子コマンドの `--vram-reserve-mib` を自動採用します）。VRAM 復帰待ち中は RAM 拡張を抑止します。
- **P2 — アイドル時 RAM 拡張**：`in_flight == 0` かつ RAM / Commit / DXGI の各安全床を満たす場合に `if_idle: true` で段階拡張します。
- **P3 — 推論中 RAM 拡張（`POST /v1/ram/grow`）**：ループバック（`127.0.0.1`, `::1`, `localhost`）、Bearer 認証、単一推論中（`in_flight == 1`）、鮮度内センサー（`<= 100 ms`）、エンジン 4 軸安全床＋監督マージン（`+512 MiB`）、60 秒ローリング I/O 予算（`<= 256 MiB`）、`409` 指数バックオフ、`503 unknown` / タイムアウト時の回復ロックをすべて満たす場合のみ実行します。
  - DFlash2（`mid_decode_grow_spec: true`）：承認幅の積集合により **`64 MiB` 固定**。
  - 通常デコード（`mid_decode_grow: true`）：既定 `64 MiB`。連続高使用率の成功＋余裕条件を満たす場合のみ任意で `128 MiB` へ昇格。`256 MiB` は v0.1 では封印。

## 制約事項（v0.1）

- 主対象は Windows 11 x64（Win32 `GlobalMemoryStatusEx` および Job Object）です。
- `nvml.dll` は任意です。未導入・取得不可時は `/v1/status` の `machine.gpu` にフォールバックし、それも取得不可の場合は fail-closed で VRAM 依存制御を停止します。
- エンジン終了コード `86`（`RAM_GROW_FAULT`）検出時は重大診断を出力し、自動再起動を行わず終了コード `86` で終了します。

## ライセンス

MIT — [LICENSE](LICENSE) を参照してください。
