# Code Review Platform (CRP)

AI-assisted merge-request review. Design: `docs/design.md`. Task plan & resume
state: `TASKS.md` (one task = one commit; resume at first TODO).

## Drop 1 quickstart
    make db-up && make migrate && make test
    make run-subscription   # then POST /v1/mrs or /webhook/github

Services are standalone processes in Drop 1; containers/k8s land in Drop 2
(T20+), AWS in Drop 3 (T30+).

## Layout
    src/crp/            core domain (models, states, fingerprint, db, outbox, queue)
    src/crp/services/   subscription · reviewer · gateway · commentor · reaper
    migrations/         plain SQL, applied in filename order by crp.migrate
    tests/              unit tests (db-free); e2e arrives in T13

## Governance invariants (enforced in code, see docs/design.md §7)
Read-only repo access; comments are the only write. No diff content in logs.
Per-repo isolation. Subagents never execute repo code.
