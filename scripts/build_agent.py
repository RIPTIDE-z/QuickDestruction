"""将已由 Blender 构建的扩展与独立宿主打成可解压运行的目录, 防止混入开发缓存"""

import hashlib
import json
import sys
import tomllib
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]


def build(package):
    """逐项拷贝扩展压缩包内的正式文件, 确保 GUI 与后台使用相同实现"""
    with ZipFile(package) as extension:
        manifest = tomllib.loads(extension.read("blender_manifest.toml").decode("utf-8"))
        if manifest["id"] != "quick_destruction" or "worker.py" not in extension.namelist():
            raise ValueError("Expected QuickDestruction extension with worker")
        target = ROOT / f"quick_destruction-agent-{manifest['version']}.zip"
        files = {
            f"source/{name}": extension.read(name)
            for name in extension.namelist()
            if not name.endswith("/")
        }
    for path in sorted((ROOT / "host").rglob("*.py")):
        files[path.relative_to(ROOT).as_posix()] = path.read_bytes()
    files["host/viewer.html"] = (ROOT / "host" / "viewer.html").read_bytes()
    files["README.md"] = (ROOT / "doc" / "使用说明" / "Agent工作流.md").read_bytes()
    files["LICENSE.md"] = (ROOT / "LICENSE.md").read_bytes()
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    with ZipFile(target, "w", compression=ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
        archive.writestr("checksums.json", json.dumps(hashes, sort_keys=True))
    with ZipFile(target) as check:
        if check.testzip() or any(
            hashlib.sha256(check.read(name)).hexdigest() != sha for name, sha in hashes.items()
        ):
            raise ValueError("Agent package verification failed")
    print(f"AGENT PACKAGE SUCCEEDED {target}")


if __name__ == "__main__":
    build(Path(sys.argv[1]))
