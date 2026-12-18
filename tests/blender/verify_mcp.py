"""扩展内置 MCP 的真实 stdio 客户端与 Blender 组合验收, 不使用开发机设置或选区

普通 Python 执行本文件并传入 Blender 路径, Blender 本身只负责构造输入夹具
"""

import json
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from source.mcp_server.service import register_file  # noqa: E402


def fixture():
    """给两个独立物体设置不同位置, 故意让非目标处于活动状态"""
    import bpy

    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=2, location=(0, 0, 3))
    bpy.context.object.name = "Wall"
    bpy.ops.mesh.primitive_cube_add(location=(5, 0, 0))
    bpy.context.object.name = "Pole"
    bpy.ops.wm.save_as_mainfile(filepath=sys.argv[-1])


class Client:
    def __init__(self, command):
        self.command = command
        self.count = 0

    def __enter__(self):
        self.server = subprocess.Popen(
            [*self.command, "serve"], stdin=subprocess.PIPE, stdout=subprocess.PIPE
        )
        return self

    def __exit__(self, *_exc):
        self.server.stdin.close()
        self.server.wait(timeout=20)
        self.server.stdout.close()

    def rpc(self, method, **params):
        self.count += 1
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        request = {"id": self.count, "jsonrpc": "2.0", "method": method, "params": params}
        self.server.stdin.write(json.dumps(request).encode() + b"\n")
        self.server.stdin.flush()
        answer = json.loads(self.server.stdout.readline())
        assert answer["id"] == self.count and answer["result"]["resultType"] == "complete", answer
        return answer["result"]

    def call(self, name, **args):
        data = self.rpc("tools/call", name=name, arguments=args)
        result = data["structuredContent"]
        assert json.loads(data["content"][0]["text"]) == result
        assert not data["isError"], result
        return result

    def wait(self, ref):
        start = time.monotonic()
        while time.monotonic() - start < 180:
            state = self.call("qd_job", job_ref=ref)
            if state["job_state"] not in {"accepted", "running", "verifying", "cancel_requested"}:
                return state
            time.sleep(1)
        raise AssertionError("Job did not terminate")


class HttpClient:
    """通过本地 HTTP MCP 传输调用同一套工具, 用于验证 stdio/HTTP 等价和共享工作区"""

    def __init__(self, command, workspace, blender):
        """启动独立 HTTP 服务进程并等待状态文件出现

        command Python 与 MCP launch.py 路径序列
        workspace 工作区目录
        blender Blender 可执行文件路径
        """
        self.process = subprocess.Popen(
            [
                *command,
                "--workspace",
                str(workspace),
                "--blender",
                str(blender),
                "http",
                "--host",
                "127.0.0.1",
                "--port",
                "0",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        state_file = workspace / ".http-state.json"
        start = time.monotonic()
        while not state_file.is_file() and time.monotonic() - start < 20:
            time.sleep(0.1)
        if not state_file.is_file():
            raise AssertionError("HTTP service did not start")
        self.state = json.loads(state_file.read_text(encoding="utf-8"))
        self.url = self.state["url"]
        self.token = (workspace / ".http-token").read_text(encoding="utf-8").strip()
        self.count = 0

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.process.terminate()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()

    def rpc(self, method, **params):
        """发送一条带协议元数据的 JSON-RPC 请求"""
        self.count += 1
        params["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        body = json.dumps(
            {"id": self.count, "jsonrpc": "2.0", "method": method, "params": params}
        ).encode()
        request = urllib.request.Request(
            self.url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=60) as response:
            answer = json.loads(response.read())
        assert answer["id"] == self.count and answer["result"]["resultType"] == "complete", answer
        return answer["result"]

    def call(self, name, **args):
        """经 HTTP 调用工具并取得结构化结果"""
        data = self.rpc("tools/call", name=name, arguments=args)
        result = data["structuredContent"]
        assert json.loads(data["content"][0]["text"]) == result
        assert not data["isError"], result
        return result


def verify(blender, workspace):
    path = workspace / "scene.blend"
    subprocess.run(
        [
            blender,
            "-b",
            "--factory-startup",
            "--python-exit-code",
            "1",
            "--python",
            __file__,
            "--",
            "fixture",
            str(path),
        ],
        check=True,
    )
    original = path.read_bytes()
    command = [
        sys.executable,
        str(ROOT / "source" / "mcp_server" / "launch.py"),
        "--workspace",
        str(workspace),
        "--blender",
        blender,
    ]
    entry = register_file(workspace, path, blender)
    with Client(command) as client:
        print("检查工具目录与明确目标")
        assert "tools" in client.rpc("server/discover")["capabilities"]
        assert "qd_run" in {t["name"] for t in client.rpc("tools/list")["tools"]}
        registered = client.call("qd_inputs")["inputs"]
        assert registered == [{"input_ref": entry["input_ref"], "name": path.name}], registered
        assert str(path) not in json.dumps(registered)
        inspected = client.call("qd_inspect", **entry)
        target = next(s for s in inspected["sources"] if s["label"] == "Wall")
        args = {
            "snapshot_ref": inspected["snapshot_ref"],
            "source_ref": target["source_ref"],
            "seed": 42,
            "seed_limit": 12,
        }
        plan = client.call(
            "qd_plan_build",
            **args,
            target="rig",
            end_frame=8,
            method="CUT",
            material="WOOD",
            activation="FREE",
            anchor_bottom=False,
            rig_mode="SHARDS",
        )
        intent = {"plan_ref": plan["plan_ref"], "request_key": "build"}
        job = client.call("qd_run", **intent)
    print("断开后重连, 核对重复提交、独立重开和证据")
    with Client(command) as client:
        ref = job["job_ref"]
        assert client.call("qd_run", **intent)["job_ref"] == ref
        final = client.wait(ref)
        assert final["job_state"] == "succeeded", final
        assert final["verification"] == "passed" and final["publication"] == "published"
        assert not final["state_delta"]["changed_inputs"]
        assert (workspace / ref / "published" / "model.blend").is_file()
        assert {row["metric"] for row in final["observations"]} >= {"skin_ok", "motion_matches"}
        evidence = client.call("qd_job", job_ref=ref, evidence_ref=final["evidence_ref"])
        assert evidence["total"] > 0
        fragment = next(
            row["detail"]["fragment_ref"] for row in evidence["items"] if row["probe"] == "geometry"
        )
        print("从实测证据定位碎块, 先固定再中分, 核对固定状态传递到子碎块")
        pin = client.call("qd_plan_edit", artifact_ref=ref, operation="pin", fragments=[fragment])
        pinjob = client.call("qd_run", plan_ref=pin["plan_ref"], request_key="pin")
        pinned = client.wait(pinjob["job_ref"])
        assert pinned["job_state"] == "succeeded", pinned
        pinrows = client.call(
            "qd_job", job_ref=pinned["job_ref"], evidence_ref=pinned["evidence_ref"]
        )
        fragment = next(
            row["detail"]["fragment_ref"]
            for row in pinrows["items"]
            if row["probe"] == "geometry" and row["detail"]["pinned"]
        )
        edit = client.call(
            "qd_plan_edit",
            artifact_ref=pinned["artifact_ref"],
            operation="split",
            fragments=[fragment],
        )
        task = client.call("qd_run", plan_ref=edit["plan_ref"], request_key="split")
        edited = client.wait(task["job_ref"])
        assert (
            edited["job_state"] == "succeeded"
            and edited["state_delta"]["fragments"] > final["state_delta"]["fragments"]
        ), edited
        after = client.call(
            "qd_job", job_ref=edited["job_ref"], evidence_ref=edited["evidence_ref"]
        )
        assert (
            sum(row["detail"]["pinned"] for row in after["items"] if row["probe"] == "geometry")
            == 2
        )
        stale = client.rpc(
            "tools/call",
            name="qd_plan_edit",
            arguments={
                "artifact_ref": edited["artifact_ref"],
                "operation": "pin",
                "fragments": [fragment],
            },
        )
        assert stale["isError"] and stale["structuredContent"]["code"] == "INVALID_FRAGMENT"
        print("核对 MCP 实际传递 PNG 图像, 不能只返回本地路径")
        view = client.rpc(
            "tools/call", name="qd_view", arguments={"artifact_ref": ref, "view": "iso", "frame": 0}
        )
        assert view["structuredContent"].get("color_bins", 0) >= 4, view["structuredContent"]
        assert not view["isError"] and view["content"][1]["data"].startswith("iVBOR"), view[
            "structuredContent"
        ]
        print("检查同口径差异与独立 FBX 发布、回读")
        assert client.call("qd_compare", left=ref, right=ref)["right_minus_left"]["triangles"] == 0
        export = client.call("qd_plan_export", artifact_ref=ref, engine="GENERIC", final_pose=True)
        exported = client.call("qd_run", plan_ref=export["plan_ref"], request_key="fbx")
        files = client.wait(exported["job_ref"])
        assert files["verification"] == "passed" and len(files["files"]) == 2, files
        print("改变材料后应保留碎块和资产身份, 分配新的作品版本")
        update = client.call("qd_plan_update", artifact_ref=ref, material="GLASS")
        assert update["execute"] == ["physics", "simulation", "rig"], update
        changed = client.call("qd_run", plan_ref=update["plan_ref"], request_key="changed")
        derived = client.wait(changed["job_ref"])
        assert derived["job_state"] == "succeeded", derived
        assert (
            derived["asset_refs"] == final["asset_refs"]
            and derived["revision_ref"] != final["revision_ref"]
        )
        assert derived["parent_revision"] == final["revision_ref"]
        print("独立复核成果并验证取消不会发布")
        check = client.call(
            "qd_verify", artifact_ref=ref, request_key="review", check_profile="full"
        )
        assert client.wait(check["job_ref"])["verification"] == "passed"
        plan = client.call("qd_plan_fracture", **args)
        job = client.call("qd_run", plan_ref=plan["plan_ref"], request_key="cancel")
        client.call("qd_cancel", job_ref=job["job_ref"])
        assert client.wait(job["job_ref"])["job_state"] == "cancelled"
        assert not (workspace / job["job_ref"] / "published").exists()
        print("试验先按硬条件过滤, 选中后才允许发布")
        experiment = client.call(
            "qd_plan_experiment",
            source_ref=args["source_ref"],
            snapshot_ref=args["snapshot_ref"],
            seed=42,
            limits=[4, 12],
            minimum=8,
            maximum=24,
        )
        trials = client.call("qd_run", plan_ref=experiment["plan_ref"], request_key="experiment")
        batch = client.wait(trials["job_ref"])
        assert (
            batch["publication"] == "staged"
            and not (workspace / batch["job_ref"] / "published").exists()
        ), batch
        assert (
            not batch["trials"][0]["eligible"]
            and batch["trials"][1]["candidate_ref"] == batch["recommended"]
        )
        selected = client.call(
            "qd_plan_select", job_ref=batch["job_ref"], candidate_ref=batch["recommended"]
        )
        delivery = client.call("qd_run", plan_ref=selected["plan_ref"], request_key="select")
        assert client.wait(delivery["job_ref"])["publication"] == "published"
        print("显式指定第二个源和驱动, 验证两个不同资产在同一会话烘焙与回放")
        other = next(s for s in inspected["sources"] if s["label"] == "Pole")
        together = client.call(
            "qd_plan_build",
            **args,
            target="simulation",
            method="CUT",
            end_frame=8,
            material="WOOD",
            activation="FROZEN",
            anchor_bottom=False,
            rig_mode="SHARDS",
            additional_sources=[other["source_ref"]],
            driver={
                "role": "EXPLOSION",
                "frame": 1,
                "location": [0, 0, 3],
                "speed": 3,
                "radius": 4,
            },
        )
        paired = client.call("qd_run", plan_ref=together["plan_ref"], request_key="pair")
        grouped = client.wait(paired["job_ref"])
        preview = client.call("qd_preview_motion", artifact_ref=grouped["artifact_ref"])
        assert not preview["baked"] and len(preview["prediction"]) == 2
        assert grouped["verification"] == "passed" and len(grouped["asset_refs"]) == 2, grouped
    print("HTTP 常驻服务与 stdio 共用工作区, 验证发现、工具调用和会话鉴权")
    with HttpClient(
        [sys.executable, str(ROOT / "source" / "mcp_server" / "launch.py")], workspace, blender
    ) as http:
        assert "tools" in http.rpc("server/discover")["capabilities"]
        assert "qd_run" in {tool["name"] for tool in http.rpc("tools/list")["tools"]}
        inspect_http = http.call("qd_inspect", input_ref=entry["input_ref"])
        assert inspect_http["snapshot_ref"]
        # 错误 token 必须被拒绝
        bad = urllib.request.Request(
            http.url,
            data=b"{}",
            headers={"Authorization": "Bearer wrong", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(bad, timeout=5)
            rejected = False
        except urllib.error.HTTPError as error:
            rejected = error.code == 401
        assert rejected
    assert path.read_bytes() == original
    print("ALL PASS")


if __name__ == "__main__":
    if "fixture" in sys.argv:
        fixture()
    else:
        with tempfile.TemporaryDirectory(dir=ROOT / "tmp" / "output_tmp") as directory:
            verify(sys.argv[1], Path(directory))
