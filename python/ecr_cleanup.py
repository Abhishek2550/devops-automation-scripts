#!/usr/bin/env python3
"""
ecr_cleanup.py
ECR Image Lifecycle Cleanup — Cost Optimization Script

Purpose:
    Removes old, untagged, and non-production ECR images to reduce storage
    costs. Implements a keep-N policy per repository with protected tag rules.
    Publishes savings estimates to CloudWatch.

Author : Abhishek Hampiholi
Usage  : python3 ecr_cleanup.py [--repo <name>] [--keep <N>] [--dry-run]
"""

import argparse
import json
import logging
import re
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
DEFAULT_REGION          = "ap-south-1"
DEFAULT_KEEP_COUNT      = 10          # Keep N most recent images per repo
ECR_STORAGE_COST_GB_MO  = 0.10       # USD per GB/month (ECR pricing)
CW_NAMESPACE            = "Custom/ECR"

# Tags that must NEVER be deleted regardless of age or policy
PROTECTED_TAG_PATTERNS = [
    r"^prod$",
    r"^production$",
    r"^stable$",
    r"^release-.*",
    r"^v\d+\.\d+\.\d+$",  # semver tags e.g. v1.2.3
    r"^latest$",
]


# ── Data classes ──────────────────────────────────────────────────────────────
@dataclass
class ImageDetail:
    digest:        str
    tags:          list[str]
    pushed_at:     datetime
    size_bytes:    int
    repository:    str

    @property
    def size_mb(self) -> float:
        return self.size_bytes / (1024 ** 2)

    @property
    def size_gb(self) -> float:
        return self.size_bytes / (1024 ** 3)

    @property
    def is_untagged(self) -> bool:
        return len(self.tags) == 0

    def is_protected(self) -> bool:
        for tag in self.tags:
            for pattern in PROTECTED_TAG_PATTERNS:
                if re.match(pattern, tag, re.IGNORECASE):
                    return True
        return False

    def __repr__(self) -> str:
        tag_str = ", ".join(self.tags) if self.tags else "<untagged>"
        return f"Image({tag_str} | {self.pushed_at.date()} | {self.size_mb:.1f}MB)"


@dataclass
class CleanupReport:
    repository:     str
    total_images:   int = 0
    deleted_images: int = 0
    skipped_images: int = 0
    freed_bytes:    int = 0
    errors:         list[str] = field(default_factory=list)

    @property
    def freed_mb(self) -> float:
        return self.freed_bytes / (1024 ** 2)

    @property
    def estimated_monthly_savings_usd(self) -> float:
        return (self.freed_bytes / (1024 ** 3)) * ECR_STORAGE_COST_GB_MO


# ── AWS helpers ───────────────────────────────────────────────────────────────
class ECRCleaner:
    def __init__(self, region: str, dry_run: bool = False):
        self.region  = region
        self.dry_run = dry_run
        self.ecr     = boto3.client("ecr", region_name=region)
        self.cw      = boto3.client("cloudwatch", region_name=region)

    def list_repositories(self, name_filter: Optional[str] = None) -> list[str]:
        repos = []
        paginator = self.ecr.get_paginator("describe_repositories")
        for page in paginator.paginate():
            for repo in page["repositories"]:
                name = repo["repositoryName"]
                if name_filter is None or name_filter in name:
                    repos.append(name)
        return repos

    def list_images(self, repo_name: str) -> list[ImageDetail]:
        images = []
        paginator = self.ecr.get_paginator("describe_images")
        try:
            for page in paginator.paginate(repositoryName=repo_name):
                for img in page["imageDetails"]:
                    images.append(ImageDetail(
                        digest=img["imageDigest"],
                        tags=img.get("imageTags", []),
                        pushed_at=img["imagePushedAt"],
                        size_bytes=img.get("imageSizeInBytes", 0),
                        repository=repo_name,
                    ))
        except ClientError as e:
            log.error(f"Failed to list images for {repo_name}: {e}")
        return images

    def delete_images(self, repo_name: str, image_ids: list[dict]) -> tuple[int, int]:
        """Returns (deleted_count, failed_count)."""
        if not image_ids:
            return 0, 0
        if self.dry_run:
            log.info(f"  [DRY-RUN] Would delete {len(image_ids)} image(s) from {repo_name}")
            return len(image_ids), 0

        deleted = failed = 0
        # ECR batch delete max 100 at a time
        for i in range(0, len(image_ids), 100):
            batch = image_ids[i:i+100]
            try:
                resp = self.ecr.batch_delete_image(
                    repositoryName=repo_name,
                    imageIds=batch,
                )
                deleted += len(resp.get("imageIds", []))
                for failure in resp.get("failures", []):
                    log.warning(f"  Delete failure: {failure}")
                    failed += 1
            except ClientError as e:
                log.error(f"  Batch delete error: {e}")
                failed += len(batch)
        return deleted, failed

    def publish_metrics(self, report: CleanupReport):
        dims = [{"Name": "RepositoryName", "Value": report.repository}]
        try:
            self.cw.put_metric_data(
                Namespace=CW_NAMESPACE,
                MetricData=[
                    {
                        "MetricName": "ImagesDeleted",
                        "Dimensions": dims,
                        "Value": float(report.deleted_images),
                        "Unit": "Count",
                    },
                    {
                        "MetricName": "StorageFreedMB",
                        "Dimensions": dims,
                        "Value": report.freed_mb,
                        "Unit": "Megabytes",
                    },
                ],
            )
        except (BotoCoreError, ClientError) as e:
            log.warning(f"CloudWatch publish failed: {e}")

    def clean_repository(self, repo_name: str, keep_count: int) -> CleanupReport:
        report = CleanupReport(repository=repo_name)
        log.info(f"── {repo_name} ──")

        images = self.list_images(repo_name)
        report.total_images = len(images)
        log.info(f"  Total images: {len(images)}")

        if not images:
            return report

        # Sort newest first
        images.sort(key=lambda x: x.pushed_at, reverse=True)

        to_delete: list[ImageDetail] = []
        kept = 0

        for img in images:
            if img.is_protected():
                log.info(f"  PROTECTED  : {img}")
                report.skipped_images += 1
                continue

            if kept < keep_count:
                log.info(f"  KEEP [{kept+1}/{keep_count}]: {img}")
                kept += 1
                continue

            log.info(f"  DELETE     : {img}")
            to_delete.append(img)

        if not to_delete:
            log.info(f"  Nothing to delete — {kept} images kept")
            return report

        freed_bytes = sum(img.size_bytes for img in to_delete)
        image_ids = [
            {"imageDigest": img.digest} if img.is_untagged
            else {"imageTag": img.tags[0]}
            for img in to_delete
        ]

        deleted, failed = self.delete_images(repo_name, image_ids)
        report.deleted_images = deleted
        report.freed_bytes    = freed_bytes if deleted > 0 else 0

        log.info(
            f"  Deleted: {deleted} | Failed: {failed} | "
            f"Freed: {report.freed_mb:.1f} MB | "
            f"Est. savings: ${report.estimated_monthly_savings_usd:.4f}/month"
        )

        if not self.dry_run:
            self.publish_metrics(report)

        return report


# ── Summary ───────────────────────────────────────────────────────────────────
def print_summary(reports: list[CleanupReport], dry_run: bool):
    total_deleted   = sum(r.deleted_images for r in reports)
    total_freed_mb  = sum(r.freed_mb for r in reports)
    total_savings   = sum(r.estimated_monthly_savings_usd for r in reports)

    mode = "[DRY-RUN] " if dry_run else ""
    log.info("═" * 55)
    log.info(f"  {mode}Cleanup Summary")
    log.info(f"  Repositories processed : {len(reports)}")
    log.info(f"  Images deleted         : {total_deleted}")
    log.info(f"  Storage freed          : {total_freed_mb:.1f} MB  ({total_freed_mb/1024:.2f} GB)")
    log.info(f"  Est. monthly savings   : ${total_savings:.2f} USD")
    log.info("═" * 55)

    if total_savings > 0:
        log.info(f"  💰 Annual savings estimate: ${total_savings * 12:.2f} USD")


# ── CLI ───────────────────────────────────────────────────────────────────────
def parse_args():
    p = argparse.ArgumentParser(description="ECR Image Lifecycle Cleanup")
    p.add_argument("--repo",    default=None,  help="Filter repositories by name (substring)")
    p.add_argument("--keep",    type=int, default=DEFAULT_KEEP_COUNT, help=f"Images to keep (default: {DEFAULT_KEEP_COUNT})")
    p.add_argument("--region",  default=DEFAULT_REGION)
    p.add_argument("--dry-run", action="store_true", help="Preview without deleting")
    p.add_argument("--debug",   action="store_true")
    return p.parse_args()


def main():
    args = parse_args()
    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    log.info(f"ECR Cleanup | region={args.region} | keep={args.keep} | dry-run={args.dry_run}")

    cleaner = ECRCleaner(region=args.region, dry_run=args.dry_run)
    repos   = cleaner.list_repositories(name_filter=args.repo)

    if not repos:
        log.warning("No repositories found matching filter")
        return

    log.info(f"Found {len(repos)} repository(ies): {repos}")
    reports = [cleaner.clean_repository(repo, keep_count=args.keep) for repo in repos]
    print_summary(reports, dry_run=args.dry_run)


if __name__ == "__main__":
    main()
