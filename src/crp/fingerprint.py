"""Finding identity (design doc §6).

fingerprint = hash(repo_id, file_path, category, issue_class, normalized_snippet)

The snippet comes from the diff hunk, whitespace-normalized — never absolute
line numbers, which shift on every push. Same fingerprint across commits =>
same logical issue. Known limitation (accepted for v1): renaming the enclosing
code while the bug survives changes the fingerprint and yields a fresh comment.
"""
import hashlib
import re

_WS = re.compile(r"\s+")


def normalize_snippet(snippet: str) -> str:
    return _WS.sub(" ", snippet).strip().lower()


def fingerprint(repo_id: str, file_path: str, category: str,
                issue_class: str, snippet: str) -> str:
    material = "\x1f".join(
        [repo_id, file_path, category, issue_class.strip().lower(),
         normalize_snippet(snippet)]
    )
    return hashlib.sha256(material.encode()).hexdigest()[:32]
