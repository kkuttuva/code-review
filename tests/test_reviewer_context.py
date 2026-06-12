from crp.models import Finding
from crp.services.reviewer.context import build_context, filter_to_hunks

DIFF = """diff --git a/src/app.py b/src/app.py
--- a/src/app.py
+++ b/src/app.py
@@ -1,3 +1,4 @@
 import os
+import sys
 def main():
     pass
"""


def _finding(line, side="RIGHT", path="src/app.py"):
    return Finding(category="bug", severity="major", description="d",
                   file_path=path, line_start=line, line_end=line,
                   diff_side=side, issue_class="x", snippet="import sys")


def test_context_exposes_tree_and_languages():
    ctx = build_context(DIFF, "org/repo")
    assert ctx.file_tree == ["src/app.py"]
    assert ctx.languages == {"python"}
    assert ctx.to_payload()["files"][0]["lines"] == [1, 2, 3, 4]


def test_filter_keeps_in_hunk_drops_offhunk_and_left():
    ctx = build_context(DIFF, "org/repo")
    findings = [
        _finding(2),                       # in hunk -> kept
        _finding(99),                      # off hunk -> dropped
        _finding(2, side="LEFT"),          # LEFT side -> dropped
        _finding(2, path="other.py"),      # wrong file -> dropped
    ]
    kept = filter_to_hunks(findings, ctx)
    assert len(kept) == 1 and kept[0].line_start == 2 and kept[0].diff_side == "RIGHT"
