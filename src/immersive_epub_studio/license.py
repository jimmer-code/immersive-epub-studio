"""Offline Ed25519 license verification and short-code activation."""

from __future__ import annotations

import base64
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_der_public_key, load_pem_public_key

from .errors import LicenseError

TOKEN_PREFIX = "iep_pro_"
FREE_MAX_CHAPTERS = 2
FREE_MAX_CHARS = 15_000
FREE_MAX_WORKERS = 1
PRO_MAX_WORKERS = 8

DEFAULT_STORE_URL = "https://br.acity.me/store/epub"
# Production Ed25519 public key (raw 32-byte base64url). Never commit private keys.
DEFAULT_PUBLIC_KEY_B64 = "QoOhosgXdpdwjNXpxqmIYv25AVzEWe3OYIFwyth73GY"


@dataclass(frozen=True, slots=True)
class LicenseStatus:
    active: bool
    plan: str  # "free" | "pro_lifetime"
    email: str | None = None
    license_id: str | None = None
    issued_at: int | None = None
    reason: str | None = None
    source: str | None = None  # "env" | "file" | "inline" | None

    def to_dict(self) -> dict[str, object]:
        return {
            "active": self.active,
            "plan": self.plan,
            "email": self.email,
            "license_id": self.license_id,
            "issued_at": self.issued_at,
            "reason": self.reason,
            "source": self.source,
            "limits": {
                "max_chapters": None if self.active else FREE_MAX_CHAPTERS,
                "max_chars": None if self.active else FREE_MAX_CHARS,
                "max_workers": PRO_MAX_WORKERS if self.active else FREE_MAX_WORKERS,
                "glossary_extraction": self.active,
                "batch_folder": self.active,
            },
            "upgrade_url": store_url(),
        }


def store_url() -> str:
    return os.environ.get("IEP_STORE_URL", DEFAULT_STORE_URL).rstrip("/")


def license_file_path() -> Path:
    custom = os.environ.get("IEP_LICENSE_FILE")
    if custom:
        return Path(custom).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return base / "immersive-epub-studio" / "license.key"


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * ((4 - len(segment) % 4) % 4)
    return base64.urlsafe_b64decode((segment + padding).encode("ascii"))


def load_public_key(raw_key: str | None = None) -> Ed25519PublicKey | None:
    """Load an Ed25519 public key from PEM, DER base64, or raw 32-byte base64url."""
    value = (raw_key if raw_key is not None else os.environ.get("IEP_LICENSE_PUBLIC_KEY", "")).strip()
    if not value:
        value = DEFAULT_PUBLIC_KEY_B64.strip()
    if not value:
        return None

    normalized = value.replace("\\n", "\n")
    try:
        if "BEGIN PUBLIC KEY" in normalized:
            loaded = load_pem_public_key(normalized.encode("utf-8"))
            if isinstance(loaded, Ed25519PublicKey):
                return loaded
            return None

        decoded = _b64url_decode(normalized)
        if len(decoded) == 32:
            return Ed25519PublicKey.from_public_bytes(decoded)
        loaded = load_der_public_key(decoded)
        if isinstance(loaded, Ed25519PublicKey):
            return loaded
    except Exception:
        return None
    return None


def verify_license_token(
    token: str,
    *,
    public_key: str | Ed25519PublicKey | None = None,
    now: int | None = None,
) -> LicenseStatus:
    """Verify an offline Ed25519 ``iep_pro_<payload_b64>.<sig_b64>`` token."""
    cleaned = token.strip()
    if not cleaned:
        return LicenseStatus(active=False, plan="free", reason="No license token provided.")
    if not cleaned.startswith(TOKEN_PREFIX):
        return LicenseStatus(active=False, plan="free", reason="Invalid license token prefix.")

    body = cleaned[len(TOKEN_PREFIX) :]
    parts = body.split(".")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return LicenseStatus(active=False, plan="free", reason="Malformed license token structure.")

    key_obj = public_key if isinstance(public_key, Ed25519PublicKey) else load_public_key(public_key)
    if key_obj is None:
        return LicenseStatus(
            active=False,
            plan="free",
            reason="License verification public key is not configured (set IEP_LICENSE_PUBLIC_KEY).",
        )

    try:
        payload_bytes = _b64url_decode(parts[0])
        sig_bytes = _b64url_decode(parts[1])
    except Exception:
        return LicenseStatus(active=False, plan="free", reason="Invalid base64url encoding in license token.")

    if len(sig_bytes) != 64:
        return LicenseStatus(active=False, plan="free", reason="Invalid Ed25519 signature length.")

    try:
        key_obj.verify(sig_bytes, payload_bytes)
    except InvalidSignature:
        return LicenseStatus(active=False, plan="free", reason="License signature verification failed.")

    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except Exception:
        return LicenseStatus(active=False, plan="free", reason="Invalid JSON payload in license token.")

    if not isinstance(payload, dict):
        return LicenseStatus(active=False, plan="free", reason="License payload must be a JSON object.")

    plan = payload.get("plan")
    if plan != "pro_lifetime":
        return LicenseStatus(active=False, plan="free", reason=f"Unsupported license plan: {plan!r}")

    exp = payload.get("exp")
    ts_now = int(time.time()) if now is None else now
    if isinstance(exp, (int, float)) and ts_now >= exp:
        return LicenseStatus(active=False, plan="free", reason="License token has expired.")

    email = payload.get("email") if isinstance(payload.get("email"), str) else None
    license_id = payload.get("lid") if isinstance(payload.get("lid"), str) else None
    iat = int(payload["iat"]) if isinstance(payload.get("iat"), (int, float)) else None
    return LicenseStatus(
        active=True,
        plan="pro_lifetime",
        email=email,
        license_id=license_id,
        issued_at=iat,
        source="inline",
    )


def current_license_status(
    *,
    token_override: str | None = None,
    public_key: str | Ed25519PublicKey | None = None,
) -> LicenseStatus:
    """Resolve active license from explicit override, env var, or local license file."""
    candidates: list[tuple[str, str]] = []
    if token_override and token_override.strip():
        candidates.append(("inline", token_override.strip()))
    env_token = os.environ.get("IEP_LICENSE_TOKEN", "").strip()
    if env_token:
        candidates.append(("env", env_token))
    path = license_file_path()
    if path.is_file():
        file_token = path.read_text(encoding="utf-8").strip()
        if file_token:
            candidates.append(("file", file_token))

    last_invalid: LicenseStatus | None = None
    for source, candidate in candidates:
        status = verify_license_token(candidate, public_key=public_key)
        if status.active:
            return LicenseStatus(
                active=True,
                plan=status.plan,
                email=status.email,
                license_id=status.license_id,
                issued_at=status.issued_at,
                source=source,
            )
        last_invalid = LicenseStatus(
            active=False,
            plan="free",
            reason=status.reason,
            source=source,
        )

    return last_invalid or LicenseStatus(active=False, plan="free", reason="Running in Free Trial mode.")


def save_license_token(token: str) -> Path:
    path = license_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(token.strip() + "\n", encoding="utf-8")
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, path)
    return path


def remove_license_token() -> bool:
    """Remove the locally persisted license token file if present."""
    path = license_file_path()
    if path.is_file():
        path.unlink()
        return True
    return False


def exchange_activation_code(
    code: str,
    *,
    endpoint: str | None = None,
    timeout: float = 15.0,
) -> str:
    """Exchange a short storefront activation code for an offline Ed25519 token."""
    cleaned = code.strip()
    if not cleaned:
        raise LicenseError("Activation code cannot be empty.")

    target = endpoint or f"{store_url()}/api/license/exchange"
    try:
        response = httpx.post(target, json={"code": cleaned}, timeout=timeout)
    except (httpx.HTTPError, ImportError, RuntimeError) as exc:
        raise LicenseError(f"Could not reach license server at {target}: {exc}") from exc

    if response.status_code != 200:
        detail = response.text.strip()[:240]
        try:
            payload = response.json()
            if isinstance(payload, dict) and payload.get("error"):
                detail = str(payload["error"])
        except Exception:
            pass
        raise LicenseError(f"License exchange failed ({response.status_code}): {detail}")

    data = response.json()
    token = data.get("token") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token.startswith(TOKEN_PREFIX):
        raise LicenseError("License server returned an invalid token payload.")
    return token


def activate_license(
    value: str,
    *,
    exchange_endpoint: str | None = None,
    public_key: str | Ed25519PublicKey | None = None,
    persist: bool = True,
) -> LicenseStatus:
    """Activate using either an offline ``iep_pro_...`` token or a short code."""
    cleaned = value.strip()
    if not cleaned:
        raise LicenseError("Provide a license token or activation code.")

    token = (
        cleaned
        if cleaned.startswith(TOKEN_PREFIX)
        else exchange_activation_code(cleaned, endpoint=exchange_endpoint)
    )
    status = verify_license_token(token, public_key=public_key)
    if not status.active:
        raise LicenseError(status.reason or "Invalid license token.")

    if persist:
        save_license_token(token)
    return LicenseStatus(
        active=True,
        plan=status.plan,
        email=status.email,
        license_id=status.license_id,
        issued_at=status.issued_at,
        source="file" if persist else "inline",
    )
