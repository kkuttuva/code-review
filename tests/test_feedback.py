"""Pure feedback tests — webhook mapping + event validation, no DB."""
import pytest

from crp.feedback import from_webhook, record_feedback


def test_thread_resolved_maps_to_first_comment():
    fb = from_webhook("pull_request_review_thread", {
        "action": "resolved",
        "sender": {"login": "dev"},
        "thread": {"comments": [{"id": 555}, {"id": 556}]},
    })
    assert fb == {"event": "resolved", "actor": "dev", "comment_id": "555"}


def test_thread_unresolved_action_ignored():
    assert from_webhook("pull_request_review_thread",
                        {"action": "unresolved", "thread": {"comments": [{"id": 1}]}}) is None


def test_review_comment_reply_maps_to_in_reply_to():
    fb = from_webhook("pull_request_review_comment", {
        "action": "created",
        "comment": {"id": 9, "in_reply_to_id": 4, "user": {"login": "dev"}},
    })
    assert fb == {"event": "reply_other", "actor": "dev", "comment_id": "4"}


def test_top_level_comment_not_a_reply_ignored():
    assert from_webhook("pull_request_review_comment",
                        {"action": "created", "comment": {"id": 9}}) is None


def test_unrelated_event_ignored():
    assert from_webhook("push", {"action": "created"}) is None


def test_unknown_event_rejected():
    with pytest.raises(ValueError):
        record_feedback(event="bogus", fingerprint="fp", mr_id="m")
