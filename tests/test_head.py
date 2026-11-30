"""A HEAD response carries no body (docs/spec.md section 5).

Django's test client drops HEAD bodies itself (``conditional_content_removal``), so these tests
call the middleware and the WSGI handler directly; the smoke `head` step checks gunicorn.
"""

from __future__ import annotations

import pytest
from django.conf import settings
from django.core.handlers.wsgi import WSGIHandler
from django.http import FileResponse, HttpResponse, StreamingHttpResponse
from django.test import RequestFactory

from octoreview.core.head import HeadBodyMiddleware

# Closing a response sends request_finished, whose close_old_connections touches the database.
pytestmark = pytest.mark.django_db


class TrackedBody:
    """A streaming body that records whether it was read and closed."""

    def __init__(self, chunks):
        self.chunks = chunks
        self.read = False
        self.closed = False

    def __iter__(self):
        # A generator, so `read` records a chunk handed out, not the iter() the response calls
        # when it is built.
        for chunk in self.chunks:
            self.read = True
            yield chunk

    def close(self):
        self.closed = True


def run(method, response):
    request = getattr(RequestFactory(), method)("/anything")
    return HeadBodyMiddleware(lambda _request: response)(request)


def test_head_drops_a_plain_body_and_keeps_its_headers():
    response = HttpResponse(b'{"data": {}}', status=200, content_type="application/json")
    response["Content-Length"] = "12"

    result = run("head", response)

    assert result.status_code == 200
    assert result.content == b""
    assert result["Content-Length"] == "12"
    assert result["Content-Type"] == "application/json"


def test_head_drops_a_streaming_body_and_still_closes_it():
    body = TrackedBody([b"abc", b"def"])
    response = StreamingHttpResponse(body, status=206)
    response["Content-Length"] = "6"

    result = run("head", response)

    assert b"".join(result.streaming_content) == b""
    assert result["Content-Length"] == "6"
    result.close()
    assert body.closed
    assert not body.read


def test_head_on_a_file_response_leaves_nothing_for_the_file_wrapper(tmp_path):
    path = tmp_path / "photo.png"
    path.write_bytes(b"\x89PNG" + bytes(60))
    handle = path.open("rb")

    result = run("head", FileResponse(handle, content_type="image/png"))

    # Django's WSGI handler hands file_to_stream to wsgi.file_wrapper, which gunicorn sends
    # whatever the request method was.
    assert result.file_to_stream is None
    assert b"".join(result.streaming_content) == b""
    assert result["Content-Length"] == "64"
    result.close()
    assert handle.closed


def test_get_passes_unchanged():
    body = TrackedBody([b"abc"])
    plain = run("get", HttpResponse(b"hello"))
    streaming = run("get", StreamingHttpResponse(body))

    assert plain.content == b"hello"
    assert b"".join(streaming.streaming_content) == b"abc"


def test_the_middleware_runs_first():
    # Outside CommonMiddleware, so the GET Content-Length is already set, and outside every
    # other middleware, so nothing adds a body back.
    assert settings.MIDDLEWARE[0] == "octoreview.core.head.HeadBodyMiddleware"


def test_the_wsgi_handler_returns_no_body_for_head():
    # /api/v1 GET operations accept GET only, so HEAD answers the JSON 405 envelope (TODOS
    # PLT-15); its headers stay and its body does not.
    environ = RequestFactory().head("/api/v1/health/live").environ
    started = {}

    def start_response(status, headers, exc_info=None):
        started["status"] = status
        started["headers"] = dict(headers)

    result = WSGIHandler()(environ, start_response)
    try:
        body = b"".join(result)
    finally:
        result.close()

    assert started["status"].startswith("405")
    assert int(started["headers"]["Content-Length"]) > 0
    assert body == b""
