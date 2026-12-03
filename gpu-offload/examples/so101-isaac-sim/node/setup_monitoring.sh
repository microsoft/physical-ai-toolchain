#!/usr/bin/env bash
# Copyright (c) Microsoft Corporation.
# SPDX-License-Identifier: MIT
#
# Lab cluster: Prometheus, dcgm-exporter, and Grafana with the inference fleet board,
# in namespace xavier-monitoring. Prometheus scrapes annotated pods: the orchestrator
# (its /metrics covers every inference server, the overflow VM's included, since
# nothing can scrape the VM) and dcgm-exporter on each GPU node. Run before
# setup_orchestrator.sh, which then evaluates its edge trigger as PromQL here.
# See specifications/inference-orchestrator.design.md (Metrics).
set -euo pipefail
# shellcheck source=common.sh
source "$(dirname "${BASH_SOURCE[0]}")/common.sh"

MONITORING_DIR="${EXAMPLE_DIR}/monitoring"
PROMETHEUS_IMAGE="prom/prometheus:v3.15.1"
GRAFANA_IMAGE="grafana/grafana:13.2.5"
DCGM_IMAGE="nvcr.io/nvidia/k8s/dcgm-exporter:4.5.2-4.8.1-ubuntu22.04"
GRAFANA_NODE_PORT="${GRAFANA_NODE_PORT:-30300}"
PROMETHEUS_NODE_PORT="${PROMETHEUS_NODE_PORT:-30090}"

usage() {
  cat << USAGE
Usage: setup_monitoring.sh [--remove]

  --remove   Delete namespace ${MONITORING_NAMESPACE} (the orchestrator's query triggers then have no data)

Grafana on NodePort ${GRAFANA_NODE_PORT} (GRAFANA_NODE_PORT), anonymous viewers allowed;
Prometheus on NodePort ${PROMETHEUS_NODE_PORT} (PROMETHEUS_NODE_PORT).
USAGE
}

checksum() { sha256sum < "$1" | cut -c1-16; }

config_maps() {
  local name file
  for name in prometheus-config:prometheus.yml dcgm-counters:dcgm-counters.csv xavier-dashboards:xavier-fleet.dashboard.json; do
    file="${name#*:}"
    kubectl create configmap "${name%%:*}" -n "${MONITORING_NAMESPACE}" --from-file="${MONITORING_DIR}/${file}" \
      --dry-run=client -o yaml | kubectl apply -f - > /dev/null
  done
  if ! kubectl get secret grafana-admin -n "${MONITORING_NAMESPACE}" > /dev/null 2>&1; then
    kubectl create secret generic grafana-admin -n "${MONITORING_NAMESPACE}" \
      --from-literal=password="$(openssl rand -hex 12)" > /dev/null
  fi
}

apply_manifests() {
  # the checksum annotations roll a pod when its mounted file changes
  kubectl apply -f - > /dev/null << YAML
apiVersion: v1
kind: ServiceAccount
metadata: {name: prometheus, namespace: ${MONITORING_NAMESPACE}}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: {name: xavier-monitoring-prometheus}
rules:
  - apiGroups: [""]
    resources: [pods]
    verbs: [get, list, watch]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata: {name: xavier-monitoring-prometheus}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: ClusterRole, name: xavier-monitoring-prometheus}
subjects: [{kind: ServiceAccount, name: prometheus, namespace: ${MONITORING_NAMESPACE}}]
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: prometheus, namespace: ${MONITORING_NAMESPACE}}
spec:
  replicas: 1
  strategy: {type: Recreate}
  selector: {matchLabels: {app: prometheus}}
  template:
    metadata:
      labels: {app: prometheus}
      annotations: {checksum/config: "$(checksum "${MONITORING_DIR}/prometheus.yml")"}
    spec:
      serviceAccountName: prometheus
      nodeSelector: {kubernetes.io/hostname: ${OFFLOAD_NODE}}
      securityContext: {runAsNonRoot: true, runAsUser: 65534, fsGroup: 65534}
      containers:
        - name: prometheus
          image: ${PROMETHEUS_IMAGE}
          args: [--config.file=/etc/prometheus/prometheus.yml, --storage.tsdb.path=/prometheus,
                 --storage.tsdb.retention.time=2d]
          ports: [{name: http, containerPort: 9090}]
          readinessProbe: {httpGet: {path: /-/ready, port: http}, periodSeconds: 5}
          resources: {requests: {cpu: 100m, memory: 256Mi}, limits: {memory: 1Gi}}
          volumeMounts:
            - {name: config, mountPath: /etc/prometheus}
            - {name: data, mountPath: /prometheus}
      volumes:
        - {name: config, configMap: {name: prometheus-config}}
        - {name: data, emptyDir: {sizeLimit: 2Gi}}
---
apiVersion: v1
kind: Service
metadata: {name: prometheus, namespace: ${MONITORING_NAMESPACE}}
spec:
  type: NodePort
  selector: {app: prometheus}
  ports: [{name: http, port: 9090, targetPort: http, nodePort: ${PROMETHEUS_NODE_PORT}}]
---
# GPU metrics per node without taking a GPU: the nvidia runtime exposes every device
apiVersion: apps/v1
kind: DaemonSet
metadata: {name: dcgm-exporter, namespace: ${MONITORING_NAMESPACE}}
spec:
  selector: {matchLabels: {app: dcgm-exporter}}
  template:
    metadata:
      labels: {app: dcgm-exporter}
      annotations:
        prometheus.io/scrape: "true"
        prometheus.io/port: "9400"
        prometheus.io/path: /metrics
        checksum/counters: "$(checksum "${MONITORING_DIR}/dcgm-counters.csv")"
    spec:
      runtimeClassName: nvidia
      containers:
        - name: dcgm-exporter
          image: ${DCGM_IMAGE}
          args: [-f, /etc/dcgm-exporter/counters/dcgm-counters.csv]
          env:
            - {name: NVIDIA_VISIBLE_DEVICES, value: all}
          ports: [{name: metrics, containerPort: 9400}]
          resources: {requests: {cpu: 50m, memory: 128Mi}, limits: {memory: 512Mi}}
          volumeMounts: [{name: counters, mountPath: /etc/dcgm-exporter/counters}]
      volumes: [{name: counters, configMap: {name: dcgm-counters}}]
---
apiVersion: v1
kind: ConfigMap
metadata: {name: grafana-provisioning, namespace: ${MONITORING_NAMESPACE}}
data:
  datasources.yaml: |
    apiVersion: 1
    datasources:
      - {name: Prometheus, uid: prometheus, type: prometheus, access: proxy, isDefault: true,
         url: "http://prometheus:9090", jsonData: {timeInterval: 5s}}
  dashboards.yaml: |
    apiVersion: 1
    providers:
      - {name: xavier, folder: Xavier, type: file, options: {path: /var/lib/grafana/dashboards}}
---
apiVersion: apps/v1
kind: Deployment
metadata: {name: grafana, namespace: ${MONITORING_NAMESPACE}}
spec:
  replicas: 1
  selector: {matchLabels: {app: grafana}}
  template:
    metadata:
      labels: {app: grafana}
      annotations: {checksum/dashboard: "$(checksum "${MONITORING_DIR}/xavier-fleet.dashboard.json")"}
    spec:
      nodeSelector: {kubernetes.io/hostname: ${OFFLOAD_NODE}}
      securityContext: {runAsNonRoot: true, runAsUser: 472, fsGroup: 472}
      containers:
        - name: grafana
          image: ${GRAFANA_IMAGE}
          env:
            - {name: GF_AUTH_ANONYMOUS_ENABLED, value: "true"}
            - {name: GF_AUTH_ANONYMOUS_ORG_ROLE, value: Viewer}
            - {name: GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH, value: /var/lib/grafana/dashboards/xavier-fleet.dashboard.json}
            - {name: GF_ANALYTICS_REPORTING_ENABLED, value: "false"}
            - {name: GF_ANALYTICS_CHECK_FOR_UPDATES, value: "false"}
            - name: GF_SECURITY_ADMIN_PASSWORD
              valueFrom: {secretKeyRef: {name: grafana-admin, key: password}}
          ports: [{name: http, containerPort: 3000}]
          readinessProbe: {httpGet: {path: /api/health, port: http}, periodSeconds: 5}
          resources: {requests: {cpu: 50m, memory: 128Mi}, limits: {memory: 512Mi}}
          volumeMounts:
            - {name: data, mountPath: /var/lib/grafana}
            - {name: provisioning, mountPath: /etc/grafana/provisioning/datasources/datasources.yaml, subPath: datasources.yaml}
            - {name: provisioning, mountPath: /etc/grafana/provisioning/dashboards/dashboards.yaml, subPath: dashboards.yaml}
            - {name: dashboards, mountPath: /var/lib/grafana/dashboards}
      volumes:
        - {name: data, emptyDir: {}}
        - {name: provisioning, configMap: {name: grafana-provisioning}}
        - {name: dashboards, configMap: {name: xavier-dashboards}}
---
apiVersion: v1
kind: Service
metadata: {name: grafana, namespace: ${MONITORING_NAMESPACE}}
spec:
  type: NodePort
  selector: {app: grafana}
  ports: [{name: http, port: 3000, targetPort: http, nodePort: ${GRAFANA_NODE_PORT}}]
YAML
}

main() {
  case "${1:-}" in
    --remove)
      kubectl delete namespace "${MONITORING_NAMESPACE}" --ignore-not-found
      kubectl delete clusterrole,clusterrolebinding xavier-monitoring-prometheus --ignore-not-found
      return 0 ;;
    -h|--help) usage; return 0 ;;
    "") ;;
    *) die "unknown option: $1" ;;
  esac
  info "monitoring in ${MONITORING_NAMESPACE}: Prometheus, dcgm-exporter, Grafana"
  kubectl create namespace "${MONITORING_NAMESPACE}" --dry-run=client -o yaml | kubectl apply -f - > /dev/null
  config_maps
  apply_manifests
  local name
  for name in deployment/prometheus deployment/grafana daemonset/dcgm-exporter; do
    kubectl rollout status "${name}" -n "${MONITORING_NAMESPACE}" --timeout=300s > /dev/null \
      || die "${name} did not start; kubectl describe -n ${MONITORING_NAMESPACE} ${name}"
  done
  cat << NEXT

Monitoring ready (from a machine on the lab network):

  Grafana     http://${ROBOTS_PUBLIC_IP}:${GRAFANA_NODE_PORT}/   board "Xavier inference fleet"
              admin password: kubectl get secret grafana-admin -n ${MONITORING_NAMESPACE} -o jsonpath='{.data.password}' | base64 -d
  Prometheus  http://${ROBOTS_PUBLIC_IP}:${PROMETHEUS_NODE_PORT}/

Then (re)run setup_orchestrator.sh: its edge trigger becomes a PromQL query here.

NEXT
}

main "$@"; exit $?  # exit before reading further: the file may change while it runs
