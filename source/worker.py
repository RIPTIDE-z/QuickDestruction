"""受信后台入口: MCP 服务指定作业目录, 只接受固定命令, 禁止反射调用"""

import importlib.util
import json
import sys
import traceback
from pathlib import Path


def load_extension():
    """从入口所在的已部署扩展加载, 无需在用户偏好里启用开发副本"""
    entry = Path(__file__).with_name("__init__.py")
    spec = importlib.util.spec_from_file_location("quick_destruction", entry)
    package = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = package
    spec.loader.exec_module(package)
    package.register()
    return package


def main():
    """独立后台入口: 加载已部署扩展, 执行固定作业请求并写回结果文件"""
    folder = Path(sys.argv[sys.argv.index("--") + 1])
    request = json.loads((folder / "request.json").read_text(encoding="utf-8"))
    package = load_extension()
    try:
        from quick_destruction.blender.jobs import RequestError, run
        from quick_destruction.common.errors import DomainError

        try:
            result = run(request, folder)
        except RequestError as error:
            result = {"error": {"code": error.code, "message": str(error)}}
        except DomainError as error:
            traceback.print_exc()
            result = {
                "error": {
                    "code": getattr(error, "code", type(error).__name__),
                    "message": error.message.format(**error.values),
                    "field": getattr(error, "field", None),
                }
            }
    finally:
        package.unregister()
    # 仅当卸载也成功时生成结果, MCP 服务还要同时检查退出码
    (folder / "result.json").write_text(json.dumps(result, allow_nan=False), encoding="utf-8")


if __name__ == "__main__":
    main()
