#!/usr/bin/env node
import crypto from "node:crypto";

const { publicKey, privateKey } = crypto.generateKeyPairSync("ed25519");

const spkiDer = publicKey.export({ format: "der", type: "spki" });
const pkcs8Der = privateKey.export({ format: "der", type: "pkcs8" });
const rawPublic = spkiDer.subarray(spkiDer.length - 32).toString("base64url");
const rawPrivate = pkcs8Der.subarray(pkcs8Der.length - 32).toString("base64url");

console.log("# Immersive EPUB Studio Ed25519 License Keypair");
console.log("# Keep IEP_LICENSE_PRIVATE_KEY strictly secret (store/.env only, never commit).");
console.log(`IEP_LICENSE_PUBLIC_KEY=${rawPublic}`);
console.log(`IEP_LICENSE_PRIVATE_KEY=${rawPrivate}`);
