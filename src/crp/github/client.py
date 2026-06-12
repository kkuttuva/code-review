"""GitHub client (design doc §3.2, §3.5, §7).

Read-only on repo contents; the ONLY write is posting a PR review. The client
mints a cached per-installation token (auth.py), fetches the MR unified diff,
posts one atomic review, and recovers a landed review by marker scan after an
ambiguous failure (markers.py). Diff content is NEVER logged (governance §7).
"""
import logging
import time
from dataclasses import dataclass, field

import httpx

from crp.config import settings
from crp.github import markers  # noqa: F401 (submodule, no __init__ cycle)
from crp.github.auth import FakeSigner, TokenSigner

log = logging.getLogger("crp.github")

# Refresh the installation token this many seconds before its stated expiry.
_REFRESH_SKEW = 60.0


@dataclass
class _CachedToken:
    value: str
    expires_at: float  # epoch seconds

    def fresh(self, now: float) -> bool:
        return self.value and now < self.expires_at - _REFRESH_SKEW


@dataclass
class ReviewComment:
    """One line-comment anchor. Anchor validity is the commentor's job (T10)."""
    path: str
    line: int
    body: str
    side: str = "RIGHT"

    def to_payload(self) -> dict:
        return {"path": self.path, "line": self.line, "side": self.side,
                "body": self.body}


@dataclass
class GitHubClient:
    """One installation's worth of GitHub access.

    `signer` defaults to FakeSigner so dev/tests need no crypto; production
    wiring passes Rs256AppSigner(settings.github_app_private_key_path).
    """
    app_id: str
    installation_id: str
    signer: TokenSigner = field(default_factory=FakeSigner)
    base_url: str | None = None
    _http: httpx.Client | None = None
    _token: _CachedToken | None = field(default=None, init=False)

    def __post_init__(self):
        self.base_url = (self.base_url or settings.github_api_base).rstrip("/")
        if self._http is None:
            self._http = httpx.Client(base_url=self.base_url, timeout=30.0)

    # ---- auth -----------------------------------------------------------
    def installation_token(self, *, now: float | None = None) -> str:
        """Cached installation token; mints/refreshes on demand (§3.2)."""
        now = time.time() if now is None else now
        if self._token and self._token.fresh(now):
            return self._token.value
        jwt = self.signer.app_jwt(self.app_id)
        resp = self._http.post(
            f"/app/installations/{self.installation_id}/access_tokens",
            headers={"Authorization": f"Bearer {jwt}",
                     "Accept": "application/vnd.github+json"},
        )
        resp.raise_for_status()
        data = resp.json()
        self._token = _CachedToken(value=data["token"],
                                   expires_at=now + _ttl_seconds(data, now))
        log.info("minted installation token inst=%s", self.installation_id)
        return self._token.value

    def _auth_headers(self, accept: str) -> dict:
        return {"Authorization": f"Bearer {self.installation_token()}",
                "Accept": accept}

    # ---- read-only diff -------------------------------------------------
    def fetch_diff(self, repo_id: str, number: int) -> str:
        """Raw unified diff for a PR (read-only). Never logged (§7)."""
        resp = self._http.get(
            f"/repos/{repo_id}/pulls/{number}",
            headers=self._auth_headers("application/vnd.github.v3.diff"),
        )
        resp.raise_for_status()
        log.info("fetched diff repo=%s pr=%s bytes=%d",
                 repo_id, number, len(resp.text))  # size only, never content
        return resp.text

    # ---- the one write: post a review -----------------------------------
    def post_review(self, repo_id: str, number: int, commit_id: str,
                    body: str, event: str = "COMMENT",
                    comments: list[ReviewComment] | None = None,
                    *, mr_id: str, sha: str, attempt: int) -> dict:
        """Post ONE atomic review with a hidden idempotency marker embedded in
        the body. GitHub rejects the whole review if any anchor is invalid —
        anchors are validated upstream (T10)."""
        marked = markers.embed_marker(body, mr_id, sha, attempt)
        payload = {
            "commit_id": commit_id,
            "body": marked,
            "event": event,
            "comments": [c.to_payload() for c in (comments or [])],
        }
        resp = self._http.post(
            f"/repos/{repo_id}/pulls/{number}/reviews",
            headers=self._auth_headers("application/vnd.github+json"),
            json=payload,
        )
        resp.raise_for_status()
        out = resp.json()
        log.info("posted review repo=%s pr=%s review_id=%s comments=%d",
                 repo_id, number, out.get("id"), len(payload["comments"]))
        return out

    def list_reviews(self, repo_id: str, number: int) -> list[dict]:
        resp = self._http.get(
            f"/repos/{repo_id}/pulls/{number}/reviews",
            headers=self._auth_headers("application/vnd.github+json"),
        )
        resp.raise_for_status()
        return resp.json()

    def find_review_by_marker(self, repo_id: str, number: int,
                              mr_id: str, sha: str) -> dict | None:
        """Marker-scan recovery (§3.5): after an ambiguous post failure, find
        the review we may have already landed for this (mr_id, sha)."""
        for review in self.list_reviews(repo_id, number):
            if markers.matches(review.get("body"), mr_id, sha):
                return review
        return None

    # ---- sticky summary: a single PR-level (issue) comment, edited in place --
    def create_issue_comment(self, repo_id: str, number: int,
                             body: str) -> dict:
        """Create the sticky summary comment (§3.7). PR-scoped write."""
        resp = self._http.post(
            f"/repos/{repo_id}/issues/{number}/comments",
            headers=self._auth_headers("application/vnd.github+json"),
            json={"body": body},
        )
        resp.raise_for_status()
        return resp.json()

    def update_issue_comment(self, repo_id: str, comment_id: str,
                             body: str) -> dict:
        """Edit the sticky summary in place (one comment per MR, §3.7)."""
        resp = self._http.patch(
            f"/repos/{repo_id}/issues/comments/{comment_id}",
            headers=self._auth_headers("application/vnd.github+json"),
            json={"body": body},
        )
        resp.raise_for_status()
        return resp.json()

    def close(self):
        if self._http is not None:
            self._http.close()


def _ttl_seconds(data: dict, now: float) -> float:
    """Token lifetime from GitHub's `expires_at` (ISO 8601), else a 1h floor."""
    expires_at = data.get("expires_at")
    if not expires_at:
        return 3600.0
    from datetime import datetime
    try:
        exp = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        return max(0.0, exp.timestamp() - now)
    except ValueError:
        return 3600.0
