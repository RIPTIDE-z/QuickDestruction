"""独立 stdio 宿主启动器 - 从已安装扩展目录或发行包内启动 source.agent 的 __main__"""

import runpy
import sys
from pathlib import Path


def main():
    """把包根目录的父目录加入 sys.path 后, 以模块方式运行 agent 入口

    返回 无
    """
    # launch.py 位于 <包根>/agent/launch.py; 包根在开发仓库是 source, 在扩展中是扩展目录
    root = Path(__file__).resolve().parent.parent
    parent = root.parent
    if str(parent) not in sys.path:
        sys.path.insert(0, str(parent))
    runpy.run_module(f"{root.name}.agent", run_name="__main__")


if __name__ == "__main__":
    main()
