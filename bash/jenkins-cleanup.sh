#!/bin/bash
# =============================================================================
# jenkins-cleanup.sh
# Jenkins Workspace & Artifact Cleanup Script
#
# Purpose : Prevents Jenkins master disk exhaustion by pruning stale
#           workspaces, old build artifacts, and Maven/NPM caches.
#           Designed to run as a nightly cron job on the Jenkins master.
#
# Author  : Abhishek Hampiholi
# Usage   : bash jenkins-cleanup.sh [--dry-run]
# Cron    : 0 2 * * * /opt/scripts/jenkins-cleanup.sh >> /var/log/jenkins-cleanup.log 2>&1
# =============================================================================

set -euo pipefail

# ── Config ────────────────────────────────────────────────────────────────────
JENKINS_HOME="${JENKINS_HOME:-/var/lib/jenkins}"
WORKSPACE_DIR="${JENKINS_HOME}/workspace"
BUILDS_DIR="${JENKINS_HOME}/jobs"
MAVEN_CACHE="${JENKINS_HOME}/.m2/repository"
NPM_CACHE="${JENKINS_HOME}/.npm"
WORKSPACE_MAX_AGE_DAYS=7          # Delete workspaces older than N days
BUILD_LOG_MAX_AGE_DAYS=30         # Delete build logs older than N days
DISK_ALERT_THRESHOLD=75           # Trigger alert if disk usage exceeds this %
DISK_CRITICAL_THRESHOLD=90        # Force aggressive cleanup above this %
LOG_FILE="/var/log/jenkins-cleanup.log"
SLACK_WEBHOOK="${SLACK_WEBHOOK:-}"  # Optional: set env var for Slack alerts
DRY_RUN=false

# ── Colours ───────────────────────────────────────────────────────────────────
RED='\033[0;31m'; YELLOW='\033[1;33m'; GREEN='\033[0;32m'; NC='\033[0m'

# ── Helpers ───────────────────────────────────────────────────────────────────
log()   { echo -e "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG_FILE"; }
info()  { log "${GREEN}[INFO]${NC}  $*"; }
warn()  { log "${YELLOW}[WARN]${NC}  $*"; }
error() { log "${RED}[ERROR]${NC} $*"; }

parse_args() {
  for arg in "$@"; do
    [[ "$arg" == "--dry-run" ]] && DRY_RUN=true && warn "DRY-RUN mode — no files will be deleted"
  done
}

get_disk_usage() {
  df "$JENKINS_HOME" | awk 'NR==2 {gsub("%",""); print $5}'
}

get_dir_size() {
  du -sh "$1" 2>/dev/null | cut -f1
}

send_slack_alert() {
  local message="$1"
  [[ -z "$SLACK_WEBHOOK" ]] && return
  curl -s -X POST "$SLACK_WEBHOOK" \
    -H 'Content-type: application/json' \
    --data "{\"text\": \"🔔 *Jenkins Disk Alert* — ${message}\"}" > /dev/null
}

# ── Disk check ────────────────────────────────────────────────────────────────
check_disk_before() {
  local usage
  usage=$(get_disk_usage)
  info "Disk usage before cleanup: ${usage}%  (path: $JENKINS_HOME)"

  if (( usage >= DISK_CRITICAL_THRESHOLD )); then
    error "CRITICAL: disk at ${usage}% — running aggressive cleanup"
    send_slack_alert "CRITICAL: Jenkins master disk at ${usage}%. Emergency cleanup started."
    WORKSPACE_MAX_AGE_DAYS=1
    BUILD_LOG_MAX_AGE_DAYS=7
  elif (( usage >= DISK_ALERT_THRESHOLD )); then
    warn "Disk at ${usage}% — above alert threshold (${DISK_ALERT_THRESHOLD}%)"
    send_slack_alert "WARNING: Jenkins master disk at ${usage}%. Nightly cleanup running."
  fi
}

check_disk_after() {
  local usage
  usage=$(get_disk_usage)
  info "Disk usage after cleanup : ${usage}%"
  if (( usage < DISK_ALERT_THRESHOLD )); then
    info "✅ Disk usage within safe threshold"
  else
    warn "Disk still at ${usage}% after cleanup — manual review recommended"
    send_slack_alert "Post-cleanup disk still at ${usage}%. Manual review required."
  fi
}

# ── Cleanup functions ─────────────────────────────────────────────────────────
cleanup_workspaces() {
  info "── Cleaning stale workspaces (older than ${WORKSPACE_MAX_AGE_DAYS} days) ──"
  if [[ ! -d "$WORKSPACE_DIR" ]]; then
    warn "Workspace dir not found: $WORKSPACE_DIR — skipping"
    return
  fi

  local before_size count=0
  before_size=$(get_dir_size "$WORKSPACE_DIR")

  while IFS= read -r -d '' dir; do
    info "  Removing: $dir"
    if [[ "$DRY_RUN" == "false" ]]; then
      rm -rf "$dir"
    fi
    (( count++ )) || true
  done < <(find "$WORKSPACE_DIR" -maxdepth 1 -mindepth 1 -type d \
             -not -newer "$WORKSPACE_DIR" \
             -mtime "+${WORKSPACE_MAX_AGE_DAYS}" -print0 2>/dev/null)

  local after_size
  after_size=$(get_dir_size "$WORKSPACE_DIR")
  info "  Removed ${count} workspace(s) | Before: ${before_size} → After: ${after_size}"
}

cleanup_build_logs() {
  info "── Cleaning old build logs (older than ${BUILD_LOG_MAX_AGE_DAYS} days) ──"
  local count=0

  while IFS= read -r -d '' log_file; do
    if [[ "$DRY_RUN" == "false" ]]; then
      rm -f "$log_file"
    fi
    (( count++ )) || true
  done < <(find "$BUILDS_DIR" -type f \( -name "*.log" -o -name "log" \) \
             -mtime "+${BUILD_LOG_MAX_AGE_DAYS}" -print0 2>/dev/null)

  info "  Removed ${count} old build log(s)"
}

cleanup_maven_cache() {
  info "── Cleaning Maven snapshot cache ──"
  if [[ ! -d "$MAVEN_CACHE" ]]; then
    warn "Maven cache not found — skipping"
    return
  fi

  local before_size count=0
  before_size=$(get_dir_size "$MAVEN_CACHE")

  # Remove only SNAPSHOT artifacts — keep release artifacts
  while IFS= read -r -d '' snap_dir; do
    if [[ "$DRY_RUN" == "false" ]]; then
      rm -rf "$snap_dir"
    fi
    (( count++ )) || true
  done < <(find "$MAVEN_CACHE" -type d -name "*-SNAPSHOT" -print0 2>/dev/null)

  local after_size
  after_size=$(get_dir_size "$MAVEN_CACHE")
  info "  Removed ${count} SNAPSHOT artifact(s) | Before: ${before_size} → After: ${after_size}"
}

cleanup_npm_cache() {
  info "── Cleaning NPM cache ──"
  if [[ ! -d "$NPM_CACHE" ]]; then
    warn "NPM cache not found — skipping"
    return
  fi

  local before_size
  before_size=$(get_dir_size "$NPM_CACHE")
  if [[ "$DRY_RUN" == "false" ]]; then
    npm cache clean --force 2>/dev/null || rm -rf "${NPM_CACHE:?}/"*
  fi
  local after_size
  after_size=$(get_dir_size "$NPM_CACHE")
  info "  NPM cache | Before: ${before_size} → After: ${after_size}"
}

cleanup_tmp() {
  info "── Cleaning Jenkins tmp files ──"
  local count=0
  while IFS= read -r -d '' f; do
    if [[ "$DRY_RUN" == "false" ]]; then rm -f "$f"; fi
    (( count++ )) || true
  done < <(find /tmp -maxdepth 2 -name "jenkins-*" -mtime +1 -print0 2>/dev/null)
  info "  Removed ${count} tmp file(s)"
}

# ── Main ──────────────────────────────────────────────────────────────────────
main() {
  parse_args "$@"
  info "════════════════════════════════════════════"
  info "  Jenkins Cleanup Script — $(date '+%Y-%m-%d')"
  info "════════════════════════════════════════════"

  check_disk_before
  cleanup_workspaces
  cleanup_build_logs
  cleanup_maven_cache
  cleanup_npm_cache
  cleanup_tmp
  check_disk_after

  info "════ Cleanup complete ════"
}

main "$@"
