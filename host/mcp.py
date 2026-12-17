"""MCP 2026-07-28 本地 stdio 适配, 每条请求显式携带能力和版本"""

import sys
import time
import traceback
from collections import deque

from .contracts import Fault
from .storage import decode, encode

VERSION = "2026-07-28"
NS = "io.modelcontextprotocol/"
CACHE = {"ttlMs": 0, "cacheScope": "private"}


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


def serve(service):
    """有限请求窗口保护本地进程, stdout 仅输出协议消息"""
    calls = deque()
    for line in sys.stdin.buffer:
        ref = None
        try:
            try:
                request = decode(line.decode("utf-8"))
            except (ValueError, RecursionError):
                response = error(None, -32700, "Parse error")
            else:
                ref = request.get("id") if isinstance(request, dict) else None
                now = time.monotonic()
                while calls and now - calls[0] > 60:
                    calls.popleft()
                if len(calls) >= 180 and ref is not None:
                    response = error(ref, -32000, "Too many requests")
                else:
                    if ref is not None:
                        calls.append(now)
                    response = dispatch(service, request)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            response = error(ref, -32603, "Internal error")
        if response is not None:
            sys.stdout.buffer.write((encode(response) + "\n").encode("utf-8"))
            sys.stdout.buffer.flush()
