"""FBX 的独立生产和回读, 不修改已交付的模型"""

import bpy

from ..common import asset
from ..framework.pipeline import stage_spec
from ..tools.GameExport import api as game_export


def describe(root, args, folder, stem):
    """固定输出主干与目录, 路径只由当前作业决定

    root 资产根集合
    args MCP 服务校验过的导出选项
    folder 当前作业的输出目录
    stem 由作业分配的文件名主干
    返回 规范化配置和导出文件核验目标
    """
    config = stage_spec("export").normalize(
        {
            "engine": args["engine"],
            "directory": str(folder),
            "file_name": stem,
            "anim_range": game_export.ANIM_RANGE_FULL,
            "export_final_pose": args["final_pose"],
        }
    )
    return config, game_export.verification_targets(
        root, config, all_frames=args.get("all_frames", False)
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
        raise game_export.ExportError("FBX pose comparison exceeds the sample budget")
    if request["action"] == "export_plan":
        return {"files": files}
    if files != request["files"]:
        raise ValueError("Export targets changed")
    samples = {}
    for root, config in zip(roots, configs, strict=True):
        samples.update(game_export.sample_export(context, root, config, files))
    paths = [
        path
        for root, config in zip(roots, configs, strict=True)
        for path in game_export.export_fbx(context, root, config, overwrite=False)
    ]
    if sorted(p.name for p in paths) != sorted(files):
        raise ValueError("Unexpected export file set")
    return {"files": files, "samples": samples}


def readback(request, folder):
    """导入每个文件前清空独立进程的现场, 防止上一个文件的数据掩盖缺失骨架

    request 含预期文件和写出前姿态样本的作业请求
    folder 独立回读进程的工作目录
    返回 文件实测、验收结论与逐文件证据
    """
    observations = []
    for name, expected in request["files"].items():
        bpy.ops.wm.read_factory_settings(use_empty=True)
        path = folder.parent / "compute" / "fbx" / name
        outcome = bpy.ops.import_scene.fbx(filepath=str(path), anim_offset=0.0)
        meshes = [obj for obj in bpy.context.scene.objects if obj.type == "MESH"]
        rigs = [obj for obj in bpy.context.scene.objects if obj.type == "ARMATURE"]
        hierarchy = game_export.hierarchy(rigs[0]) if rigs else {}
        action = rigs[0].animation_data.action if rigs and rigs[0].animation_data else None
        frames = [round(f) for f in action.frame_range] if action else []
        complete = game_export.action_coverage(action, frames)
        samples = request["samples"].get(name, {})
        error = None
        if samples and rigs and hierarchy == expected["bones"] and meshes:
            error = max(
                abs(a - b)
                for f, values in samples.items()
                for a, b in zip(
                    values,
                    game_export.sample_pose(bpy.context, rigs[0], meshes, int(f)),
                    strict=True,
                )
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
