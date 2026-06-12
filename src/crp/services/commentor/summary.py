"""Sticky summary builder (design doc §3.7).

One summary comment per MR, edited in place each re-review: per-category tables in
the required [criticality, description, suggested fix] format, new/carried/resolved
counts since the last push, the reviewed SHA, and coverage status (so a clean-
looking review that never ran the security skill is never silently presented as
complete — §5). Pure Markdown; no I/O.
"""
_SEVERITY_ORDER = {"critical": 0, "major": 1, "minor": 2}


def _cell(text: str | None) -> str:
    return (text or "—").replace("|", "\\|").replace("\n", " ").strip() or "—"


def build_summary(repo_id: str, sha: str, findings: list[dict],
                  counts: dict, coverage: dict | None) -> str:
    out = [f"## CRP review — `{sha[:8]}`", ""]

    gaps = sorted(k for k, v in (coverage or {}).items() if not v)
    if gaps:
        out.append(f"> ⚠️ Coverage gap: {', '.join(gaps)} checks did not "
                   f"complete for this revision; absence of findings there does "
                   f"not mean absence of issues.")
        out.append("")

    out.append(f"**New:** {counts.get('new', 0)} · "
               f"**Carried forward:** {counts.get('carried_forward', 0)} · "
               f"**Resolved since last push:** {counts.get('resolved', 0)}")
    out.append("")

    by_cat: dict[str, list[dict]] = {}
    for f in findings:
        by_cat.setdefault(f["category"], []).append(f)

    if not by_cat:
        out.append("_No findings in this revision._")
    for cat in sorted(by_cat):
        out.append(f"### {cat}")
        out.append("| Criticality | Description | Suggested fix |")
        out.append("|---|---|---|")
        rows = sorted(by_cat[cat],
                      key=lambda f: _SEVERITY_ORDER.get(f["severity"], 9))
        for f in rows:
            out.append(f"| {f['severity']} | {_cell(f['description'])} | "
                       f"{_cell(f.get('suggested_fix'))} |")
        out.append("")

    return "\n".join(out).rstrip() + "\n"
