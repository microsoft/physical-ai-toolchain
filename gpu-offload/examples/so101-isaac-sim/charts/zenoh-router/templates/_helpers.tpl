{{- define "zenoh-router.fullname" -}}
{{- if contains "zenoh-router" .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-zenoh-router" .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "zenoh-router.labels" -}}
app.kubernetes.io/name: zenoh-router
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "zenoh-router.selector" -}}
app.kubernetes.io/name: zenoh-router
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}
