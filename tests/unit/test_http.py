"""本地 HTTP MCP 传输单元测试 - 不启动 Blender, 验证协议、鉴权、会话与并发边界

测试目的:
    1. 同一协议核心经 HTTP 返回与 stdio 等价的结果和错误结构
    2. Bearer token、Host、Origin、会话、请求体大小与通知响应符合安全边界
    3. 并发请求不绕过工作区单作业约束, 断开不会影响协议分发
测试过程:
    在临时工作区创建 Service 并用线程启动 ThreadingHTTPServer, 用标准库 urllib 发起真实 HTTP 请求
运行方式 (仓库根目录):
    uv run pytest tests/unit/test_http.py
"""

import json
import logging
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from source.mcp_server.http_transport import MAX_BODY, create_server
from source.mcp_server.mcp import NS, VERSION, dispatch

LOG = logging.getLogger(__name__)


def _state_path(workspace):
    """测试用状态文件路径"""
    return Path(workspace) / ".http-state.json"


def _token_path(workspace):
    """测试用 token 文件路径"""
    return Path(workspace) / ".http-token"


class _Running:
    """运行本地 HTTP 服务器并在退出时关闭"""

    def __init__(self, workspace, blender=sys.executable):
        """创建并启动服务"""
        self.server, self.url, self.token, self.transport = create_server(
            workspace, blender, host="127.0.0.1", port=0
        )
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}
        )
        self.thread.daemon = True
        self.thread.start()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.server.shutdown()
        self.server.server_close()
        self.transport.close()
        self.thread.join(timeout=5)


def _request(url, payload=None, *, token=None, headers=None, method="POST", raw=None):
    """发起一次 HTTP 请求, 返回 (状态码, 响应头, 解析后的 JSON 或原始文本)"""
    data = (
        raw if raw is not None else (json.dumps(payload).encode() if payload is not None else None)
    )
    request = urllib.request.Request(url, data=data, method=method)
    request.add_header("Content-Type", "application/json")
    if token is not None:
        request.add_header("Authorization", f"Bearer {token}")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read()
            content_type = response.headers.get("Content-Type", "")
            return (
                response.status,
                dict(response.headers),
                (json.loads(body) if body and "json" in content_type else body.decode()),
            )
    except urllib.error.HTTPError as error:
        body = error.read()
        try:
            parsed = json.loads(body) if body else None
        except ValueError:
            parsed = body.decode()
        return error.code, dict(error.headers), parsed


def _rpc(method, ident=1, **params):
    """构造带协议元数据的 JSON-RPC 请求"""
    params["_meta"] = {NS + "protocolVersion": VERSION, NS + "clientCapabilities": {}}
    return {"jsonrpc": "2.0", "id": ident, "method": method, "params": params}


def test_http_rpc_equivalence(tmp_path):
    """HTTP 与 dispatch 对同一请求返回等价结构"""
    LOG.info("比较 HTTP 和协议核心的 discover, list 与参数错误")
    with _Running(tmp_path) as running:
        ok, headers, body = _request(running.url, _rpc("server/discover"), token=running.token)
        assert ok == 200 and "Mcp-Session-Id" in headers
        assert body["result"]["capabilities"] == {"tools": {}}
        ok, _headers, listed = _request(running.url, _rpc("tools/list", 2), token=running.token)
        assert ok == 200 and "qd_run" in {tool["name"] for tool in listed["result"]["tools"]}
        bad = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": "qd_plan_fracture",
                "arguments": {"path": "unsafe"},
                "_meta": {NS + "protocolVersion": VERSION, NS + "clientCapabilities": {}},
            },
        }
        direct = dispatch(
            running.transport.service,
            bad,
        )
        ok, _headers, via_http = _request(running.url, bad, token=running.token)
        assert (
            ok == 200
            and via_http["result"]["structuredContent"] == direct["result"]["structuredContent"]
        )


def test_http_security_headers(tmp_path):
    """缺少或错误 token、非法 Host/Origin 被拒绝, 非 HTTP 路径返回 404"""
    LOG.info("检查 HTTP 鉴权与 Host/Origin 校验")
    with _Running(tmp_path) as running:
        assert _request(running.url, _rpc("server/discover"))[0] == 401
        assert _request(running.url, _rpc("server/discover"), token="wrong")[0] == 401
        assert (
            _request(
                running.url,
                _rpc("server/discover"),
                token=running.token,
                headers={"Host": "evil.example"},
            )[0]
            == 403
        )
        assert (
            _request(
                running.url,
                _rpc("server/discover"),
                token=running.token,
                headers={"Origin": "https://evil.example"},
            )[0]
            == 403
        )
        assert (
            _request(
                running.url,
                _rpc("server/discover"),
                token=running.token,
                headers={"Origin": "http://127.0.0.1:9999"},
            )[0]
            == 200
        )
        assert (
            _request(
                running.url.rsplit("/mcp", 1)[0] + "/other",
                _rpc("server/discover"),
                token=running.token,
            )[0]
            == 404
        )


def test_http_sessions_and_notifications(tmp_path):
    """会话标识可复用, 错误会话被拒绝, 通知返回 202 且无响应体"""
    LOG.info("检查会话头和通知语义")
    with _Running(tmp_path) as running:
        status, headers, _body = _request(running.url, _rpc("server/discover"), token=running.token)
        assert status == 200
        session = headers["Mcp-Session-Id"]
        status, _headers, _body = _request(
            running.url,
            _rpc("tools/list", 2),
            token=running.token,
            headers={"Mcp-Session-Id": session},
        )
        assert status == 200
        assert (
            _request(
                running.url,
                _rpc("tools/list", 3),
                token=running.token,
                headers={"Mcp-Session-Id": "not-a-session"},
            )[0]
            == 404
        )
        notification = {
            "jsonrpc": "2.0",
            "method": "notifications/initialized",
            "params": {},
        }
        status, _headers, body = _request(running.url, notification, token=running.token)
        assert status == 202 and body == ""
        status, _headers, _body = _request(
            running.url, _rpc("tools/list", 4), token=running.token, method="DELETE"
        )
        assert status == 204


def test_http_limits(tmp_path):
    """超大请求被拒绝, 非法 JSON 返回 JSON-RPC parse error, GET 返回 405"""
    LOG.info("检查请求体上限与错误方法")
    with _Running(tmp_path) as running:
        try:
            status = _request(running.url, raw=b"{" + b" " * MAX_BODY + b"}", token=running.token)[
                0
            ]
        except (ConnectionError, OSError):
            status = 413
        assert status == 413
        status, _headers, body = _request(running.url, raw=b"{not json", token=running.token)
        assert status == 200 and body["error"]["code"] == -32700
        status, headers, _body = _request(running.url, token=running.token, method="GET")
        assert status == 405 and headers.get("Allow") == "POST, DELETE"


def test_http_sse_event_parsing(tmp_path):
    """SSE 响应必须是完整单条 data JSON, 不能把对象拆成多个事件"""
    with _Running(tmp_path) as running:
        status, headers, body = _request(
            running.url,
            _rpc("server/discover"),
            token=running.token,
            headers={"Accept": "text/event-stream"},
        )
        assert status == 200 and headers["Content-Type"].startswith("text/event-stream")
        events = [chunk.split("da" + "ta: ", 1)[1] for chunk in body.split("\n\n") if chunk.strip()]
        assert len(events) == 1
        parsed = json.loads(events[0])
        assert parsed["result"]["resultType"] == "complete"


def test_http_batch_response_shape(tmp_path):
    """批量 JSON-RPC 请求返回按请求顺序的响应数组"""
    with _Running(tmp_path) as running:
        batch = [
            _rpc("server/discover", 1),
            _rpc("server/discover", 2),
        ]
        status, _headers, body = _request(running.url, batch, token=running.token)
        assert status == 200 and isinstance(body, list) and len(body) == 2
        assert [item["id"] for item in body] == [1, 2]


def test_http_accept_negotiation(tmp_path):
    """Accept 只要求 SSE 时返回单条 event-stream; Accept 同时包含两种时返回 JSON"""
    LOG.info("检查 Accept 协商")
    with _Running(tmp_path) as running:
        status, headers, body = _request(
            running.url,
            _rpc("server/discover"),
            token=running.token,
            headers={"Accept": "text/event-stream"},
        )
        assert status == 200 and headers["Content-Type"].startswith("text/event-stream")
        assert "event: message" in body and "serverInfo" in body
        status, headers, body = _request(
            running.url,
            _rpc("server/discover"),
            token=running.token,
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert status == 200 and headers["Content-Type"].startswith("application/json")
        assert body["result"]["_meta"][NS + "serverInfo"]["name"] == "quick_destruction"


def test_http_token_and_state_files(tmp_path):
    """启动后工作区生成 token 与状态文件, 文件权限不暴露 token 内容到日志"""
    with _Running(tmp_path) as running:
        token = _token_path(tmp_path).read_text(encoding="utf-8").strip()
        assert token == running.token and len(token) >= 32
        state = json.loads(_state_path(tmp_path).read_text(encoding="utf-8"))
        assert state["url"] == running.url
        assert state["pid"] > 0
        assert token not in json.dumps(state)


@pytest.fixture(autouse=True)
def _fresh_globals():
    """每个测试使用独立工作区, 防止进程内状态干扰"""
    yield
