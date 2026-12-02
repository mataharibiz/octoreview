#!/usr/bin/env bash
# Smoke-test a deployed instance (docs/spec.md section 16; docs/operations.md "Smoke test"):
# health, create review, upload intent, PUT, complete, then fetch the media URL and compare the
# bytes. It deletes what it creates (the media item, then the review), and names the failed step,
# its request id and a one-line reason (scripts/report.py), never a response or a URL: they can
# carry a token, a signature or, echoed by a proxy, the key.
#
# Environment:
#   OCTOREVIEW_BASE_URL         the server, e.g. https://reviews.example.com
#   OCTOREVIEW_API_KEY          a key for the smoke application with reviews:read,
#                               reviews:write and media:write
#   OCTOREVIEW_TENANT_ID        the tenant the key is granted
#   OCTOREVIEW_SMOKE_APPLICATION_ID  a dedicated application for smoke runs (default: smoke)
#   OCTOREVIEW_CURL_MAX_TIME    seconds each request may take (default: 60)
#   OCTOREVIEW_CURL_CERT        a PEM client certificate for an mTLS ingress in front of the API
#                               (curl --cert; ~/.curlrc is not read), OCTOREVIEW_CURL_KEY its key
#   OCTOREVIEW_CURL_PROXY_CACERT  the CA bundle for an https:// proxy with a private CA
#   CURL_CA_BUNDLE, https_proxy  read by curl itself: export them, in ENV_FILE too
# Usage: scripts/smoke-upload.sh [ENV_FILE]   (an env file with those variables is sourced first)
set -euo pipefail
if [ "${1:-}" ]; then
  # shellcheck disable=SC1090
  . "$1"
fi
: "${OCTOREVIEW_BASE_URL:?set OCTOREVIEW_BASE_URL}"
: "${OCTOREVIEW_API_KEY:?set OCTOREVIEW_API_KEY}"
: "${OCTOREVIEW_TENANT_ID:?set OCTOREVIEW_TENANT_ID}"
base=${OCTOREVIEW_BASE_URL%/}
app=${OCTOREVIEW_SMOKE_APPLICATION_ID:-smoke}
# The helper sits beside the real script, also when this one runs through a symlink (a loop:
# stock macOS before 12.3 has no readlink -f). Without it every failure would lose its report.
self=$0
while [ -L "$self" ]; do
  link=$(readlink "$self")
  case $link in
    /*) self=$link ;;
    *) self=$(dirname "$self")/$link ;;
  esac
done
report=$(dirname "$self")/report.py
if [ ! -f "$report" ]; then
  echo "smoke-upload: $report is missing; run the script from its checkout" >&2
  exit 1
fi
# Every curl starts with "${curl_opts[@]}": -q, first (ignore ~/.curlrc, whose `verbose` would
# print the Authorization header), -g (no URL globbing, whose errors print the whole URL,
# signature included), and time limits, since -q also drops a `max-time` set there and a stalled
# transfer must still end: a request may take OCTOREVIEW_CURL_MAX_TIME seconds (default 60), its
# connection 10 of them.
curl_opts=(-q -g --connect-timeout 10 --max-time "${OCTOREVIEW_CURL_MAX_TIME:-60}")
# curl checks an https:// proxy against its built-in CA store, not CURL_CA_BUNDLE:
# OCTOREVIEW_CURL_PROXY_CACERT names the bundle for a proxy with a private CA.
if [ -n "${OCTOREVIEW_CURL_PROXY_CACERT:-}" ]; then
  curl_opts+=(--proxy-cacert "$OCTOREVIEW_CURL_PROXY_CACERT")
fi
# A request to the API's own origin starts with "${api_opts[@]}" instead: -q drops a client
# certificate set in ~/.curlrc too, so OCTOREVIEW_CURL_CERT (curl's --cert: a PEM file,
# FILE[:PASSWORD]) and OCTOREVIEW_CURL_KEY give the one an mTLS ingress in front of the API asks
# for. A store on another origin never gets it: one that asks for a certificate from its own CA
# would refuse the connection.
api_opts=("${curl_opts[@]}")
if [ -n "${OCTOREVIEW_CURL_CERT:-}" ]; then
  api_opts+=(--cert "$OCTOREVIEW_CURL_CERT")
fi
if [ -n "${OCTOREVIEW_CURL_KEY:-}" ]; then
  api_opts+=(--key "$OCTOREVIEW_CURL_KEY")
fi
work=$(mktemp -d)
review_id=""
media_id=""

# fail STEP STATUS REQUEST_ID [REASON_FILE]: names the step and its response's request id, prints
# REASON_FILE indented, and exits.
fail() {
  echo "smoke-upload: FAILED at $1 (HTTP $2, request id $3)" >&2
  if [ -s "${4:-}" ]; then
    awk '{ print "  " $0 }' "$4" >&2 || true
  fi
  exit 1
}
# Signed URLs read so far: every later report keeps them out too.
seen=""
# request_id HEADERS CODE BODY [URL]: the X-Request-Id (or a store's x-amz-request-id) of the
# response curl reported as CODE, else the request_id of its error envelope in BODY, or "-".
request_id() {
  REPORT_SECRETS="$OCTOREVIEW_API_KEY"$'\n'"$seen"$'\n'"${4:-}" \
    python3 -I "$report" request-id "$1" "$2" "$3" 2>/dev/null || echo -
}
# last_id: the request id of the last API response.
last_id() { request_id "$work/headers" "$last_code" "$work/body"; }
# reason BODY CURL_ERRORS [URL]: why the step failed, one masked line per cause, into stdout. Its
# own failure prints a fixed line: a traceback could quote what it was reading.
reason() {
  REPORT_SECRETS="$OCTOREVIEW_API_KEY"$'\n'"$seen"$'\n'"${3:-}" \
    python3 -I "$report" reason "$1" "$2" 2>/dev/null || echo "the reason could not be read"
}

# answered CODES: the status of the response a request got, from curl's "%{http_code}
# %{http_connect}": a proxy's refused CONNECT (403, 407) when nothing came through the tunnel.
answered() {
  local code=${1%% *} connect=${1##* }
  case $code:$connect in
    000:2??) echo "$code" ;;
    000:[1-9]??) echo "$connect" ;;
    *) echo "$code" ;;
  esac
}
# same_origin URL: whether URL has OCTOREVIEW_BASE_URL's scheme, host and port (an IP address
# however it is spelled: [0:0:0:0:0:0:0:1] is [::1]).
same_origin() {
  python3 -I -c 'import ipaddress, sys
from urllib.parse import urlsplit
def origin(url):
    parts = urlsplit(url)
    scheme, host = parts.scheme.lower(), parts.hostname
    try:
        host = ipaddress.ip_address(host).compressed
    except ValueError:
        pass
    return scheme, host, parts.port or {"http": 80, "https": 443}.get(scheme)
sys.exit(origin(sys.argv[1]) != origin(sys.argv[2]))' "$base" "$1" 2>/dev/null
}
# api STEP METHOD PATH [JSON]: the body lands in $work/body; a non-2xx fails STEP. last_step and
# last_code name the response for `field`.
api() {
  local step=$1 method=$2 path=$3 data=${4:-} status codes failed=""
  local args=(-sS -o "$work/body" -D "$work/headers" -w '%{http_code} %{http_connect}'
    -X "$method"
    -H "Authorization: Bearer $OCTOREVIEW_API_KEY" -H "X-Tenant-ID: $OCTOREVIEW_TENANT_ID")
  [ -n "$data" ] && args+=(-H 'Content-Type: application/json' -d "$data")
  # A connection error leaves curl's -o file as it was, and the last step's body can hold a signed
  # URL (docs/operations.md, "Token paths in logs"): clear it first.
  rm -f "$work/body" "$work/headers" "$work/curl-error"
  last_step=$step
  codes=$(curl "${api_opts[@]}" "${args[@]}" "$base/api/v1$path" 2>"$work/curl-error") ||
    failed=yes
  last_code=$(answered "$codes")
  status=$last_code
  if [ -n "$failed" ]; then
    # The transfer failed. What curl wrote may be part of a good response that carries a signed
    # URL, so none of it prints.
    status=000
    rm -f "$work/body"
  fi
  if [ "${status:0:1}" != 2 ]; then
    reason "$work/body" "$work/curl-error" >"$work/reason"
    fail "$step" "$status" "$(last_id)" "$work/reason"
  fi
}
# field EXPR [ARG...]: EXPR over the last API response (d) and the ARGs (a, as data: a value from a
# response never becomes code). A response without the value, or with null, fails that step.
field() {
  if ! python3 -I -c 'import json, sys
value = eval(sys.argv[2], {"d": json.load(open(sys.argv[1])), "a": sys.argv[3:]})
if value is None:
    sys.exit(1)
print(value)' "$work/body" "$@" 2>/dev/null; then
    echo "the response has no $1" >"$work/reason"
    fail "$last_step" "$last_code" "$(last_id)" "$work/reason"
  fi
}
# signed STEP OUT URL CURL_ARGS...: a request to a signed URL (the upload or the media), its body in
# OUT, its status in $signed_status and its request id in $signed_id. A non-2xx fails STEP with a
# reason; neither the URL nor the body prints.
signed() {
  local step=$1 out=$2 url=$3 code codes failed="" opts
  shift 3
  rm -f "$out" "$work/signed-headers" "$work/curl-error"
  # Only a plain http(s) URL: curl 8.13+ reads `--url @FILE` as a list of URLs (@- waits on
  # stdin), and a user:password@ in the host part would go out as Basic credentials.
  local plain=yes host=${url#*://}
  case $url in
    [Hh][Tt][Tt][Pp]://* | [Hh][Tt][Tt][Pp][Ss]://*) ;;
    *) plain=no ;;
  esac
  case ${host%%[/?#]*} in
    # Empty: curl reads http:///user:password@host as that host, with those credentials.
    "" | *@*) plain=no ;;
  esac
  if [ "$plain" = no ]; then
    echo "the URL from the API is not a plain http(s) URL" >"$work/reason"
    fail "$step" 000 - "$work/reason"
  fi
  # --url: the URL comes from a response, and must not reach curl's option parser.
  # ${1+"$@"}: the fetch passes no curl arguments, and bash 3.2 under set -u refuses a bare "$@".
  opts=("${curl_opts[@]}")
  if same_origin "$url"; then
    # Local storage: the URL is the API's own, behind the same ingress.
    opts=("${api_opts[@]}")
  fi
  codes=$(curl "${opts[@]}" -sS -o "$out" -D "$work/signed-headers" \
    -w '%{http_code} %{http_connect}' ${1+"$@"} --url "$url" 2>"$work/curl-error") || failed=yes
  code=$(answered "$codes")
  signed_status=$code
  if [ -n "$failed" ]; then
    signed_status=000
    rm -f "$out"
  fi
  signed_id=$(request_id "$work/signed-headers" "$code" "$out" "$url")
  if [ "${signed_status:0:1}" != 2 ]; then
    reason "$out" "$work/curl-error" "$url" >"$work/reason"
    fail "$step" "$signed_status" "$signed_id" "$work/reason"
  fi
}

cleanup() {
  status=$?
  # After a failed step: best effort, and quiet (-s without -S), since that step's report is the
  # verdict. A passing run has already deleted both through `api` and cleared the ids.
  if [ -n "$media_id" ]; then
    curl "${api_opts[@]}" -s -o /dev/null -X DELETE \
      -H "Authorization: Bearer $OCTOREVIEW_API_KEY" -H "X-Tenant-ID: $OCTOREVIEW_TENANT_ID" \
      "$base/api/v1/reviews/$review_id/media/$media_id?application_id=$app" || true
  fi
  if [ -n "$review_id" ]; then
    curl "${api_opts[@]}" -s -o /dev/null -X DELETE \
      -H "Authorization: Bearer $OCTOREVIEW_API_KEY" -H "X-Tenant-ID: $OCTOREVIEW_TENANT_ID" \
      "$base/api/v1/reviews/$review_id?application_id=$app" || true
  fi
  rm -rf "$work"
  exit "$status"
}
trap cleanup EXIT

python3 - "$work/photo.png" <<'PY'
import struct, sys, zlib
def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
png += chunk(b"IDAT", zlib.compress(b"\x00\x00\x99\xff")) + chunk(b"IEND", b"")
open(sys.argv[1], "wb").write(png)
PY
size=$(wc -c <"$work/photo.png" | tr -d ' ')
run="smoke-$(date +%s)-$RANDOM"

api health GET /health/ready
api create_review POST /reviews "{\"application_id\": \"$app\", \"entity_type\": \"smoke\",
  \"external_id\": \"$run\", \"author_id\": \"$run\", \"rating\": 5, \"title\": \"smoke\"}"
review_id=$(field 'd["data"]["id"]')
api create_upload POST "/reviews/$review_id/media?application_id=$app" \
  "{\"kind\": \"image\", \"content_type\": \"image/png\", \"size_bytes\": $size}"
media_id=$(field 'd["data"]["media"]["id"]')
upload_url=$(field 'd["data"]["upload"]["url"]')
seen="$seen"$'\n'"$upload_url"
put_args=(-X PUT --data-binary "@$work/photo.png")
# The upload headers, one "Name: value" line each, through a file and a read loop because stock
# macOS ships bash 3.2. A name that is not an HTTP token, or a value with a line break, fails
# create_upload: it could add a header of the API's choosing, or start a line with @, which
# curl -H reads as a file of headers to send. So does any name but Content-Type and a store's own
# x-amz-, x-goog- or x-ms- headers: the PUT must not carry credentials (Authorization, Cookie,
# Proxy-Authorization; the signed URL is the authorization) or framing (Content-Length, Host),
# and upload.headers never holds Content-Length (docs/spec.md 7.3). put_args is
# never empty, so no empty array is expanded under set -u (bash before 4.4 refuses that).
if ! python3 -I -c 'import json, re, sys
allowed = re.compile(r"content-type|x-(?:amz|goog|ms)-[a-z0-9-]+", re.IGNORECASE)
for name, value in json.load(open(sys.argv[1]))["data"]["upload"]["headers"].items():
    if not allowed.fullmatch(name) or re.search(r"[\r\n\0]", str(value)):
        sys.exit(1)
    print(f"{name}: {value}")' "$work/body" >"$work/put-headers" 2>/dev/null; then
  echo "the upload headers are missing, malformed or not Content-Type and x-amz/goog/ms-*" \
    >"$work/reason"
  fail "$last_step" "$last_code" "$(last_id)" "$work/reason"
fi
while IFS= read -r header; do
  put_args+=(-H "$header")
done <"$work/put-headers"
signed upload_put "$work/put-response" "$upload_url" "${put_args[@]}"
api complete POST "/reviews/$review_id/media/$media_id/complete?application_id=$app" '{}'
api read_review GET "/reviews/$review_id?application_id=$app"
url=$(field 'next(m["url"] for m in d["data"]["media"] if m["id"] == a[0])' "$media_id")
seen="$seen"$'\n'"$url"
signed media_fetch "$work/served.png" "$url"
problem=""
if [ "$signed_status" != 200 ]; then
  problem="expected HTTP 200 with the photo"
elif ! cmp -s "$work/photo.png" "$work/served.png"; then
  problem="served bytes differ from the upload"
fi
if [ -n "$problem" ]; then
  echo "$problem" >"$work/reason"
  fail media_fetch "$signed_status" "$signed_id" "$work/reason"
fi
# Cleanup is part of the verdict: a failed DELETE is reported like any step, and fails the run.
api delete_media DELETE "/reviews/$review_id/media/$media_id?application_id=$app"
# 200 with `deleting` means the store refused the object delete (docs/openapi.yaml deleteMedia).
# A status is never printed: only this script's own words reach the report. It is read into a
# variable first, so a reply without one stops here (set -e) after field's own report.
state=$(field 'd["data"]["status"]')
case $state in
  deleted) problem="" ;;
  deleting) problem="the store refused the object delete; cleanup_media retries it" ;;
  *) problem="the media is not deleted" ;;
esac
if [ -n "$problem" ]; then
  echo "$problem" >"$work/reason"
  fail delete_media "$last_code" "$(last_id)" "$work/reason"
fi
media_id=""
api delete_review DELETE "/reviews/$review_id?application_id=$app"
# A 2xx that is not the removed review (a gateway's fallback page) would leave the review behind.
state=$(field 'd["data"]["status"]')
if [ "$state" != removed ]; then
  echo "the review is not removed" >"$work/reason"
  fail delete_review "$last_code" "$(last_id)" "$work/reason"
fi
review_id=""
# No URL: OCTOREVIEW_BASE_URL may hold a gateway's user:password.
echo "smoke-upload: ok (review, upload, complete and media fetch; cleaned up)"
