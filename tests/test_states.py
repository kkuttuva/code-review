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


def test_clear_lease_nulls_lease_on_handoff_transition():
    # consolidating -> persisting hands the row to the commentor with no lease.
    sql, params = build_transition("mr1", "sha1", S.CONSOLIDATING, S.PERSISTING,
                                   lease_owner="w-1", clear_lease=True)
    set_clause = sql.split("WHERE")[0]
    assert "lease_owner = NULL" in set_clause and "lease_expires = NULL" in set_clause
    assert "lease_owner = %s" in sql.split("WHERE")[1]   # still guards ownership
    assert params[-1] == "w-1"


def test_claim_unleased_guards_null_lease_and_sets_fresh_lease():
    # commentor claims the handed-off (unleased) persisting row.
    sql, params = build_transition("mr1", "sha1", S.PERSISTING, S.POSTING,
                                   lease_owner="c-1", lease_seconds=180,
                                   claim_unleased=True)
    set_clause, where = sql.split("WHERE")
    assert "lease_owner IS NULL" in where           # row must be unclaimed
    assert "lease_owner = %s" not in where          # not owner-guarded
    assert "lease_owner = %s" in set_clause         # but a fresh lease is set
    assert "c-1" in params


def test_lease_renewal_guards_owner_and_active_status():
    sql, params = build_lease_renewal("mr1", "sha1", "w-1", 180)
    assert "lease_expires = now()" in sql
    assert "lease_owner = %s" in sql                 # only the owner renews
    assert "status IN (" in sql                      # only while still active
    assert params[0] == 180 and "w-1" in params
    assert "completed" not in params                 # terminal states excluded
