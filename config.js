// 通知サーバー（Cloudflare Worker）を用意したら、ここにURLとVAPID公開鍵を設定してください。
// 未設定（空文字）の間は、画面に「通知は準備中です」と表示され、一覧・詳細は通常どおり使えます。
window.PUSH_CONFIG = {
  workerUrl: "",
  vapidPublicKey: ""
};
