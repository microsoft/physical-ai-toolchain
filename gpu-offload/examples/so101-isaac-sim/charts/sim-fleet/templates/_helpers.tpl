{{- define "sim-fleet.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "sim-fleet.fullname" -}}
{{- printf "%s-%s" .Release.Name (include "sim-fleet.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "sim-fleet.labels" -}}
app.kubernetes.io/name: {{ include "sim-fleet.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "sim-fleet.offloadName" -}}
{{- printf "%s-offload" (include "sim-fleet.fullname" .) -}}
{{- end -}}
