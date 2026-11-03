---
name: lambda-function
description: Use when adding or changing a TicketLab Lambda (checkin, notifications, search_indexer, pre_signup, post_confirmation, pre_token, poster_thumbnail) or lambdas/template.yaml.
---

# Lambda Function

1. Read `.claude/rules/lambdas.md`, the flow in `docs/spec/04-flows.md` and the role in the IAM table of `08-aws.md`.
2. Global skills: `aws-serverless` for SAM templates, event source mappings, SQS partial batch responses and cold starts; `aws-sdk-python-usage` for boto3 code; `aws-iam` to write each function's least-privilege role. They supply technique only: no Powertools, layers, SnapStart, provisioned concurrency, Step Functions or function URLs unless `08-aws.md` lists them (a new dependency needs an ADR and `/runtime-watch`).
3. Layout `lambdas/<name>/handler.py`, `config.py` (environment in `local`, `ticketlab/edge` in AWS), pinned `requirements.txt`, `tests/`; sample events in `lambdas/events/`. Runtime `python3.14`, `arm64`, outside the VPC, no reserved concurrency (`08-aws.md`). The handler must stay import-safe and synchronous, because the backend loads `checkin`, `notifications` and `search_indexer` in-process in `local` mode (`02-architecture.md`); every package in `requirements.txt` must also be a compatible backend dependency.
4. No imports from `backend/`. The only shared thing is the event contract in `05-async.md`; validate it with Pydantic at the top of the handler.
5. Module-level clients (boto3, table, cached secrets and keys) for warm starts. Typed exceptions (`client.exceptions.ConditionalCheckFailedException`), `ClientError` from `botocore.exceptions`, paginators, no empty `except`, no emojis.
6. Idempotency: conditional writes (`attribute_not_exists`), external versioning for OpenSearch, `batchItemFailures` for SQS.
7. Security: `checkin` checks `X-Origin-Verify`, `door_access` (keyed by the token `sub`) and the ticket JWT exactly as the rules say; `pre_signup` only reads `identities`, never logs the email and raises one generic message for every rejection; `post_confirmation` writes `identities` and never raises for a duplicate; `pre_token` adds only `email` and `email_verified` and fails closed without a verified email (S-28).
8. Logs and errors: `LoggingConfig` JSON in the template, standard `logging` with `extra`, constant event names, `correlation_id`, the shared allow-list and redaction vectors, and a last-resort wrapper (`docs/spec/14-logging.md`); failure responses are problem details with the codes in `15-errors.md`.
9. Template: one IAM role per function with only the actions in `08-aws.md`; log group retention 14 days; `LoggingConfig: {LogFormat: JSON, ApplicationLogLevel: INFO, SystemLogLevel: WARN}`.
10. Validate locally: `cd lambdas && uv run pytest <name>/tests -q` (moto), `cd lambdas && sam validate && sam build`, `sam local invoke <Function> -e events/<file>.json`. Deploying (`sam deploy`) is the user's step through `/aws-provision`; after it, record the cold-start `Init Duration` (R-04 in `13-runtime.md`).
