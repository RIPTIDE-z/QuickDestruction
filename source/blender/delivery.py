"""FBX 的独立生产和回读, 不修改已交付的模型"""

import math

import bpy

from ..common import asset
from ..common.blender_context import evaluated_mesh
from ..common.transaction import MutationLog
from ..framework.pipeline import stage_spec
from ..tools.GameExport.api import export_fbx
from ..tools.GameExport.constants import ANIM_RANGE_FULL
from ..tools.GameExport.core import fbx
from ..tools.GameExport.errors import ExportError


def _hierarchy(armature):
    """记录骨架的骨骼父子关系用于回读对照

    armature 骨架物体
    返回 {骨骼名: 父骨骼名或 None}
    """
    return {bone.name: bone.parent.name if bone.parent else None for bone in armature.data.bones}


def describe(root, args, folder, stem):
    """固定输出主干与目录, 路径只由当前作业决定"""
    config = stage_spec("export").normalize(
        {
            "engine": args["engine"],
            "directory": str(folder),
            "file_name": stem,
            "anim_range": ANIM_RANGE_FULL,
            "export_final_pose": args["final_pose"],
        }
    )
    values = stage_spec("export").schema.resolve(config)
    files = {}
    for take in fbx.takes(root, values):
        files[take.path.name] = {
            "bones": _hierarchy(take.armature),
            "sample_frames": [
                f - take.shift
                for f in (
                    range(take.frames[0], take.frames[1] + 1)
                    if args.get("all_frames")
                    else sorted({*take.frames, sum(take.frames) // 2})
                )
            ],
            "frames": [f - take.shift for f in take.frames],
        }
    if args["final_pose"]:
        files[fbx.final_pose_path(root, values).name] = {"bones": {}, "frames": []}
    return config, files


def _sample(context, rig, meshes, frame):
    """用世界空间骨骼形变矩阵和实际蒙皮边界对照导入前后的姿态"""
    context.scene.frame_set(frame)
    graph = context.evaluated_depsgraph_get()
    evaluated = rig.evaluated_get(graph)
    world = evaluated.matrix_world
    inverse = world.inverted()
    sample = []
    for bone in sorted(evaluated.pose.bones, key=lambda b: b.name):
        deform = world @ bone.matrix @ bone.bone.matrix_local.inverted() @ inverse
        sample.extend(v for row in deform for v in row)
    low = [math.inf] * 3
    high = [-math.inf] * 3
    for obj in meshes:
        with evaluated_mesh(obj, graph) as (current, mesh):
            for vertex in mesh.vertices:
                for axis, value in enumerate(current.matrix_world @ vertex.co):
                    low[axis] = min(low[axis], value)
                    high[axis] = max(high[axis], value)
    return sample + low + high


def _samples(context, root, config, files):
    """在导出前采集各抽样帧的期望姿态与蒙皮世界包围盒

    context Blender 上下文
    root 资产根集合
    config 导出阶段完整配方
    files 待导出文件名到抽样帧与骨骼映射的字典
    返回 {文件名: {帧号字符串: 样本向量}}
    """
    values = stage_spec("export").schema.resolve(config)
    _, meshes = fbx.export_objects(root)
    result = {}
    for take in fbx.takes(root, values):
        log = MutationLog()
        original = context.scene.frame_current
        try:
            if take.action is not None:
                fbx._use_action(take.armature, take.action, log)
            members = [m for m in meshes if m.parent == take.armature]
            result[take.path.name] = {
                str(f): _sample(context, take.armature, members, f + take.shift)
                for f in files[take.path.name]["sample_frames"]
            }
        finally:
            log.undo()
            context.scene.frame_set(original)
    return result


def _coverage(action, frames):
    """导出设置禁用精简, 所有实际动画通道必须逐整数帧完整"""
    if not action:
        return not frames
    curves = fbx._action_curves(action)
    first, last = frames
    return bool(curves) and all(
        len(c.keyframe_points) == last - first + 1
        and all(
            abs(p.co.x - first - i) < 1e-4 and math.isfinite(p.co.y)
            for i, p in enumerate(c.keyframe_points)
        )
        for c in curves
    )


def export(context, request, folder):
    """执行导出计划的写入阶段, 生成 FBX 并记录样本供另一进程回读

    context Blender 上下文
    request 作业请求字典
    folder 作业工作目录
    返回 含导出文件与对照样本的结果字典
    """
    lookup = asset.roots_by_id()
    roots = [lookup[ref][0] for ref in request["asset_refs"]]
    asset.validate(roots)
    files = {}
    configs = []
    for i, root in enumerate(roots):
        stem = "Destruction" if len(roots) == 1 else f"Destruction_{i + 1:02d}"
        config, planned = describe(root, request["arguments"], folder / "fbx", stem)
        if files.keys() & planned.keys():
            raise ValueError("Duplicate FBX name")
        configs.append(config)
        files.update(planned)
    # 限制跨进程传输的浮点样本数量, 预算不足时不静默降低覆盖
    if (
        sum(
            (16 * len(row["bones"]) + 6) * len(row.get("sample_frames", ()))
            for row in files.values()
        )
        > 2000000
    ):
        raise ExportError("FBX pose comparison exceeds the sample budget")
    if request["action"] == "export_plan":
        return {"files": files}
    if files != request["files"]:
        raise ValueError("Export targets changed")
    samples = {}
    for root, config in zip(roots, configs, strict=True):
        samples.update(_samples(context, root, config, files))
    paths = [
        path
        for root, config in zip(roots, configs, strict=True)
        for path in export_fbx(context, root, config, overwrite=False)
    ]
    if sorted(p.name for p in paths) != sorted(files):
        raise ValueError("Unexpected export file set")
    return {"files": files, "samples": samples}


def readback(request, folder):
    """导入每个文件前清空独立进程的现场, 防止上一个文件的数据掩盖缺失骨架"""
    observations = []
    for name, expected in request["files"].items():
        bpy.ops.wm.read_factory_settings(use_empty=True)
        path = folder.parent / "compute" / "fbx" / name
        outcome = bpy.ops.import_scene.fbx(filepath=str(path), anim_offset=0.0)
        meshes = [obj for obj in bpy.context.scene.objects if obj.type == "MESH"]
        rigs = [obj for obj in bpy.context.scene.objects if obj.type == "ARMATURE"]
        hierarchy = _hierarchy(rigs[0]) if rigs else {}
        action = rigs[0].animation_data.action if rigs and rigs[0].animation_data else None
        frames = [round(f) for f in action.frame_range] if action else []
        complete = _coverage(action, frames)
        samples = request["samples"].get(name, {})
        error = None
        if samples and rigs and hierarchy == expected["bones"] and meshes:
            error = max(
                abs(a - b)
                for f, values in samples.items()
                for a, b in zip(values, _sample(bpy.context, rigs[0], meshes, int(f)), strict=True)
            )
        valid = (
            complete
            and sorted(map(int, samples)) == expected.get("sample_frames", [])
            and (not expected["bones"] or (error is not None and error <= 0.001))
            and "FINISHED" in outcome
            and bool(meshes)
            and all(m.data.polygons for m in meshes)
            and len(rigs) == int(bool(expected["bones"]))
            and hierarchy == expected["bones"]
            and frames == expected["frames"]
        )
        observations.append(
            {
                "file": name,
                "source": "file_readback",
                "meshes": len(meshes),
                "bones": len(hierarchy),
                "frames": frames,
                "expected_frames": expected["frames"],
                "valid": valid,
                "keyframes_complete": complete,
                "sample_frames": sorted(map(int, samples)),
                "max_component_error": error,
            }
        )
    ok = bool(observations) and all(r["valid"] for r in observations)
    return {
        "verification": "passed" if ok else "failed",
        "observations": observations,
        "checks": [{"code": "FBX_READBACK", "status": "passed" if ok else "failed"}],
        "evidence": {"files": observations},
    }
