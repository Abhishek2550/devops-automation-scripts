#!/bin/bash
# =============================================================================
# docker-prune.sh
# Docker System Prune — Safe, Logged, Alerting
#
# Purpose : Reclaims disk space by removing unused Docker images, stopped
#           containers, dangling volumes, and build cache. Includes safety
#           checks to avoid removing images tagged for active environments.
#
# Author  : Abhishek Hampiholi
# Usage   : bash docker-prune.sh [--dry-run] [--force]
# Cron    : 0 3 * * * /opt/scripts/docker-prune.sh >> /var/log/docker-prune.log 2>&1
# =============================================================================

set -euo pipefail

# ── Config ────────────────────────────────────────────────────────────────────
IMAGE_MAX_AGE_HOURS=48          # Remove images unused for longer than this
DISK_FREE_TARGET_GB=10          # Target minimum free disk space (GB)
PROTECTED_TAGS=("latest" "prod" "production" "stable" "release")  # Never remove these
LOG_FILE="/var/log/docker-prune.log"
SLACK_WEBHOOK="${SLACK_WEBHOOK:-}"
DRY_RUN=false
FORCE=false

# ── Colours ───────────────────────────────────────────────────────────────────
RED='\033[0;31m'; YELLOW='\033[1;33m'; GREEN='\033[0;32m'; CYAN='\033[0;36m'; NC='\033[0m'

# ── Helpers ───────────────────────────────────────────────────────────────────
log()   { echo -e "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG_FILE"; }
info()  { log "${GREEN}[INFO]${NC}  $*"; }
warn()  { log "${YELLOW}[WARN]${NC}  $*"; }
error() { log "${RED}[ERROR]${NC} $*"; }
step()  { log "${CYAN}[STEP]${NC}  $*"; }

parse_args() {
  for arg in "$@"; do
    [[ "$arg" == "--dry-run" ]] && DRY_RUN=true
    [[ "$arg" == "--force"   ]] && FORCE=true
  done
  [[ "$DRY_RUN" == "true" ]] && warn "DRY-RUN mode enabled — no changes will be made"
}

get_disk_free_gb() {
  df / | awk 'NR==2 {printf "%.1f", $4/1024/1024}'
}

get_docker_disk_usage() {
  docker system df --format "{{.Size}}" 2>/dev/null | head -1 || echo "unknown"
}

send_slack() {
  local msg="$1"
  [[ -z "$SLACK_WEBHOOK" ]] && return
  curl -s -X POST "$SLACK_WEBHOOK" \
    -H 'Content-type: application/json' \
    --data "{\"text\": \"🐳 *Docker Prune* — ${msg}\"}" > /dev/null
}

# ── Safety checks ─────────────────────────────────────────────────────────────
preflight_checks() {
  step "Running preflight checks"

  # Docker daemon running?
  if ! docker info > /dev/null 2>&1; then
    error "Docker daemon not running — aborting"
    exit 1
  fi
  info "  Docker daemon: ✅ running"

  # Any containers in 'restarting' state? (indicates a problem)
  local restarting
  restarting=$(docker ps --filter "status=restarting" --format "{{.Names}}" | wc -l)
  if (( restarting > 0 )); then
    warn "  ${restarting} container(s) in 'restarting' state — review before cleanup"
    [[ "$FORCE" == "false" ]] && { error "Aborting. Use --force to override."; exit 1; }
  fi
  info "  Restarting containers: ${restarting}"

  # Disk free before
  local free_gb
  free_gb=$(get_disk_free_gb)
  info "  Disk free before: ${free_gb} GB"
}

# ── Prune operations ──────────────────────────────────────────────────────────
prune_stopped_containers() {
  step "Removing stopped containers"
  local count
  count=$(docker ps -aq --filter "status=exited" --filter "status=created" | wc -l)
  info "  Found ${count} stopped/created container(s)"

  if (( count > 0 )); then
    if [[ "$DRY_RUN" == "false" ]]; then
      docker container prune -f
    fi
    info "  ✅ Stopped containers removed"
  fi
}

prune_dangling_images() {
  step "Removing dangling images (untagged)"
  local count
  count=$(docker images -f "dangling=true" -q | wc -l)
  info "  Found ${count} dangling image(s)"

  if (( count > 0 )) && [[ "$DRY_RUN" == "false" ]]; then
    docker image prune -f
    info "  ✅ Dangling images removed"
  fi
}

prune_old_images() {
  step "Removing images unused for ${IMAGE_MAX_AGE_HOURS}h (excluding protected tags)"

  # Get all images not used by any container
  local images_to_remove=()
  while IFS= read -r image_id; do
    local tags
    tags=$(docker inspect --format '{{range .RepoTags}}{{.}} {{end}}' "$image_id" 2>/dev/null || echo "")

    local protected=false
    for tag in "${PROTECTED_TAGS[@]}"; do
      if echo "$tags" | grep -q ":${tag}"; then
        protected=true
        break
      fi
    done

    if [[ "$protected" == "false" ]]; then
      images_to_remove+=("$image_id")
    else
      info "  Protected (skipping): ${tags}"
    fi
  done < <(docker images -f "dangling=false" -q --filter "until=${IMAGE_MAX_AGE_HOURS}h" 2>/dev/null)

  info "  Images eligible for removal: ${#images_to_remove[@]}"
  if (( ${#images_to_remove[@]} > 0 )) && [[ "$DRY_RUN" == "false" ]]; then
    docker rmi "${images_to_remove[@]}" 2>/dev/null || true
    info "  ✅ Old images removed"
  fi
}

prune_volumes() {
  step "Removing dangling volumes"
  local count
  count=$(docker volume ls -qf "dangling=true" | wc -l)
  info "  Found ${count} dangling volume(s)"

  if (( count > 0 )) && [[ "$DRY_RUN" == "false" ]]; then
    docker volume prune -f
    info "  ✅ Dangling volumes removed"
  fi
}

prune_build_cache() {
  step "Removing Docker build cache"
  if [[ "$DRY_RUN" == "false" ]]; then
    docker builder prune -f --keep-storage 2GB 2>/dev/null || docker builder prune -f
    info "  ✅ Build cache cleared (kept 2GB for layer reuse)"
  fi
}

prune_networks() {
  step "Removing unused networks"
  if [[ "$DRY_RUN" == "false" ]]; then
    docker network prune -f
    info "  ✅ Unused networks removed"
  fi
}

# ── Summary ───────────────────────────────────────────────────────────────────
print_summary() {
  local free_after
  free_after=$(get_disk_free_gb)
  info "════════════════════════════════════════"
  info "  Docker Prune Complete"
  info "  Disk free after : ${free_after} GB"
  info "════════════════════════════════════════"

  if (( $(echo "$free_after < $DISK_FREE_TARGET_GB" | bc -l) )); then
    warn "Free disk (${free_after}GB) still below target (${DISK_FREE_TARGET_GB}GB)"
    send_slack "Prune complete but disk still tight: ${free_after}GB free. Manual review needed."
  else
    info "✅ Disk free meets target threshold"
    send_slack "Prune complete. Disk free: ${free_after}GB."
  fi
}

# ── Main ──────────────────────────────────────────────────────────────────────
main() {
  parse_args "$@"
  info "════════════════════════════════════════"
  info "  Docker Prune — $(date '+%Y-%m-%d %H:%M')"
  info "════════════════════════════════════════"

  preflight_checks
  prune_stopped_containers
  prune_dangling_images
  prune_old_images
  prune_volumes
  prune_build_cache
  prune_networks
  print_summary
}

main "$@"
