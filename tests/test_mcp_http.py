import pytest
from mcp.server.mcpserver.exceptions import ToolError

from metewright.mcp import BearerReadGate, _require_read, _require_write, parse_http_bind

CONFIG = {"service": {"auth": {"read_env": "MW_T_READ", "write_env": "MW_T_WRITE"}}}


class FakeCtx:
    def __init__(self, headers):
        self.headers = headers


@pytest.fixture(autouse=True)
def tokens(monkeypatch):
    monkeypatch.setenv("MW_T_READ", "r-token")
    monkeypatch.setenv("MW_T_WRITE", "w-token")


def test_parse_http_bind():
    assert parse_http_bind("127.0.0.1:8781") == ("127.0.0.1", 8781)
    assert parse_http_bind("[::1]:9000") == ("::1", 9000)
    for bad in ("nonsense", ":80", "host:", "host:0", "host:70000", "host:abc"):
        with pytest.raises(ValueError):
            parse_http_bind(bad)


def test_stdio_requests_are_not_gated():
    _require_read(CONFIG, None)
    _require_write(CONFIG, None)
    _require_write(CONFIG, FakeCtx(None))


def test_http_read_and_write_gating():
    _require_read(CONFIG, FakeCtx({"authorization": "Bearer r-token"}))
    _require_write(CONFIG, FakeCtx({"authorization": "Bearer w-token"}))
    with pytest.raises(ToolError, match="unauthenticated"):
        _require_read(CONFIG, FakeCtx({}))
    with pytest.raises(ToolError, match="forbidden"):
        _require_write(CONFIG, FakeCtx({"authorization": "Bearer r-token"}))
    with pytest.raises(ToolError, match="unauthenticated"):
        _require_write(CONFIG, FakeCtx({"authorization": "Bearer nope"}))


def test_no_auth_configured_allows_http():
    _require_read({}, FakeCtx({}))
    _require_write({}, FakeCtx({}))


async def _drive(gate, headers):
    sent = []
    called = []

    async def app(scope, receive, send):
        called.append(True)

    gate.app = app

    async def send(message):
        sent.append(message)

    await gate({"type": "http", "headers": headers}, None, send)
    return sent, called


def test_gate_rejects_missing_token_and_passes_valid():
    import anyio

    gate = BearerReadGate(None, CONFIG)
    sent, called = anyio.run(_drive, gate, [])
    assert sent[0]["status"] == 401 and not called
    sent, called = anyio.run(_drive, gate, [(b"authorization", b"Bearer r-token")])
    assert not sent and called
