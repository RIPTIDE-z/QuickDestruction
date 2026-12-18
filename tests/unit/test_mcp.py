"""MCP 作业与协议边界回归, 仅使用 pytest 的私有目录, 不访问用户资产"""

import logging
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from source.mcp_server.contracts import Fault, Tool
from source.mcp_server.mcp import NS, VERSION, dispatch
from source.mcp_server.runtime import checked_manifest, reconcile
from source.mcp_server.service import Service
from source.mcp_server.storage import Store, decode, digest, save

LOG = logging.getLogger(__name__)


def test_requests(tmp_path):
    """工具参数错误与协议错误必须让客户端能分辨"""
    LOG.info("核对版本、参数结构和未授权路径拒绝")
    service = Service(Store(tmp_path), Path(sys.executable))
    params = {"name": "qd_plan_fracture", "arguments": {"path": "unsafe"}}
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    assert dispatch(service, request)["error"]["code"] == -32602
    params["_meta"] = {NS + "protocolVersion": "unsupported", NS + "clientCapabilities": {}}
    assert dispatch(service, request)["error"]["code"] == -32022
    params["_meta"][NS + "protocolVersion"] = VERSION
    result = dispatch(service, request)["result"]
    assert result["isError"] and not result["structuredContent"]["ready"]
    assert decode(result["content"][0]["text"]) == result["structuredContent"]
    assert "register" not in service.tools and "qd_inputs" in service.tools
    assert service.call("qd_inputs", {}) == {"inputs": []}
    with pytest.raises(ValueError):
        decode('{"seed":1,"seed":2}')
    with pytest.raises(ValueError):
        decode('{"seed":NaN}')


def test_tool_io_error_feedback(tmp_path):
    """工具内部文件系统异常应转成稳定错误码而不是协议崩溃"""
    from source.mcp_server.mcp import NS, VERSION

    service = Service(Store(tmp_path), Path(sys.executable))

    def fail(_arguments):
        raise OSError("disk issue")

    service.install(Tool(fail, {"ok": "boolean"}, "qd_fail", "Fail", {}))
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "qd_fail",
            "arguments": {},
            "_meta": {NS + "protocolVersion": VERSION, NS + "clientCapabilities": {}},
        },
    }
    result = dispatch(service, request)["result"]
    assert result["isError"] and result["structuredContent"]["code"] == "LOCAL_IO_ERROR"


def test_input_listing_hides_removed_file(tmp_path):
    """登记文件被删除后, qd_inputs 不应继续发送失效引用"""
    LOG.info("登记临时 blend 后删除文件, 核对列表为空")
    path = tmp_path / "source.blend"
    path.write_bytes(b"blender")
    service = Service(Store(tmp_path / "jobs"), Path(sys.executable))
    entry = service.register(path)
    assert service.inputs({})["inputs"] == [
        {"input_ref": entry["input_ref"], "name": "source.blend"}
    ]
    path.unlink()
    assert service.inputs({})["inputs"] == []


def test_verify_profile_default(tmp_path):
    """qd_verify 的 check_profile 可省略, 文档声明的默认 full 应体现在 schema 中"""
    service = Service(Store(tmp_path), Path(sys.executable))
    verify = service.tools["qd_verify"]
    assert "check_profile" in verify.optional
    assert "check_profile" not in verify.definition()["inputSchema"]["required"]


def test_extension_tool(tmp_path):
    """注入新工具, 校验输入、结果和同名冲突, 无需修改 MCP 分派逻辑"""
    LOG.info("插件注入与返回值错误的拦截")
    service = Service(Store(tmp_path), Path(sys.executable))
    tool = Tool(
        lambda args: {"n": args["value"]},
        {"n": "integer"},
        "qd_count",
        "Count",
        {"value": {"type": "integer", "minimum": 0, "maximum": 2}},
    )
    service.install(tool)
    assert service.call("qd_count", {"value": 1}) == {"n": 1}
    assert all("outputSchema" in entry for entry in service.definitions())
    with pytest.raises(ValueError):
        service.install(tool)
    with pytest.raises(Fault):
        service.call("qd_count", {"value": True})
    service.install(Tool(lambda _: {"n": False}, {"n": "integer"}, "qd_bad", "Invalid", {}))
    with pytest.raises(Fault) as error:
        service.call("qd_bad", {})
    assert error.value.code == "INVALID_RESULT"


def test_unique_acceptance(tmp_path):
    """并发同键只能有一个执行者, 过期之后也仅返回原作业"""
    store = Store(tmp_path)
    intent = {"request_key": "demo", "plan_ref": store.put("plan", {}, 60)}
    LOG.info("并发提交相同请求")
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(store.accept, [intent] * 8))
    assert len({ref for ref, _ in results}) == 1
    assert sum(new for _, new in results) == 1
    ref = results[0][0]
    with pytest.raises(Fault, match="already bound"):
        store.accept({**intent, "plan_ref": "other"})
    with pytest.raises(Fault, match="original"):
        store.accept({**intent, "request_key": "other"})
    with store.transaction() as db:
        db.execute("UPDATE refs SET expires=0.1")
    assert store.accept(intent) == (ref, False)
    with pytest.raises(Fault, match="Inspect"):
        store.accept({**intent, "request_key": "different"})


def test_cancel_wins(tmp_path):
    """发布临界区前已收到取消, 必须丢弃成功状态且不出现发布目录"""
    store = Store(tmp_path)
    ref, _ = store.accept({"request_key": "demo", "plan_ref": store.put("plan", {}, 60)})
    store.phase(ref, "running")
    store.phase(ref, "cancel_requested")
    staged = tmp_path / ref / "staged"
    staged.mkdir()
    LOG.info("在取消后注入一次迟到的发布")
    store.finish(
        ref, {"job_state": "succeeded", "publication": "published", "artifact_ref": ref}, staged
    )
    result = decode(store.job(job_ref=ref)["result"])
    assert result == {"job_state": "cancelled", "publication": "none"}
    assert staged.exists() and not (tmp_path / ref / "published").exists()


def test_reconcile(tmp_path):
    """模拟目录已交付但响应丢失, 活进程不得被误判, 产物被改写须拒绝"""
    LOG.info("用真实的文件独占锁与摘要复现发布窗口")
    store = Store(tmp_path)
    ref, _ = store.accept({"request_key": "publish", "plan_ref": store.put("plan", {}, 60)})
    with store.transaction() as db:
        db.execute("UPDATE jobs SET updated=0")
    row = store.job(job_ref=ref)
    with store.ownership(ref) as active:
        assert active
        assert reconcile(store, row)["state"] == "accepted"
    folder = tmp_path / ref / "published"
    folder.mkdir()
    model = folder / "model.blend"
    model.write_bytes(b"valid")
    result = {
        "job_ref": ref,
        "verification": "passed",
        "publication": "published",
        "job_state": "succeeded",
    }
    save(folder / "manifest.json", {"result": result})
    save(
        folder.parent / "publish_intent.json",
        {"manifest": digest(folder / "manifest.json"), "hash": digest(model)},
    )
    assert reconcile(store, row)["state"] == "succeeded"
    model.write_bytes(b"modified")
    with pytest.raises(Fault, match="changed"):
        checked_manifest(store, ref)


def test_frames_subfolder_manifest(tmp_path):
    """逐帧图像发布在 frames 子目录时, 清单核对须接受这个布局并拒绝缺图"""
    store = Store(tmp_path)
    ref, _ = store.accept({"request_key": "frames", "plan_ref": store.put("plan", {}, 60)})
    folder = tmp_path / ref / "published"
    (folder / "frames").mkdir(parents=True)
    frame = folder / "frames" / "front_000000.png"
    frame.write_bytes(b"png")
    index = folder / "index.html"
    index.write_text("<html>viewer</html>", encoding="utf-8")
    result = {"job_ref": ref, "verification": "passed", "publication": "published"}
    save(folder / "manifest.json", {"result": result})
    save(
        folder.parent / "publish_intent.json",
        {
            "manifest": digest(folder / "manifest.json"),
            "files": {"frames/front_000000.png": digest(frame), "index.html": digest(index)},
        },
    )
    assert checked_manifest(store, ref)["result"] == result
    frame.unlink()
    with pytest.raises(Fault, match="changed"):
        checked_manifest(store, ref)


def test_no_supervisor(tmp_path):
    """受理后未启动成功的过期任务只能隔离, 不能永久占用整个工作区"""
    LOG.info("验证缺失监督进程且没有发布痕迹的恢复")
    store = Store(tmp_path)
    ref, _ = store.accept({"request_key": "aborted", "plan_ref": store.put("plan", {}, 60)})
    with store.transaction() as db:
        db.execute("UPDATE jobs SET updated=0")
    row = reconcile(store, store.job(job_ref=ref))
    assert row["state"] == "failed"
    assert decode(row["result"])["publication"] == "none"
    assert store.accept({"request_key": "next", "plan_ref": store.put("plan", {}, 60)})[1]
