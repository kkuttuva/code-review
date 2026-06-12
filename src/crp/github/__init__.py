"""GitHub integration: App auth, read-only diff fetch, Reviews API post,
marker-scan idempotency (design doc §3.2, §3.5, §7)."""
from crp.github.client import GitHubClient, ReviewComment

__all__ = ["GitHubClient", "ReviewComment"]
