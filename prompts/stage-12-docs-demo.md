# Stage 12 thread prompt: OpenAPI polish, Postman, README, seed data, smoke test, demo script

## Goal
Make PaySplit easy to evaluate: an accurate OpenAPI spec and Postman collection, curl examples, a
README with setup / how to run / approach / limitations, demo seed data, a smoke test that runs the
main flow against the live URL, and a 3–5 minute demo script.

## Context
- Stages 0–11 built (PRs 1–14; PR 13 payouts v4 route and PR 15 webhook hardening pending).
- Live API: https://paysplit-api-m3xg.onrender.com (Render free; sleeps after 15 min).
- Admins only via scripts/create_admin.py. Didit sandbox simulate gives no BVN/NIN (SANDBOX_TEST_NIN).
- Neon unreachable from cloud threads: test locally with Postgres and real sandboxes; Nife runs live steps needing email/admin.

## In scope
- OpenAPI tag descriptions + servers, docs/openapi.json, test that every operation is documented.
- scripts/export_api_docs.py → Postman collection (Python, no JS).
- docs/api-examples.md (curl), README rewrite, docs/demo-script.md.
- scripts/seed_demo.py (via API, idempotent), scripts/smoke_test.py (main flow + replayed webhook).
- Decision log, recap.

## Out of scope
- New features. The tool-choice writeup text (Nife writes it; outline/facts only).

## Acceptance criteria
- Smoke test passes end to end against real sandboxes (local run by the thread; live run by Nife).
- Replayed pay-in webhook → "duplicate", one payment, one split (FR-07, FR-18); PRD split example exact (FR-19).
- Postman collection covers every operation; admin routes use the admin token.

## Definition of done
Tests pass (output shown), smoke test output shown, live health + one real call, docs updated, PR opened.
