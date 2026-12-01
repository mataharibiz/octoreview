#!/usr/bin/env bash
# The curl quickstart (README; CI `compose-quickstart`): create a review, upload a photo through
# intent, PUT and complete, then read the rating summary and fetch the photo URL.
# Usage: scripts/quickstart.sh [path/to/.octoreview-dev.env]   (make up or make run writes it)
# Names the failed step and its request id; never prints the key. A failure prints only that
# step's own response: the review's body carries its signed media URL, and the upload and photo
# URLs carry a token or a signature (docs/operations.md, "Token paths in logs").
set -euo pipefail
env_file=${1:-.octoreview-dev.env}
if [ ! -f "$env_file" ]; then
  echo "quickstart: $env_file is missing; with Docker run make up, without Docker start make run (both write it)" >&2
  exit 1
fi
# shellcheck disable=SC1090
. "$env_file"
base=$OCTOREVIEW_BASE_URL
app=$OCTOREVIEW_APPLICATION_ID
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# fail STEP STATUS REQUEST_ID [FILE [HINT]]: names the step and its response's request id, prints
# FILE (that response's API error, or a reason written here) indented, then HINT, and exits.
fail() {
  echo "quickstart: FAILED at $1 (HTTP $2, request id $3)" >&2
  if [ -s "${4:-}" ]; then
    # awk, not sed: it ends a body's last line without a newline, so the hint starts on its own.
    awk '{ print "  " $0 }' "$4" >&2 || true
  fi
  if [ -n "${5:-}" ]; then
    echo "quickstart: $5" >&2
  fi
  exit 1
}

# request_id HEADERS: the final response's X-Request-Id, or an S3-compatible store's
# x-amz-request-id; "-" when there was none. curl -D also writes earlier header blocks (a proxy's
# CONNECT, 100 Continue, 103 Early Hints), so each status line starts the search over.
request_id() {
  local id
  id=$(awk '/^HTTP\// { id = "" }
    id == "" && tolower($0) ~ /^x-(amz-)?request-id:/ {
      id = $0; sub(/^[^:]*:[ \t]*/, "", id); sub(/[ \t\r]*$/, "", id) }
    END { print id }' "$1" 2>/dev/null) || true
  echo "${id:--}"
}

# Every curl starts with -q (ignore ~/.curlrc, whose `verbose` would print the Authorization header)
# and -g (no URL globbing, whose errors print the whole URL).

# api STEP METHOD PATH [JSON] -> the response body in $work/body; fails the step on a non-2xx.
api() {
  local step=$1 method=$2 path=$3 data=${4:-} status hint=""
  local args=(-sS -o "$work/body" -D "$work/headers" -w '%{http_code}' -X "$method"
    -H "Authorization: Bearer $OCTOREVIEW_API_KEY" -H "X-Tenant-ID: $OCTOREVIEW_TENANT_ID")
  [ -n "$data" ] && args+=(-H 'Content-Type: application/json' -d "$data")
  # A connection error leaves curl's -o file as it was: clear the last step's response first.
  rm -f "$work/body" "$work/headers"
  if ! status=$(curl -q -g "${args[@]}" "$base/api/v1$path"); then
    # The transfer failed. What curl wrote may be part of a good response, such as the review with
    # its signed media URL, so none of it prints.
    status=000
    rm -f "$work/body"
  fi
  if [ "${status:0:1}" != 2 ]; then
    if [ "$status" = 401 ]; then
      # Each path has its own database, so a key seeded by one is unknown to the other.
      hint="the key in $env_file is not live on $base; with Docker run make dev-env, without Docker restart make run"
    fi
    fail "$step" "$status" "$(request_id "$work/headers")" "$work/body" "$hint"
  fi
}
field() { python3 -c 'import json, sys; d = json.load(open(sys.argv[1])); print(eval(sys.argv[2], {"d": d}))' "$work/body" "$1"; }

# reason BODY CURL_ERRORS: why a signed-URL request failed, never the body or the URL, either of
# which can carry the token or signature. One line each: curl's own error, then the code and
# message of an API error or an S3-style XML error. A store or proxy may echo the request in
# those, so after decoding XML character references and percent escapes, URLs, token paths,
# X-Amz-* values and any long run with a digit (a signature or token however it is spelled) are
# masked, and each line is cut at 200 characters.
reason() {
  python3 - "$1" "$2" <<'PY'
import html, json, os, re, sys, urllib.parse


def read(path):
    return open(path, "rb").read() if os.path.exists(path) else b""


def opaque(match):
    return "<masked>" if re.search(r"\d", match.group()) else match.group()


def safe(text):
    text = urllib.parse.unquote(html.unescape(text))
    text = re.sub(r"[A-Za-z][\w+.-]*://\S+", "<url>", text)
    text = re.sub(r"/media-(files|uploads)/[^\s\"'<>]+", r"/media-\1/<token>", text)
    text = re.sub(r"(X-Amz-[\w-]+)=[^&\s\"'<>]*", r"\1=<masked>", text, flags=re.IGNORECASE)
    text = re.sub(r"[A-Za-z0-9_-]{20,}", opaque, text)
    text = "".join(ch if ch.isprintable() else " " for ch in text)
    return " ".join(text.split())[:200]


curl_error = read(sys.argv[2]).decode("utf-8", "replace").strip()
if curl_error:
    print(safe(curl_error))
raw = read(sys.argv[1])
line = ""
try:
    error = json.loads(raw)["error"]
    line = f"{error['code']}: {error['message']}"
except (ValueError, KeyError, TypeError):
    text = raw.decode("utf-8", "replace")
    code = re.search(r"<Code>([^<]{1,64})</Code>", text)
    message = re.search(r"<Message>([^<]{1,500})</Message>", text)
    if code:
        line = code.group(1) + (f": {message.group(1)}" if message else "")
    elif raw:
        line = f"the response is not an error envelope ({len(raw)} bytes)"
    elif not curl_error:
        line = "no response body"
if line:
    print(safe(line))
PY
}

# signed STEP OUT URL CURL_ARGS...: a request to a signed URL (the upload or the photo), its body
# in OUT and its status in $signed_status. A non-2xx fails STEP with this response's request id and
# a reason; neither the URL nor the body prints.
signed() {
  local step=$1 out=$2 url=$3
  shift 3
  rm -f "$out" "$work/signed-headers" "$work/curl-error"
  # ${1+"$@"}: the photo passes no curl arguments, and bash 3.2 under set -u refuses a bare "$@".
  # curl's own errors go through `reason` too: some name the URL.
  if ! signed_status=$(curl -q -g -sS -o "$out" -D "$work/signed-headers" -w '%{http_code}' \
    ${1+"$@"} "$url" 2>"$work/curl-error"); then
    signed_status=000
    rm -f "$out"
  fi
  if [ "${signed_status:0:1}" != 2 ]; then
    reason "$out" "$work/curl-error" >"$work/reason"
    fail "$step" "$signed_status" "$(request_id "$work/signed-headers")" "$work/reason"
  fi
}

# A real 1x1 PNG, so the photo also renders in a browser.
python3 - "$work/photo.png" <<'PY'
import struct, sys, zlib
def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
png += chunk(b"IDAT", zlib.compress(b"\x00\xff\x99\x00")) + chunk(b"IEND", b"")
open(sys.argv[1], "wb").write(png)
PY
size=$(wc -c <"$work/photo.png" | tr -d ' ')
author="quickstart-$(date +%s)-$RANDOM"

api create_review POST /reviews "{\"application_id\": \"$app\", \"entity_type\": \"product\",
  \"external_id\": \"sku-quickstart\", \"author_id\": \"$author\", \"rating\": 5,
  \"title\": \"Fits perfectly\", \"body\": \"Sent with the octoreview quickstart.\"}"
review_id=$(field 'd["data"]["id"]')
entity_id=$(field 'd["data"]["entity_id"]')

api create_upload POST "/reviews/$review_id/media?application_id=$app" \
  "{\"kind\": \"image\", \"content_type\": \"image/png\", \"size_bytes\": $size}"
media_id=$(field 'd["data"]["media"]["id"]')
upload_url=$(field 'd["data"]["upload"]["url"]')
put_args=(-X PUT --data-binary "@$work/photo.png")
# A read loop, because stock macOS ships bash 3.2. The headers go straight into put_args, which
# is never empty, so no empty array is expanded under set -u (bash before 4.4 refuses that).
while IFS= read -r header; do
  if [ -n "$header" ]; then put_args+=(-H "$header"); fi
done < <(field '"\n".join(f"{k}: {v}" for k, v in d["data"]["upload"]["headers"].items())')
signed upload_put "$work/put-response" "$upload_url" "${put_args[@]}"

api complete POST "/reviews/$review_id/media/$media_id/complete?application_id=$app" '{}'
api rating GET "/entities/$entity_id/rating?application_id=$app"
rating=$(field '"average {} from {} published review(s)".format(d["data"]["rating_average"], d["data"]["rating_count"])')
api review GET "/reviews/$review_id?application_id=$app"
photo_url=$(field 'd["data"]["media"][0]["url"]')
signed photo_get "$work/served.png" "$photo_url"
problem=""
if [ "$signed_status" != 200 ]; then
  problem="expected HTTP 200 with the photo"
elif ! cmp -s "$work/photo.png" "$work/served.png"; then
  problem="served bytes differ from the upload"
fi
if [ -n "$problem" ]; then
  echo "$problem" >"$work/reason"
  fail photo_get "$signed_status" "$(request_id "$work/signed-headers")" "$work/reason"
fi

echo "review: $review_id"
echo "rating: $rating"
echo "photo: $photo_url"
