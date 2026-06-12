from crp.diffparse import parse_diff
from crp.services.commentor.reconcile import plan_line_comments, reconcile

DIFF = """diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,2 +1,3 @@
 x = 1
+y = 2
 z = 3
"""
FILES = parse_diff(DIFF)            # a.py right_lines = {1, 2, 3}


def _f(fp, sev="major", file="a.py", line=2, cat="bug"):
    return {"fingerprint": fp, "severity": sev, "file_path": file,
            "line_start": line, "line_end": line, "category": cat,
            "diff_side": "RIGHT", "description": "d", "suggested_fix": None}


def test_new_vs_carried_forward_by_fingerprint():
    rec = reconcile([_f("a"), _f("b")], [_f("a")], FILES)
    assert rec.lifecycle["a"] == "carried_forward"
    assert rec.lifecycle["b"] == "posted"
    assert rec.counts == {"new": 1, "carried_forward": 1, "resolved": 0}


def test_previous_only_in_changed_hunk_is_resolved():
    rec = reconcile([], [_f("a", line=2)], FILES)   # line 2 is in the hunk
    assert [f["fingerprint"] for f in rec.resolved] == ["a"]
    assert rec.counts["resolved"] == 1


def test_previous_only_untouched_is_not_resolved():
    rec = reconcile([], [_f("a", line=99)], FILES)  # not in any changed hunk
    assert rec.resolved == [] and rec.counts["resolved"] == 0


def test_plan_caps_severity_and_demotes_minor_and_unanchored():
    posted = [_f("c1", "critical", line=2), _f("m1", "major", line=1),
              _f("min", "minor", line=3), _f("un", "critical", line=99)]
    to_post, demoted = plan_line_comments(posted, FILES, cap=1)
    assert [f["fingerprint"] for f in to_post] == ["c1"]      # cap + severity
    assert {"m1", "min", "un"} == {f["fingerprint"] for f in demoted}
