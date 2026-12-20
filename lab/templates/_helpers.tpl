{{- define "direct.image" -}}
{{- $repo := required "Set repository to a private digest-preserving mirror" .Values.repository -}}
{{- if not (regexMatch "^[a-z0-9.-]+(:[0-9]+)?/[a-z0-9._/-]+$" $repo) -}}
{{- fail "Expected a registry/repository without a tag or digest" -}}
{{- end -}}
{{ $repo }}@sha256:0388c27489a8d55c267ef3b7bcf24fe9b40e5a7226a8f39531cca794bff311a7
{{- end -}}

{{- define "direct.labels" -}}
app.kubernetes.io/name: uos-direct
app.kubernetes.io/instance: {{ .Release.Name | quote }}
{{- end -}}

{{/* Call with (dict "root" $ "component" $component). */}}
{{- define "direct.container" -}}
{{- $r := index (.root.Values.resources | default dict) .component | default dict }}
image: {{ include "direct.image" .root | quote }}
imagePullPolicy: IfNotPresent
resources:
  requests:
    cpu: {{ dig "requests" "cpu" "100m" $r | quote }}
    memory: {{ dig "requests" "memory" "256Mi" $r | quote }}
  limits:
    memory: {{ dig "limits" "memory" "2Gi" $r | quote }}
{{- end -}}

{{- define "direct.command" -}}
{{- if eq .layout "split" }}
command: ["python3", "-u", "/bridge/bridge.py", "/bin/bash", "/lab/{{ .script }}.sh"]
{{- else }}
command: ["/bin/bash", "/lab/{{ .script }}.sh"]
{{- end }}
{{- end -}}

{{- define "direct.peerEnv" -}}
- {name: BRIDGE_ROLE, value: {{ .role }}}
- {name: RELEASE, value: {{ .release | quote }}}
{{- end -}}

{{- define "direct.peerMounts" -}}
- {name: bridge, mountPath: /bridge, readOnly: true}
- {name: peer, mountPath: /peer, readOnly: true}
{{- end -}}

{{/* The checksum and mounted file set must agree. */}}
{{- define "direct.scriptFiles" -}}
{{- dict
  "db" (list "db.sh")
  "mongo" (list "network/database.sh" "network/mongo-ready.sh")
  "core" (list "core/start.sh" "core/launch.py" "core/manager.py" "core/ready.sh")
  "identity" (list "identity/start.sh" "identity/ready.sh")
  "rabbit" (list "network/rabbit.sh")
  "network" (list "network/network.sh" "network/check-mongo.sh" "network/ready.sh")
  "tunnel" (list "network/tunnel.sh") | toJson -}}
{{- end -}}

{{- define "direct.scripts" -}}
{{- $scripts := include "direct.scriptFiles" . | fromJson }}
{{- $files := index $scripts .role }}
{{- if eq .role "app" }}
  {{- $files = concat $scripts.core $scripts.identity $scripts.rabbit $scripts.network $scripts.tunnel }}
{{- else if not (has .role (list "db" "mongo")) }}
  {{- $files = concat $files (list "split/bridge.py" "split/links.json") }}
{{- end }}
{{- range $path := $files }}
  {{- required (printf "Missing %s" $path) ($.root.Files.Get $path) | sha256sum }}
{{- end }}
{{- end -}}
