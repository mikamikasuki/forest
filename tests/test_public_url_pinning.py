"""Public URLs must be fetched from the address that was checked (issue #346).

A host name can resolve to a public address for the check and to a private one
for the connection. No test here uses an outside host or real DNS.
"""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import threading

import httpx
import pytest

from research.literature import browser, sources

PUBLIC = "93.184.216.34"
PUBLIC_V6 = "2606:2800:220:1:248:1893:25c8:1946"


@pytest.fixture(autouse=True)
def no_proxy_settings(monkeypatch):
    monkeypatch.setattr(sources, "getproxies", lambda: {}, raising=False)


@pytest.fixture
def private_server():
    hits = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            body = b"%PDF-1.4 LOCAL-ONLY"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], hits
    server.shutdown()
    server.server_close()


def resolve_to(monkeypatch, *answers):
    """Each lookup of a host name gets the next answer; the last one repeats."""
    real, remaining = socket.getaddrinfo, list(answers)

    def getaddrinfo(host, port, *args, **kwargs):
        host = host.decode() if isinstance(host, bytes) else host
        if host != "rebind.test":
            return real(host, port, *args, **kwargs)
        addresses = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return [(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))
                for address in addresses]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


def record_requests(monkeypatch, respond):
    """Replace the network under httpx and keep every request that reaches it."""
    sent = []

    def handle(self, request):
        sent.append(request)
        response = respond(request)
        response.request = request
        return response

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    return sent


@pytest.mark.parametrize("fetch", [
    lambda url, folder: browser.read_page(url, folder),
    lambda url, folder: sources.download_pdf(url, folder / "paper.pdf"),
], ids=["read_page", "download_pdf"])
def test_rebound_name_does_not_reach_a_private_server(fetch, private_server, tmp_path, monkeypatch):
    port, hits = private_server
    resolve_to(monkeypatch, [PUBLIC], ["127.0.0.1"])
    connections, connect = [], socket.create_connection

    def create_connection(address, *args, **kwargs):
        connections.append(address[0])
        if address[0] == PUBLIC:
            raise ConnectionRefusedError("not contacted from the tests")
        return connect(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", create_connection)

    with pytest.raises(httpx.ConnectError):
        fetch(f"http://rebind.test:{port}/", tmp_path)

    assert hits == []
    assert connections == [PUBLIC]


def test_request_keeps_the_name_for_host_and_certificate(monkeypatch):
    resolve_to(monkeypatch, [PUBLIC], ["127.0.0.1"])
    sent = record_requests(monkeypatch, lambda request: httpx.Response(200, content=b"ok"))

    with sources.public_stream("https://rebind.test:8443/a?b=c", timeout=5) as response:
        assert response.read() == b"ok"

    [request] = sent
    assert str(request.url) == f"https://{PUBLIC}:8443/a?b=c"
    assert request.headers["Host"] == "rebind.test:8443"
    assert request.extensions["sni_hostname"] == "rebind.test"


def test_next_checked_address_is_used_when_one_is_unreachable(monkeypatch):
    resolve_to(monkeypatch, [PUBLIC_V6, PUBLIC])

    def respond(request):
        if request.url.host == PUBLIC_V6:
            raise httpx.ConnectError("no IPv6 route")
        return httpx.Response(200, content=b"ok")

    sent = record_requests(monkeypatch, respond)
    with sources.public_stream("http://rebind.test/", timeout=5) as response:
        assert response.read() == b"ok"
    assert [request.url.host for request in sent] == [PUBLIC_V6, PUBLIC]


def test_one_private_address_rejects_the_name(monkeypatch):
    resolve_to(monkeypatch, [PUBLIC, "10.0.0.1"])
    sent = record_requests(monkeypatch, lambda request: httpx.Response(200))
    with pytest.raises(ValueError, match="Private"):
        with sources.public_stream("http://rebind.test/", timeout=5):
            pass
    assert sent == []


def test_redirect_to_a_private_address_is_rejected(tmp_path, monkeypatch):
    resolve_to(monkeypatch, [PUBLIC])
    sent = record_requests(monkeypatch, lambda request: httpx.Response(302, headers={"Location": "http://127.0.0.1/x"}))
    with pytest.raises(ValueError, match="Private"):
        browser.read_page("http://rebind.test/", tmp_path)
    assert len(sent) == 1


class FakeRoute:
    def __init__(self, url, method="GET"):
        self.request = type("Request", (), {"url": url, "method": method,
                                            "headers": {"accept": "*/*", "cookie": "a=b"}})()
        self.result = None

    def continue_(self): self.result = "continued"
    def abort(self): self.result = "aborted"
    def fulfill(self, **answer): self.result = answer


def test_screenshot_requests_use_the_checked_fetch(monkeypatch):
    seen = []

    @contextmanager
    def stream(url, *, timeout, headers):
        seen.append((url, headers))
        if url.endswith("/old"):
            yield httpx.Response(301, headers={"Location": "/new"})
        else:
            yield httpx.Response(200, headers={"Content-Type": "text/css"}, content=b"body{}")

    monkeypatch.setattr(browser, "public_stream", stream)
    route = FakeRoute("https://example.org/old")
    browser._fetch_for_browser(route)
    assert route.result == {"status": 200, "headers": {"content-type": "text/css"}, "body": b"body{}"}
    assert seen == [("https://example.org/old", {"accept": "*/*"}), ("https://example.org/new", {"accept": "*/*"})]


@pytest.mark.parametrize("url,method,result", [
    ("http://127.0.0.1/", "GET", "aborted"),
    ("file:///etc/passwd", "GET", "aborted"),
    ("https://example.org/", "POST", "aborted"),
    ("data:text/plain,x", "GET", "continued"),
])
def test_screenshot_requests_that_are_not_public(url, method, result):
    route = FakeRoute(url, method)
    browser._fetch_for_browser(route)
    assert route.result == result
