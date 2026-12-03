#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Issue a TLS identity for a server outside the cluster from the controller's
# offload CA, so in-cluster clients redirected to it verify its certificate and
# it accepts theirs. Reads the CA Secret through kubectl and signs with openssl;
# the CA key never leaves this shell.
# cspell:ignore ecparam genkey CAcreateserial extfile

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
readonly SCRIPT_DIR
# shellcheck source=common.sh
source "${SCRIPT_DIR}/common.sh"

usage() {
  cat <<'USAGE'
Usage: issue_tls_identity.sh --out DIR [OPTIONS]

Options:
  --out DIR              Directory to write ca.pem, cert.pem, key.pem into (required)
  --name NAME            Common name of the identity (default: overflow-server)
  --workload-namespace NS  Namespace of the workloads it talks to (their robots or servers);
                         the runtime refuses peers from other namespaces
  --ip ADDRESS           IP address to list in the certificate; repeatable
  --days N               Validity in days (default: 365)
  --controller-namespace NS  Namespace holding the CA Secret (default: xavier-platform)
  --ca-secret NAME       CA Secret name (default: xavier-offload-ca)
  --context NAME         kubectl context (default: current)
  -h, --help             Show this help

The CA Secret is created by the controller the first time a workload runs with
tls: true, so deploy one such workload before issuing off-cluster identities.
Pass the directory to run_overflow_server.sh --tls-dir.

Controller-issued certificates name their namespace, and the runtime accepts
peers only from its own namespace (or REMOTER_TLS_PEER_NAMESPACES). Without
--workload-namespace the identity names none, which only suits a Zenoh router.
USAGE
}

main() {
  local out="" name="overflow-server" days=365 namespace="xavier-platform" secret="xavier-offload-ca" context=""
  local workload_namespace=""
  local -a ips=()
  while (( $# > 0 )); do
    case "$1" in
      --out) require_value "$1" "${2:-}"; out="$2"; shift 2 ;;
      --name) require_value "$1" "${2:-}"; name="$2"; shift 2 ;;
      --workload-namespace) require_value "$1" "${2:-}"; workload_namespace="$2"; shift 2 ;;
      --ip) require_value "$1" "${2:-}"; ips+=("$2"); shift 2 ;;
      --days) require_value "$1" "${2:-}"; days="$2"; shift 2 ;;
      --controller-namespace) require_value "$1" "${2:-}"; namespace="$2"; shift 2 ;;
      --ca-secret) require_value "$1" "${2:-}"; secret="$2"; shift 2 ;;
      --context) require_value "$1" "${2:-}"; context="$2"; shift 2 ;;
      -h|--help) usage; return 0 ;;
      *) die "unknown option: $1" ;;
    esac
  done
  [[ -n "${out}" ]] || die "--out is required"
  if [[ -n "${workload_namespace}" ]]; then
    [[ "${workload_namespace}" =~ ^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$ ]] \
      || die "--workload-namespace must be a Kubernetes namespace name, got: ${workload_namespace}"
  else
    printf '%s\n' "note: no --workload-namespace; in-cluster workloads refuse this identity (fine for a Zenoh router)" >&2
  fi
  [[ "${name}" =~ ^[A-Za-z0-9]([-.A-Za-z0-9]*[A-Za-z0-9])?$ ]] || die "--name must be a DNS name, got: ${name}"
  require_positive_integer --days "${days}"
  require_command kubectl
  require_command openssl
  require_command base64

  local -a kubectl_cmd=(kubectl)
  [[ -n "${context}" ]] && kubectl_cmd+=(--context "${context}")

  mkdir -p "${out}"
  chmod 700 "${out}"
  local work
  work="$(mktemp -d --suffix=-tls-identity)"
  # expand now: the local variable is gone by the time the trap runs
  # shellcheck disable=SC2064
  trap "rm -rf '${work}'" EXIT

  # ca.crt and tls.key are the controller's CA certificate and private key
  "${kubectl_cmd[@]}" get secret "${secret}" --namespace "${namespace}" -o jsonpath='{.data.ca\.crt}' | base64 -d > "${out}/ca.pem"
  "${kubectl_cmd[@]}" get secret "${secret}" --namespace "${namespace}" -o jsonpath='{.data.tls\.key}' | base64 -d > "${work}/ca.key"
  [[ -s "${out}/ca.pem" && -s "${work}/ca.key" ]] || die "CA Secret ${namespace}/${secret} has no ca.crt and tls.key; run a workload with tls: true first"
  chmod 600 "${work}/ca.key"

  local san="DNS:${name}"
  # the namespace the runtime checks peers against, as the controller writes it
  [[ -n "${workload_namespace}" ]] && san+=",URI:spiffe://xavier.offload/ns/${workload_namespace}/workload/${name}"
  local ip
  for ip in "${ips[@]+"${ips[@]}"}"; do
    san+=",IP:${ip}"
  done
  cat > "${work}/ext.cnf" <<EXT
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature, keyAgreement
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
extendedKeyUsage = serverAuth, clientAuth
subjectAltName = ${san}
EXT

  openssl ecparam -name prime256v1 -genkey -noout -out "${out}/key.pem" 2>/dev/null
  chmod 600 "${out}/key.pem"
  openssl req -new -key "${out}/key.pem" -subj "/CN=${name}" -out "${work}/req.csr" 2>/dev/null
  openssl x509 -req -in "${work}/req.csr" -CA "${out}/ca.pem" -CAkey "${work}/ca.key" -CAcreateserial \
    -days "${days}" -sha256 -extfile "${work}/ext.cnf" -out "${out}/cert.pem" 2>/dev/null \
    || die "could not sign the certificate; a CA from an older controller has no subject key identifier until the controller reconciles a tls: true workload, which adds it"
  openssl verify -CAfile "${out}/ca.pem" "${out}/cert.pem" >/dev/null
  printf '%s\n' "${out}"
}

main "$@"
