"""唯一的任务服务, CLI 和 MCP 共用相同输入检查、权限与结果"""

import base64
import shutil
from pathlib import Path

from source.domain.intent import frame_file

from .contracts import Fault, builtins_for
from .runtime import launch, published, reconcile, worker
from .storage import TTL, decode, digest, read, uid


class Service:
    def __init__(self, store, blender):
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
        return [tool.definition() for _, tool in sorted(self.tools.items())]

    def call(self, name, args):
        if name not in self.tools:
            raise Fault("UNKNOWN_TOOL", str(name))
        return self.tools[name].invoke(args)

    def register(self, path):
        """只给本地操作员的命令, 不在工具清单里暴露路径登记能力"""
        path = Path(path).resolve(strict=True)
        if path.suffix.lower() != ".blend" or not path.is_file():
            raise Fault("INVALID_INPUT", "Expected a trusted local blend file")
        return {"input_ref": self.store.put("input", {"path": str(path)})}

    def _page(self, kind, owner, values, offset=0):
        end = offset + 32
        token = None
        if end < len(values):
            token = self.store.put("cursor", {"kind": kind, "owner": owner, "offset": end}, TTL)
        return {"items": values[offset:end], "total": len(values), "next_cursor": token}

    def inspect(self, args):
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
        result = self._page("sources", snap, data.pop("sources"), offset)
        return {
            **data,
            "snapshot_ref": snap,
            "expires_in_s": TTL,
            "sources": result["items"],
            "total": result["total"],
            "next_cursor": result["next_cursor"],
        }

    def _resolve(self, args):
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
        row = self.store.job(job_ref=args["job_ref"])
        if row["state"] != "succeeded" or decode(row["result"])["publication"] != "staged":
            raise Fault("NOT_STAGED", "A completed experiment is required")
        selected = self.store.get("trial", args["candidate_ref"])
        if selected["job"] != row["id"]:
            raise Fault("INVALID_REFERENCE", "Candidate belongs to another experiment")
        ref = self.store.put("plan", {"delivery": "select", "selected": selected}, TTL)
        return {"ready": True, "plan_ref": ref, "expires_in_s": TTL, "writes": ["new_blend"]}

    def plan(self, args):
        frozen = self._resolve(args)
        resolved = frozen["resolved"]
        plan = self.store.put("plan", frozen, TTL)
        return {
            "ready": True,
            "plan_ref": plan,
            "build_id": resolved["build_id"],
            "execute": resolved["execute"],
            "sources": resolved["sources"],
            "checks": resolved["checks"],
            "expires_in_s": TTL,
            "writes": ["new_blend"],
            "code": "OK",
            "message": f"{resolved['sources']} -> {resolved['target']}, new copy only",
        }

    def preview_motion(self, args):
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
        return self.update_plan(
            {
                "artifact_ref": args["artifact_ref"],
                "edit": {"operation": args["operation"], "fragments": args["fragments"]},
            }
        )

    def update_plan(self, args):
        path, parent = published(self.store, args["artifact_ref"])
        arguments = {
            **parent["arguments"],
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
            "edit": resolved.get("edit"),
            "sources": resolved["sources"],
            "reused": sorted(set(resolved["configs"]) - set(resolved["execute"])),
        }

    def export_plan(self, args):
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
        }

    def _animation_input(self, args):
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
        source, refs = self._animation_input(args)
        if digest(Path(source["path"])) != source["hash"]:
            raise Fault("SNAPSHOT_STALE", "Input changed, inspect again")
        request = {
            "asset_refs": refs,
            "subject": args.get("subject", "fragments"),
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
        ref = args["job_ref"]
        row = self.store.job(job_ref=ref)
        folder = self.store.root / ref
        name = frame_file(args["frame"], args["view"])
        result = decode(row["result"]) if row["result"] else {}
        if row["state"] == "failed" and result.get("diagnostic_hash"):
            evidence = folder / "diagnostics.json"
            if not evidence.is_file() or digest(evidence) != result["diagnostic_hash"]:
                raise Fault("CONTENT_CHANGED", "Diagnostics changed")
            details = read(evidence).get(name)
            if details is None:
                raise Fault("INVALID_PARAMETER", "Unknown diagnostic frame")
            return self._image(folder / "compute" / name, {**details, "image_status": "diagnostic"})
        if row["state"] != "succeeded" or not result.get("timeline"):
            raise Fault("NOT_PUBLISHED", "Animation review has not been published")
        intent = read(folder / "publish_intent.json")
        manifest = folder / "published" / "manifest.json"
        if name not in intent["files"]:
            raise Fault("INVALID_PARAMETER", "Frame or angle is outside this review")
        if not manifest.is_file() or digest(manifest) != intent["manifest"]:
            raise Fault("CONTENT_CHANGED", "Animation manifest changed")
        path = manifest.parent / name
        if not path.is_file() or digest(path) != intent["files"][name]:
            raise Fault("CONTENT_CHANGED", "Frame changed or missing")
        details = read(manifest)["frames"][name]
        return self._image(path, {**details, "image_status": "verified"})

    def view(self, args):
        path, data = published(self.store, args["artifact_ref"])
        proof = data["proof"]
        limit = proof["plan"]["configs"].get("simulation", {}).get("frame_end", 10000)
        if args["frame"] > limit:
            raise Fault("INVALID_PARAMETER", f"Last frame: {limit}")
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
        import hashlib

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
        left, right = (published(self.store, args[key])[1] for key in ("left", "right"))
        if not left["proof"]["plan"].get("build_id") or not right["proof"]["plan"].get("build_id"):
            raise Fault("INCOMPARABLE", "Missing build identity")
        if left["input_hash"] != right["input_hash"] or any(
            left["proof"]["plan"][k] != right["proof"]["plan"][k]
            for k in ("sources", "frame", "build_id", "target")
        ):
            raise Fault("INCOMPARABLE", "Require same source, frame, build and target")

        def metrics(item):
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
        row = self.store.job(job_ref=args["artifact_ref"])
        if row["state"] != "succeeded" or not row["plan"]:
            raise Fault("NOT_PUBLISHED", "A published model is required")
        published(self.store, args["artifact_ref"])
        return self.submit(args)

    def cancel(self, args):
        ref = args["job_ref"]
        self.store.phase(ref, "cancel_requested")
        return {"job_ref": ref, "job_state": "cancel_requested", "cancel_accepted": True}

    def query(self, args):
        row = self.store.job(job_ref=args.get("job_ref"), request_key=args.get("request_key"))
        row = reconcile(self.store, row)
        ref = row["id"]
        if "evidence_ref" in args:
            return self._evidence(ref, args)
        if "cursor" in args:
            raise Fault("INVALID_CURSOR", "Missing evidence_ref")
        if row["result"]:
            result = decode(row["result"])
            if result.get("artifact_ref"):
                published(self.store, ref)
            elif result.get("files") or result.get("viewer"):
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
        evidence = args["evidence_ref"]
        if self.store.get("evidence", evidence)["job"] != ref:
            raise Fault("INVALID_REFERENCE", "Wrong job")
        offset = 0
        if "cursor" in args:
            page = self.store.get("cursor", args["cursor"])
            if page["kind"] != "evidence" or page["owner"] != evidence:
                raise Fault("INVALID_CURSOR", "Evidence changed")
            offset = page["offset"]
        facts = read(self.store.root / ref / "evidence.json")
        rows = []
        for key, value in facts.items():
            if isinstance(value, dict) and "tracks" in value:
                rows.append(
                    {"probe": key, "detail": {k: v for k, v in value.items() if k != "tracks"}}
                )
                value = value["tracks"]
            for detail in value if isinstance(value, list) else [value]:
                rows.append({"probe": key, "detail": detail})
        return {
            "job_ref": ref,
            "evidence_ref": evidence,
            **self._page("evidence", evidence, rows, offset),
        }
