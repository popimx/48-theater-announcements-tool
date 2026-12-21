-- Web Push 購読者テーブル
-- groups / categories は JSON 配列の文字列。空配列 [] は「すべて受け取る」。
CREATE TABLE IF NOT EXISTS subscriptions (
  endpoint   TEXT PRIMARY KEY,
  p256dh     TEXT NOT NULL,
  auth       TEXT NOT NULL,
  groups     TEXT NOT NULL DEFAULT '[]',
  categories TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL
);
