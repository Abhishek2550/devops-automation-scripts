#!/bin/bash
# =============================================================================
# deploy.sh
# Environment-aware Deployment Script with Health Check & Auto-Rollback
#
# Purpose : Wraps AWS CodeDeploy / ECS task update deployments with
#           pre-flight validation, post-deploy health checks, and
#           automatic rollback on failure. Used across Dev/QA/Staging/Prod.
#
# Author  : Abhishek Hampiholi
# Usage   : bash deploy.sh --env <dev|staging|uat|prod> --service <name> --image <ecr-uri:tag>
# =============================================================================

set -euo pipefail

# ── Defaults ──────────────────────────────────────────────────────────────────
ENV=""
SERVICE_NAME=""
IMAGE_URI=""
AWS_REGION="${AWS_REGION:-ap-south-1}"
HEALTH_CHECK_RETRIES=15
HEALTH_CHECK_INTERVAL=20   # seconds between retries
ROLLBACK_ON_FAILURE=true
SLACK_WEBHOOK="${SLACK_WEBHOOK:-}"

# ── Colours ───────────────────────────────────────────────────────────────────
RED='\033[0;31m'; YELLOW='\033[1;33m'; GREEN='\033[0;32m'; CYAN='\033[0;36m'; NC='\033[0m'

log()     { echo -e "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }
info()    { log "${GREEN}[INFO]${NC}    $*"; }
warn()    { log "${YELLOW}[WARN]${NC}    $*"; }
error()   { log "${RED}[ERROR]${NC}   $*"; }
section() { log "${CYAN}══ $* ══${NC}"; }

# ── Usage ─────────────────────────────────────────────────────────────────────
usage() {
  echo "Usage: $0 --env <dev|staging|uat|prod> --service <name> --image <ecr-uri:tag>"
  echo ""
  echo "Options:"
  echo "  --env       Target environment (dev|staging|uat|prod)"
  echo "  --service   ECS service name"
  echo "  --image     Full ECR image URI including tag"
  echo "  --no-rollback  Disable auto-rollback on failure"
  echo "  --region    AWS region (default: ap-south-1)"
  exit 1
}

# ── Arg parsing ───────────────────────────────────────────────────────────────
parse_args() {
  while [[ $# -gt 0 ]]; do
    case $1 in
      --env)         ENV="$2";          shift 2 ;;
      --service)     SERVICE_NAME="$2"; shift 2 ;;
      --image)       IMAGE_URI="$2";    shift 2 ;;
      --no-rollback) ROLLBACK_ON_FAILURE=false; shift ;;
      --region)      AWS_REGION="$2";   shift 2 ;;
      *)             usage ;;
    esac
  done

  [[ -z "$ENV" || -z "$SERVICE_NAME" || -z "$IMAGE_URI" ]] && usage

  # Derive cluster name from environment
  case "$ENV" in
    dev|staging) ECS_CLUSTER="${SERVICE_NAME}-${ENV}-cluster" ;;
    uat|prod)    ECS_CLUSTER="${SERVICE_NAME}-prod-cluster" ;;
    *)           error "Unknown env: $ENV"; exit 1 ;;
  esac
}

# ── Slack notification ────────────────────────────────────────────────────────
notify() {
  local status="$1" message="$2"
  local emoji="ℹ️"
  [[ "$status" == "success" ]] && emoji="✅"
  [[ "$status" == "failure" ]] && emoji="🚨"
  [[ "$status" == "rollback" ]] && emoji="⏪"

  [[ -z "$SLACK_WEBHOOK" ]] && return
  curl -s -X POST "$SLACK_WEBHOOK" \
    -H 'Content-type: application/json' \
    --data "{\"text\": \"${emoji} *Deploy [${ENV}/${SERVICE_NAME}]* — ${message}\"}" > /dev/null
}

# ── Pre-flight ────────────────────────────────────────────────────────────────
preflight() {
  section "Pre-flight Checks"

  # AWS CLI available?
  command -v aws > /dev/null || { error "aws CLI not found"; exit 1; }
  info "AWS CLI: ✅"

  # AWS auth
  aws sts get-caller-identity > /dev/null 2>&1 || { error "AWS auth failed — check credentials"; exit 1; }
  info "AWS auth: ✅"

  # ECR image exists?
  local repo tag
  repo=$(echo "$IMAGE_URI" | cut -d':' -f1 | cut -d'/' -f2-)
  tag=$(echo "$IMAGE_URI"  | cut -d':' -f2)
  aws ecr describe-images \
    --repository-name "$repo" \
    --image-ids imageTag="$tag" \
    --region "$AWS_REGION" > /dev/null 2>&1 \
    || { error "Image not found in ECR: $IMAGE_URI"; exit 1; }
  info "ECR image: ✅ $IMAGE_URI"

  # ECS cluster exists?
  aws ecs describe-clusters \
    --clusters "$ECS_CLUSTER" \
    --region "$AWS_REGION" \
    --query 'clusters[0].status' \
    --output text | grep -q "ACTIVE" \
    || { error "ECS cluster not active: $ECS_CLUSTER"; exit 1; }
  info "ECS cluster: ✅ $ECS_CLUSTER"
}

# ── Get current task def (for rollback) ───────────────────────────────────────
get_current_task_def() {
  aws ecs describe-services \
    --cluster "$ECS_CLUSTER" \
    --services "$SERVICE_NAME" \
    --region "$AWS_REGION" \
    --query 'services[0].taskDefinition' \
    --output text
}

# ── Register new task definition ──────────────────────────────────────────────
register_new_task_def() {
  local current_task_def="$1"
  section "Registering New Task Definition"

  # Get current task def JSON, swap image, register new revision
  local new_task_def
  new_task_def=$(aws ecs describe-task-definition \
    --task-definition "$current_task_def" \
    --region "$AWS_REGION" \
    --query 'taskDefinition' \
    --output json \
    | jq --arg IMAGE "$IMAGE_URI" \
      'del(.taskDefinitionArn, .revision, .status, .requiresAttributes, .compatibilities, .registeredAt, .registeredBy)
       | .containerDefinitions[0].image = $IMAGE')

  local new_task_arn
  new_task_arn=$(echo "$new_task_def" \
    | aws ecs register-task-definition \
        --region "$AWS_REGION" \
        --cli-input-json /dev/stdin \
        --query 'taskDefinition.taskDefinitionArn' \
        --output text)

  info "New task def: $new_task_arn"
  echo "$new_task_arn"
}

# ── Update ECS service ────────────────────────────────────────────────────────
update_service() {
  local task_def_arn="$1"
  section "Updating ECS Service"

  aws ecs update-service \
    --cluster "$ECS_CLUSTER" \
    --service "$SERVICE_NAME" \
    --task-definition "$task_def_arn" \
    --region "$AWS_REGION" > /dev/null

  info "Service update triggered: $SERVICE_NAME"
}

# ── Health check ──────────────────────────────────────────────────────────────
wait_for_healthy() {
  section "Health Check (max ${HEALTH_CHECK_RETRIES} attempts, ${HEALTH_CHECK_INTERVAL}s interval)"

  for (( i=1; i<=HEALTH_CHECK_RETRIES; i++ )); do
    local running desired
    running=$(aws ecs describe-services \
      --cluster "$ECS_CLUSTER" \
      --services "$SERVICE_NAME" \
      --region "$AWS_REGION" \
      --query 'services[0].runningCount' \
      --output text)
    desired=$(aws ecs describe-services \
      --cluster "$ECS_CLUSTER" \
      --services "$SERVICE_NAME" \
      --region "$AWS_REGION" \
      --query 'services[0].desiredCount' \
      --output text)

    info "  Attempt ${i}/${HEALTH_CHECK_RETRIES}: running=${running} desired=${desired}"

    if [[ "$running" -eq "$desired" && "$desired" -gt 0 ]]; then
      info "✅ Service healthy: ${running}/${desired} tasks running"
      return 0
    fi

    sleep "$HEALTH_CHECK_INTERVAL"
  done

  error "Health check failed after $((HEALTH_CHECK_RETRIES * HEALTH_CHECK_INTERVAL))s"
  return 1
}

# ── Rollback ──────────────────────────────────────────────────────────────────
rollback() {
  local prev_task_def="$1"
  section "⏪ Rolling Back to $prev_task_def"
  notify "rollback" "Rolling back to previous task definition"

  aws ecs update-service \
    --cluster "$ECS_CLUSTER" \
    --service "$SERVICE_NAME" \
    --task-definition "$prev_task_def" \
    --region "$AWS_REGION" > /dev/null

  info "Rollback initiated — waiting for stability"
  aws ecs wait services-stable \
    --cluster "$ECS_CLUSTER" \
    --services "$SERVICE_NAME" \
    --region "$AWS_REGION"

  info "✅ Rollback complete"
  notify "rollback" "Rollback complete. Service restored to previous version."
}

# ── Main ──────────────────────────────────────────────────────────────────────
main() {
  parse_args "$@"

  info "════════════════════════════════════════════════"
  info "  Deploy: ${SERVICE_NAME} → ${ENV}"
  info "  Image : ${IMAGE_URI}"
  info "  Region: ${AWS_REGION}"
  info "════════════════════════════════════════════════"

  notify "info" "Deployment started → \`${IMAGE_URI}\`"

  preflight

  local prev_task_def
  prev_task_def=$(get_current_task_def)
  info "Current task def: $prev_task_def"

  local new_task_def
  new_task_def=$(register_new_task_def "$prev_task_def")

  update_service "$new_task_def"

  if wait_for_healthy; then
    info "🚀 Deployment successful: ${SERVICE_NAME} @ ${ENV}"
    notify "success" "Deployment complete. Image: \`${IMAGE_URI}\`"
  else
    error "Deployment failed"
    if [[ "$ROLLBACK_ON_FAILURE" == "true" ]]; then
      rollback "$prev_task_def"
    fi
    notify "failure" "Deployment FAILED for \`${SERVICE_NAME}\` in \`${ENV}\`"
    exit 1
  fi
}

main "$@"
