# Code Review Platform — Task Plan & Resume State

Rule: one task = one git commit (`[T<id>] <summary>`). To resume, find the last
DONE task here, check `git log`, and pick up the first TODO. Update this file in
the same commit as the task it closes.

Legend: [x] DONE · [~] IN PROGRESS · [ ] TODO

## Drop 1 — Standalone services, local (Postgres-only infra)

Design decision for Drop 1: the queue is Postgres (`FOR UPDATE SKIP LOCKED` on
the outbox), consistent with "the DB row is the source of truth". SQS/Kafka
arrive in Drop 3 behind the same `Queue` interface.

- [x] T0  Repo scaffold: pyproject, Makefile, docker-compose (Postgres), config, README
- [x] T1  Core domain: models, state machine w/ conditional transitions, fingerprint, SQL migrations, unit tests
- [x] T2  Outbox + Postgres queue (SKIP LOCKED) + relay loop, unit-tested SQL builders
- [x] T3  MR Subscription service (FastAPI): HMAC verify, idempotent upsert, supersession, debounce; direct-API endpoint
- [x] T4  GitHub client: App auth (installation tokens), diff fetch (read-only), Reviews API post, marker-scan idempotency. Local mock server for dev.
- [x] T5  Blob store abstraction: local-FS impl (Drop 1), S3 impl placeholder (Drop 3). Diff blobs keyed repo/mr/sha.
- [ ] T6  Reviewer worker: claim w/ lease+heartbeat, context build (hunk parse), parallel subagent runner (asyncio), supersession checkpoints, deadline budget
- [ ] T7  LLM gateway service: provider interface, Anthropic impl (structured output via tool use), model routing config, per-repo concurrency caps, retry-inside-deadline. Mock provider for dev. (Check current API docs at https://docs.claude.com/en/docs_site_map.md when implementing.)
- [ ] T8  Skills: registry tables + loader, 2 seed skills (security, general), user-skill validation (size, no system-addressing content)
- [ ] T9  Mechanical dedup + judge/consolidator stage (coverage-aware), raw findings retained
- [ ] T10 Commentor worker: FIFO-per-MR consumption, fingerprint reconciliation (carry-forward / conservative auto-resolve / new), sticky summary edit-in-place, anchor validation, comment caps
- [ ] T11 Reaper: lease expiry requeue, attempts→DLQ table, hard 10-min reap, alert log
- [ ] T12 Feedback capture endpoint (thread resolved / reactions / replies) → finding_feedback
- [ ] T13 E2E test: docker-compose Postgres + mock GitHub + mock LLM; submit MR → comments posted; supersession race test
- [ ] T14 Drop-1 hardening pass: structured logging (no diff content in logs), metrics counters, runbook in README

## Drop 2 — Containerize + Kubernetes (local kind/minikube)

- [ ] T20 Dockerfile per service (multi-stage, non-root, read-only rootfs)
- [ ] T21 K8s manifests/Helm: Deployments, Services, ConfigMaps, Secrets
- [ ] T22 NetworkPolicies per governance matrix (workers → gateway/db/blob/github only)
- [ ] T23 KEDA autoscaling on queue depth (Postgres scaler in Drop 2; SQS scaler in Drop 3)
- [ ] T24 kind-based integration test of full stack

## Drop 3 — AWS

- [ ] T30 Terraform: VPC, EKS, RDS Postgres, S3, SQS (std + FIFO), Secrets Manager, ECR
- [ ] T31 Swap Queue impl → SQS (std for review, FIFO group=mr_id for commentor); Blob → S3
- [ ] T32 IRSA roles per service (least privilege), KMS encryption
- [ ] T33 Observability: CloudWatch/OTel traces per MR, queue-age SLO alarm, cost-per-MR dashboard
- [ ] T34 Load test at 1000 MR/hr profile; tune worker counts and gateway caps

## Open decisions carried from design doc
Fuzzy fingerprint matching · manual /re-review trigger (review_run_id) ·
gateway batching activation · per-repo comment-cap policy · model A/B loop.
