---
name: port-adapter
description: Use when TicketLab needs a new external dependency, or a local adapter gets its AWS counterpart (MinIO to S3, DevTokenVerifier to Cognito, local publisher to EventBridge, DynamoDB Local to DynamoDB). Covers the Protocol port, both adapters, the composition root and the shared contract test.
---

# Port and Adapter

1. Confirm the port is listed in `docs/spec/02-architecture.md`. A new port needs a spec update first (and possibly an ADR).
2. **Port** in `app/ports/<name>.py`: a `typing.Protocol` designed for its consumer (interface segregation: a reader is not a writer). Use domain types and domain exceptions only; no boto3, redis or SQLAlchemy types leak into signatures.
3. **Local adapter** in `app/adapters/local/` and **AWS adapter** in `app/adapters/aws/`, one class each. Both raise the same domain exceptions and honour the same semantics (expiry, not-found, conflict, ordering).
4. AWS adapter rules: receive the boto3 client in the constructor (created once in the FastAPI `lifespan`, never per call or in loops); catch typed errors via `client.exceptions.<Name>` or `botocore.exceptions.ClientError` and translate them; use paginators instead of manual token loops; no empty `except`; no emojis in code, logs or messages. For boto3 details (client config, retries, S3 presigned POST, DynamoDB conditional writes) consult the global `aws-sdk-python-usage` skill; this file's rules win on conflict.
5. **Composition root** `app/infrastructure/container.py`: register the local adapter in `LocalInfrastructure` and the AWS adapter in `AwsInfrastructure`. `AwsInfrastructure` must never register a dev or always-pass implementation.
6. **Contract test** in `tests/contract/test_<name>.py`, parameterised over both adapters (moto for the AWS side when it supports the service; otherwise mark the AWS case as integration and document why). The same assertions run against both: this is the Liskov check in `10-design.md`.
7. IAM: any new AWS call must already be allowed in the role table of `08-aws.md`; if not, update the spec and delegate to `aws-cost-guard-agent`.
8. Validate with `cd backend && uv run pytest tests/contract -q` and `uv run mypy app`.
