"""MCP 作业进程控制与发布, 任务之间不共享 Blender 模块或场景对象"""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from ..domain.intent import frame_file
from .contracts import Fault
from .storage import ACTIVE, digest, read, save, uid

ROOT = Path(__file__).resolve().parent
PACKAGE = ROOT.parent.name
PACKAGE_PARENT = ROOT.parent.parent
WORKER = ROOT.parent / "worker.py"
WINDOW_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
TIMEOUT = 900


def worker(blender, folder, request, *, deadline=None, timeout=TIMEOUT):
    """固定脚本路径, 关闭自动脚本, 将 Blender 输出与协议标准流分开"""
    folder.mkdir()
    save(folder / "request.json", request)
    command = [
        str(blender),
        "-b",
        "--factory-startup",
        "--disable-autoexec",
        "--python-exit-code",
        "1",
        "--python",
        str(WORKER),
        "--",
        str(folder),
    ]
    with (folder / "blender.log").open("wb") as log:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=WINDOW_FLAGS,
        )
        started = time.monotonic()
        try:
            while process.poll() is None:
                if time.monotonic() - started > timeout or (
                    deadline and time.monotonic() > deadline
                ):
                    raise Fault("TIMEOUT", "Worker exceeded the local budget")
                if (folder.parent / "cancel").exists():
                    raise Fault("CANCELLED", "Cancellation accepted")
                time.sleep(0.1)
        finally:
            if process.poll() is None:
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    if process.returncode or not (folder / "result.json").is_file():
        raise Fault("WORKER_FAILED", "Inspect the private worker log")
    result = read(folder / "result.json")
    if error := result.get("error"):
        raise Fault(error["code"], error["message"])
    return result


def launch(store, ref, blender):
    """监督进程独立于一次 RPC, 客户端断线不等于取消已受理的任务"""
    folder = store.root / ref
    folder.mkdir(exist_ok=True)
    command = [
        sys.executable,
        "-m",
        f"{PACKAGE}.mcp_server.supervisor",
        str(store.root),
        ref,
        str(blender),
    ]
    # 监督进程以模块方式启动, 需要包根目录的父目录在模块搜索路径里
    env = dict(os.environ)
    paths = [str(PACKAGE_PARENT), env.get("PYTHONPATH", "")]
    env["PYTHONPATH"] = os.pathsep.join(path for path in paths if path)
    with (folder / "supervisor.log").open("wb") as log:
        subprocess.Popen(
            command,
            cwd=PACKAGE_PARENT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=WINDOW_FLAGS,
            start_new_session=os.name != "nt",
        )


def _summary(store, ref, report, *, execution="succeeded"):
    """把验收报告整理为作业终态摘要, 并把证据摘要绑定到独立证据引用

    store 作业存储
    ref 作业引用
    report 验收报告, 含 verification, checks, observations 与 evidence
    execution 执行阶段结果
    返回 可写入作业索引的结果摘要字典
    """
    facts = {k: v for k, v in report.items() if k != "evidence"}
    # 运动是副本回放测量, 触发数来自烘焙记录, 二者不能相互代替
    for key, detail in report.get("evidence", {}).items():
        if key.split("/")[-1] == "playback" and isinstance(detail, dict) and "tracks" in detail:
            facts.setdefault("playback", {})[key] = {
                "moved": detail["moved"],
                "contact_count": detail["contact_count"],
                "first_move": min(
                    (r["first_move"] for r in detail["tracks"] if r["first_move"] is not None),
                    default=None,
                ),
                "track_hash": detail["track_hash"],
            }
    ok = report["verification"] == "passed"
    return {
        **facts,
        "job_ref": ref,
        "job_state": "succeeded" if ok else "failed",
        "execution": execution,
        "publication": "none",
        "evidence_ref": store.put(
            "evidence", {"job": ref, "sha256": digest(store.root / ref / "evidence.json")}
        ),
        "errors": [] if ok else [{"code": "VERIFICATION_FAILED", "retry": "inspect_first"}],
    }


def _verify(store, ref, blender, path, proof):
    """写进程已结束, 新进程独立加载磁盘文件并核验输入基线"""
    store.phase(ref, "verifying")
    report = worker(
        blender, store.root / ref / "verify", {"action": "verify", "file": str(path), **proof}
    )
    save(store.root / ref / "evidence.json", report["evidence"])
    return _summary(store, ref, report)


def _compute(store, ref, blender, plan):
    """执行普通模型作业: 复制输入, 计算候选, 独立重开验证并发布

    store 作业存储
    ref 作业引用
    blender Blender 可执行文件
    plan 已冻结的计划记录
    返回 无; 结果写入作业终态
    """
    folder = store.root / ref
    source = Path(plan["input"]["path"])
    if digest(source) != plan["input"]["hash"]:
        raise Fault("PLAN_STALE", "Input changed, inspect again")
    # 计算前复制到隔离目录并重新核对, 不让 Blender 打开原始工作文件
    snapshot = folder / "input.blend"
    shutil.copyfile(source, snapshot)
    if digest(snapshot) != plan["input"]["hash"]:
        raise Fault("PLAN_STALE", "Input changed during copy")
    store.phase(ref, "running")
    revision = uid()
    result = worker(
        blender,
        folder / "compute",
        {
            "action": "execute",
            "file": str(snapshot),
            "plan": plan["resolved"],
            "arguments": plan["arguments"],
            "revision_ref": revision,
            "parent_revision": plan.get("parent_revision"),
        },
    )
    if result["report"]["verification"] != "passed":
        save(folder / "evidence.json", result["report"]["evidence"])
        store.finish(ref, _summary(store, ref, result["report"]))
        return
    proof = {
        "revision_ref": revision,
        "plan": plan["resolved"],
        "asset_refs": result["asset_refs"],
        "fingerprints": result["fingerprints"],
        "baseline": result["baseline"],
    }
    candidate = folder / "compute" / "candidate.blend"
    before = digest(candidate)
    summary = _verify(store, ref, blender, candidate, proof)
    if summary["job_state"] != "succeeded":
        store.finish(ref, summary)
        return
    if digest(source) != plan["input"]["hash"] or digest(candidate) != before:
        raise Fault("CONTENT_CHANGED", "Input or candidate changed during verification")
    _publish(store, ref, plan, candidate, summary, proof, before)


def _publish(store, ref, plan, candidate, summary, proof, before):
    """普通计算和选定的实验结果都必须经过同一发布门槛"""
    folder = store.root / ref
    staged = folder / "staged"
    staged.mkdir()
    candidate.rename(staged / "model.blend")
    summary.update(
        artifact_ref=ref,
        revision_ref=proof["revision_ref"],
        parent_revision=plan.get("parent_revision"),
        executed=plan["resolved"]["execute"],
        publication="published",
        content_sha256=before,
        asset_refs=proof["asset_refs"],
    )
    summary["state_delta"].update(scope="published_copy", input_digest_unchanged=True)
    save(
        staged / "manifest.json",
        {
            "input_hash": plan.get("origin", plan["input"]["hash"]),
            "proof": proof,
            "result": summary,
            "arguments": {
                k: v for k, v in plan["arguments"].items() if k not in {"parent", "edit"}
            },
        },
    )
    save(
        folder / "publish_intent.json",
        {"manifest": digest(staged / "manifest.json"), "hash": before},
    )
    store.finish(ref, summary, staged)


def checked_manifest(store, ref):
    """清单内容与文件集合一起核对, 防止重名替换或遗漏了部分交付"""
    folder = store.root / ref
    manifest = folder / "published" / "manifest.json"
    if not manifest.is_file() or not (folder / "publish_intent.json").is_file():
        raise Fault("NOT_PUBLISHED", "A published artifact is required")
    intent = read(folder / "publish_intent.json")
    hashes = intent["files"] if "files" in intent else {"model.blend": intent["hash"]}
    present = {
        path.relative_to(manifest.parent).as_posix()
        for path in manifest.parent.rglob("*")
        if path.is_file()
    }
    if (
        present != {*hashes, "manifest.json"}
        or digest(manifest) != intent["manifest"]
        or any(
            not (manifest.parent / name).is_file() or digest(manifest.parent / name) != expected
            for name, expected in hashes.items()
        )
    ):
        raise Fault("CONTENT_CHANGED", "Published files changed")
    return read(manifest)


def reconcile(store, row):
    """持锁核对进程丢失窗口, 只恢复可证明的发布, 不重复执行"""
    ref = row["id"]
    if row["state"] not in ACTIVE or time.time() - row["updated"] < 30:
        return row
    with store.ownership(ref) as acquired:
        if not acquired:
            return row
        current = store.job(job_ref=ref)
        if current["state"] not in ACTIVE or current["updated"] != row["updated"]:
            return current
        if (store.root / ref / "published").exists():
            # 改名已完成但 SQLite 事务尚未提交, 只信任经摘要核对的完整清单
            result = checked_manifest(store, ref)["result"]
            if result["job_ref"] != ref or result["verification"] != "passed":
                raise Fault("OUTCOME_UNKNOWN", "Publication requires reconciliation")
        else:
            result = {
                "job_ref": ref,
                "job_state": "failed",
                "execution": "unknown",
                "publication": "none",
                "verification": "inconclusive",
                "errors": [{"code": "SUPERVISOR_LOST"}],
            }
        store.finish(ref, result)
        return store.job(job_ref=ref)


def published(store, ref):
    """核对已发布清单与文件后返回模型路径和清单

    store 作业存储
    ref 成果引用
    返回 (model.blend 路径, 清单字典)
    """
    data = checked_manifest(store, ref)
    if "proof" not in data:
        raise Fault("NOT_MODEL", "Expected a published blend")
    return store.root / ref / "published" / "model.blend", data


def _export(store, ref, blender, plan):
    """独立交付分支, 严格按预检清单写入并逐个回读"""
    store.phase(ref, "running")
    folder = store.root / ref
    path, manifest = published(store, plan["arguments"]["artifact_ref"])
    exported = worker(
        blender,
        folder / "compute",
        {
            "action": "export",
            "build_id": manifest["proof"]["plan"].get("build_id"),
            "file": str(path),
            "asset_refs": manifest["proof"]["asset_refs"],
            "files": plan["files"],
            "arguments": plan["arguments"],
        },
    )
    staged = folder / "compute" / "fbx"
    hashes = {p.name: digest(p) for p in staged.iterdir()}
    if set(hashes) != plan["files"].keys():
        raise Fault("OUTPUT_CONFLICT", "Unexpected FBX files")
    store.phase(ref, "verifying")
    report = worker(
        blender,
        folder / "verify",
        {
            "action": "readback",
            "samples": exported["samples"],
            "files": plan["files"],
            "build_id": manifest["proof"]["plan"].get("build_id"),
        },
    )
    save(folder / "evidence.json", report["evidence"])
    result = _summary(store, ref, report)
    if result["verification"] != "passed":
        store.finish(ref, result)
        return
    if hashes != {p.name: digest(p) for p in staged.iterdir()}:
        raise Fault("CONTENT_CHANGED", "FBX changed during verification")
    result.update(publication="published", files=hashes)
    save(staged / "manifest.json", {"result": result})
    save(
        folder / "publish_intent.json",
        {"manifest": digest(staged / "manifest.json"), "files": hashes},
    )
    store.finish(ref, result, staged)


def _trial(store, ref, blender, plan, limit, deadline):
    """每份候选独立计算、重开和打分, 不允许直接发布到模型目录"""
    base = store.root / ref
    args = {**plan["arguments"], "seed_limit": limit}
    resolved = {
        **plan["resolved"],
        "configs": {
            "fracture": {**plan["resolved"]["configs"]["fracture"], "first_cut_seeds": limit}
        },
    }
    folder = base / f"trial-{limit}"
    revision = uid()
    computed = worker(
        blender,
        folder,
        {
            "action": "execute",
            "file": str(base / "input.blend"),
            "plan": resolved,
            "arguments": args,
            "revision_ref": revision,
        },
        deadline=deadline,
    )
    if computed["report"]["verification"] != "passed":
        return {"limit": limit, "eligible": False, "checks": computed["report"]["checks"]}
    path = folder / "candidate.blend"
    before = digest(path)
    proof = {
        "revision_ref": revision,
        "plan": resolved,
        "asset_refs": computed["asset_refs"],
        "fingerprints": computed["fingerprints"],
        "baseline": computed["baseline"],
    }
    verified = worker(
        blender,
        base / f"review-{limit}",
        {"action": "verify", "file": str(path), **proof},
        deadline=deadline,
    )
    metrics = {o["metric"]: o["value"] for o in verified["observations"]}
    n = metrics["valid_fragments"]
    criteria = plan["criteria"]
    eligible = (
        verified["verification"] == "passed"
        and criteria["minimum"] <= n <= criteria["maximum"]
        and before == digest(path)
    )
    entry = {
        "limit": limit,
        "eligible": eligible,
        "fragments": n,
        "triangles": metrics["triangles"],
        "checks": verified["checks"],
    }
    if eligible:
        entry["candidate_ref"] = store.put(
            "trial",
            {
                "job": ref,
                "proof": proof,
                "input": plan["input"],
                "arguments": args,
                "hash": before,
                "criteria": criteria,
            },
        )
    return entry


def _experiment(store, ref, blender, plan):
    """在时间预算内依次运行多个候选, 只暂存不发布

    store 作业存储
    ref 作业引用
    blender Blender 可执行文件
    plan 试验计划
    返回 无; 结果写入作业终态
    """
    store.phase(ref, "running")
    folder = store.root / ref
    snapshot = folder / "input.blend"
    shutil.copyfile(plan["input"]["path"], snapshot)
    if digest(snapshot) != plan["input"]["hash"]:
        raise Fault("PLAN_STALE", "Input changed before experiment")
    deadline = time.monotonic() + 180
    trials = []
    for limit in plan["criteria"]["limits"]:
        if time.monotonic() >= deadline:
            raise Fault("TIMEOUT", "Trial budget exhausted")
        try:
            trials.append(_trial(store, ref, blender, plan, limit, deadline))
        except Fault as error:
            if error.code in ("TIMEOUT", "CANCELLED", "PLAN_STALE", "WORKER_FAILED"):
                raise
            trials.append({"limit": limit, "eligible": False, "error": error.response()})
        save(folder / "evidence.json", {"trials": trials})
    candidates = [row for row in trials if row["eligible"]]
    best = min(candidates, key=lambda x: (x["triangles"], x["limit"]), default={})
    store.finish(
        ref,
        {
            "job_ref": ref,
            "job_state": "succeeded" if best else "failed",
            "execution": "succeeded",
            "verification": "passed" if best else "failed",
            "publication": "staged" if best else "none",
            "recommended": best.get("candidate_ref"),
            "trials": trials,
            "errors": [] if best else [{"code": "NO_ELIGIBLE_CANDIDATE"}],
            "evidence_ref": store.put(
                "evidence", {"job": ref, "sha256": digest(store.root / ref / "evidence.json")}
            ),
        },
    )


def _select(store, ref, blender, plan):
    """把试验中选定的候选重新验收后按普通发布流程交付

    store 作业存储
    ref 作业引用
    blender Blender 可执行文件
    plan 选定计划
    返回 无; 结果写入作业终态
    """
    selected = plan["selected"]
    proof = selected["proof"]
    source = selected["input"]
    limit = selected["arguments"]["seed_limit"]
    candidate = store.root / ref / "chosen.blend"
    shutil.copyfile(store.root / selected["job"] / f"trial-{limit}" / "candidate.blend", candidate)
    if digest(candidate) != selected["hash"] or digest(Path(source["path"])) != source["hash"]:
        raise Fault("CONTENT_CHANGED", "Input or trial changed")
    summary = _verify(store, ref, blender, candidate, proof)
    count = summary["state_delta"]["fragments"]
    constraints = selected["criteria"]
    if (
        not constraints["minimum"] <= count <= constraints["maximum"]
        or summary["verification"] != "passed"
    ):
        raise Fault("VERIFICATION_FAILED", "Selected trial no longer eligible")
    if digest(candidate) != selected["hash"] or digest(Path(source["path"])) != source["hash"]:
        raise Fault("CONTENT_CHANGED", "Content changed during review")
    frozen = {
        "input": source,
        "arguments": selected["arguments"],
        "resolved": {**proof["plan"], "execute": []},
    }
    _publish(store, ref, frozen, candidate, summary, proof, selected["hash"])


def _animation_files(folder, timeline):
    """按请求推导应交付的完整笛卡尔积, 不用渲染进程的成功计数代替盘点"""
    expected = {
        frame_file(f, v)
        for f in range(timeline["start"], timeline["end"] + 1)
        for v in timeline["views"]
    }
    if {p.name for p in folder.glob("*.png")} != expected:
        raise Fault("INCOMPLETE_ANIMATION", "Missing or unexpected frame files")
    return {name: digest(folder / name) for name in expected}


def _animation_report(store, ref, plan, rows, files, cameras, samples):
    """每个目标都需有一次唯一且内容一致的回读, 静止画面只提示不当作错误"""
    timeline = plan["timeline"]
    frames = {frame_file(row["frame"], row["view"]): row for row in rows}
    if len(rows) != len(files) or {k: r["sha256"] for k, r in frames.items()} != files:
        raise Fault("INCOMPLETE_ANIMATION", "Readback coverage or digest mismatch")
    failures = [r for r in rows if r["issues"]]
    by_frame = {r["frame"]: r for r in samples.values()}
    if set(by_frame) != {r["frame"] for r in rows}:
        raise Fault("INCOMPLETE_ANIMATION", "Frame measurements missing")
    if len(by_frame) != timeline["frames"] or len(rows) != timeline["images"]:
        raise Fault("INCOMPLETE_ANIMATION", "Expected every frame and angle")
    # 切换前的原模型没有碎块映射, 单列为不可比, 不能由另一资产的成功覆盖
    coverage = {
        key: {"expected": 0, "checked": 0, "vertices": 0} for key in timeline.get("skin_first", {})
    }
    skin_frames = 0
    for frame, row in by_frame.items():
        for key, counts in coverage.items():
            start = timeline["skin_first"][key]
            if start is not None and frame < start:
                continue
            counts["expected"] += 1
            matches = [r for r in row["skin"] if r["asset_ref"] == key and r["vertices"] > 0]
            if len(matches) != 1:
                raise Fault("INCOMPLETE_ANIMATION", f"Missing skin coverage for {key} at {frame}")
            counts["checked"] += 1
            counts["vertices"] += matches[0]["vertices"]
        skin_frames += bool(coverage) and len(row["skin"]) == len(coverage)
    verdict = "failed" if failures else "passed"
    save(store.root / ref / "evidence.json", {"frames": rows, "samples": list(samples.values())})
    result = _summary(
        store,
        ref,
        {
            "timeline": timeline,
            "motion_frames": len(by_frame),
            "contact_frames": [f for f, r in by_frame.items() if r["contacts"]]
            if all(r["contacts"] is not None for r in by_frame.values())
            else None,
            "skin_frames": skin_frames,
            "skin_coverage": coverage,
            "projection_scope": "combined_silhouette",
            "maximum_skin_error_bu": max(
                (m["error_bu"] for row in by_frame.values() for m in row["skin"]), default=None
            ),
            "cameras": cameras,
            "verification": verdict,
            "checks": [
                {
                    "code": "FRAME_COVERAGE",
                    "expected": timeline["images"],
                    "actual": len(rows),
                    "status": "passed",
                },
                {"code": "VISIBLE_PROJECTION", "failed": len(failures), "status": verdict},
            ],
            "first_issues": [
                {"frame": r["frame"], "view": r["view"], "issues": r["issues"]}
                for r in failures[:10]
            ],
            "identical_to_previous": sum(r["unchanged_pixels"] for r in rows),
        },
    )
    return result, frames


def _animation(store, ref, blender, plan):
    """一次加载逐帧渲染, 另一个进程从冻结输入重建投影并回读全部图像"""
    folder = store.root / ref
    source = Path(plan["input"]["path"])
    snapshot = folder / "input.blend"
    store.phase(ref, "running")
    shutil.copyfile(source, snapshot)
    if digest(snapshot) != plan["input"]["hash"]:
        raise Fault("PLAN_STALE", "Animation input changed")
    timeline = plan["timeline"]
    request = {
        **plan["request"],
        "file": str(snapshot),
        "timeline": timeline,
        "build_id": plan["build_id"],
    }
    timeout = max(TIMEOUT, 20 * timeline["images"])
    compute = folder / "compute"
    rendered = worker(blender, compute, {**request, "action": "animation"}, timeout=timeout)
    files = _animation_files(compute, timeline)
    store.phase(ref, "verifying")
    proof = worker(
        blender,
        folder / "verify",
        {**request, **rendered, "action": "verify_animation"},
        timeout=timeout,
    )
    result, frames = _animation_report(
        store, ref, plan, proof["images"], files, rendered["cameras"], proof["samples"]
    )
    if result["verification"] != "passed":
        # 失败帧只能按已校验的帧号取作诊断, 不创建可用的交付目录
        save(folder / "diagnostics.json", {"frames": frames, "samples": proof["samples"]})
        result["diagnostic_hash"] = digest(folder / "diagnostics.json")
        store.finish(ref, result)
        return
    if (
        digest(source) != plan["input"]["hash"]
        or digest(snapshot) != plan["input"]["hash"]
        or files != _animation_files(compute, timeline)
    ):
        raise Fault("CONTENT_CHANGED", "Source or frames changed during readback")
    staged = folder / "staged"
    staged.mkdir()
    frames_dir = staged / "frames"
    frames_dir.mkdir()
    for name in files:
        (compute / name).rename(frames_dir / name)
    # 离线查看器只内嵌有界数值与白名单视角, 不插入文件里的用户文本
    from .storage import encode

    template = Path(__file__).with_name("viewer.html").read_text(encoding="utf-8")
    metrics = {
        row["frame"]: [
            row["motion"]["displaced"],
            row["motion"]["shards"],
            row["motion"]["max_distance_bu"],
            max((m["error_bu"] for m in row["skin"]), default=None),
            [sum(c["kind"] == kind for c in row["contacts"]) for kind in ("direct", "wave")]
            if row["contacts"] is not None
            else None,
            len(row["scheduled"]) if row["scheduled"] is not None else None,
        ]
        for row in proof["samples"].values()
    }
    (staged / "index.html").write_text(
        template.replace("/*TIMELINE*/", encode({**timeline, "metrics": metrics})), encoding="utf-8"
    )
    files = {f"frames/{name}": expected for name, expected in files.items()}
    files["index.html"] = digest(staged / "index.html")
    result.update(publication="published", viewer="index.html")
    save(
        staged / "manifest.json",
        {
            "frames": frames,
            "samples": proof["samples"],
            "result": result,
            "input_hash": plan["input"]["hash"],
            "build_id": plan["build_id"],
            "asset_refs": plan["request"]["asset_refs"],
        },
    )
    save(
        folder / "publish_intent.json",
        {"manifest": digest(staged / "manifest.json"), "files": files},
    )
    store.finish(ref, result, staged)


def supervise(store, ref, blender):
    """监督进程主循环: 按计划类型执行一次作业, 异常也写入终态

    store 作业存储
    ref 作业引用
    blender Blender 可执行文件
    返回 无
    """
    try:
        job = store.job(job_ref=ref)
        if job["plan"]:
            # 有效期只限制首次受理, 不能在执行中途令计划失效
            plan = store.get("plan", job["plan"], accepted=True)
            action = {
                "fbx": _export,
                "animation": _animation,
                "experiment": _experiment,
                "select": _select,
                "model": _compute,
            }[plan.get("delivery", "model")]
            action(store, ref, blender, plan)
        else:
            from .storage import decode

            intent = decode(job["intent"])
            path, manifest = published(store, intent["artifact_ref"])
            proof = manifest["proof"]
            if intent.get("check_profile", "full") == "fracture_basic":
                proof["plan"]["target"] = "fracture"
            summary = _verify(store, ref, blender, path, proof)
            store.finish(ref, summary)
    except Exception as error:
        import traceback

        traceback.print_exc()
        failed = error.response() if isinstance(error, Fault) else {"code": "INTERNAL_ERROR"}
        uncertain = (store.root / ref / "published").exists()
        store.finish(
            ref,
            {
                "job_ref": ref,
                "job_state": "unknown" if uncertain else "failed",
                "execution": "unknown" if uncertain else "failed",
                "verification": "inconclusive",
                "publication": "unknown" if uncertain else "none",
                "errors": [failed],
            },
        )
