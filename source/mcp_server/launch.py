"""从已安装扩展目录启动扩展内置的 MCP 传输入口"""

import runpy
import sys
from pathlib import Path


def main():
    """把包根目录的父目录加入 sys.path 后, 以模块方式运行 MCP 入口

    返回 无
    """
    # launch.py 位于 <包根>/mcp_server/launch.py, 不能假定包名为 source
    root = Path(__file__).resolve().parent.parent
    parent = root.parent
    if str(parent) not in sys.path:
        sys.path.insert(0, str(parent))
    runpy.run_module(f"{root.name}.mcp_server.entry", run_name="__main__")


if __name__ == "__main__":
    main()
