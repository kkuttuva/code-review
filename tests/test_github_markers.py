"""Marker build/scan — pure unit, no network, no DB."""
from crp.github import markers


def test_build_and_find_roundtrip():
    body = markers.embed_marker("the summary", "octo/repo#7", "abc123", 2)
    assert body.startswith("<!-- crs:mr=octo/repo#7:sha=abc123:attempt=2 -->")
    assert markers.find_marker(body) == ("octo/repo#7", "abc123")


def test_attempt_not_part_of_identity():
    # A retry bumps attempt but identity (mr, sha) is unchanged.
    b1 = markers.embed_marker("x", "m#1", "sha9", 1)
    b3 = markers.embed_marker("x", "m#1", "sha9", 3)
    assert markers.find_marker(b1) == markers.find_marker(b3) == ("m#1", "sha9")
    assert markers.matches(b3, "m#1", "sha9")
    assert not markers.matches(b3, "m#1", "other")


def test_find_marker_absent():
    assert markers.find_marker("no marker here") is None
    assert markers.find_marker("") is None
    assert markers.find_marker(None) is None


def test_marker_is_html_comment_hidden_in_body():
    body = markers.embed_marker("## Findings\nrest", "m", "s", 0)
    # The visible content survives; the marker is an HTML comment.
    assert "## Findings" in body
    assert body.split("\n", 1)[0].startswith("<!--")
