"""Unified-diff parser (design doc §3.4 steps 2 & 4).

Parses a unified diff into per-file hunks so the reviewer can build shared
context once and enforce that every finding anchors to a line inside a changed
hunk — the rule that removes a large class of false positives. The anchorable
set is the RIGHT-side line numbers present in the diff (added + context lines);
LEFT-only ('-') lines have no RIGHT anchor. Pure: no I/O, no DB, no logging of
diff content (governance §7 — callers must keep it that way).
"""
import re
from dataclasses import dataclass, field

_DIFF_GIT = re.compile(r"^diff --git a/(.+) b/(.+)$")
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

_EXT_LANG = {
    "py": "python", "js": "javascript", "jsx": "javascript", "ts": "typescript",
    "tsx": "typescript", "go": "go", "rs": "rust", "java": "java", "rb": "ruby",
    "c": "c", "h": "c", "cc": "cpp", "cpp": "cpp", "hpp": "cpp", "cs": "csharp",
    "php": "php", "kt": "kotlin", "swift": "swift", "scala": "scala",
    "sh": "shell", "sql": "sql", "yaml": "yaml", "yml": "yaml", "json": "json",
    "md": "markdown", "html": "html", "css": "css",
}


def detect_language(path: str) -> str:
    ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
    return _EXT_LANG.get(ext, "text")


@dataclass
class Hunk:
    new_start: int
    new_lines: int
    right_lines: set[int] = field(default_factory=set)  # RIGHT-side anchorable


@dataclass
class FileDiff:
    path: str                      # new path; old path when the file is deleted
    language: str
    is_new: bool = False
    is_deleted: bool = False
    hunks: list[Hunk] = field(default_factory=list)

    @property
    def right_lines(self) -> set[int]:
        out: set[int] = set()
        for h in self.hunks:
            out |= h.right_lines
        return out


def _strip_ab(path: str) -> str:
    return path[2:] if path[:2] in ("a/", "b/") else path


def parse_diff(diff_text: str) -> list[FileDiff]:
    """Parse a (git or plain) unified diff. Tolerant of headers it doesn't
    model (index/mode/rename lines) — they're simply skipped."""
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    hunk: Hunk | None = None
    new_lineno = 0

    for line in diff_text.splitlines():
        m = _DIFF_GIT.match(line)
        if m:
            path = m.group(2)
            cur = FileDiff(path=path, language=detect_language(path))
            files.append(cur)
            hunk = None
            continue
        if line.startswith("--- "):
            if cur is not None and line[4:].strip() == "/dev/null":
                cur.is_new = True
            hunk = None
            continue
        if line.startswith("+++ "):
            p = line[4:].strip()
            if cur is None:                       # plain diff, no `diff --git`
                deleted = p == "/dev/null"
                np = _strip_ab(p)
                cur = FileDiff(path=np, language=detect_language(np),
                               is_deleted=deleted)
                files.append(cur)
            elif p == "/dev/null":
                cur.is_deleted = True
            else:
                np = _strip_ab(p)
                cur.path = np
                cur.language = detect_language(np)
            hunk = None
            continue
        hm = _HUNK.match(line)
        if hm and cur is not None:
            new_start = int(hm.group(1))
            hunk = Hunk(new_start=new_start, new_lines=int(hm.group(2) or 1))
            cur.hunks.append(hunk)
            new_lineno = new_start
            continue
        if hunk is None or cur is None:
            continue
        tag = line[:1]
        if tag in ("+", " "):
            hunk.right_lines.add(new_lineno)
            new_lineno += 1
        # '-' advances only the LEFT side; '\' (no-newline marker) is ignored.

    return files


def changed_paths(files: list[FileDiff]) -> list[str]:
    return [f.path for f in files]


def anchor_ok(files: list[FileDiff], path: str, line: int,
              side: str = "RIGHT") -> bool:
    """True iff (path, line) lands on a RIGHT-side line inside a changed hunk.
    LEFT-side anchors are never postable as new-version comments, so they fail."""
    if side != "RIGHT":
        return False
    return any(f.path == path and line in f.right_lines for f in files)
