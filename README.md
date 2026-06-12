# Code Review Platform (CRP)

AI-assisted merge-request review. Design: `docs/design.md`. Task plan & resume
state: `TASKS.md` (one task = one commit; resume at first TODO).

## Drop 1 quickstart
    make db-up && make migrate && make test
    make seed-skills                        # global security + general skills
    make run-mock-github                    # :8090  dev GitHub (no auth)
    make run-gateway                        # :8002  LLM gateway (mock provider)
    make run-subscription                   # :8001  webhook + direct API
    make run-reviewer                       # claim review queue -> judge
    make run-commentor                      # post reviews + sticky summary
    make run-reaper                         # lease/zombie recovery

Submit work: `POST /v1/mrs` (direct) or `POST /webhook/github` (HMAC-signed).
Services are standalone processes in Drop 1; containers/k8s land in Drop 2
(T20+), AWS in Drop 3 (T30+).

## Pipeline
    subscription ─register (txn: upsert + supersede + enqueue, 20s debounce)─▶ Postgres
    reviewer     ─claim─▶ fetch diff ▶ blob ▶ subagents (gateway) ▶ dedup ▶ judge
                 ─persist consolidated + emit review_completed─▶ comment queue (FIFO/MR)
    commentor    ─reconcile vs previous version─▶ one Reviews API post + sticky summary
    reaper       ─lease-expiry requeue · attempts→DLQ · 10-min hard reap

State machine (`crp/states.py`): `received→queued→claimed→reviewing→consolidating
→persisting→posting→completed`, with `superseded|cancelled|failed` from any active
state. Every transition is a guarded conditional UPDATE; zero rows = abandon.

## Operating

**Real LLM provider.** The gateway defaults to a mock provider (no key). To use
Anthropic, set `CRP_GATEWAY_PROVIDER=anthropic` and `ANTHROPIC_API_KEY` **in the
gateway process only** — the key never enters shared config (governance §7).

**Observability.** Structured `key=value` logs (`CRP_LOG_LEVEL`); diff content is
never logged. In-process counters at `GET /metrics` (gateway, subscription);
workers log counters per iteration. The reaper logs the queue-age SLO probe each
tick (`queue_age topic=… seconds=…`).

**DLQ replay** (a row lands in `dlq` after `attempts ≥ max_attempts` or a 10-min
hard reap; each insert is logged at WARNING — wire that to your alerting):
1. Inspect `SELECT * FROM dlq ORDER BY created_at DESC;` and the matching
   `mr_reviews` row (its `error` column says why).
2. Fix the cause (bad diff, provider outage, poison input).
3. Replay one MR — reset state and re-emit the doorbell:
   ```sql
   UPDATE mr_reviews SET status='queued', attempts=0, error=NULL,
          lease_owner=NULL, lease_expires=NULL WHERE mr_id=$1 AND commit_hash=$2;
   INSERT INTO outbox (topic, partition_key, event_type, payload)
     VALUES ('review', $1, 'review_requested',
             json_build_object('mr_id',$1,'commit_hash',$2,'repo_id',$3));
   ```
4. The reviewer picks it up on the next claim.

## Layout
    src/crp/            core domain (models, states, fingerprint, db, outbox,
                        queue, dedup, blob, github, gateway_client, feedback, obs)
    src/crp/services/   subscription · reviewer · gateway · commentor · reaper
                        · mockgithub
    migrations/         plain SQL, applied in filename order by crp.migrate
    tests/              unit (db-free) + tests/integration (Postgres) incl. e2e

## Governance invariants (enforced in code, see docs/design.md §7)
Read-only repo access; PR review/summary comments are the only writes. No diff
content in logs. Provider keys only in the gateway. Per-repo isolation (gateway
concurrency caps). Review agents get structured output only — no tools, no repo
execution; diff and user skills are treated as untrusted (prompt-injection) input.
