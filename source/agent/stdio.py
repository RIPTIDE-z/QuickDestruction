"""stdio 传输 - 逐行读取 JSON-RPC 请求, stdout 只输出协议消息"""

import sys

from .mcp import RequestWindow, encode, handle_message


def serve(service):
    """按行读取标准输入并把响应写回标准输出, 保护本地进程的请求窗口

    service 工具服务
    返回 无
    """
    window = RequestWindow()
    for line in sys.stdin.buffer:
        response = handle_message(service, line, window=window)
        if response is not None:
            sys.stdout.buffer.write((encode(response) + "\n").encode("utf-8"))
            sys.stdout.buffer.flush()
