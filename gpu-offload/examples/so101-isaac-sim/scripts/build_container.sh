#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Build the simulated fleet image on the simulator host: clone NVIDIA's Sim-to-Real
# SO-101 workshop at a pinned commit, fetch its Git LFS assets, build its simulation
# image, then layer the remoter runtime and the fleet client on top.
# cspell:ignore Btb

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
readonly SCRIPT_DIR
EXAMPLE_DIR="$(cd "${SCRIPT_DIR}/.." && pwd -P)"
RUNTIME_DIR="$(cd "${EXAMPLE_DIR}/../../runtime" && pwd -P)"
# shellcheck source=../../so101-real-hardware/scripts/common.sh
source "${EXAMPLE_DIR}/../so101-real-hardware/scripts/common.sh"

WORKSHOP_REPO="https://github.com/isaac-sim/Sim-to-Real-SO-101-Workshop.git"
WORKSHOP_COMMIT="${WORKSHOP_COMMIT:-main}"
# the workshop pins an ffmpeg 7.1 build that upstream no longer publishes under "latest"
FFMPEG_FROM="ffmpeg-n7.1-latest-linux64-lgpl-shared-7.1.tar.xz"
FFMPEG_TO="ffmpeg-n8.1-latest-linux64-lgpl-shared-8.1.tar.xz"

usage() {
  cat <<'USAGE'
Usage: build_container.sh [OPTIONS]

Options:
  --workdir DIR        Where to clone the workshop (default: ~/so101-workshop)
  --workshop-tag TAG   Tag for the workshop simulation image (default: so101-sim:latest)
  --tag TAG            Tag for the fleet image (default: so101-sim-fleet:latest)
  --skip-workshop      Reuse an existing workshop image
  -h, --help           Show this help

Needs Docker with the NVIDIA container toolkit, network access to GitHub and
nvcr.io, and about 40 GB of disk. The Isaac Lab base image alone is 17 GB.
USAGE
}

fetch_lfs_assets() {
  # git-lfs is often missing on GPU hosts; GitHub serves LFS objects for public repos
  # from its media endpoint at the same path, so pointer files are replaced directly
  local repo_dir="$1"
  local sha
  sha="$(git -C "${repo_dir}" rev-parse HEAD)"
  python3 - "${repo_dir}" "${sha}" <<'PYEOF'
import os, subprocess, sys
repo_dir, sha = sys.argv[1], sys.argv[2]
pointers = []
for root, _, files in os.walk(os.path.join(repo_dir, "source")):
    for name in files:
        path = os.path.join(root, name)
        try:
            with open(path, "rb") as f:
                if f.read(60).startswith(b"version https://git-lfs.github.com/spec/v1"):
                    pointers.append(path)
        except OSError:
            pass
for path in pointers:
    rel = os.path.relpath(path, repo_dir)
    url = f"https://media.githubusercontent.com/media/isaac-sim/Sim-to-Real-SO-101-Workshop/{sha}/{rel}"
    subprocess.run(["curl", "-sSfL", "--max-time", "900", "-o", path + ".tmp", url], check=True)
    os.replace(path + ".tmp", path)
print(f"fetched {len(pointers)} LFS asset(s)")
PYEOF
}

main() {
  local workdir="${HOME}/so101-workshop" workshop_tag="so101-sim:latest" tag="so101-sim-fleet:latest" skip_workshop=false
  while (( $# > 0 )); do
    case "$1" in
      --workdir) require_value "$1" "${2:-}"; workdir="$2"; shift 2 ;;
      --workshop-tag) require_value "$1" "${2:-}"; workshop_tag="$2"; shift 2 ;;
      --tag) require_value "$1" "${2:-}"; tag="$2"; shift 2 ;;
      --skip-workshop) skip_workshop=true; shift ;;
      -h|--help) usage; return 0 ;;
      *) die "unknown option: $1" ;;
    esac
  done
  require_command docker
  require_command git
  require_command python3
  require_command curl

  if [[ "${skip_workshop}" != true ]]; then
    if [[ ! -d "${workdir}/.git" ]]; then
      git clone --quiet "${WORKSHOP_REPO}" "${workdir}"
    fi
    git -C "${workdir}" fetch --quiet origin
    git -C "${workdir}" checkout --quiet "${WORKSHOP_COMMIT}"
    sed -i "s|${FFMPEG_FROM}|${FFMPEG_TO}|" "${workdir}/docker/sim/Dockerfile"
    fetch_lfs_assets "${workdir}"
    docker build -t "${workshop_tag}" -f "${workdir}/docker/sim/Dockerfile" "${workdir}"
  fi
  [[ -d "${workdir}/source/sim_to_real_so101" ]] || die "workshop source not found under ${workdir}; run without --skip-workshop or pass --workdir"
  docker build -t "${tag}" \
    --build-arg "WORKSHOP_IMAGE=${workshop_tag}" \
    --build-context "runtime=${RUNTIME_DIR}" \
    --build-context "workshop=${workdir}" \
    -f "${EXAMPLE_DIR}/docker/Dockerfile" "${EXAMPLE_DIR}"
  printf '%s\n' "${tag}"
}

main "$@"
