# DevOps Automation Scripts

Production-grade automation scripts used in real-world AWS infrastructure for fintech payment platforms processing millions of daily transactions.

## Overview

This repository contains operational automation scripts across Bash, Python, Ansible, and Jenkins Groovy — built and maintained across PCI-DSS payment gateway environments (ECS Fargate, EKS) with multi-environment CI/CD pipelines.

---

## Repository Structure

```
devops-automation-scripts/
├── bash/
│   ├── jenkins-cleanup.sh      # Jenkins workspace & artifact cleanup (prevents disk exhaustion)
│   ├── docker-prune.sh         # Docker system prune with safety checks and protected tag rules
│   └── deploy.sh               # ECS deployment with health check & auto-rollback
│
├── python/
│   ├── ecs_health_check.py     # ECS service health monitor → CloudWatch metrics + SNS alerts
│   ├── ecr_cleanup.py          # ECR image lifecycle cleanup (cost optimization)
│   └── cloudwatch_metrics.py   # Custom CloudWatch metrics publisher (disk, memory, Docker, Jenkins)
│
├── ansible/
│   └── server-provisioning.yml # EC2 server provisioning (Java, Nginx, OS hardening, log rotation)
│
└── jenkins/
    └── Jenkinsfile             # Full CI/CD pipeline (Maven → SonarQube → Trivy → ECR → ECS deploy)
```

---

## Scripts

### Bash

#### `jenkins-cleanup.sh`
Prevents Jenkins master disk exhaustion — the single most common cause of CI outages on self-managed Jenkins.

**What it does:**
- Removes stale workspaces older than N days
- Cleans old build logs
- Prunes Maven SNAPSHOT cache (preserves release artifacts)
- Clears NPM cache
- Publishes Slack alerts when disk exceeds threshold
- Switches to aggressive cleanup mode when disk is critical (>90%)

**Usage:**
```bash
# Normal run
bash jenkins-cleanup.sh

# Preview without deleting
bash jenkins-cleanup.sh --dry-run

# Cron (nightly at 2am)
0 2 * * * /opt/scripts/jenkins-cleanup.sh >> /var/log/jenkins-cleanup.log 2>&1
```

**Environment variables:**
| Variable | Description | Default |
|---|---|---|
| `JENKINS_HOME` | Jenkins home directory | `/var/lib/jenkins` |
| `SLACK_WEBHOOK` | Slack webhook URL for alerts | _(optional)_ |

---

#### `docker-prune.sh`
Safe Docker system prune with protected tag rules — prevents accidental removal of production images.

**What it does:**
- Removes stopped containers, dangling images, unused volumes, build cache
- Skips images tagged as `prod`, `production`, `stable`, `latest`, `release`
- Validates Docker daemon health before running
- Aborts if containers are in `restarting` state (indicates a live incident)
- Reports disk freed before/after

**Usage:**
```bash
bash docker-prune.sh
bash docker-prune.sh --dry-run          # Preview
bash docker-prune.sh --force            # Override safety checks
```

---

#### `deploy.sh`
ECS deployment wrapper with pre-flight validation, health checking, and auto-rollback.

**What it does:**
- Validates ECR image exists before deploying
- Registers new ECS task definition with updated image
- Updates ECS service
- Polls ECS until running == desired (configurable retries)
- Auto-rolls back to previous task definition on health check failure
- Sends Slack notifications at each stage

**Usage:**
```bash
bash deploy.sh \
  --env prod \
  --service payment-service \
  --image 123456789.dkr.ecr.ap-south-1.amazonaws.com/payment-service:main-42-a1b2c3d

# Disable rollback
bash deploy.sh --env staging --service user-service --image <uri> --no-rollback
```

**Prerequisites:** AWS CLI, jq, IAM permissions for `ecs:UpdateService`, `ecs:DescribeServices`, `ecs:RegisterTaskDefinition`

---

### Python

#### `ecs_health_check.py`
Monitors ECS service health and publishes custom CloudWatch metrics. Supports continuous watch mode with auto-rollback.

**Features:**
- Tracks `running/desired` task ratio per service
- Publishes 5 custom CloudWatch metrics per service (HealthyTaskRatio, RunningCount, PendingCount, DesiredCount, ServiceHealthy)
- SNS alerting after N consecutive unhealthy cycles
- Auto-rollback to previous task definition on sustained unhealthy state

**Usage:**
```bash
# One-time check
python3 ecs_health_check.py --cluster my-cluster --service payment-service

# Continuous watch with alerting and auto-rollback
python3 ecs_health_check.py \
  --cluster prod-cluster \
  --service payment-service \
  --topic-arn arn:aws:sns:ap-south-1:123456789:alerts \
  --auto-rollback \
  --watch

# Exit code: 0 = healthy, 1 = unhealthy (useful in CI pipelines)
```

**CloudWatch metrics published (namespace: `Custom/ECS`):**

| Metric | Unit | Description |
|---|---|---|
| `HealthyTaskRatio` | None | running/desired ratio |
| `RunningTaskCount` | Count | Currently running tasks |
| `PendingTaskCount` | Count | Tasks pending scheduling |
| `DesiredTaskCount` | Count | Target task count |
| `ServiceHealthy` | None | 1 = healthy, 0 = unhealthy |

---

#### `ecr_cleanup.py`
Removes old ECR images to reduce storage costs. Implements keep-N policy with protected tag rules.

**Features:**
- Keeps N most recent images per repository (configurable)
- Never deletes images tagged as `prod`, `production`, `stable`, `latest`, or matching `v*.*.*` semver
- Reports estimated monthly savings in USD
- Publishes cleanup metrics to CloudWatch
- Dry-run mode for safe preview

**Usage:**
```bash
# Preview (no deletions)
python3 ecr_cleanup.py --dry-run --keep 10

# Clean all repos, keep 10 images each
python3 ecr_cleanup.py --keep 10

# Clean specific repo
python3 ecr_cleanup.py --repo payment-service --keep 5

# Cron (weekly on Sunday at 1am)
0 1 * * 0 python3 /opt/scripts/ecr_cleanup.py --keep 10 >> /var/log/ecr-cleanup.log 2>&1
```

**Example output:**
```
ECR Cleanup | region=ap-south-1 | keep=10 | dry-run=False
── payment-service ──
  Total images: 47
  PROTECTED  : Image(prod | 2024-01-15 | 312.4MB)
  KEEP [1/10]: Image(main-120 | 2024-01-14 | 310.1MB)
  DELETE     : Image(main-108 | 2024-01-07 | 308.9MB)
  Deleted: 35 | Freed: 10,811.5 MB | Est. savings: $0.1056/month
═══════════════════════════════════════════════════════
  Repositories processed : 8
  Images deleted         : 218
  Storage freed          : 67.3 GB
  Est. monthly savings   : $6.73 USD
  💰 Annual savings estimate: $80.76 USD
```

---

#### `cloudwatch_metrics.py`
Publishes system-level metrics not covered by the default CloudWatch agent.

**Metrics published (namespace: `Custom/Infrastructure`):**

| Metric | Description |
|---|---|
| `DiskUsagePercent` | Per mount point (/, /var/lib/jenkins, /var/lib/docker) |
| `DiskFreeGB` | Free disk per mount point |
| `DockerRunningContainers` | Number of running Docker containers |
| `DockerImagesDiskUsage` | Total Docker image disk usage |
| `JenkinsWorkspaceCount` | Number of Jenkins workspaces |
| `JenkinsWorkspaceSizeGB` | Total Jenkins workspace disk usage |
| `MemoryUsagePercent` | System memory usage |
| `MemoryAvailableGB` | Available system memory |

**Usage:**
```bash
# Run once
python3 cloudwatch_metrics.py --env prod --once

# Continuous collection every 60s
python3 cloudwatch_metrics.py --env prod

# Systemd service (recommended for production)
# See: /etc/systemd/system/cloudwatch-metrics.service
```

---

### Ansible

#### `server-provisioning.yml`
Idempotent playbook for EC2 server provisioning across Dev/Staging environments.

**Provisions:**
- Base packages (curl, git, htop, jq, awscli, chrony)
- Java 17 (Amazon Corretto) with JAVA_HOME
- Nginx with templated virtual host configs
- Application user with locked-down permissions and deploy SSH key
- OS security hardening (SSH config, UFW firewall, fail2ban)
- Logrotate for application and Nginx logs

**Usage:**
```bash
# Provision dev servers
ansible-playbook server-provisioning.yml \
  -i inventory/dev.ini \
  -e env=dev \
  --tags base,java,nginx

# Staging with all roles
ansible-playbook server-provisioning.yml \
  -i inventory/staging.ini \
  -e env=staging

# Dry run
ansible-playbook server-provisioning.yml -i inventory/dev.ini -e env=dev --check
```

---

### Jenkins

#### `Jenkinsfile`
Full declarative CI/CD pipeline for Java microservices — Maven → SonarQube → GitLeaks → Trivy → Nexus → Docker → ECR → ECS deploy.

**Pipeline stages:**
1. **Checkout** — git metadata capture, Slack start notification
2. **Build** — Maven build with test execution, JaCoCo coverage (80% minimum)
3. **SonarQube** — code quality analysis + quality gate enforcement
4. **Secret Scan** — GitLeaks secret detection across entire repo history
5. **Docker Build** — multi-stage build with build args (commit hash, build number)
6. **Trivy** — container image scan, blocks on HIGH/CRITICAL CVEs
7. **Nexus Publish** — artifact publish on develop/staging/main branches
8. **ECR Push** — authenticated push with versioned + latest tags
9. **Deploy** — ECS deployment with production manual approval gate

---

## Prerequisites

```bash
# Python scripts
pip install boto3

# AWS credentials
export AWS_ACCESS_KEY_ID=...
export AWS_SECRET_ACCESS_KEY=...
export AWS_DEFAULT_REGION=ap-south-1

# Or use IAM instance role (recommended for EC2)
```

---

## IAM Permissions Required

**Minimum IAM policy for ECS scripts:**
```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "ecs:DescribeServices",
        "ecs:DescribeTasks",
        "ecs:ListTasks",
        "ecs:UpdateService",
        "ecs:RegisterTaskDefinition",
        "ecs:DescribeTaskDefinition",
        "ecr:DescribeImages",
        "ecr:BatchDeleteImage",
        "ecr:DescribeRepositories",
        "cloudwatch:PutMetricData",
        "sns:Publish"
      ],
      "Resource": "*"
    }
  ]
}
```

---

## Author

**Abhishek Hampiholi** — DevOps Engineer  
[LinkedIn](https://linkedin.com/in/abhishek-hampiholi) · [GitHub](https://github.com/Abhishek2550)
