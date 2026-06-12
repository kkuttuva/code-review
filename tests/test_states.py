import pytest

from crp.states import (ReviewStatus as S, allowed, build_lease_renewal,
                        build_transition)


def test_happy_path_chain():
    chain = [S.RECEIVED, S.QUEUED, S.CLAIMED, S.REVIEWING, S.CONSOLIDATING,
             S.PERSISTING, S.POSTING, S.COMPLETED]
    for cur, nxt in zip(chain, chain[1:]):
        assert allowed(cur, nxt)


def test_interrupts_from_any_active_but_not_terminal():
    for cur in (S.QUEUED, S.CLAIMED, S.REVIEWING, S.POSTING):
        assert allowed(cur, S.SUPERSEDED)
        assert allowed(cur, S.CANCELLED)
    assert not allowed(S.COMPLETED, S.SUPERSEDED)
    assert not allowed(S.FAILED, S.CANCELLED)


def test_no_skipping_states():
    assert not allowed(S.QUEUED, S.POSTING)
    assert not allowed(S.RECEIVED, S.CLAIMED)


def test_reaper_requeue_allowed_from_active():
    assert allowed(S.REVIEWING, S.QUEUED)


def test_transition_sql_guards_expected_status_and_lease():
    sql, params = build_transition("mr1", "sha1", S.REVIEWING,
                                   S.CONSOLIDATING, lease_owner="w-1")
    assert "status = %s" in sql and "WHERE" in sql
    assert "lease_owner = %s" in sql.split("WHERE")[1]   # invariant 2
    assert params[-1] == "w-1" and "reviewing" in params


def test_terminal_transition_clears_lease():
    sql, _ = build_transition("mr1", "sha1", S.POSTING, S.COMPLETED,
                              lease_owner="w-1")
    assert "lease_owner = NULL" in sql and "lease_expires = NULL" in sql


def test_illegal_transition_raises():
    with pytest.raises(ValueError):
        build_transition("mr1", "sha1", S.COMPLETED, S.QUEUED)


def test_lease_renewal_guards_owner_and_active_status():
    sql, params = build_lease_renewal("mr1", "sha1", "w-1", 180)
    assert "lease_expires = now()" in sql
    assert "lease_owner = %s" in sql                 # only the owner renews
    assert "status IN (" in sql                      # only while still active
    assert params[0] == 180 and "w-1" in params
    assert "completed" not in params                 # terminal states excluded
