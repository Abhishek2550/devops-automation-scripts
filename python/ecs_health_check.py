#!/usr/bin/env python3
"""
ecs_health_check.py
ECS Service Health Monitor with CloudWatch Metrics & Auto-Rollback

Purpose:
    Continuously monitors ECS services across environments. Publishes
    custom CloudWatch metrics (task health, deployment status) and
    triggers SNS alerts or auto-rollback when thresholds are breached.

Author : Abhishek Hampiholi
Usage  : python3 ecs_health_check.py --cluster <name> --service <name> [--watch]
"""

import argparse
import json
import logging
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import boto3
from botocore.exceptions import BotoCoreError, ClientError

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

# ── Config ────────────────────────────────────────────────────────────────────
DEFAULT_REGION        = "ap-south-1"
CW_NAMESPACE          = "Custom/ECS"
WATCH_INTERVAL_SEC    = 60
MAX_UNHEALTHY_CYCLES  = 3   # consecutive unhealthy polls before alert/rollback
HEALTHY_THRESHOLD     = 1.0  # running/desired ratio considered healthy


# ── Data classes ──────────────────────────────────────────────────────────────
@dataclass
class ServiceStatus:
    cluster:       str
    service:       str
    desired:       int
    running:       int
    pending:       int
    status:        str
    task_def:      str
    deployments:   list = field(default_factory=list)
    timestamp:     datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def health_ratio(self) -> float:
        return self.running / self.desired if self.desired > 0 else 0.0

    @property
    def is_healthy(self) -> bool:
        return self.health_ratio >= HEALTHY_THRESHOLD and self.pending == 0

    @property
    def active_deployment(self) -> Optional[dict]:
        for d in self.deployments:
            if d.get("status") == "PRIMARY":
                return d
        return None


# ── AWS clients ───────────────────────────────────────────────────────────────
class AWSClients:
    def __init__(self, region: str):
        self.region = region
        self.ecs = boto3.client("ecs",            region_name=region)
        self.cw  = boto3.client("cloudwatch",     region_name=region)
        self.sns = boto3.client("sns",            region_name=region)


# ── ECS operations ────────────────────────────────────────────────────────────
def describe_service(clients: AWSClients, cluster: str, service: str) -> ServiceStatus:
    try:
        resp = clients.ecs.describe_services(cluster=cluster, services=[service])
        if not resp["services"]:
            raise ValueError(f"Service '{service}' not found in cluster '{cluster}'")

        svc = resp["services"][0]
        return ServiceStatus(
            cluster=cluster,
            service=service,
            desired=svc["desiredCount"],
            running=svc["runningCount"],
            pending=svc["pendingCount"],
            status=svc["status"],
            task_def=svc["taskDefinition"],
            deployments=svc.get("deployments", []),
        )
    except (BotoCoreError, ClientError) as e:
        log.error(f"Failed to describe service: {e}")
        raise


def list_task_arns(clients: AWSClients, cluster: str, service: str) -> list[str]:
    paginator = clients.ecs.get_paginator("list_tasks")
    arns = []
    for page in paginator.paginate(cluster=cluster, serviceName=service):
        arns.extend(page["taskArns"])
    return arns


def describe_tasks(clients: AWSClients, cluster: str, task_arns: list[str]) -> list[dict]:
    if not task_arns:
        return []
    resp = clients.ecs.describe_tasks(cluster=cluster, tasks=task_arns[:100])
    return resp.get("tasks", [])


def get_previous_task_def(clients: AWSClients, cluster: str, service: str) -> Optional[str]:
    """Returns the task def from the most recent non-PRIMARY deployment (for rollback)."""
    try:
        resp = clients.ecs.describe_services(cluster=cluster, services=[service])
        deployments = resp["services"][0].get("deployments", [])
        for d in deployments:
            if d.get("status") == "ACTIVE":
                return d.get("taskDefinition")
    except (BotoCoreError, ClientError):
        pass
    return None


def rollback_service(clients: AWSClients, cluster: str, service: str, task_def: str):
    log.warning(f"⏪ Rolling back {service} → {task_def}")
    clients.ecs.update_service(
        cluster=cluster,
        service=service,
        taskDefinition=task_def,
        forceNewDeployment=True,
    )
    log.info("Rollback update sent to ECS")


# ── CloudWatch metrics ────────────────────────────────────────────────────────
def publish_metrics(clients: AWSClients, status: ServiceStatus):
    dimensions = [
        {"Name": "ClusterName", "Value": status.cluster},
        {"Name": "ServiceName", "Value": status.service},
    ]

    metric_data = [
        {
            "MetricName": "HealthyTaskRatio",
            "Dimensions": dimensions,
            "Value": status.health_ratio,
            "Unit": "None",
            "Timestamp": status.timestamp,
        },
        {
            "MetricName": "RunningTaskCount",
            "Dimensions": dimensions,
            "Value": float(status.running),
            "Unit": "Count",
            "Timestamp": status.timestamp,
        },
        {
            "MetricName": "PendingTaskCount",
            "Dimensions": dimensions,
            "Value": float(status.pending),
            "Unit": "Count",
            "Timestamp": status.timestamp,
        },
        {
            "MetricName": "DesiredTaskCount",
            "Dimensions": dimensions,
            "Value": float(status.desired),
            "Unit": "Count",
            "Timestamp": status.timestamp,
        },
        {
            "MetricName": "ServiceHealthy",
            "Dimensions": dimensions,
            "Value": 1.0 if status.is_healthy else 0.0,
            "Unit": "None",
            "Timestamp": status.timestamp,
        },
    ]

    try:
        clients.cw.put_metric_data(Namespace=CW_NAMESPACE, MetricData=metric_data)
        log.debug(f"Published {len(metric_data)} metrics to CloudWatch namespace {CW_NAMESPACE}")
    except (BotoCoreError, ClientError) as e:
        log.error(f"Failed to publish CloudWatch metrics: {e}")


# ── SNS alerting ──────────────────────────────────────────────────────────────
def send_alert(clients: AWSClients, topic_arn: str, status: ServiceStatus, reason: str):
    if not topic_arn:
        return

    subject = f"[ECS ALERT] {status.service} unhealthy in {status.cluster}"
    message = {
        "alert": "ECS Service Unhealthy",
        "cluster": status.cluster,
        "service": status.service,
        "reason": reason,
        "running": status.running,
        "desired": status.desired,
        "pending": status.pending,
        "health_ratio": f"{status.health_ratio:.2%}",
        "task_definition": status.task_def,
        "timestamp": status.timestamp.isoformat(),
    }

    try:
        clients.sns.publish(
            TopicArn=topic_arn,
            Subject=subject,
            Message=json.dumps(message, indent=2),
        )
        log.info(f"SNS alert sent to {topic_arn}")
    except (BotoCoreError, ClientError) as e:
        log.error(f"Failed to send SNS alert: {e}")


# ── Print status ──────────────────────────────────────────────────────────────
def print_status(status: ServiceStatus):
    health_icon = "✅" if status.is_healthy else "🔴"
    log.info(
        f"{health_icon} {status.cluster}/{status.service} | "
        f"running={status.running}/{status.desired} | "
        f"pending={status.pending} | "
        f"ratio={status.health_ratio:.0%} | "
        f"status={status.status}"
    )

    deployment = status.active_deployment
    if deployment:
        roll_pct = (
            deployment.get("runningCount", 0) / deployment.get("desiredCount", 1) * 100
            if deployment.get("desiredCount", 0) > 0
            else 0
        )
        log.info(f"   Deployment: {deployment.get('status')} | rollout {roll_pct:.0f}%")


# ── One-shot check ────────────────────────────────────────────────────────────
def run_check(
    clients: AWSClients,
    cluster: str,
    service: str,
    topic_arn: str = "",
    auto_rollback: bool = False,
) -> ServiceStatus:
    status = describe_service(clients, cluster, service)
    print_status(status)
    publish_metrics(clients, status)
    return status


# ── Continuous watch mode ─────────────────────────────────────────────────────
def watch_loop(
    clients: AWSClients,
    cluster: str,
    service: str,
    topic_arn: str = "",
    auto_rollback: bool = False,
):
    log.info(f"👁  Watching {cluster}/{service} every {WATCH_INTERVAL_SEC}s")
    unhealthy_count = 0

    while True:
        try:
            status = run_check(clients, cluster, service, topic_arn, auto_rollback)

            if not status.is_healthy:
                unhealthy_count += 1
                log.warning(f"Unhealthy cycle {unhealthy_count}/{MAX_UNHEALTHY_CYCLES}")

                if unhealthy_count >= MAX_UNHEALTHY_CYCLES:
                    reason = (
                        f"running={status.running}/{status.desired}, "
                        f"pending={status.pending} for {unhealthy_count} consecutive cycles"
                    )
                    send_alert(clients, topic_arn, status, reason)

                    if auto_rollback:
                        prev_def = get_previous_task_def(clients, cluster, service)
                        if prev_def:
                            rollback_service(clients, cluster, service, prev_def)
                        else:
                            log.error("No previous task def found — cannot rollback")

                    unhealthy_count = 0  # reset after action
            else:
                if unhealthy_count > 0:
                    log.info("Service recovered — resetting unhealthy counter")
                unhealthy_count = 0

        except Exception as e:
            log.error(f"Check failed: {e}")

        time.sleep(WATCH_INTERVAL_SEC)


# ── CLI ───────────────────────────────────────────────────────────────────────
def parse_args():
    parser = argparse.ArgumentParser(
        description="ECS Service Health Monitor with CloudWatch & Auto-Rollback"
    )
    parser.add_argument("--cluster",       required=True,  help="ECS cluster name")
    parser.add_argument("--service",       required=True,  help="ECS service name")
    parser.add_argument("--region",        default=DEFAULT_REGION)
    parser.add_argument("--topic-arn",     default="",     help="SNS topic ARN for alerts")
    parser.add_argument("--auto-rollback", action="store_true", help="Auto-rollback on failure")
    parser.add_argument("--watch",         action="store_true", help="Continuous watch mode")
    parser.add_argument("--debug",         action="store_true", help="Enable debug logging")
    return parser.parse_args()


def main():
    args = parse_args()
    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    clients = AWSClients(region=args.region)

    if args.watch:
        watch_loop(
            clients,
            cluster=args.cluster,
            service=args.service,
            topic_arn=args.topic_arn,
            auto_rollback=args.auto_rollback,
        )
    else:
        status = run_check(
            clients,
            cluster=args.cluster,
            service=args.service,
            topic_arn=args.topic_arn,
            auto_rollback=args.auto_rollback,
        )
        sys.exit(0 if status.is_healthy else 1)


if __name__ == "__main__":
    main()
