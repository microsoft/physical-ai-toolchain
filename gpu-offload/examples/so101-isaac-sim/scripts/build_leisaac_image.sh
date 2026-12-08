#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Build so101-sim-fleet:leisaac: LightwheelAI/leisaac at a pinned commit, with the
# Xavier tutorial's changes (docker/leisaac.patch), layered onto the fleet image.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
EXAMPLE_DIR="$(dirname "${SCRIPT_DIR}")"
LEISAAC_REPO="https://github.com/LightwheelAI/leisaac.git"
LEISAAC_COMMIT="${LEISAAC_COMMIT:-ef16f985e3bb2bf6f3012d0a40c2ca5c17c31cb6}"

usage() {
  cat <<'USAGE'
Usage: build_leisaac_image.sh [--workdir DIR] [--base IMAGE] [--tag IMAGE]

  --workdir DIR   leisaac clone the build resets to the pinned commit (default: ~/.cache/so101-leisaac);
                  another repository, or another checkout with uncommitted changes, is refused
  --base IMAGE    Fleet image to layer onto (default: so101-sim-fleet:latest, from build_container.sh)
  --tag IMAGE     Result (default: so101-sim-fleet:leisaac)
USAGE
}

main() {
  local workdir="${HOME}/.cache/so101-leisaac" base="so101-sim-fleet:latest" tag="so101-sim-fleet:leisaac"
  while (( $# > 0 )); do
    case "$1" in
      --workdir) workdir="$2"; shift 2 ;;
      --base) base="$2"; shift 2 ;;
      --tag) tag="$2"; shift 2 ;;
      -h|--help) usage; return 0 ;;
      *) echo "unknown option: $1" >&2; usage; return 1 ;;
    esac
  done
  if [[ ! -d "${workdir}/.git" ]]; then
    [[ ! -e "${workdir}" ]] || { echo "${workdir} exists and is not a git checkout; pass another --workdir" >&2; return 1; }
    git clone --quiet "${LEISAAC_REPO}" "${workdir}"
  elif [[ "$(git -C "${workdir}" remote get-url origin 2> /dev/null)" != "${LEISAAC_REPO}" ]]; then
    echo "${workdir} is not a clone of ${LEISAAC_REPO}; pass another --workdir" >&2
    return 1
  elif [[ "${workdir}" != "${HOME}/.cache/so101-leisaac" && -n "$(git -C "${workdir}" status --porcelain)" ]]; then
    # the default clone is the script's own; another checkout may hold someone's work
    echo "${workdir} has uncommitted changes, which the build would discard; pass another --workdir" >&2
    return 1
  fi
  git -C "${workdir}" fetch --quiet origin
  git -C "${workdir}" checkout --quiet --force "${LEISAAC_COMMIT}"
  git -C "${workdir}" reset --quiet --hard "${LEISAAC_COMMIT}"
  # files the patch added on an earlier run are untracked and survive the reset
  git -C "${workdir}" clean --quiet -fdx
  git -C "${workdir}" apply "${EXAMPLE_DIR}/docker/leisaac.patch"
  docker build -f "${EXAMPLE_DIR}/docker/Dockerfile.leisaac" \
    --build-context "leisaac=${workdir}" \
    --build-arg "BASE=${base}" \
    -t "${tag}" "${EXAMPLE_DIR}/docker"
}

main "$@"; exit $?  # exit before reading further: the file may change while it runs
