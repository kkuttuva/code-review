"""Hidden review markers for posting idempotency (design doc §3.5, §5 inv. 4).

GitHub has no idempotency keys. Every review body carries an HTML comment
`<!-- crs:mr=<id>:sha=<sha>:attempt=<n> -->` — invisible in rendered Markdown.
On retry after an ambiguous failure, list the PR's reviews and scan bodies for
the marker to recover a review that may have actually landed (find_review_by_marker
in client.py). The marker also makes our own reviews self-identifying.
"""
import re

# attempt is intentionally NOT part of identity: a retried post of the same
# (mr, sha) must be recognised even if the attempt counter advanced.
_PREFIX = "<!-- crs:mr="
_RE = re.compile(r"<!--\s*crs:mr=(?P<mr>.+?):sha=(?P<sha>[^:]+?):attempt=(?P<n>\d+)\s*-->")


def build_marker(mr_id: str, sha: str, attempt: int) -> str:
    """The exact HTML-comment string embedded in a review body."""
    return f"<!-- crs:mr={mr_id}:sha={sha}:attempt={attempt} -->"


def embed_marker(body: str, mr_id: str, sha: str, attempt: int) -> str:
    """Prefix a marker onto a review body (newline-separated, stays hidden)."""
    return f"{build_marker(mr_id, sha, attempt)}\n{body}"


def find_marker(body: str | None) -> tuple[str, str] | None:
    """Return (mr_id, sha) of the first marker in `body`, ignoring attempt;
    None if absent. Identity is (mr, sha) — see module note."""
    if not body or _PREFIX not in body:
        return None
    m = _RE.search(body)
    return (m.group("mr"), m.group("sha")) if m else None


def matches(body: str | None, mr_id: str, sha: str) -> bool:
    """True if `body` carries our marker for this (mr_id, sha)."""
    found = find_marker(body)
    return found == (mr_id, sha)
