"""工作区内的受信输入和作业索引, SQLite 事务只覆盖受理、取消和发布决策"""

import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from .contracts import Fault

ACTIVE = ("accepted", "running", "verifying", "cancel_requested", "unknown")
TTL = 900


def uid():
    return uuid.uuid4().hex


def encode(value):
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")
    )


def _object(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate key")
    return data


def decode(text):
    value = json.loads(text, object_pairs_hook=_object)
    # JSON 解析器默认会接受 NaN 和溢出为无穷的浮点数
    encode(value)
    return value


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def save(path, data):
    """同目录写完再替换内部记录, 避免读者见到半份 JSON"""
    temp = path.with_name(uid() + ".tmp")
    with temp.open("x", encoding="utf-8") as stream:
        stream.write(encode(data))
        stream.flush()
        os.fsync(stream.fileno())
    temp.replace(path)


def read(path):
    return decode(path.read_text(encoding="utf-8"))


class Store:
    """每个私有工作区只服务一个本地安全主体, Agent 只接收不透明引用"""

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.transaction() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS refs(id TEXT PRIMARY KEY, kind TEXT, data TEXT, expires REAL)"
            )
            db.execute("""CREATE TABLE IF NOT EXISTS jobs(
              id TEXT PRIMARY KEY, request_key TEXT UNIQUE, intent TEXT, plan TEXT UNIQUE,
              state TEXT, updated REAL, result TEXT)""")

    @contextmanager
    def ownership(self, ref):
        """监督进程持有独占文件锁, 异常退出由操作系统释放, 不阻塞主索引查询"""
        folder = self.root / ref
        folder.mkdir(exist_ok=True)
        with closing(sqlite3.connect(folder / "owner.sqlite", timeout=0)) as lease:
            try:
                lease.execute("BEGIN EXCLUSIVE")
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode != sqlite3.SQLITE_BUSY:
                    raise
                yield False
                return
            yield True

    @contextmanager
    def transaction(self):
        with closing(sqlite3.connect(self.root / "catalog.sqlite", timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            yield db

    def put(self, kind, data, ttl=None):
        ref = uid()
        with self.transaction() as db:
            db.execute(
                "INSERT INTO refs VALUES(?,?,?,?)",
                (ref, kind, encode(data), time.time() + ttl if ttl else None),
            )
        return ref

    def get(self, kind, ref, *, accepted=False):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM refs WHERE kind=? AND id=?", (kind, ref)).fetchone()
        if not row:
            raise Fault("UNKNOWN_REFERENCE", kind)
        if not accepted and row["expires"] and row["expires"] <= time.time():
            raise Fault("SNAPSHOT_STALE", "Inspect and plan again")
        return decode(row["data"])

    def job(self, *, job_ref=None, request_key=None):
        if bool(job_ref) == bool(request_key):
            raise Fault("INVALID_PARAMETER", "Specify exactly one job_ref or request_key")
        with self.transaction() as db:
            row = db.execute(
                "SELECT * FROM jobs WHERE id=? OR request_key=?", (job_ref, request_key)
            ).fetchone()
        if not row:
            raise Fault("UNKNOWN_JOB", "Job not found")
        return dict(row)

    def active(self):
        """查询可能占用工作区的作业, 不在索引事务内等待文件锁"""
        with self.transaction() as db:
            row = db.execute("SELECT * FROM jobs WHERE state IN (?,?,?,?,?)", ACTIVE).fetchone()
        return dict(row) if row else None

    def accept(self, intent):
        """同键重试先查原记录, 已受理作业不再受计划有效期限制"""
        key = intent["request_key"]
        plan = intent.get("plan_ref")
        with self.transaction() as db:
            row = db.execute("SELECT * FROM jobs WHERE request_key=?", (key,)).fetchone()
            if row:
                if row["intent"] != encode(intent):
                    raise Fault("REQUEST_CONFLICT", "Request key already bound to another intent")
                return row["id"], False
            if plan:
                saved = db.execute(
                    "SELECT expires FROM refs WHERE kind='plan' AND id=?", (plan,)
                ).fetchone()
                if not saved or saved["expires"] <= time.time():
                    raise Fault("PLAN_STALE", "Inspect and plan again")
                if db.execute("SELECT id FROM jobs WHERE plan=?", (plan,)).fetchone():
                    raise Fault("PLAN_USED", "Use the original request key")
            if db.execute("SELECT id FROM jobs WHERE state IN (?,?,?,?,?)", ACTIVE).fetchone():
                raise Fault("BUSY", "Query the current job before submitting a new one")
            ref = uid()
            db.execute(
                "INSERT INTO jobs VALUES(?,?,?,?,?,?,NULL)",
                (ref, key, encode(intent), plan, "accepted", time.time()),
            )
            return ref, True

    def phase(self, ref, state):
        """取消与发布串行决策, 已接受取消时不能再进入下一阶段"""
        with self.transaction() as db:
            row = db.execute("SELECT state FROM jobs WHERE id=?", (ref,)).fetchone()
            if not row:
                raise Fault("UNKNOWN_JOB", "Job not found")
            current = row["state"]
            if state == "cancel_requested":
                if current not in ("accepted", "running", "verifying", "cancel_requested"):
                    raise Fault("TOO_LATE", "Job no longer cancellable")
                (self.root / ref).mkdir(exist_ok=True)
                (self.root / ref / "cancel").touch()
            elif current == "cancel_requested":
                raise Fault("CANCELLED", "Cancellation accepted")
            elif current not in ("accepted", "running"):
                raise Fault("JOB_STATE", "Unexpected process state")
            db.execute("UPDATE jobs SET state=?, updated=? WHERE id=?", (state, time.time(), ref))

    def finish(self, ref, result, staged=None):
        """发布成功和取消只能有一个赢家, 目录改名后崩溃须依据清单核对"""
        with self.transaction() as db:
            state = db.execute("SELECT state FROM jobs WHERE id=?", (ref,)).fetchone()[0]
            if state not in ACTIVE:
                return
            if state == "cancel_requested" and result["job_state"] != "unknown":
                result = {**result, "job_state": "cancelled", "publication": "none"}
                result.pop("artifact_ref", None)
                result.pop("files", None)
                if "state_delta" in result:
                    result["state_delta"]["scope"] = "isolated_candidate"
            elif staged:
                published = self.root / ref / "published"
                if published.exists():
                    raise Fault("OUTPUT_CONFLICT", "Output already exists")
                staged.rename(published)
            db.execute(
                "UPDATE jobs SET state=?,result=?,updated=? WHERE id=?",
                (result["job_state"], encode(result), time.time(), ref),
            )
