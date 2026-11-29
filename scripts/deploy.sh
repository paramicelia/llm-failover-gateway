#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
TF_DIR="${ROOT_DIR}/infra/terraform"

bash "${ROOT_DIR}/scripts/package_lambda.sh"

cd "${TF_DIR}"
terraform init
terraform plan -out=tfplan
terraform apply tfplan

API_URL="$(terraform output -raw api_url)"
echo ""
echo "Deployed successfully! Live API URL: ${API_URL}"
echo "Run live smoke test:"
echo "  python3 scripts/smoke_live.py ${API_URL}"
