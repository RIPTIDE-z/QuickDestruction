"""本地 Agent 配置 - 生成可一键粘贴的 MCP 客户端配置与启动命令"""

import json
import secrets
from pathlib import Path

# MCP 客户端配置里服务器名称, 小写短横线便于各种客户端识别
SERVER_NAME = "quick-destruction"
# HTTP 服务默认监听地址与端口: 只绑定本机环回地址, 避免无意暴露到网络
HTTP_HOST = "127.0.0.1"
HTTP_PORT = 8765
# HTTP MCP 端点路径
HTTP_PATH = "/mcp"
# 工作区内默认 token 与状态文件名
TOKEN_NAME = ".http-token"
STATE_NAME = ".http-state.json"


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


def _http_arguments(launch, workspace, blender, host, port, token_file=None):
    """拼装 HTTP 常驻服务的启动参数

    launch 启动器脚本的绝对路径
    workspace 作业工作区目录
    blender Blender 可执行文件路径
    host 监听地址, 只允许环回地址
    port 监听端口, 0 表示由系统分配
    token_file 可选的 token 文件路径
    返回 脚本路径与参数列表
    """
    arguments = [
        str(launch),
        "--workspace",
        str(workspace),
        "--blender",
        str(blender),
        "http",
        "--host",
        str(host),
        "--port",
        str(port),
    ]
    if token_file is not None:
        arguments.extend(["--token-file", str(token_file)])
    return arguments


def mcp_config(python, launch, workspace, blender, *, name=SERVER_NAME):
    """生成标准 mcpServers 结构的 stdio 配置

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


def http_url(host=HTTP_HOST, port=HTTP_PORT, path=HTTP_PATH):
    """生成 HTTP MCP 端点 URL, IPv6 地址加方括号

    host 监听地址
    port 端口号
    path 端点路径
    返回 URL 字符串
    """
    shown = f"[{host}]" if ":" in str(host) and not str(host).startswith("[") else str(host)
    return f"http://{shown}:{port}{path}"


def http_mcp_config(url, token, *, name=SERVER_NAME):
    """生成通用 HTTP MCP 客户端配置, 含本地 Bearer 鉴权头

    url HTTP MCP 端点 URL
    token 本地访问令牌
    name 配置中的服务器名称
    返回 格式化后的 JSON 字符串
    """
    config = {
        "mcpServers": {
            name: {
                "type": "http",
                "url": str(url),
                "headers": {"Authorization": f"Bearer {token}"},
            }
        }
    }
    return json.dumps(config, ensure_ascii=False, indent=2)


def start_command(python, launch, workspace, blender):
    """生成在 PowerShell 中可直接粘贴运行的 stdio 启动命令

    python Python 解释器路径
    launch 启动器脚本路径
    workspace 作业工作区目录
    blender Blender 可执行文件路径
    返回 PowerShell 命令行字符串
    """
    parts = [str(python), *_arguments(launch, workspace, blender)]
    return "& " + " ".join(_ps_quote(part) for part in parts)


def http_start_command(
    python,
    launch,
    workspace,
    blender,
    *,
    host=HTTP_HOST,
    port=HTTP_PORT,
    token_file=None,
):
    """生成启动 HTTP 常驻服务的 PowerShell 命令

    python Python 解释器路径
    launch 启动器脚本路径
    workspace 作业工作区目录
    blender Blender 可执行文件路径
    host 监听地址
    port 监听端口
    token_file 可选的 token 文件路径
    返回 PowerShell 命令行字符串
    """
    parts = [str(python), *_http_arguments(launch, workspace, blender, host, port, token_file)]
    return "& " + " ".join(_ps_quote(part) for part in parts)


def token_path(workspace):
    """工作区默认 HTTP token 文件路径

    workspace 作业工作区目录
    返回 Path
    """
    return Path(workspace) / TOKEN_NAME


def state_path(workspace):
    """工作区默认 HTTP 服务状态文件路径

    workspace 作业工作区目录
    返回 Path
    """
    return Path(workspace) / STATE_NAME


def ensure_http_token(path):
    """读取已有 token 文件, 不存在时生成高熵 token 并以私有权限保存

    path token 文件路径
    返回 token 字符串
    """
    path = Path(path)
    try:
        token = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        path.parent.mkdir(parents=True, exist_ok=True)
        token = secrets.token_urlsafe(32)
        try:
            with path.open("x", encoding="utf-8") as stream:
                stream.write(token + "\n")
        except FileExistsError:
            token = path.read_text(encoding="utf-8").strip()
        try:
            path.chmod(0o600)
        except OSError:
            pass
    if len(token) < 32:
        raise ValueError("HTTP token is too short")
    return token


def read_http_token(path):
    """读取已有 token, 不存在或过短时抛出 FileNotFoundError 或 ValueError

    path token 文件路径
    返回 token 字符串
    """
    token = Path(path).read_text(encoding="utf-8").strip()
    if len(token) < 32:
        raise ValueError("HTTP token is too short")
    return token


def _ps_quote(value):
    """按 PowerShell 单引号规则转义一个字符串

    value 原始文本
    返回 带单引号的 PowerShell 字符串
    """
    return "'" + str(value).replace("'", "''") + "'"


def package_root_for(module_file):
    """由工具模块文件位置反推扩展包根目录

    module_file 位于 <包根>/tools/<Tool>/interaction.py 的文件位置
    返回 包根目录 Path
    """
    return Path(module_file).resolve().parents[2]
