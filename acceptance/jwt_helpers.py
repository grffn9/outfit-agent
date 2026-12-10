"""Local RSA key pairs, Cloudflare Access JWKS bundles and JWT signing helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_int(value: int) -> str:
    length = max(1, (value.bit_length() + 7) // 8)
    return _b64u(value.to_bytes(length, "big"))


def _json_b64u(obj: dict) -> str:
    raw = json.dumps(obj, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return _b64u(raw)


@dataclass
class RSAKeyPair:
    kid: str
    private_key: rsa.RSAPrivateKey
    cert_pem: str

    @classmethod
    def generate(cls, kid: str = "key-1") -> RSAKeyPair:
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"cf-access-{kid}")])
        now = datetime.now(UTC)
        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(private_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(hours=1))
            .not_valid_after(now + timedelta(days=30))
            .sign(private_key, hashes.SHA256())
        )
        cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
        return cls(kid=kid, private_key=private_key, cert_pem=cert_pem)

    def jwk(self) -> dict:
        numbers = self.private_key.public_key().public_numbers()
        return {
            "kty": "RSA",
            "kid": self.kid,
            "use": "sig",
            "alg": "RS256",
            "n": _b64u_int(numbers.n),
            "e": _b64u_int(numbers.e),
        }

    def public_pem_bytes(self) -> bytes:
        return self.private_key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )


def jwks_bundle(*keys: RSAKeyPair) -> dict:
    """Cloudflare Access `/cdn-cgi/access/certs` payload with both JWK `keys` and PEM certs."""
    public_certs = [{"kid": k.kid, "cert": k.cert_pem} for k in keys]
    return {
        "keys": [k.jwk() for k in keys],
        "public_cert": public_certs[0] if public_certs else {},
        "public_certs": public_certs,
    }


def sign_rs256(key: RSAKeyPair, payload: dict, kid: str | None = None) -> str:
    header = {"alg": "RS256", "typ": "JWT", "kid": key.kid if kid is None else kid}
    signing_input = f"{_json_b64u(header)}.{_json_b64u(payload)}".encode("ascii")
    sig = key.private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input.decode('ascii')}.{_b64u(sig)}"


def sign_hs256(secret: bytes, payload: dict, kid: str = "key-1") -> str:
    header = {"alg": "HS256", "typ": "JWT", "kid": kid}
    signing_input = f"{_json_b64u(header)}.{_json_b64u(payload)}".encode("ascii")
    sig = hmac.new(secret, signing_input, hashlib.sha256).digest()
    return f"{signing_input.decode('ascii')}.{_b64u(sig)}"


def sign_none(payload: dict, kid: str = "key-1") -> str:
    header = {"alg": "none", "typ": "JWT", "kid": kid}
    return f"{_json_b64u(header)}.{_json_b64u(payload)}."


def tamper_signature(token: str) -> str:
    head, payload, sig = token.split(".")
    flipped = ("A" if sig[:1] != "A" else "B") + sig[1:]
    return f"{head}.{payload}.{flipped}"


def user_claims(
    email: str,
    *,
    issuer: str = "https://testteam.cloudflareaccess.com",
    aud: str | list[str] = "test-access-aud-12345",
    sub: str | None = None,
    now: float | None = None,
    iat_offset: int = -5,
    nbf_offset: int | None = -5,
    exp_offset: int = 600,
) -> dict:
    base = int(time.time() if now is None else now)
    claims: dict = {
        "aud": [aud] if isinstance(aud, str) else list(aud),
        "email": email,
        "iss": issuer,
        "sub": sub or f"sub-{hashlib.sha256(email.lower().encode()).hexdigest()[:16]}",
        "iat": base + iat_offset,
        "exp": base + exp_offset,
        "type": "app",
    }
    if nbf_offset is not None:
        claims["nbf"] = base + nbf_offset
    return claims


def service_claims(
    common_name: str,
    *,
    issuer: str = "https://testteam.cloudflareaccess.com",
    aud: str | list[str] = "test-access-aud-12345",
    now: float | None = None,
    exp_offset: int = 600,
) -> dict:
    base = int(time.time() if now is None else now)
    return {
        "aud": [aud] if isinstance(aud, str) else list(aud),
        "common_name": common_name,
        "iss": issuer,
        "sub": "",
        "iat": base - 5,
        "nbf": base - 5,
        "exp": base + exp_offset,
        "type": "app",
    }
