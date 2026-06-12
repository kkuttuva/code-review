"""Mechanical pre-judge dedup (design doc §3.4).

Cheaply collapses obvious duplicates before the judge so the LLM call sees a
smaller set: group findings by (file_path, category) with overlapping line
ranges, keep one representative per group (highest severity, then confidence).
This is the *mechanical* pass — semantic duplicates the judge merges later. Pure;
the raw findings are retained untouched in the DB for eval.
"""
from crp.models import Finding

_SEVERITY_RANK = {"critical": 3, "major": 2, "minor": 1}


def _rank(f: Finding) -> tuple[int, float]:
    return (_SEVERITY_RANK.get(f.severity, 0), f.confidence)


def _overlaps(a: Finding, b: Finding) -> bool:
    return a.line_start <= b.line_end and b.line_start <= a.line_end


def mechanical_dedup(findings: list[Finding]) -> list[Finding]:
    """Collapse same-file, same-category findings whose line ranges overlap
    (transitively) into one representative. Order-independent."""
    groups: list[list[Finding]] = []
    for f in findings:
        for g in groups:
            head = g[0]
            if (head.file_path == f.file_path and head.category == f.category
                    and any(_overlaps(f, m) for m in g)):
                g.append(f)
                break
        else:
            groups.append([f])
    return [max(g, key=_rank) for g in groups]
