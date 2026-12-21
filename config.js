// 通知サーバー（Cloudflare Worker）のURLとVAPID公開鍵。
// 未設定（空文字）の間は、画面に「通知は準備中です」と表示され、一覧・詳細は通常どおり使えます。
window.PUSH_CONFIG = {
  workerUrl: "https://48-theater-announcements-push.popimx.workers.dev",
  vapidPublicKey: "BDMidCv3LCvN258uwVa5VdXrJOr0bzfRCv8GbinIlaHs7Fki1nRyATKwZN4iPdNHcehYZY2R2ufmdM8xcDvKn4Q"
};
