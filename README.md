
# AWS Resource Lifecycle Tracker

🚀 **WEBSITE LIVE :** [https://tracker.adityanair.tech](https://tracker.adityanair.tech)

## Quick Links

- [CloudFormation Deployment Guides](#cloudformation-deployment)

- [Local Development](#local-development)
- [Architecture](#architecture)
- [Features](#features)
- [Contributing](#contributing)

---

## Features

- Unified dashboard for all AWS resources
- Cost tracking (estimated monthly run-rate) and resource age insights
- Security findings: public S3 buckets, sensitive ports open to the internet, unencrypted EBS/RDS, old IAM access keys
- Automated alerts for forgotten or risky resources
- Scheduled or always-on deployment options
- Export to S3 for offline viewing
- Read-only IAM policy (safe by default)

---

## Demo

![Dashboard Screenshot](images/aws-resource-lifecycle-tracker-087.png)

---

## Requirements

- AWS account with sufficient read-only permissions
- Docker & Docker Compose
- Python 3.15+
- (For deployment) Ability to launch CloudFormation stacks

---

> Track every AWS resource. Know what's running, what's forgotten, and what's costing you money.

**open source · Self-hosted · AWS-native · Free tier compatible.**

🌐 [tracker.adityanair.tech](https://tracker.adityanair.tech) | ⭐ Star this repo if it helps you

---

## What It Does

A self-hosted tool that monitors your AWS account and gives you a unified view of every resource — when it was created, how long it has been running, its current state, its tags, and an estimated cost. Alerts you when something looks wrong.

---

## What It Tracks

| Resource | API Used | Coverage / Cost Honesty |
| --- | --- | --- |
| EC2 Instances | `describe_instances` | On-demand ap-south-1 rates; unknown types → $0 |
| EBS Volumes | `describe_volumes` | Monthly GB-prorated; unknown types → $0 |
| EBS Snapshots | `describe_snapshots` | $0.05/GB-month prorated |
| RDS Instances | `describe_db_instances` | On-demand rates; unknown classes → $0 |
| RDS Snapshots | `describe_db_snapshots` | Age-based placeholder |
| S3 Buckets | `list_buckets` + `get_bucket_tagging` | Cost N/A → tracked at $0 (Storage Lens required) |
| Elastic Load Balancers (ALB/NLB/GLB) | `describe_load_balancers` + `describe_tags` | ELBv2 only — classic ELB excluded; base hourly only, no LCU charges |
| NAT Gateways | `describe_nat_gateways` | Base hourly only, no data-processing $/GB |
| Elastic IPs | `describe_addresses` | Unassociated only billed; 1-hour $0.005 floor until duration accrues |
| Security Groups | `describe_security_groups` | $0; ENI-based in-use check, fail-closed on ENI errors |
| IAM Users | `list_users` + `get_access_key_last_used` | $0; inactivity via `last_activity_at` (migration 001), NULL = no alert |
| CloudWatch Alarms | `describe_alarms` | MetricAlarms only — composite alarms excluded; $0 |
| ECS Services | `list_clusters` + `list_services` + `describe_services` | Fargate vCPU/GB-hour model; EC2-backed cost shared by task fraction |
| EKS Clusters | `list_clusters` + `describe_cluster` + `describe_nodegroup` | $0.10/hr control plane + nodes at first listed instance type only |
| CloudFront Distributions | `list_distributions` + `list_tags_for_resource` | $0.01/day placeholder — not usage-based |
| VPCs | `describe_vpcs` | $0; no hourly charge |
| Subnets | `describe_subnets` | $0; no hourly charge |
| Route Tables | `describe_route_tables` | $0; main/associated/unassociated derived from associations |
| Internet Gateways | `describe_internet_gateways` | $0; attached/detached derived from VPC attachments |
| VPC Endpoints | `describe_vpc_endpoints` | Gateway type $0; Interface/GWLB ~$0.01/hr baseline, no data-processing $/GB |
| Lambda Functions | `list_functions` + `list_tags` | $0 run-rate (usage-based requests/GB-s not modelled) |
| DynamoDB Tables | `list_tables` + `describe_table` | $0 run-rate (usage-based, not modelled) |
| KMS Keys | `list_keys` + `describe_key` | $1/key-month; AWS-managed keys skipped |
| SQS Queues | `list_queues` + `get_queue_attributes` | $0 run-rate (usage-based, not modelled) |

> All cost figures are estimated monthly run-rates at directional on-demand approximations (ap-south-1). They exclude data transfer, Reserved Instances / Savings Plans, Spot pricing, and free-tier credits. Always confirm in AWS Cost Explorer.

---

## Architecture

```text
EventBridge (scheduled)
      |
      v
  EC2 t2/t3.micro
  +---------------------------+
  | Poller (Python + boto3)   |  --> AWS APIs (read-only)
  | Flask Dashboard           |  --> SQLite (/data, WAL)
  | Static Export Generator   |  --> S3 (snapshot)
  | manage.py CLI             |
  +---------------------------+
      |                |
      v                v
  SQLite volume     S3 Bucket
  (on EC2 disk)     latest/     <-- viewable when EC2 is OFF
                    archive/
```

> v3.0.0: the database is SQLite (DB schema v4, auto-created on startup; poller is the
> sole writer). There is no RDS dependency — the poller uploads a daily
> backup to `s3://<snapshot-bucket>/backups/lifecycle-YYYY-MM-DD.db`.
> Both CloudFormation templates deploy this same single-host topology.

---

## CloudFormation-Deployment

You can deploy AWS Resource Lifecycle Tracker in two ways:

### Always-On Mode

- The dashboard and poller run 24/7 (higher cost, instant access).
- See the full guide: [Always-On Deployment Guide](CloudFormation/always-on-docs.md)

### Scheduled Mode (Recommended for Cost Savings)

- The dashboard and poller run only on a schedule (e.g., twice a week), then automatically stop to minimize costs. Elastic IP keeps the dashboard URL stable.
- See the full guide: [Scheduled Deployment Guide](CloudFormation/scheduled-docs.md)

---
***Both guides include step-by-step instructions, screenshots, prerequisites, and cleanup steps.***

---

## Local Development

```bash
git clone https://github.com/ADITYANAIR01/aws-resource-lifecycle-tracker
cd aws-resource-lifecycle-tracker
cp .env.example .env
# Edit .env with your values
docker compose up --build
```

Open [localhost:5000](http://localhost:5000)

Health check: <http://localhost:5000/health>

**Run security tests:** `./run_tests.sh`

---

## Use alongside the official AWS MCP servers

The tracker and the official [AWS MCP servers](https://awslabs.github.io/mcp/) are complementary — run both in your MCP client (Claude Desktop, Cursor, …):

| Server | Answers from | Credentials |
|---|---|---|
| `awslabs.core-mcp-server` (official) | **Live AWS APIs now** (inventory, troubleshooting) | Your AWS profile (`AWS_PROFILE=tracker-readonly`) |
| `awslabs.cost-explorer-mcp-server` (official) | **Live billing data** | Same profile |
| `aws-resource-lifecycle-tracker` (this repo, `mcp_server/`) | **History**: age-in-state, snapshot trends, fired alerts, forgotten resources, run-rate vs actuals | None — reads the tracker SQLite DB read-only |

The poller itself honours the standard AWS credential chain — including
`AWS_PROFILE` (e.g. an SSO profile or a dedicated read-only user) — so one
profile can serve both the poller (local run) and the official MCP servers.
In the EC2 deployment the poller uses its instance role instead; your MCP
client only ever needs the profile on your own machine.

Ready-made client config: [`mcp_server/mcp.json.example`](mcp_server/mcp.json.example)
(adjust paths/profile). The tracker deployment modes are unchanged —
always-on or scheduled EC2 — and the MCP server simply reads a local copy
of `lifecycle.db` (sync the S3 backup object `backups/lifecycle-YYYY-MM-DD.db`
to your machine for scheduled mode).

Security note: give the official MCP servers the same **read-only** profile
you'd give the tracker; never a write-capable/admin profile.

---

## 👨‍💻 Author

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for security rules, local setup, and PR guidelines.

---

Aditya Nair

- GitHub: [@ADITYANAIR01](https://github.com/ADITYANAIR01)
- LinkedIn: [linkedin.com/in/adityanair001](https://www.linkedin.com/in/adityanair001)

### License

- [MIT LICENSE](LICENSE)

- Built by [Aditya Nair](https://www.adityanair.tech)
