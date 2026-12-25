// NGT48公式（boosty）取得用Worker。
// GitHub Actions から ngt48.boosty.app へ直接アクセスすると 403 で
// 弾かれるため、公開版の取得スクリプトは NGT48 分だけこの Worker
// 経由で取得する。取得先は ngt48.boosty.app の公開ページのみに制限し、
// 汎用プロキシとしては使えないようにする。

const ALLOWED_HOST = "ngt48.boosty.app";

export default {
  async fetch(request) {
    if (request.method !== "GET") {
      return new Response("Method Not Allowed", { status: 405 });
    }
    const url = new URL(request.url);
    const targetParam = url.searchParams.get("url");
    if (!targetParam) {
      return new Response("url parameter is required", { status: 400 });
    }
    let target;
    try {
      target = new URL(targetParam);
    } catch {
      return new Response("invalid url", { status: 400 });
    }
    if (target.protocol !== "https:" || target.hostname !== ALLOWED_HOST) {
      return new Response("forbidden host", { status: 403 });
    }
    const res = await fetch(target.toString(), {
      headers: {
        "User-Agent":
          "Mozilla/5.0 (compatible; 48-theater-announcements-tool/1.0; " +
          "+https://github.com/popimx/48-theater-announcements-tool)",
        "Accept-Language": "ja,en;q=0.8",
      },
    });
    const body = await res.text();
    return new Response(body, {
      status: res.status,
      headers: {
        "Content-Type": res.headers.get("Content-Type") || "text/html; charset=utf-8",
        "Cache-Control": "no-store",
        "Content-Length": String(new TextEncoder().encode(body).length),
      },
    });
  },
};
