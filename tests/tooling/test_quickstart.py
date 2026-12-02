"""The curl scripts report a failed step with its own response, never another step's (#75).

`scripts/quickstart.sh` and `scripts/smoke-upload.sh` run as subprocesses against a fake API on
127.0.0.1 that answers the contract fields they read. Each response carries its own request id,
and the bodies that hold a signed URL (complete, the review) hold a media token and a signature
that must never reach the output (docs/operations.md, "Token paths in logs").
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"

pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("bash", "curl", "python3")),
    reason="needs bash, curl and python3",
)

REVIEW, ENTITY, MEDIA = "rev-1", "ent-1", "med-1"
UPLOAD_TOKEN = "upload-token-secret"
MEDIA_TOKEN = "media-token-secret"
SIGNATURE = "f00dfacesignature"
SECRETS = (UPLOAD_TOKEN, MEDIA_TOKEN, SIGNATURE)
# How long a "stall" answer holds its connection: past any test's curl time limit.
STALL = 3


def envelope(code: str, message: str, request_id: str, details: dict | None = None) -> bytes:
    error = {"code": code, "message": message, "details": details or {}, "request_id": request_id}
    return json.dumps({"error": error}).encode()


def s3_error(code: str, message: str) -> bytes:
    # S3-compatible stores echo the request in their errors, the signature included.
    return (
        f"<?xml version='1.0'?><Error><Code>{code}</Code><Message>{message}</Message>"
        f"<SignatureProvided>{SIGNATURE}</SignatureProvided>"
        f"<StringToSign>X-Amz-Signature={SIGNATURE}</StringToSign></Error>"
    ).encode()


class IPv6Server(ThreadingHTTPServer):
    address_family = socket.AF_INET6


def ipv6_loopback() -> bool:
    try:
        with socket.socket(socket.AF_INET6) as sock:
            sock.bind(("::1", 0))
    except OSError:
        return False
    return True


class FakeApi:
    """The octoreview endpoints the scripts call, with one route's answer replaceable.

    `answers[route]` is `(status, headers, body)`, "drop" to close the connection without a
    reply, "hints" to send only a 103 Early Hints block and close, "truncate" to send part of the
    usual 200 and close, or "stall" to send that part and hold the connection (STALL seconds at
    most, or until `close`). A header named "_raw" is a list of header lines sent as written;
    "_early" is a list sent first in a 103 Early Hints block.
    Routes: health, create_review, create_upload, upload_put, complete, rating, review, photo,
    delete_media, delete_review.
    """

    def __init__(
        self,
        presigned: bool = False,
        photo_base: str | None = None,
        photo_query: str = "",
        media: str = MEDIA,
        tls: ssl.SSLContext | None = None,
        host: str = "127.0.0.1",
    ):
        self.answers: dict[str, tuple[int, dict[str, str], bytes] | str] = {}
        self.media = media
        self.uploaded = b""
        # Set by close: a stalled answer then lets its connection go.
        self.released = threading.Event()
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:
                api.handle(self)

            do_POST = do_PUT = do_DELETE = do_GET

        server = IPv6Server if ":" in host else ThreadingHTTPServer
        self.server = server((host, 0), Handler)
        if tls:
            self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        scheme = "https" if tls else "http"
        address = f"[{host}]" if ":" in host else host
        self.base = f"{scheme}://{address}:{self.server.server_address[1]}"
        photo_base = photo_base or self.base
        if presigned:
            self.photo_path = "/bucket/photo.png"
            self.photo_url = (
                f"{photo_base}{self.photo_path}"
                f"?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Signature={SIGNATURE}{photo_query}"
            )
        else:
            self.photo_path = f"/api/v1/media-files/{MEDIA_TOKEN}"
            self.photo_url = f"{photo_base}{self.photo_path}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.released.set()
        self.server.shutdown()
        self.server.server_close()

    def route(self, method: str, path: str) -> str:
        v1 = "/api/v1"
        routes = {
            ("GET", f"{v1}/health/ready"): "health",
            ("POST", f"{v1}/reviews"): "create_review",
            ("POST", f"{v1}/reviews/{REVIEW}/media"): "create_upload",
            ("PUT", f"{v1}/media-uploads/{UPLOAD_TOKEN}"): "upload_put",
            ("GET", f"{v1}/entities/{ENTITY}/rating"): "rating",
            ("GET", f"{v1}/reviews/{REVIEW}"): "review",
            ("GET", self.photo_path): "photo",
        }
        if method == "DELETE":
            return "delete_media" if "/media/" in path else "delete_review"
        # Any media id: one test's id is not a valid path segment.
        if method == "POST" and path.startswith(f"{v1}/reviews/{REVIEW}/media/"):
            return "complete"
        return routes[(method, path)]

    def default(self, route: str) -> tuple[int, dict[str, str], bytes]:
        def data(payload: dict, status: int = 200) -> tuple[int, dict[str, str], bytes]:
            headers = {"Content-Type": "application/json"}
            return status, headers, json.dumps({"data": payload}).encode()

        upload = {
            "url": f"{self.base}/api/v1/media-uploads/{UPLOAD_TOKEN}",
            "headers": {"Content-Type": "image/png"},
        }
        media = {"id": self.media, "status": "ready", "url": self.photo_url}
        return {
            "health": lambda: data({"status": "ok"}),
            "create_review": lambda: data({"id": REVIEW, "entity_id": ENTITY}, 201),
            "create_upload": lambda: data({"media": {"id": self.media}, "upload": upload}, 201),
            "upload_put": lambda: (204, {}, b""),
            "complete": lambda: data(media),
            "rating": lambda: data({"rating_average": 5.0, "rating_count": 1}),
            "review": lambda: data({"id": REVIEW, "media": [media]}),
            "photo": lambda: (200, {"Content-Type": "image/png"}, self.uploaded),
            "delete_media": lambda: data({"id": self.media, "status": "deleted", "url": None}),
            "delete_review": lambda: data({"id": REVIEW, "status": "removed"}),
        }[route]()

    def handle(self, request: BaseHTTPRequestHandler) -> None:
        length = int(request.headers.get("Content-Length") or 0)
        body = request.rfile.read(length) if length else b""
        route = self.route(request.command, request.path.split("?")[0])
        if route == "upload_put":
            self.uploaded = body
        answer = self.answers.get(route) or self.default(route)
        if answer == "drop":
            request.close_connection = True
            return
        if answer == "hints":
            request.send_response_only(103)
            request.send_header("X-Request-Id", "req-early")
            request.end_headers()
            request.close_connection = True
            return
        if answer in ("truncate", "stall"):
            # curl writes what arrived, then fails: the body is part of a good response.
            _, _, full = self.default(route)
            request.send_response(200)
            request.send_header("X-Request-Id", f"req-{route}")
            request.send_header("Content-Length", str(len(full) + 64))
            request.end_headers()
            request.wfile.write(full)
            if answer == "stall":
                request.wfile.flush()
                self.released.wait(STALL)
            request.close_connection = True
            return
        status, headers, payload = answer
        if "_early" in headers:
            request.send_response_only(103)
            request._headers_buffer.extend(f"{line}\r\n".encode() for line in headers["_early"])
            request.end_headers()
        request.send_response(status)
        headers = {"X-Request-Id": f"req-{route}", "Content-Length": str(len(payload)), **headers}
        for name, value in headers.items():
            if name == "_raw":
                request._headers_buffer.extend(
                    (line if isinstance(line, bytes) else line.encode()) + b"\r\n" for line in value
                )
            elif name != "_early" and value is not None:
                request.send_header(name, value)
        request.end_headers()
        request.wfile.write(payload)


@pytest.fixture
def fake_api():
    servers: list[FakeApi] = []

    def start(**kwargs) -> FakeApi:
        servers.append(FakeApi(**kwargs))
        return servers[-1]

    yield start
    for server in servers:
        server.close()


def run(
    script: str, api: FakeApi, tmp_path: Path, base: str = "", via: Path | None = None, **env: str
) -> subprocess.CompletedProcess[str]:
    env_file = tmp_path / "dev.env"
    env_file.write_text(
        f"OCTOREVIEW_BASE_URL={base or api.base}\nOCTOREVIEW_APPLICATION_ID=app-1\n"
        "OCTOREVIEW_API_KEY=ork_test_key\nOCTOREVIEW_TENANT_ID=tenant-a\n"
    )
    return subprocess.run(
        ["bash", str(via or SCRIPTS / script), str(env_file)],
        capture_output=True,
        text=True,
        env={**os.environ, "NO_PROXY": "*", "no_proxy": "*", **env},
        cwd=tmp_path,
        stdin=subprocess.DEVNULL,
        timeout=60,
        check=False,
    )


def assert_no_secrets(text: str) -> None:
    for secret in (*SECRETS, "ork_test_key"):
        assert secret not in text, secret


def closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_the_quickstart_runs_against_the_contract(fake_api, tmp_path):
    api = fake_api()

    result = run("quickstart.sh", api, tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"review: {REVIEW}",
        "rating: average 5.0 from 1 published review(s)",
        f"photo: {api.photo_url}",  # handed to the reader on purpose
    ]
    assert api.uploaded.startswith(b"\x89PNG")


def test_a_refused_photo_names_its_own_request_and_no_token(fake_api, tmp_path):
    api = fake_api()
    api.answers["photo"] = (
        403,
        {"Content-Type": "application/json"},
        envelope("media_token_invalid", "This URL is not valid.", "req-photo"),
    )

    result = run("quickstart.sh", api, tmp_path)

    assert result.returncode == 1
    assert result.stderr.splitlines() == [
        "quickstart: FAILED at photo_get (HTTP 403, request id req-photo)",
        "  media_token_invalid: This URL is not valid.",
    ]
    assert_no_secrets(result.stderr + result.stdout)


def test_a_refused_presigned_photo_prints_the_stores_reason_only(fake_api, tmp_path):
    api = fake_api(presigned=True)
    api.answers["photo"] = (
        403,
        {"Content-Type": "application/xml", "X-Request-Id": None, "x-amz-request-id": "AMZ123"},
        s3_error("AccessDenied", "Request has expired"),
    )

    result = run("quickstart.sh", api, tmp_path)

    assert result.returncode == 1
    assert result.stderr.splitlines() == [
        "quickstart: FAILED at photo_get (HTTP 403, request id AMZ123)",
        "  AccessDenied: Request has expired",
    ]
    assert_no_secrets(result.stderr + result.stdout)


def test_served_bytes_that_differ_from_the_upload_are_named(fake_api, tmp_path):
    api = fake_api()
    api.answers["photo"] = (200, {"Content-Type": "image/png"}, b"not the photo")

    result = run("quickstart.sh", api, tmp_path)

    assert result.returncode == 1
    assert result.stderr.splitlines() == [
        "quickstart: FAILED at photo_get (HTTP 200, request id req-photo)",
        "  served bytes differ from the upload",
    ]


def test_an_unreachable_photo_host_names_the_step(fake_api, tmp_path):
    api = fake_api(photo_base=f"http://127.0.0.1:{closed_port()}")

    result = run("quickstart.sh", api, tmp_path)

    assert result.returncode == 1
    lines = result.stderr.splitlines()
    assert lines[0] == "quickstart: FAILED at photo_get (HTTP 000, request id -)"
    assert lines[1].startswith("  curl: (7) Failed to connect to 127.0.0.1 port")
    assert len(lines) == 2
    assert_no_secrets(result.stderr + result.stdout)


def test_an_echoed_url_in_the_reason_is_masked(fake_api, tmp_path):
    # A store or proxy may repeat the request in its error; the reason stays one masked line.
    api = fake_api(presigned=True)
    api.answers["photo"] = (
        403,
        {"Content-Type": "application/xml"},
        (
            f"<Error><Code>AccessDenied</Code><Message>Denied {api.photo_url} or "
            f"/bucket/photo.png?X-Amz-Signature={SIGNATURE}&amp;x=1\nretry</Message></Error>"
        ).encode(),
    )

    result = run("quickstart.sh", api, tmp_path)

    assert result.stderr.splitlines()[1:] == [
        "  AccessDenied: Denied <url> or /bucket/photo.png?X-Amz-Signature=<masked>&x=1 retry"
    ]
    assert_no_secrets(result.stderr + result.stdout)


OPAQUE = "0123456789abcdef0123456789abcdef01234567"


@pytest.mark.parametrize(
    ("echo", "shown"),
    [
        (f"X-Amz-Signature&#61;{SIGNATURE}", "X-Amz-Signature=<masked>"),
        (f"X-Amz-Signature%3D{SIGNATURE}", "X-Amz-Signature=<masked>"),
        (f"signature {OPAQUE} rejected", "signature <masked> rejected"),
    ],
)
def test_an_encoded_or_bare_signature_in_the_reason_is_masked(fake_api, tmp_path, echo, shown):
    api = fake_api(presigned=True)
    api.answers["photo"] = (
        403,
        {"Content-Type": "application/xml"},
        f"<Error><Code>AuthorizationQueryParametersError</Code><Message>{echo}</Message></Error>".encode(),
    )

    result = run("quickstart.sh", api, tmp_path)

    assert result.stderr.splitlines()[1:] == [f"  AuthorizationQueryParametersError: {shown}"]
    assert_no_secrets(result.stderr + result.stdout)
    assert OPAQUE not in result.stderr


@pytest.mark.parametrize(
    ("route", "echo", "shown"),
    [
        ("photo", f"signature {SIGNATURE} rejected", "signature <masked> rejected"),
        ("upload_put", f"token {UPLOAD_TOKEN} rejected", "token <masked> rejected"),
    ],
)
def test_a_signed_urls_own_values_are_masked_wherever_echoed(
    fake_api, tmp_path, route, echo, shown
):
    # Too short for the long-run rule: only knowing the URL the step called catches them.
    api = fake_api(presigned=True)
    body = f"<Error><Code>AccessDenied</Code><Message>{echo}</Message></Error>"
    api.answers[route] = (403, {}, body.encode())

    result = run("quickstart.sh", api, tmp_path)

    assert result.stderr.splitlines()[1:] == [f"  AccessDenied: {shown}"]
    assert_no_secrets(result.stderr + result.stdout)


def test_a_reason_nested_past_decoding_is_not_printed(fake_api, tmp_path):
    api = fake_api(presigned=True)
    nested = "%" + "25" * 6 + "41"
    api.answers["photo"] = (
        403,
        {},
        f"<Error><Code>AccessDenied</Code><Message>{nested}</Message></Error>".encode(),
    )

    result = run("quickstart.sh", api, tmp_path)

    assert result.stderr.splitlines()[1:] == ["  the reason is encoded too deeply to print"]


def test_an_echoed_token_path_in_an_api_error_is_masked(fake_api, tmp_path):
    api = fake_api()
    api.answers["photo"] = (
        403,
        {"Content-Type": "application/json"},
        envelope("media_token_invalid", f"No file at {api.photo_path}", "req-photo"),
    )

    result = run("quickstart.sh", api, tmp_path)

    assert result.stderr.splitlines()[1:] == [
        "  media_token_invalid: No file at /api/v1/media-files/<token>"
    ]
    assert_no_secrets(result.stderr + result.stdout)


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        ("X-Amz-Request-Id:AMZ-TIGHT", "AMZ-TIGHT"),
        ("x-amz-request-id: \t AMZ-TIGHT  ", "AMZ-TIGHT"),
        # \x85 is a line break to str.splitlines(), not to HTTP: no valid-looking prefix.
        (b"x-amz-request-id: AMZ-TIGHT\x85rest", "-"),
        (b"x-amz-request-id: AMZ-TIGHT\x85", "-"),
    ],
)
def test_the_request_id_reads_any_header_spacing(fake_api, tmp_path, raw, shown):
    api = fake_api(presigned=True)
    api.answers["photo"] = (
        403,
        {"Content-Type": "application/xml", "X-Request-Id": None, "_raw": [raw]},
        s3_error("AccessDenied", "Request has expired"),
    )

    result = run("quickstart.sh", api, tmp_path)

    assert result.stderr.splitlines()[0] == (
        f"quickstart: FAILED at photo_get (HTTP 403, request id {shown})"
    )


def test_the_request_id_comes_from_the_final_response(fake_api, tmp_path):
    # curl -D writes the 103 block too; its id belongs to another response.
    api = fake_api(presigned=True)
    api.answers["photo"] = (
        403,
        {
            "Content-Type": "application/xml",
            "X-Request-Id": None,
            "x-amz-request-id": "AMZ-FINAL",
            "_early": ["X-Request-Id: req-early", "Link: </style.css>; rel=preload"],
        },
        s3_error("AccessDenied", "Request has expired"),
    )

    result = run("quickstart.sh", api, tmp_path)

    assert result.stderr.splitlines()[0] == (
        "quickstart: FAILED at photo_get (HTTP 403, request id AMZ-FINAL)"
    )


def test_an_interim_block_without_a_final_response_gives_no_request_id(fake_api, tmp_path):
    # The 103's id belongs to no response the step got.
    api = fake_api()
    api.answers["photo"] = "hints"

    result = run("quickstart.sh", api, tmp_path)

    assert result.stderr.splitlines()[0] == (
        "quickstart: FAILED at photo_get (HTTP 000, request id -)"
    )


ACCEPTED = b"HTTP/1.1 200 Connection established\r\nX-Request-Id: req-proxy\r\n\r\n"
REFUSED = b"HTTP/1.1 403 Forbidden\r\nX-Request-Id: req-proxy\r\nContent-Length: 0\r\n\r\n"


@pytest.fixture
def tunnel_proxy(request):
    """A proxy that answers CONNECT with its own request id: by default it accepts, then hangs up
    before TLS; an indirect parameter is the reply to send instead."""
    reply = getattr(request, "param", ACCEPTED)
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()

    def serve() -> None:
        with contextlib.suppress(OSError):
            while True:
                conn, _ = server.accept()
                with conn:
                    conn.recv(65536)
                    conn.sendall(reply)
                    conn.recv(65536)

    threading.Thread(target=serve, daemon=True).start()
    yield f"http://127.0.0.1:{server.getsockname()[1]}"
    server.close()


def test_a_proxys_connect_block_gives_no_request_id(fake_api, tmp_path, tunnel_proxy):
    api = fake_api(photo_base="https://photo.test")
    proxy = {"https_proxy": tunnel_proxy, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}

    result = run("quickstart.sh", api, tmp_path, **proxy)

    lines = result.stderr.splitlines()
    assert lines[0] == "quickstart: FAILED at photo_get (HTTP 000, request id -)"
    assert lines[1].startswith("  curl: (35)")
    assert_no_secrets(result.stderr + result.stdout)


@pytest.mark.parametrize(
    "tunnel_proxy",
    [REFUSED],
    ids=["403"],
    indirect=True,
)
@pytest.mark.parametrize(
    ("script", "step"), [("quickstart.sh", "photo_get"), ("smoke-upload.sh", "media_fetch")]
)
def test_a_proxys_refused_connect_names_its_request_id(
    fake_api, tmp_path, tunnel_proxy, script, step
):
    # curl reports the refusal under %{http_connect}; %{http_code} stays 000.
    api = fake_api(photo_base="https://photo.test")
    proxy = {"https_proxy": tunnel_proxy, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}

    result = run(script, api, tmp_path, **proxy)

    lines = result.stderr.splitlines()
    assert lines[0] == (
        f"{script.removesuffix('.sh')}: FAILED at {step} (HTTP 000, request id req-proxy)"
    )
    # curl's exit code for it differs between versions (56, or 7 in older ones).
    assert re.fullmatch(r"  curl: \(\d+\) CONNECT tunnel failed, response 403", lines[1])
    assert_no_secrets(result.stderr + result.stdout)


@pytest.mark.parametrize("script", ["quickstart.sh", "smoke-upload.sh"])
def test_a_stores_own_upload_headers_go_with_the_put(fake_api, tmp_path, script):
    api = fake_api()
    headers = {
        "Content-Type": "image/png",
        "x-amz-server-side-encryption": "AES256",
        "x-goog-content-length-range": "0,1024",
        "x-ms-blob-type": "BlockBlob",
    }
    upload = {"url": f"{api.base}/api/v1/media-uploads/{UPLOAD_TOKEN}", "headers": headers}
    api.answers["create_upload"] = (
        201,
        {},
        json.dumps({"data": {"media": {"id": MEDIA}, "upload": upload}}).encode(),
    )

    result = run(script, api, tmp_path)

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("headers", "body", "shown"),
    [
        # An ingress joined two ids: the envelope still names one.
        (
            {"X-Request-Id": "req-a, req-b"},
            envelope("forbidden", "Not allowed.", "req-env"),
            "req-env",
        ),
        # A joined X-Request-Id comes first; the store's own header in the same block still counts.
        (
            {"X-Request-Id": "edge-id, ingress-id", "x-amz-request-id": "AMZHDR"},
            b"",
            "AMZHDR",
        ),
        # An ingress stripped the store's header: its XML error still names the request.
        (
            {"X-Request-Id": None},
            b"<Error><Code>AccessDenied</Code><RequestId>AMZXML</RequestId></Error>",
            "AMZXML",
        ),
    ],
)
def test_an_unusable_header_falls_back_to_the_bodys_request_id(
    fake_api, tmp_path, headers, body, shown
):
    api = fake_api(presigned=True)
    api.answers["photo"] = (403, headers, body)

    result = run("quickstart.sh", api, tmp_path)

    assert result.stderr.splitlines()[0] == (
        f"quickstart: FAILED at photo_get (HTTP 403, request id {shown})"
    )


@pytest.mark.parametrize(
    ("script", "route", "step"),
    [
        ("quickstart.sh", "photo", "photo_get"),
        ("quickstart.sh", "create_review", "create_review"),
        ("smoke-upload.sh", "create_review", "create_review"),
    ],
)
@pytest.mark.parametrize(
    ("body_id", "shown"), [("req-in-body", "req-in-body"), ("a b", "-"), ("ork_test_key", "-")]
)
def test_without_the_header_the_envelope_names_the_request(
    fake_api, tmp_path, script, route, step, body_id, shown
):
    # A proxy may strip X-Request-Id; the error body still names the request in the API's logs.
    api = fake_api()
    api.answers[route] = (
        403,
        {"Content-Type": "application/json", "X-Request-Id": None},
        envelope("forbidden", "Not allowed.", body_id),
    )

    result = run(script, api, tmp_path)

    assert result.stderr.splitlines()[0] == (
        f"{script[:-3]}: FAILED at {step} (HTTP 403, request id {shown})"
    )


@pytest.mark.parametrize(
    "value",
    [
        "https://photo.test/x?X-Amz-Signature=abc",
        "/api/v1/media-files/abc",
        "a b",
        "ork_test_key",  # the API key
        SIGNATURE,  # the URL's own signature
    ],
)
def test_a_request_id_that_is_not_an_id_is_not_printed(fake_api, tmp_path, value):
    api = fake_api(presigned=True)
    api.answers["photo"] = (
        403,
        {"X-Request-Id": None, "x-amz-request-id": value},
        s3_error("AccessDenied", "Request has expired"),
    )

    result = run("quickstart.sh", api, tmp_path)

    assert result.stderr.splitlines()[0] == (
        "quickstart: FAILED at photo_get (HTTP 403, request id -)"
    )


@pytest.mark.parametrize("query", ["&x-id=[1", "&who=a@b"])
def test_a_signed_url_is_fetched_as_written(fake_api, tmp_path, query):
    # Without -g curl would glob "[" and print the whole URL, signature included, in its error;
    # an @ after the host part is not credentials.
    api = fake_api(presigned=True, photo_query=query)

    result = run("quickstart.sh", api, tmp_path)

    assert result.returncode == 0, result.stderr
    assert result.stderr == ""


@pytest.mark.parametrize("script", ["quickstart.sh", "smoke-upload.sh"])
def test_a_verbose_curlrc_does_not_print_the_key(fake_api, tmp_path, script):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".curlrc").write_text("verbose\n")
    api = fake_api()

    result = run(script, api, tmp_path, HOME=str(home), XDG_CONFIG_HOME=str(home))

    assert result.returncode == 0, result.stderr
    assert "Authorization" not in result.stderr
    assert_no_secrets(result.stderr)


@pytest.mark.parametrize("script", ["quickstart.sh", "smoke-upload.sh"])
def test_a_refused_upload_prints_the_stores_reason_only(fake_api, tmp_path, script):
    api = fake_api()
    api.answers["upload_put"] = (
        403,
        {"Content-Type": "application/xml", "X-Request-Id": None, "x-amz-request-id": "AMZPUT"},
        s3_error("SignatureDoesNotMatch", "The request signature we calculated does not match."),
    )

    result = run(script, api, tmp_path)

    assert result.returncode == 1
    assert result.stderr.splitlines() == [
        f"{script[:-3]}: FAILED at upload_put (HTTP 403, request id AMZPUT)",
        "  SignatureDoesNotMatch: The request signature we calculated does not match.",
    ]
    assert_no_secrets(result.stderr + result.stdout)


def test_a_cut_off_reply_prints_none_of_it(fake_api, tmp_path):
    # The review's body, with its signed photo URL, arrives in part before the connection drops.
    api = fake_api()
    api.answers["review"] = "truncate"

    result = run("quickstart.sh", api, tmp_path)

    assert result.returncode == 1
    lines = result.stderr.splitlines()
    assert lines[0] == "quickstart: FAILED at review (HTTP 000, request id req-review)"
    assert lines[1].startswith("  curl: (18)")
    assert len(lines) == 2
    assert_no_secrets(result.stderr + result.stdout)


def test_a_step_without_a_reply_prints_no_earlier_response(fake_api, tmp_path):
    # `complete` answered with the signed photo URL; the next step's reply never comes.
    api = fake_api()
    api.answers["rating"] = "drop"

    result = run("quickstart.sh", api, tmp_path)

    assert result.returncode == 1
    lines = result.stderr.splitlines()
    assert lines[0] == "quickstart: FAILED at rating (HTTP 000, request id -)"
    assert lines[1].startswith("  curl: (52)")
    assert len(lines) == 2
    assert_no_secrets(result.stderr + result.stdout)


def test_a_401_still_prints_the_error_and_the_key_hint(fake_api, tmp_path):
    api = fake_api()
    api.answers["create_review"] = (
        401,
        {"Content-Type": "application/json"},
        envelope("invalid_api_key", "Bearer ork_test_key is not valid.", "req-create_review"),
    )

    result = run("quickstart.sh", api, tmp_path)

    assert result.returncode == 1
    lines = result.stderr.splitlines()
    assert lines[:2] == [
        "quickstart: FAILED at create_review (HTTP 401, request id req-create_review)",
        "  invalid_api_key: Bearer <masked> is not valid.",
    ]
    assert lines[2].startswith(f"quickstart: the key in {tmp_path / 'dev.env'} is not live on ")
    assert_no_secrets(result.stderr)


@pytest.mark.parametrize("script", ["quickstart.sh", "smoke-upload.sh"])
def test_credentials_in_the_base_url_are_not_printed(fake_api, tmp_path, script):
    api = fake_api()
    api.answers["create_review"] = (
        401,
        {"Content-Type": "application/json"},
        envelope("invalid_api_key", "The API key is not valid.", "req-create_review"),
    )

    result = run(script, api, tmp_path, base=api.base.replace("://", "://gate:hunter2@"))

    assert result.returncode == 1
    assert "hunter2" not in result.stderr + result.stdout


def test_the_smoke_success_line_prints_no_url(fake_api, tmp_path):
    api = fake_api()

    result = run("smoke-upload.sh", api, tmp_path, base=api.base.replace("://", "://gate:hunter2@"))

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "smoke-upload: ok (review, upload, complete and media fetch; cleaned up)"
    ]


@pytest.mark.parametrize("script", ["quickstart.sh", "smoke-upload.sh"])
@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Type": "image/png\n@/etc/hostname"},
        {"@/etc/hostname": "x"},
        {"Content-Type": "image/png\nContent-Length: 5"},
        {"Content-Type": "image/png\r"},
        {"Content-Length": "5"},  # curl's own to set; the contract never sends it
        {"host": "elsewhere.test"},
        {"Authorization": "Bearer elsewhere"},  # the signed URL is the authorization
        {"Proxy-Authorization": "Basic elsewhere"},
        {"Cookie": "session=elsewhere"},
    ],
)
def test_upload_headers_that_are_not_name_value_lines_fail_the_step(
    fake_api, tmp_path, script, headers
):
    # curl -H @FILE would send FILE's lines to the upload host as headers.
    api = fake_api()
    upload = {"media": {"id": MEDIA}, "upload": {"url": f"{api.base}/x", "headers": headers}}
    api.answers["create_upload"] = (201, {}, json.dumps({"data": upload}).encode())

    result = run(script, api, tmp_path)

    assert result.stderr.splitlines() == [
        f"{script[:-3]}: FAILED at create_upload (HTTP 201, request id req-create_upload)",
        "  the upload headers are missing, malformed or not Content-Type and x-amz/goog/ms-*",
    ]


@pytest.mark.parametrize("script", ["quickstart.sh", "smoke-upload.sh"])
def test_a_later_step_keeps_an_earlier_signed_urls_values_out(fake_api, tmp_path, script):
    # The upload URL was read at create_upload; a gateway echoes its token at complete.
    api = fake_api()
    api.answers["complete"] = (
        500,
        {"Content-Type": "application/json", "X-Request-Id": UPLOAD_TOKEN},
        envelope("internal_error", f"Upload {UPLOAD_TOKEN} failed.", "req-complete"),
    )

    result = run(script, api, tmp_path)

    # The header that holds the token is refused; the envelope's own id is the one printed.
    assert result.stderr.splitlines() == [
        f"{script[:-3]}: FAILED at complete (HTTP 500, request id req-complete)",
        "  internal_error: Upload <masked> failed.",
    ]
    assert_no_secrets(result.stderr + result.stdout)


@pytest.mark.parametrize("word", ["a", "a-", "X-Amz-", "x://"])
def test_a_long_error_word_is_reported_in_linear_time(tmp_path, word):
    # The scripts wait for the reason before printing the step; a slow mask stalls the report.
    body = tmp_path / "body"
    message = word * (200_000 // len(word))
    body.write_text(json.dumps({"error": {"code": "x", "message": message}}))

    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPTS / "report.py"), "reason", str(body), "none"],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )

    assert len(result.stdout) <= 201


@pytest.mark.skipif(sys.platform != "linux", reason="ulimit -v caps memory on Linux only")
def test_a_large_body_is_read_only_as_far_as_needed(tmp_path):
    # A CDN serving a big object in place of an error: the header id wins without reading it, and
    # the reason reads at most its start.
    headers = tmp_path / "headers"
    headers.write_bytes(b"HTTP/1.1 403 Forbidden\r\nx-amz-request-id: AMZBIG\r\n\r\n")
    body = tmp_path / "body"
    with body.open("wb") as file:
        file.truncate(256 << 20)  # sparse: 256 MiB on paper, nothing on disk
    report = [sys.executable, "-I", str(SCRIPTS / "report.py")]
    # 128 MiB of address space: more than Python needs, less than the body.
    limit = "ulimit -v 131072 && exec " + " ".join(f"'{arg}'" for arg in report)

    found = subprocess.run(
        ["bash", "-c", f"{limit} request-id '{headers}' 403 '{body}'"],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    reason = subprocess.run(
        ["bash", "-c", f"{limit} reason '{body}' none"],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )

    assert found.stdout == "AMZBIG\n"
    assert reason.stdout == f"the response is not an error envelope ({256 << 20} bytes)\n"


@pytest.mark.parametrize("script", ["quickstart.sh", "smoke-upload.sh"])
def test_a_script_run_through_a_symlink_still_reports(fake_api, tmp_path, script):
    # An operator links the smoke test into PATH; the helper stays beside the real script.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "relative").symlink_to(SCRIPTS / script)
    (bin_dir / "linked").symlink_to("relative")  # a chain, the last hop relative
    api = fake_api()
    api.answers["create_review"] = (
        403,
        {"Content-Type": "application/json"},
        envelope("forbidden", "Not allowed.", "req-create_review"),
    )

    result = run(script, api, tmp_path, via=bin_dir / "linked")

    assert result.stderr.splitlines() == [
        f"{script[:-3]}: FAILED at create_review (HTTP 403, request id req-create_review)",
        "  forbidden: Not allowed.",
    ]


@pytest.mark.parametrize("script", ["quickstart.sh", "smoke-upload.sh"])
def test_a_script_without_its_helper_stops_at_once(fake_api, tmp_path, script):
    alone = tmp_path / script
    alone.write_text((SCRIPTS / script).read_text())
    api = fake_api()

    result = run(script, api, tmp_path, via=alone)

    assert result.returncode == 1
    assert result.stderr.splitlines() == [
        f"{script[:-3]}: {tmp_path}/report.py is missing; run the script from its checkout"
    ]


def test_an_api_error_prints_its_code_message_and_details(fake_api, tmp_path):
    api = fake_api()
    details = {"rating": ["Ensure this value is less than or equal to 5."]}
    api.answers["create_review"] = (
        400,
        {"Content-Type": "application/json"},
        envelope("validation_error", "Invalid input.", "req-create_review", details),
    )

    result = run("quickstart.sh", api, tmp_path)

    assert result.stderr.splitlines() == [
        "quickstart: FAILED at create_review (HTTP 400, request id req-create_review)",
        "  validation_error: Invalid input.",
        f"  details: {json.dumps(details)}",
    ]


@pytest.mark.parametrize("script", ["quickstart.sh", "smoke-upload.sh"])
def test_an_api_reply_that_is_not_an_error_envelope_is_not_printed(fake_api, tmp_path, script):
    # A gateway in front of the API that echoes the request, Authorization header included.
    api = fake_api()
    echo = b"POST /api/v1/reviews\nAuthorization: Bearer ork_test_key\n"
    api.answers["create_review"] = (502, {"Content-Type": "text/plain"}, echo)

    result = run(script, api, tmp_path)

    assert result.stderr.splitlines() == [
        f"{script[:-3]}: FAILED at create_review (HTTP 502, request id req-create_review)",
        f"  the response is not an error envelope ({len(echo)} bytes)",
    ]
    assert_no_secrets(result.stderr + result.stdout)


@pytest.mark.parametrize("media", [[], [{"id": MEDIA, "url": None}]])
def test_a_success_without_the_expected_value_names_its_step(fake_api, tmp_path, media):
    # url null is a valid reply (not visible, or not signable); the photo step never runs.
    api = fake_api()
    api.answers["review"] = (200, {}, json.dumps({"data": {"id": REVIEW, "media": media}}).encode())

    result = run("quickstart.sh", api, tmp_path)

    assert result.stderr.splitlines() == [
        "quickstart: FAILED at review (HTTP 200, request id req-review)",
        '  the response has no d["data"]["media"][0]["url"]',
    ]


def test_the_smoke_test_names_a_null_media_url(fake_api, tmp_path):
    api = fake_api()
    media = [{"id": MEDIA, "url": None}]
    api.answers["review"] = (200, {}, json.dumps({"data": {"id": REVIEW, "media": media}}).encode())

    result = run("smoke-upload.sh", api, tmp_path)

    assert result.stderr.splitlines()[0] == (
        "smoke-upload: FAILED at read_review (HTTP 200, request id req-review)"
    )


def test_the_smoke_test_reads_a_media_id_as_data(fake_api, tmp_path):
    # Spliced into the lookup expression, this id ran as Python on the operator's machine.
    api = fake_api(media='x"or__import__("os").mkdir("pwned")or"')

    result = run("smoke-upload.sh", api, tmp_path)

    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "pwned").exists()


def test_json_details_keep_x_amz_values_out(fake_api, tmp_path):
    api = fake_api()
    details = {"X-Amz-Credential": "AKIAEXAMPLE/20261201/us-east-1/s3/aws4_request"}
    api.answers["create_review"] = (
        400,
        {"Content-Type": "application/json"},
        envelope("bad_request", "Rejected.", "req-create_review", details),
    )

    result = run("quickstart.sh", api, tmp_path)

    assert result.stderr.splitlines()[2] == '  details: {"X-Amz-Credential": "<masked>"}'


def test_tags_in_a_page_that_is_not_an_error_document_are_not_printed(fake_api, tmp_path):
    api = fake_api(presigned=True)
    page = b"<html><body><Code>Leaked</Code><Message>Leaked too</Message></body></html>"
    api.answers["photo"] = (403, {"Content-Type": "text/html"}, page)

    result = run("quickstart.sh", api, tmp_path)

    assert result.stderr.splitlines()[1:] == [
        f"  the response is not an error envelope ({len(page)} bytes)"
    ]


@pytest.mark.parametrize("script", ["quickstart.sh", "smoke-upload.sh"])
@pytest.mark.parametrize(
    "url",
    [
        "@-",
        "file:///etc/hostname",
        "-K/dev/null",
        "http://u:pw@photo.test/x",
        "http:///u:pw@photo.test/x",  # curl still finds the host, and the credentials
    ],
)
def test_only_an_http_url_from_a_response_reaches_curl(fake_api, tmp_path, script, url):
    # curl 8.13+ reads `--url @FILE` as a list of URLs; other schemes are not the API's.
    api = fake_api()
    upload = {"media": {"id": MEDIA}, "upload": {"url": url, "headers": {}}}
    api.answers["create_upload"] = (201, {}, json.dumps({"data": upload}).encode())

    result = run(script, api, tmp_path)

    assert result.stderr.splitlines() == [
        f"{script[:-3]}: FAILED at upload_put (HTTP 000, request id -)",
        "  the URL from the API is not a plain http(s) URL",
    ]


def test_a_failed_cleanup_fails_the_smoke_test(fake_api, tmp_path):
    # Every step passed, but the review and its media stay behind: no "cleaned up".
    api = fake_api()
    api.answers["delete_review"] = (
        503,
        {"Content-Type": "application/json"},
        envelope("unavailable", "Try again later.", "req-delete_review"),
    )

    result = run("smoke-upload.sh", api, tmp_path)

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.splitlines() == [
        "smoke-upload: FAILED at delete_review (HTTP 503, request id req-delete_review)",
        "  unavailable: Try again later.",
    ]


@pytest.mark.parametrize(
    ("status", "shown"),
    [
        ("deleting", "the store refused the object delete; cleanup_media retries it"),
        (f"leaked {UPLOAD_TOKEN}", "the media is not deleted"),
    ],
)
def test_a_media_delete_the_store_refused_fails_the_smoke_test(fake_api, tmp_path, status, shown):
    # The API answers 200 and keeps the row `deleting`: the object is still in the bucket.
    api = fake_api()
    media = {"id": MEDIA, "status": status, "url": None}
    api.answers["delete_media"] = (200, {}, json.dumps({"data": media}).encode())

    result = run("smoke-upload.sh", api, tmp_path)

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.splitlines() == [
        "smoke-upload: FAILED at delete_media (HTTP 200, request id req-delete_media)",
        f"  {shown}",
    ]


def test_a_review_delete_that_did_not_remove_it_fails_the_smoke_test(fake_api, tmp_path):
    # A gateway's fallback 200 never reached the API: the review stays behind.
    api = fake_api()
    review = {"id": REVIEW, "status": "published"}
    api.answers["delete_review"] = (200, {}, json.dumps({"data": review}).encode())

    result = run("smoke-upload.sh", api, tmp_path)

    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.splitlines() == [
        "smoke-upload: FAILED at delete_review (HTTP 200, request id req-delete_review)",
        "  the review is not removed",
    ]


def test_a_media_delete_without_a_status_is_reported_once(fake_api, tmp_path):
    api = fake_api()
    api.answers["delete_media"] = (200, {}, b"")

    result = run("smoke-upload.sh", api, tmp_path)

    assert result.returncode == 1
    assert result.stderr.splitlines() == [
        "smoke-upload: FAILED at delete_media (HTTP 200, request id req-delete_media)",
        '  the response has no d["data"]["status"]',
    ]


def test_the_smoke_cleanup_adds_nothing_to_the_report(fake_api, tmp_path):
    # The API goes away mid-run: the cleanup DELETEs fail too, quietly.
    api = fake_api()
    api.answers["review"] = api.answers["delete_media"] = api.answers["delete_review"] = "drop"

    result = run("smoke-upload.sh", api, tmp_path)

    lines = result.stderr.splitlines()
    assert lines[0] == "smoke-upload: FAILED at read_review (HTTP 000, request id -)"
    assert lines[1].startswith("  curl: (52)")
    assert len(lines) == 2


def test_a_malformed_signed_url_still_gets_a_clean_report(fake_api, tmp_path):
    api = fake_api()
    upload = {"media": {"id": MEDIA}, "upload": {"url": "http://[bad", "headers": {}}}
    api.answers["create_upload"] = (201, {}, json.dumps({"data": upload}).encode())

    result = run("quickstart.sh", api, tmp_path)

    lines = result.stderr.splitlines()
    assert lines[0] == "quickstart: FAILED at upload_put (HTTP 000, request id -)"
    assert lines[1].startswith("  curl: (3)")
    assert "Traceback" not in result.stderr


def test_the_smoke_test_names_a_success_without_the_upload_headers(fake_api, tmp_path):
    api = fake_api()
    upload = {"media": {"id": MEDIA}, "upload": {"url": f"{api.base}/x"}}
    api.answers["create_upload"] = (201, {}, json.dumps({"data": upload}).encode())

    result = run("smoke-upload.sh", api, tmp_path)

    assert result.returncode == 1
    assert result.stderr.splitlines()[0] == (
        "smoke-upload: FAILED at create_upload (HTTP 201, request id req-create_upload)"
    )


def test_the_smoke_test_reports_an_unreachable_photo_host(fake_api, tmp_path):
    api = fake_api(photo_base=f"http://127.0.0.1:{closed_port()}")

    result = run("smoke-upload.sh", api, tmp_path)

    assert result.returncode == 1
    lines = result.stderr.splitlines()
    assert lines[0] == "smoke-upload: FAILED at media_fetch (HTTP 000, request id -)"
    assert lines[1].startswith("  curl: (7) Failed to connect to 127.0.0.1 port")
    assert_no_secrets(result.stderr + result.stdout)


@pytest.mark.parametrize("answer", ["drop", "truncate"])
def test_the_smoke_test_prints_no_response_but_its_own(fake_api, tmp_path, answer):
    # `complete` answered with the signed photo URL; reading the review loses its reply.
    api = fake_api()
    api.answers["review"] = answer

    result = run("smoke-upload.sh", api, tmp_path)

    assert result.returncode == 1
    assert "smoke-upload: FAILED at read_review (HTTP 000" in result.stderr
    assert_no_secrets(result.stderr + result.stdout)


@pytest.mark.parametrize(
    ("script", "route", "step"),
    [
        ("quickstart.sh", "photo", "photo_get"),
        ("smoke-upload.sh", "photo", "media_fetch"),
        ("smoke-upload.sh", "review", "read_review"),
    ],
)
def test_a_stalled_transfer_fails_its_step_at_the_time_limit(
    fake_api, tmp_path, script, route, step
):
    # -q drops a max-time set in ~/.curlrc, so the scripts bound every request themselves.
    api = fake_api()
    api.answers[route] = "stall"

    started = time.monotonic()
    result = run(script, api, tmp_path, OCTOREVIEW_CURL_MAX_TIME="1")

    assert time.monotonic() - started < STALL
    assert result.returncode == 1
    lines = result.stderr.splitlines()
    name = script.removesuffix(".sh")
    assert lines[0] == f"{name}: FAILED at {step} (HTTP 000, request id req-{route})"
    assert lines[1].startswith("  curl: (28) ")
    assert_no_secrets(result.stderr + result.stdout)


# Every extension is spelled out: Python 3.13+ verifies with VERIFY_X509_STRICT, which refuses a CA
# without keyUsage and a certificate without an authority key id.
CA_CONFIG = """[req]
distinguished_name = dn
x509_extensions = ca
prompt = no
[dn]
CN = test
[ca]
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign,cRLSign
subjectKeyIdentifier = hash
"""
LEAF = """basicConstraints = CA:FALSE
keyUsage = critical,digitalSignature,keyEncipherment
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
"""


@pytest.fixture(scope="module")
def mtls(tmp_path_factory) -> dict[str, Path]:
    """Two CAs; a server certificate (127.0.0.1, ::1) and a client certificate from the first."""
    if not shutil.which("openssl"):
        pytest.skip("needs openssl")
    root = tmp_path_factory.mktemp("mtls")

    def openssl(command: str) -> None:
        subprocess.run(["openssl", *command.split()], cwd=root, check=True, capture_output=True)

    (root / "ca.cnf").write_text(CA_CONFIG)
    (root / "server.ext").write_text(
        LEAF + "extendedKeyUsage = serverAuth\nsubjectAltName = IP:127.0.0.1,IP:::1\n"
    )
    (root / "client.ext").write_text(LEAF + "extendedKeyUsage = clientAuth\n")
    key = "-config ca.cnf -newkey rsa:2048 -nodes"
    for ca in ("ca", "other-ca"):
        openssl(f"req -x509 {key} -days 2 -subj /CN={ca} -keyout {ca}.key -out {ca}.pem")
    for name in ("server", "client"):
        openssl(f"req {key} -subj /CN={name} -keyout {name}.key -out {name}.csr")
        openssl(
            f"x509 -req -in {name}.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 2"
            f" -out {name}.pem -extfile {name}.ext"
        )
    return {path.name: path for path in root.iterdir()}


def mtls_context(mtls: dict[str, Path]) -> ssl.SSLContext:
    """An ingress that refuses a connection without a client certificate from the first CA."""
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=str(mtls["ca.pem"]))
    context.verify_mode = ssl.CERT_REQUIRED
    # As Python 3.13+ verifies by default, so every Python runs the same check.
    context.verify_flags |= ssl.VERIFY_X509_STRICT
    context.load_cert_chain(mtls["server.pem"], mtls["server.key"])
    return context


def mtls_api(fake_api, mtls: dict[str, Path]) -> FakeApi:
    """The API behind that ingress, the photo URL on it too (local storage)."""
    return fake_api(tls=mtls_context(mtls))


@pytest.mark.parametrize("script", ["quickstart.sh", "smoke-upload.sh"])
def test_a_client_certificate_reaches_an_mtls_ingress(fake_api, tmp_path, mtls, script):
    # -q drops a cert and key set in ~/.curlrc; the photo URL is on the ingress too (local storage).
    api = mtls_api(fake_api, mtls)

    result = run(
        script,
        api,
        tmp_path,
        CURL_CA_BUNDLE=str(mtls["ca.pem"]),
        OCTOREVIEW_CURL_CERT=str(mtls["client.pem"]),
        OCTOREVIEW_CURL_KEY=str(mtls["client.key"]),
    )

    assert result.returncode == 0, result.stderr
    assert api.uploaded.startswith(b"\x89PNG")


@pytest.mark.parametrize(
    ("script", "step"), [("quickstart.sh", "create_review"), ("smoke-upload.sh", "health")]
)
def test_an_mtls_ingress_refuses_a_run_without_the_certificate(
    fake_api, tmp_path, mtls, script, step
):
    api = mtls_api(fake_api, mtls)

    result = run(script, api, tmp_path, CURL_CA_BUNDLE=str(mtls["ca.pem"]))

    assert result.returncode == 1
    lines = result.stderr.splitlines()
    assert lines[0] == f"{script.removesuffix('.sh')}: FAILED at {step} (HTTP 000, request id -)"
    assert lines[1].startswith("  curl: (")


@pytest.mark.parametrize("script", ["quickstart.sh", "smoke-upload.sh"])
def test_the_client_certificate_stays_off_a_store_on_another_origin(
    fake_api, tmp_path, mtls, script
):
    # A store that asks for a certificate from its own CA refuses the API's: it must not see it.
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, cafile=str(mtls["other-ca.pem"]))
    context.verify_mode = ssl.CERT_OPTIONAL
    context.verify_flags |= ssl.VERIFY_X509_STRICT
    context.load_cert_chain(mtls["server.pem"], mtls["server.key"])
    store = fake_api(presigned=True, tls=context)
    api = fake_api(presigned=True, photo_base=store.base, tls=mtls_context(mtls))
    # The store serves what the API received.
    store.default = lambda route: (200, {"Content-Type": "image/png"}, api.uploaded)

    result = run(
        script,
        api,
        tmp_path,
        CURL_CA_BUNDLE=str(mtls["ca.pem"]),
        OCTOREVIEW_CURL_CERT=str(mtls["client.pem"]),
        OCTOREVIEW_CURL_KEY=str(mtls["client.key"]),
    )

    assert result.returncode == 0, result.stderr


def test_the_certificate_follows_the_api_however_its_address_is_spelled(fake_api, tmp_path, mtls):
    # The API's URLs say [::1]; the operator's base URL spells the same address in full.
    if not ipv6_loopback():
        pytest.skip("needs IPv6 loopback")
    api = fake_api(tls=mtls_context(mtls), host="::1")
    spelled = api.base.replace("[::1]", "[0:0:0:0:0:0:0:1]")

    result = run(
        "quickstart.sh",
        api,
        tmp_path,
        base=spelled,
        CURL_CA_BUNDLE=str(mtls["ca.pem"]),
        OCTOREVIEW_CURL_CERT=str(mtls["client.pem"]),
        OCTOREVIEW_CURL_KEY=str(mtls["client.key"]),
    )

    assert result.returncode == 0, result.stderr


@pytest.fixture
def tls_proxy(mtls):
    """An https:// proxy with a certificate from the test CA; it refuses every CONNECT."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(mtls["server.pem"], mtls["server.key"])
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()

    def serve() -> None:
        with contextlib.suppress(OSError):
            while True:
                raw, _ = server.accept()
                # A client that does not trust the certificate ends the handshake.
                with raw, contextlib.suppress(OSError):
                    with context.wrap_socket(raw, server_side=True) as conn:
                        conn.recv(65536)
                        conn.sendall(REFUSED)

    threading.Thread(target=serve, daemon=True).start()
    yield f"https://127.0.0.1:{server.getsockname()[1]}"
    server.close()


@pytest.mark.parametrize(
    ("script", "step"), [("quickstart.sh", "photo_get"), ("smoke-upload.sh", "media_fetch")]
)
def test_an_https_proxy_with_a_private_ca_is_trusted_through_its_own_bundle(
    fake_api, tmp_path, mtls, tls_proxy, script, step
):
    # CURL_CA_BUNDLE covers the server, not the proxy: curl checks it against its built-in store.
    api = fake_api(photo_base="https://photo.test")
    proxy = {"https_proxy": tls_proxy, "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}

    result = run(script, api, tmp_path, OCTOREVIEW_CURL_PROXY_CACERT=str(mtls["ca.pem"]), **proxy)

    # The refusal arrived over a TLS connection to the proxy that curl trusted.
    lines = result.stderr.splitlines()
    assert lines[0] == (
        f"{script.removesuffix('.sh')}: FAILED at {step} (HTTP 000, request id req-proxy)"
    )
    # curl's exit code for it differs between versions (56, or 7 in older ones).
    assert re.fullmatch(r"  curl: \(\d+\) CONNECT tunnel failed, response 403", lines[1])


def test_a_database_outage_names_itself_at_the_health_step(fake_api, tmp_path):
    api = fake_api()
    down = {"data": {"status": "unavailable", "database": "down"}}
    api.answers["health"] = (503, {"Content-Type": "application/json"}, json.dumps(down).encode())

    result = run("smoke-upload.sh", api, tmp_path)

    assert result.stderr.splitlines() == [
        "smoke-upload: FAILED at health (HTTP 503, request id req-health)",
        "  the readiness check finds the database down",
    ]
