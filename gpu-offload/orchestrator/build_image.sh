#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Build the orchestrator image from a small staged context: the orchestrator's
# modules plus the controller's mutate.py, not the whole gpu-offload tree.
#
#   build_image.sh [TAG]        default tag: localhost/xavier-orchestrator:local
#   CONTAINER_CLI=podman build_image.sh
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
tag="${1:-localhost/xavier-orchestrator:local}"
context="$(mktemp -d)"
trap 'rm -rf "${context}"' EXIT
cp "${here}"/*.py "${here}/Containerfile" "${context}/"
cp "${here}/../controller/mutate.py" "${context}/"
"${CONTAINER_CLI:-docker}" build -t "${tag}" -f "${context}/Containerfile" "${context}"
