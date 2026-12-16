"""面向任务的输入契约, 由同一声明生成 MCP 目录和服务端校验"""

import re
from collections.abc import Callable
from dataclasses import dataclass

from source.domain.intent import PARAMETERS, TARGETS, VIEWS, choice, integer


class Fault(Exception):
    """可交给调用者的错误, 不回传本地路径和堆栈"""

    def __init__(self, code, message):
        self.code = code
        super().__init__(message)

    def response(self):
        return {"code": self.code, "message": str(self)}


@dataclass(frozen=True)
class Tool:
    handle: Callable
    returns: dict
    name: str
    description: str
    fields: dict
    optional: tuple = ()

    def definition(self):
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
                raise Fault("INVALID_PARAMETER", f"{name}: {field}")


def _valid(field, value):
    if "enum" in field:
        return value in field["enum"]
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
                and value.keys() == field["properties"].keys()
                and all(_valid(schema, value[key]) for key, schema in field["properties"].items())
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
BUILD = {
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
            "根据已发布的物理或动画作品预览起动条件。不是实际轨迹, 不执行烘焙。",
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
            {"artifact_ref": REF, "target": TARGETS, **PARAMETERS},
            ("target", *PARAMETERS),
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
            },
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
            "检查宿主登记的文件, 获取 15 分钟内有效的快照和源引用。cursor 用于读取下一页。",
            {"input_ref": REF, "cursor": REF},
            ("cursor",),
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
            "从同一快照中的源创建破碎、物理、共同场景模拟或绑定计划。输入冻结 15 分钟, 不写 FBX。",
            BUILD,
            ("additional_sources", "driver"),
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
            "独立重开已发布作品重新测量。不能改动原作品。",
            {
                "artifact_ref": REF,
                "request_key": KEY,
                "check_profile": choice("fracture_basic", "full"),
            },
        ),
    )
