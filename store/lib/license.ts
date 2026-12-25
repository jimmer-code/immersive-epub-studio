import crypto from "node:crypto";

export const TOKEN_PREFIX = "iep_pro_";

export interface LicensePayload {
  v: 1;
  plan: "pro_lifetime";
  lid: string;
  email: string;
  iat: number;
  exp?: number;
}

export interface SignedLicense {
  token: string;
  payload: LicensePayload;
}

function toBase64Url(buf: Buffer): string {
  return buf.toString("base64url");
}

function fromBase64Url(segment: string): Buffer {
  return Buffer.from(segment, "base64url");
}

const ED25519_PKCS8_PREFIX = Buffer.from("302e020100300506032b657004220420", "hex");
const ED25519_SPKI_PREFIX = Buffer.from("302a300506032b6570032100", "hex");

export function loadEd25519PrivateKey(rawInput: string): crypto.KeyObject {
  const normalized = rawInput.trim().replaceAll("\\n", "\n");
  if (!normalized) {
    throw new Error("Ed25519 private key is not configured.");
  }
  if (normalized.includes("BEGIN PRIVATE KEY")) {
    return crypto.createPrivateKey(normalized);
  }
  const decoded = fromBase64Url(normalized);
  if (decoded.length === 32) {
    return crypto.createPrivateKey({
      key: Buffer.concat([ED25519_PKCS8_PREFIX, decoded]),
      format: "der",
      type: "pkcs8",
    });
  }
  return crypto.createPrivateKey({ key: decoded, format: "der", type: "pkcs8" });
}

export function loadEd25519PublicKey(rawInput: string): crypto.KeyObject {
  const normalized = rawInput.trim().replaceAll("\\n", "\n");
  if (!normalized) {
    throw new Error("Ed25519 public key is not configured.");
  }
  if (normalized.includes("BEGIN PUBLIC KEY")) {
    return crypto.createPublicKey(normalized);
  }
  const decoded = fromBase64Url(normalized);
  if (decoded.length === 32) {
    return crypto.createPublicKey({
      key: Buffer.concat([ED25519_SPKI_PREFIX, decoded]),
      format: "der",
      type: "spki",
    });
  }
  return crypto.createPublicKey({ key: decoded, format: "der", type: "spki" });
}

export function signLicenseToken(
  privateKeyInput: string | crypto.KeyObject,
  options: {
    email: string;
    licenseId?: string;
    issuedAt?: number;
    exp?: number;
  },
): SignedLicense {
  const privateKey =
    typeof privateKeyInput === "string"
      ? loadEd25519PrivateKey(privateKeyInput)
      : privateKeyInput;

  const payload: LicensePayload = {
    v: 1,
    plan: "pro_lifetime",
    lid: options.licenseId ?? `iep_${crypto.randomBytes(6).toString("hex")}`,
    email: options.email.trim().toLowerCase(),
    iat: options.issuedAt ?? Math.floor(Date.now() / 1000),
  };
  if (typeof options.exp === "number") {
    payload.exp = options.exp;
  }

  const payloadBytes = Buffer.from(JSON.stringify(payload), "utf8");
  const sigBytes = crypto.sign(null, payloadBytes, privateKey);
  const token = `${TOKEN_PREFIX}${toBase64Url(payloadBytes)}.${toBase64Url(sigBytes)}`;
  return { token, payload };
}

export function verifyLicenseToken(
  token: string,
  publicKeyInput: string | crypto.KeyObject,
): { valid: boolean; payload?: LicensePayload; reason?: string } {
  const cleaned = token.trim();
  if (!cleaned.startsWith(TOKEN_PREFIX)) {
    return { valid: false, reason: "Invalid token prefix" };
  }
  const parts = cleaned.slice(TOKEN_PREFIX.length).split(".");
  if (parts.length !== 2 || !parts[0] || !parts[1]) {
    return { valid: false, reason: "Malformed token structure" };
  }

  const publicKey =
    typeof publicKeyInput === "string"
      ? loadEd25519PublicKey(publicKeyInput)
      : publicKeyInput;

  const payloadBytes = fromBase64Url(parts[0]);
  const sigBytes = fromBase64Url(parts[1]);
  if (sigBytes.length !== 64) {
    return { valid: false, reason: "Invalid Ed25519 signature length" };
  }
  const ok = crypto.verify(null, payloadBytes, publicKey, sigBytes);
  if (!ok) {
    return { valid: false, reason: "Signature verification failed" };
  }

  const payload = JSON.parse(payloadBytes.toString("utf8")) as LicensePayload;
  if (payload.plan !== "pro_lifetime") {
    return { valid: false, reason: "Unsupported plan" };
  }
  return { valid: true, payload };
}

export function generateActivationCode(): string {
  const raw = crypto.randomBytes(8).toString("hex").toUpperCase();
  return `IEP-${raw.slice(0, 4)}-${raw.slice(4, 8)}-${raw.slice(8, 12)}-${raw.slice(12, 16)}`;
}

export function hashCode(code: string): string {
  return crypto.createHash("sha256").update(code.trim().toUpperCase(), "utf8").digest("hex");
}

export function verifyCreemSignature(
  rawBody: Buffer,
  signatureHeader: string | undefined,
  secret: string,
): boolean {
  if (!signatureHeader || !secret) {
    return false;
  }
  const expectedHex = crypto.createHmac("sha256", secret).update(rawBody).digest("hex");
  const suppliedHex = signatureHeader.trim().replace(/^sha256=/i, "");
  const expectedBuf = Buffer.from(expectedHex, "utf8");
  const suppliedBuf = Buffer.from(suppliedHex, "utf8");
  if (expectedBuf.length !== suppliedBuf.length) {
    return false;
  }
  return crypto.timingSafeEqual(expectedBuf, suppliedBuf);
}
