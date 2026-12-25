import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  generateActivationCode,
  hashCode,
  signLicenseToken,
  verifyCreemSignature,
} from "./lib/license.ts";
import { StoreDatabase } from "./lib/store_db.ts";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

export interface StoreConfig {
  port: number;
  host: string;
  basePath: string;
  publicDir: string;
  dataPath: string;
  publicUrl: string;
  creemApiBase: string;
  creemApiKey: string;
  creemProductId: string;
  creemWebhookSecret: string;
  privateKey: string;
  resendApiKey: string;
  resendFrom: string;
  fetchImpl: typeof fetch;
}

export const PLANS = [
  {
    id: "free_trial",
    name: "Free Trial",
    price_usd: 0,
    billing: "free",
    summary: "Try Immersive EPUB Studio on your own EPUB before paying.",
    limits: {
      max_chapters: 2,
      max_source_chars: 15000,
      max_workers: 1,
      glossary_extraction: false,
      batch_folder: false,
    },
    features: [
      "Bilingual and target-only EPUB 2/3 export",
      "Preserves images, MathML/LaTeX, code blocks, footnotes, CSS, and TOC",
      "Bring your own API key (OpenAI, DeepSeek, OpenRouter, Gemini, Ollama)",
      "Up to 2 chapters / 15,000 source characters per book",
    ],
  },
  {
    id: "pro_lifetime",
    name: "Pro Lifetime",
    price_usd: 19,
    billing: "one_time",
    summary: "Pay $19 once, own forever. Offline Ed25519 license with zero subscriptions.",
    limits: {
      max_chapters: null,
      max_source_chars: null,
      max_workers: 8,
      glossary_extraction: true,
      batch_folder: true,
    },
    features: [
      "Unlimited full-book chapters and source length",
      "Automatic glossary extraction for consistent names & terms",
      "Parallel translation up to 8 concurrent chapters (--workers 8)",
      "Batch folder translation across entire libraries",
      "SQLite checkpoint resume so interrupted books never waste API credits",
      "Offline-verifiable Ed25519 license token (iep_pro_...)",
    ],
  },
];

export const BYOK_COST_EXAMPLES = [
  { provider: "DeepSeek", model: "deepseek-chat", book_300p_estimate_usd: "~$0.15" },
  { provider: "Google Gemini", model: "gemini-2.5-flash", book_300p_estimate_usd: "~$0.15–$0.30" },
  { provider: "OpenAI", model: "gpt-4.1-mini", book_300p_estimate_usd: "~$0.45–$0.80" },
  { provider: "Ollama (Local)", model: "qwen2.5:7b", book_300p_estimate_usd: "$0.00" },
];

const MIME_TYPES: Record<string, string> = {
  ".html": "text/html; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".mjs": "application/javascript; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".jpeg": "image/jpeg",
  ".webp": "image/webp",
  ".ico": "image/x-icon",
  ".woff2": "font/woff2",
  ".txt": "text/plain; charset=utf-8",
};

export function normalizeBasePath(raw: string | undefined): string {
  const value = (raw ?? "/store/epub").trim();
  if (!value || value === "/") {
    return "";
  }
  const withLeading = value.startsWith("/") ? value : `/${value}`;
  return withLeading.replace(/\/+$/, "");
}

export function loadConfigFromEnv(overrides: Partial<StoreConfig> = {}): StoreConfig {
  const basePath = normalizeBasePath(overrides.basePath ?? process.env.BASE_PATH);
  const defaultPublicUrl = `https://br.acity.me${basePath || ""}`;
  return {
    port: overrides.port ?? Number(process.env.PORT ?? 4380),
    host: overrides.host ?? process.env.HOST ?? "0.0.0.0",
    basePath,
    publicDir: overrides.publicDir ?? process.env.STORE_PUBLIC_DIR ?? path.join(__dirname, "public"),
    dataPath: overrides.dataPath ?? process.env.STORE_DATA_PATH ?? path.join(__dirname, "data", "store.json"),
    publicUrl: (overrides.publicUrl ?? process.env.PUBLIC_URL ?? defaultPublicUrl).replace(/\/+$/, ""),
    creemApiBase: (overrides.creemApiBase ?? process.env.CREEM_API_BASE ?? "https://api.creem.io").replace(/\/+$/, ""),
    creemApiKey: overrides.creemApiKey ?? process.env.CREEM_API_KEY ?? "",
    creemProductId: overrides.creemProductId ?? process.env.CREEM_PRODUCT_ID ?? "",
    creemWebhookSecret: overrides.creemWebhookSecret ?? process.env.CREEM_WEBHOOK_SECRET ?? "",
    privateKey: overrides.privateKey ?? process.env.IEP_LICENSE_PRIVATE_KEY ?? "",
    resendApiKey: overrides.resendApiKey ?? process.env.RESEND_API_KEY ?? "",
    resendFrom: overrides.resendFrom ?? process.env.RESEND_FROM ?? "Immersive EPUB Studio <keys@br.acity.me>",
    fetchImpl: overrides.fetchImpl ?? fetch,
  };
}

function sendJson(res: http.ServerResponse, status: number, body: unknown): void {
  const data = Buffer.from(JSON.stringify(body), "utf8");
  res.writeHead(status, {
    "Content-Type": "application/json; charset=utf-8",
    "Content-Length": data.length,
    "Cache-Control": "no-store",
  });
  res.end(data);
}

async function readRawBody(req: http.IncomingMessage, maxBytes = 1024 * 1024): Promise<Buffer> {
  const chunks: Buffer[] = [];
  let total = 0;
  for await (const chunk of req) {
    const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
    total += buf.length;
    if (total > maxBytes) {
      throw new Error("Request body too large");
    }
    chunks.push(buf);
  }
  return Buffer.concat(chunks);
}

function parseJsonBody(raw: Buffer): Record<string, unknown> {
  if (raw.length === 0) {
    return {};
  }
  const parsed: unknown = JSON.parse(raw.toString("utf8"));
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    throw new Error("JSON body must be an object");
  }
  return parsed as Record<string, unknown>;
}

function matchRoute(pathname: string, basePath: string): string | null {
  if (!basePath) {
    return pathname || "/";
  }
  if (pathname === basePath) {
    return "/";
  }
  if (pathname.startsWith(`${basePath}/`)) {
    return pathname.slice(basePath.length);
  }
  return null;
}

function tryServeStatic(res: http.ServerResponse, publicDir: string, relPath: string): boolean {
  const root = path.resolve(publicDir);
  if (!fs.existsSync(root) || !fs.statSync(root).isDirectory()) {
    return false;
  }
  const cleanRel = relPath === "/" ? "/index.html" : relPath;
  let decoded: string;
  try {
    decoded = decodeURIComponent(cleanRel);
  } catch {
    return false;
  }
  const candidate = path.resolve(root, `.${decoded}`);
  if (candidate !== root && !candidate.startsWith(`${root}${path.sep}`)) {
    sendJson(res, 403, { error: "Forbidden path" });
    return true;
  }
  if (!fs.existsSync(candidate) || !fs.statSync(candidate).isFile()) {
    return false;
  }
  const ext = path.extname(candidate).toLowerCase();
  const data = fs.readFileSync(candidate);
  res.writeHead(200, {
    "Content-Type": MIME_TYPES[ext] ?? "application/octet-stream",
    "Content-Length": data.length,
  });
  res.end(data);
  return true;
}

async function sendLicenseEmail(
  config: StoreConfig,
  email: string,
  activationCode: string,
  token: string,
  licenseId: string,
): Promise<boolean> {
  if (!config.resendApiKey || !email) {
    return false;
  }
  const textBody = [
    "Thank you for purchasing Immersive EPUB Studio Pro Lifetime!",
    "",
    `License ID: ${licenseId}`,
    `Activation Code: ${activationCode}`,
    "",
    "Activate in CLI:",
    `  iep-studio activate ${activationCode}`,
    "",
    "Or activate completely offline with your signed Ed25519 token:",
    `  iep-studio activate ${token}`,
    "",
    "Questions? Reply to this email.",
    "— Immersive EPUB Studio",
  ].join("\n");

  const response = await config.fetchImpl("https://api.resend.com/emails", {
    method: "POST",
    headers: {
      Authorization: `Bearer ${config.resendApiKey}`,
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      from: config.resendFrom,
      to: [email],
      subject: "Your Immersive EPUB Studio Pro Lifetime License",
      text: textBody,
    }),
  });
  return response.ok;
}

function extractCreemOrderFields(payload: Record<string, unknown>): {
  eventType: string;
  eventId: string;
  productId: string;
  orderId: string;
  email: string;
} {
  const obj = (payload.object && typeof payload.object === "object"
    ? payload.object
    : payload) as Record<string, unknown>;
  const product = obj.product && typeof obj.product === "object"
    ? (obj.product as Record<string, unknown>)
    : {};
  const customer = obj.customer && typeof obj.customer === "object"
    ? (obj.customer as Record<string, unknown>)
    : {};
  const order = obj.order && typeof obj.order === "object"
    ? (obj.order as Record<string, unknown>)
    : {};
  const metadata = obj.metadata && typeof obj.metadata === "object"
    ? (obj.metadata as Record<string, unknown>)
    : {};

  const eventType = String(payload.eventType ?? payload.type ?? "");
  const eventId = String(payload.id ?? obj.id ?? crypto.randomUUID());
  const productId = String(
    product.id ?? obj.product_id ?? order.product ?? metadata.product_id ?? "",
  );
  const orderId = String(order.id ?? obj.order_id ?? obj.id ?? eventId);
  const email = String(
    customer.email ?? obj.customer_email ?? metadata.email ?? "",
  ).trim().toLowerCase();

  return { eventType, eventId, productId, orderId, email };
}

export function createStoreServer(overrides: Partial<StoreConfig> = {}): {
  server: http.Server;
  config: StoreConfig;
  db: StoreDatabase;
} {
  const config = loadConfigFromEnv(overrides);
  const db = new StoreDatabase(config.dataPath);

  const server = http.createServer(async (req, res) => {
    try {
      const method = (req.method ?? "GET").toUpperCase();
      const url = new URL(req.url ?? "/", `http://${req.headers.host ?? "localhost"}`);
      const route = matchRoute(url.pathname, config.basePath);
      if (route === null) {
        sendJson(res, 404, { error: "Not found" });
        return;
      }

      if (method === "GET" && route === "/api/healthz") {
        sendJson(res, 200, {
          ok: true,
          service: "immersive-epub-studio-store",
          base_path: config.basePath || "/",
          configured: {
            creem: Boolean(config.creemApiKey && config.creemProductId && config.creemWebhookSecret),
            ed25519: Boolean(config.privateKey),
            resend: Boolean(config.resendApiKey),
          },
          stats: db.stats(),
        });
        return;
      }

      if (method === "GET" && route === "/api/plans") {
        sendJson(res, 200, {
          product: "Immersive EPUB Studio",
          currency: "USD",
          plans: PLANS,
          byok_cost_examples: BYOK_COST_EXAMPLES,
        });
        return;
      }

      if (method === "POST" && route === "/api/checkout") {
        if (!config.creemApiKey || !config.creemProductId) {
          sendJson(res, 503, { error: "Creem checkout is not configured on this server." });
          return;
        }
        let body: Record<string, unknown>;
        try {
          body = parseJsonBody(await readRawBody(req));
        } catch (err) {
          sendJson(res, 400, { error: err instanceof Error ? err.message : "Invalid JSON body" });
          return;
        }

        const email = typeof body.email === "string" ? body.email.trim().toLowerCase() : undefined;
        const successUrl =
          typeof body.success_url === "string" && body.success_url.startsWith("https://")
            ? body.success_url
            : `${config.publicUrl}/?checkout=success`;
        const requestId = `iep_${crypto.randomBytes(8).toString("hex")}`;

        const checkoutPayload: Record<string, unknown> = {
          product_id: config.creemProductId,
          request_id: requestId,
          success_url: successUrl,
          metadata: {
            plan: "pro_lifetime",
            product: "immersive-epub-studio",
            ...(email ? { email } : {}),
          },
        };
        if (email) {
          checkoutPayload.customer = { email };
        }

        const creemRes = await config.fetchImpl(`${config.creemApiBase}/v1/checkouts`, {
          method: "POST",
          headers: {
            "x-api-key": config.creemApiKey,
            "Content-Type": "application/json",
          },
          body: JSON.stringify(checkoutPayload),
        });

        if (!creemRes.ok) {
          const errText = (await creemRes.text()).slice(0, 300);
          sendJson(res, 502, { error: `Creem checkout creation failed (${creemRes.status}): ${errText}` });
          return;
        }
        const creemData = (await creemRes.json()) as Record<string, unknown>;
        const checkoutUrl = String(creemData.checkout_url ?? creemData.url ?? "");
        if (!checkoutUrl) {
          sendJson(res, 502, { error: "Creem response did not include checkout_url." });
          return;
        }
        sendJson(res, 200, {
          ok: true,
          plan: "pro_lifetime",
          price_usd: 19,
          checkout_id: String(creemData.id ?? requestId),
          checkout_url: checkoutUrl,
        });
        return;
      }

      if (method === "POST" && route === "/api/license/exchange") {
        let body: Record<string, unknown>;
        try {
          body = parseJsonBody(await readRawBody(req));
        } catch (err) {
          sendJson(res, 400, { error: err instanceof Error ? err.message : "Invalid JSON body" });
          return;
        }

        const code = typeof body.code === "string" ? body.code.trim() : "";
        if (!code) {
          sendJson(res, 400, { error: "Activation code is required." });
          return;
        }
        const record = db.exchangeByCodeHash(hashCode(code));
        if (!record) {
          sendJson(res, 404, { error: "Activation code not found." });
          return;
        }
        sendJson(res, 200, {
          ok: true,
          token: record.token,
          license_id: record.license_id,
          plan: record.plan,
          email: record.email,
          issued_at: record.issued_at,
        });
        return;
      }

      if (method === "POST" && route === "/webhooks/creem") {
        const rawBody = await readRawBody(req, 2 * 1024 * 1024);
        const signature = req.headers["creem-signature"];
        const sigHeader = Array.isArray(signature) ? signature[0] : signature;
        if (!verifyCreemSignature(rawBody, sigHeader, config.creemWebhookSecret)) {
          sendJson(res, 401, { error: "Invalid webhook signature." });
          return;
        }
        let payload: Record<string, unknown>;
        try {
          payload = parseJsonBody(rawBody);
        } catch (err) {
          sendJson(res, 400, { error: err instanceof Error ? err.message : "Invalid JSON payload" });
          return;
        }

        const fields = extractCreemOrderFields(payload);
        // Acknowledge unmatched products with 200 so shared Creem accounts never retry-loop.
        if (config.creemProductId && fields.productId !== config.creemProductId) {
          sendJson(res, 200, { ok: true, ignored: true, reason: "unmatched_product_id" });
          return;
        }
        const supportedEvents = new Set(["checkout.completed", "order.completed"]);
        if (fields.eventType && !supportedEvents.has(fields.eventType)) {
          sendJson(res, 200, { ok: true, ignored: true, reason: "unsupported_event" });
          return;
        }
        if (db.hasProcessed(fields.eventId, fields.orderId)) {
          sendJson(res, 200, { ok: true, duplicate: true });
          return;
        }
        if (!config.privateKey) {
          sendJson(res, 503, { error: "Ed25519 signing key is not configured." });
          return;
        }

        const activationCode = generateActivationCode();
        const codeHash = hashCode(activationCode);
        const signed = signLicenseToken(config.privateKey, { email: fields.email || "buyer@local" });
        db.recordIssuedLicense({
          code_hash: codeHash,
          license_id: signed.payload.lid,
          email: signed.payload.email,
          plan: "pro_lifetime",
          token: signed.token,
          event_id: fields.eventId,
          order_id: fields.orderId,
          issued_at: signed.payload.iat,
          exchanges: 0,
          emailed: false,
        });

        let emailed = false;
        if (fields.email && config.resendApiKey) {
          emailed = await sendLicenseEmail(
            config,
            fields.email,
            activationCode,
            signed.token,
            signed.payload.lid,
          );
          if (emailed) {
            db.markEmailed(codeHash);
          }
        }

        sendJson(res, 200, {
          ok: true,
          license_id: signed.payload.lid,
          emailed,
        });
        return;
      }

      if (method === "GET" || method === "HEAD") {
        if (tryServeStatic(res, config.publicDir, route)) {
          return;
        }
        if (route === "/") {
          sendJson(res, 200, {
            ok: true,
            service: "immersive-epub-studio-store",
            base_path: config.basePath || "/",
            plans_url: `${config.basePath}/api/plans`,
            health_url: `${config.basePath}/api/healthz`,
          });
          return;
        }
      }

      sendJson(res, 404, { error: "Not found" });
    } catch (err) {
      sendJson(res, 500, {
        error: err instanceof Error ? err.message : "Internal server error",
      });
    }
  });

  return { server, config, db };
}

const isEntrypoint =
  process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);

if (isEntrypoint) {
  const { server, config } = createStoreServer();
  server.listen(config.port, config.host, () => {
    console.log(
      `[immersive-epub-studio-store] listening on http://${config.host}:${config.port}${config.basePath || "/"}`,
    );
  });
}
