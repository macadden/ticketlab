# 0009 · Structured JSON logging with structlog and a typed error model

- Status: accepted
- Date: 2026-10-23

## Context

The spec required "structured logging" and an `audit` logger (S-16) and defined a problem-details
error format with 19 codes, but it did not say which library, format, fields, levels, event names,
redaction, correlation, destinations, retention or alerting to use, and EC2 container logs had no
path to CloudWatch. OWASP ASVS 5.0 V16 expects a documented log inventory, a common machine-readable
format, sensitive-data rules, protection from tampering and generic error messages; OWASP Top 10:2025
adds alerting (A09) and mishandled exceptional conditions (A10). The stack is FastAPI, Celery and
Lambda on Python 3.14, with Free plan limits.

## Decision

Use `structlog` over the standard `logging` module in the backend, rendering one JSON object per
line in `aws`, with an allow-list of keys, redaction and sanitising processors, a fixed event
catalogue and an `AuditTrail` port (`docs/spec/14-logging.md`). Lambdas use the standard library
with Lambda's native JSON log format. Errors are a typed exception hierarchy whose classes declare
`code`, status and title, rendered as RFC 9457 problem details by one handler
(`docs/spec/15-errors.md`). Container logs go to CloudWatch through Docker's `awslogs` driver.

## Alternatives considered

- Standard `logging` with a custom JSON formatter only — workable, but context binding across
  async code and Celery, and a processor pipeline for redaction, would be hand-written.
- `python-json-logger` — formats JSON but offers no context variables or processor chain.
- `loguru` — convenient, but replaces the standard logging tree, so uvicorn, Celery and botocore
  lines need extra bridging to get the same redaction.
- AWS Lambda Powertools Logger in the Lambdas — good fit, but a new dependency per function with
  its own Python 3.14 support to watch; Lambda's native JSON format covers the need.
- OpenTelemetry logs and traces — the right long-term direction, but a collector or exporter adds
  moving parts and cost outside `08-aws.md`; field names stay close to its data model so a later
  migration is easy.
- CloudWatch agent instead of the `awslogs` driver — more configuration on the instance for no
  benefit at this size.

## Consequences

- One new runtime dependency (`structlog`, floor in `13-runtime.md`); `/runtime-watch` covers it.
- Every log call and every error is checked by tests and ruff rules, so adding an event or a code
  means touching the spec, the enum and a test in the same change.
- The `ticketlab-ec2` role gains `logs:CreateLogStream` and `logs:PutLogEvents` on its own log
  groups; log groups are created beforehand with 14-day retention.
- `awslogs` in non-blocking mode can drop lines if CloudWatch is unreachable for long enough to
  fill the buffer; accepted in `11-security.md`.
- Alarms email the owner through one SNS topic (`ticketlab-alerts`); 6 alarms and 3 custom metrics stay inside CloudWatch's free allowance.
- Local logs live only in the Docker Desktop VM (`json-file`, rotated) and disappear with the container; account activity relies on CloudTrail's 90-day event history, without a trail or bucket.
