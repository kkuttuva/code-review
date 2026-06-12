"""Cross-version reconciliation + comment planning (design doc §6, §3.7).

Findings are keyed by fingerprint (never line number). Comparing the current
version's consolidated findings against the previous version's decides what to
post, what to carry forward, and what to resolve. The auto-resolve gate is
deliberately conservative — resolving a real bug on a lucky agent re-roll is the
worst failure mode — so a previous-only finding is resolved only when its flagged
code lies inside a hunk that changed in the current diff; otherwise it is carried
forward silently. Pure: reconciliation is computed from the DB + current diff,
never from remote thread state.
"""
from dataclasses import dataclass

from crp.diffparse import FileDiff, anchor_ok

_SEVERITY_RANK = {"critical": 2, "major": 1, "minor": 0}


@dataclass
class Reconciliation:
    lifecycle: dict[str, str]   # current fingerprint -> posted | carried_forward
    resolved: list[dict]        # previous-only findings to auto-resolve
    counts: dict[str, int]      # new, carried_forward, resolved


def reconcile(current: list[dict], previous: list[dict],
              files: list[FileDiff]) -> Reconciliation:
    prev_fps = {f["fingerprint"] for f in previous}
    cur_fps = {f["fingerprint"] for f in current}

    lifecycle: dict[str, str] = {}
    new = carried = 0
    for f in current:
        if f["fingerprint"] in prev_fps:
            lifecycle[f["fingerprint"]] = "carried_forward"
            carried += 1
        else:
            lifecycle[f["fingerprint"]] = "posted"
            new += 1

    resolved = [
        f for f in previous
        if f["fingerprint"] not in cur_fps                 # gone in v2, AND
        and anchor_ok(files, f["file_path"], f["line_start"],
                      f.get("diff_side", "RIGHT"))          # its code changed
    ]

    return Reconciliation(
        lifecycle=lifecycle,
        resolved=resolved,
        counts={"new": new, "carried_forward": carried, "resolved": len(resolved)},
    )


def plan_line_comments(posted: list[dict], files: list[FileDiff],
                       cap: int) -> tuple[list[dict], list[dict]]:
    """Choose which NEW findings get inline line comments. Only criticals/majors
    that anchor to a changed line, capped at `cap` (highest severity first);
    minors and unanchorable findings are demoted to the summary table (§3.7
    volume control + anchor validation). Returns (to_post, demoted)."""
    eligible, demoted = [], []
    for f in posted:
        if (f["severity"] in ("critical", "major")
                and anchor_ok(files, f["file_path"], f["line_start"],
                              f.get("diff_side", "RIGHT"))):
            eligible.append(f)
        else:
            demoted.append(f)              # minor or unanchorable -> summary only
    eligible.sort(key=lambda f: _SEVERITY_RANK.get(f["severity"], 0), reverse=True)
    return eligible[:cap], demoted + eligible[cap:]
