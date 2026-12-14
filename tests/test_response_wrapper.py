import json

import pytest

from src.api.middleware.response_wrapper import ResponseWrapper


def _make_app(
    *,
    status: int = 200,
    content_type: bytes = b"application/json",
    body: bytes = b'{"hello": "world"}',
    chunks: list[bytes] | None = None,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
):
    """Build a minimal ASGI app that emits one JSON-ish response."""

    async def app(scope, receive, send):
        headers = [(b"content-type", content_type)]
        headers.extend(extra_headers or [])
        await send({"type": "http.response.start", "status": status, "headers": headers})
        if chunks is None:
            await send({"type": "http.response.body", "body": body})
            return
        for chunk in chunks:
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        await send({"type": "http.response.body", "body": b""})

    return app


async def _run(app, scope=None):
    sent = []

    async def receive():
        return {"type": "http.request"}

    async def send(message):
        sent.append(message)

    http_scope = scope or {"type": "http", "method": "GET", "path": "/", "headers": []}
    await ResponseWrapper(app)(http_scope, receive, send)
    return sent


def _start(sent):
    return next(m for m in sent if m["type"] == "http.response.start")


def _body(sent):
    return b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")


def _header(message, name: bytes):
    for header_name, value in message["headers"]:
        if header_name.lower() == name:
            return value
    return None


@pytest.mark.parametrize("status", [200, 201])
async def test_wraps_successful_json_response(status):
    sent = await _run(_make_app(status=status))

    start = _start(sent)
    assert start["status"] == status
    assert _header(start, b"content-type") == b"application/json"

    enveloped = _body(sent)
    assert _header(start, b"content-length") == str(len(enveloped)).encode("latin-1")
    assert json.loads(enveloped) == {
        "code": status,
        "msg": "ok",
        "data": {"hello": "world"},
    }


async def test_wraps_json_content_type_with_charset_parameter():
    sent = await _run(_make_app(content_type=b"application/json; charset=utf-8"))

    assert json.loads(_body(sent))["data"] == {"hello": "world"}


async def test_accumulates_chunked_body_before_wrapping():
    sent = await _run(_make_app(chunks=[b'{"hel', b'lo": ', b'"world"}']))

    assert _start(sent)["status"] == 200
    assert json.loads(_body(sent))["data"] == {"hello": "world"}


async def test_error_responses_pass_through_unchanged():
    body = b'{"detail": "not found"}'
    sent = await _run(_make_app(status=404, body=body))

    assert _start(sent)["status"] == 404
    assert _body(sent) == body


async def test_non_json_success_response_pass_through_unchanged():
    body = b"plain text"
    sent = await _run(_make_app(content_type=b"text/plain", body=body))

    assert _start(sent)["status"] == 200
    assert _body(sent) == body


async def test_binary_download_keeps_original_headers_and_body():
    body = b"\x00\x01\x02skillhub"
    sent = await _run(
        _make_app(
            content_type=b"application/octet-stream",
            body=body,
            extra_headers=[(b"content-disposition", b"attachment; filename=skill.zip")],
        )
    )

    start = _start(sent)
    assert start["status"] == 200
    assert _header(start, b"content-disposition") == b"attachment; filename=skill.zip"
    assert _body(sent) == body


async def test_invalid_json_body_falls_back_to_original_response():
    body = b"not-json"
    sent = await _run(_make_app(body=body))

    assert _start(sent)["status"] == 200
    assert _body(sent) == body


async def test_non_http_scope_is_forwarded_untouched():
    received = []

    async def app(scope, receive, send):
        received.append(scope)
        await send({"type": "websocket.accept"})

    sent = await _run(app, scope={"type": "websocket", "path": "/ws"})

    assert received == [{"type": "websocket", "path": "/ws"}]
    assert sent == [{"type": "websocket.accept"}]
