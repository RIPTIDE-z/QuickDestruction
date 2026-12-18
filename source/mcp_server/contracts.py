"""面向任务的输入契约, 由同一声明生成 MCP 目录和服务端校验"""

import math
import re
from collections.abc import Callable
from dataclasses import dataclass

from ..domain.intent import (
    EXTRA,
    PARAMETERS,
    ROLE_FIELDS,
    TARGETS,
    VIEWS,
    choice,
    force_fields,
    integer,
    number,
)


class Fault(Exception):
    """可交给调用者的错误, 不回传本地路径和堆栈"""

    def __init__(self, code, message):
        """构造一条只含错误码与消息的业务错误

        code 稳定的错误码字符串
        message 给调用者看的简短说明, 不含本地路径
        """
        self.code = code
        super().__init__(message)

    def response(self):
        """转为可序列化的错误字典

        返回 {"code": 错误码, "message": 说明}
        """
        return {"code": self.code, "message": str(self)}


@dataclass(frozen=True)
class Tool:
    """一个面向模型的任务工具声明: 处理器, 必需输出类型与输入字段约束"""

    handle: Callable
    returns: dict
    name: str
    description: str
    fields: dict
    optional: tuple = ()

    def definition(self):
        """生成 MCP tools/list 使用的工具定义

        返回 含名称, 描述, 输出结构与输入结构的字典
        """
        required = [key for key in self.fields if key not in self.optional]
        return {
            "name": self.name,
            "description": self.description,
            "outputSchema": {
                "type": "object",
                "anyOf": [
                    _response(self.returns),
                    _response({"code": "string", "message": "string"}),
                ],
            },
            "inputSchema": {
                "type": "object",
                "properties": self.fields,
                "required": required,
                "additionalProperties": False,
            },
        }

    def invoke(self, arguments):
        """业务处理器与调用者共享同一份必需输出定义"""
        self.validate(arguments)
        for spec in arguments.get("forces", ()):
            invalid = spec.get("params", {}).keys() - set(force_fields(spec["role"]))
            if invalid:
                raise Fault("INVALID_DRIVER", f"Unexpected driver fields: {sorted(invalid)}")
        data = self.handle(arguments)
        types = {
            "string": str,
            "integer": int,
            "boolean": bool,
            "array": list,
            "object": dict,
            "number": float,
        }
        if any(type(data.get(k)) is not types[kind] for k, kind in self.returns.items()):
            raise Fault("INVALID_RESULT", self.name)
        return data

    def validate(self, arguments):
        """外部数据只允许声明中的简单标量, 不对拼错字段或类型自动转换"""
        if not isinstance(arguments, dict):
            raise Fault("INVALID_PARAMETER", "Expected an object")
        if unknown := arguments.keys() - self.fields.keys():
            raise Fault("INVALID_PARAMETER", f"Unknown: {sorted(unknown)}")
        for name, field in self.fields.items():
            if name not in arguments:
                if name not in self.optional:
                    raise Fault("INVALID_PARAMETER", f"Missing: {name}")
            elif not _valid(field, arguments[name]):
                raise Fault(
                    "INVALID_PARAMETER", f"Invalid {name}: check allowed fields, types and ranges"
                )


def _valid(field, value):
    """按字段声明校验单个输入值, 不做隐式类型转换

    field 字段声明字典
    value 外部传入的原始值
    返回 通过为真
    """
    if "enum" in field:
        return any(type(value) is type(item) and value == item for item in field["enum"])
    match field["type"]:
        case "string":
            return isinstance(value, str) and re.fullmatch(field["pattern"], value) is not None
        case "integer":
            return type(value) is int and field["minimum"] <= value <= field["maximum"]
        case "number":
            return type(value) in (float, int) and field["minimum"] <= value <= field["maximum"]
        case "object":
            return (
                isinstance(value, dict)
                and set(field["required"]) <= value.keys() <= field["properties"].keys()
                and all(_valid(field["properties"][key], item) for key, item in value.items())
            )
        case "boolean":
            return type(value) is bool
        case "array":
            return (
                isinstance(value, list)
                and field["minItems"] <= len(value) <= field["maxItems"]
                and all(_valid(field["items"], v) for v in value)
                and (not field.get("uniqueItems") or len(set(value)) == len(value))
            )
        case _:
            raise ValueError("Unsupported schema")


REF = {"type": "string", "pattern": "^[a-f0-9]{32,64}$"}
KEY = {
    "type": "string",
    "pattern": "^[a-zA-Z0-9_-]{1,96}$",
    "description": "同一意图重试保持此键, 新实验必须换键",
}
CUT = {
    "snapshot_ref": REF,
    "source_ref": REF,
    "seed": PARAMETERS["seed"],
    "seed_limit": PARAMETERS["seed_limit"],
}
DRIVER_FIELDS = {
    "role": choice("EXPLOSION", "VORTEX", "PUSH"),
    "location": {
        "type": "array",
        "minItems": 3,
        "maxItems": 3,
        "items": {"type": "number", "minimum": -1e6, "maximum": 1e6},
        "description": "世界坐标, Blender 单位",
    },
    "radius": {
        "type": "number",
        "minimum": 0.0001,
        "maximum": 1e6,
        "description": "世界半径, Blender 单位",
    },
    "speed": {
        "type": "number",
        "minimum": 0,
        "maximum": 10000,
        "description": "每模拟秒的起动速度",
    },
    "frame": integer(0, 9999, "起动帧"),
}
DRIVER = {
    "type": "object",
    "properties": DRIVER_FIELDS,
    "required": list(DRIVER_FIELDS),
    "additionalProperties": False,
}


def _object(properties, *required):
    """构造不接受额外字段的对象结构

    properties 字段到结构的映射
    required 必须出现的字段名
    返回 JSON 结构字典
    """
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


_VECTOR = DRIVER_FIELDS["location"]
_KEYFRAME = _object(
    {
        "frame": integer(0, 10000, "帧号"),
        "location": _VECTOR,
        "rotation": {**_VECTOR, "description": "XYZ 欧拉角, 弧度"},
    },
    "frame",
    "location",
)
_FORCE_PARAMS = {
    **{
        k: number()
        for k in (
            "speed",
            "wave_speed",
            "tube_radius",
            "penetration",
            "entry_radius",
            "channel_radius",
            "exit_radius",
            "entry_speed",
            "channel_speed",
            "exit_speed",
            "spread_radius",
        )
    },
    "enabled": {"type": "boolean"},
    "frame": DRIVER_FIELDS["frame"],
    "seed": PARAMETERS["seed"],
    "falloff": choice("CONSTANT", "LINEAR", "SMOOTH", "INVERSE_SQUARE"),
    "core_ratio": number(0, 1),
    "mass_response": number(0, 2),
    "spread": number(0, math.pi),
    "lift": number(0, 2),
    "max_spin": number(0, 20 * math.pi),
    "inward": number(-1, 1),
    "rise": number(-50, 50),
    "attraction": number(0, 1),
    "bullet_speed": number(0.1),
    "exit_spread": number(0, math.pi),
    "front_only": {"type": "boolean"},
    "impact_scale": number(0, 10),
    "contact_margin": number(0, 2),
    "physical_collision": {"type": "boolean"},
    "collision_end_frame": integer(-1, 10000, "末次直接碰撞帧, -1 全程"),
    "zone_action": choice("ANCHOR", "FROZEN", "SLEEPING", "FREE", "EXCLUDE"),
}
FORCES = {
    "type": "array",
    "minItems": 1,
    "maxItems": 16,
    "description": "按 object_ref 绑定或调整现有驱动。COLLIDER 使用已有网格, 可指定 motion。新建空驱动给 location, 曲线给世界坐标 points。params 只接受当前角色字段。",
    "items": _object(
        {
            "role": choice(*ROLE_FIELDS),
            "object_ref": REF,
            "location": _VECTOR,
            "radius": DRIVER_FIELDS["radius"],
            "axis": {**_VECTOR, "description": "世界方向, 非零向量"},
            "points": {"type": "array", "items": _VECTOR, "minItems": 2, "maxItems": 256},
            "motion": {"type": "array", "items": _KEYFRAME, "minItems": 2, "maxItems": 256},
            "replace_motion": {
                "type": "boolean",
                "description": "明确允许在副本替换物体原变换动作",
            },
            "params": _object(_FORCE_PARAMS),
        },
        "role",
    ),
}
EXTENDED = {**EXTRA, "forces": FORCES}
BUILD = {
    **EXTENDED,
    **CUT,
    "target": TARGETS,
    **PARAMETERS,
    "driver": DRIVER,
    "additional_sources": {
        "type": "array",
        "items": REF,
        "minItems": 1,
        "maxItems": 15,
        "uniqueItems": True,
        "description": "同一快照内的其他源。PARTS 合并为一个作品, 其他方式共同求解",
    },
}


def _response(fields):
    """把必需输出字段名与类型转成输出结构

    fields 字段名到类型名的映射
    返回 含 required 与 properties 的字典
    """
    return {
        "required": list(fields),
        "properties": {key: {"type": kind} for key, kind in fields.items()},
    }


PLAN_RESULT = {
    "plan_ref": "string",
    "ready": "boolean",
    "expires_in_s": "integer",
    "writes": "array",
}
JOB_RESULT = {"job_ref": "string", "job_state": "string"}


def builtins_for(service):
    """只绑定经过审查的函数引用, 请求无法选择内部任意方法"""
    return (
        Tool(
            service.animation_plan,
            PLAN_RESULT,
            "qd_plan_animation",
            "逐帧检查已烘焙的破碎或绑定动画。使用 artifact_ref, 或同次 qd_inspect 的 snapshot_ref 和 asset_refs。省略起止帧覆盖整段。默认正面、右侧、顶视、等距四个视角, 各自锁定全段构图。15 分钟内用 qd_run 提交。",
            {
                "artifact_ref": REF,
                "snapshot_ref": REF,
                "asset_refs": {
                    "type": "array",
                    "items": REF,
                    "uniqueItems": True,
                    "minItems": 1,
                    "maxItems": 16,
                },
                "subject": choice("fragments", "rig"),
                "include_colliders": {
                    "type": "boolean",
                    "description": "同屏显示参与碰撞的动画网格, 保留独立的纯碎块检查可另提交默认计划",
                },
                "views": {
                    "type": "array",
                    "items": choice(*VIEWS),
                    "uniqueItems": True,
                    "minItems": 1,
                    "maxItems": len(VIEWS),
                },
                "start": integer(0, 1048574, "包含起始帧"),
                "end": integer(0, 1048574, "包含结束帧"),
                "resolution": {"type": "integer", "enum": [256, 512, 768]},
            },
            (
                "artifact_ref",
                "snapshot_ref",
                "asset_refs",
                "subject",
                "include_colliders",
                "views",
                "start",
                "end",
                "resolution",
            ),
        ),
        Tool(
            service.frame,
            {"frame": "integer", "view": "string", "image_status": "string"},
            "qd_frame",
            "从已完成的动画检查作业中读取指定帧和视角的 PNG 与检查结果, 不再次启动 Blender。",
            {"job_ref": REF, "frame": integer(0, 1048574, "原始场景帧号"), "view": choice(*VIEWS)},
        ),
        Tool(
            service.edit_plan,
            PLAN_RESULT,
            "qd_plan_edit",
            "从 qd_job 几何证据读取同一版本的 fragment_ref。独立副本内中分、合并、固定或解除固定, 重算受影响的下游。15 分钟内提交。",
            {
                "artifact_ref": REF,
                "operation": choice("split", "merge", "pin", "unpin"),
                "fragments": {
                    "type": "array",
                    "items": REF,
                    "uniqueItems": True,
                    "minItems": 1,
                    "maxItems": 128,
                },
            },
        ),
        Tool(
            service.preview_motion,
            {"prediction": "array", "dt": "number"},
            "qd_preview_motion",
            "预览静态起动计划。动态碰撞影响需烘焙, affected 为 null 时查 qd_job 实测。",
            {"artifact_ref": REF},
        ),
        Tool(
            service.experiment,
            PLAN_RESULT,
            "qd_plan_experiment",
            "同一输入尝试 2 到 4 个种子上限, 仅暂存通过独立验收的候选。按有效块数过滤后比较三角形数量。15 分钟内提交。",
            {
                "source_ref": REF,
                "snapshot_ref": REF,
                "seed": CUT["seed"],
                "limits": {
                    "type": "array",
                    "items": CUT["seed_limit"],
                    "uniqueItems": True,
                    "minItems": 2,
                    "maxItems": 4,
                },
                "minimum": integer(2, 10000, "最少有效碎块"),
                "maximum": integer(2, 10000, "最多有效碎块"),
            },
        ),
        Tool(
            service.select,
            PLAN_RESULT,
            "qd_plan_select",
            "从已完成实验中选择一个合格候选, 15 分钟内提交后重新核验再发布。",
            {"job_ref": REF, "candidate_ref": REF},
        ),
        Tool(
            service.view,
            {"frame": "integer", "view": "string", "image_status": "string"},
            "qd_view",
            "按当前帧取景生成碎块分色 PNG。检查连续运动请用 qd_plan_animation。",
            {
                "artifact_ref": REF,
                "frame": integer(0, 10000, "模拟帧号"),
                "view": choice(*VIEWS),
            },
        ),
        Tool(
            service.update_plan,
            PLAN_RESULT,
            "qd_plan_update",
            "在独立副本调整已发布作品的参数, 仅重算受影响的产物。省略参数沿用原值, 不降低原交付阶段。",
            {"artifact_ref": REF, "target": TARGETS, **PARAMETERS, **EXTENDED},
            ("target", *PARAMETERS, *EXTENDED),
        ),
        Tool(
            service.export_plan,
            PLAN_RESULT,
            "qd_plan_export",
            "从已验收的绑定副本生成独立 FBX 发布计划。仅写新目录, 15 分钟内可执行。",
            {
                "artifact_ref": REF,
                "engine": choice("GENERIC", "UNREAL", "UNITY"),
                "final_pose": {"type": "boolean"},
                "all_frames": {
                    "type": "boolean",
                    "description": "逐帧对照骨骼形变和蒙皮边界, 默认首中末帧",
                },
            },
            ("all_frames",),
        ),
        Tool(
            service.compare,
            {"left": "object", "right": "object", "right_minus_left": "object"},
            "qd_compare",
            "比较同一输入的两份已发布成果, 输出同口径实测差异。",
            {"left": REF, "right": REF},
        ),
        Tool(
            service.inspect,
            {"snapshot_ref": "string", "sources": "array", "assets": "array"},
            "qd_inspect",
            "获取快照及破碎源 sources、驱动候选 driver_candidates、已有 drivers 和每类允许的 driver_fields。用 next_cursor 翻页。",
            {"input_ref": REF, "cursor": REF},
            ("cursor",),
        ),
        Tool(
            service.inputs,
            {"inputs": "array"},
            "qd_inputs",
            "列出操作员已从 Blender 登记的文件, 只返回 input_ref 和文件名, 不开放任意本地路径。",
            {},
        ),
        Tool(
            service.plan,
            PLAN_RESULT,
            "qd_plan_fracture",
            "为指定网格创建 CUT 计划。仅新建副本, 不覆盖源文件。计划有效 15 分钟, 确认后调用 qd_run。",
            CUT,
        ),
        Tool(
            service.plan,
            PLAN_RESULT,
            "qd_plan_build",
            "从同一快照构建破碎、物理、模拟或绑定。用 forces 绑定动画碰撞体或新建多种外力。碰撞接触起动需 FROZEN。输入冻结 15 分钟。",
            BUILD,
            ("additional_sources", "driver", *EXTENDED),
        ),
        Tool(
            service.submit,
            JOB_RESULT,
            "qd_run",
            "提交一次已授权计划。只向本地作业区发布新副本。超时按原 request_key 查询, 结果保留至少七天。",
            {"plan_ref": REF, "request_key": KEY},
        ),
        Tool(
            service.query,
            {"job_ref": "string"},
            "qd_job",
            "按 job_ref 或 request_key 二选一查询, evidence_ref 展开证据, 不重新计算。",
            {"job_ref": REF, "request_key": KEY, "evidence_ref": REF, "cursor": REF},
            ("job_ref", "request_key", "evidence_ref", "cursor"),
        ),
        Tool(
            service.cancel,
            {"job_ref": "string", "cancel_accepted": "boolean"},
            "qd_cancel",
            "请求取消尚未发布的作业。查询终态确认是否生效。",
            {"job_ref": REF},
        ),
        Tool(
            service.verify,
            JOB_RESULT,
            "qd_verify",
            "独立重开已发布作品重新测量。artifact_ref 必须是成功发布作业返回的成果引用, 不能传 qd_inspect 的资产引用。不能改动原作品。",
            {
                "artifact_ref": REF,
                "request_key": KEY,
                "check_profile": choice("fracture_basic", "full"),
            },
            ("check_profile",),
        ),
    )
