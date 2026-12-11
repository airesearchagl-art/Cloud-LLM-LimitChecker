# Claude Duet クレジット（手動入力）

## なぜ手入力なのか

Claude Duet クレジット（今週の使用額と有効期限）は、このアプリから取得できる公式の手段がありません。そのため、公式画面で確認した値をユーザーが入力し、その値だけを表示します。

リポジトリの方針どおり、次のことはしません。

- 推論 API の呼び出し
- スクレイピング・OCR
- Cookie やトークンの抽出
- 非公開 API の利用
- 値の推測や自動補完（入力されていない値は「未入力」と表示する）

## 保存先と項目

保存先は `%LOCALAPPDATA%\Cloud-LLM-LimitChecker\claude-duet-credit.json` です。リポジトリと `~/.claude/` の外にあります。保存するときは同じフォルダに一時ファイルを書いてから `os.replace` で置き換えます。

| 項目 | 内容 |
|---|---|
| `schema_version` | `1` |
| `source` | `claude_duet_manual`（固定） |
| `observed_at` | サーバーが保存した時刻（UTC）。クライアントからは受け取らない |
| `used_amount` | 今週の使用額。0 以上の有限の数値 |
| `currency` | `USD`（固定） |
| `expires_on` | 有効期限（`YYYY-MM-DD`） |
| `note` | 任意のメモ。1 行・200 文字まで |

書き込みも読み込みも上の項目の allowlist で組み立て直すので、知らない項目は保存も返却もしません。`PUT` に知らない項目が含まれている場合は 422 で拒否し、エラー本文に入力値を含めません。

## API

- `GET /api/claude-duet-credit`: 保存済みの値を返す。未入力なら `available: false`、ファイルが壊れていれば `status: invalid_cache`。
- `PUT /api/claude-duet-credit`: `used_amount`・`expires_on`（必須）、`currency`（省略時 `USD`）、`note`（任意）を受け取って保存する。

既存の `/api/claude-code-usage` と `/api/claude-code-usage/manual`（5 時間枠・7 日枠）とは別ファイル・別 API で、互いに影響しません。`usage_allowance.py` にも組み込んでいません。

## 表示

- 管理画面の上限ビュー: 「Claude Desktop Cloud 使用率（手動入力）」の直後にある入力パネル。保存の前に確認ダイアログを出します。
- `/compact` の Claude セクション: 5 時間枠・7 日枠のカードの下に、使用額・有効期限・最終入力日時と「手動確認値」のバッジを出します。
  - 最終入力から 7 日を超えたら「(古い可能性があります)」を 1 回だけ出します。
  - 今日（この PC の日付）が有効期限より後なら「有効期限切れ」と出します。有効期限の当日はまだ有効として扱います。
- 診断サマリーと分析用データ（Analysis Pack）には含めません。
