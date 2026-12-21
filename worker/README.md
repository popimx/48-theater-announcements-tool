# 公式発表のお知らせ Web Push 通知サーバー

公式発表のお知らせ公開版で、ブラウザへのプッシュ通知を送るための
Cloudflare Workers（無料枠）+ D1 のサーバーです。外部ライブラリは使わず、
WebCrypto だけで VAPID 署名（ES256）と aes128gcm ペイロード暗号化を実装しています。

## 構成

| ファイル | 内容 |
| --- | --- |
| `src/index.js` | Worker 本体 |
| `wrangler.toml` | Worker / D1 バインディング / vars の設定 |
| `schema.sql` | 購読者テーブル `subscriptions` の定義 |
| `scripts/generate-vapid-keys.mjs` | VAPID 鍵ペアの生成（Node.js、追加インストール不要） |
| `test/test-webpush.mjs` | 単体動作確認と CPU 時間の実測（本体とは別） |

## API

| メソッド / パス | 内容 |
| --- | --- |
| `GET /health` | `{ "ok": true}` を返す |
| `POST /subscribe` | `{ subscription: { endpoint, keys: { p256dh, auth}}, groups: [...], categories: [...]}` を保存（同じ endpoint は上書き）。`groups` / `categories` が空配列なら「すべて受け取る」 |
| `POST /unsubscribe` | `{ endpoint}` の購読を削除 |
| `POST /notify` | `Authorization: Bearer <NOTIFY_TOKEN>` が必須。`{ items: [{ id, group, category, title, url}], cursor?}` を受け、設定に合う購読者へ送信 |

- `/notify` は無料枠のサブリクエスト上限（50/リクエスト）を考えて
1 回で最大 12 件まで送り（無料枠のCPU時間10msに収めるため。暗号化1件約0.7ms実測）、残りがあるときは応答に `nextCursor` を返します。
呼び出し側は `nextCursor` が `null` になるまで、同じ `items` に
`cursor: nextCursor` を付けて呼び直してください。
- push サービスが 404 / 410 を返した購読は自動で削除されます。
- 通知ペイロードは
`{ title: "タイトル", body: 種類ラベル, url: "https://popimx.github.io/48-theater-announcements-tool/#id=<id>"}`
です。
- CORS は `ALLOWED_ORIGIN`（`https://popimx.github.io`）と
`http://localhost:<ポート>` / `http://127.0.0.1:<ポート>` を許可します。

## セットアップ手順（ユーザー側の手続き）

前提: Node.js が入っていること。以下のコマンドはこの `worker/` フォルダで実行します。

### 1. Cloudflare アカウント作成

1. https://dash.cloudflare.com/sign-up でアカウントを作成する（無料プランでよい）。
2. メールアドレスの確認を済ませる。

### 2. wrangler にログイン

```sh
npx wrangler login
```

ブラウザが開くので、作成したアカウントで許可する。

### 3. D1 データベース作成

```sh
npx wrangler d1 create 48-theater-announcements
```

出力に表示される `database_id` を `wrangler.toml` の
`database_id = "REPLACE_WITH_D1_DATABASE_ID"` の部分に貼り替える。

### 4. スキーマ適用

```sh
npx wrangler d1 execute 48-theater-announcements --remote --file schema.sql
```

### 5. VAPID 鍵生成

```sh
node scripts/generate-vapid-keys.mjs
```

`VAPID_PUBLIC_KEY=...` と `VAPID_PRIVATE_KEY=...` が表示されます。

- 公開鍵は手順 8 でフロントの `config.js` にも書きます。
- 秘密鍵は次の手順で secret に登録するだけで、ファイルや Git に残さないでください。
- 鍵を作り直すと既存の購読はすべて無効になるので、運用開始後は変更しないでください。

### 6. secrets 登録

```sh
npx wrangler secret put VAPID_PUBLIC_KEY
npx wrangler secret put VAPID_PRIVATE_KEY
npx wrangler secret put NOTIFY_TOKEN
```

それぞれプロンプトに値を貼り付けます。`NOTIFY_TOKEN` は通知を送る側だけが知る
合言葉なので、推測できない文字列を生成してください。例:

```sh
openssl rand -hex 32
```

あわせて `wrangler.toml` の `VAPID_SUBJECT` を
`mailto:自分のメールアドレス` に書き換えてください（push サービスへの連絡先です）。

### 7. デプロイ

```sh
npx wrangler deploy
```

表示される `https://48-theater-announcements-push.<アカウント名>.workers.dev`
が Worker の URL です。まず動作確認します。

```sh
curl https://48-theater-announcements-push.<アカウント名>.workers.dev/health
# {"ok":true} が返れば OK
```

### 8. フロントの config.js に書く

お知らせツールの `config.js` に、Worker の URL（末尾スラッシュなし）と
手順 5 の公開鍵を書きます。

```js
workerUrl: "https://48-theater-announcements-push.<アカウント名>.workers.dev",
vapidPublicKey: "<手順5の VAPID_PUBLIC_KEY>",
```

### 9. GitHub Secrets に登録

通知を送る側（GitHub Actions）のリポジトリで
Settings → Secrets and variables → Actions → New repository secret から
次の 2 つを登録します。

| 名前 | 値 |
| --- | --- |
| `PUSH_NOTIFY_URL` | `https://48-theater-announcements-push.<アカウント名>.workers.dev`（末尾に `/notify` は付けない。ワークフロー側で付けます） |
| `PUSH_NOTIFY_TOKEN` | 手順 6 の `NOTIFY_TOKEN` と同じ値 |

### 10. 動作確認

1. 公開ページを開いて通知を許可し、購読する。
2. 購読が保存されたか確認する。

```sh
npx wrangler d1 execute 48-theater-announcements --remote --command "SELECT endpoint, groups, categories, created_at FROM subscriptions"
```

3. テスト通知を 1 件送る（`<NOTIFY_TOKEN>` は手順 6 の値）。

```sh
curl -X POST https://48-theater-announcements-push.<アカウント名>.workers.dev/notify \
-H "Authorization: Bearer <NOTIFY_TOKEN>" \
-H "Content-Type: application/json" \
-d '{"items":[{"id":"test-1","group":"AKB48","category":"schedule","title":"テスト通知","url":""}]}'
```

`{"ok":true,"sent":1,"failed":0,"removed":0,"nextCursor":null}` のように返り、
ブラウザに通知が届けば成功です。トークンが違うと 401 が返ります。

## 5 分ごとの取得起動（Cron Trigger）

GitHub Actions の `schedule` は遅延したり欠落したりすることがあるため、
この Worker の Cron Trigger（毎時0分・5分・10分…の5分ごと）からも
取得ワークフロー（`.github/workflows/update.yml`）を
`workflow_dispatch` で起動します。ワークフロー側の `concurrency` で
同時実行は直列化されるので、両方から起動しても問題ありません。

起動には GitHub の fine-grained personal access token が必要です。

1. GitHub → Settings → Developer settings → Personal access tokens →
   Fine-grained tokens → Generate new token
2. Repository access: Only select repositories →
   `popimx/48-theater-announcements-tool` だけを選ぶ
3. Permissions → Repository permissions → Actions を
   **Read and write** にする（他は付けない）
4. 生成されたトークンを Cloudflare の secret `GITHUB_TOKEN` に登録する
   （ダッシュボード → Workers & Pages → `48-theater-announcements-push` →
   Settings → Variables and secrets → Add → Secret、名前 `GITHUB_TOKEN`）

未設定の間は Cron が何もせず、GitHub 側の `schedule` だけに頼る形になります。
トークンの期限が切れたら同じ手順で作り直して secret を更新してください。

## 呼び出し側（通知送信）の約束

`/notify` の応答に `nextCursor` が入っている間は、同じ `items` で呼び直してください。

```js
let cursor = null;
do {
const res = await fetch(process.env.PUSH_NOTIFY_URL, {
method: "POST",
headers: {
Authorization: `Bearer ${process.env.PUSH_NOTIFY_TOKEN}`,
"Content-Type": "application/json",
},
body: JSON.stringify({ items,...(cursor? { cursor}: {})}),
});
const result = await res.json();
cursor = result.nextCursor;
} while (cursor);
```

## 無料枠の上限と CPU 時間について（要確認）

Workers 無料枠は 1 リクエストあたり CPU 時間 10ms、サブリクエスト 50 件です
（`fetch` や D1 の待ち時間は CPU 時間に含まれません）。

Node.js の WebCrypto で同じ暗号化処理を実測した結果（共有 VM 上、複数回計測の範囲）:

| 処理 | 実測 |
| --- | --- |
| 暗号化 1 件 | CPU 約 0.63〜0.72ms |
| VAPID JWT 署名 1 件（push サービスのオリジンごとに 1 回だけ） | CPU 約 0.11ms |
| 暗号化 40 件（並列、本体の実装） | wall 約 8.7〜12.6ms / CPU 合計 約 17〜21ms |
| 暗号化 40 件（直列） | CPU 合計 約 24〜30ms |

つまり Node.js の数字では、40 件を 1 回で送ると CPU 10ms を超える可能性が高いです。
Cloudflare の実機とランタイムはこの VM より速い可能性があり、また
「たまに上限を超える」分にはある程度の余裕（burst）もありますが、保証はできません。

対策として、デプロイ後に購読者を増やした状態で Cloudflare ダッシュボードの
Workers → 対象 Worker → Metrics で CPU 時間を確認し、
Error 1102（CPU 上限超過）が出るようなら `src/index.js` の
`MAX_SENDS_PER_REQUEST` を 10〜12 程度に下げてください。
`nextCursor` で続きを送る仕組みがあるので、呼び出し側の変更は不要です。
Node.js の実測では 12 件で暗号化 CPU 約 7.6ms + JWT 約 0.1ms が目安です。

なお同時接続数は無料枠で 6 本までですが、超えた分はランタイムが自動で
キューに入れるので、40 件並列送信でもエラーにはなりません。

## ローカル開発・テスト

```sh
node test/test-webpush.mjs # 暗号化の往復確認・RFC 8291 テストベクタ・ハンドラ確認・CPU 実測
npx wrangler dev # ローカルで Worker を起動
```

`wrangler dev` で使う secret は `.dev.vars` に書きます（`.gitignore` 済み）。

```ini
VAPID_PUBLIC_KEY=...
VAPID_PRIVATE_KEY=...
NOTIFY_TOKEN=...
```

ローカル D1 にスキーマを適用する場合は `--remote` の代わりに `--local` を付けます。

## トラブルシューティング

- `/notify` が 401: `Authorization: Bearer...` のトークンが secret と一致していません。
- 通知が届かず `failed` が増える: `VAPID_SUBJECT` が `mailto:` 形式か、
`config.js` の `vapidPublicKey` と secret の `VAPID_PUBLIC_KEY` が同じか確認してください。
鍵を変えた場合はブラウザ側で購読し直しが必要です。
- ブラウザで購読できない: ページが https か、通知がブラウザ設定でブロックされていないか
確認してください（localhost は http でも可）。
- Error 1102: 上の「無料枠の上限と CPU 時間について」を参照してください。
