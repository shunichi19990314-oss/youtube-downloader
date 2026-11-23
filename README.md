# YouTube Downloader on Railway

ブラウザからURLを貼るだけで **MP4動画 / MP3音声 / M4A音声** を取得できる、
Railway向けセルフホスト型ダウンローダーです。

`FastAPI` + `yt-dlp` + `ffmpeg` + `Deno`（YouTubeのJSチャレンジ解決に必須）を
1つのDockerイメージにまとめ、**Volumeなし（一時ディスクのみ）** で動くように設計しています。
生成ファイルはストリーミング配信が完了した瞬間に自動削除されるため、
Free / Trial プランの **1GB** という一時ストレージでも破綻しません。

---
## 🌐 English

Self-hosted **YouTube downloader for Railway** - paste a URL in the browser and get **MP4 video / MP3 / M4A audio**. One Docker image with **FastAPI + yt-dlp + ffmpeg + Deno** (required for the YouTube JS challenge), designed to run **without a volume** on the 1 GB free-tier disk: files are deleted the moment streaming completes.

- Async job queue + progress polling + HTTP Range streaming (survives Railway's 15-min / 5-min edge limits)
- Protect your deployment with `ACCESS_TOKEN` - please use it only for content you have the rights to

## ⚠️ 先に読むこと（利用規約・法務）

- YouTubeの利用規約は、原則として動画のダウンロードを禁止しています。
  **自分が権利を持つ動画**、**クリエイティブ・コモンズ等で許諾された素材**、
  **権利者から明示的に許可を得たコンテンツ** のみにご利用ください。
- 公開ドメインで誰でも使える状態にすると、第三者の著作権侵害の道具になり得ます。
  **必ず `ACCESS_TOKEN` を設定** してください（本READMEの[セキュリティ](#セキュリティチェックリスト)参照）。
- 通信量（egress）は従量課金です。使い捨てURLをSNSに貼られると請求が跳ねます。
- 本コードはMIT相当の自由な改変を想定したひな形です。運用判断はご自身でお願いします。

---

## アーキテクチャ

```
┌──────────┐  POST /api/jobs   ┌───────────────────────────────┐
│ Browser  │ ────────────────► │ FastAPI (uvicorn, 1 worker)   │
│ (静的HTML)│                   │                               │
│          │  GET /api/jobs/{id}│  ┌─ Semaphore(同時実行数) ──┐  │
│ 900ms毎に │ ◄──────────────── │  │ asyncio.to_thread        │  │
│ ポーリング│   進捗/状態 JSON   │  │   └─ yt-dlp ──► Deno(EJS)│  │
│          │                   │  │        └─ ffmpeg (merge/  │  │
│          │  GET /api/jobs/   │  │           mp3 encode)     │  │
│          │      {id}/stream  │  └────────────────────────────┘  │
│          │ ◄──────────────── │      /tmp/ytdl/<job-id>/         │
└──────────┘  206/200 + Range  │      └─ 配信完了 → rmtree        │
                               └───────────────────────────────┘
```

### なぜ「同期ダウンロード」ではダメなのか

Railwayのエッジプロキシには次の制約があります（[Specs & Limits](https://docs.railway.com/networking/public-networking/specs-and-limits)）。

| 制約 | 値 |
|---|---|
| データ転送が続くリクエストの上限 | **最大15分** |
| 無通信で切断されるまでの時間 | **5分** |
| リクエストボディのアップロード上限 | 5分 |

大きな動画の変換（特にMP3エンコード）は数分かかり、その間ブラウザには
1バイトも流れません。同期実装だと **5分で504** になります。

そのため本アプリは **ジョブを非同期実行 → ポーリングで進捗取得 → 完成後にRange対応ストリーミング**
という3段構成にしています。各HTTPリクエストは常に数ミリ秒〜数分で完了するため、
エッジの制限に一切かかりません。

### 一時ストレージ（Volumeなし）で運用する工夫

| 施策 | 効果 |
|---|---|
| ジョブごとに `/tmp/ytdl/<job-id>/` を用意 | 後片付けが `rmtree` 一発 |
| 配信が**完全に**終わった瞬間に削除（`DELETE_AFTER_DOWNLOAD`） | 1GBを常に空ける |
| ダウンロード前のメタデータ取得で推定サイズを検査 | 上限超えを**着手前**に拒否 |
| ダウンロード中も進捗フックで実バイト数を監視 | 推定が外れても強制中断 |
| `FILE_TTL_SEC`（既定10分）で未回収ファイルを掃除 | 放置ファイルの蓄積を防止 |
| 空き容量が `MAX_FILE_MB × 2.5` を切ったら 507 | ディスク枯渇による全滅を防止（結合時の2倍消費を織り込み） |
| 同時実行数を Semaphore で制限（既定 1） | Free の 0.5GB RAM / 1vCPU を守る |

> **ディスク消費の目安**: 映像と音声を別々に落として ffmpeg で結合するため、
> ピーク時は **最終ファイルの約2倍** を使います（結合後に中間ファイルは自動削除）。
> 1GB の一時ストレージなら `MAX_FILE_MB=300〜400` が安全圏です。
> 同時実行数を N にすると ピーク ≈ 2 × `MAX_FILE_MB` × N になります。

> **Rangeリクエスト対応** なので、途中で回線が切れてもブラウザはレジュームできます。
> 部分配信（206）では削除しないため、取り直しにも耐えます。

---

## ディレクトリ構成

```
youtube-downloader/
├── Dockerfile            # python:3.12-slim + ffmpeg + tini
├── railway.json          # Dockerfileビルド / healthcheck / replicas=1
├── requirements.txt      # fastapi, uvicorn, yt-dlp[default], deno
├── .env.example          # 全環境変数の説明つき雛形
├── app/
│   ├── main.py           # ルーティング・認証・Rangeストリーミング
│   ├── downloader.py     # yt-dlp ラッパ（形式選択/進捗/上限/エラー翻訳）
│   ├── jobs.py           # ジョブストア（メモリ内）+ TTL掃除
│   ├── security.py       # URL検証(SSRF)・トークン認証・レート制限
│   ├── config.py         # 環境変数の一元管理
│   ├── util.py           # 依存ゼロの純関数（Range解析ほか）
│   ├── templates/index.html
│   └── static/{app.js,style.css}
.github/workflows/
│   ├── deploy.yml        # push → テスト → railway up --ci
│   └── bump-ytdlp.yml    # 週次で yt-dlp を自動更新 & 再デプロイ
├── requirements-dev.txt  # テスト用（httpx / pytest）
├── tools/make_preview.py # UIの静的プレビュー生成（依存なし）
├── docs/ui-preview.html  # ↑の出力。デプロイ前に見た目を確認できる
└── tests/
    ├── test_app.py       # 純粋ロジック（依存パッケージ不要・124項目）
    ├── test_http.py      # HTTP層（fastapi等をスタブ化・依存不要）
    └── test_live.py      # 実物の yt-dlp/Deno/ffmpeg でE2E（要 requirements-dev）
```

> **UIを先に確認したい場合**: `docs/ui-preview.html` をブラウザで開くと、
> ダウンロード中／完了／失敗／期限切れ／待機中 の各状態を再現した静的プレビューが見られます。
> 実際のテンプレートとCSSから生成しているので、UIを変えたら
> `python3 tools/make_preview.py` で作り直せます。

---

## Railwayへデプロイ

### 方法A: Railway CLI（一番速い）

```bash
# 1. CLI をインストール（いずれか）
bash <(curl -fsSL railway.com/install.sh)     # 公式スクリプト
npm i -g @railway/cli                         # npm
brew install railway                          # macOS

# 2. ログイン
railway login

# 3. このディレクトリで初期化 → デプロイ
cd youtube-downloader
railway init          # プロジェクト名を聞かれる
railway up            # ビルド & デプロイ（ログが流れる）

# 4. 公開ドメインを発行
railway domain

# 5. アクセストークンを設定（強く推奨）
railway variable set ACCESS_TOKEN="$(openssl rand -hex 24)"
#   ↑ 表示された値を控えておく。ブラウザで ?token=<値> を付けて開く

# 6. 確認
railway logs          # 実行ログ
railway open          # ダッシュボード
```

### 方法B: ダッシュボード + GitHub

1. GitHubにリポジトリを作ってpush
   ```bash
   git init && git add -A && git commit -m "YouTube downloader"
   git branch -M main
   gh repo create youtube-downloader --private --source=. --push   # or 手動で作成
   ```
2. [railway.com](https://railway.com) → **New Project** → **Deploy from GitHub repo** → リポジトリ選択
3. `railway.json` により **Dockerfileビルド / healthcheck=/health / replicas=1** が自動適用されます
4. サービスの **Settings → Networking → Public Networking → Generate Domain**
5. **Variables** に `ACCESS_TOKEN` を追加（下の表を参照）

> `railway.json` を置いているので、Builder は自動で **DOCKERFILE** になります。
> Nixpacks/Railpack でビルドされると ffmpeg と Deno が入らず動かないため、
> ダッシュボードの Service → Settings → Build で **Dockerfile** が選ばれていることを確認してください。

### デプロイ後の動作確認

```bash
BASE="https://<your-domain>.up.railway.app"
TOKEN="<ACCESS_TOKEN>"

curl -s "$BASE/health"                              # 認証不要
curl -s -H "Authorization: Bearer $TOKEN" "$BASE/api/config"
curl -s -H "Authorization: Bearer $TOKEN" "$BASE/api/stats"

# ジョブ作成 → 状態確認 → ダウンロード
JOB=$(curl -s -X POST "$BASE/api/jobs" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"url":"https://www.youtube.com/watch?v=dQw4w9WgXcQ","kind":"mp3","bitrate":"192"}' \
  | python3 -c 'import sys,json;print(json.load(sys.stdin)["id"])')

watch -n1 "curl -s -H 'Authorization: Bearer $TOKEN' $BASE/api/jobs/$JOB | python3 -m json.tool"

curl -L -H "Authorization: Bearer $TOKEN" -OJ "$BASE/api/jobs/$JOB/stream"
```

---

## 環境変数リファレンス

すべて **Railway → Service → Variables** で設定します（`.env.example` にも同じ説明があります）。

### 必須級

| 変数 | 既定値 | 説明 |
|---|---|---|
| `ACCESS_TOKEN` | *(空)* | **公開ドメインでは必ず設定**。空だと誰でも使えます。`?token=` / `Authorization: Bearer` / Cookie のいずれかで提示 |
| `PORT` | `8080` | Railwayが自動注入。手動設定不要 |

### 上限・ストレージ

| 変数 | 既定値 | 説明 |
|---|---|---|
| `WORK_DIR` | `/tmp/ytdl` | 一時ファイル置き場。**Volumeを付けない限り変更しないこと** |
| `MAX_FILE_MB` | `300` | 1ファイルの上限。**ffmpeg の結合中は最終サイズの約2倍のディスクを消費する**ため、1GB の一時ストレージなら 300〜400 が安全圏 |
| `MAX_DURATION_SEC` | `0` | 動画の長さ上限（秒）。`0` = 無制限。長時間ライブ配信を弾くのに有効 |
| `FILE_TTL_SEC` | `600` | 完成ファイルの保持秒数 |
| `JOB_TTL_SEC` | `3600` | ジョブ履歴の保持秒数 |
| `DELETE_AFTER_DOWNLOAD` | `true` | 完全配信後に即削除。`false` にすると TTL まで残す |

### 同時実行・レート

| 変数 | 既定値 | 説明 |
|---|---|---|
| `MAX_CONCURRENT_DOWNLOADS` | `1` | 同時に走らせる yt-dlp の数。**Free (0.5GB RAM) では 1 推奨** |
| `MAX_QUEUED_JOBS` | `10` | これを超えると 503 |
| `CONCURRENT_FRAGMENTS` | `4` | 1ジョブ内の分割DL並列数（CPUが足りなければ下げる） |
| `DOWNLOAD_TIMEOUT_SEC` | `900` | 進捗が止まったジョブの放棄時間 |
| `RATE_LIMIT_PER_HOUR` | `20` | IP毎の1時間あたりDL要求数。`0` = 無制限 |

### URLポリシー（SSRF対策）

| 変数 | 既定値 | 説明 |
|---|---|---|
| `ALLOWED_DOMAINS` | `youtube.com,youtu.be,youtube-nocookie.com,m.youtube.com` | 許可ドメイン（サブドメイン含む） |
| `ALLOW_ANY_SITE` | `false` | `true` で yt-dlp 対応の全サイト許可。**公開インスタンスでは非推奨**（SSRF・法的リスク増） |

> どちらの場合も、名前解決結果がプライベート／ループバック／リンクローカル（`169.254.169.254` など）
> に向くURLは拒否します。DNSリバインディングは防げないため、`ALLOW_ANY_SITE=true` は
> 信頼できる利用者だけに限定してください。

### yt-dlp チューニング

| 変数 | 既定値 | 説明 |
|---|---|---|
| `YOUTUBE_COOKIES` | *(空)* | Netscape形式 cookies.txt の**中身**をそのまま貼る。年齢制限・メンバー限定動画に必要 |
| `COOKIES_FILE` | *(空)* | 代わりにファイルパスを指定（Volume/ローカル開発用） |
| `PROXY_URL` | *(空)* | `http://user:pass@host:port`。YouTubeがデータセンターIPを弾く場合に有効 |
| `YTDLP_EXTRACTOR_ARGS` | *(空)* | `--extractor-args` 相当。例: `youtube:player_client=web_embedded,android`（複数IEは `\|` 区切り） |
| `REMOTE_COMPONENTS` | *(空)* | `github` または `npm`。同梱のEJSスクリプトが古い時に実行時取得させる |
| `USER_AGENT` | *(空)* | yt-dlp の User-Agent 上書き |
| `FFMPEG_PATH` | *(空)* | ffmpeg が PATH に無い場合のみ |
| `YTDLP_LOGS` | `true` | yt-dlp の警告/エラーをアプリログへ流す（**true推奨**） |
| `DEBUG` | `false` | アプリのログレベルを DEBUG に |

---

## Railway固有のチューニング

### プラン別の現実的な設定

出典: [Pricing Plans](https://docs.railway.com/reference/pricing)
※ RAM / vCPU は **プラン全体の上限**（レプリカ数で分配されます）

| プラン | RAM / vCPU（上限・合計） | 一時ストレージ | 推奨設定 |
|---|---|---|---|
| **Trial**（$5クレジット付与） | 1 GB / 2 vCPU | **1 GB** | `MAX_FILE_MB=400`, `MAX_CONCURRENT_DOWNLOADS=1` |
| **Free**（$1/月） | 0.5 GB / 1 vCPU | **1 GB** | `MAX_FILE_MB=300`, `MAX_CONCURRENT_DOWNLOADS=1` |
| **Hobby**（$5/月、$5分の利用込み） | 最大 48 GB / 48 vCPU | **100 GB** | `MAX_FILE_MB=4000`, `MAX_CONCURRENT_DOWNLOADS=4`, 1440p/4Kも可 |

> **Network egress は $0.05/GB**（全プラン共通）。
> 100MB の動画を20本配信 ≈ $0.10。YouTube → Railway の受信は課金対象外です。
> Hobby なら月額 $5 の利用枠に収まる限り追加課金はありません。

### レプリカは必ず 1

ジョブ状態はプロセス内メモリにあります。**2レプリカにすると、
ジョブを作ったインスタンスとポーリング先がずれて 404 になります。**
`railway.json` で `"numReplicas": 1` を固定済みですが、ダッシュボードから変更しないでください。

スケールアウトしたい場合は [拡張アイデア](#拡張アイデア) の Redis 版を参照。

### ヘルスチェック

`railway.json` の `healthcheckPath: /health` を使用。
`/health` は **認証を免除** しているので `ACCESS_TOKEN` を設定しても落ちません。
重い処理はしていないので、タイムアウトは既定のままで問題ありません。

### 大きなファイルを扱うなら Volume を検討

一時ストレージ 1GB が足りない（4K動画・長時間配信）場合は、
Volume を `/data` にマウントして `WORK_DIR=/data` を設定するだけで切り替わります
（コード変更不要）。Volume は **Hobbyプラン以上**・**$0.15/GB/月**。
ただし Volume を使うと「配信後即削除」の恩恵は残しつつも、
障害時のゴミ掃除は TTL スイーパ頼みになります。

---

## 使い方

### Web UI

`https://<your-domain>.up.railway.app/?token=<ACCESS_TOKEN>` を開くだけ。

1. URLを貼る（`dQw4w9WgXcQ` のような動画IDだけでも可）
2. 形式を選ぶ — **動画 (MP4)** / **音声 (MP3)** / **音声 (M4A・無変換)**
3. 画質（≤1080p など）またはビットレート（128〜320kbps）を選ぶ
4. 「ダウンロード」→ 進捗バー（速度・残り時間つき）
5. 完成したら「ファイルを保存」

> 複数URLを連続で投げると、`MAX_CONCURRENT_DOWNLOADS` の数だけ並行し、残りは待機します。
> 各カードの ✕ でキャンセルできます。

### API

| Method | Path | 説明 |
|---|---|---|
| `GET` | `/health` | 生存確認（認証不要） |
| `GET` | `/api/config` | UIが使う設定（上限・形式・許可ドメイン） |
| `GET` | `/api/stats` | バージョン・ジョブ数・ディスク空き・レート残 |
| `POST` | `/api/jobs` | ジョブ作成 → `202` + ジョブJSON |
| `GET` | `/api/jobs` | 自分のIPの直近ジョブ一覧 |
| `GET` | `/api/jobs/{id}` | 状態・進捗 |
| `DELETE` | `/api/jobs/{id}` | キャンセル / 破棄 |
| `GET` | `/api/jobs/{id}/stream` | 本体取得（`Range` 対応、完全配信後に削除） |
| `GET` | `/api/docs` | OpenAPI (Swagger UI) |

**POST /api/jobs**
```json
{ "url": "https://youtu.be/dQw4w9WgXcQ", "kind": "mp4", "height": 720, "bitrate": "192" }
```
- `kind`: `mp4` | `mp3` | `m4a`
- `height`: 2160/1440/1080/720/480/360 に切り詰め
- `bitrate`: `128`/`192`/`256`/`320`（`mp3` のみ）

**ジョブの状態遷移**
```
queued → metadata → downloading → processing → ready → (expired)
                                              ↘ error / cancelled
```

**エラーコード**

| Code | 意味 |
|---|---|
| `400 invalid_request` | URLが不正・許可外ドメイン・未知の kind・スキーマ違反（Pydanticの422も400に正規化。`detail` は必ず文字列） |
| `401 unauthorized` | トークン不正 |
| `404 not_found` | ジョブID不明 |
| `409 not_ready` | まだ完成していない |
| `410 expired` | ファイルは既に削除済み（再生成してください） |
| `416` | Range が満たせない |
| `429 rate_limited` | 時間あたりの上限超過（`Retry-After` ヘッダ付き） |
| `503 busy` | 待機キューが満杯 |
| `507 disk_full` | 一時ストレージの空き不足 |

---

## ローカル開発

### Docker（本番と同じ構成・推奨）

```bash
cd youtube-downloader
docker build -t yt-dl .
docker run --rm -p 8080:8080 \
  -e ACCESS_TOKEN=devtoken -e MAX_FILE_MB=200 \
  yt-dl
# → http://localhost:8080/?token=devtoken
```

### Python 直接（ffmpeg と Deno が必要）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# macOS:  brew install ffmpeg     (deno は pip で入ります)
# Debian: sudo apt install ffmpeg

WORK_DIR=/tmp/ytdl ACCESS_TOKEN=dev MAX_FILE_MB=200 \
  uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload
```

### 依存パッケージなしでテスト

`tests/` は **fastapi も yt-dlp もインストールせずに** 走ります
（`test_http.py` は両者を最小スタブに差し替えてHTTP層を検証します）。

```bash
python3 tests/test_app.py    # Range解析・URL検証・レート制限・ジョブストア・形式選択…
python3 tests/test_http.py   # ルーティング・206/416・429/507・配信後削除のライフサイクル…
python3 tools/make_preview.py  # docs/ui-preview.html を再生成
```

### 実物でのE2E検証（デプロイ前に強くおすすめ）

```bash
pip install -r requirements-dev.txt   # fastapi / uvicorn / yt-dlp / deno / httpx
# ffmpeg が必要:  macOS: brew install ffmpeg  |  Debian: apt install ffmpeg
python3 tests/test_live.py                       # 既定は "Me at the zoo"（19秒）
python3 tests/test_live.py https://youtu.be/XXXX # 任意のURLで
```

`test_live.py` は **YouTubeに依存しない自己完結の検証**を含みます。
ffmpegでサンプル動画（H.264+AAC の mp4 と VP9+Opus の webm）を生成して
localhost に配信し、yt-dlp の generic extractor 経由でフルパイプラインを回します:

| 検証ケース | 期待結果 |
|---|---|
| `mp4` ← H.264+AAC | .mp4 / h264+aac（パススルー） |
| `mp4` ← VP9+Opus webm | **.mp4 にリマックス（vp9+opus のまま・再エンコードなし）** |
| `mp3` ← AAC / Opus | .mp3 / mp3 にトランスコード |
| `m4a` ← AAC | **ストリームコピー**（無音質劣化・CPUほぼゼロ） |
| `m4a` ← Opus | AAC にトランスコード |
| 全ケース | ffprobeで実ストリーム検証 → Range 206 → 200 byte-exact → **配信後にファイル削除** → 再要求で410 → WORK_DIR残留0バイト |

YouTube本体へのアクセスはデータセンターIPだと **botチェックで弾かれるのが普通**です。
その場合テストは失敗ではなく `SKIP` として報告します（コードではなく環境側の問題）。
本番で回避するには `YOUTUBE_COOKIES` / `PROXY_URL` を設定してください。

> **なぜ webm → mp4 リマックスが必要か**: `merge_output_format=mp4` は「映像と音声を
> 別々に落として結合するとき」しか効きません。指定画質が単一の webm（VP9+Opus）しか
> 無いケースでは .webm がそのまま出てきてしまいます。そこで `FFmpegVideoRemuxer` を
> 追加し、**再エンコードせずコンテナだけ MP4 に付け替え**ています
> （ffmpeg 5.1 で VP9+Opus → MP4 のコピー mux が通ることを確認済み）。

実物での結合確認は Docker 版でどうぞ。

---

## トラブルシューティング

まず `railway logs`（または ダッシュボード → Deployments → View Logs）。
`YTDLP_LOGS=true` なら yt-dlp 自身の警告も `[yt-dlp]` プレフィックスで出ます。

| 症状 | 原因 | 対処 |
|---|---|---|
| `Sign in to confirm that you're not a bot` | データセンターIPへのbot検査 | ① `YOUTUBE_COOKIES` にブラウザの cookies.txt を設定 ② `PROXY_URL` で住宅/VPN経由に ③ `railway outbound-network static-ip enable` で送信元IPを固定 |
| `No supported JavaScript runtime could be found` | Deno 未インストール | `requirements.txt` の `deno` が入っているか。`railway ssh` で `deno --version` を確認 |
| `Requested format is not available` | 指定画質が存在しない | 画質を下げる。または `MAX_HEIGHT_DEFAULT` を調整 |
| `HTTP Error 403` | ストリームURLのトークン期限/IP不一致 | リトライで直ることが多い。頻発なら cookies / proxy |
| 4Kや一部の高画質が出てこない | EJSスクリプトが古い、またはPOトークン不足 | ① `pip install -U "yt-dlp[default]"` で再ビルド ② `REMOTE_COMPONENTS=github` を設定 ③ [bgutil-ytdlp-pot-provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider) を別サービスとして立て、`YTDLP_EXTRACTOR_ARGS` で指定 |
| `Unable to extract ... nsig` | YouTube側の仕様変更 | **yt-dlp の更新が必要**（下記） |
| 504 / 途中で切れる | 巨大ファイルを同期で返そうとしている等 | 本実装では起きにくい。起きるなら `MAX_FILE_MB` を下げる |
| `No space left on device` | 一時ストレージ枯渇 | `MAX_FILE_MB` ↓、`MAX_CONCURRENT_DOWNLOADS=1`、`FILE_TTL_SEC` ↓ |
| 2つ目のジョブが 404 になる | レプリカが2以上 | `railway.json` の `numReplicas: 1` を確認 |
| ビルドは通るが 502 | ポート/ホスト不一致 | `0.0.0.0` と `$PORT` で待受しているか（本実装は対応済み） |
| 音が出ないMP4ができた | マージ失敗時の残骸 | ログの ffmpeg エラーを確認。`CONCURRENT_FRAGMENTS` を下げる |

### yt-dlp は「腐る」ので更新運用が必須

YouTube は数週間ごとに抽出ロジックを壊します。**再ビルドするだけで直る**ことがほとんどです。

```bash
# 手動で最新化してデプロイ
pip index versions yt-dlp 2>/dev/null | head -1   # 最新版を確認（任意）
sed -i 's/^yt-dlp\[default\]>=.*/yt-dlp[default]>=2026.10.1/' requirements.txt
git commit -am "chore: bump yt-dlp" && git push
railway up          # or railway redeploy（イメージ再ビルド）
```

**このリポジトリには `.github/workflows/bump-ytdlp.yml` が入っています。**
毎週月曜 03:00 UTC に PyPI の最新版へ追従し、テスト → コミット → **再デプロイまで自動**で行います。
（`GITHUB_TOKEN` のコミットは他ワークフローを起動しない仕様なので、この1本で完結させています。）

手動で今すぐ更新したい場合は GitHub → Actions → **Bump yt-dlp** → `Run workflow`。

---

## GitHub Actions で自動デプロイ

`.github/workflows/deploy.yml` により、**main への push で テスト → Railway デプロイ** が走ります。

### 事前準備（5分・一度だけ）

1. **Railway の Project Token を発行**
   Railway ダッシュボード → 対象プロジェクト → **Project Settings → Tokens → New Token**
   （`railway init` / `railway up` で既にプロジェクトを作っておいてください。
   CI は *暗黙のプロジェクト作成をしない* ため、先に1回デプロイして紐付けが必要です）

2. **GitHub にシークレット登録**
   リポジトリ → **Settings → Secrets and variables → Actions → New repository secret**
   | Name | Value |
   |---|---|
   | `RAILWAY_TOKEN` | 手順1のトークン |

3. push して確認
   ```bash
   git commit --allow-empty -m "ci: trigger deploy" && git push
   ```
   GitHub → **Actions** タブで `Test` → `Deploy` が緑になることを確認。

### ワークフローの中身

| ジョブ | 内容 |
|---|---|
| `test` | `tests/test_app.py` と `tests/test_http.py` を実行。**依存パッケージのインストール不要**なので数秒で終わります |
| `live-test` | `requirements-dev.txt` を入れて `tests/test_live.py` を実行。実物の yt-dlp / Deno / ffmpeg で**マージ・MP3エンコード・リマックス・Range配信・配信後削除**まで検証します。`deploy` の必須条件にはしていません（PyPI等の一時不調でデプロイを止めないため） |
| `deploy` | `railway up --ci`（ビルドログをストリームし、失敗したら exit 1 で job も赤くなる） |

- `paths-ignore` により README や docs の変更ではデプロイが走りません
- `pull_request` では発火しないため、**public リポジトリでも fork から secrets を触れません**
- 同時実行は `concurrency` で直列化されます

> **もっと簡単な代替案**: Railway ダッシュボード → サービス → **Settings → Source** で
> GitHub リポジトリを直接接続すれば、Actions もシークレットも不要で push 時に自動デプロイされます。
> 好みでどちらか一方を使ってください（両方有効にすると二重デプロイになります）。

---

## セキュリティチェックリスト

公開前に必ず確認してください。

- [ ] **`ACCESS_TOKEN` を設定した**（最重要。未設定なら全世界に開放されています）
- [ ] トークンを GitHub にコミットしていない（`.gitignore` に `.env` 済み）
- [ ] `ALLOW_ANY_SITE=false` のまま（YouTube系ドメインのみ許可）
- [ ] `RATE_LIMIT_PER_HOUR` を自分の利用量に合わせて調整
- [ ] `MAX_FILE_MB` / `MAX_DURATION_SEC` で上限を設けた
- [ ] Railway の **WAF / Under Attack Mode**（`railway waf under-attack enable`）を非常時に使えるようにしておいた
- [ ] 利用ログ（`railway logs`）で想定外のIPからの利用がないか確認した
- [ ] ドメインに `noindex`（HTML側で設定済み）＋ 必要なら Basic 認証追加

実装済みの防御:

- **SSRF対策**: スキーム制限、ドメインallowlist、DNS解決結果がプライベート/ループバック/
  リンクローカル/マルチキャスト/予約領域なら拒否
- **トークン比較は `secrets.compare_digest`**（タイミング攻撃耐性）
- **レート制限**: `X-Real-IP`（Railwayが設定）単位のスライディングウィンドウ
- **出力ファイル名は `sanitize_filename` + RFC 6266 の `filename*` エンコード**
  （日本語タイトルOK、パストラバーサル不可）
- **フロントは `textContent` のみ使用**（innerHTML不使用＝XSS回避）、
  サムネイルは `http(s)` のみ許可
- **`/api/docs` は公開**（認証は必須）。不要なら `main.py` の `docs_url=None` に

---

## 拡張アイデア

| やりたいこと | 方法 |
|---|---|
| 字幕も落とす | `build_opts` に `"writesubtitles": True, "subtitleslangs": ["ja","en"]` を追加し、ZIPにまとめて返す |
| プレイリスト対応 | `noplaylist` を外し、ジョブを「親＋子」構造にして進捗を集約 |
| 2レプリカ以上にスケール | ジョブストアを Redis に、ファイルを Railway Bucket (S3互換) や R2 に。署名URLを返せば配信負荷も外出しできる |
| Telegram/Discord Bot化 | `/api/jobs` を叩くだけ。完成時に Bot がファイルURLを送る |
| 変換を軽くする | `kind=m4a`（無変換コピー）を既定にすると ffmpeg のCPU負荷がほぼゼロ |
| イメージを小さく | apt の `ffmpeg`（数百MB）の代わりに johnvansickle の静的ビルド（約80MB）を `COPY` |
| POトークン | [bgutil-ytdlp-pot-provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider) を Railway の別サービスとしてデプロイし、`YTDLP_EXTRACTOR_ARGS` でサーバURLを指定 |

---

## ライセンス

コードは MIT。`yt-dlp`（Unlicense）、`ffmpeg`（LGPL/GPL）、`Deno`（MIT）は各 upstream の規約に従います。
**運用とコンテンツの権利処理は利用者自身の責任** でお願いします。
