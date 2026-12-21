// 公式発表のお知らせ 公開版: Web Push 通知サーバー (Cloudflare Workers)
//
// 外部ライブラリなし。WebCrypto (crypto.subtle) のみで
// - VAPID JWT (ES256, RFC 8292)
// - aes128gcm ペイロード暗号化 (ECDH P-256 + HKDF-SHA256 + AES-128-GCM, RFC 8291 / 8188)
// を実装している。
//
// 必要なバインディング / 環境変数:
// DB D1 データベース (wrangler.toml の [[d1_databases]])
// VAPID_SUBJECT vars。 "mailto:..." または https URL
// ALLOWED_ORIGIN vars。 CORS で許可するオリジン (例 https://popimx.github.io)
// VAPID_PUBLIC_KEY secret。 base64url の非圧縮 P-256 公開鍵 (65 バイト)
// VAPID_PRIVATE_KEY secret。 base64url の P-256 秘密鍵スカラー (32 バイト)
// NOTIFY_TOKEN secret。 POST /notify の Bearer トークン
// GITHUB_TOKEN secret。 Cron Trigger から GitHub Actions の取得ワークフローを
//   workflow_dispatch で起動するための fine-grained PAT
//   (対象リポジトリのみ、Actions: Read and write)。未設定なら Cron は何もしない。
//   GitHub 側の schedule が遅延・欠落しても、5 分ごとに取得が走るようにするためのもの。

const MAX_SENDS_PER_REQUEST = 12; // 無料枠のCPU時間10msに収めるため（暗号化1件約0.7ms実測）。続きはnextCursorで送る
const MAX_ITEMS_PER_REQUEST = 20;
const PUSH_TTL_SECONDS = 24 * 60 * 60;
const SITE_URL = "https://popimx.github.io/48-theater-announcements-tool/";
let cachedVapidKey = null;

// 種類 (category) の表示ラベル。未知の値はそのまま本文にする。
const CATEGORY_LABELS = {
  schedule: "新しいスケジュール",
  new_schedule: "新しいスケジュール",
  member_change: "出演メンバー変更",
  members: "出演メンバー",
  absence: "休演情報",
  cancel: "公演中止",
  other: "お知らせ",
};

// ---------------------------------------------------------------------------
// base64url / バイト列ヘルパー
// ---------------------------------------------------------------------------

export function base64UrlToBytes(text) {
  if (typeof text !== "string")
    throw new TypeError("base64url string expected");
  const normalized = text.replace(/-/g, "+").replace(/_/g, "/");
  const padded = normalized + "=".repeat((4 - (normalized.length % 4)) % 4);
  const binary = atob(padded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

export function bytesToBase64Url(bytes) {
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return btoa(binary)
    .replace(/\+/g, "-")
    .replace(/\//g, "_")
    .replace(/=+$/, "");
}

function concatBytes(...parts) {
  const total = parts.reduce((sum, part) => sum + part.length, 0);
  const out = new Uint8Array(total);
  let offset = 0;
  for (const part of parts) {
    out.set(part, offset);
    offset += part.length;
  }
  return out;
}

const encoder = new TextEncoder();

// ---------------------------------------------------------------------------
// aes128gcm ペイロード暗号化 (RFC 8291)
// ---------------------------------------------------------------------------

async function hkdf(ikm, salt, info, lengthBytes) {
  const key = await crypto.subtle.importKey("raw", ikm, "HKDF", false, [
    "deriveBits",
  ]);
  return hkdfWithKey(key, salt, info, lengthBytes);
}
async function hkdfWithKey(key, salt, info, lengthBytes) {
  const bits = await crypto.subtle.deriveBits(
    { name: "HKDF", hash: "SHA-256", salt, info },
    key,
    lengthBytes * 8,
  );
  return new Uint8Array(bits);
}

// subscription.keys { p256dh, auth} (base64url) 宛に payload (文字列) を暗号化し、
// そのまま push サービスへ POST できる body (Uint8Array) を返す。
// options.salt / options.ephemeralKeyPair はテスト (RFC 8291 の例の再現) 用。
export async function encryptPayload(payload, keys, options = {}) {
  const uaPublic = base64UrlToBytes(keys.p256dh);
  const authSecret = base64UrlToBytes(keys.auth);
  if (uaPublic.length !== 65 || uaPublic[0] !== 0x04) {
    throw new Error("p256dh must be a 65-byte uncompressed P-256 point");
  }
  if (authSecret.length < 16)
    throw new Error("auth secret must be at least 16 bytes");

  const plaintext =
    typeof payload === "string" ? encoder.encode(payload) : payload;
  // ヘッダ 86 + 区切り 1 + GCM タグ 16 を引いた 3993 バイトが単一レコードの上限。
  if (plaintext.length > 3993)
    throw new Error("payload too large for a single aes128gcm record");

  const ephemeral =
    options.ephemeralKeyPair ??
    (await crypto.subtle.generateKey(
      { name: "ECDH", namedCurve: "P-256" },
      true,
      ["deriveBits"],
    ));
  const asPublic = new Uint8Array(
    await crypto.subtle.exportKey("raw", ephemeral.publicKey),
  );
  const uaKey = await crypto.subtle.importKey(
    "raw",
    uaPublic,
    { name: "ECDH", namedCurve: "P-256" },
    false,
    [],
  );
  const ecdhSecret = new Uint8Array(
    await crypto.subtle.deriveBits(
      { name: "ECDH", public: uaKey },
      ephemeral.privateKey,
      256,
    ),
  );

  // RFC 8291 §3.3: IKM = HKDF(auth_secret を salt, ECDH 共有秘密を IKM,
  // info = "WebPush: info" || 0x00 || ua_public || as_public)
  const keyInfo = concatBytes(
    encoder.encode("WebPush: info"),
    new Uint8Array([0]),
    uaPublic,
    asPublic,
  );
  const ikm = await hkdf(ecdhSecret, authSecret, keyInfo, 32);

  // RFC 8188 §2.2/2.3: salt を使って CEK と nonce を導出する。
  const salt = options.salt ?? crypto.getRandomValues(new Uint8Array(16));
  // CEK と nonce は同じ IKM/salt から info 違いで導出するので、鍵を 1 回だけ import して並列に求める。
  const ikmKey = await crypto.subtle.importKey("raw", ikm, "HKDF", false, [
    "deriveBits",
  ]);
  const [cek, nonce] = await Promise.all([
    hkdfWithKey(
      ikmKey,
      salt,
      concatBytes(
        encoder.encode("Content-Encoding: aes128gcm"),
        new Uint8Array([0]),
      ),
      16,
    ),
    hkdfWithKey(
      ikmKey,
      salt,
      concatBytes(
        encoder.encode("Content-Encoding: nonce"),
        new Uint8Array([0]),
      ),
      12,
    ),
  ]);

  const cekKey = await crypto.subtle.importKey(
    "raw",
    cek,
    { name: "AES-GCM" },
    false,
    ["encrypt"],
  );
  // 最終レコードの区切り 0x02 を平文末尾に付ける (追加パディングなし)。
  const padded = concatBytes(plaintext, new Uint8Array([0x02]));
  const ciphertext = new Uint8Array(
    await crypto.subtle.encrypt(
      { name: "AES-GCM", iv: nonce, tagLength: 128 },
      cekKey,
      padded,
    ),
  );

  // ヘッダ: salt(16) || rs(uint32 BE) || idlen(1) || as_public(65)
  const header = new Uint8Array(16 + 4 + 1 + asPublic.length);
  header.set(salt, 0);
  new DataView(header.buffer).setUint32(16, 4096, false);
  header[20] = asPublic.length;
  header.set(asPublic, 21);
  return concatBytes(header, ciphertext);
}

// ---------------------------------------------------------------------------
// VAPID JWT (RFC 8292, ES256)
// ---------------------------------------------------------------------------

// base64url の公開鍵 (65 バイト) と秘密鍵スカラー (32 バイト) から署名鍵を作る。
export async function importVapidPrivateKey(publicKeyB64, privateKeyB64) {
  const publicBytes = base64UrlToBytes(publicKeyB64);
  const privateBytes = base64UrlToBytes(privateKeyB64);
  if (publicBytes.length !== 65 || publicBytes[0] !== 0x04) {
    throw new Error(
      "VAPID_PUBLIC_KEY must be a 65-byte uncompressed P-256 point (base64url)",
    );
  }
  if (privateBytes.length !== 32) {
    throw new Error(
      "VAPID_PRIVATE_KEY must be a 32-byte P-256 scalar (base64url)",
    );
  }
  return crypto.subtle.importKey(
    "jwk",
    {
      kty: "EC",
      crv: "P-256",
      x: bytesToBase64Url(publicBytes.subarray(1, 33)),
      y: bytesToBase64Url(publicBytes.subarray(33, 65)),
      d: bytesToBase64Url(privateBytes),
      ext: true,
    },
    { name: "ECDSA", namedCurve: "P-256" },
    false,
    ["sign"],
  );
}

// endpoint のオリジンを aud とする JWT を作る。有効期限は 12 時間 (上限 24 時間)。
export async function createVapidJwt(
  endpoint,
  subject,
  privateKey,
  nowSeconds = Math.floor(Date.now() / 1000),
) {
  const header = bytesToBase64Url(
    encoder.encode(JSON.stringify({ typ: "JWT", alg: "ES256" })),
  );
  const claims = bytesToBase64Url(
    encoder.encode(
      JSON.stringify({
        aud: new URL(endpoint).origin,
        exp: nowSeconds + 12 * 60 * 60,
        sub: subject,
      }),
    ),
  );
  const signingInput = `${header}.${claims}`;
  // WebCrypto の ECDSA 署名は r || s の生形式なので、そのまま JWS になる。
  const signature = new Uint8Array(
    await crypto.subtle.sign(
      { name: "ECDSA", hash: "SHA-256" },
      privateKey,
      encoder.encode(signingInput),
    ),
  );
  return `${signingInput}.${bytesToBase64Url(signature)}`;
}

// ---------------------------------------------------------------------------
// HTTP / CORS
// ---------------------------------------------------------------------------

function isAllowedOrigin(origin, env) {
  if (!origin) return false;
  if (env.ALLOWED_ORIGIN && origin === env.ALLOWED_ORIGIN) return true;
  // ローカル開発用: http://localhost:<port> / http://127.0.0.1:<port>
  return /^http:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/.test(origin);
}

function corsHeaders(request, env) {
  const origin = request.headers.get("Origin");
  if (!isAllowedOrigin(origin, env)) return {};
  return {
    "Access-Control-Allow-Origin": origin,
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
    "Access-Control-Max-Age": "86400",
    Vary: "Origin",
  };
}

function jsonResponse(request, env, status, body) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      ...corsHeaders(request, env),
    },
  });
}

async function readJson(request) {
  try {
    return await request.json();
  } catch {
    return null;
  }
}

function isStringArray(value, maxItems = 64, maxLength = 64) {
  return (
    Array.isArray(value) &&
    value.length <= maxItems &&
    value.every(
      (item) =>
        typeof item === "string" && item.length > 0 && item.length <= maxLength,
    )
  );
}

function parseStoredArray(text) {
  try {
    const value = JSON.parse(text);
    return Array.isArray(value)
      ? value.filter((item) => typeof item === "string")
      : [];
  } catch {
    return [];
  }
}

// 空配列 = 「すべて受け取る」として扱う。
function matchesSetting(selected, value) {
  return selected.length === 0 || selected.includes(value);
}

// ---------------------------------------------------------------------------
// エンドポイント
// ---------------------------------------------------------------------------

async function handleSubscribe(request, env) {
  const body = await readJson(request);
  const subscription = body?.subscription;
  const endpoint = subscription?.endpoint;
  const p256dh = subscription?.keys?.p256dh;
  const auth = subscription?.keys?.auth;
  const groups = body?.groups ?? [];
  const categories = body?.categories ?? [];

  if (typeof endpoint !== "string" || endpoint.length > 2048) {
    return jsonResponse(request, env, 400, {
      ok: false,
      error: "subscription.endpoint is required",
    });
  }
  let endpointUrl;
  try {
    endpointUrl = new URL(endpoint);
  } catch {
    return jsonResponse(request, env, 400, {
      ok: false,
      error: "subscription.endpoint must be a URL",
    });
  }
  if (endpointUrl.protocol !== "https:") {
    return jsonResponse(request, env, 400, {
      ok: false,
      error: "subscription.endpoint must be https",
    });
  }
  try {
    const p256dhBytes = base64UrlToBytes(p256dh);
    const authBytes = base64UrlToBytes(auth);
    if (
      p256dhBytes.length !== 65 ||
      p256dhBytes[0] !== 0x04 ||
      authBytes.length < 16
    ) {
      throw new Error("invalid keys");
    }
  } catch {
    return jsonResponse(request, env, 400, {
      ok: false,
      error: "subscription.keys.p256dh/auth are invalid",
    });
  }
  if (!isStringArray(groups) || !isStringArray(categories)) {
    return jsonResponse(request, env, 400, {
      ok: false,
      error: "groups/categories must be arrays of strings",
    });
  }

  await env.DB.prepare(
    `INSERT INTO subscriptions (endpoint, p256dh, auth, groups, categories, created_at)
VALUES (?,?,?,?,?,?)
ON CONFLICT(endpoint) DO UPDATE SET
p256dh = excluded.p256dh,
auth = excluded.auth,
groups = excluded.groups,
categories = excluded.categories`,
  )
    .bind(
      endpoint,
      p256dh,
      auth,
      JSON.stringify(groups),
      JSON.stringify(categories),
      new Date().toISOString(),
    )
    .run();
  return jsonResponse(request, env, 200, { ok: true });
}

async function handleUnsubscribe(request, env) {
  const body = await readJson(request);
  if (typeof body?.endpoint !== "string" || body.endpoint.length === 0) {
    return jsonResponse(request, env, 400, {
      ok: false,
      error: "endpoint is required",
    });
  }
  await env.DB.prepare("DELETE FROM subscriptions WHERE endpoint =?")
    .bind(body.endpoint)
    .run();
  return jsonResponse(request, env, 200, { ok: true });
}

// cursor は不透明文字列。{ i: items の添字, e: 最後に処理した endpoint} を
// base64url(JSON) にしたもの。呼び出し側は nextCursor が返る間、同じ items で
// cursor 付きで呼び直すこと (購読者が途中で増減すると多少の重複・欠落があり得る)。
function encodeCursor(cursor) {
  return bytesToBase64Url(encoder.encode(JSON.stringify(cursor)));
}

function decodeCursor(text) {
  if (text === undefined || text === null || text === "")
    return { i: 0, e: "" };
  const parsed = JSON.parse(new TextDecoder().decode(base64UrlToBytes(text)));
  if (
    !Number.isInteger(parsed.i) ||
    parsed.i < 0 ||
    typeof parsed.e !== "string"
  ) {
    throw new Error("invalid cursor");
  }
  return parsed;
}

function notificationPayload(item) {
  const label = CATEGORY_LABELS[item.category] ?? item.category ?? "お知らせ";
  return JSON.stringify({
    title: item.group ? `【${item.group}】${item.title}` : `${item.title}`,
    id: item.id,
    body: label,
    url: `${SITE_URL}#id=${encodeURIComponent(item.id)}`,
  });
}

async function handleNotify(request, env) {
  if (
    !env.NOTIFY_TOKEN ||
    request.headers.get("Authorization") !== `Bearer ${env.NOTIFY_TOKEN}`
  ) {
    return jsonResponse(request, env, 401, {
      ok: false,
      error: "unauthorized",
    });
  }
  const body = await readJson(request);
  const items = body?.items;
  if (
    !Array.isArray(items) ||
    items.length === 0 ||
    items.length > MAX_ITEMS_PER_REQUEST
  ) {
    return jsonResponse(request, env, 400, {
      ok: false,
      error: `items must be an array of 1..${MAX_ITEMS_PER_REQUEST}`,
    });
  }
  for (const item of items) {
    if (
      item === null ||
      typeof item !== "object" ||
      typeof item.id !== "string" ||
      typeof item.group !== "string" ||
      typeof item.category !== "string" ||
      typeof item.title !== "string"
    ) {
      return jsonResponse(request, env, 400, {
        ok: false,
        error: "each item needs string id, group, category, title",
      });
    }
  }
  let cursor;
  try {
    cursor = decodeCursor(body.cursor);
  } catch {
    return jsonResponse(request, env, 400, {
      ok: false,
      error: "invalid cursor",
    });
  }

  const { results } = await env.DB.prepare(
    "SELECT endpoint, p256dh, auth, groups, categories FROM subscriptions ORDER BY endpoint",
  ).all();
  const subscriptions = results.map((row) => ({
    endpoint: row.endpoint,
    p256dh: row.p256dh,
    auth: row.auth,
    groups: parseStoredArray(row.groups),
    categories: parseStoredArray(row.categories),
  }));

  // (item, 購読者) の組を item 順 → endpoint 順に並べ、cursor の続きから最大 40 件取る。
  const batch = [];
  let nextCursor = null;
  outer: for (let i = cursor.i; i < items.length; i++) {
    const item = items[i];
    for (const subscription of subscriptions) {
      if (i === cursor.i && subscription.endpoint <= cursor.e) continue;
      if (!matchesSetting(subscription.groups, item.group)) continue;
      if (!matchesSetting(subscription.categories, item.category)) continue;
      if (batch.length >= MAX_SENDS_PER_REQUEST) {
        const last = batch[batch.length - 1];
        nextCursor = encodeCursor({
          i: last.itemIndex,
          e: last.subscription.endpoint,
        });
        break outer;
      }
      batch.push({ itemIndex: i, item, subscription });
    }
  }

  if (batch.length === 0) {
    return jsonResponse(request, env, 200, {
      ok: true,
      sent: 0,
      failed: 0,
      removed: 0,
      nextCursor: null,
    });
  }

  // isolate が生きている間は import 済みの VAPID 署名鍵を使い回す。
  if (!cachedVapidKey || cachedVapidKey.publicKey !== env.VAPID_PUBLIC_KEY) {
    cachedVapidKey = {
      publicKey: env.VAPID_PUBLIC_KEY,
      key: await importVapidPrivateKey(
        env.VAPID_PUBLIC_KEY,
        env.VAPID_PRIVATE_KEY,
      ),
    };
  }
  const vapidKey = cachedVapidKey.key;
  // JWT は push サービスのオリジンごとに 1 回だけ署名して使い回す (CPU 節約)。
  const authHeaderByOrigin = new Map();
  async function authorizationFor(endpoint) {
    const origin = new URL(endpoint).origin;
    if (!authHeaderByOrigin.has(origin)) {
      const jwt = await createVapidJwt(endpoint, env.VAPID_SUBJECT, vapidKey);
      authHeaderByOrigin.set(
        origin,
        `vapid t=${jwt}, k=${env.VAPID_PUBLIC_KEY}`,
      );
    }
    return authHeaderByOrigin.get(origin);
  }

  let sent = 0;
  let failed = 0;
  const goneEndpoints = [];
  await Promise.all(
    batch.map(async ({ item, subscription }) => {
      try {
        const encrypted = await encryptPayload(
          notificationPayload(item),
          subscription,
        );
        const response = await fetch(subscription.endpoint, {
          method: "POST",
          headers: {
            Authorization: await authorizationFor(subscription.endpoint),
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            TTL: String(PUSH_TTL_SECONDS),
            Urgency: "normal",
          },
          body: encrypted,
        });
        if (response.status === 404 || response.status === 410) {
          goneEndpoints.push(subscription.endpoint);
          failed++;
        } else if (response.ok) {
          sent++;
        } else {
          failed++;
        }
        // 応答 body は読まないが、接続を解放するために破棄する。
        await response.body?.cancel().catch(() => {});
      } catch {
        failed++;
      }
    }),
  );

  let removed = 0;
  if (goneEndpoints.length > 0) {
    // サブリクエストを増やさないよう、失効した購読は 1 クエリでまとめて消す。
    const placeholders = goneEndpoints.map(() => "?").join(", ");
    const result = await env.DB.prepare(
      `DELETE FROM subscriptions WHERE endpoint IN (${placeholders})`,
    )
      .bind(...goneEndpoints)
      .run();
    removed = result.meta?.changes ?? goneEndpoints.length;
  }

  return jsonResponse(request, env, 200, {
    ok: true,
    sent,
    failed,
    removed,
    nextCursor,
  });
}

// GitHub Actions の取得ワークフローを workflow_dispatch で起動する。
// 成功したら true。GITHUB_TOKEN 未設定なら false（何もしない）。
export async function dispatchFetchWorkflow(env, fetchImpl = fetch) {
  if (!env.GITHUB_TOKEN) return false;
  const res = await fetchImpl(
    "https://api.github.com/repos/popimx/48-theater-announcements-tool/actions/workflows/update.yml/dispatches",
    {
      method: "POST",
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${env.GITHUB_TOKEN}`,
        "Content-Type": "application/json",
        "User-Agent": "48-theater-announcements-push",
        "X-GitHub-Api-Version": "2022-11-28",
      },
      body: JSON.stringify({ ref: "main" }),
    },
  );
  if (!res.ok) {
    console.error(`workflow_dispatch failed: ${res.status}`);
    return false;
  }
  return true;
}

export default {
  // Cron Trigger (5 分ごと): 取得ワークフローを起動し、最終確認を進める。
  async scheduled(event, env, ctx) {
    ctx.waitUntil(dispatchFetchWorkflow(env));
  },
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "OPTIONS") {
      return new Response(null, {
        status: 204,
        headers: corsHeaders(request, env),
      });
    }
    try {
      if (request.method === "GET" && url.pathname === "/health") {
        return jsonResponse(request, env, 200, { ok: true });
      }
      if (request.method === "POST" && url.pathname === "/subscribe")
        return await handleSubscribe(request, env);
      if (request.method === "POST" && url.pathname === "/unsubscribe")
        return await handleUnsubscribe(request, env);
      if (request.method === "POST" && url.pathname === "/notify")
        return await handleNotify(request, env);
      return jsonResponse(request, env, 404, { ok: false, error: "not found" });
    } catch (error) {
      console.error(error);
      return jsonResponse(request, env, 500, {
        ok: false,
        error: "internal error",
      });
    }
  },
};
