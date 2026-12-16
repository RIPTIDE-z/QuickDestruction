"""后台作业与场景之间的适配: 所有 bpy 读写在 Blender 主线程完成"""

import hashlib
import json
from pathlib import Path

import bpy

from ..common import asset, busy, shards
from ..domain.intent import recipes
from ..framework import pipeline
from ..tools.Drivers.api import add_driver
from ..tools.MeshFracture.api import source_issues
from . import delivery, editing, preview
from .observations import Scope, object_state


class RequestError(Exception):
    """工作进程只报告机器错误码, 不将协议码当作 GUI 翻译键"""

    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def _build_identity():
    """将 Blender 构建与实际部署的扩展代码绑定到计划, 不依赖开发仓库或 Git"""
    package = Path(__file__).resolve().parents[1]
    signature = hashlib.sha256(bpy.app.build_hash)
    for path in (package / "blender_manifest.toml", *sorted(package.rglob("*.py"))):
        signature.update(path.relative_to(package).as_posix().encode())
        signature.update(hashlib.sha256(path.read_bytes()).digest())
    return signature.hexdigest()


def _check_build(plan):
    if plan.get("build_id") != _build_identity():
        raise RequestError(
            "BUILD_CHANGED", "Blender or extension changed. Rebuild from the original input"
        )


def _ref(snapshot, name):
    """名称仅在同一输入快照内使用, 另一个文件的同名网格不能复用引用"""
    return hashlib.sha256(f"{snapshot}:{name}".encode()).hexdigest()


def _blockers(obj):
    flags = []
    if obj.library or not obj.is_editable or obj.data.users != 1:
        flags.append("SHARED_OR_LINKED")
    if obj.animation_data or obj.data.animation_data or obj.modifiers or obj.data.shape_keys:
        flags.append("EVALUATED_INPUT")
    if obj.parent or obj.constraints or obj.rigid_body or obj.hide_get() or obj.hide_viewport:
        flags.append("DEPENDENT_OR_HIDDEN")
    if shards.asset_of(obj) or asset.roots_of_source(obj):
        flags.append("ALREADY_FRACTURED")
    if not obj.data.polygons:
        flags.append("EMPTY_MESH")
    return flags


def inspect_scene(context, snapshot):
    """只生成轻量摘要, 开销较大的几何检查延迟到已选中目标的预检"""
    scene = context.scene
    sources = []
    for obj in sorted(context.view_layer.objects, key=lambda obj: obj.name):
        if obj.type != "MESH" or shards.asset_of(obj):
            continue
        blockers = _blockers(obj)
        sources.append(
            {
                "source_ref": _ref(snapshot, obj.name),
                "label": obj.name,
                "kind": obj.type,
                "eligible": not blockers,
                "blockers": blockers,
                "vertices": len(obj.data.vertices),
            }
        )
    assets = []
    for uid, roots in asset.roots_by_id().items():
        if len(roots) != 1:
            raise RequestError("AMBIGUOUS_ASSET", uid)
        root = roots[0]
        asset.validate([root])
        stages = {
            s.stage_id: s.status(root, scene)._asdict()
            for s in pipeline.ordered_stages()
            if s.auto_update
        }
        assets.append(
            {
                "asset_ref": uid,
                "bake": _bake_span(root),
                "label": root.name,
                "stages": stages,
                "fragments": len(asset.shards_of(root)),
            }
        )
    return {
        "scene": scene.name,
        "view_layer": context.view_layer.name,
        "sources": sources,
        "assets": assets,
        "blender": bpy.app.version_string,
        "frame": scene.frame_current,
    }


def _bake_span(root):
    record = asset.sim_record(root)
    return [record["frame_start"], record["frame_end"]] if record else None


def _source(context, args):
    matches = [
        o
        for o in context.view_layer.objects
        if o.type == "MESH" and _ref(args["snapshot_ref"], o.name) == args["source_ref"]
    ]
    if len(matches) != 1:
        raise RequestError("SNAPSHOT_STALE", "Inspect the input again")
    obj = matches[0]
    blockers = _blockers(obj)
    if blockers:
        raise RequestError("UNSUPPORTED_INPUT", ", ".join(blockers))
    return obj


def _sources(context, args):
    """共同计算在预检前展开完整的目标集合, 不读取选区或选取同名对象"""
    parent = args.get("parent")
    if parent:
        roots = [_root(ref) for ref in parent["asset_refs"]]
        objects = [obj for root in roots for obj in asset.source_objects_of(root)]
        if sorted(obj.name for obj in objects) != parent["plan"]["sources"]:
            raise RequestError("SOURCE_MISMATCH", "Missing source")
    else:
        roots = []
        refs = [args["source_ref"], *args.get("additional_sources", ())]
        if len(refs) != len(set(refs)):
            raise RequestError("AMBIGUOUS_SOURCE", "Duplicate source reference")
        objects = [_source(context, {**args, "source_ref": ref}) for ref in refs]
    method = args.get("method", "CUT")
    if method == "CUT" and (issues := source_issues(context, objects)):
        raise RequestError(
            "INVALID_GEOMETRY",
            ", ".join(f"{o.name}: {sorted(errors)}" for o, errors in issues.items()),
        )
    if method == "UV_ISLANDS" and any(not obj.data.uv_layers for obj in objects):
        raise RequestError("MISSING_UV", "A UV map is required")
    return sorted(obj.name for obj in objects), roots


def _check_edit(roots, edit, dirty):
    if not edit:
        return
    if "fracture" in dirty:
        raise RequestError("FRAGMENT_STALE", "Cannot edit fragments during a topology rebuild")
    try:
        editing.targets(roots, edit)
    except ValueError as error:
        raise RequestError("INVALID_FRAGMENT", str(error)) from error
    dirty.add("physics")


def _plan(context, args):
    """冻结各工具的完整生效配方, 不接受来自模型的文件路径或面板指针"""
    sources, roots = _sources(context, args)
    parent = args.get("parent")
    target = args.get("target", "fracture")
    graph = pipeline.product_graph(pipeline.ordered_stages())
    required = graph.dependencies([target])
    if any(not graph.nodes[key].automatic for key in required):
        raise RequestError("EXPLICIT_EXPORT_REQUIRED", "Use a separate export plan")
    driver = args.get("driver")
    if driver and ("simulation" not in required or driver["frame"] >= args["end_frame"]):
        raise RequestError(
            "INVALID_PARAMETER", "Driver requires a simulation and a frame before its end"
        )
    inputs = recipes(args, required)
    configs = {
        key: pipeline.stage_spec(key).normalize(inputs[key])
        for key in graph.order
        if key in required
    }
    dirty = set(configs)
    if parent:
        old = parent["plan"]
        if old["target"] not in required:
            raise RequestError("TARGET_REGRESSION", "Choose an equal or later target")
        if len(sources) > 1 and old["configs"]["fracture"]["method"] != args["method"]:
            raise RequestError("MEMBERSHIP_CHANGED", "Start a new plan to change group membership")
        dirty = {
            key
            for key, values in configs.items()
            if values != old["configs"].get(key)
            or any(
                pipeline.stage_spec(key).status(root, context.scene).state != "CURRENT"
                for root in roots
            )
        }
        # 旧版本的几何可能经历手动编辑, 不能把自动重切当成等价的迁移
        _check_build(old)
    _check_edit(roots, args.get("edit"), dirty)
    pending = graph.pending({"target": [target]}, {"target": dirty})
    return {
        "execute": list(pending),
        "checks": [rule.code for rule in pipeline.reviewer().profiles[target].rules],
        "build_id": _build_identity(),
        "edit": args.get("edit"),
        "sources": sources,
        "driver": driver,
        "target": target,
        "configs": configs,
        "frame": context.scene.frame_current,
        "scene": context.scene.name,
        "view_layer": context.view_layer.name,
        "blender": bpy.app.version_string,
    }


def _review(context, roots, target, source):
    """每个成员要独立达标, 总数不能掩盖其中一个资产失败"""
    inspector = pipeline.reviewer()
    reports = []
    for root in roots:
        report = inspector.review(target, Scope(context, root), source)
        for item in [*report["checks"], *report["observations"]]:
            item["asset_ref"] = shards.asset_of(root)
        reports.append(report)
    if len(reports) == 1:
        return reports[0]
    from ..domain.evidence import verdict

    checks = [item for report in reports for item in report["checks"]]
    return {
        "verification": verdict(checks),
        "checks": checks,
        "profile": target,
        "observations": [row for r in reports for row in r["observations"]],
        "evidence": {
            f"{shards.asset_of(root)}/{key}": value
            for root, r in zip(roots, reports, strict=True)
            for key, value in r["evidence"].items()
        },
    }


def _drain(steps, folder):
    """只在可中断点检查取消, 退出时关闭子生成器并触发现场恢复"""
    try:
        while True:
            if (folder.parent / "cancel").exists():
                raise RequestError("CANCELLED", "Job cancelled")
            try:
                progress = next(steps)
            except StopIteration as stop:
                return stop.value
            with (folder / "events.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(progress._asdict()) + "\n")
    finally:
        steps.close()


def _root(ref):
    roots = asset.roots_by_id().get(ref, [])
    if len(roots) != 1:
        raise RequestError("AMBIGUOUS_ASSET", "Missing or duplicated asset identity")
    asset.validate(roots)
    return roots[0]


def _fingerprints(report):
    """只保存二次求值应稳定的证据, 不比较运行耗时和临时对象地址"""
    fingerprints = {}
    for name, detail in report["evidence"].items():
        probe = name.split("/")[-1]
        if probe == "geometry":
            data = [(row["path"], row["geometry"]) for row in detail]
            fingerprints[name] = hashlib.sha256(json.dumps(data).encode()).hexdigest()
        if probe == "playback" and isinstance(detail, dict) and "track_hash" in detail:
            fingerprints[name] = detail["track_hash"]
    return fingerprints


def _execute(context, request, folder):
    plan = request["plan"]
    if plan != _plan(context, request["arguments"]):
        raise RequestError("PLAN_STALE", "Resolved configuration changed")
    sources = [context.scene.objects[name] for name in plan["sources"]]
    parent = request["arguments"].get("parent")
    baseline = (
        parent["baseline"]
        if parent
        else {o.name: object_state(o) for o in context.view_layer.objects}
    )
    configs = plan["configs"]
    # 编辑入口自己检查空闲状态, 必须在持有管线锁之前同步执行
    if parent:
        roots = [_root(ref) for ref in parent["asset_refs"]]
        if edit := plan.get("edit"):
            editing.apply(context, roots, edit)
    with busy.holding():
        if not parent:
            if driver := plan["driver"]:
                obj = add_driver(
                    context,
                    driver["role"],
                    location=driver["location"],
                    frame=driver["frame"],
                    speed=driver["speed"],
                )
                obj.empty_display_size = driver["radius"]
                context.view_layer.update()
            steps = pipeline.stage_spec("fracture").run_steps(context, sources, configs["fracture"])
            result = _drain(steps, folder)
            roots = list(dict.fromkeys(result.source_to_asset[obj] for obj in sources))
        refs = tuple(shards.asset_of(root) for root in roots)
        graph = pipeline.product_graph(pipeline.ordered_stages())
        pending = {key: refs for key in plan["execute"] if key != "fracture" or parent}
        batches = graph.batches(pending, lambda key, _member: configs[key])
        _drain(pipeline.execute_batches(context, roots, batches), folder)
        roots = [_root(ref) for ref in refs]
        for root in roots:
            asset.set_revision(root, request["revision_ref"], request.get("parent_revision"))
    context.scene.frame_set(plan["frame"])
    report = _review(context, roots, plan["target"], "live_evaluated")
    if report["verification"] == "passed":
        outcome = bpy.ops.wm.save_as_mainfile(
            filepath=str(folder / "candidate.blend"), check_existing=False
        )
        if "FINISHED" not in outcome:
            raise RequestError("SAVE_FAILED", "Candidate was not saved")
    return {
        "asset_refs": refs,
        "baseline": baseline,
        "report": report,
        "fingerprints": _fingerprints(report),
    }


def _verify(context, request):
    """在新进程重建观测, 不能用执行进程的通过标记代替验证"""
    roots = [_root(ref) for ref in request["asset_refs"]]
    if any(asset.revision(root) != request["revision_ref"] for root in roots):
        raise RequestError("REVISION_MISMATCH", "Unexpected work revision")
    plan = request["plan"]
    _check_build(plan)
    context.scene.frame_set(plan["frame"])
    report = _review(context, roots, plan["target"], "reopened_evaluated")
    for name, actual in _fingerprints(report).items():
        if request["fingerprints"].get(name) != actual:
            report["verification"] = "failed"
            report["checks"].append({"code": "REOPEN_DRIFT", "probe": name, "status": "failed"})
    changes = []
    for name, previous in request["baseline"].items():
        obj = context.view_layer.objects.get(name)
        state = object_state(obj) if obj else {}
        if name in plan["sources"] and obj:
            # 新副本允许隐藏源物体, 但不允许改动它的几何或变换
            state["hidden"] = previous["hidden"]
        if state != previous:
            changes.append(name)
    if (
        changes
        or sorted(obj.name for root in roots for obj in asset.source_objects_of(root))
        != plan["sources"]
    ):
        report["verification"] = "failed"
        report["checks"].append({"code": "PROTECTED_OBJECT_CHANGED", "status": "failed"})
    report["state_delta"] = {
        "scope": "isolated_candidate",
        "changed_inputs": changes,
        "checked_inputs": len(request["baseline"]),
        "fragments": sum(len(asset.shards_of(root)) for root in roots),
    }
    return report


def _predict(context, request, _folder):
    return editing.predict(
        context, [_root(ref) for ref in request["asset_refs"]], request["simulation"]
    )


# 每个受信适配器都接收同一运行现场, 未注册名称不能进入 Blender
def _animation_plan(context, request, _folder):
    try:
        return {"timeline": preview.describe(context, request), "build_id": _build_identity()}
    except ValueError as error:
        raise RequestError("INVALID_ANIMATION", str(error)) from error


SCENE_ACTIONS = {
    "animation_plan": _animation_plan,
    "animation": preview.render,
    "verify_animation": preview.verify,
    "predict": _predict,
    "preview": preview.render,
    "export": delivery.export,
    "export_plan": delivery.export,
    "inspect": lambda context, request, _folder: inspect_scene(context, request["snapshot_ref"]),
    "plan": lambda context, request, _folder: _plan(context, request["arguments"]),
    "execute": _execute,
    "verify": lambda context, request, _folder: _verify(context, request),
}


def run(request, folder):
    """只处理已登记的自包含场景, 工厂启动时禁用文件脚本与用户界面恢复"""
    if request["action"] in {"export", "export_plan", "readback", "animation", "verify_animation"}:
        _check_build(request)
    if request["action"] == "readback":
        return delivery.readback(request, folder)
    action = SCENE_ACTIONS.get(request["action"])
    if not action:
        raise RequestError("UNKNOWN_ACTION", "Unknown worker action")
    result = bpy.ops.wm.open_mainfile(
        filepath=str(Path(request["file"])), load_ui=False, use_scripts=False
    )
    if "FINISHED" not in result:
        raise RequestError("OPEN_FAILED", "Could not load snapshot")
    if len(bpy.data.scenes) != 1 or bpy.data.libraries or len(bpy.context.scene.view_layers) != 1:
        raise RequestError("UNSUPPORTED_INPUT", "A single local scene and view layer are required")
    context = bpy.context
    context.view_layer.update()
    return action(context, request, folder)
