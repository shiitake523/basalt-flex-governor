# basalt-flex-governor

Windows 11 x64 環境で [`basalt-flex`](https://github.com/shiitake523/basalt-flex) の RAM / VRAM 弾性スケーリングを外部から fail-closed に監督するコンパニオンツールです。

> English guide: [README.md](README.md)

## 目的と `basalt-flex` との関係

`basalt-flex`（`77ac93929` 以降）は、アイドル時 RAM 伸縮（`POST /v1/ram`）、推論中 RAM 縮小（`POST /v1/ram` with `mid_decode: true`）、推論中 RAM 拡張（`POST /v1/ram/grow`）、弾性 VRAM リザーブ制御（`POST /v1/vram`）をエンジン側の厳格な安全床・帳簿付きで提供しつつ、「いつ・どれだけ増減するか」の自律判断ロジックは意図的にエンジン本体から分離しています。

`basalt-flex-governor` は、エンジン本体を一切改造せずに外部から制御する独立コンパニオンツールです：

1. **エンジン本体は無改造**：公開 HTTP API（`/v1/status`, `/v1/ram`, `/v1/ram/grow`, `/v1/vram`）のみを使用します。
2. **確実な起動・終了連動**：`run` モードでは Windows Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）で子プロセスツリーを結合し、`attach` モードでは既存エンジンの PID 終了を監視します。
3. **安全判定**　緊急縮小（P0）を最優先します。非ループバックで禁止する操作は P3 のみです。P1 と P3 は直接 NVML での計測を必要とします。
4. **実行時の外部 Python パッケージ依存はゼロ**　Python 3.12+ の標準ライブラリと Win32 / NVML を使用します。ビルド・編集可能インストールには `setuptools>=77.0.0` が必要です。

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

子を停止状態で生成し、Windows Job Object に登録してから実行します。監督終了時には Job 内のプロセスを終了し、直接の子が終了した場合は終了コードを伝播します。子のループバック `[server] ready` 行を確認するまでは HTTP 通信を行いません。明示した `--url` はこの接続先と一致させてください（同一 scheme・同一 port の `localhost` と `127.0.0.1` は同値として扱います）。`$env:BASALT_API_KEY` を設定すると、監督が自動的に保護 DACL の一時鍵ファイルを作成して子へ `--api-key-file` 経由で安全に引き渡し（子のコマンドラインへ平文キーを露出させない）、終了時に一時ファイルを自動削除します。

```powershell
$env:BASALT_API_KEY = "your-local-secret"
basalt-flex-governor run --config .\configs\rtx5070_32gb_example.json --log-jsonl .\gov.jsonl -- `
  .\bin\basalt.exe serve .\models\model.basalt --alias demo `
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

変更 POST は送信しません。HTTP 到達性、エンジンのロード、RAM、直接 NVML、P3 の利用条件を個別に表示します。通常は RAM 計測、HTTP 成功、ロード完了が終了コード 0 の条件です。`--skip-http` はホストのみを診断します。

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

公開版の `--api-key` は制御 API に認証を要求します。子の `--api-key-file` と他のキー指定は併用できません。

1. **明示キー指定（環境変数 `BASALT_API_KEY`、監督の `--api-key`、または子コマンドの `--api-key` / `--api-key-file`）**：全機能（アイドル拡張・推論中 `RAM_MID` 縮小・推論中 `/v1/ram/grow`・任意の VRAM 制御）を有効化します。`BASALT_API_KEY` または監督の `--api-key` を使用した場合、監督は保護 DACL の一時鍵ファイルを作成して `--api-key-file <path>` で子へ安全に引き渡し（子のコマンドラインへ平文キーを載せない）、終了時に自動削除します。子コマンドへ明示された `--api-key` / `--api-key-file` はそのまま尊重し、ユーザー所有の既存 `--api-key-file` は絶対に削除しません。
2. **`--auto-api-key`** は他のキー指定を解除して使用します。`--write-key-file <path>` の指定有無にかかわらず現ユーザー専用の保護 DACL 新規ファイルを作成し、子には `--api-key-file` でパスを渡します（子のコマンドラインへ平文キーは露出させません）。既存ファイルは拒否し、監督が作成した鍵ファイルは終了時に自動削除します。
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
- **起動タイムアウト（`startup_timeout_s`、既定 `120 s`・上限 `600 s`／総ロード上限 `startup_load_timeout_s`、既定 `900 s`・上限 `3600 s`）**：`run` モードでは初回の `engine_ready`（`loaded: true, loading: false`）へ到達するまで待機し、超過すると子プロセスツリーを安全終了します。`/v1/status` が `loading: true` を返している間は `startup_load_timeout_s` を上限としてタイムアウトを自動延長するため、大型モデルやコールド SSD でのロード途中で打ち切られず、かつロードハングも有限時間で終了できます。一方、`--lazy` や `--no-autoload` 付き起動（リクエストや `/load` まで `loaded: false, loading: false` のまま待機する構成）は無人 `run` モードではタイムアウト対象となるため、手動・遅延ロード構成では `attach` モードを使用してください。
- P1 / P3 は直接 NVML のみを使用します。`machine.gpu` は診断用のキャッシュです。ホスト計測は既定 100 ms、status は取得開始から既定 1,000 ms（`status_fresh_ms`）を超えると無効です。
- P3 専用ワーカーは最大1本です。サーバー側の待機上限は120秒で、クライアントの `grow_http_timeout_s` は既定35秒です。応答待ちの間も P0 を評価します。不明な結果はエンジン変更または予約ゼロとチケットの一致を確認するまで保留します。ID 不明時に限り、予約ゼロ、ID の進展なし、対象エポック終了、送信から35秒以上がそろえば解除します。
- `run` は直接の子の終了コード86、サーバーの `the engine exited (code 86)`、当該ログ世代の新しい `RAM_GROW_FAULT` を根拠に86を報告します。`child_exit` 単独では未確定です。出力もログもない配下エンジンの終了理由を HTTP だけで確定することはできません。`attach` は監視対象を終了させません。

## 実機結合検証サマリー（Milestone 2）

Windows 11 x64、Intel Core i7-14700、NVIDIA GeForce RTX 5070（VRAM 12 GiB、既定 250 W TDP、ドライバ `610.88`）、RAM 32 GiB 環境にて、`basalt-flex`（`qwen4exp`、エンジン `8aaba3402`、`bin/basalt.exe` SHA-256 `44b5e7847d78311c075939e5f3d9e0fb12cc62183d28a70046eb0d8adc40e783`）および `Qwen4-35B-A3B-Uncensored-NVFP4`（DFlash2 `spec=8`、`ctx=65536` INT8 KV、`vram-reserve-mib=1536`、`--max-running 1`）で実機検証を実施しました。

- **起動終了連動・認証・読取専用結合（Phase 2-A）**：
  - `--auto-api-key --write-key-file` により現ユーザー SID 限定・継承無効の保護 DACL ファイルを作成し、`--api-key-file` 経由で子プロセスへ連携（コマンドライン・コンソール・JSONL への生キー露出 `0`）。
  - `18.07 s` で `[server] ready` 捕捉および `engine_ready` 記録（`mid_decode_grow_spec: true`, `grow_widths_mib: [64]`）。稼働中 `doctor` は終了コード `0`・全項目 `true`。
  - `--dry-run` は P2/P3 計 38 件の `dry_run_action` を記録しつつ、`ram.commands_sent == 0`・`ram.last_grow == null`（変更 POST 送信 0）を確認。
  - 監督停止時に Windows Job Object 経由で Python サーバーおよび孫 C++ エンジン双方を `0.01 s` で完全終了（残留プロセス `0`）。`attach` モードでは監督停止後もサーバー生存、サーバー停止時に監督が `1.29 s`（exit `0`）で自動終了。
- **実機オート伸縮サイクル（Phase 2-B、`--resident-budget-gib 0.5`、`max_ram_budget_mib=4096`）**：
  - **P3 単独（`--no-idle-grow`）**：推論中の `/v1/ram/grow` が 3 回連続 `applied`（全回 `64 MiB` Mode B、開始停止 `2.92–8.00 ms`・publish 停止 `4.48–9.72 ms`、`ram_resident_mib` `1,593 -> 1,781 MiB`、`ram_dynamic_mib` `0 -> 187 MiB`、15 s 間隔・60 s I/O 予算厳守、CUDA エラー `0`・意図外 Graph 再 capture `0`・誤 exit 86 `0`）。
  - **P2 アイドル拡張**：アイドル中に `/v1/ram` が 3 回連続成功（`ram_resident_mib` `1,593 -> 3,125 MiB`、`ram_dynamic_mib` `0 -> 1,532 MiB`、`ram_ssd_experts` `6,437 -> 5,531`）。
- **監督なし vs 監督あり（P3 のみ）比較（Phase 2-C、`--resident-budget-gib 0.25`、思考プロンプト 5 問、`seed=42`、`max_tokens=4096`、破棄ウォームアップ 1 問、`--no-idle-grow`）**：

| 条件 | `ram_resident`（開始->終了） | P3 適用（`+MiB`） | P3 停止時間（`start / pub`） | Decode 平均 / 加重 | 総 Wall（5 問） | Expert Hit | RAM Swap / SSD ミス | エラー |
| --- | --- | --- | --- | ---: | ---: | ---: | --- | ---: |
| 監督なし（`A1`） | `1,337 -> 1,337 MiB` | `0 (+0)` | — | `216.04` / `212.47 tok/s` | `94.94 s` | `86.37%` | `6.77%` / `93.23%` | `0` |
| 監督あり P3（`B`） | `1,337 -> 1,463 MiB`* | `2 (+128)` | `56.43 / 28.53 ms`, `2.41 / 3.82 ms` | `217.56` / `210.61 tok/s` | `95.42 s` | `86.90%` | `9.18%` / `90.82%` | `0` |

*\*1 回目の `+64 MiB` は破棄ウォームアップ中（`1,337 -> 1,400 MiB`）、2 回目は Q4 中（`1,400 -> 1,463 MiB`）に適用。後続の 2 問ドリフト確認（`A2`）でセッション劣化なしを確認。*

- **率直な評価**：推論中 P3 自動拡張により、エラー 0 のまま SSD ミス比率は `-2.41 pt` 低下し、同時に OS ファイルキャッシュ増加時の RAM 安全床（`7,042 MiB`）および OS トリム沈静ゲートも意図どおりブレーキとして動作しました。一方、約 95 秒・5 問の短尺計測（全 SSD Expert 約 6,586 個のうち `+128 MiB` 拡張）では全体スループット（トークン加重 `-0.9%`・総 Wall `+0.5%`）に有意差はありませんでした。スループット面で明確な効果を得るには、より長時間のセッション（拡張回数の積み上げ）または P2 アイドル拡張との併用が必要です。

## ライセンス

MIT — [LICENSE](LICENSE) を参照してください。
