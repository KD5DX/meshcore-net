"""The station's own key, and signing requests to the club's website (contract v1).

The key is an Ed25519 key pair (RFC 8032) made by ``meshcorenet setup`` on the station's
computer. The private half never leaves it. It is separate from the node's mesh identity,
so a station can still tell the website "radio down" while its node is unplugged.

A signed request carries three headers: the key's fingerprint, the station's clock (epoch
ms) and the signature of five lines: ``MeshCoreNet-v1``, the method, the path and query,
that time, and the SHA-256 of the exact body bytes. Ed25519 is deterministic, so the
contract's test vectors (docs/contract/fixtures/signing.json) pin this byte for byte.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from Crypto.PublicKey import ECC
from Crypto.Signature import eddsa

PREFIX = "MeshCoreNet-v1"
KEY_HEADER = "X-MeshCoreNet-Key"
TIME_HEADER = "X-MeshCoreNet-Time"
SIGNATURE_HEADER = "X-MeshCoreNet-Signature"


class KeyFileError(ValueError):
    """The key file is missing, unreadable, or not an Ed25519 private key."""


def body_sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def signing_string(method: str, path: str, time_ms: str, body: bytes) -> str:
    return "\n".join([PREFIX, method.upper(), path, time_ms, body_sha256(body)])


def fingerprint(public_key_hex: str) -> str:
    """The first 16 hex characters of the SHA-256 of the 32 raw public-key bytes."""
    return hashlib.sha256(bytes.fromhex(public_key_hex)).hexdigest()[:16]


class StationKey:
    def __init__(self, key: ECC.EccKey):
        if key.curve != "Ed25519" or not key.has_private():
            raise KeyFileError("not an Ed25519 private key")
        self._key = key
        self.public_key = key.public_key().export_key(format="raw").hex()
        self.fingerprint = fingerprint(self.public_key)

    @classmethod
    def generate(cls) -> StationKey:
        return cls(ECC.generate(curve="Ed25519"))

    @classmethod
    def from_seed(cls, seed_hex: str) -> StationKey:
        return cls(ECC.construct(curve="Ed25519", seed=bytes.fromhex(seed_hex)))

    @classmethod
    def load(cls, path: str | Path) -> StationKey:
        try:
            return cls(ECC.import_key(Path(path).read_text(encoding="ascii")))
        except FileNotFoundError:
            raise KeyFileError(f"no station key at {path}: run `meshcorenet setup`") from None
        except (OSError, ValueError, IndexError, TypeError) as e:
            raise KeyFileError(f"{path} is not a station key ({e})") from None

    def save(self, path: str | Path) -> None:
        """Write the private key, readable by its owner only. Never overwrites: a station's
        key is its registration, and replacing it means registering again."""
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="ascii") as f:
            f.write(self._key.export_key(format="PEM") + "\n")

    def sign(self, message: bytes) -> str:
        return eddsa.new(self._key, "rfc8032").sign(message).hex()

    def headers(self, method: str, path: str, body: bytes, now_ms: int) -> dict[str, str]:
        time_ms = str(int(now_ms))
        return {
            KEY_HEADER: self.fingerprint,
            TIME_HEADER: time_ms,
            SIGNATURE_HEADER: self.sign(signing_string(method, path, time_ms, body).encode("utf-8")),
        }
