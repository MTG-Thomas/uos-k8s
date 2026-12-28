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
image: {{ include "direct.image" .root | quote }}
imagePullPolicy: IfNotPresent
{{ include "direct.resources" . }}
{{- end -}}

{{- /*
Readiness timing. Readiness only reports state: there are no liveness or
startup probes, so a failed probe never restarts a container, and the
headless Services publish unready peers. Ask for a sustained failure before
a role reports unready, and allow slow answers on a busy shared worker.
*/}}
{{- define "direct.probe" -}}
{{- $p := .root.Values.probes | default dict -}}
timeoutSeconds: {{ .timeout }}
periodSeconds: {{ .period | default (dig "periodSeconds" 15 $p) }}
failureThreshold: {{ dig "failureThreshold" 8 $p }}
{{- end }}

{{- /*
A lost DNS packet costs the resolver's timeout, 5 seconds by default. That
once used up a bridge connection's whole limit, so one lost lookup failed the
request. Retry after 1 second and leave time to connect.
*/}}
{{- define "direct.dns" -}}
dnsConfig:
  options:
    - {name: timeout, value: "1"}
    - {name: attempts, value: "3"}
{{- end }}

{{- define "direct.resources" -}}
{{- $r := index (.root.Values.resources | default dict) .component | default dict -}}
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
{{/* Call with the root context. */}}
{{- define "direct.scriptFiles" -}}
{{- $files := dict
  "db" (list "db.sh")
  "mongo" (list "network/database.sh" "network/mongo-ready.sh")
  "core" (list "core/start.sh" "core/launch.py" "core/manager.py" "core/ready.sh")
  "identity" (list "identity/start.sh" "identity/ready.sh")
  "rabbit" (list "network/rabbit.sh")
  "network" (list "network/network.sh" "network/check-mongo.sh" "network/ready.sh")
  "tunnel" (list "network/tunnel.sh") }}
{{- if include "direct.database" . }}
  {{- $_ := set $files "db" (list "postgres/db.sh" "postgres/counts.sql") }}
  {{- $_ := set $files "identity" (list "postgres/identity.sh" "identity/start.sh" "identity/ready.sh") }}
{{- end }}
{{- if include "direct.network11" . }}
  {{- $_ := set $files "network" (list "network11/network.sh" "network11/systemctl.sh" "network/ready.sh") }}
  {{- $_ := set $files "netdb" (list "network11/netdb.sh") }}
  {{- $_ := set $files "core" (append $files.core "network11/ui.conf") }}
{{- end }}
{{- if include "direct.directory" . }}
  {{- $_ := set $files "identity" (append $files.identity "directory/directory.sh") }}
{{- end }}
{{- if include "direct.accessLogin" . }}
  {{- $_ := set $files "core" (concat $files.core (list "access/access.cjs" "access/access.html" "access/access.conf")) }}
{{- end }}
{{- toJson $files -}}
{{- end -}}

{{/* Non-empty when unifi-directory runs beside Identity. */}}
{{- define "direct.directory" -}}
{{- if (.Values.directory | default dict).enabled -}}
  {{- if not (include "direct.database" .) -}}
    {{- fail "directory requires the split layout and database.image" -}}
  {{- end -}}
true
{{- end -}}
{{- end -}}

{{/* Core's settings for signing in with Cloudflare Access, or empty. */}}
{{- define "direct.accessLogin" -}}
{{- $access := .Values.accessLogin | default dict -}}
{{- if $access.enabled -}}
  {{- if ne .Values.layout "split" -}}
    {{- fail "accessLogin requires the split layout" -}}
  {{- end -}}
  {{- if not (regexMatch "^[a-z0-9-]+$" ($access.team | default "")) -}}
    {{- fail "Set accessLogin.team to the Cloudflare Access team name" -}}
  {{- end -}}
  {{- if not (regexMatch "^[a-f0-9]{64}$" ($access.audience | default "")) -}}
    {{- fail "Set accessLogin.audience to the console application's audience tag" -}}
  {{- end -}}
  {{- $issuer := printf "https://%s.cloudflareaccess.com" $access.team -}}
  {{- dict "issuer" $issuer "audience" $access.audience "certs" (printf "%s/cdn-cgi/access/certs" $issuer) | toJson -}}
{{- end -}}
{{- end -}}

{{/* The bridge links. directory adds Core's path to the directory service. */}}
{{- define "direct.links" -}}
{{- $links := .Files.Get "split/links.json" | fromJson -}}
{{- if include "direct.directory" . -}}
  {{- $_ := set $links.identity "19083" (dict "to" 13080 "from" (list "core")) -}}
{{- end -}}
{{- toJson $links -}}
{{- end -}}

{{/* Non-empty when Core and Identity use an upstream PostgreSQL image. */}}
{{- define "direct.database" -}}
{{- with (.Values.database | default dict).image -}}
  {{- if ne $.Values.layout "split" -}}
    {{- fail "database.image requires the split layout" -}}
  {{- end -}}
  {{- if not (regexMatch "^[a-z0-9.-]+(:[0-9]+)?/[a-z0-9._/-]+@sha256:[a-f0-9]{64}$" .) -}}
    {{- fail "Set database.image to an upstream postgres image by digest" -}}
  {{- end -}}
true
{{- end -}}
{{- end -}}

{{/* Non-empty when the opt-in Network 11 rehearsal is enabled. */}}
{{- define "direct.network11" -}}
{{- if (.Values.network11 | default dict).enabled -}}
  {{- if ne .Values.layout "split" -}}
    {{- fail "network11 requires the split layout" -}}
  {{- end -}}
  {{- if not (regexMatch "^[a-z0-9.-]+(:[0-9]+)?/[a-z0-9._/-]+@sha256:[a-f0-9]{64}$" (.Values.network11.postgresImage | default "")) -}}
    {{- fail "Set network11.postgresImage to an upstream postgres image by digest" -}}
  {{- end -}}
true
{{- end -}}
{{- end -}}

{{- define "direct.scripts" -}}
{{- $scripts := include "direct.scriptFiles" .root | fromJson }}
{{- $files := index $scripts .role }}
{{- if eq .role "app" }}
  {{- $files = concat $scripts.core $scripts.identity $scripts.rabbit $scripts.network $scripts.tunnel }}
{{- else if not (has .role (list "db" "mongo" "netdb")) }}
  {{- $files = concat $files (list "split/bridge.py" "split/links.json") }}
{{- end }}
{{- range $path := $files }}
  {{- required (printf "Missing %s" $path) ($.root.Files.Get $path) | sha256sum }}
{{- end }}
{{- if and (has .role (list "core" "identity")) (include "direct.directory" .root) }}
  {{- include "direct.links" .root | sha256sum }}
{{- end }}
{{- if eq .role "core" }}
  {{- with include "direct.accessLogin" .root }}{{ . | sha256sum }}{{ end }}
{{- end }}
{{- end -}}
