{{/* Common labels */}}
{{- define "usagegate.labels" -}}
helm.sh/chart: {{ include "usagegate.chart" . }}
app.kubernetes.io/name: {{ include "usagegate.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{- define "usagegate.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "usagegate.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{- define "usagegate.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{- define "usagegate.secretName" -}}
{{- if .Values.secrets.create }}
{{- printf "%s-secrets" (include "usagegate.fullname" .) }}
{{- else }}
{{- required "set secrets.existingSecret, or secrets.create=true with the secret values" .Values.secrets.existingSecret }}
{{- end }}
{{- end }}

{{/* Hook annotations that make a resource exist before the migration job runs. */}}
{{- define "usagegate.preHook" -}}
"helm.sh/hook": pre-install,pre-upgrade
"helm.sh/hook-weight": "-10"
"helm.sh/hook-delete-policy": before-hook-creation
{{- end }}

{{- define "usagegate.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "usagegate.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{- define "usagegate.image" -}}
{{- if .Values.image.digest }}
{{- printf "%s@%s" .Values.image.repository .Values.image.digest }}
{{- else }}
{{- printf "%s:%s" .Values.image.repository (default .Chart.AppVersion .Values.image.tag) }}
{{- end }}
{{- end }}

{{- define "usagegate.pullSecrets" -}}
{{- with .Values.imagePullSecrets }}
imagePullSecrets: {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{/* Scheduling constraints for a component: call with (dict "root" $ "values" .Values.worker). */}}
{{- define "usagegate.scheduling" -}}
{{- with .values.affinity }}
affinity: {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .values.tolerations }}
tolerations: {{- toYaml . | nindent 2 }}
{{- end }}
{{- with .values.nodeSelector }}
nodeSelector: {{- toYaml . | nindent 2 }}
{{- end }}
{{- end }}

{{- define "usagegate.podSecurityContext" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
fsGroup: 10001
seccompProfile:
  type: RuntimeDefault
{{- end }}

{{- define "usagegate.containerSecurityContext" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop:
    - ALL
{{- end }}

{{- define "usagegate.appEnv" -}}
{{- range $key, $value := .Values.env }}
- name: {{ $key }}
  value: {{ $value | quote }}
{{- end }}
- name: USAGEGATE_DATABASE_URL
  valueFrom:
    secretKeyRef:
      name: {{ include "usagegate.secretName" . }}
      key: database-url
- name: USAGEGATE_LISTEN_DATABASE_URL
  valueFrom:
    secretKeyRef:
      name: {{ include "usagegate.secretName" . }}
      key: listen-database-url
- name: USAGEGATE_API_KEY_PEPPER
  valueFrom:
    secretKeyRef:
      name: {{ include "usagegate.secretName" . }}
      key: api-key-pepper
- name: USAGEGATE_BOOTSTRAP_TOKEN
  valueFrom:
    secretKeyRef:
      name: {{ include "usagegate.secretName" . }}
      key: bootstrap-token
      optional: true
{{- end }}

{{/* Labels that select the pods of one component. */}}
{{- define "usagegate.selector" -}}
app.kubernetes.io/name: {{ include "usagegate.name" .root }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end }}
