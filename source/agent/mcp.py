"""MCP 2026-07-28 协议核心, 与具体传输隔离, 每条请求显式携带能力和版本"""

import sys
import threading
import time
import traceback
from collections import deque

from .contracts import Fault
from .storage import decode, encode

VERSION = "2026-07-28"
NS = "io.modelcontextprotocol/"
CACHE = {"ttlMs": 0, "cacheScope": "private"}


class RequestWindow:
    """滑动时间窗口内的请求数量限制, 供 stdio 和 HTTP 传输共用"""

    def __init__(self, limit=180, seconds=60.0):
        """设置窗口容量与时长

        limit 窗口内允许的最大请求数
        seconds 窗口时长, 秒
        """
        self.limit = limit
        self.seconds = seconds
        # 线程锁保护同一窗口被多个 HTTP 连接并发访问
        self._lock = threading.Lock()
        # 已受理请求的时间戳队列
        self._calls = deque()

    def allow(self):
        """尝试占用一个请求名额, 超限或刚超窗口时清理旧记录

        返回 允许为真
        """
        with self._lock:
            now = time.monotonic()
            while self._calls and now - self._calls[0] > self.seconds:
                self._calls.popleft()
            if len(self._calls) >= self.limit:
                return False
            self._calls.append(now)
            return True


def error(ref, code, message, **extra):
    """构造 JSON-RPC 错误响应

    ref 请求 id
    code JSON-RPC 错误码
    message 错误说明
    extra 附加错误数据
    返回 响应字典
    """
    return {"jsonrpc": "2.0", "id": ref, "error": {"code": code, "message": message, **extra}}


def _tool(service, params, ref):
    """把一次 tools/call 请求转给服务并包装为 MCP 工具结果

    service 工具服务
    params 请求参数, 含 name 与 arguments
    ref 请求 id
    返回 MCP 结果字典或错误响应
    """
    name = params.get("name")
    arguments = params.get("arguments", {})
    if not isinstance(name, str) or not isinstance(arguments, dict):
        return error(ref, -32602, "Invalid tool request")
    if name not in service.tools:
        return error(ref, -32602, "Unknown tool")
    failed = False
    try:
        data = service.call(name, arguments)
    except Fault as exc:
        failed = True
        data = exc.response()
        if name.startswith("qd_plan_"):
            data.update(ready=False, plan_ref=None, writes=[], expires_in_s=0)
    except OSError:
        # 文件系统或 worker 启动异常统一转为工具错误, 不向客户端泄露路径
        failed = True
        data = {"code": "LOCAL_IO_ERROR", "message": "Local operation failed"}
        if name.startswith("qd_plan_"):
            data.update(ready=False, plan_ref=None, writes=[], expires_in_s=0)
    image = data.pop("image", None)
    content = [{"type": "text", "text": encode(data)}]
    if image:
        content.append(image)
    return {
        "content": content,
        "structuredContent": data,
        "isError": failed,
    }


def dispatch(service, request):
    """处理一条已解码的 JSON-RPC 请求

    service 工具服务
    request 解码后的请求字典
    返回 响应字典; 通知请求返回 None
    """
    if (
        not isinstance(request, dict)
        or request.get("jsonrpc") != "2.0"
        or not isinstance(request.get("method"), str)
    ):
        return error(None, -32600, "Invalid request")
    if "id" not in request:
        return None
    ref = request["id"]
    if type(ref) not in (str, int):
        return error(None, -32600, "Invalid id")
    params = request.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    if (
        not isinstance(meta, dict)
        or not isinstance(meta.get(NS + "clientCapabilities"), dict)
        or not isinstance(meta.get(NS + "protocolVersion"), str)
    ):
        return error(ref, -32602, "Missing protocol metadata")
    version = meta[NS + "protocolVersion"]
    if version != VERSION:
        return error(
            ref,
            -32022,
            "Unsupported protocol version",
            data={"supported": [VERSION], "requested": version},
        )
    match request["method"]:
        case "server/discover":
            body = {**CACHE, "supportedVersions": [VERSION], "capabilities": {"tools": {}}}
        case "tools/list":
            body = {**CACHE, "tools": service.definitions()}
        case "tools/call":
            body = _tool(service, params, ref)
            if "error" in body:
                return body
        case _:
            return error(ref, -32601, "Unknown method")
    return {
        "jsonrpc": "2.0",
        "id": ref,
        "result": {
            "resultType": "complete",
            "_meta": {NS + "serverInfo": {"name": "quick_destruction", "version": "1.0.0"}},
            **body,
        },
    }


def handle_message(service, raw, *, window=None):
    """校验一条原始 JSON 消息并交给协议分发, 不依赖具体传输

    service 工具服务
    raw 原始请求字节
    window 可选的请求窗口; 提供时只在有请求 id 的消息上计数
    返回 响应字典; 通知请求返回 None
    """
    ref = None
    try:
        try:
            request = decode(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return error(None, -32700, "Parse error")
        ref = request.get("id") if isinstance(request, dict) else None
        if window is not None and ref is not None and not window.allow():
            return error(ref, -32000, "Too many requests")
        return dispatch(service, request)
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return error(ref, -32603, "Internal error")
