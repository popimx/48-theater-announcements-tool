#!/usr/bin/env python3
"""new_items.json の発表を通知サーバー（Cloudflare Worker）へ送る。

GitHub Actions の「新着を通知サーバーへ送る」ステップから呼ぶ。
環境変数 PUSH_NOTIFY_URL / PUSH_NOTIFY_TOKEN を使う。
秘密の値はログに出さない。失敗時は理由（HTTPステータスや例外の種類）
だけを出して終了コード1にする。
"""

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    new_items_path = Path(argv[0]) if argv else (
        Path(__file__).resolve().parent.parent / "new_items.json")
    notify_url = (os.environ.get("PUSH_NOTIFY_URL") or "").strip()
    notify_token = (os.environ.get("PUSH_NOTIFY_TOKEN") or "").strip()

    if not notify_url or not new_items_path.exists():
        print("通知なし（未設定または新着なし）")
        return 0
    try:
        items = json.loads(new_items_path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        print(f"new_items.json を読めませんでした: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return 1
    if not items:
        print("通知なし（新着なし）")
        return 0
    if not notify_url.startswith("https://"):
        print("PUSH_NOTIFY_URL が https:// で始まっていません", file=sys.stderr)
        return 1
    try:
        notify_token.encode("ascii")
    except UnicodeEncodeError:
        print("PUSH_NOTIFY_TOKEN に英数字・記号以外の文字が入っています。"
              "Cloudflare側の NOTIFY_TOKEN と合わせて、半角英数字と記号だけの"
              "文字列にし直してください", file=sys.stderr)
        return 1

    url = notify_url.rstrip("/") + "/notify"
    cursor = None
    total_sent = 0
    total_failed = 0
    for _ in range(100):
        body = {"items": items}
        if cursor:
            body["cursor"] = cursor
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {notify_token}",
                "User-Agent": "48-theater-announcements-tool/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                result = json.load(response)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            print(f"通知サーバーがエラーを返しました: HTTP {exc.code} {detail}",
                  file=sys.stderr)
            return 1
        except (urllib.error.URLError, ValueError) as exc:
            print(f"通知サーバーへ送れませんでした: "
                  f"{type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        total_sent += int(result.get("sent") or 0)
        total_failed += int(result.get("failed") or 0)
        cursor = result.get("nextCursor")
        if not cursor:
            break
    print(f"通知を送りました: 成功 {total_sent} 件 / 失敗 {total_failed} 件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
