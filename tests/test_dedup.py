from crp.dedup import mechanical_dedup
from crp.models import Finding


def _f(file="a.py", cat="bug", sev="minor", ls=10, le=10, conf=0.5, issue="x"):
    return Finding(category=cat, severity=sev, description="d", file_path=file,
                   line_start=ls, line_end=le, issue_class=issue, snippet="s",
                   confidence=conf)


def test_empty():
    assert mechanical_dedup([]) == []


def test_overlapping_same_file_category_collapse_to_highest_severity():
    findings = [_f(ls=10, le=12, sev="minor"),
                _f(ls=11, le=11, sev="critical"),   # overlaps -> wins (severity)
                _f(ls=12, le=14, sev="major")]      # overlaps the first
    out = mechanical_dedup(findings)
    assert len(out) == 1 and out[0].severity == "critical"


def test_tie_severity_breaks_on_confidence():
    out = mechanical_dedup([_f(sev="major", conf=0.4), _f(sev="major", conf=0.9)])
    assert len(out) == 1 and out[0].confidence == 0.9


def test_non_overlapping_stay_separate():
    out = mechanical_dedup([_f(ls=1, le=2), _f(ls=50, le=51)])
    assert len(out) == 2


def test_different_category_or_file_not_merged():
    out = mechanical_dedup([
        _f(file="a.py", cat="bug", ls=10, le=10),
        _f(file="a.py", cat="security", ls=10, le=10),   # diff category
        _f(file="b.py", cat="bug", ls=10, le=10)])       # diff file
    assert len(out) == 3
