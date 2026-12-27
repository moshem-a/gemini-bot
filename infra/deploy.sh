#!/usr/bin/env bash
# Deploy AgentOps Automations to Google Cloud Run using Vertex AI ADC (Zero-Key)
# and least-privilege IAM. No secrets are embedded in this script or the image.
#
# Usage:
#   ./infra/deploy.sh <PROJECT_ID> [REGION] [ENV_NAME]
#   PROJECT_ID=my-gcp-project REGION=us-central1 ENV_NAME=dev-python ./infra/deploy.sh

set -euo pipefail

PROJECT_ID="${1:-${PROJECT_ID:-}}"
REGION="${2:-${REGION:-us-central1}}"
ENV_NAME="${3:-${ENV_NAME:-dev-python}}"

if [[ -z "${PROJECT_ID}" ]]; then
  echo "Usage: $0 <PROJECT_ID> [REGION] [ENV_NAME]" >&2
  echo "Example: $0 my-gcp-project us-central1 dev-python" >&2
  exit 1
fi

if [[ ! "${PROJECT_ID}" =~ ^[a-z][a-z0-9-]{4,29}$ ]]; then
  echo "Error: invalid PROJECT_ID '${PROJECT_ID}'." >&2
  exit 1
fi

if [[ ! "${REGION}" =~ ^[a-z0-9-]+$ ]]; then
  echo "Error: invalid REGION '${REGION}'." >&2
  exit 1
fi

if [[ ! "${ENV_NAME}" =~ ^[a-z0-9][a-z0-9_-]{0,63}$ ]]; then
  echo "Error: invalid ENV_NAME '${ENV_NAME}'." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
ENV_FILE="${REPO_ROOT}/environments/${ENV_NAME}.yaml"

if [[ ! -f "${ENV_FILE}" ]]; then
  echo "Error: environment profile not found: ${ENV_FILE}" >&2
  exit 1
fi

if ! command -v gcloud >/dev/null 2>&1; then
  echo "Error: gcloud CLI is required." >&2
  exit 1
fi

if [[ -f "${REPO_ROOT}/.env" ]] && [[ ! -f "${REPO_ROOT}/.gcloudignore" ]]; then
  echo "Warning: local .env file detected without .gcloudignore." >&2
  echo "Create a .gcloudignore excluding .env and .venv before running Cloud Build." >&2
fi

SERVICE_NAME="agentops-${ENV_NAME//_/-}"
AR_REPO="${AR_REPO:-agentops}"
SA_NAME="agentops-runner"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
IMAGE_TAG="${IMAGE_TAG:-latest}"
# TODO(security): pin the Cloud Run deployment to an immutable sha256 image digest in production.
IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/${SERVICE_NAME}:${IMAGE_TAG}"

echo "==> Target project: ${PROJECT_ID}"
echo "==> Region:         ${REGION}"
echo "==> Environment:    ${ENV_NAME}"
echo "==> Service:        ${SERVICE_NAME}"

echo "==> Ensuring required Google Cloud APIs are enabled..."
gcloud services enable \
  aiplatform.googleapis.com \
  artifactregistry.googleapis.com \
  cloudbuild.googleapis.com \
  cloudscheduler.googleapis.com \
  cloudtrace.googleapis.com \
  run.googleapis.com \
  secretmanager.googleapis.com \
  --project="${PROJECT_ID}"

echo "==> Ensuring least-privilege runtime service account exists: ${SA_EMAIL}"
if ! gcloud iam service-accounts describe "${SA_EMAIL}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud iam service-accounts create "${SA_NAME}" \
    --display-name="AgentOps Cloud Run Runner" \
    --project="${PROJECT_ID}"
fi

# TODO(security): in production, scope roles/secretmanager.secretAccessor to individual secrets
# via `gcloud secrets add-iam-policy-binding` rather than a project-level IAM binding.
for role in \
  roles/aiplatform.user \
  roles/secretmanager.secretAccessor \
  roles/cloudtrace.agent; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${SA_EMAIL}" \
    --role="${role}" \
    --condition=None \
    --quiet >/dev/null
done

echo "==> Ensuring Artifact Registry repository exists: ${AR_REPO}"
if ! gcloud artifacts repositories describe "${AR_REPO}" \
  --location="${REGION}" \
  --project="${PROJECT_ID}" >/dev/null 2>&1; then
  gcloud artifacts repositories create "${AR_REPO}" \
    --repository-format=docker \
    --location="${REGION}" \
    --description="AgentOps Automations container snapshots" \
    --project="${PROJECT_ID}"
fi

DOCKERFILE_REL="infra/Dockerfile"
TEMP_DOCKERFILE=""
TEMP_CLOUDBUILD="$(mktemp "${TMPDIR:-/tmp}/agentops-cloudbuild.XXXXXX.yaml")"
cleanup() {
  rm -f "${TEMP_CLOUDBUILD}"
  if [[ -n "${TEMP_DOCKERFILE}" ]]; then
    rm -f "${TEMP_DOCKERFILE}"
  fi
}
trap cleanup EXIT

# If a local venv with agentops is available, render the environment-specific snapshot Dockerfile.
if [[ -x "${REPO_ROOT}/.venv/bin/python" ]] && [[ "${USE_BASE_DOCKERFILE:-false}" != "true" ]]; then
  DOCKERFILE_REL="infra/.Dockerfile.${ENV_NAME}.rendered"
  TEMP_DOCKERFILE="${REPO_ROOT}/${DOCKERFILE_REL}"
  (cd "${REPO_ROOT}" && .venv/bin/python -m agentops.cli build-env "${ENV_NAME}" \
    --write "${DOCKERFILE_REL}" \
    --project "${PROJECT_ID}" \
    --region "${REGION}" >/dev/null)
  echo "==> Rendered snapshot Dockerfile from ${ENV_FILE}"
fi

cat > "${TEMP_CLOUDBUILD}" <<EOF
steps:
  - name: gcr.io/cloud-builders/docker
    args: ["build", "-f", "${DOCKERFILE_REL}", "-t", "${IMAGE_URI}", "."]
images:
  - "${IMAGE_URI}"
EOF

echo "==> Building image via Cloud Build: ${IMAGE_URI}"
gcloud builds submit "${REPO_ROOT}" \
  --config="${TEMP_CLOUDBUILD}" \
  --project="${PROJECT_ID}"

# Prerequisites in Google Secret Manager (create once without storing values in git):
#   printf '%s' "<generated-token>" | gcloud secrets create agentops-api-token --data-file=- --project="${PROJECT_ID}"
#   printf '%s' "<webhook-secret>"  | gcloud secrets create github-webhook-secret --data-file=- --project="${PROJECT_ID}"
# Append environment-specific secrets as needed (e.g. dev-scraper):
#   SECRET_MAPPINGS="...,GITHUB_TOKEN=github-token:latest,SCRAPER_API_KEY=scraper-api-key:latest"
SECRET_MAPPINGS="${SECRET_MAPPINGS:-AGENTOPS_API_TOKEN=agentops-api-token:latest,GITHUB_WEBHOOK_SECRET=github-webhook-secret:latest}"

# Note: keep --no-allow-unauthenticated so Cloud Run IAM gates all ingress (including webhooks/API).
echo "==> Deploying ${SERVICE_NAME} to Cloud Run (scale-to-zero, IAM-protected)..."
VERTEX_LOCATION="${VERTEX_LOCATION:-global}"
gcloud run deploy "${SERVICE_NAME}" \
  --project="${PROJECT_ID}" \
  --region="${REGION}" \
  --platform=managed \
  --image="${IMAGE_URI}" \
  --service-account="${SA_EMAIL}" \
  --min-instances=0 \
  --max-instances=5 \
  --cpu=1 \
  --memory=1Gi \
  --no-allow-unauthenticated \
  --set-env-vars="GOOGLE_GENAI_USE_VERTEXAI=true,GOOGLE_CLOUD_PROJECT=${PROJECT_ID},GOOGLE_CLOUD_LOCATION=${VERTEX_LOCATION},AGENTOPS_ENVIRONMENT=${ENV_NAME},AGENTOPS_DEFAULT_DEMO=false" \
  --set-secrets="${SECRET_MAPPINGS}"

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" \
  --project="${PROJECT_ID}" \
  --region="${REGION}" \
  --format='value(status.url)')"

echo ""
echo "==> Deployment complete: ${SERVICE_URL}"
echo ""
echo "Example: schedule the scraping-fleet monitor every 30 minutes (HITL approved=false):"
echo "  1. Create a dedicated invoker SA with roles/run.invoker on ${SERVICE_NAME}."
echo "  2. In production, verify Cloud Run IAM/OIDC or place behind IAP instead of a static bearer token."
cat <<EOF

gcloud scheduler jobs create http agentops-scraping-fleet \\
  --project="${PROJECT_ID}" \\
  --location="${REGION}" \\
  --schedule="*/30 * * * *" \\
  --time-zone="UTC" \\
  --uri="${SERVICE_URL}/api/v1/runs" \\
  --http-method=POST \\
  --headers="Content-Type=application/json" \\
  --oidc-service-account-email="agentops-scheduler@${PROJECT_ID}.iam.gserviceaccount.com" \\
  --oidc-token-audience="${SERVICE_URL}" \\
  --message-body='{"workflow":"scraping_fleet","environment":"dev-scraper","demo":false,"approved":false,"payload":{"scraper_name":"pricing-scraper"}}'

EOF
