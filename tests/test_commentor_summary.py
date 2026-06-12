from crp.services.commentor.summary import build_summary


def test_tables_counts_and_coverage_gap():
    findings = [
        {"category": "security", "severity": "critical", "description": "sqli",
         "suggested_fix": "use params"},
        {"category": "bug", "severity": "minor", "description": "typo",
         "suggested_fix": None},
    ]
    md = build_summary("org/repo", "abcdef123456", findings,
                       {"new": 1, "carried_forward": 2, "resolved": 1},
                       {"security": True, "general": False})
    assert "`abcdef12`" in md                       # reviewed SHA (short)
    assert "### security" in md and "### bug" in md
    assert "| critical | sqli | use params |" in md
    assert "| minor | typo | — |" in md             # null fix renders as dash
    assert "**New:** 1" in md and "**Resolved since last push:** 1" in md
    assert "Coverage gap: general" in md            # incomplete skill surfaced


def test_no_findings_message():
    md = build_summary("r", "ssssssss", [], {"new": 0, "carried_forward": 0,
                                             "resolved": 0}, {})
    assert "No findings" in md
