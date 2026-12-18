"""AUD-106: local UI hardening (loopback bind, no wildcard CORS, body cap, CSRF token)."""

from __future__ import annotations

import http.client
import json
import re
import threading
from http.server import ThreadingHTTPServer

import pytest

from azhub import ui


class _NoBind(ThreadingHTTPServer):
    def __init__(self, *a, **k):  # capture handler without binding in serve(); tests bind themselves
        raise OSError("test: no bind")


def _handler_for(monkeypatch, host="127.0.0.1"):
    captured = {}

    class Capture(ThreadingHTTPServer):
        def __init__(self, addr, handler):
            captured["handler"] = handler
            raise OSError("captured")

    monkeypatch.setattr(ui, "ThreadingHTTPServer", Capture)
    # serve() builds a subclass of ThreadingHTTPServer; patching the base catches subclass init too.
    assert ui.serve(host, 0) == 1
    return captured["handler"]


class Server:
    def __init__(self, handler, host="127.0.0.1"):
        fam = handler.__mro__
        self.httpd = ThreadingHTTPServer((host, 0), handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        data = r.read()
        hdrs = {k.lower(): v for k, v in r.getheaders()}
        c.close()
        return r.status, hdrs, data

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def srv(monkeypatch):
    handler = _handler_for(monkeypatch)
    s = Server(handler)
    yield s
    s.close()


def _token(s: Server) -> str:
    status, _, body = s.req("GET", "/")
    assert status == 200
    m = re.search(rb'name="azhub-ui-token" content="([^"]+)"', body)
    assert m and m.group(1)
    return m.group(1).decode()


def _post(s, path, token=None, origin=None, host=None, body=b"{}", extra=None):
    h = {"Content-Type": "application/json", "Host": host or f"127.0.0.1:{s.port}"}
    if token is not None:
        h["X-AZHub-Token"] = token
    if origin is not None:
        h["Origin"] = origin
    if extra:
        h.update(extra)
    return s.req("POST", path, body=body, headers=h)


def test_no_wildcard_cors(srv):
    for method, path in (("GET", "/"), ("GET", "/v1/health"), ("OPTIONS", "/v1/place")):
        status, hdrs, _ = srv.req(method, path, headers={"Origin": "https://evil.example"})
        assert "access-control-allow-origin" not in hdrs
    status, hdrs, _ = _post(srv, "/v1/place", token=_token(srv))
    assert "access-control-allow-origin" not in hdrs


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "example.com", "", "::"])
def test_non_loopback_bind_refused(host, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not bind")

    monkeypatch.setattr(ui, "ThreadingHTTPServer", boom)
    assert ui.serve(host, 0) == 2


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_loopback_hosts_accepted(host):
    assert ui.is_loopback_host(host)


def test_oversized_content_length_413(srv):
    tok = _token(srv)
    big = b"{\"x\":\"" + b"a" * (ui.MAX_BODY_BYTES + 10) + b"\"}"
    status, _, _ = _post(srv, "/v1/place", token=tok, body=big)
    assert status == 413




def test_bad_content_length_rejected(srv):
    tok = _token(srv)
    for bad, want in (("-5", 400), ("abc", 400), ("1e3", 400)):
        status, _, _ = _post(srv, "/v1/place", token=tok, body=b"", extra={"Content-Length": bad})
        assert status == want, bad


def test_missing_content_length_rejected(srv):
    tok = _token(srv)
    c = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=5)
    c.putrequest("POST", "/v1/place", skip_accept_encoding=True)
    c.putheader("Host", f"127.0.0.1:{srv.port}")
    c.putheader("X-AZHub-Token", tok)
    c.endheaders()
    r = c.getresponse()
    assert r.status == 411
    c.close()


MUTATING = ["/v1/place", "/v1/tether_declare"]


@pytest.mark.parametrize("path", MUTATING)
def test_missing_token_403(srv, path):
    status, _, _ = _post(srv, path)
    assert status == 403


@pytest.mark.parametrize("path", MUTATING)
def test_wrong_token_403(srv, path):
    status, _, _ = _post(srv, path, token="not-the-token")
    assert status == 403


@pytest.mark.parametrize("path", MUTATING)
def test_cross_origin_403(srv, path):
    tok = _token(srv)
    status, _, _ = _post(srv, path, token=tok, origin="https://evil.example")
    assert status == 403
    status, _, _ = _post(srv, path, token=tok, origin="null")
    assert status == 403


@pytest.mark.parametrize("path", MUTATING)
def test_dns_rebinding_host_403(srv, path):
    tok = _token(srv)
    status, _, _ = _post(srv, path, token=tok, host=f"evil.example:{srv.port}")
    assert status == 403
    status, _, _ = srv.req("GET", "/", headers={"Host": "evil.example"})
    assert status == 403


@pytest.mark.parametrize("path", MUTATING)
def test_valid_loopback_token_post_succeeds(srv, path):
    tok = _token(srv)
    status, hdrs, body = _post(srv, path, token=tok, origin=f"http://127.0.0.1:{srv.port}")
    assert status != 403 and status not in (400, 411, 413), (status, body)
    assert "access-control-allow-origin" not in hdrs
    status2, _, _ = _post(srv, path, token=tok)
    assert status2 == status


def test_token_is_random_per_server(monkeypatch):
    h1 = _handler_for(monkeypatch)
    h2 = _handler_for(monkeypatch)
    a, b = Server(h1), Server(h2)
    try:
        assert _token(a) != _token(b)
        # token from another server instance is rejected
        status, _, _ = _post(b, "/v1/place", token=_token(a))
        assert status == 403
    finally:
        a.close()
        b.close()


def test_ui_fetch_calls_send_token():
    html = ui.chrome("tok")
    assert 'content="tok"' in html
    assert html.count("x-azhub-token") >= 3
