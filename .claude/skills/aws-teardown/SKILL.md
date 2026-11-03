---
name: aws-teardown
description: Stop or delete the TicketLab AWS resources that consume Free plan credits after a demo or at the end of a work session, following infra/README.md, with confirmation for every action.
argument-hint: "[pause | full]"
disable-model-invocation: true
---

# AWS Teardown

Mode: $ARGUMENTS (`pause` stops what can be stopped and deletes the most expensive item; `full` removes everything).

1. `date -u`, then list what exists with read-only commands filtered by tag `project=ticketlab`.
2. Show the plan before acting, ordered by credit burn (see Cost guardrails in `docs/spec/08-aws.md`):
   - `pause`: delete the OpenSearch domain (recreated on demand), stop EC2, stop RDS (note that AWS restarts it after 7 days), keep S3, DynamoDB, Cognito, Lambdas, the secrets, log groups, alarms and the SNS topic (they stay inside the free allowances).
   - `full`: everything in reverse order of `infra/README.md`, including EBS volumes, snapshots, released public IPv4, CloudFront, API Gateway, VPC link, Cloud Map, Secrets Manager (scheduled deletion), CloudWatch alarms and metric filters, the SNS topic `ticketlab-alerts` and its subscription, log groups (`/ticketlab/*` and `/aws/lambda/*`).
3. Each delete or stop command asks for confirmation; wait for a yes per resource. Never use `--force` bucket removal; empty buckets explicitly after the user confirms.
4. Verify with read-only commands that nothing tagged `project=ticketlab` still bills (instances, volumes, addresses, domains, DB instances).
5. Remind the user to check the Billing console for remaining credits.

Report: stopped, deleted, kept (and why), and anything that could not be verified.
