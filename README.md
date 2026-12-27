# ai-news-digest

AI・LLM・AIエージェント関連のニュースを毎朝自動で収集し、日本語で要約して Slack チャンネルに配信します。

- 収集: RSS/Atom（`config/config.yaml` で追加・変更）
- 絞り込み: キーワード判定 → 配信済み除外 → 重複排除 → 新しい順に最大30件
- 要約: Claude API または Gemini API を **1回** 呼び出し、重要な最大10件を選定して日本語要約（設定済みのAPIキーで自動切替。`config.yaml` の `llm_provider` や環境変数 `LLM_PROVIDER` で固定も可）
- 配信: Slack Incoming Webhook（Block Kit）。Slack未設定のときは、`MAIL_TO` のアドレスにメール
- 実行: GitHub Actions（毎日 08:30 JST 起動 → 09:00 ごろ到着を想定）

## 処理の流れ

```
cron(GitHub Actions)
  → collector     RSSを並列取得（1ソースが落ちても続行）
  → filtering     キーワード絞り込み / URL・タイトル類似で重複排除
  → storage       配信済みURL(SQLite)を除外
  → summarizer    Claudeが重要記事を選定＋日本語要約（idで元記事に紐づけ）
  → slack_notifier 投稿 → 配信した記事のURLを記録
```

LLM には記事の「番号」だけを返させ、URL は元記事のものを使います。そのため、リンクの捏造は起きません。
LLM 呼び出しが失敗した場合は、原題のまま配信します（無配信を避けるため）。

## ディレクトリ構成

```
ai-news-digest/
├── .github/workflows/daily-digest.yml   # 毎日の定期実行
├── config/config.yaml                   # ソース・キーワード・件数などの設定
├── src/ai_news_digest/
│   ├── main.py            # パイプライン全体 / CLI
│   ├── config.py          # 設定の読み込み
│   ├── models.py          # データクラス
│   ├── collector.py       # RSS取得
│   ├── filtering.py       # キーワード判定・重複排除・候補選定
│   ├── storage.py         # 配信済みURLの記録(SQLite)
│   ├── summarizer.py      # Claudeによる選定・要約
│   ├── gemini_summarizer.py # Geminiによる選定・要約（REST）
│   ├── slack_notifier.py  # Slackメッセージ生成・投稿
│   ├── email_notifier.py  # メール生成・SMTP送信（MAIL_TO への配信、--to のテスト配信）
│   └── recipients.py      # メール宛先の検証・分割
├── tests/                 # pytest（ネットワーク不要）
├── .env.example
└── pyproject.toml
```

## セットアップ

### 1. Slack Incoming Webhook を作る

1. https://api.slack.com/apps で **Create New App** → From scratch
2. **Incoming Webhooks** を ON → **Add New Webhook to Workspace**
3. 投稿先チャンネルを選んで許可 → 表示された Webhook URL をコピー

Webhook URL は作成時に選んだチャンネルに紐づきます（チャンネルを変えたい場合は新しく作ります）。

### 2. GitHub に登録する

リポジトリの **Settings → Secrets and variables → Actions** に以下を登録します。

| Secret 名 | 内容 |
|---|---|
| `ANTHROPIC_API_KEY` または `GEMINI_API_KEY` | 要約用AIのAPIキー。**どちらか一方でよい**（Gemini のキーは `GEMINI_API_KEY` という名前で登録する。両方あれば Claude を優先） |
| `SLACK_WEBHOOK_URL` | 手順1で取得した Webhook URL |
| `SLACK_WEBHOOK_URL` を使わない場合は `MAIL_TO` | **Slackの代わりにメールで配信する場合**の宛先（カンマ区切りで複数可）。下の「配信先の決まり方」参照 |
| `SMTP_HOST` / `SMTP_USER` / `SMTP_PASSWORD`（任意で `SMTP_PORT` / `MAIL_FROM`） | **メールを送る場合のみ**（`MAIL_TO` への配信、`--to` のテスト配信） |

### 3. 動作確認（手動実行）

Actions タブ → **Daily AI News Digest** → **Run workflow** から、好きなタイミングで実行できます（毎朝の定期実行とは別）。

| 入力 | 内容 |
|---|---|
| `to` | テスト配信先のメールアドレス（カンマ区切りで複数可）。**指定するとSlackには投稿せず、その宛先にだけメールを送る。** 空欄ならSlackへ本番配信 |
| `dry_run` | 送信せず、内容をログに出力する |
| `ignore_seen` | 配信済みの記事も対象にする（同じ内容で繰り返しテストしたいとき） |
| `lookback_hours` | 直近何時間の記事を対象にするか（空欄なら設定ファイルの値） |
| `no_llm` | AI要約を使わず、原題のまま並べる（APIキーなしで動作確認したいとき） |

おすすめの確認手順: ① `dry_run` ON で内容をログ確認 → ② `to` に自分のアドレスを入れてメールで確認 → ③ 全項目を空欄にして実行し、Slackへの本番配信を確認。

## 配信先の決まり方

実行のたびに、次の優先順位で配信先が決まります。

| 優先 | 条件 | 配信先 | 配信済みの記録 |
|---|---|---|---|
| 1 | `--to`（手動実行の `to`）を指定 | 指定したアドレスにメール（件名に `[テスト配信]`） | しない |
| 2 | `SLACK_WEBHOOK_URL` が設定されている | Slack | する |
| 3 | Slack未設定で、`MAIL_TO` が設定されている | `MAIL_TO` のアドレス全員にメール | する |

どれにも当てはまらないときは、エラーで止まります。

`MAIL_TO` は、GitHub の Secrets に登録します（例: `a@example.com,b@example.com`）。
アドレスをリポジトリに載せないよう、`config.yaml` ではなくSecretsで管理する作りです。
メールの送信には、`SMTP_HOST` / `SMTP_USER` / `SMTP_PASSWORD` も必要です。
Slackを設定した時点で、配信先は自動的にSlackに切り替わります（`MAIL_TO` は使われません）。

## テスト配信（メール宛先の指定）

`--to`（ワークフローでは `to` 入力）にメールアドレスを指定すると、**Slackではなくそのアドレス宛にメールで配信**します。

- 収集・絞り込み・要約は本番と同じ。メールは「プレーンテキスト＋HTML」で、件名に `[テスト配信]` が付きます
- **配信済みとして記録しない**ので、テストが本番の配信内容に影響しません（何度でも同じ内容を送れます）
- 送信にはSMTPの設定が必要です（`SMTP_HOST` が未設定だとエラー終了します）

| 環境変数 | 内容 |
|---|---|
| `SMTP_HOST` | SMTPサーバー（例: `smtp.gmail.com`）。これが空ならメール機能は無効 |
| `SMTP_PORT` | 省略時は 587（`SMTP_SECURITY=ssl` なら 465） |
| `SMTP_USER` / `SMTP_PASSWORD` | 認証情報。Gmail は2段階認証を有効にして「アプリパスワード」を発行 |
| `MAIL_FROM` | 送信元アドレス（省略時は `SMTP_USER`） |
| `SMTP_SECURITY` | `starttls`（既定）/ `ssl` / `none`（ローカルのテスト用サーバー向け） |

なお、Gmail などで送信元を `SMTP_USER` と違うアドレスにすると、書き換えられたり迷惑メール扱いになることがあります。テストでは `MAIL_FROM` を省略するのが無難です。

## ローカルで実行する

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env      # 値を設定

pytest                                   # テスト
python -m ai_news_digest --dry-run --no-llm   # 収集の確認（APIキー・Webhook不要）
python -m ai_news_digest --dry-run            # 要約まで確認（Slackには投稿しない）
python -m ai_news_digest --to you@example.com               # テスト配信（メール。Slackには投稿しない）
python -m ai_news_digest --to a@example.com,b@example.com --ignore-seen --lookback-hours 72
python -m ai_news_digest --to you@example.com --dry-run     # 送信せず、メール本文を表示
python -m ai_news_digest                      # 本番実行（Slackに投稿）
```

## カスタマイズ

`config/config.yaml` を編集します。

- **ソースの追加**: `sources` に `name` / `url` / `keyword_filter` を追加。AI専門フィードは `false`、一般フィードは `true`
- **キーワード**: `keywords`（英数字は単語境界で判定されるため "AI" が "said" に誤マッチしません）
- **件数**: `max_items`（配信数）/ `max_candidates`（LLMに渡す候補数。増やすほどコスト増）
- **モデル**: `model`。既定は軽量な `claude-haiku-5-5`。選定・要約の質を上げたい場合は `claude-sonnet-5-5`

## 運用上の注意

- **実行時刻のずれ**: GitHub Actions の cron は UTC 指定で、混雑時に数分〜数十分遅れることがあります。
  09:00 に確実に届けたい場合は、cron をさらに前倒しするか、Cloud Scheduler 等の別基盤を検討してください。
- **スケジュールの自動停止**: 公開リポジトリでは、60日間リポジトリの活動がないとスケジュール実行が無効化されます。
- **配信済みの記録**: SQLite を `actions/cache` で引き継いでいます。キャッシュが失われても、
  対象は直近 `lookback_hours` の記事のみなので、再配信は一部に限られます。確実に保持したい場合は、
  外部ストレージ（S3/GCS 等）や専用ブランチへのコミットに置き換えてください。
- **RSS の URL**: フィードURLは変更されることがあります。取得失敗はログに警告が出るので、`--dry-run` で確認してください。
  全ソースが失敗した場合のみ、ジョブが失敗扱いになります（GitHub からの失敗通知で気づけます）。
- **ニュース記事の著作権**: Slack には「タイトル・短い要約・リンク」のみを載せ、本文の転載はしません。

## 拡張アイデア

- 記事本文の取得（`trafilatura`）で要約の精度を上げる
- カテゴリ別（モデル / エージェント / 研究 / 日本国内）のセクション表示
- Slack の Bot Token（`chat.postMessage`）に切り替え、スレッド返信やリアクション集計をする
- 取得失敗・LLM失敗を別チャンネルへアラート通知する
