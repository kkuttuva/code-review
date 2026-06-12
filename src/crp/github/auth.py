"""GitHub App authentication (design doc §3.2, §7).

The platform is a GitHub App, not a PAT: we sign a short-lived JWT with the
App private key, exchange it at POST /app/installations/{id}/access_tokens for
a per-installation token (scoped `contents:read` + `pull_requests:write`,
~1h TTL), and cache that token until shortly before expiry.

The RS256 signer is pluggable so neither tests nor the dev mock pull in a
crypto dependency: `TokenSigner` is the abstraction, `Rs256AppSigner` is the
production signer (lazy-imports its crypto lib only when first used), and
`FakeSigner` emits an unsigned dev token. The App private key is a secret read
from a path in config in Drop 1 (governance §7); never inline it.
"""
import base64
import json
import time
from typing import Protocol


class TokenSigner(Protocol):
    """Produces the App-level JWT presented when minting installation tokens."""

    def app_jwt(self, app_id: str) -> str: ...


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _claims(app_id: str, now: int) -> dict:
    # iat backdated 60s for clock skew, 10-min expiry (GitHub max).
    return {"iat": now - 60, "exp": now + 600, "iss": app_id}


class FakeSigner:
    """Dev/test signer: a JWT with `alg=none` and no signature. The mock
    server does not verify signatures, so this is sufficient locally."""

    def app_jwt(self, app_id: str) -> str:
        now = int(time.time())
        header = _b64url(json.dumps({"alg": "none", "typ": "JWT"}).encode())
        payload = _b64url(json.dumps(_claims(app_id, now)).encode())
        return f"{header}.{payload}."


class Rs256AppSigner:
    """Production signer. Lazily imports PyJWT (or `cryptography`) the first
    time a token is minted, so importing this module never requires crypto."""

    def __init__(self, private_key_path: str):
        self._key_path = private_key_path
        self._key: str | None = None

    def _load_key(self) -> str:
        if self._key is None:
            with open(self._key_path, "r", encoding="utf-8") as fh:
                self._key = fh.read()
        return self._key

    def app_jwt(self, app_id: str) -> str:
        import jwt  # lazy: PyJWT, only needed in production signing path
        now = int(time.time())
        return jwt.encode(_claims(app_id, now), self._load_key(),
                          algorithm="RS256")
