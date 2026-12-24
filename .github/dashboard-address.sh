#!/usr/bin/env bash
# What the dashboard's address lets through, checked against the real Caddy rules.
# Only the last block of the Caddyfile runs: the others would ask for real certificates.
set -euo pipefail
dir=$(mktemp -d)
sed -n '/^http:\/\/:8081 {/,$p' caddy/Caddyfile >"$dir/Caddyfile"
chmod -R a+rX "$dir"
docker network create dash >/dev/null
# Stands in for the API, and answers with the path it was asked for.
docker run -d --network dash --name api caddy:2-alpine caddy respond --listen :8000 'api {http.request.uri}' >/dev/null
docker run -d --network dash --name edge -p 8081:8081 -v "$dir:/etc/caddy:ro" caddy:2-alpine >/dev/null
curl -s -o /dev/null --retry 20 --retry-delay 1 --retry-all-errors http://127.0.0.1:8081/

failed=0
expect() {
	got=$(curl -s --path-as-is -w ' %{http_code}' "http://127.0.0.1:8081$1")
	[[ "$got" == "$2" ]] && echo "ok   $1" || { echo "FAIL $1: got '$got', expected '$2'"; failed=1; }
}
expect / 'api /internal/dashboard/ 200'
expect '/?code=a' 'api /internal/dashboard/?code=a 200'
expect /app.js 'api /internal/dashboard/app.js 200'
expect /internal/v1/admin/me 'api /internal/v1/admin/me 200'
expect /internal/healthz 'api /internal/healthz 200'
expect /.well-known/orange-copy-paste.json 'api /.well-known/orange-copy-paste.json 200'
expect /internal/metrics ' 404'
expect /internal/readyz ' 404'
expect /x/../internal/metrics ' 404'
expect /%69nternal/metrics ' 404'
expect //internal/metrics ' 404'
expect /api/v1/sync 'api /internal/dashboard/api/v1/sync 200'
[[ $failed == 0 ]] || docker logs edge
exit $failed
