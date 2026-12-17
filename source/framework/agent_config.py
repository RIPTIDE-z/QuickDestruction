"""本地 Agent 配置 - 生成可一键粘贴的 MCP 客户端配置与启动命令"""

import json
from pathlib import Path

# MCP 客户端配置里服务器名称, 小写短横线便于各种客户端识别
SERVER_NAME = "quick-destruction"


def _arguments(launch, workspace, blender):
    """拼装启动器的固定参数序列

    launch 启动器脚本的绝对路径
    workspace 作业工作区目录
    blender Blender 可执行文件路径
    返回 脚本路径与参数列表
    """
    return [
        str(launch),
        "--workspace",
        str(workspace),
        "--blender",
        str(blender),
        "serve",
    ]


def mcp_config(python, launch, workspace, blender, *, name=SERVER_NAME):
    """生成标准 mcpServers 结构的 JSON 配置

    python 用于启动宿主的 Python 解释器路径
    launch 启动器脚本路径
    workspace 作业工作区目录
    blender Blender 可执行文件路径
    name 配置中的服务器名称
    返回 格式化后的 JSON 字符串
    """
    config = {
        "mcpServers": {
            name: {
                "command": str(python),
                "args": _arguments(launch, workspace, blender),
            }
        }
    }
    return json.dumps(config, ensure_ascii=False, indent=2)


def _ps_quote(value):
    """按 PowerShell 单引号规则转义一个字符串

    value 原始文本
    返回 带单引号的 PowerShell 字符串
    """
    return "'" + str(value).replace("'", "''") + "'"


def start_command(python, launch, workspace, blender):
    """生成在 PowerShell 中可直接粘贴运行的启动命令

    python Python 解释器路径
    launch 启动器脚本路径
    workspace 作业工作区目录
    blender Blender 可执行文件路径
    返回 PowerShell 命令行字符串
    """
    parts = [str(python), *_arguments(launch, workspace, blender)]
    return "& " + " ".join(_ps_quote(part) for part in parts)


def package_root_for(module_file):
    """由工具模块文件位置反推扩展包根目录

    module_file 位于 <包根>/tools/<Tool>/interaction.py 的文件位置
    返回 包根目录 Path
    """
    return Path(module_file).resolve().parents[2]
