"""A HEAD response carries no body (docs/spec.md section 5).

Written for octoreview, not copied from octonomy (docs/architecture.md).
"""

from __future__ import annotations


class HeadBodyMiddleware:
    """Send a HEAD response's status and headers, never its body.

    Neither Django nor gunicorn 23 drops the body of a HEAD response: gunicorn writes whatever the
    application returns. Django's test client and runserver drop it themselves, so tests pass
    while the image sends the GET body after a HEAD response's headers. This does what the test
    client's ``conditional_content_removal`` does. It is first in ``MIDDLEWARE`` so it sees the
    final response, after ``CommonMiddleware`` has set the GET ``Content-Length``, which stays.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.method == "HEAD":
            if response.streaming:
                # The replaced body's close() stays registered as a resource closer, so a file
                # still closes when the server closes the response. On a FileResponse this also
                # clears file_to_stream, so gunicorn's wsgi.file_wrapper has nothing to send.
                response.streaming_content = []
            else:
                response.content = b""
        return response
