---
paths:
  - "infra/**"
  - "lambdas/template.yaml"
  - "**/compose*.yml"
  - "**/Dockerfile"
  - "Makefile"
---

# Infrastructure rules

Spec: `docs/spec/02-architecture.md`, `08-aws.md`.

- Local stack: `infra/compose.local.yml` with PostgreSQL 16, Redis 7, RabbitMQ (management image, UI on 15672), MinIO (API published on 9000 so presigned URLs work from the browser, CORS for `http://localhost:5173`), OpenSearch (single node, security plugin disabled for local only), DynamoDB Local. Every service has a healthcheck; app containers wait on `condition: service_healthy`. `../lambdas` is mounted read-only at `/lambdas` in `api`, `worker-*` and `beat`, and `AWS_ENDPOINT_URL_DYNAMODB` points at DynamoDB Local. Data volumes (PostgreSQL, RabbitMQ, MinIO) are named volumes; logs are never volumes.
- AWS stack on EC2: `infra/compose.aws.yml` runs `api`, `worker-default`, `worker-payments`, `worker-tickets`, `beat` (exactly one), `rabbitmq`, `redis`. No database container: PostgreSQL is RDS. Only `api` binds a host port (8000) for the VPC link; RabbitMQ and Redis have no `ports:` and require passwords. Celery concurrency in AWS is 1/1/2 (`05-async.md`) with `--max-memory-per-child`, and the instance has a 2 GB swap file. The `api` healthcheck calls `/api/v1/health` on `localhost` (exempt from `X-Origin-Verify` only for a loopback peer; uvicorn always runs with `--no-proxy-headers`, S-01).
- Containers run as a non-root user, use pinned image tags (never `latest`) and set memory limits that fit a 2 GB instance.
- Python images use `python:3.14.<patch>-slim-<debian release>` with the full tag pinned (never a bare `3.14`); bumping the patch follows a `/runtime-watch` report (`docs/spec/13-runtime.md`).
- AWS scope is fixed by `08-aws.md`. Do not add NAT Gateway, ALB, Amazon MQ, ElastiCache, OpenSearch Serverless, Lambda@Edge, AppSync, WAF, Multi-AZ or multi-region resources. Region `us-east-1`.
- Entry path: CloudFront → API Gateway HTTP API (`$default` stage) → VPC link (Cloud Map HTTP namespace) → EC2:8000. API behaviours use the managed `CachingDisabled` cache policy and the managed `AllViewerExceptHostHeader` origin request policy; CloudFront sends `X-Origin-Verify`, `CloudFront-Viewer-Address` and, from iteration 2, `CloudFront-Viewer-ASN` and `CloudFront-Viewer-JA4-Fingerprint`, and applies the response headers policy from `11-security.md`. The default (S3) behaviour has the SPA rewrite CloudFront Function; never distribution-wide custom error responses. `/posters/*` goes to the media bucket, whose OAC policy covers `posters/*` only.
- Tag every AWS resource with `project=ticketlab`.
- Before creating or changing any AWS resource: `aws-cost-guard-agent` review, then the user-invoked `/aws-provision` skill. Every write is confirmed one by one, and its teardown step goes into `infra/README.md` in the same change.
- IAM: least privilege per role (EC2 instance role, one role per Lambda). EC2 reads `ticketlab/app` and `ticketlab/edge`; Lambdas read only `ticketlab/edge`. No Lambda reserved concurrency. Bucket names carry the account id suffix.
- Security groups: EC2 accepts port 8000 only from the VPC link security group and nothing else from the internet; SSH disabled in favour of SSM Session Manager. RDS accepts 5432 only from the EC2 security group.
- EC2 requires IMDSv2 (hop limit 2 so containers can use the instance role).
- RDS: `rds.force_ssl=1`, `log_statement=ddl`, encryption at rest; roles `ticketlab_migrator` and `ticketlab_app` created by `scripts/bootstrap_db_roles.sql`.
- S3: Block Public Access, SSE-S3, bucket policy denying non-TLS requests; media bucket CORS allows only the CloudFront origin and `POST`.
- CloudTrail: event history only (90 days); never create a trail or a log bucket. Logging per `docs/spec/14-logging.md`: log groups created before use with 14-day retention (never "Never expire"); every container in `compose.aws.yml` uses the `awslogs` driver with `mode=non-blocking`, `max-buffer-size=4m` and its `/ticketlab/ec2/<service>` group; `compose.local.yml` uses `json-file` with `max-size: 10m` and `max-file: 3`; the 3 metric filters and 6 alarms in `14-logging.md`, all notifying the SNS topic `ticketlab-alerts` (email only; topic policy limited to CloudWatch from this account over TLS); keep alarms and custom metrics at 10 or fewer each. The EC2 role may only create log streams and put log events. Locally, logs stay inside the Docker Desktop VM: no log volumes, bind mounts or files on the Mac.
- `infra/README.md` documents every console step in order, so the environment can be rebuilt and torn down. Teardown steps are as important as setup steps.
- `.env.example` lists every variable with a placeholder; real `.env` files are git-ignored.
