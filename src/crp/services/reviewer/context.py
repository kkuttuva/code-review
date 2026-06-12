"""Shared review context, built once per MR (design doc §3.4 steps 2 & 4).

One parse of the diff feeds every subagent: file tree, languages, and the
anchorable RIGHT-side line set used to drop findings that don't land in a
changed hunk. `to_payload()` is the JSON handed to the gateway — it carries the
diff, so callers must never log it (governance §7).
"""
from dataclasses import dataclass

from crp.diffparse import FileDiff, anchor_ok, parse_diff
from crp.models import Finding


@dataclass
class ReviewContext:
    repo_id: str
    raw_diff: str
    files: list[FileDiff]
    mr_id: str = "-"
    commit_hash: str = "-"

    @property
    def file_tree(self) -> list[str]:
        return [f.path for f in self.files]

    @property
    def languages(self) -> set[str]:
        return {f.language for f in self.files}

    def to_payload(self) -> dict:
        """JSON-safe context for the gateway (untrusted downstream; never log).
        mr_id/commit_hash are carried for cross-process trace logging only."""
        return {
            "repo_id": self.repo_id,
            "mr_id": self.mr_id,
            "commit_hash": self.commit_hash,
            "diff": self.raw_diff,
            "files": [{"path": f.path, "language": f.language,
                       "lines": sorted(f.right_lines)} for f in self.files],
        }


def build_context(diff_text: str, repo_id: str, mr_id: str = "-",
                  commit_hash: str = "-") -> ReviewContext:
    return ReviewContext(repo_id=repo_id, raw_diff=diff_text,
                         files=parse_diff(diff_text), mr_id=mr_id,
                         commit_hash=commit_hash)


def filter_to_hunks(findings: list[Finding], ctx: ReviewContext) -> list[Finding]:
    """Keep only findings anchored to a changed hunk line (design step 4)."""
    return [f for f in findings
            if anchor_ok(ctx.files, f.file_path, f.line_start, f.diff_side)]
