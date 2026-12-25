import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import type { AddressInfo } from "node:net";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { signLicenseToken } from "../lib/license.ts";
import { createStoreServer } from "../server.ts";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(__dirname, "../..");

function makeKeyPair() {
  const { publicKey, privateKey } = crypto.generateKeyPairSync("ed25519");
  const spki = publicKey.export({ format: "der", type: "spki" });
  const pkcs8 = privateKey.export({ format: "der", type: "pkcs8" });
  return {
    publicRawB64: spki.subarray(spki.length - 32).toString("base64url"),
    privateRawB64: pkcs8.subarray(pkcs8.length - 32).toString("base64url"),
  };
}

function hmacHex(body: string, secret: string): string {
  return crypto.createHmac("sha256", secret).update(body, "utf8").digest("hex");
}

async function startTestServer(overrides: Parameters<typeof createStoreServer>[0]) {
  const { server } = createStoreServer(overrides);
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  const { port } = server.address() as AddressInfo;
  return {
    baseUrl: `http://127.0.0.1:${port}`,
    close: () => new Promise<void>((resolve, reject) => server.close((e) => (e ? reject(e) : resolve()))),
  };
}

test("store API: healthz, plans, checkout, webhook HMAC, idempotency, email, exchange", async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "iep-store-test-"));
  const keys = makeKeyPair();
  const webhookSecret = "whsec_test_secret_123";
  const productId = "prod_iep_pro_lifetime";
  const sentEmails: Array<{ from: string; to: string[]; text: string }> = [];
  const checkoutCalls: Array<{ url: string; body: Record<string, unknown> }> = [];

  const mockFetch: typeof fetch = async (input, init) => {
    const url = String(input);
    if (url.endsWith("/v1/checkouts")) {
      checkoutCalls.push({ url, body: JSON.parse(String(init?.body ?? "{}")) });
      return new Response(
        JSON.stringify({ id: "chk_123", checkout_url: "https://checkout.creem.io/session/chk_123" }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    }
    if (url === "https://api.resend.com/emails") {
      sentEmails.push(JSON.parse(String(init?.body ?? "{}")));
      return new Response(JSON.stringify({ id: "email_123" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }
    return new Response("not found", { status: 404 });
  };

  const srv = await startTestServer({
    basePath: "/store/epub",
    publicDir: path.join(tmpDir, "missing_public"),
    dataPath: path.join(tmpDir, "store.json"),
    creemApiKey: "creem_test_key",
    creemProductId: productId,
    creemWebhookSecret: webhookSecret,
    privateKey: keys.privateRawB64,
    resendApiKey: "re_test_key",
    resendFrom: "Immersive EPUB Studio <keys@br.acity.me>",
    fetchImpl: mockFetch,
  });

  try {
    // Healthz and JSON fallback when store/public/ is absent.
    const healthRes = await fetch(`${srv.baseUrl}/store/epub/api/healthz`);
    assert.equal(healthRes.status, 200);
    const health = (await healthRes.json()) as { ok: boolean; base_path: string };
    assert.equal(health.ok, true);
    assert.equal(health.base_path, "/store/epub");

    const rootRes = await fetch(`${srv.baseUrl}/store/epub/`);
    assert.equal(rootRes.status, 200);
    assert.equal(((await rootRes.json()) as { service: string }).service, "immersive-epub-studio-store");

    // Plans endpoint.
    const plansRes = await fetch(`${srv.baseUrl}/store/epub/api/plans`);
    assert.equal(plansRes.status, 200);
    const plansJson = (await plansRes.json()) as { plans: Array<{ id: string; price_usd: number }> };
    assert.equal(plansJson.plans.some((p) => p.id === "pro_lifetime" && p.price_usd === 19), true);

    // Checkout endpoint.
    const chkRes = await fetch(`${srv.baseUrl}/store/epub/api/checkout`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email: "buyer@example.com" }),
    });
    assert.equal(chkRes.status, 200);
    const chkJson = (await chkRes.json()) as { checkout_url: string };
    assert.equal(chkJson.checkout_url, "https://checkout.creem.io/session/chk_123");
    assert.equal(checkoutCalls.length, 1);
    assert.equal(checkoutCalls[0].body.product_id, productId);

    // Bad HMAC rejected with 401.
    const badWh = await fetch(`${srv.baseUrl}/store/epub/webhooks/creem`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "creem-signature": "deadbeef" },
      body: "{}",
    });
    assert.equal(badWh.status, 401);

    // Unmatched product_id acknowledged with 200 and ignored.
    const otherPayload = JSON.stringify({
      id: "evt_other",
      eventType: "checkout.completed",
      object: { product: { id: "prod_someone_else" }, customer: { email: "x@y.z" }, order: { id: "ord_other" } },
    });
    const otherWh = await fetch(`${srv.baseUrl}/store/epub/webhooks/creem`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "creem-signature": hmacHex(otherPayload, webhookSecret),
      },
      body: otherPayload,
    });
    assert.equal(otherWh.status, 200);
    assert.equal(((await otherWh.json()) as { ignored: boolean }).ignored, true);
    assert.equal(sentEmails.length, 0);

    // Valid matching webhook mints token and emails activation code via Resend.
    const validPayload = JSON.stringify({
      id: "evt_pro_001",
      eventType: "checkout.completed",
      object: {
        id: "chk_001",
        product: { id: productId },
        customer: { email: "reader@example.com" },
        order: { id: "ord_001" },
      },
    });
    const whRes = await fetch(`${srv.baseUrl}/store/epub/webhooks/creem`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "creem-signature": hmacHex(validPayload, webhookSecret),
      },
      body: validPayload,
    });
    assert.equal(whRes.status, 200);
    const whJson = (await whRes.json()) as { ok: boolean; emailed: boolean; license_id: string };
    assert.equal(whJson.ok, true);
    assert.equal(whJson.emailed, true);
    assert.equal(sentEmails.length, 1);
    assert.equal(sentEmails[0].from, "Immersive EPUB Studio <keys@br.acity.me>");

    // Duplicate event is idempotent and sends no extra email.
    const dupRes = await fetch(`${srv.baseUrl}/store/epub/webhooks/creem`, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "creem-signature": hmacHex(validPayload, webhookSecret),
      },
      body: validPayload,
    });
    assert.equal(dupRes.status, 200);
    assert.equal(((await dupRes.json()) as { duplicate: boolean }).duplicate, true);
    assert.equal(sentEmails.length, 1);

    // Extract short code from email and exchange for offline Ed25519 token.
    const match = sentEmails[0].text.match(/IEP-[A-F0-9]{4}-[A-F0-9]{4}-[A-F0-9]{4}-[A-F0-9]{4}/);
    assert.ok(match, "Expected activation code in Resend email body");
    const exRes = await fetch(`${srv.baseUrl}/store/epub/api/license/exchange`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code: match[0] }),
    });
    assert.equal(exRes.status, 200);
    const exJson = (await exRes.json()) as { token: string; license_id: string };
    assert.equal(exJson.license_id, whJson.license_id);
    assert.ok(exJson.token.startsWith("iep_pro_"));

    // Cross-language check: Python must verify the Node-signed webhook token!
    const pyOut = execFileSync(
      "uv",
      [
        "run",
        "python",
        "-c",
        "import json, sys; from immersive_epub_studio.license import verify_license_token; " +
          "st = verify_license_token(sys.argv[1], public_key=sys.argv[2]); " +
          "print(json.dumps({'active': st.active, 'plan': st.plan, 'email': st.email, 'lid': st.license_id}))",
        exJson.token,
        keys.publicRawB64,
      ],
      { cwd: REPO_ROOT, encoding: "utf8" },
    );
    const pyParsed = JSON.parse(pyOut.trim()) as { active: boolean; plan: string; email: string; lid: string };
    assert.equal(pyParsed.active, true);
    assert.equal(pyParsed.plan, "pro_lifetime");
    assert.equal(pyParsed.email, "reader@example.com");
    assert.equal(pyParsed.lid, whJson.license_id);
  } finally {
    await srv.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test("store works at root BASE_PATH=/ and cross-language Node sign -> Python verify", async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), "iep-store-root-"));
  const pubDir = path.join(tmpDir, "public");
  fs.mkdirSync(pubDir, { recursive: true });
  fs.writeFileSync(path.join(pubDir, "index.html"), "<html><body>stub</body></html>", "utf8");
  const keys = makeKeyPair();

  const srv = await startTestServer({
    basePath: "/",
    publicDir: pubDir,
    dataPath: path.join(tmpDir, "store.json"),
    privateKey: keys.privateRawB64,
  });

  try {
    const res = await fetch(`${srv.baseUrl}/`);
    assert.equal(res.status, 200);
    assert.match(await res.text(), /stub/);

    const hz = await fetch(`${srv.baseUrl}/api/healthz`);
    assert.equal(hz.status, 200);
    assert.equal(((await hz.json()) as { base_path: string }).base_path, "/");

    const signed = signLicenseToken(keys.privateRawB64, {
      email: "cross@example.com",
      licenseId: "iep_cross_001",
    });
    const pyOut = execFileSync(
      "uv",
      [
        "run",
        "python",
        "-c",
        "import json, sys; from immersive_epub_studio.license import verify_license_token; " +
          "st = verify_license_token(sys.argv[1], public_key=sys.argv[2]); " +
          "print(json.dumps({'active': st.active, 'lid': st.license_id}))",
        signed.token,
        keys.publicRawB64,
      ],
      { cwd: REPO_ROOT, encoding: "utf8" },
    );
    assert.deepEqual(JSON.parse(pyOut.trim()), { active: true, lid: "iep_cross_001" });
  } finally {
    await srv.close();
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});
