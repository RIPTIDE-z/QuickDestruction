"""本地命令行入口, 只在 register 命令中接受受信用户指定的输入路径"""

import argparse
import sys

from .contracts import Fault
from .mcp import serve
from .service import Service
from .storage import Store, decode, encode


def main():
    """解析命令行, 按子命令调用服务并把结果写为标准输出或错误输出

    返回 无; 成功时退出码为 0, 参数或业务错误写入标准错误并返回 1
    """
    parser = argparse.ArgumentParser(description="QuickDestruction 本地作业宿主")
    parser.add_argument("--workspace", required=True, help="仅当前用户可访问的作业目录")
    parser.add_argument("--blender", required=True, help="Blender 5.2 可执行文件")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("register").add_argument("file")
    commands.add_parser("serve")
    commands.add_parser("list")
    call = commands.add_parser("call")
    call.add_argument("name")
    call.add_argument("arguments", nargs="?", help="JSON 参数, 省略时从标准输入读取")
    args = parser.parse_args()
    service = Service(Store(args.workspace), args.blender)
    if args.command == "serve":
        serve(service)
        return
    try:
        if args.command == "register":
            result = service.register(args.file)
        elif args.command == "list":
            result = service.definitions()
        else:
            result = service.call(
                args.name, decode(args.arguments or sys.stdin.buffer.read().decode("utf-8"))
            )
        sys.stdout.buffer.write((encode(result) + "\n").encode("utf-8"))
    except (Fault, OSError, ValueError) as exc:
        detail = exc.response() if isinstance(exc, Fault) else {"message": str(exc)}
        print(encode(detail), file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
