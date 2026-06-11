from crp.fingerprint import fingerprint, normalize_snippet


def test_stable_across_whitespace_and_line_moves():
    a = fingerprint("r1", "src/db.py", "security", "sql-injection",
                    'q = "SELECT * FROM t WHERE id=" + user_input')
    b = fingerprint("r1", "src/db.py", "security", "SQL-Injection",
                    'q  =  "SELECT * FROM t WHERE id="   + user_input')
    assert a == b  # same issue after a push that only moved lines


def test_differs_per_repo_file_and_class():
    base = ("src/db.py", "security", "sql-injection", "x")
    assert fingerprint("r1", *base) != fingerprint("r2", *base)
    assert fingerprint("r1", "a.py", "security", "sql-injection", "x") != \
           fingerprint("r1", "b.py", "security", "sql-injection", "x")


def test_normalize():
    assert normalize_snippet("  a\n\tb  ") == "a b"
