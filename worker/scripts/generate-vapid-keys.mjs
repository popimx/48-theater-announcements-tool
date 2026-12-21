// VAPID 鍵ペア (P-256) を生成して base64url で表示する。外部ライブラリ不要。
// 使い方: node scripts/generate-vapid-keys.mjs
// 表示された秘密鍵は wrangler secret に登録するだけで、ファイルや Git に残さないこと。

const keyPair = await crypto.subtle.generateKey(
  { name: "ECDSA", namedCurve: "P-256" },
  true,
  ["sign", "verify"],
);
const publicRaw = new Uint8Array(
  await crypto.subtle.exportKey("raw", keyPair.publicKey),
);
const jwk = await crypto.subtle.exportKey("jwk", keyPair.privateKey);

function bytesToBase64Url(bytes) {
  return Buffer.from(bytes).toString("base64url");
}

console.log("VAPID_PUBLIC_KEY=" + bytesToBase64Url(publicRaw));
console.log("VAPID_PRIVATE_KEY=" + jwk.d);
console.error(
  "\n公開鍵はフロントの config.js (vapidPublicKey) にも同じ値を書くこと。\n" +
    "秘密鍵は `npx wrangler secret put VAPID_PRIVATE_KEY` で登録し、どこにも保存しないこと。",
);
