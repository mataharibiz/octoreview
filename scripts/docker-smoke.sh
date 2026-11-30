#!/usr/bin/env bash
# Smoke-test a built server image (`make docker-smoke`; the CI `docker` job runs the same).
# Usage: scripts/docker-smoke.sh <image>
# Names the failing step. Uses throwaway secrets and a SQLite database inside the container.
set -euo pipefail
image=$1
port=${DOCKER_SMOKE_PORT:-58000}
name=octoreview-docker-smoke-$$

env_args=(
  -e DJANGO_SECRET_KEY=docker-smoke-not-a-real-secret
  -e OCTOREVIEW_SERVICE_TOKEN_PEPPER=docker-smoke-pepper
  -e OCTOREVIEW_ERASURE_HMAC_KEY=docker-smoke-erasure-key
  -e OCTOREVIEW_STORAGE_LOCATION_ID=docker-smoke
  -e OCTOREVIEW_PUBLIC_BASE_URL="http://localhost:$port"
  -e OCTOREVIEW_MEDIA_ROOT=/var/lib/octoreview/media
  -e OCTOREVIEW_MEDIA_TOKEN_SECRET=docker-smoke-media-secret
  -e DATABASE_URL=sqlite:////tmp/octoreview-smoke.sqlite3
  -e DJANGO_ALLOWED_HOSTS=localhost
)

fail() {
  echo "docker-smoke: FAILED at $1" >&2
  if docker container inspect "$name" >/dev/null 2>&1; then docker logs "$name" >&2 || true; fi
  exit 1
}
ok() { echo "  $1: ok"; }
trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT

uid=$(docker run --rm --entrypoint id "$image" -u) || fail "non_root"
[ "$uid" = 1001 ] || fail "non_root (uid $uid)"
ok non_root

docker run --rm --entrypoint python "$image" -c "import boto3" || fail "s3_extra"
ok s3_extra

if docker run --rm --entrypoint python "$image" -c "import pytest" 2>/dev/null; then
  fail "no_dev_tools (pytest is installed)"
fi
ok no_dev_tools

docker run --rm "${env_args[@]}" "$image" python manage.py check >/dev/null || fail "manage_check"
ok manage_check

# The entrypoint refuses to start a misconfigured container (here: no secrets, DEBUG off).
if docker run --rm -e DATABASE_URL=sqlite:////tmp/x.sqlite3 "$image" true >/dev/null 2>&1; then
  fail "fail_closed (a container without secrets started)"
fi
ok fail_closed

docker run -d --name "$name" "${env_args[@]}" -p "$port:8000" "$image" \
  sh -c 'python manage.py migrate --noinput >/dev/null && exec gunicorn config.wsgi:application' \
  >/dev/null || fail "start"
for path in live ready; do
  served=0
  for _ in $(seq 1 30); do
    if [ -z "$(docker ps -q --filter "name=^${name}$")" ]; then fail "start (the container exited)"; fi
    if curl -fsS "http://localhost:$port/api/v1/health/$path" >/dev/null 2>&1; then
      served=1
      break
    fi
    sleep 1
  done
  [ "$served" = 1 ] || fail "health_$path"
  ok "health_$path"
done

status=$(curl -s -o /dev/null -w '%{http_code}' "http://localhost:$port/admin/")
[ "$status" = 404 ] || fail "admin_off (HTTP $status; the console must be opt-in)"
ok admin_off

# The schema and docs pages (docs/spec.md section 5.4), on by default and read-only. The expected
# policy restates DOCS_CSP in octoreview/openapi/views.py on purpose: if the two drift, this step
# fails. Directives compare as a set, and exactly one policy header is allowed.
expected_csp="default-src 'self'; base-uri 'self'; form-action 'self'; \
script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; \
font-src 'self' data:; connect-src 'self'; worker-src 'self' blob:; child-src blob:"
csp_set() { tr ';' '\n' | sed 's/^ *//; s/ *$//' | grep -v '^$' | sort | paste -sd';' -; }
base="http://localhost:$port"
schema=$(curl -s -w '\n%{http_code}' "$base/api/schema/")
status=${schema##*$'\n'}
[ "$status" = 200 ] || fail "docs (schema answered $status)"
[ "${schema%%$'\n'*}" = "openapi: 3.1.0" ] || fail "docs (the schema does not start with openapi: 3.1.0)"
assets=""
for page in /api/docs/swagger/ /api/docs/redoc/; do
  response=$(curl -s -D - "$base$page" | tr -d '\r')
  headers=${response%%$'\n\n'*}
  html=${response#*$'\n\n'}
  status=$(awk 'NR == 1 { print $2 }' <<<"$headers")
  [ "$status" = 200 ] || fail "docs ($page answered $status)"
  policies=$(grep -ci '^content-security-policy:' <<<"$headers" || true)
  [ "$policies" = 1 ] || fail "docs ($page sends $policies Content-Security-Policy headers)"
  got=$(grep -i '^content-security-policy:' <<<"$headers" | cut -d: -f2- | csp_set)
  want=$(printf '%s' "$expected_csp" | csp_set)
  [ "$got" = "$want" ] || fail "docs (CSP directives differ: expected $want got $got; update \
DOCS_CSP in octoreview/openapi/views.py and scripts/docker-smoke.sh together)"
  # A bare // grep would match comments in drf-spectacular's inlined swagger_ui.js.
  if [[ $html =~ https?:// ]]; then fail "docs ($page contains an absolute URL)"; fi
  refs=$(grep -oE '(src|href)="[^"]+"' <<<"$html" | sed -E 's/^(src|href)="//; s/"$//' | sort -u || true)
  case $'\n'"$refs" in
    *$'\n'/api/static/drf_spectacular_sidecar/*) ;;
    *) fail "docs ($page references no /api/static/drf_spectacular_sidecar/ asset)" ;;
  esac
  while read -r ref; do
    case $ref in
      //*) fail "docs ($ref has more than one leading slash)" ;;
      /api/static/*) assets="$assets $ref" ;;
      /api/schema/) ;;
      *) fail "docs ($page references $ref, outside /api/static/ and /api/schema/)" ;;
    esac
  done <<<"$refs"
  if [ "$page" = /api/docs/swagger/ ]; then
    [[ $html == *'"supportedSubmitMethods": []'* ]] || fail "docs (Swagger's Try it out is on by default)"
    [[ $html == *'.swagger-ui .auth-wrapper, .swagger-ui .authorization__btn { display: none; }'* ]] ||
      fail "docs (Swagger does not hide Authorize while read-only)"
  fi
done
for asset in $(printf '%s\n' $assets | sort -u); do
  asset_headers=$(curl -s -o /dev/null -D - "$base$asset" | tr -d '\r')
  status=$(awk 'NR == 1 { print $2 }' <<<"$asset_headers")
  [ "$status" = 200 ] || fail "docs ($asset answered $status)"
  if grep -qi '^access-control-allow-origin:' <<<"$asset_headers"; then
    fail "docs ($asset sends Access-Control-Allow-Origin)"
  fi
done
# The sidecar's OAuth2 redirect page serves no flow here; the image leaves it uncollected.
status=$(curl -s -o /dev/null -w '%{http_code}' \
  "$base/api/static/drf_spectacular_sidecar/swagger-ui-dist/oauth2-redirect.html")
[ "$status" = 404 ] || fail "docs (oauth2-redirect.html answered $status)"
ok docs

# A HEAD response carries no body (docs/spec.md section 5). gunicorn writes whatever the
# application returns and Django's test client hides it, so send a raw HEAD inside the container
# and count the bytes after the headers. Connection: close, or the read waits out gunicorn's
# keepalive (gunicorn.conf.py). Prints "<status> <body bytes> <Content-Length or ->".
head_probe() {
  docker exec "$name" python -c '
import socket, sys
request = f"HEAD {sys.argv[1]} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
data = b""
with socket.create_connection(("127.0.0.1", 8000), timeout=10) as sock:
    sock.sendall(request.encode())
    while chunk := sock.recv(65536):
        data += chunk
headers, _, body = data.partition(b"\r\n\r\n")
lines = headers.decode("latin-1").split("\r\n")
length = next((v.strip() for k, _, v in (h.partition(":") for h in lines[1:])
               if k.lower() == "content-length"), "-")
print(lines[0].split(" ", 2)[1], len(body), length)
' "$1"
}
# An /api/v1 GET operation accepts GET only, so HEAD answers 405 (TODOS PLT-15).
probe=$(head_probe /api/v1/health/live) || fail "head (no answer from /api/v1/health/live)"
read -r status bytes _ <<<"$probe"
[ "$bytes" = 0 ] || fail "head (/api/v1/health/live: $bytes body bytes after a HEAD)"
[ "$status" = 405 ] || fail "head (/api/v1/health/live answered $status)"
# The schema answers HEAD with the GET status and the file's Content-Length, and no body.
probe=$(head_probe /api/schema/) || fail "head (no answer from /api/schema/)"
read -r status bytes length <<<"$probe"
size=$(docker exec "$name" stat -c %s /app/docs/openapi.yaml)
[ "$bytes" = 0 ] || fail "head (/api/schema/: $bytes body bytes after a HEAD)"
[ "$status" = 200 ] && [ "$length" = "$size" ] ||
  fail "head (/api/schema/ answered $status, Content-Length $length; the file has $size bytes)"
ok head

docker logs "$name" 2>&1 | grep -q '"Using worker: gthread"' || fail "gthread"
ok gthread
# Every log line is JSON (docs/spec.md section 16): no plain-text banner leaks into the stream.
docker logs "$name" 2>&1 | python3 -c '
import json, sys
for line in sys.stdin:
    if line.strip():
        json.loads(line)
' || fail "json_logs"
ok json_logs
# The console, when enabled, renders and its collected static files serve through WhiteNoise.
# This container also turns the docs off: their routes answer the JSON 404, and the console
# still renders without them.
admin=$name-admin
admin_port=$((port + 1))
trap 'docker rm -f "$name" "$admin" >/dev/null 2>&1 || true' EXIT
docker run -d --name "$admin" "${env_args[@]}" -e OCTOREVIEW_ADMIN_ENABLED=true \
  -e OCTOREVIEW_API_DOCS_ENABLED=false \
  -e OCTOREVIEW_PUBLIC_BASE_URL="http://localhost:$admin_port" -p "$admin_port:8000" "$image" \
  >/dev/null || fail "admin_start"
login=""
for _ in $(seq 1 30); do
  if login=$(curl -fsS "http://localhost:$admin_port/admin/login/" 2>/dev/null); then break; fi
  sleep 1
done
[ -n "$login" ] || fail "admin_login"
ok admin_login
docs_off=$(curl -s -w '\n%{http_code}' "http://localhost:$admin_port/api/docs/swagger/")
status=${docs_off##*$'\n'}
code=$(printf '%s' "${docs_off%$'\n'*}" | python3 -c '
import json, sys
error = json.load(sys.stdin)["error"]
print(error["code"] if "/api/docs/swagger/" in error["message"] else "without-the-path")
' 2>/dev/null) || code=unparsable
[ "$status" = 404 ] && [ "$code" = not_found ] || fail "docs_off (HTTP $status, code $code)"
ok docs_off
stylesheet=$(printf '%s' "$login" | grep -o '/api/static/[^"]*\.css' | head -n1)
[ -n "$stylesheet" ] || fail "admin_static (the login page links no stylesheet)"
status=$(curl -s -o /dev/null -w '%{http_code}' "http://localhost:$admin_port$stylesheet")
[ "$status" = 200 ] || fail "admin_static ($stylesheet answered $status)"
ok admin_static
echo "docker-smoke: ok ($image)"
