{{/* Constant app name: the Prometheus job label (alerts.yml uses job="llm-gateway"). */}}
{{- define "llm-gateway.name" -}}
llm-gateway
{{- end }}

{{- define "llm-gateway.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default "llm-gateway" .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end }}

{{- define "llm-gateway.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{ include "llm-gateway.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{- define "llm-gateway.selectorLabels" -}}
app.kubernetes.io/name: {{ include "llm-gateway.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "llm-gateway.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "llm-gateway.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end }}

{{- define "llm-gateway.image" -}}
{{- printf "%s:%s" (required "image.repository is required (CI publishes no image; set your registry path)" .Values.image.repository) (default .Chart.AppVersion .Values.image.tag) -}}
{{- end }}

{{/* uvicorn's hard backstop must outlast the app's drain deadline (tests/unit/test_dockerfile_lifecycle.py). */}}
{{- define "llm-gateway.uvicornGraceSeconds" -}}
{{- add (int .Values.drain.timeoutSeconds) 5 -}}
{{- end }}

{{/* terminationGracePeriodSeconds = drain + preStop + margin; refuse to render if it cannot cover preStop + uvicorn backstop. */}}
{{- define "llm-gateway.terminationGraceSeconds" -}}
{{- $grace := add (int .Values.drain.timeoutSeconds) (int .Values.drain.preStopSleepSeconds) (int .Values.drain.marginSeconds) -}}
{{- $needed := add (int .Values.drain.preStopSleepSeconds) (int (include "llm-gateway.uvicornGraceSeconds" .)) -}}
{{- if lt (int $grace) (int $needed) -}}
{{- fail (printf "terminationGracePeriodSeconds (%d) must cover preStop + uvicorn graceful shutdown (%d); raise drain.marginSeconds" (int $grace) (int $needed)) -}}
{{- end -}}
{{- $grace -}}
{{- end }}

{{/* Replica floor the PDB and HPA reason about. */}}
{{- define "llm-gateway.minReplicas" -}}
{{- if .Values.autoscaling.enabled -}}{{ .Values.autoscaling.minReplicas }}{{- else -}}{{ .Values.replicaCount }}{{- end -}}
{{- end }}

{{- define "llm-gateway.secretName" -}}
{{- if .Values.secrets.existingSecret -}}{{ .Values.secrets.existingSecret }}{{- else -}}{{ include "llm-gateway.fullname" . }}{{- end -}}
{{- end }}

{{- define "llm-gateway.hasSecret" -}}
{{- if or .Values.secrets.existingSecret .Values.secrets.create -}}true{{- end -}}
{{- end }}
