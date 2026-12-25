# Immersive EPUB Studio — Storefront & License API

Zero-dependency Node 24 server implementing Creem.io checkout, HMAC-SHA256 webhooks, idempotent Ed25519 license minting, short-code exchange, and optional Resend email delivery.

## Setup

```bash
node scripts/keygen.mjs
cp .env.example .env
# Fill in CREEM_*, IEP_LICENSE_PRIVATE_KEY, and RESEND_API_KEY
node server.ts
```

## Endpoints (`BASE_PATH` default `/store/epub`, also works at `/`)

- `GET {BASE_PATH}/api/healthz` — health and configuration flags
- `GET {BASE_PATH}/api/plans` — Free Trial vs Pro Lifetime ($19 one-time) + BYOK cost examples
- `POST {BASE_PATH}/api/checkout` — creates a Creem Checkout API v1 session (`{ email?, success_url? }`)
- `POST {BASE_PATH}/api/license/exchange` — exchanges `{ code }` for `{ token, license_id, plan, email, issued_at }`
- `POST {BASE_PATH}/webhooks/creem` — verifies `creem-signature` (HMAC-SHA256), ignores unmatched `product_id`s with `200`, enforces idempotency, mints Ed25519 license token, and emails the buyer via Resend
- Static files in `store/public/` are served automatically when present; otherwise `GET {BASE_PATH}/` returns JSON status.

## Tests

```bash
node --test test/store.test.ts
```
