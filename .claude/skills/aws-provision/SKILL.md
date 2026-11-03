---
name: aws-provision
description: Guided, confirm-every-write procedure for one AWS step of TicketLab week 2 (budgets, alerts, VPC, RDS, S3, Cognito, EC2, logs, API Gateway, CloudFront, Lambdas, OpenSearch), staying inside the AWS Free account plan.
argument-hint: "[step, e.g. budgets | alerts | vpc | rds | s3 | cognito | logs | ec2 | entry | lambdas | events | opensearch | spa | alarms]"
disable-model-invocation: true
---

# AWS Provision

Step: $ARGUMENTS

## Gate (stop if any item fails)

1. `date -u`. Confirm with the user, from the Billing console, the account plan (must be Free account plan), remaining credits and plan end date. Never upgrade the plan; if a step needs the Paid plan, stop and report.
2. Budgets alerts at USD 10 and USD 25 exist (they are the first step of Day 8).
3. Delegate to `aws-cost-guard-agent` for this step and include its verdict. Blocked means stop.
4. AWS CLI uses the `ticketlab` profile and region `us-east-1`; never the root account; never print credentials. If credentials are missing or expired, follow the global `signing-in-to-aws` skill for that profile (ask before running `aws login`).
5. Cross-check the plan with `aws freetier get-account-plan-state` (read-only), following only `references/free-tier.md` of the global `aws-billing-and-cost-management` skill. Never its Cost Explorer, CUR, Savings Plans or Reserved Instances references; never `aws ce`.

## Procedure

1. Read the matching row in `docs/spec/08-aws.md` and the day in `09-roadmap.md`.
2. Pre-checks: read-only commands that show the current state (`describe-*`, `list-*`, `get-*`).
3. Global skills per step, technique only (scope stays in `08-aws.md`): IAM roles, instance profiles and bucket policies with `aws-iam` (least privilege, `aws:SourceArn`/`aws:SourceAccount` on service trust policies); CloudWatch alarms, log retention and CloudTrail with `aws-observability`; Lambdas, API Gateway and EventBridge with `aws-serverless`.
4. Execution: present each write command (or console step) with what it creates and its Free plan status, and wait for the user's yes. Every AWS command asks for confirmation by settings design; never batch several writes behind one approval. Tag every resource `project=ticketlab`.
5. Post-checks: read-only commands proving the result (for example SG inbound rules, Block Public Access, IMDSv2 required, `rds.force_ssl=1`).
6. Documentation: append the console or CLI steps to `infra/README.md`, together with the matching teardown step.
7. Logging and alerting steps (`docs/spec/14-logging.md`): `alerts` creates the SNS topic `ticketlab-alerts`, its policy and the email subscription (the user confirms the email); `logs` creates every `/ticketlab/*` log group with 14-day retention before `ec2`; `alarms` creates the 3 metric filters and 6 alarms after `events`, then sends one test notification (`aws cloudwatch set-alarm-state`, asked first). Before `alarms`, count existing alarms and custom metrics: both must stay at 10 or fewer. CloudTrail: only check that event history is available; never create a trail or a bucket for logs.
8. Step `cognito` (`08-aws.md`, F0 in `04-flows.md`): Essentials feature plan; app client with allowed OAuth scopes `openid email` only (never `aws.cognito.signin.user.admin`), token revocation enabled, callback and sign-out URLs on the CloudFront domain; `pre_signup` and `post_confirmation` triggers and `pre_token` as pre token generation trigger with event version `V2_0`; the `ticketlab/edge` secret exists first. Post-check: decode one test access token and confirm `email` and `email_verified` are present and the scope is `openid email`.
9. Step `opensearch`: after the domain is active, create the `events` index from `lambdas/search_indexer/mapping.json` (the indexer never creates it). Step `entry`: API Gateway `$default` stage, CloudFront API behaviours with the managed `CachingDisabled` and `AllViewerExceptHostHeader` policies, the SPA rewrite CloudFront Function on the default behaviour only and no custom error responses. Never set Lambda reserved concurrency.
   **AWS verifications.** Run every check of "AWS verifications (Day 9)" in `docs/spec/09-roadmap.md` that belongs to this step (V-01..V-04 in `entry`, V-05 in `lambdas`). For each: the read-only check first, then the pass condition, then, only if it fails, the decided fallback (each write confirmed, spec and ADR updated in the same change). Write the date and result in that table's Result column and in `infra/README.md`. Never loosen a control to make a check pass.
10. Step `lambdas` or `entry`: after the first deploy of each function, invoke it once cold and record the `Init Duration` from the `REPORT` log line in `infra/README.md` (R-04 in `docs/spec/13-runtime.md`). Above 1 s, report it.

## Never

CloudTrail trails or S3 buckets for logs, SNS subscriptions other than the owner's email, log groups with "Never expire", NAT Gateway, ALB, Amazon MQ, ElastiCache, OpenSearch Serverless, Lambda@Edge, WAF, Multi-AZ, multi-region, IAM access keys for the root user, public RDS, SSH open to the internet, `aws ce` calls.

## Report

What was created (ARN or id), Free plan status, credit impact estimate, verification output summary, teardown step added.
