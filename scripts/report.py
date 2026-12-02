"""Failure reports for the curl scripts, scripts/quickstart.sh and scripts/smoke-upload.sh.

A failed step prints its own response's request id and a short reason, never the response or a
URL: a response or a curl error can carry the API key (a proxy may echo the request), an upload
or media token, or a presigned signature (docs/operations.md, "Token paths in logs").

    report.py request-id HEADERS CODE BODY   the request id of the response curl reported as CODE
    report.py reason BODY CURL_ERRORS        one masked line per cause

Both keep out every value listed in the REPORT_SECRETS environment variable, one per line: the API
key, and the signed URL the step called, whose long path segments and query values count on their
own too.
"""

from __future__ import annotations

import html
import json
import os
import re
import sys
from urllib.parse import parse_qsl, unquote, urlsplit

# octoreview's own request id format (octoreview/core/middleware.py); S3's ids fit it too. A
# header value outside it (a URL, a path, control characters) is not printed.
REQUEST_ID = re.compile(r"[A-Za-z0-9._:-]{1,100}")
ID_HEADER = re.compile(r"x-(?:amz-)?request-id:[ \t]*(.*)", re.IGNORECASE)
# Every repeat is bounded, so a long run in an error costs linear time, not quadratic.
URL = re.compile(r"[A-Za-z][\w+.-]{0,31}://\S+")
TOKEN_PATH = re.compile(r"/media-(files|uploads)/[^\s\"'<>]+")
# X-Amz-Signature=..., or "X-Amz-Credential": "..." in a JSON body.
AMZ_VALUE = re.compile(
    r"(X-Amz-[\w-]{1,64})([\"']?\s{0,8}[=:]\s{0,8}[\"']?)[^&\s\"'<>,}]*", re.IGNORECASE
)
# An S3-style error document (AWS, the S3-compatible stores, GCS and Azure use the same shape).
XML_ERROR = re.compile(r"\s*(?:<\?xml[^>]*\?>\s*)?<Error>(.*)</Error>\s*", re.DOTALL)
# A token or signature however it is spelled: a long run with a digit in it.
OPAQUE = re.compile(r"[A-Za-z0-9_-]{20,}")
# Shorter URL parts ("api", "v1", a file name) are words, not secrets.
SECRET_PART = 16
LINE = 200
# Error documents are small: a body past this is not one, and need not fit in memory.
READ_LIMIT = 1 << 20


def read(path: str) -> bytes:
    """The first READ_LIMIT bytes of PATH (none when it does not exist)."""
    if not os.path.exists(path):
        return b""
    with open(path, "rb") as file:
        return file.read(READ_LIMIT)


def size(path: str) -> int:
    return os.path.getsize(path) if os.path.exists(path) else 0


def request_id(headers: str, code: str, body: str, masked: list[str]) -> str:
    """The id of the response curl reported as CODE, or "-".

    curl -D writes every header block it read: a proxy's CONNECT answer, 100 Continue, 103 Early
    Hints, then the response. The step's own block is the last one with CODE. There is none when
    the transfer died before a final response: curl then reports 000, or the 1xx it last read. A
    proxy that refused the tunnel gave the step's only response: the scripts pass its status.
    Without a usable header (a proxy may strip it, or join two), the error in BODY names the id:
    an API envelope's request_id, or an S3-style document's <RequestId>. An id that holds, or is
    part of, a value in MASKED is not printed either.
    """
    if code.startswith("1"):
        return "-"
    blocks: list[tuple[str, list[str]]] = []  # (status, its request id headers in order)
    # Split on HTTP's own line ends: str.splitlines() also breaks at \x85 or \x0c inside a value.
    for raw in read(headers).split(b"\n"):
        line = raw.rstrip(b"\r").decode("latin-1")
        if line.startswith("HTTP/"):
            fields = line.split()
            blocks.append((fields[1] if len(fields) > 1 else "", []))
        elif blocks:
            match = ID_HEADER.match(line)
            if match:
                # Spaces and tabs only: strip() would also drop \x85 and leave a clean-looking id.
                blocks[-1][1].append(match.group(1).strip(" \t"))
    own = [ids for status, ids in blocks if status == code]
    if not own:
        return "-"
    # Every id header of the final block (an ingress may join two in one), then the body's, read
    # only when no header will do.
    for rid in own[-1]:
        if usable(rid, masked):
            return rid
    for rid in body_ids(body):
        if usable(rid, masked):
            return rid
    return "-"


def usable(rid: str, masked: list[str]) -> bool:
    leaks = any(secret in rid or (len(rid) >= 8 and rid in secret) for secret in masked)
    return bool(REQUEST_ID.fullmatch(rid)) and not leaks


def body_ids(body: str) -> list[str]:
    """The request id an error body names: an API envelope's, or an S3-style document's."""
    raw = read(body)
    try:
        rid = json.loads(raw)["error"]["request_id"]
        return [rid] if isinstance(rid, str) else []
    except (ValueError, KeyError, TypeError):
        pass
    document = XML_ERROR.fullmatch(raw.decode("utf-8-sig", "replace"))
    found = re.search(r"<RequestId>([^<]{1,100})</RequestId>", document[1]) if document else None
    return [found[1].strip(" \t")] if found else []


def decoded(text: str) -> str | None:
    """TEXT without XML character references or percent escapes, however deeply nested."""
    for _ in range(5):
        plain = unquote(html.unescape(text))
        if plain == text:
            return text
        text = plain
    return None


def secrets() -> list[str]:
    values = []
    for value in os.environ.get("REPORT_SECRETS", "").splitlines():
        try:
            url = urlsplit(value)
        except ValueError:  # not a URL after all (an invalid authority): masked whole
            url = urlsplit("")
        if url.scheme and url.netloc:
            parts = url.path.split("/") + [v for _, v in parse_qsl(url.query, True)]
            values += [part for part in parts if len(part) >= SECRET_PART]
        values.append(value)
    plain = {decoded(value) or value for value in values if value}
    # Longest first, so a value inside another is not masked half-way.
    return sorted(plain, key=len, reverse=True)


def safe(text: str, masked: list[str]) -> str:
    plain = decoded(text)
    if plain is None:
        return "the reason is encoded too deeply to print"
    plain = URL.sub("<url>", plain)
    plain = TOKEN_PATH.sub(r"/media-\1/<token>", plain)
    plain = AMZ_VALUE.sub(r"\1\2<masked>", plain)
    for secret in masked:
        plain = plain.replace(secret, "<masked>")
    plain = OPAQUE.sub(lambda run: "<masked>" if re.search(r"\d", run[0]) else run[0], plain)
    plain = "".join(ch if ch.isprintable() else " " for ch in plain)
    return " ".join(plain.split())[:LINE]


def database_down(body: bytes) -> bool:
    """Whether BODY is the readiness check's own 503 (octoreview/api/health.py)."""
    try:
        return json.loads(body)["data"]["database"] == "down"
    except (ValueError, KeyError, TypeError):
        return False


def reasons(body: bytes, length: int, curl_error: str) -> list[str]:
    """curl's own error, then the code and message of an API error or an S3-style XML error.

    BODY is the start of the response body, LENGTH its full size.
    """
    lines = [curl_error] if curl_error else []
    try:
        error = json.loads(body)["error"]
        lines.append(f"{error['code']}: {error['message']}")
        if error.get("details"):
            lines.append(f"details: {json.dumps(error['details'], sort_keys=True)}")
    except (ValueError, KeyError, TypeError, AttributeError):
        if database_down(body):
            # Its own words: a gateway's 503 page is not a database outage.
            lines.append("the readiness check finds the database down")
            return lines
        document = XML_ERROR.fullmatch(body.decode("utf-8-sig", "replace"))
        inner = document[1] if document else ""
        code = re.search(r"<Code>([^<]{1,64})</Code>", inner)
        message = re.search(r"<Message>([^<]{1,500})</Message>", inner)
        if code:
            lines.append(code[1] + (f": {message[1]}" if message else ""))
        elif body:
            lines.append(f"the response is not an error envelope ({length} bytes)")
        elif not curl_error:
            lines.append("no response body")
    return lines


def main(argv: list[str]) -> None:
    if len(argv) == 5 and argv[1] == "request-id":
        print(request_id(argv[2], argv[3], argv[4], secrets()))
    elif len(argv) == 4 and argv[1] == "reason":
        masked = secrets()
        curl_error = read(argv[3]).decode("utf-8", "replace").strip()
        for line in reasons(read(argv[2]), size(argv[2]), curl_error):
            print(safe(line, masked))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
