from crp.diffparse import anchor_ok, detect_language, parse_diff

DIFF = """diff --git a/src/app.py b/src/app.py
index 1111111..2222222 100644
--- a/src/app.py
+++ b/src/app.py
@@ -1,3 +1,4 @@
 import os
+import sys
 def main():
     pass
@@ -10,2 +11,3 @@ def helper():
     x = 1
+    y = 2
     return x
diff --git a/README.md b/README.md
new file mode 100644
--- /dev/null
+++ b/README.md
@@ -0,0 +1,2 @@
+# Title
+body
diff --git a/old.txt b/old.txt
deleted file mode 100644
--- a/old.txt
+++ /dev/null
@@ -1,2 +0,0 @@
-gone one
-gone two
"""


def test_parses_each_file():
    files = parse_diff(DIFF)
    assert [f.path for f in files] == ["src/app.py", "README.md", "old.txt"]


def test_right_lines_track_added_and_context_not_removed():
    app = parse_diff(DIFF)[0]
    # hunk1: lines 1-4 ; hunk2: lines 11-13 ; '-' lines never appear on RIGHT
    assert app.right_lines == {1, 2, 3, 4, 11, 12, 13}
    assert len(app.hunks) == 2 and app.hunks[0].new_start == 1


def test_new_and_deleted_file_flags():
    files = parse_diff(DIFF)
    readme, old = files[1], files[2]
    assert readme.is_new and readme.right_lines == {1, 2}
    assert old.is_deleted and old.right_lines == set()  # nothing to anchor to


def test_language_detection():
    assert detect_language("src/app.py") == "python"
    assert detect_language("README.md") == "markdown"
    assert detect_language("Makefile") == "text"


def test_anchor_ok_right_side_only():
    files = parse_diff(DIFF)
    assert anchor_ok(files, "src/app.py", 2)            # added line
    assert anchor_ok(files, "src/app.py", 3)            # context line in hunk
    assert not anchor_ok(files, "src/app.py", 99)       # outside any hunk
    assert not anchor_ok(files, "src/app.py", 2, side="LEFT")
    assert not anchor_ok(files, "nope.py", 2)
