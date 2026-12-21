// 本体 (src/index.js) の単体動作確認。Node.js の WebCrypto で実行する。
// 使い方: node test/test-webpush.mjs
import assert from "node:assert/strict";
import worker, {
  base64UrlToBytes,
  bytesToBase64Url,
  createVapidJwt,
  encryptPayload,
  importVapidPrivateKey,
} from "../src/index.js";

const encoder = new TextEncoder();
const decoder = new TextDecoder();
let passed = 0;
function ok(name) {
  passed++;
  console.log(`ok ${passed} - ${name}`);
}

// --- VAPID 鍵生成 (scripts/generate-vapid-keys.mjs と同じ手順) -------------
const vapidPair = await crypto.subtle.generateKey(
  { name: "ECDSA", namedCurve: "P-256" },
  true,
  ["sign", "verify"],
);
const vapidPublic = bytesToBase64Url(
  new Uint8Array(await crypto.subtle.exportKey("raw", vapidPair.publicKey)),
);
const vapidPrivate = (
  await crypto.subtle.exportKey("jwk", vapidPair.privateKey)
).d;
assert.equal(base64UrlToBytes(vapidPublic).length, 65);
assert.equal(base64UrlToBytes(vapidPrivate).length, 32);
ok("VAPID 鍵生成: 公開鍵 65 バイト / 秘密鍵 32 バイト (base64url)");

// --- VAPID JWT 署名と検証 --------------------------------------------------
const signingKey = await importVapidPrivateKey(vapidPublic, vapidPrivate);
const jwt = await createVapidJwt(
  "https://fcm.googleapis.com/fcm/send/abc123",
  "mailto:test@example.com",
  signingKey,
  1_700_000_000,
);
const [jwtHeader, jwtClaims, jwtSignature] = jwt.split(".");
assert.deepEqual(JSON.parse(decoder.decode(base64UrlToBytes(jwtHeader))), {
  typ: "JWT",
  alg: "ES256",
});
const claims = JSON.parse(decoder.decode(base64UrlToBytes(jwtClaims)));
assert.equal(claims.aud, "https://fcm.googleapis.com");
assert.equal(claims.sub, "mailto:test@example.com");
assert.equal(claims.exp, 1_700_000_000 + 12 * 60 * 60);
assert.equal(base64UrlToBytes(jwtSignature).length, 64);
const verified = await crypto.subtle.verify(
  { name: "ECDSA", hash: "SHA-256" },
  vapidPair.publicKey,
  base64UrlToBytes(jwtSignature),
  encoder.encode(`${jwtHeader}.${jwtClaims}`),
);
assert.equal(verified, true);
ok("VAPID JWT: ES256 署名を公開鍵で検証でき、aud/exp/sub が正しい");

// --- RFC 8291 §5 / Appendix A の公式テストベクタとバイト単位で一致 --------
{
  const asPublic =
    "BP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A8";
  const asPrivate = "yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw";
  const uaPublic =
    "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4";
  const authSecret = "BTBZMqHH6r4Tts7J_aSIgg";
  const salt = base64UrlToBytes("DGv6ra1nlYgDCS1FRnbzlw");
  const asPublicBytes = base64UrlToBytes(asPublic);
  const ephemeralKeyPair = {
    publicKey: await crypto.subtle.importKey(
      "raw",
      asPublicBytes,
      { name: "ECDH", namedCurve: "P-256" },
      true,
      [],
    ),
    privateKey: await crypto.subtle.importKey(
      "jwk",
      {
        kty: "EC",
        crv: "P-256",
        x: bytesToBase64Url(asPublicBytes.subarray(1, 33)),
        y: bytesToBase64Url(asPublicBytes.subarray(33, 65)),
        d: asPrivate,
        ext: true,
      },
      { name: "ECDH", namedCurve: "P-256" },
      false,
      ["deriveBits"],
    ),
  };
  const body = await encryptPayload(
    "When I grow up, I want to be a watermelon",
    { p256dh: uaPublic, auth: authSecret },
    { salt, ephemeralKeyPair },
  );
  const expected =
    "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml" +
    "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT" +
    "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN";
  assert.equal(bytesToBase64Url(body), expected);
  assert.equal(body.length, 144);
  ok(
    "aes128gcm 暗号化: RFC 8291 公式テストベクタとバイト単位で一致 (144 バイト)",
  );
}

// --- 受信側 (ブラウザ相当) を別実装して往復確認 ----------------------------
async function hkdf(ikm, salt, info, lengthBytes) {
  const key = await crypto.subtle.importKey("raw", ikm, "HKDF", false, [
    "deriveBits",
  ]);
  return new Uint8Array(
    await crypto.subtle.deriveBits(
      { name: "HKDF", hash: "SHA-256", salt, info },
      key,
      lengthBytes * 8,
    ),
  );
}

async function decryptPayload(
  body,
  uaPrivateKey,
  uaPublicBytes,
  authSecretBytes,
) {
  const salt = body.subarray(0, 16);
  const rs = new DataView(body.buffer, body.byteOffset).getUint32(16, false);
  const idlen = body[20];
  const asPublic = body.subarray(21, 21 + idlen);
  const ciphertext = body.subarray(21 + idlen);
  assert.equal(rs, 4096);
  assert.equal(idlen, 65);
  const asKey = await crypto.subtle.importKey(
    "raw",
    asPublic,
    { name: "ECDH", namedCurve: "P-256" },
    false,
    [],
  );
  const ecdhSecret = new Uint8Array(
    await crypto.subtle.deriveBits(
      { name: "ECDH", public: asKey },
      uaPrivateKey,
      256,
    ),
  );
  const keyInfo = new Uint8Array([
    ...encoder.encode("WebPush: info"),
    0,
    ...uaPublicBytes,
    ...asPublic,
  ]);
  const ikm = await hkdf(ecdhSecret, authSecretBytes, keyInfo, 32);
  const cek = await hkdf(
    ikm,
    salt,
    new Uint8Array([...encoder.encode("Content-Encoding: aes128gcm"), 0]),
    16,
  );
  const nonce = await hkdf(
    ikm,
    salt,
    new Uint8Array([...encoder.encode("Content-Encoding: nonce"), 0]),
    12,
  );
  const cekKey = await crypto.subtle.importKey(
    "raw",
    cek,
    { name: "AES-GCM" },
    false,
    ["decrypt"],
  );
  const padded = new Uint8Array(
    await crypto.subtle.decrypt(
      { name: "AES-GCM", iv: nonce, tagLength: 128 },
      cekKey,
      ciphertext,
    ),
  );
  assert.equal(padded[padded.length - 1], 0x02, "末尾の区切りは 0x02");
  return decoder.decode(padded.subarray(0, padded.length - 1));
}

const receiver = await crypto.subtle.generateKey(
  { name: "ECDH", namedCurve: "P-256" },
  true,
  ["deriveBits"],
);
const receiverPublic = new Uint8Array(
  await crypto.subtle.exportKey("raw", receiver.publicKey),
);
const receiverAuth = crypto.getRandomValues(new Uint8Array(16));
const payloadText = JSON.stringify({
  title: "出演メンバー変更のお知らせ",
  body: "出演メンバー変更",
  url: "https://popimx.github.io/48-theater-announcements-tool/#id=test-1",
});
const encrypted = await encryptPayload(payloadText, {
  p256dh: bytesToBase64Url(receiverPublic),
  auth: bytesToBase64Url(receiverAuth),
});
const decrypted = await decryptPayload(
  encrypted,
  receiver.privateKey,
  receiverPublic,
  receiverAuth,
);
assert.equal(decrypted, payloadText);
ok("aes128gcm 往復: 受信側の独立実装で復号でき、元の JSON と一致");

// --- Worker ハンドラ (D1 と push サービスをモック) --------------------------
class FakeDb {
  constructor() {
    this.rows = new Map();
  }
  prepare(sql) {
    const db = this;
    return {
      params: [],
      bind(...params) {
        this.params = params;
        return this;
      },
      async run() {
        if (sql.startsWith("INSERT INTO subscriptions")) {
          const [endpoint, p256dh, auth, groups, categories, created_at] =
            this.params;
          const existing = db.rows.get(endpoint);
          db.rows.set(endpoint, {
            endpoint,
            p256dh,
            auth,
            groups,
            categories,
            created_at: existing?.created_at ?? created_at,
          });
          return { meta: { changes: 1 } };
        }
        if (sql.includes("WHERE endpoint IN")) {
          let changes = 0;
          for (const endpoint of this.params)
            if (db.rows.delete(endpoint)) changes++;
          return { meta: { changes } };
        }
        if (sql.startsWith("DELETE FROM subscriptions")) {
          return { meta: { changes: db.rows.delete(this.params[0]) ? 1 : 0 } };
        }
        throw new Error("unexpected SQL: " + sql);
      },
      async all() {
        const results = [...db.rows.values()].sort((a, b) =>
          a.endpoint < b.endpoint ? -1 : 1,
        );
        return { results };
      },
    };
  }
}

const db = new FakeDb();
const env = {
  DB: db,
  VAPID_SUBJECT: "mailto:test@example.com",
  ALLOWED_ORIGIN: "https://popimx.github.io",
  VAPID_PUBLIC_KEY: vapidPublic,
  VAPID_PRIVATE_KEY: vapidPrivate,
  NOTIFY_TOKEN: "test-token",
};
const originHeaders = {
  Origin: "https://popimx.github.io",
  "Content-Type": "application/json",
};
const call = (path, init = {}) =>
  worker.fetch(new Request("https://worker.example" + path, init), env);

{
  const res = await call("/health", { headers: originHeaders });
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), { ok: true });
  assert.equal(
    res.headers.get("Access-Control-Allow-Origin"),
    "https://popimx.github.io",
  );
  const preflight = await call("/subscribe", {
    method: "OPTIONS",
    headers: { Origin: "http://localhost:8000" },
  });
  assert.equal(preflight.status, 204);
  assert.equal(
    preflight.headers.get("Access-Control-Allow-Origin"),
    "http://localhost:8000",
  );
  const evil = await call("/health", {
    headers: { Origin: "https://evil.example" },
  });
  assert.equal(evil.headers.get("Access-Control-Allow-Origin"), null);
  ok("GET /health と CORS: 許可オリジンと localhost のみ反映、OPTIONS 対応");
}

const subscriptionBody = (endpoint, groups, categories) =>
  JSON.stringify({
    subscription: {
      endpoint,
      keys: {
        p256dh: bytesToBase64Url(receiverPublic),
        auth: bytesToBase64Url(receiverAuth),
      },
    },
    groups,
    categories,
  });

{
  let res = await call("/subscribe", {
    method: "POST",
    headers: originHeaders,
    body: subscriptionBody("https://push.example/sub/1", ["AKB48"], []),
  });
  assert.equal(res.status, 200);
  // 同じ endpoint で設定を変えて再登録 = upsert
  res = await call("/subscribe", {
    method: "POST",
    headers: originHeaders,
    body: subscriptionBody(
      "https://push.example/sub/1",
      ["SKE48"],
      ["schedule"],
    ),
  });
  assert.equal(res.status, 200);
  assert.equal(db.rows.size, 1);
  assert.deepEqual(
    JSON.parse(db.rows.get("https://push.example/sub/1").groups),
    ["SKE48"],
  );
  res = await call("/subscribe", {
    method: "POST",
    headers: originHeaders,
    body: JSON.stringify({
      subscription: { endpoint: "http://push.example/x", keys: {} },
    }),
  });
  assert.equal(res.status, 400);
  ok("POST /subscribe: 保存と upsert、不正な endpoint/鍵は 400");
}

// 購読者を 45 人に増やして /notify の 40 件分割と nextCursor を確認する。
for (let i = 2; i <= 45; i++) {
  await call("/subscribe", {
    method: "POST",
    headers: originHeaders,
    body: subscriptionBody(`https://push.example/sub/${i}`, [], []),
  });
}
// sub/1 は SKE48 のみ、残り 44 人は全グループ。AKB48 の通知は 44 人が対象。
const sentRequests = [];
const realFetch = globalThis.fetch;
globalThis.fetch = async (url, init) => {
  sentRequests.push({ url, init });
  // 1 件だけ 410 Gone を返して失効購読の削除を確認する。
  return new Response(null, { status: url.endsWith("/sub/2") ? 410 : 201 });
};
try {
  let res = await call("/notify", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      items: [{ id: "a1", group: "AKB48", category: "schedule", title: "x" }],
    }),
  });
  assert.equal(res.status, 401);
  ok("POST /notify: Bearer トークンなしは 401");

  const notifyBody = (cursor) =>
    JSON.stringify({
      items: [
        {
          id: "a1",
          group: "AKB48",
          category: "schedule",
          title: "公演スケジュール更新",
        },
      ],
      ...(cursor ? { cursor } : {}),
    });
  const notifyHeaders = {
    "Content-Type": "application/json",
    Authorization: "Bearer test-token",
  };

  res = await call("/notify", {
    method: "POST",
    headers: notifyHeaders,
    body: notifyBody(),
  });
  let result = await res.json();
  assert.equal(res.status, 200);
  assert.equal(sentRequests.length, 12, "1 回目は最大 12 件（CPU上限対策）");
  assert.equal(result.sent, 11);
  assert.equal(result.failed, 1);
  assert.equal(result.removed, 1, "410 の購読を削除");
  assert.ok(result.nextCursor, "残りがあるので nextCursor を返す");
  assert.equal(db.rows.has("https://push.example/sub/2"), false);

  // 送信内容: VAPID ヘッダと、復号できるペイロード
  const first = sentRequests[0];
  assert.match(first.init.headers.Authorization, /^vapid t=[^,]+, k=/);
  assert.equal(first.init.headers["Content-Encoding"], "aes128gcm");
  const firstPayload = JSON.parse(
    await decryptPayload(
      new Uint8Array(first.init.body),
      receiver.privateKey,
      receiverPublic,
      receiverAuth,
    ),
  );
  assert.deepEqual(firstPayload, {
    title: "【AKB48】公演スケジュール更新",
    id: "a1",
    body: "新しいスケジュール",
    url: "https://popimx.github.io/48-theater-announcements-tool/#id=a1",
  });

  while (result.nextCursor) {
    res = await call("/notify", {
      method: "POST",
      headers: notifyHeaders,
      body: notifyBody(result.nextCursor),
    });
    result = await res.json();
  }
  assert.equal(sentRequests.length, 44, "cursorを辿って全44件");
  assert.equal(result.nextCursor, null);
  ok(
    "POST /notify: 設定に合う購読者へ 12 件ずつ送信、nextCursor、410 削除、ペイロード形式",
  );
} finally {
  globalThis.fetch = realFetch;
}

{
  const res = await call("/unsubscribe", {
    method: "POST",
    headers: originHeaders,
    body: JSON.stringify({ endpoint: "https://push.example/sub/1" }),
  });
  assert.equal(res.status, 200);
  assert.equal(db.rows.has("https://push.example/sub/1"), false);
  ok("POST /unsubscribe: 購読を削除");
}

// --- CPU 時間の実測 (Workers 無料枠 10ms との比較用) -------------------------
// Workers の CPU 時間は fetch の待ち時間を含まない。ここでは暗号化処理だけを測る。
const benchKeys = {
  p256dh: bytesToBase64Url(receiverPublic),
  auth: bytesToBase64Url(receiverAuth),
};
for (let i = 0; i < 20; i++) await encryptPayload(payloadText, benchKeys); // ウォームアップ

async function measure(label, fn, rounds) {
  const cpuStart = process.cpuUsage();
  const wallStart = performance.now();
  for (let i = 0; i < rounds; i++) await fn();
  const wallMs = performance.now() - wallStart;
  const cpu = process.cpuUsage(cpuStart);
  const cpuMs = (cpu.user + cpu.system) / 1000;
  console.log(
    `bench ${label}: ${rounds} 回で wall ${wallMs.toFixed(1)}ms / CPU ${cpuMs.toFixed(1)}ms ` +
      `(1 回あたり wall ${(wallMs / rounds).toFixed(3)}ms / CPU ${(cpuMs / rounds).toFixed(3)}ms)`,
  );
  return { wallMs, cpuMs };
}

await measure(
  "encryptPayload 1 件",
  () => encryptPayload(payloadText, benchKeys),
  200,
);
await measure(
  "VAPID JWT 署名 1 件 (オリジンごとに 1 回だけ)",
  () =>
    createVapidJwt(
      "https://fcm.googleapis.com/fcm/send/abc",
      "mailto:test@example.com",
      signingKey,
    ),
  200,
);
await measure(
  "encryptPayload 40 件直列 (/notify 1 回分)",
  async () => {
    for (let i = 0; i < 40; i++) await encryptPayload(payloadText, benchKeys);
  },
  10,
);
await measure(
  "encryptPayload 40 件並列 (/notify 1 回分、本体の実装)",
  () =>
    Promise.all(
      Array.from({ length: 40 }, () => encryptPayload(payloadText, benchKeys)),
    ),
  10,
);

console.log(`\n全 ${passed} 件の確認が成功`);
