# Automated Code Review Platform — Design Document (v2)

**Status:** Design refined, pre-implementation
**Scope:** AI-assisted merge request review with skill-based subagents

---

## 1. Goal

Automatically review merge requests (MRs) to find **critical correctness, security, concurrency, and performance issues**, optimizing for high-severity findings while minimizing false positives. The platform analyzes each MR against three review categories — a security compliance skill, a general MR review skill, and per-repo user-provided guidance skills — and posts consolidated findings back to the MR as structured comments.

### Functional requirements

1. Capture MRs on submission (webhook) or via direct API call.
2. Review the changeset per skill using LLM-backed subagents running in parallel.
3. Deduplicate and consolidate findings across agents.
4. Post results per category in table format: `[criticality, description, suggested fix]`, where criticality ∈ {critical, major, minor} and descriptions are concise (<100 words).
5. Handle MR updates: new commits trigger re-review; prior comments are reconciled (carried forward, auto-resolved, or superseded), never duplicated.

### Non-functional requirements

1. End-to-end turnaround ≤ 2 minutes (target p99).
2. Multi-model capable; launch with one provider. Provider credentials are centralized, never distributed to workers.
3. Sustained load: 1,000 MRs/hour, ~100 KB diff per MR.
4. Inference pipeline efficiency via a gateway with batching capability, concurrency management, and prompt caching of static content.

### AI governance requirements

1. Read-only access to repository contents. The platform never modifies repo code. (Precise statement: `contents: read`, `pull_requests: write` — posting review comments is technically a write, scoped exclusively to PR reviews/comments and enforced by the platform's GitHub App permissions, not by application code.)
2. No access to any other enterprise resource (enforced via network policy and credential scoping).
3. No data leakage between repositories (per-repo tokens, storage prefixes, cache isolation, log scrubbing).

---

## 2. Architecture Overview

```
 GitHub ──webhook──▶ MR Subscription ──txn──▶ Postgres (mr_reviews + outbox)
                          Service                    │
                                              Outbox Relay
                                                     │
                                              Review Queue (standard)
                                                     │
                                     ┌───────────────▼───────────────┐
                                     │   Code Reviewer Workers       │
                                     │  fetch diff ◀── Object Store  │
                                     │  fan-out subagents (in-proc): │
                                     │   • security skill            │
                                     │   • general review skill      │
                                     │   • user guidance skill(s)    │
                                     │  fan-in → judge/consolidator  │
                                     │  findings + outbox event      │
                                     └───────┬───────────────────────┘
                                             │ all LLM calls
                                       LLM Gateway ──▶ Model provider(s)
                                             │
                                  review_completed events
                                             │
                                  Commentor Queue (FIFO per MR)
                                             │
                                      MR Commentor ──Reviews API──▶ GitHub
                                      (reconcile, post, resolve)
```

### Components

| Component | Responsibility |
|---|---|
| **MR Subscription Service** | Webhook/API ingestion, signature verification, idempotent MR registration, supersession marking, debounce |
| **Outbox Relay** | Polls outbox table, publishes to queues with per-MR ordering |
| **Code Reviewer Service** | Claims work, builds context, runs subagents in parallel (in-process), runs judge stage, persists findings |
| **LLM Gateway** | Owns provider credentials, model routing, retries/fallback, rate limits, per-repo concurrency caps, prompt caching, optional batching |
| **MR Commentor Service** | Reconciles findings across versions, posts one review per version via GitHub Reviews API, maintains sticky summary, resolves fixed threads |
| **Skill Registry** | Versioned skill content (global + per-repo), validation of user-provided skills |
| **Reaper** | Recovers expired leases, enforces hard deadlines, routes exhausted retries to DLQ |
| **Storage** | One Postgres (services own their tables; outbox co-located for transactional writes) + object store for diff blobs |

### Changes from v1 of this design

- **Removed:** standalone "DB Service" (bottleneck/anti-pattern — services own their tables in a shared Postgres); CDC/Debezium for the commentor (replaced with a second outbox event, same guarantees, less infrastructure); subagents as Kubernetes pods (cold-start cost; replaced with in-process parallel tasks).
- **Added:** LLM Gateway as an explicit service; judge/consolidator stage; finding fingerprints and comment reconciliation; lease-based state machine with reaper; object store for diffs; feedback capture loop.

---

## 3. Component Design

### 3.1 MR Subscription Service

Stateless HTTP service exposing the GitHub webhook endpoint and an equivalent direct API (MR URL, author, create time).

**Webhook handling.** GitHub expects a response within ~10 s and retries on failure. The handler does only: verify HMAC signature (`X-Hub-Signature-256`), upsert the MR entry and outbox row in **one transaction**, return `202`. Diff fetching happens downstream.

**Idempotency.** Natural key is `(mr_id, commit_hash)`. Duplicate webhook deliveries upsert harmlessly.

**Supersession.** On a `synchronize` event (new commit), the service marks all in-flight reviews for older commits of that MR as `superseded` in the same transaction that registers the new version. On `closed`/`merged`, it marks active reviews `cancelled`.

**Debounce.** Enqueue with a ~20 s delay (`DelaySeconds`). A burst of pushes produces one review of the final head, because earlier versions are superseded before any worker claims them.

**Auth.** The platform registers as a **GitHub App** (not a PAT): per-installation short-lived tokens scoped to a single repo, permissions exactly `contents: read` + `pull_requests: write`, and per-installation rate limits that scale with adoption.

### 3.2 Storage

**Postgres** (single instance/cluster): review state, findings, skills, feedback, outbox. Each service owns its tables; the outbox lives in the same DB so business writes and event emission are atomic.

**Object store (S3/GCS):** diff blobs keyed `repo_id/mr_id/commit_hash`, with per-repo prefixes (isolation boundary, lifecycle policies). Postgres stores only the pointer. Queue messages carry `{mr_id, commit_hash}` only — never diff content.

At 1,000 × 100 KB/hr (~100 MB/hr), blobs in Postgres would bloat it for no benefit.

### 3.3 Queueing and the outbox

- **Review queue:** standard (non-FIFO) queue. Cross-commit serialization is handled by supersession, not queue ordering. KEDA scales reviewer workers on queue depth.
- **Commentor queue:** FIFO with `mr_id` as the message group / partition key. Reviews of successive commits of the same MR must be *posted* serially so reconciliation reads complete state; cross-MR ordering is irrelevant and not paid for.
- **Outbox relay:** polling publisher; publishes per-MR in commit order (same partition key). Relay is at-least-once; all consumers are idempotent.

**The DB row is the source of truth; the queue is a doorbell.** Messages are hints to look at the row.

### 3.4 Code Reviewer Service

Horizontally scaled workers. Per claimed MR:

1. **Claim** via conditional update (see §5). Zero rows → lost the race or superseded → ack and move on.
2. **Fetch** diff from object store; **build shared context once**: parsed hunks, file tree, language detection.
3. **Fan out subagents as parallel in-process tasks** — one per applicable skill. A subagent = skill content (system prompt) + shared context + structured-output LLM call(s) via the gateway. Per-agent hard timeout ~45 s. *Not* Kubernetes pods/Jobs: pod cold-start would consume a large share of the 2-minute budget and add cross-pod aggregation for no benefit. Scale workers, not subagents.
4. **Structured output enforced:** each agent must emit JSON conforming to the findings schema via the provider's structured-output/tool mechanism. Every finding must anchor to a file and line range **within the changed hunks**; unanchorable findings are dropped. This rule alone removes a large class of false positives.
5. **Fan in → judge/consolidator stage** (one LLM call, ~10–15 s): merges semantic duplicates that mechanical dedup misses ("SQL injection in `buildQuery`" ≡ "unsanitized input to query builder"), recalibrates severity against a single rubric (three agents have three notions of "critical"), and filters findings that don't withstand scrutiny. The judge is told **which agents actually ran**, so absence of findings is never read as absence of issues. Raw pre-dedup findings are retained in the DB for precision evaluation; only the consolidated set is posted.
6. **Persist** findings + `review_completed` outbox event in one transaction, with the supersession check inside that transaction.

**Mechanical dedup** (pre-judge): group by `(file, overlapping line range, category)` to cut obvious duplicates and shrink the judge's input.

**Large diffs:** 100 KB ≈ 25–30 K tokens, fine in one call; outliers are chunked by file (related files kept together) up to a cap, beyond which the review is per-file with the coverage limitation stated in the posted summary.

**Deadline budget:** each MR carries an overall deadline (~110 s) threaded into subagent timeouts and gateway retry budgets. Retries fit *inside* the deadline; they never extend it.

### 3.5 LLM Gateway

The only component holding provider API keys. Responsibilities:

- **Model routing** per task type (subagent vs judge), fallback to a secondary model on provider failure; multi-model from day one even with one provider configured.
- **Rate-limit and token-budget enforcement**, including a **per-repo concurrency cap** — one repo's refactor storm cannot starve other tenants (doubles as an isolation control).
- **Prompt caching** of static content (skill text, system prompts) — at this scale, the dominant efficiency lever.
- **Batching knob:** supported, but note the math — 1,000 MRs/hr × ~4 calls ≈ 1.1 calls/s; a 1 s window collects ~1 request. Batching pays off at 10–100× volume; until then it stays off or minimal so it doesn't add latency.
- Per-call accounting (tokens, latency, model) written back for cost tracking.

### 3.6 Skill Registry

Skills are **versioned artifacts**: `(skill_id, repo_id nullable for global, version, content_ref, enabled)`. Every review records the skill versions it ran with — required to debug regressions after a guideline edit. User-provided skills are an untrusted prompt channel: enforce size limits, strip content addressing the system rather than describing review criteria, and version every change.

### 3.7 MR Commentor Service

Consumes `review_completed` events (FIFO per MR). Per event:

1. **Check** the review row isn't `superseded`/`cancelled` (PR may have merged mid-review — never comment on a closed PR).
2. **Reconcile** findings against the previous version by fingerprint (§6).
3. **Post one review** via GitHub's **Reviews API**: body = per-category summary tables in the required `[criticality, description, suggested fix]` format; line comments for top findings. One atomic API call instead of N comment calls — atomic for the developer, friendly to rate limits.
4. **Maintain the sticky summary:** one summary comment per MR, edited in place each re-review (stored `github_comment_id`): current finding tables, resolved/new/carried-forward counts since the last push, reviewed commit SHA, and coverage status.
5. **Resolve fixed threads** via GraphQL `resolveReviewThread`, with a conservative gate (§6).

**Volume control:** line comments capped (all criticals + majors up to N, per-repo configurable); minors appear only in the summary table. Protects signal-to-noise and avoids GitHub secondary rate limits (which the commentor must respect via `Retry-After`, with backoff).

**Posting idempotency:** GitHub has no idempotency keys. Embed a hidden marker in the review body — `<!-- crs:mr=<id>:sha=<sha>:attempt=<n> -->` (invisible in rendered Markdown). On retry after an ambiguous failure, list the PR's reviews, scan for the marker, and recover the review ID if the post actually landed.

**Anchor validation:** GitHub rejects an entire review if any line comment's `(path, line, side)` isn't in the diff. Validate every anchor against the parsed diff first; demote unanchorable findings to the summary table. `post_status` is tracked per finding.

---

## 4. Data Model

### mr_reviews

| Column | Notes |
|---|---|
| `mr_id`, `repo_id`, `mr_url`, `author` | identity |
| `commit_hash` | version under review; `(mr_id, commit_hash)` is the idempotency key |
| `diff_blob_ref` | object-store pointer |
| `status` | state machine, §5 |
| `lease_owner`, `lease_expires` | worker lease |
| `attempts`, `error` | retry/DLQ bookkeeping |
| `coverage` | which skills completed, e.g. `{security: ok, general: ok, user: failed}` |
| `skill_versions` | versions used for this run |
| `deadline_at` | overall budget |
| `tokens_in/out`, `latency_ms` | cost & capacity telemetry |
| `created_at`, `updated_at` | |

### findings

| Column | Notes |
|---|---|
| `id`, `mr_id`, `commit_hash` | |
| `fingerprint` | `hash(repo_id, file_path, category, issue_class, normalized_snippet)` — cross-version identity (§6) |
| `category` | skill that produced it |
| `severity` | critical \| major \| minor (post-judge calibration) |
| `description` | <100 words |
| `suggested_fix` | |
| `file_path`, `line_start`, `line_end`, `diff_side` | presentation anchor, recomputed per version |
| `dedup_group_id`, `source_agent`, `confidence` | raw findings retained pre-dedup for evaluation |
| `lifecycle` | detected \| pending_post \| posted \| carried_forward \| auto_resolved \| developer_resolved \| dismissed \| outdated |
| `post_status` | pending \| posted \| demoted_to_summary \| failed |
| `github_comment_id` | |

### skills
`skill_id, repo_id (nullable), version, content_ref, enabled, updated_at`

### finding_feedback
`fingerprint, mr_id, event (resolved | reaction_up | reaction_down | reply_fp | reply_other), actor, created_at` — labeled data for precision/recall per skill per model.

### outbox
`id, aggregate_id (mr_id), event_type, payload, partition_key, published_at` — same DB, written in the same transaction as business state.

---

## 5. Review State Machine and Concurrency

```
received → queued → claimed → reviewing → consolidating → persisting → posting → completed
                                   │
                 (from any active state) → superseded | cancelled | failed → DLQ
```

**Invariants (the five rules):**

1. **The DB row is the source of truth; the queue is a doorbell.** Duplicate delivery is harmless by construction.
2. **Every transition is a conditional update:** `UPDATE … SET status=next WHERE mr_id=? AND commit_hash=? AND status=expected AND lease_owner=me`. Zero rows → lost the race → abandon silently. No transition ever happens via unconditional `SET`.
3. **Every active state has a lease and a reaper watching it.** Workers heartbeat `lease_expires` during long LLM calls. The reaper resets expired-lease rows to `queued` (incrementing `attempts`, re-emitting an outbox event), routes rows with `attempts ≥ 3` to `failed` + DLQ, and hard-reaps any row stuck in a non-terminal state past ~10 minutes regardless of lease — the defense against zombie rows from bugs, not just crashes. DLQ has alerting and a documented replay procedure (fix, reset attempts, re-enqueue).
4. **Posting is idempotent (marker scan) and stale-proof:** the supersession check happens *inside* the transaction that flips to `posting`, so a worker 40 s into reviewing v1 when v2 lands fails that conditional update and discards its results. **Checkpoints, not preemption:** workers re-read status after claim, after context build, after each subagent, before the judge, and at the posting transaction. Cost of supersession: at most one in-flight LLM call. No active cancellation signaling needed at this latency budget.
5. **Finding identity is the fingerprint, never the line number.**

**Partial subagent failure:** if 2 of 3 skills succeed, post the partial result with `coverage` recorded and stated in the summary ("user-guidance checks did not complete for this revision"). Silent partial coverage — a clean-looking review that never ran the security skill — is the dangerous failure mode. The judge receives the coverage map.

**Poison messages** (diffs that reliably crash a worker or blow the context window) are absorbed by the `attempts` cap → DLQ.

---

## 6. Comment Lifecycle Across Commits

**Fingerprint:** `hash(repo_id, file_path, category, issue_class, normalized_code_snippet)` where the snippet comes from the diff hunk (whitespace-normalized), not absolute line numbers. Same fingerprint across commits ⇒ same logical issue; the line anchor is recomputed presentation metadata. Known limitation: a rename of the enclosing code plus a surviving bug changes the fingerprint and yields a fresh comment — accepted for v1; fuzzy/judge-assisted matching is future work.

**Reconciliation on a new commit (v1 → v2):**

| Case | Action | Lifecycle |
|---|---|---|
| Fingerprint in v1 **and** v2 | No duplicate post. If GitHub outdated the original thread, reply once: "still present as of `<sha>`" + new location | `carried_forward` |
| Fingerprint in v1 only, **and** the flagged hunk was modified/deleted in v2 | Reply "appears resolved in `<sha>`", resolve thread via GraphQL | `auto_resolved` |
| Fingerprint in v1 only, flagged code **untouched** (agent nondeterminism) | Do **not** resolve; carry forward silently | `carried_forward` |
| Fingerprint in v2 only | Post normally | `posted` |

The conservative gate on auto-resolve exists because resolving a real bug on a lucky re-roll is the worst failure mode in the system.

**Force-push:** history rewritten, anchors meaningless, GitHub outdates threads itself. Treat as a normal new version; reconcile **purely from the DB**, never by fetching old blobs (they 404). Never resolve threads against commits that no longer exist based on remote state.

**Closed/merged mid-review:** subscription service sets `cancelled`; workers catch it at checkpoints; the commentor's pre-post check is the last line of defense.

**Feedback capture:** webhook events for thread resolutions, comment reactions, and replies on the bot's comments are written to `finding_feedback` keyed by fingerprint. Thumbs-down / "false positive" replies are precision labels; developer-resolved threads after fix commits confirm recall. This is the only path to tuning per-skill prompts against the stated FP goal.

---

## 7. Governance and Security

| Requirement | Enforcement |
|---|---|
| Read-only repo access | GitHub App permissions: `contents: read`, `pull_requests: write` only — enforced by GitHub, not by code behavior. Per-installation, short-lived, single-repo tokens. |
| No other enterprise access | Kubernetes NetworkPolicies: worker egress limited to LLM Gateway, object store, Postgres, `api.github.com`. No K8s service-account tokens mounted, read-only root filesystems, non-privileged containers. Provider keys exist only in the gateway. |
| No cross-repo leakage | Per-repo tokens and object-store prefixes; no shared prompt caches keyed across repos; no conversation/context reuse between MRs; diff content scrubbed from logs and traces (log finding metadata, not code). |
| No code execution | Invariant: subagents read text; they never execute repo code. "Build the context" must not drift into "run the build." |
| Prompt injection (diff is untrusted input) | Structured output only (the model can emit findings, not actions); agents have no tools beyond the review call; the judge is a second filter. |
| Prompt injection (user skills) | Size limits, validation that content describes review criteria rather than addressing the system, versioning of every change. |

---

## 8. Capacity and Latency Budget

| Metric | Value |
|---|---|
| Sustained ingest | 1,000 MRs/hr ≈ 0.28/s |
| LLM calls per MR | ~3 subagents + 1 judge ≈ 4 → ~1.1 calls/s to the gateway |
| Context per call | ~25–30 K tokens (100 KB diff) + cached static skill/system content |
| Latency (worst case) | dequeue+fetch 3 s, context 2 s, parallel subagents 45 s, judge 15 s, persist+post 5 s ≈ **70 s** — inside the 2-minute SLO with headroom, provided subagents are parallel and never serialized |

The true throughput ceiling is the provider rate limit (gateway-enforced), not compute. Alarm on **queue age** (> ~3 min ⇒ turnaround SLO at risk ⇒ scale provider quota or shed low-priority re-reviews). KEDA scales workers on queue depth; a handful of pods covers this load.

---

## 9. Deployment (Kubernetes)

- Deployments: subscription, reviewer workers, commentor, gateway, outbox relay, reaper (or CronJob). All containerized; stateless except Postgres/object store (managed services preferred).
- Autoscaling: KEDA on review-queue depth for workers; HPA on RPS for the subscription service.
- Queues: SQS (standard for review, FIFO for commentor) is the simple choice at this scale; Kafka if the org already runs it (partition key = `mr_id`).
- Network: NetworkPolicies per §7; secrets (GitHub App private key, provider keys) in a secrets manager, mounted only where owned.
- Observability: trace per MR spanning all services; dashboards for queue age, p99 turnaround, token cost per MR, per-skill finding precision (from `finding_feedback`), DLQ depth.

---

## 10. Open Decisions / Future Work

1. **Fuzzy fingerprint matching** (judge-assisted) for renamed-code carry-forward.
2. **Manual re-review trigger** (e.g., `/re-review` comment) — same commit, new review run; introduce a `review_run_id` distinct from `commit_hash` if adopted.
3. **Batching activation threshold** at the gateway as volume grows toward 10×.
4. **Per-repo policy** for comment caps, severity thresholds for line comments vs summary-only, and skill enablement.
5. **Model evaluation loop:** use `finding_feedback` to A/B prompts and models per skill once volume provides signal.
