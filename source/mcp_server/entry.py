"""扩展内置 MCP 服务的 stdio 与 HTTP 传输入口"""

import argparse

from .service import Service
from .stdio import serve
from .storage import Store


def main():
    """解析工作区与 Blender 路径, 运行 MCP 传输直至客户端关闭

    成功启动后持续服务, 参数错误或监听失败抛 ValueError 或 OSError; 不提供通用工具 CLI
    """
    parser = argparse.ArgumentParser(description="QuickDestruction MCP server")
    parser.add_argument("--workspace", required=True, help="仅当前用户可访问的作业目录")
    parser.add_argument("--blender", required=True, help="运行后台作业的 Blender 可执行文件")
    parser.add_argument("command", choices=("serve", "http"), default="serve", nargs="?")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--token-file")
    args = parser.parse_args()
    if args.command == "http":
        from .http_transport import serve as serve_http

        serve_http(
            args.workspace,
            args.blender,
            host=args.host,
            port=args.port,
            token_file=args.token_file,
        )
        return
    serve(Service(Store(args.workspace), args.blender))


if __name__ == "__main__":
    main()
