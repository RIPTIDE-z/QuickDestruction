"""Streamable HTTP 传输 - 常驻本地 MCP 服务, 复用协议核心与 Service

安全边界: 默认只监听 127.0.0.1, 每个请求校验 Bearer token、Host 和 Origin,
限制请求体大小与同步 Blender worker 的并发数; 作业执行仍由 supervisor 子进程负责
"""

import hmac
import os
import secrets
import socket
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from ..framework.agent_config import (
    HTTP_HOST,
    HTTP_PATH,
    HTTP_PORT,
    ensure_http_token,
    http_url,
    read_http_token,
    state_path,
)
from .mcp import RequestWindow, dispatch, encode, error
from .service import Service
from .storage import Store, decode, save

# 单个 HTTP 请求体上限, 字节; 只接收结构化 JSON-RPC 和必要参数
MAX_BODY = 4 * 1024 * 1024
# 默认同步 Blender worker 调用并发上限
MAX_WORKERS = 2
# 默认请求窗口: 60 秒内最多 180 个带 id 的请求
REQUEST_LIMIT = 180
REQUEST_WINDOW = 60.0
# 默认会话寿命与清理周期, 秒
SESSION_TTL = 3600.0
SESSION_SWEEP = 60.0
# 允许的本机 Host 名称
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _origin_allowed(origin):
    """只允许无 Origin 的本地 CLI/工具和本机环回 Origin, 拒绝任意网页跨站调用

    origin 请求头原始值, 可为 None
    返回 允许为真
    """
    if origin is None:
        return True
    try:
        parsed = urlsplit(origin)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and parsed.hostname in LOOPBACK_HOSTS


def _host_allowed(host_header, bound_host):
    """校验 Host 头, 防止 DNS rebinding 和错误的主机名请求

    host_header Host 请求头原始值
    bound_host 服务绑定的地址
    返回 允许为真
    """
    if not host_header:
        return False
    name = host_header.strip().lower()
    if name.startswith("["):
        hostname = name[1:].split("]", 1)[0]
    else:
        hostname = name.rsplit(":", 1)[0] if name.count(":") == 1 else name
    return hostname in LOOPBACK_HOSTS or hostname == str(bound_host).lower()


def _parse_jsonrpc(body):
    """严格解码请求体, 拒绝非对象、重复键、NaN 和过大数值

    body 请求体字节
    返回 请求字典列表; 解析失败时抛 ValueError
    """
    request = decode(body.decode("utf-8"))
    if isinstance(request, list):
        if not request or not all(isinstance(item, dict) for item in request):
            raise ValueError("Invalid batch")
        return request
    if not isinstance(request, dict):
        raise ValueError("Invalid request")
    return [request]


def _sse(payload):
    """把一条 JSON-RPC 响应编码为单条 SSE 事件

    payload 响应字典
    返回 字节串
    """
    return b"event: message\ndata: " + encode(payload).encode("utf-8") + b"\n\n"


class _SessionStore:
    """传输层会话标识登记, 只用于会话复用和清理, 不作为身份凭证"""

    def __init__(self, ttl=SESSION_TTL, sweep=SESSION_SWEEP):
        """设置会话寿命与清理周期

        ttl 会话闲置失效时长, 秒
        sweep 清理间隔, 秒
        """
        self.ttl = ttl
        self.sweep = sweep
        self._lock = threading.Lock()
        # 会话标识 -> 最近访问时间
        self._sessions = {}
        self._last_sweep = time.monotonic()

    def create(self):
        """创建新的高熵会话标识

        返回 会话标识字符串
        """
        with self._lock:
            self._sweep_locked()
            session = secrets.token_urlsafe(24)
            self._sessions[session] = time.monotonic()
            return session

    def touch(self, session):
        """核验会话标识并刷新最近访问时间

        session 请求带来的会话标识; None 或空串视为新会话
        返回 存在为真
        """
        if not session:
            return True
        with self._lock:
            now = time.monotonic()
            self._sweep_locked(now)
            if session not in self._sessions:
                return False
            self._sessions[session] = now
            return True

    def remove(self, session):
        """删除会话标识

        session 要删除的会话标识
        返回 无
        """
        with self._lock:
            self._sessions.pop(session, None)

    def _sweep_locked(self, now=None):
        """清理闲置会话, 调用方已持有锁

        now 当前单调时间, 省略时取系统当前时间
        """
        now = time.monotonic() if now is None else now
        if now - self._last_sweep < self.sweep:
            return
        self._last_sweep = now
        for key in [key for key, seen in self._sessions.items() if now - seen > self.ttl]:
            del self._sessions[key]


class _Transport:
    """把一次已鉴权的 HTTP 请求转换成 MCP 响应

    协议核心通过 dispatch 共用; 传输层只处理编码、会话窗口和并发池
    """

    def __init__(self, service, *, workers=MAX_WORKERS, session_store=None):
        """装配 HTTP 传输

        service 工具服务
        workers 同步 Blender worker 调用并发上限
        session_store 会话登记
        """
        self.service = service
        self.window = RequestWindow(limit=REQUEST_LIMIT, seconds=REQUEST_WINDOW)
        self.sessions = session_store or _SessionStore()
        # 有界线程池限制同时进入 Service 的同步 worker 调用, 避免多连接不断启动 Blender
        self._pool = ThreadPoolExecutor(
            max_workers=max(1, int(workers)), thread_name_prefix="qd-mcp"
        )

    def close(self):
        """释放线程池"""
        self._pool.shutdown(wait=False, cancel_futures=True)

    def accepts(self, session):
        """请求头中的会话标识是否有效

        session 请求头中的 Mcp-Session-Id, 可为 None
        返回 有效为真
        """
        return self.sessions.touch(session)

    def execute(self, body, accept="json"):
        """解析并执行一条 HTTP 请求体

        body 请求体字节
        accept 客户端 Accept 决定的响应模式, json 或 sse
        返回 (响应列表, 响应模式); 响应列表为空表示通知没有响应
        """
        try:
            requests = _parse_jsonrpc(body)
        except (UnicodeDecodeError, ValueError, RecursionError):
            return [error(None, -32700, "Parse error")], "json"
        responses = []
        for request in requests:
            ref = request.get("id") if isinstance(request, dict) else None
            if isinstance(request, dict) and "id" in request:
                if type(ref) not in (str, int):
                    responses.append(error(None, -32600, "Invalid id"))
                    continue
                if not self.window.allow():
                    responses.append(error(ref, -32000, "Too many requests"))
                    continue
            try:
                response = self._pool.submit(dispatch, self.service, request).result()
            except Exception:
                traceback.print_exc(file=sys.stderr)
                response = error(ref, -32603, "Internal error")
            if response is not None:
                responses.append(response)
        if len(requests) == 1 and accept == "sse" and responses:
            return [responses[0]], "sse"
        return responses, "json"


class _Handler(BaseHTTPRequestHandler):
    """Streamable HTTP 端点处理器, 绑定单个传输实例"""

    server_version = "QuickDestructionMCP/1.0"

    def log_message(self, _format, *_args):
        """协议请求不写访问日志到 stdout, 避免干扰宿主"""
        return

    def _send(self, status, payload=None, *, content_type=None, extra=None):
        """发送 JSON 或空响应, 并合并公共头

        status HTTP 状态码
        payload 可序列化字典, 为 None 时发送空响应体
        content_type 响应体 MIME, 默认 JSON
        extra 额外响应头
        返回 无
        """
        body = b"" if payload is None else encode(payload).encode("utf-8")
        self.send_response(status)
        headers = {
            "Content-Type": content_type or "application/json; charset=utf-8",
            "Cache-Control": "no-store",
        }
        if extra:
            headers.update(extra)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _authorized(self):
        """校验 Bearer token、Host 和 Origin, 失败时直接写响应并返回 False"""
        transport = self.server.transport
        if not _host_allowed(self.headers.get("Host"), self.server.host):
            self._send(403, {"error": "Invalid Host"})
            return False
        if not _origin_allowed(self.headers.get("Origin")):
            self._send(403, {"error": "Invalid Origin"})
            return False
        header = self.headers.get("Authorization", "")
        prefix = "Bearer "
        supplied = header[len(prefix) :] if header.startswith(prefix) else ""
        if not supplied or not hmac.compare_digest(supplied, self.server.token):
            self._send(401, {"error": "Unauthorized"}, extra={"WWW-Authenticate": "Bearer"})
            return False
        session = self.headers.get("Mcp-Session-Id")
        if session and not transport.accepts(session):
            self._send(404, {"error": "Unknown session"})
            return False
        return True

    def do_DELETE(self):
        """DELETE 会话结束通知, 清理会话标识"""
        if not self._authorized():
            return
        session = self.headers.get("Mcp-Session-Id")
        if session:
            self.server.transport.sessions.remove(session)
        self._send(204, None)

    def do_GET(self):
        """GET 不提供推送流, 明确返回 405 并告知只支持 POST 与 DELETE"""
        if not self._authorized():
            return
        self._send(405, {"error": "Method not allowed"}, extra={"Allow": "POST, DELETE"})

    def _read_body(self):
        """读取并限制请求体长度, 失败时写响应并返回 None"""
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send(400, {"error": "Invalid Content-Length"})
            return None
        if length < 0 or length > MAX_BODY:
            # 不把超大请求体读进内存; 关闭连接让客户端立即收到 413 响应
            self.close_connection = True
            self._send(413, {"error": "Request too large"})
            return None
        body = self.rfile.read(length)
        if len(body) != length:
            self._send(400, {"error": "Incomplete request body"})
            return None
        return body

    def _reply(self, responses, mode):
        """按响应模式和列表长度发送 JSON、SSE 或 202 空响应"""
        session = self.headers.get("Mcp-Session-Id") or self.server.transport.sessions.create()
        if not responses:
            self._send(202, None, extra={"Mcp-Session-Id": session})
            return
        if mode == "sse":
            stream = b"".join(_sse(item) for item in responses)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Mcp-Session-Id", session)
            self.send_header("Content-Length", str(len(stream)))
            self.end_headers()
            self.wfile.write(stream)
            return
        payload = responses[0] if len(responses) == 1 else responses
        self._send(200, payload, extra={"Mcp-Session-Id": session})

    def do_POST(self):
        """POST /mcp 接收 JSON-RPC, 鉴权后按 Accept 返回 JSON 或 SSE"""
        if urlsplit(self.path).path != HTTP_PATH:
            self._send(404, {"error": "Not found"})
            return
        if not self._authorized():
            return
        body = self._read_body()
        if body is None:
            return
        accept = self.headers.get("Accept", "")
        mode = (
            "sse" if "text/event-stream" in accept and "application/json" not in accept else "json"
        )
        try:
            responses, response_mode = self.server.transport.execute(body, mode)
        except Exception:
            self._send(500, error(None, -32603, "Internal error"))
            return
        self._reply(responses, response_mode)


class _Server(ThreadingHTTPServer):
    """绑定传输实例和鉴权配置的 HTTP 服务"""

    daemon_threads = True

    def __init__(self, address, transport, token, host, port):
        """保存服务配置并创建监听

        address (host, port)
        transport HTTP 传输实例
        token 当前 Bearer token
        host 配置中的监听地址
        port 配置中的端口
        """
        self.transport = transport
        self.token = token
        self.host = host
        self.port = port
        super().__init__(address, _Handler)


class _ServerV6(_Server):
    """IPv6 监听版本, 仅在显式指定 ::1 时使用"""

    address_family = socket.AF_INET6


def create_server(workspace, blender, *, host=HTTP_HOST, port=HTTP_PORT, token_file=None):
    """创建并绑定本地 HTTP MCP 服务, 不阻塞运行

    workspace 作业工作区目录
    blender Blender 可执行文件路径
    host 监听地址, 首版只允许环回地址
    port 端口, 0 表示由系统分配
    token_file token 文件路径, 省略时取工作区默认文件
    返回 (server, url, token, transport)
    """
    if str(host).lower() not in LOOPBACK_HOSTS:
        raise ValueError("HTTP host must be a loopback address")
    if not 0 <= int(port) <= 65535:
        raise ValueError("HTTP port must be within 0..65535")
    workspace_path = Path(workspace).resolve()
    workspace_path.mkdir(parents=True, exist_ok=True)
    token_path = Path(token_file) if token_file is not None else workspace_path / ".http-token"
    token = (
        read_http_token(token_path)
        if token_file is not None and token_path.exists()
        else ensure_http_token(token_path)
    )
    store = Store(workspace_path)
    service = Service(store, blender)
    transport = _Transport(service)
    server_class = _ServerV6 if ":" in str(host) else _Server
    server = server_class((str(host), int(port)), transport, token, host, port)
    actual_port = server.server_address[1]
    url = http_url(host, actual_port)
    save(
        state_path(workspace_path),
        {
            "url": url,
            "host": str(host),
            "port": actual_port,
            "token_file": str(token_path),
            "pid": os.getpid(),
        },
    )
    return server, url, token, transport


def serve(workspace, blender, *, host=HTTP_HOST, port=HTTP_PORT, token_file=None):
    """运行本地 HTTP MCP 服务直到进程收到中断信号

    workspace 作业工作区目录
    blender Blender 可执行文件路径
    host 监听地址
    port 端口
    token_file token 文件路径
    返回 无
    """
    server, _url, _token, transport = create_server(
        workspace, blender, host=host, port=port, token_file=token_file
    )
    workspace_path = Path(workspace).resolve()
    state_file = state_path(workspace_path)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        transport.close()
        # 只删除本次进程写入的状态文件, 避免覆盖另一个正在运行的服务状态
        try:
            if state_file.is_file():
                state = decode(state_file.read_text(encoding="utf-8"))
                if state.get("pid") == os.getpid():
                    state_file.unlink()
        except (OSError, ValueError):
            pass
