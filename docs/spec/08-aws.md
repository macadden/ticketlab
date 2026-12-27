# 08 · AWS

Every service used is in the AWS Free plan catalogue; the binding constraint is the credit
balance (up to USD 200, the plan lasts 6 months or until credits run out). Region: `us-east-1`.
Tag everything `project=ticketlab`.

Sources: [Free plan supported services](https://docs.aws.amazon.com/accounts/latest/reference/supported-services-sign-up-new.html),
[EC2 free-tier eligible types](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/ec2-free-tier-usage.html),
[AWS Free Tier](https://aws.amazon.com/free/), [CloudWatch pricing](https://aws.amazon.com/cloudwatch/pricing/),
[SNS FAQ (free tier)](https://aws.amazon.com/sns/faqs), [CloudTrail pricing](https://aws.amazon.com/cloudtrail/pricing/),
[Cognito access token claims](https://docs.aws.amazon.com/cognito/latest/developerguide/amazon-cognito-user-pools-using-the-access-token.html),
[pre token generation trigger](https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-lambda-pre-token-generation.html) (checked 2026-10-23). Confirm in the console that each service is enabled
for the account before Day 8. Security controls (S-xx) are defined in `11-security.md`.

## Services in scope

| Service | Role | Minimum configuration | Cost |
| --- | --- | --- | --- |
| VPC | 2 public subnets (EC2) and 2 private subnets (RDS, VPC link ENIs) in 2 AZs | No NAT Gateway; gateway endpoints for S3 and DynamoDB | Free |
| EC2 | Docker Compose: API, workers, Beat, RabbitMQ, Redis | t3.small or t4g.small (2 GB, free-plan eligible), instance role, IMDSv2 required (hop limit 2 for containers), auto-assigned public IP for egress only, SG inbound only from the VPC link SG on port 8000, SSM instead of SSH, 2 GB swap file, reduced Celery concurrency (`05-async.md`) | Credits |
| RDS PostgreSQL 16 | Source of truth | db.t4g.micro Single-AZ, 20 GB gp3, encrypted, private subnet, no public access, `rds.force_ssl=1`, parameter group `log_statement=ddl`, master password managed in Secrets Manager, roles `ticketlab_migrator` and `ticketlab_app` | Credits; stoppable up to 7 days |
| API Gateway (HTTP API) | Single door of the API: `ANY /api/{proxy+}` → VPC link → EC2; `POST /checkin` → Lambda (payload format 2.0) | `$default` stage with auto-deploy, so paths carry no stage prefix and match CloudFront's; JWT authorizer (Cognito issuer, audience = app client id) on `/checkin`; route throttling (`/api` 50 rps burst 100, `/checkin` 20 rps burst 40); JSON access logs to `/ticketlab/apigw/access` (request id, route, status, latency, integration and authorizer errors; no headers, no source IP); parameter mapping adds `X-Apigw-Request-Id: $context.requestId` on `/api/*` | Cents |
| Cloud Map | Registers the EC2 private IP and port for the VPC link | HTTP namespace (no Route 53 zone), one service, one instance (re-register on instance replacement) | ~USD 0.10/month |
| Lambda | `checkin`, `notifications`, `search_indexer`, and the Cognito triggers `pre_signup`, `post_confirmation` and `pre_token` (iteration 2: `poster_thumbnail`) | python3.14, arm64, outside the VPC, one role per function. No reserved concurrency: new accounts can have a total concurrency quota so low that AWS refuses any reservation (it must keep a minimum unreserved); concurrency is bounded instead by API Gateway throttling on `/checkin` and `ScalingConfig.MaximumConcurrency: 2` on the SQS event source. `search_indexer` is invoked asynchronously by EventBridge: `MaximumRetryAttempts: 2` and an on-failure destination SQS `ticketlab-indexer-dlq` | Always-free allowance |
| DynamoDB | `checkins`, `door_access`, `notifications`, `identities` | Provisioned with the capacity budget in `03-domain.md` (15 RCU / 15 WCU in total, under the always-free 25/25, confirmed by V-04 in `09-roadmap.md`); point-in-time recovery off (cost) | Always-free allowance |
| S3 | `ticketlab-web-<account id>` (SPA) and `ticketlab-media-<account id>` (posters, tickets); bucket names are global, so the account id suffix avoids collisions (settings `s3_web_bucket`, `s3_media_bucket`) | Block Public Access on, SSE-S3, bucket policy denying `aws:SecureTransport=false`, OAC for CloudFront limited to `s3:GetObject` on the web bucket and on `posters/*` of the media bucket (never `tickets/*`), CORS on the media bucket only for the CloudFront origin and `POST`; the backend's S3 client uses `region_name="us-east-1"` and virtual-hosted addressing so presigned URLs use the host the CSP allows | Cents |
| CloudFront | Single entry: default → S3 web, `/posters/*` → S3 media, `/api/*` and `/checkin` → API Gateway | Custom origin header `X-Origin-Verify` to API Gateway; API behaviours use the managed cache policy `CachingDisabled` and the managed origin request policy `AllViewerExceptHostHeader` (forwards `Authorization` and the CloudFront viewer headers, never the viewer `Host`), with `CloudFront-Viewer-Address` added, and from iteration 2 `CloudFront-Viewer-ASN` and `CloudFront-Viewer-JA4-Fingerprint` (no extra charge); all HTTP methods allowed on API behaviours; response headers policy from `11-security.md`; a CloudFront Function (viewer request, default behaviour only) rewrites extension-less paths to `/index.html` for SPA routing; no distribution-wide custom error responses (they would swallow API 403/404); no Lambda@Edge. CloudFront Functions availability, the `Host` seen by FastAPI and the forwarded headers are confirmed on Day 9 (verifications V-01..V-03 in `09-roadmap.md`, each with its decided fallback) | Always-free allowance |
| Cognito | User Pool, group `organizer`, pre sign-up, post confirmation and pre token generation Lambda triggers | Essentials tier (10,000 MAU always free; also required for access token customization), public app client with PKCE, Managed Login, allowed OAuth scopes `openid email` only (never `aws.cognito.signin.user.admin`, so users cannot call `UpdateUserAttributes` or `GetUser` with their token), token revocation enabled, pre token generation trigger `pre_token` with event version `V2_0` adding `email` and `email_verified` to access tokens, email verification required, "Prevent user existence errors" on, access/ID token 15 min, refresh token 1 day, case-insensitive usernames, password policy min 12 chars | Free at this volume |
| SQS | `ticketlab-notifications` + `ticketlab-notifications-dlq`; `ticketlab-indexer-dlq` (on-failure destination of `search_indexer`) | `maxReceiveCount=3`; queue policy allowing only the EventBridge rule ARN (and the indexer function for its DLQ); visibility timeout 6 × the notifications function timeout; SSE on | Always-free allowance |
| EventBridge | Custom bus `ticketlab` | Bus policy: only `ticketlab-ec2` may `PutEvents`; rules `search` (`EventPublished`, `EventUpdated` → `search_indexer`) and `notifiable` (→ SQS) | Cents |
| OpenSearch Service | Event search | 1 × t3.small.search, Single-AZ, 10 GB, IAM access policy for the EC2 and indexer roles only, HTTPS required, node-to-node and at-rest encryption | Credits; create on Day 10, delete after the demo |
| Secrets Manager | `ticketlab/app`, `ticketlab/edge` and the RDS-managed secret | See below | Cents |
| CloudTrail | Account audit | Event history only: 90 days of management events, read-only, no trail and no S3 bucket (decision of 2026-10-23) | Free |
| CloudWatch | Logs, metric filters and alarms | Log groups from `14-logging.md` (`/ticketlab/ec2/*`, `/ticketlab/apigw/access`, `/aws/lambda/*`) created before use with 14-day retention; EC2 containers ship stdout with Docker's `awslogs` driver; 3 metric filters (custom metrics) and 6 alarms listed in `14-logging.md`, all notifying `ticketlab-alerts`. Keep alarms and custom metrics at 10 or fewer each (free allowance) | Always-free allowance (5 GB of logs, 10 alarms, 10 custom metrics per month) |
| SNS | Alarm notifications by email | One standard topic `ticketlab-alerts`, one email subscription, topic policy allowing only CloudWatch from this account over TLS, no KMS encryption (`14-logging.md`) | Always-free allowance (1,000 emails per month) |

External service (not AWS, iteration 2): Cloudflare Turnstile, free plan, used only for human verification
(`12-bot-defense.md`). It needs outbound HTTPS from EC2, which the public subnet already provides.

## Explicitly out of scope

| Item | Replacement | Reason |
| --- | --- | --- |
| Amazon MQ | RabbitMQ container on EC2 | Burns credits all month and hides what we want to learn |
| ElastiCache | Redis container on EC2 | Same |
| OpenSearch Serverless | One small OpenSearch domain | Always-on minimum capacity |
| Lambda@Edge | None needed | Not supported on the Free plan |
| IAM Identity Center | IAM user with MFA | Not supported on the Free plan |
| NAT Gateway | Lambdas outside the VPC, EC2 in a public subnet with no inbound rules from the internet | Hourly cost |
| Application Load Balancer | API Gateway VPC link + Cloud Map | Not needed |
| CloudFront VPC origins | API Gateway VPC link | Needs EC2 in a private subnet, which then needs NAT or paid interface endpoints for egress |
| AWS WAF | API Gateway throttling + Redis limits | ~USD 6–8/month of credits; optional later |
| AppSync | Strawberry in FastAPI | Not needed |
| AWS WAF CAPTCHA / Bot Control | Cloudflare Turnstile (free, external) | USD 6–16/month of credits |
| Virtual Waiting Room on AWS | Own Redis queue | Deploys ElastiCache and NAT Gateway |
| Cognito Plus threat protection, SMS verification | Pre sign-up Lambda + Turnstile + risk policy | No free tier / paid messages |
| Multi-AZ, multi-region | Single-AZ, one region | Cost; multi-region unsupported on the Free plan |

## Why API Gateway for the whole API

- Without it, CloudFront would reach EC2 over plain HTTP, and the managed CloudFront prefix list is
  shared by every distribution of every account, so anyone could point their own distribution at
  our instance (S-01).
- CloudFront → API Gateway uses HTTPS with the AWS certificate; API Gateway → EC2 uses a private VPC
  link resolved through Cloud Map. EC2 has no inbound rule from the internet. VPC links for HTTP
  APIs have no separate charge.
- The JWT authorizer on `/checkin` rejects invalid or expired tokens before invoking the Lambda; it
  does not check per-event permissions, so the Lambda checks `door_access`.
- Residual risk: the default `execute-api` URL is reachable without CloudFront; `X-Origin-Verify`
  blocks it. Removing the default endpoint requires a custom domain.
- Rejected alternatives (write ADRs): Lambda Function URL; CloudFront → EC2 directly; CloudFront VPC
  origins; ALB.

## Secrets

- **RDS-managed secret**: enable "Manage master credentials in AWS Secrets Manager". The master user
  is used once, by `scripts/bootstrap_db_roles.sql`, to create `ticketlab_migrator` and `ticketlab_app`.
- **`ticketlab/app`** (JSON, read only by EC2): `db_app_password`, `db_migrator_password`,
  `qr_signing_kid` and `qr_private_key` (Ed25519 PEM), `webhook_hmac_secrets` (list: current,
  previous), `rabbitmq_password`, `redis_password`, and from iteration 2 `turnstile_secret`,
  `admission_secret`, `dni_pepper` and `kyc_webhook_hmac_secrets` (list: current, previous).
  `jwt_dev_secret` is not in it: `Settings` refuses that value when `runtime=aws` (S-15). `dni_pepper` and
  `kyc_webhook_hmac_secrets` never go in `ticketlab/edge`: no Lambda needs them, and keeping the
  identity webhook secret apart from `webhook_hmac_secrets` means a leak of one cannot forge the
  other (S-29).
- **`ticketlab/edge`** (JSON, read by EC2 and by the internet-facing Lambdas): `origin_verify_secret`
  (list: current, previous), `qr_public_keys` (map `kid` → Ed25519 public PEM) and `identity_pepper`
  (also keys the log hashes such as `ip_hash`, `14-logging.md`). The split keeps the QR private key,
  the database passwords and the webhook secrets out of every Lambda: a compromised `checkin` function
  cannot forge tickets or reach the database.
- **Rotation**: webhook (payments and, from iteration 2, identity) and origin secrets rotate manually
  with two valid values during the switch; `dni_pepper` does not rotate, because `users.dni_hash` is
  a uniqueness key (a leak means every user verifies again, S-29);
  the QR key rotates by setting a new `qr_signing_kid` and private key in `ticketlab/app` and adding
  its public key to `qr_public_keys`, keeping the old one until every event signed with it has ended.
- **Developer machine**: IAM user `ticketlab-dev` with MFA and scoped permissions; keys only in
  `~/.aws/credentials` under profile `ticketlab`. Root account only for billing, with MFA, no access keys.
- `gitleaks` runs in pre-commit and CI.

## IAM roles

| Role | Permissions |
| --- | --- |
| `ticketlab-ec2` | `secretsmanager:GetSecretValue` on `ticketlab/app` and `ticketlab/edge`; S3 `GetObject`/`PutObject`/`DeleteObject` on `ticketlab-media-<account id>/posters/*` and `ticketlab-media-<account id>/tickets/*`; `events:PutEvents` on the bus; DynamoDB `Query`/`UpdateItem` on `notifications` and `PutItem`/`DeleteItem`/`Query` on `door_access`; `es:ESHttpGet`/`ESHttpPost` on the domain; `AmazonSSMManagedInstanceCore`; `servicediscovery:RegisterInstance` on its own service; `logs:CreateLogStream`/`logs:PutLogEvents` on `/ticketlab/ec2/*` only (no read, retention or delete actions) |
| `ticketlab-lambda-checkin` | `secretsmanager:GetSecretValue` on `ticketlab/edge`; DynamoDB `PutItem`/`GetItem` on `checkins`, `GetItem` on `door_access`; logs |
| `ticketlab-lambda-notifications` | SQS receive/delete/get-attributes on the queue; DynamoDB `PutItem` on `notifications`; logs |
| `ticketlab-lambda-indexer` | `es:ESHttpPut`/`ESHttpPost` on the domain; `sqs:SendMessage` on `ticketlab-indexer-dlq`; logs |
| `ticketlab-lambda-presignup` | `secretsmanager:GetSecretValue` on `ticketlab/edge` (for `identity_pepper`); DynamoDB `GetItem` on `identities`; logs |
| `ticketlab-lambda-postconfirm` | `secretsmanager:GetSecretValue` on `ticketlab/edge`; DynamoDB `PutItem` on `identities`; logs |
| `ticketlab-lambda-pretoken` | Logs only: it reads the user attributes from its event and calls nothing else |

## Cost guardrails

Approximate on-demand prices in `us-east-1`; confirm on each service's pricing page.

| Resource | If left on all month | Planned usage |
| --- | --- | --- |
| OpenSearch t3.small.search + 10 GB | ~USD 27 | Create Day 10, delete after recording the demo |
| EC2 t3.small | ~USD 15 | Running during working hours in week 2 |
| RDS db.t4g.micro + 20 GB | ~USD 14 | Stop when idle (AWS restarts it after 7 days) |
| Public IPv4 | ~USD 3.60 | Released when the instance is terminated |
| Secrets Manager (3) | ~USD 1.20 | Always |
| Cloud Map (1 instance) | ~USD 0.10 | Always |
| Lambda, DynamoDB, SQS, CloudFront, Cognito, EventBridge, API Gateway, S3, CloudWatch, SNS | under USD 1 | Always |

Day 8 first task: AWS Budgets alerts at USD 10 and USD 25. `infra/README.md` must contain teardown
steps for every resource.

## Deployment

- Base infrastructure through the console on the first pass, documented step by step in `infra/README.md`.
- Lambdas through AWS SAM (`lambdas/template.yaml`).
- EC2: `git pull` + `docker compose -f infra/compose.aws.yml up -d --build`, or a GitHub Action via SSM.
- Migrations run as `ticketlab_migrator` from a one-off container; the API never runs Alembic.
- Frontend: `npm run build`, `aws s3 sync dist/ s3://ticketlab-web-<account id> --delete`, CloudFront invalidation.
- Terraform or CDK is a later improvement, not part of the MVP.
