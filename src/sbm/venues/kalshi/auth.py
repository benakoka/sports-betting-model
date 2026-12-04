"""Kalshi request signing.

Kalshi signs `timestamp_ms + METHOD + path` (path without query string).
REST paths start with /trade-api/v2; the websocket handshake signs
GET /trade-api/ws/v2. Both RSA (PSS, SHA-256) and Ed25519 keys work.
"""

from __future__ import annotations

import base64
import time
from pathlib import Path

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa


class KalshiSigner:
    def __init__(self, key_id: str, private_key_pem: bytes):
        self.key_id = key_id
        key = serialization.load_pem_private_key(private_key_pem, password=None)
        if not isinstance(key, (rsa.RSAPrivateKey, ed25519.Ed25519PrivateKey)):
            raise ValueError("Kalshi private key must be RSA or Ed25519")
        self._key = key

    @classmethod
    def from_settings(cls, key_id: str, key_path: Path | None, key_pem: str | None) -> "KalshiSigner":
        if key_pem:
            pem = key_pem.replace("\\n", "\n").encode()
        elif key_path:
            pem = Path(key_path).read_bytes()
        else:
            raise ValueError("Set KALSHI_PRIVATE_KEY_PATH or KALSHI_PRIVATE_KEY")
        return cls(key_id, pem)

    def sign(self, message: bytes) -> str:
        if isinstance(self._key, rsa.RSAPrivateKey):
            sig = self._key.sign(
                message,
                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                hashes.SHA256(),
            )
        else:
            sig = self._key.sign(message)
        return base64.b64encode(sig).decode()

    def headers(self, method: str, path: str) -> dict[str, str]:
        ts = str(int(time.time() * 1000))
        path = path.split("?", 1)[0]
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": self.sign(f"{ts}{method.upper()}{path}".encode()),
        }
