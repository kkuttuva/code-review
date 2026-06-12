"""Local mock GitHub for dev (design doc §3.2/§3.5 surfaces only).

Serves the subset the GitHub client uses: installation access-token issuance,
PR unified-diff fetch, create review, list reviews. Reviews are kept in an
in-memory store per (repo, number) so marker-scan idempotency can be exercised
end-to-end. JWT signatures are NOT verified — dev convenience only.

Run with the `run-mock-github` make target (uvicorn on :8090). Never use in
production: no auth, no persistence.
"""
import itertools
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Response
from pydantic import BaseModel

app = FastAPI(title="CRP Mock GitHub")

# In-memory state: reviews keyed by (repo_id, number); monotonic review ids.
_reviews: dict[tuple[str, int], list[dict]] = {}
_review_ids = itertools.count(1)
# Issue (PR-level) comments by id — the sticky summary lives here.
_issue_comments: dict[str, dict] = {}
_comment_ids = itertools.count(1)

_CANNED_DIFF = """\
diff --git a/app/main.py b/app/main.py
index 1111111..2222222 100644
--- a/app/main.py
+++ b/app/main.py
@@ -1,3 +1,5 @@
 def handler(req):
-    return req.user
+    user = req.user
+    token = req.headers.get("X-Token")  # canned mock diff line
+    return {"user": user, "token": token}
"""


class ReviewIn(BaseModel):
    commit_id: str
    body: str
    event: str = "COMMENT"
    comments: list[dict] = []


class CommentIn(BaseModel):
    body: str


@app.post("/app/installations/{installation_id}/access_tokens")
def issue_token(installation_id: str):
    """Mint a short-lived installation token (signature unverified in dev)."""
    expires = datetime.now(timezone.utc) + timedelta(hours=1)
    return {
        "token": f"ghs_mock_{installation_id}",
        "expires_at": expires.isoformat().replace("+00:00", "Z"),
        "permissions": {"contents": "read", "pull_requests": "write"},
    }


@app.get("/repos/{owner}/{repo}/pulls/{number}")
def get_pull(owner: str, repo: str, number: int, accept: str = ""):
    """PR endpoint. Returns the canned unified diff for the diff media type;
    the client always sends Accept: application/vnd.github.v3.diff."""
    return Response(content=_CANNED_DIFF, media_type="text/plain")


@app.post("/repos/{owner}/{repo}/pulls/{number}/reviews", status_code=200)
def create_review(owner: str, repo: str, number: int, review: ReviewIn):
    key = (f"{owner}/{repo}", number)
    record = {
        "id": next(_review_ids),
        "commit_id": review.commit_id,
        "body": review.body,          # marker lives here for scan recovery
        "state": "COMMENTED",
        "comments_count": len(review.comments),
    }
    _reviews.setdefault(key, []).append(record)
    return record


@app.get("/repos/{owner}/{repo}/pulls/{number}/reviews")
def list_reviews(owner: str, repo: str, number: int):
    return _reviews.get((f"{owner}/{repo}", number), [])


@app.post("/repos/{owner}/{repo}/issues/{number}/comments", status_code=201)
def create_issue_comment(owner: str, repo: str, number: int, body: CommentIn):
    cid = str(next(_comment_ids))
    record = {"id": cid, "body": body.body, "issue": number}
    _issue_comments[cid] = record
    return record


@app.patch("/repos/{owner}/{repo}/issues/comments/{comment_id}")
def update_issue_comment(owner: str, repo: str, comment_id: str,
                         body: CommentIn):
    record = _issue_comments.get(comment_id, {"id": comment_id})
    record["body"] = body.body
    _issue_comments[comment_id] = record
    return record


@app.post("/__reset")
def reset():
    """Test hook: clear in-memory state."""
    _reviews.clear()
    _issue_comments.clear()
    return {"ok": True}


@app.get("/healthz")
def healthz():
    return Response(status_code=204)
