#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BUILD_DIR="${ROOT_DIR}/build/lambda_pkg"
DIST_ZIP="${ROOT_DIR}/dist/lambda.zip"

rm -rf "${BUILD_DIR}" "${DIST_ZIP}"
mkdir -p "${BUILD_DIR}" "${ROOT_DIR}/dist"

PYTHON_BIN="${ROOT_DIR}/.venv/bin/python"
if [[ ! -x "${PYTHON_BIN}" ]]; then
  PYTHON_BIN="python3"
fi

echo "Installing arm64 Linux Lambda wheels into ${BUILD_DIR}..."
"${PYTHON_BIN}" -m pip install \
  --platform manylinux2014_aarch64 \
  --implementation cp \
  --python-version 3.12 \
  --only-binary=:all: \
  --target "${BUILD_DIR}" \
  -r "${ROOT_DIR}/requirements.txt"

cp -r "${ROOT_DIR}/src/gateway" "${BUILD_DIR}/gateway"

(cd "${BUILD_DIR}" && zip -qr "${DIST_ZIP}" .)
echo "Packaged Lambda artifact: ${DIST_ZIP} ($(du -h "${DIST_ZIP}" | cut -f1))"
