"""MCP 作业服务: 使用相同输入检查、权限与结果调度后台任务"""

import base64
import hashlib
import shutil
from pathlib import Path

from ..domain.intent import frame_file
from .contracts import Fault, builtins_for
from .runtime import launch, published, reconcile, worker
from .storage import TTL, Store, decode, digest, read, uid


def _verified_json(path, expected):
    """校验和解析同一份字节, 防止文件在两次读取之间被替换"""
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise Fault("CONTENT_CHANGED", "Missing verification data") from exc
    if hashlib.sha256(raw).hexdigest() != expected:
        raise Fault("CONTENT_CHANGED", "Content changed or unverified")
    return decode(raw)


class Service:
    """唯一任务服务: 注册工具声明, 校验输入, 校验引用并调度后台作业"""

    def __init__(self, store, blender):
        """装配服务与内置工具

        store 作业存储
        blender Blender 可执行文件路径
        """
        self.store = store
        self.blender = Path(blender).resolve(strict=True)
        self.tools = {}
        for tool in builtins_for(self):
            self.install(tool)

    def install(self, tool):
        """只注册完整的输入、输出和处理器声明"""
        if tool.name in self.tools or not callable(tool.handle) or not tool.returns:
            raise ValueError(tool.name)
        self.tools[tool.name] = tool

    def definitions(self):
        """返回全部已注册工具的对外定义

        返回 按名称排序的工具定义列表
        """
        return [tool.definition() for _, tool in sorted(self.tools.items())]

    def call(self, name, args):
        """按名称调用工具并执行输入与输出校验

        name 工具名
        args 调用参数字典
        返回 工具结果字典
        """
        if name not in self.tools:
            raise Fault("UNKNOWN_TOOL", str(name))
        return self.tools[name].invoke(args)

    def register(self, path):
        """只供 Blender 操作员入口登记受信文件, 不在工具清单里暴露路径登记能力"""
        path = Path(path).resolve(strict=True)
        if path.suffix.lower() != ".blend" or not path.is_file():
            raise Fault("INVALID_INPUT", "Expected a trusted local blend file")
        return {"input_ref": self.store.put("input", {"path": str(path)})}

    def inputs(self, _args):
        """列出已由 Blender 操作员登记的文件, 只返回不透明引用和文件名

        返回 inputs 数组, 每项含 input_ref 和 name; 不返回本地路径
        """
        with self.store.transaction() as db:
            rows = db.execute(
                "SELECT id,data FROM refs WHERE kind='input' AND expires IS NULL ORDER BY id"
            ).fetchall()
        inputs = []
        for row in rows:
            path = Path(decode(row["data"])["path"])
            # 文件已删除或移动后不返回失效引用, 避免客户端把旧快照当成当前输入
            if path.is_file():
                inputs.append({"input_ref": row["id"], "name": path.name})
        return {"inputs": inputs}

    def _page(self, kind, owner, values, offset=0, *, total=None):
        """对长列表做固定页长切片并生成下一页游标

        kind 游标类型
        owner 游标归属引用
        values 完整列表
        offset 当前起始偏移
        total 已知总数; 为 None 时取列表长度
        返回 分页结果字典
        """
        if total is None:
            total = len(values)
            values = values[offset : offset + 32]
        end = offset + 32
        token = None
        if end < total:
            token = self.store.put("cursor", {"kind": kind, "owner": owner, "offset": end}, TTL)
        return {"items": values, "total": total, "next_cursor": token}

    def inspect(self, args):
        """检查已登记输入的场景来源, 驱动和已有资产, 返回分页快照

        args 含 input_ref 与可选 cursor
        返回 快照字典
        """
        ref = args["input_ref"]
        entry = self.store.get("input", ref)
        offset = 0
        if "cursor" in args:
            page = self.store.get("cursor", args["cursor"])
            if page["kind"] != "sources":
                raise Fault("INVALID_CURSOR", "Expected source cursor")
            snap = page["owner"]
            offset = page["offset"]
            record = self.store.get("snapshot", snap)
            if record["input_ref"] != ref:
                raise Fault("INVALID_CURSOR", "Input changed")
            data = read(self.store.root / snap / "result.json")
        else:
            path = Path(entry["path"])
            record = {**entry, "input_ref": ref, "hash": digest(path)}
            snap = self.store.put("snapshot", record, TTL)
            data = worker(
                self.blender,
                self.store.root / snap,
                {"action": "inspect", "file": str(path), "snapshot_ref": snap},
            )
        if digest(Path(entry["path"])) != record["hash"]:
            raise Fault("SNAPSHOT_STALE", "Input changed, inspect again")
        # 三份清单共用页游标, 防止大量场景对象重复灌入每次检查
        lists = {key: data.pop(key, []) for key in ("sources", "drivers", "driver_candidates")}
        result = self._page("sources", snap, max(lists.values(), key=len), offset)
        return {
            **data,
            "snapshot_ref": snap,
            "expires_in_s": TTL,
            **{k: v[offset : offset + 32] for k, v in lists.items()},
            "total": len(lists["sources"]),
            "driver_total": len(lists["drivers"]),
            "candidate_total": len(lists["driver_candidates"]),
            "next_cursor": result["next_cursor"],
        }

    def _resolve(self, args):
        """在临时 Blender 进程中把参数解析为冻结计划, 不写入交付目录

        args 含 snapshot_ref 的计划参数
        返回 含 input, resolved 与 arguments 的字典
        """
        source = self.store.get("snapshot", args["snapshot_ref"])
        path = Path(source["path"])
        if digest(path) != source["hash"]:
            raise Fault("SNAPSHOT_STALE", "Input changed, inspect again")
        resolved = worker(
            self.blender,
            self.store.root / uid(),
            {"action": "plan", "file": str(path), "arguments": args},
        )
        return {"input": source, "resolved": resolved, "arguments": args}

    def experiment(self, args):
        """规划一次多种子上限的受控试验

        args 含 snapshot_ref, source_ref, seed, limits, minimum, maximum
        返回 计划引用与预算说明
        """
        if args["minimum"] > args["maximum"]:
            raise Fault("INVALID_PARAMETER", "minimum exceeds maximum")
        common = {k: args[k] for k in ("source_ref", "snapshot_ref", "seed")}
        frozen = self._resolve({**common, "seed_limit": args["limits"][0]})
        ref = self.store.put("plan", {**frozen, "delivery": "experiment", "criteria": args}, TTL)
        return {
            "ready": True,
            "plan_ref": ref,
            "expires_in_s": TTL,
            "writes": ["private_candidates"],
            "limits": args["limits"],
            "budget_seconds": 180,
        }

    def select(self, args):
        """把已完成的试验候选包装成选定的发布计划

        args 含 job_ref 与 candidate_ref
        返回 计划引用
        """
        row = self.store.job(job_ref=args["job_ref"])
        if row["state"] != "succeeded" or decode(row["result"])["publication"] != "staged":
            raise Fault("NOT_STAGED", "A completed experiment is required")
        selected = self.store.get("trial", args["candidate_ref"])
        if selected["job"] != row["id"]:
            raise Fault("INVALID_REFERENCE", "Candidate belongs to another experiment")
        ref = self.store.put("plan", {"delivery": "select", "selected": selected}, TTL)
        return {"ready": True, "plan_ref": ref, "expires_in_s": TTL, "writes": ["new_blend"]}

    def plan(self, args):
        """保存一次构建计划并返回可执行步骤与预检信息

        args 含 snapshot_ref, source_ref, target 等构建参数
        返回 计划引用与预检结果字典
        """
        frozen = self._resolve(args)
        resolved = frozen["resolved"]
        plan = self.store.put("plan", frozen, TTL)
        return {
            "ready": True,
            "plan_ref": plan,
            "build_id": resolved["build_id"],
            "execute": resolved["execute"],
            "members": resolved["members"],
            "impact": resolved["impact"],
            "sources": resolved["sources"],
            "checks": resolved["checks"],
            "drivers": resolved["drivers"],
            "motion_targets": list(resolved["motions"]),
            "expires_in_s": TTL,
            "writes": ["new_blend"],
            "code": "OK",
            "message": f"{resolved['sources']} -> {resolved['target']}, new copy only",
        }

    def preview_motion(self, args):
        """对已发布的物理或动画作品做驱动计划预测, 不改动作品

        args 含 artifact_ref
        返回 预测字典
        """
        path, model = published(self.store, args["artifact_ref"])
        proof = model["proof"]
        if "physics" not in proof["plan"]["configs"]:
            raise Fault("PHYSICS_REQUIRED", "Apply physics before motion preview")
        return worker(
            self.blender,
            self.store.root / uid(),
            {
                "action": "predict",
                "file": str(path),
                "asset_refs": proof["asset_refs"],
                "simulation": proof["plan"]["configs"].get("simulation", {}),
            },
        )

    def edit_plan(self, args):
        """把碎块局部编辑包装为派生更新计划

        args 含 artifact_ref, operation 与 fragments
        返回 派生计划字典
        """
        return self.update_plan(
            {
                "artifact_ref": args["artifact_ref"],
                "edit": {"operation": args["operation"], "fragments": args["fragments"]},
            }
        )

    def update_plan(self, args):
        """在已发布版本上生成派生计划, 只重算受影响产物

        args 含 artifact_ref 与需调整的参数
        返回 派生计划字典
        """
        path, parent = published(self.store, args["artifact_ref"])
        arguments = {
            **{k: v for k, v in parent["arguments"].items() if k not in {"forces", "driver"}},
            **{k: v for k, v in args.items() if k != "artifact_ref"},
            "parent": parent["proof"],
        }
        resolved = worker(
            self.blender,
            self.store.root / uid(),
            {"action": "plan", "file": str(path), "arguments": arguments},
        )
        ref = self.store.put(
            "plan",
            {
                "input": {"path": str(path), "hash": parent["result"]["content_sha256"]},
                "origin": parent["input_hash"],
                "arguments": arguments,
                "resolved": resolved,
                "parent_revision": parent["result"]["revision_ref"],
            },
            TTL,
        )
        return {
            "plan_ref": ref,
            "ready": True,
            "expires_in_s": TTL,
            "writes": ["new_blend"],
            "execute": resolved["execute"],
            "members": resolved["members"],
            "impact": resolved["impact"],
            "edit": resolved.get("edit"),
            "drivers": resolved["drivers"],
            "motion_targets": list(resolved["motions"]),
            "sources": resolved["sources"],
            "reused": sorted(set(resolved["configs"]) - set(resolved["execute"])),
        }

    def export_plan(self, args):
        """为已发布的绑定生成独立 FBX 导出计划

        args 含 artifact_ref, engine, final_pose 等导出参数
        返回 计划引用与姿态抽样信息
        """
        path, manifest = published(self.store, args["artifact_ref"])
        proof = manifest["proof"]
        if proof["plan"]["target"] != "rig":
            raise Fault("RIG_REQUIRED", "Build and verify a rig first")
        data = worker(
            self.blender,
            self.store.root / uid(),
            {
                "action": "export_plan",
                "build_id": proof["plan"].get("build_id"),
                "file": str(path),
                "asset_refs": proof["asset_refs"],
                "arguments": args,
            },
        )
        ref = self.store.put(
            "plan", {"delivery": "fbx", "arguments": args, "files": data["files"]}, TTL
        )
        return {
            "plan_ref": ref,
            "ready": True,
            "expires_in_s": TTL,
            "writes": sorted(data["files"]),
            "pose_samples": {k: len(v.get("sample_frames", ())) for k, v in data["files"].items()},
        }

    def _animation_input(self, args):
        """解析整段动画审阅的输入路径与资产引用

        args 含 artifact_ref, 或 snapshot_ref 与 asset_refs
        返回 (输入路径与摘要, 资产引用列表)
        """
        if "artifact_ref" in args:
            if "snapshot_ref" in args or "asset_refs" in args:
                raise Fault(
                    "INVALID_PARAMETER",
                    "Choose either artifact_ref or snapshot_ref with asset_refs",
                )
            path, model = published(self.store, args["artifact_ref"])
            return {"path": str(path), "hash": model["result"]["content_sha256"]}, model["proof"][
                "asset_refs"
            ]
        if not {"snapshot_ref", "asset_refs"} <= args.keys():
            raise Fault("INVALID_PARAMETER", "Provide artifact_ref or snapshot_ref with asset_refs")
        snap = args["snapshot_ref"]
        entry = self.store.get("snapshot", snap)
        allowed = {a["asset_ref"] for a in read(self.store.root / snap / "result.json")["assets"]}
        if not allowed.issuperset(args["asset_refs"]):
            raise Fault("UNKNOWN_REFERENCE", "Asset outside the inspected snapshot")
        return entry, args["asset_refs"]

    def animation_plan(self, args):
        """规划整段多视角审阅, 估算磁盘占用并拒绝超过容量

        args 含审阅输入, subject, views, start, end, resolution 等
        返回 计划引用与时间线说明
        """
        source, refs = self._animation_input(args)
        if digest(Path(source["path"])) != source["hash"]:
            raise Fault("SNAPSHOT_STALE", "Input changed, inspect again")
        request = {
            "asset_refs": refs,
            "subject": args.get("subject", "fragments"),
            "include_colliders": args.get("include_colliders", False),
            "resolution": args.get("resolution", 512),
            "views": args.get("views", ["front", "right", "top", "iso"]),
        }
        request.update({key: args[key] for key in ("start", "end") if key in args})
        resolved = worker(
            self.blender,
            self.store.root / uid(),
            {"action": "animation_plan", "file": source["path"], **request},
        )
        timeline = resolved["timeline"]
        # 容量按未压缩 RGBA 和少量清单开销估算, 不在后台悄悄跳帧
        reserve = (
            timeline["images"] * (timeline["resolution"] ** 2 * 4 + 16384)
            + Path(source["path"]).stat().st_size
        )
        if reserve > shutil.disk_usage(self.store.root).free:
            raise Fault("BUDGET_EXCEEDED", "Reduce frame range or resolution")
        plan = {"delivery": "animation", "input": source, "request": request, **resolved}
        ref = self.store.put("plan", plan, TTL)
        return {
            "plan_ref": ref,
            "ready": True,
            "expires_in_s": TTL,
            "writes": ["png_sequence", "viewer", "report"],
            "asset_refs": refs,
            "timeline": timeline,
            "estimated_bytes": reserve,
        }

    def frame(self, args):
        """按帧号与视角取回已发布审阅的图片和实测数据

        args 含 job_ref, frame 与 view
        返回 图片与帧明细字典
        """
        ref = args["job_ref"]
        row = self.store.job(job_ref=ref)
        folder = self.store.root / ref
        name = frame_file(args["frame"], args["view"])
        result = decode(row["result"]) if row["result"] else {}
        if row["state"] == "failed" and result.get("diagnostic_hash"):
            evidence = folder / "diagnostics.json"
            data = _verified_json(evidence, result["diagnostic_hash"])
            details = data["frames"].get(name)
            if details is None:
                raise Fault("INVALID_PARAMETER", "Unknown diagnostic frame")
            return self._image(
                folder / "compute" / name,
                {**data["samples"][str(args["frame"])], **details, "image_status": "diagnostic"},
            )
        if row["state"] != "succeeded" or not result.get("timeline"):
            raise Fault("NOT_PUBLISHED", "Animation review has not been published")
        intent = read(folder / "publish_intent.json")
        manifest = folder / "published" / "manifest.json"
        key = f"frames/{name}"
        if key not in intent["files"]:
            raise Fault("INVALID_PARAMETER", "Frame or angle is outside this review")
        data = _verified_json(manifest, intent["manifest"])
        path = manifest.parent / "frames" / name
        details = {**data["samples"][str(args["frame"])], **data["frames"][name]}
        if details["sha256"] != intent["files"][key]:
            raise Fault("CONTENT_CHANGED", "Frame manifest changed")
        return self._image(path, {**details, "image_status": "verified"})

    def view(self, args):
        """对已发布作品在指定帧与视角生成单张预览图

        args 含 artifact_ref, frame 与 view
        返回 图片与预览数据字典
        """
        path, data = published(self.store, args["artifact_ref"])
        proof = data["proof"]
        simulation = proof["plan"]["configs"].get("simulation", {})
        first, limit = simulation.get("frame_start", 0), simulation.get("frame_end", 10000)
        if not first <= args["frame"] <= limit:
            raise Fault("INVALID_PARAMETER", f"Expected frames within {first}..{limit}")
        folder = self.store.root / uid()
        result = worker(
            self.blender,
            folder,
            {
                "action": "preview",
                "file": str(path),
                "asset_refs": proof["asset_refs"],
                "frame": args["frame"],
                "view": args["view"],
            },
        )
        return self._image(folder / "view.png", result)

    @staticmethod
    def _image(path, result):
        """读取并校验预览图片, 包装为 MCP 图片内容返回

        path 图片路径
        result 预览或帧明细字典
        返回 含 image 字段的结果字典
        """
        if not path.is_file():
            raise Fault("CONTENT_CHANGED", "Image missing")
        png = path.read_bytes()
        if "sha256" in result and hashlib.sha256(png).hexdigest() != result["sha256"]:
            raise Fault("CONTENT_CHANGED", "Image changed")
        if not png.startswith(b"\x89PNG\r\n\x1a\n") or len(png) > 3_000_000:
            raise Fault("INVALID_IMAGE", "Preview unavailable")
        return {
            **result,
            "image": {
                "type": "image",
                "mimeType": "image/png",
                "data": base64.b64encode(png).decode("ascii"),
            },
        }

    def compare(self, args):
        """比较两份已发布成果的同口径计数差异, 要求同源同帧同目标

        args 含 left 与 right 成果引用
        返回 左右计数与右减左差值字典
        """
        left, right = (published(self.store, args[key])[1] for key in ("left", "right"))
        if not left["proof"]["plan"].get("build_id") or not right["proof"]["plan"].get("build_id"):
            raise Fault("INCOMPARABLE", "Missing build identity")
        if left["input_hash"] != right["input_hash"] or any(
            left["proof"]["plan"][k] != right["proof"]["plan"][k]
            for k in ("sources", "frame", "build_id", "target")
        ):
            raise Fault("INCOMPARABLE", "Require same source, frame, build and target")

        def metrics(item):
            """汇总一份成果中有效分母的计数型观测"""
            counts = {}
            for o in item["result"]["observations"]:
                if o["unit"] == "count" and o["checked"] == o["total"] > 0:
                    counts[o["metric"]] = counts.get(o["metric"], 0) + o["value"]
            return counts

        a, b = metrics(left), metrics(right)
        return {
            "left": a,
            "right": b,
            "right_minus_left": {k: b[k] - a[k] for k in sorted(a.keys() & b.keys())},
        }

    def submit(self, args):
        """受理或复用一次作业提交, 并在新作业时启动监督进程

        args 含 plan_ref 或 artifact_ref 与 request_key
        返回 作业引用与当前状态
        """
        # 调用者可能从未收到前一次受理响应, 不能把回收死进程的责任留给它
        if previous := self.store.active():
            reconcile(self.store, previous)
        ref, new = self.store.accept(args)
        if new:
            try:
                launch(self.store, ref, self.blender)
            except OSError:
                self.store.finish(
                    ref,
                    {
                        "job_ref": ref,
                        "job_state": "failed",
                        "publication": "none",
                        "execution": "failed",
                        "verification": "not_run",
                        "errors": [{"code": "LAUNCH_FAILED"}],
                    },
                )
        row = self.store.job(job_ref=ref)
        return {"job_ref": ref, "job_state": row["state"], "next": "qd_job", "poll_after_ms": 1000}

    def verify(self, args):
        """为已发布成果创建一个独立复核作业

        args 含 artifact_ref, request_key 与可选 check_profile
        返回 作业引用与当前状态
        """
        ref = args["artifact_ref"]
        try:
            row = self.store.job(job_ref=ref)
        except Fault as error:
            if error.code == "UNKNOWN_JOB":
                raise Fault(
                    "NOT_PUBLISHED",
                    "qd_verify requires an artifact_ref from a successful published job",
                ) from error
            raise
        if row["state"] != "succeeded" or not row["plan"]:
            raise Fault(
                "NOT_PUBLISHED",
                "qd_verify requires an artifact_ref from a successful published job",
            )
        try:
            published(self.store, ref)
        except Fault as error:
            if error.code in {"NOT_MODEL", "CONTENT_CHANGED"}:
                raise Fault(
                    "NOT_PUBLISHED",
                    "qd_verify requires an artifact_ref from a successful published job",
                ) from error
            raise
        request = {**args, "check_profile": args.get("check_profile", "full")}
        return self.submit(request)

    def cancel(self, args):
        """请求取消尚未发布的作业

        args 含 job_ref
        返回 取消受理结果
        """
        ref = args["job_ref"]
        self.store.phase(ref, "cancel_requested")
        return {"job_ref": ref, "job_state": "cancel_requested", "cancel_accepted": True}

    def query(self, args):
        """查询作业状态, 终态变更清单或翻页展开证据

        args 含 job_ref 或 request_key; 可选 evidence_ref 与 cursor
        返回 作业状态或证据页字典
        """
        row = self.store.job(job_ref=args.get("job_ref"), request_key=args.get("request_key"))
        row = reconcile(self.store, row)
        ref = row["id"]
        if "evidence_ref" in args:
            if (
                not row["result"]
                or decode(row["result"]).get("evidence_ref") != args["evidence_ref"]
            ):
                raise Fault("INVALID_REFERENCE", "Evidence does not belong to this result")
            return self._evidence(ref, args)
        if "cursor" in args:
            raise Fault("INVALID_CURSOR", "Missing evidence_ref")
        if row["result"]:
            result = decode(row["result"])
            if row["state"] == "cancelled":
                return {"job_ref": ref, "job_state": "cancelled", "publication": "none"}
            if row["state"] == "succeeded" and result.get("publication") == "published":
                from .runtime import checked_manifest

                checked_manifest(self.store, ref)
            return result
        info = {"job_ref": ref, "job_state": row["state"], "poll_after_ms": 1000}
        phase = "verify" if row["state"] == "verifying" else "compute"
        progress = self.store.root / ref / phase / "events.jsonl"
        if progress.exists():
            with progress.open("rb") as stream:
                stream.seek(max(0, progress.stat().st_size - 4096))
                lines = stream.read().splitlines()
            for line in reversed(lines):
                try:
                    info["progress"] = decode(line)
                    break
                except ValueError:
                    continue
        return info

    def _evidence(self, ref, args):
        """校验证据归属与内容摘要后分页展开证据明细

        ref 作业引用
        args 含 evidence_ref 与可选 cursor
        返回 证据页字典
        """
        evidence = args["evidence_ref"]
        binding = self.store.get("evidence", evidence)
        if binding["job"] != ref:
            raise Fault("INVALID_REFERENCE", "Wrong job")
        offset = 0
        if "cursor" in args:
            page = self.store.get("cursor", args["cursor"])
            if page["kind"] != "evidence" or page["owner"] != evidence:
                raise Fault("INVALID_CURSOR", "Evidence changed")
            offset = page["offset"]
        facts = _verified_json(self.store.root / ref / "evidence.json", binding.get("sha256"))
        # 大段轨迹只展开当前页, 仍然核对全部原始字节
        rows = []
        total = 0
        for key, value in facts.items():
            if isinstance(value, dict) and "tracks" in value:
                if offset <= total < offset + 32:
                    rows.append(
                        {"probe": key, "detail": {k: v for k, v in value.items() if k != "tracks"}}
                    )
                total += 1
                value = value["tracks"]
            group = value if isinstance(value, list) else [value]
            for detail in group[max(0, offset - total) : max(0, offset + 32 - total)]:
                rows.append({"probe": key, "detail": detail})
            total += len(group)
        return {
            "job_ref": ref,
            "evidence_ref": evidence,
            **self._page("evidence", evidence, rows, offset, total=total),
        }


def register_file(workspace, path, blender):
    """由 Blender 操作员入口登记已保存文件并返回供 MCP 使用的不透明引用

    workspace 当前用户的 MCP 作业目录, path 已保存的 blend 路径, blender Blender 可执行文件
    成功返回含 input_ref 的字典; 文件不是可读 blend 时抛 Fault
    """
    return Service(Store(workspace), blender).register(path)
