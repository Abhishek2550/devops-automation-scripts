#!/usr/bin/env python3
"""
cloudwatch_metrics.py
Custom CloudWatch Metrics Publisher — Infrastructure Health Dashboard

Purpose:
    Collects system-level and application-level metrics not covered by
    default CloudWatch agents (disk I/O patterns, JVM heap, Kafka lag,
    deployment frequency) and publishes them as custom CloudWatch metrics
    for Grafana dashboards and alerting.

Author : Abhishek Hampiholi
Usage  : python3 cloudwatch_metrics.py --env prod [--once]
"""

import argparse
import json
import logging
import os
import platform
import shutil
import subprocess
import time
from datetime import datetime, timezone
from typing import Any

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
DEFAULT_REGION    = "ap-south-1"
DEFAULT_INTERVAL  = 60          # seconds between metric pushes
CW_NAMESPACE      = "Custom/Infrastructure"

# Disk paths to monitor (extend as needed)
MONITORED_DISKS = ["/", "/var/lib/jenkins", "/var/lib/docker"]


# ── Metric helpers ────────────────────────────────────────────────────────────
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def run_cmd(cmd: list[str]) -> str:
    try:
        return subprocess.check_output(cmd, stderr=subprocess.DEVNULL, text=True).strip()
    except subprocess.CalledProcessError:
        return ""


# ── Collectors ────────────────────────────────────────────────────────────────
def collect_disk_metrics(env: str) -> list[dict]:
    """Disk usage % per mount point."""
    metrics = []
    for path in MONITORED_DISKS:
        if not os.path.exists(path):
            continue
        total, used, free = shutil.disk_usage(path)
        usage_pct = (used / total) * 100 if total > 0 else 0
        metrics.append({
            "MetricName": "DiskUsagePercent",
            "Dimensions": [
                {"Name": "Environment", "Value": env},
                {"Name": "MountPoint",  "Value": path},
                {"Name": "Host",        "Value": platform.node()},
            ],
            "Value":     round(usage_pct, 2),
            "Unit":      "Percent",
            "Timestamp": now_utc(),
        })
        metrics.append({
            "MetricName": "DiskFreeGB",
            "Dimensions": [
                {"Name": "Environment", "Value": env},
                {"Name": "MountPoint",  "Value": path},
            ],
            "Value":     round(free / (1024 ** 3), 2),
            "Unit":      "Gigabytes",
            "Timestamp": now_utc(),
        })
    return metrics


def collect_docker_metrics(env: str) -> list[dict]:
    """Running containers count and Docker disk usage."""
    metrics = []
    try:
        container_count = int(
            run_cmd(["docker", "ps", "-q"]).count("\n") + 1
            if run_cmd(["docker", "ps", "-q"])
            else 0
        )
        metrics.append({
            "MetricName": "DockerRunningContainers",
            "Dimensions": [
                {"Name": "Environment", "Value": env},
                {"Name": "Host",        "Value": platform.node()},
            ],
            "Value":     float(container_count),
            "Unit":      "Count",
            "Timestamp": now_utc(),
        })

        # Docker system df total size
        df_out = run_cmd(["docker", "system", "df", "--format", "{{json .}}"])
        if df_out:
            for line in df_out.splitlines():
                try:
                    entry = json.loads(line)
                    if entry.get("Type") == "Images":
                        size_str = entry.get("Size", "0B")
                        metrics.append({
                            "MetricName": "DockerImagesDiskUsage",
                            "Dimensions": [{"Name": "Environment", "Value": env}],
                            "Value":     _parse_size_to_gb(size_str),
                            "Unit":      "Gigabytes",
                            "Timestamp": now_utc(),
                        })
                except json.JSONDecodeError:
                    pass
    except Exception as e:
        log.debug(f"Docker metrics collection failed: {e}")
    return metrics


def collect_jenkins_metrics(env: str, jenkins_home: str = "/var/lib/jenkins") -> list[dict]:
    """Jenkins workspace and queue depth metrics."""
    metrics = []
    if not os.path.isdir(jenkins_home):
        return metrics

    workspace_dir = os.path.join(jenkins_home, "workspace")
    if os.path.isdir(workspace_dir):
        workspace_count = len(os.listdir(workspace_dir))
        try:
            total, _, _ = shutil.disk_usage(workspace_dir)
            workspace_size_gb = total / (1024 ** 3)
        except OSError:
            workspace_size_gb = 0.0

        metrics += [
            {
                "MetricName": "JenkinsWorkspaceCount",
                "Dimensions": [{"Name": "Environment", "Value": env}],
                "Value":     float(workspace_count),
                "Unit":      "Count",
                "Timestamp": now_utc(),
            },
            {
                "MetricName": "JenkinsWorkspaceSizeGB",
                "Dimensions": [{"Name": "Environment", "Value": env}],
                "Value":     round(workspace_size_gb, 3),
                "Unit":      "Gigabytes",
                "Timestamp": now_utc(),
            },
        ]
    return metrics


def collect_memory_metrics(env: str) -> list[dict]:
    """System memory usage."""
    metrics = []
    try:
        mem_info = {}
        with open("/proc/meminfo") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    mem_info[parts[0].rstrip(":")] = int(parts[1])

        total_kb    = mem_info.get("MemTotal", 0)
        available_kb = mem_info.get("MemAvailable", 0)
        used_kb     = total_kb - available_kb
        usage_pct   = (used_kb / total_kb * 100) if total_kb > 0 else 0

        metrics += [
            {
                "MetricName": "MemoryUsagePercent",
                "Dimensions": [
                    {"Name": "Environment", "Value": env},
                    {"Name": "Host",        "Value": platform.node()},
                ],
                "Value":     round(usage_pct, 2),
                "Unit":      "Percent",
                "Timestamp": now_utc(),
            },
            {
                "MetricName": "MemoryAvailableGB",
                "Dimensions": [{"Name": "Environment", "Value": env}],
                "Value":     round(available_kb / (1024 ** 2), 3),
                "Unit":      "Gigabytes",
                "Timestamp": now_utc(),
            },
        ]
    except Exception as e:
        log.debug(f"Memory metrics failed: {e}")
    return metrics


def _parse_size_to_gb(size_str: str) -> float:
    """Convert Docker size string (e.g. '2.3GB', '450MB') to GB float."""
    size_str = size_str.strip().upper()
    try:
        if size_str.endswith("GB"):
            return float(size_str[:-2])
        if size_str.endswith("MB"):
            return float(size_str[:-2]) / 1024
        if size_str.endswith("KB"):
            return float(size_str[:-2]) / (1024 ** 2)
        if size_str.endswith("B"):
            return float(size_str[:-1]) / (1024 ** 3)
    except ValueError:
        pass
    return 0.0


# ── Publisher ─────────────────────────────────────────────────────────────────
def publish_metrics(cw_client, namespace: str, metrics: list[dict]):
    if not metrics:
        return

    # Batch in groups of 20 (CloudWatch API limit)
    for i in range(0, len(metrics), 20):
        batch = metrics[i:i+20]
        try:
            cw_client.put_metric_data(Namespace=namespace, MetricData=batch)
            log.debug(f"Published {len(batch)} metrics")
        except (BotoCoreError, ClientError) as e:
            log.error(f"Failed to publish metrics batch: {e}")


# ── Main loop ─────────────────────────────────────────────────────────────────
def collect_all(env: str) -> list[dict]:
    metrics = []
    metrics += collect_disk_metrics(env)
    metrics += collect_docker_metrics(env)
    metrics += collect_jenkins_metrics(env)
    metrics += collect_memory_metrics(env)
    return metrics


def run(env: str, region: str, interval: int, once: bool):
    cw = boto3.client("cloudwatch", region_name=region)
    log.info(f"Starting metric collection | env={env} region={region} interval={interval}s")

    while True:
        metrics = collect_all(env)
        log.info(f"Collected {len(metrics)} metrics — publishing to {CW_NAMESPACE}")
        publish_metrics(cw, CW_NAMESPACE, metrics)

        if once:
            break
        time.sleep(interval)


def parse_args():
    p = argparse.ArgumentParser(description="CloudWatch Custom Metrics Publisher")
    p.add_argument("--env",      required=True, help="Environment label (dev/staging/prod)")
    p.add_argument("--region",   default=DEFAULT_REGION)
    p.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="Seconds between collections")
    p.add_argument("--once",     action="store_true", help="Run once and exit")
    p.add_argument("--debug",    action="store_true")
    return p.parse_args()


def main():
    args = parse_args()
    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)
    run(env=args.env, region=args.region, interval=args.interval, once=args.once)


if __name__ == "__main__":
    main()
