"""统一事务原语 - 管线各阶段共用的两阶段事务, 创建账本与写前快照

StageTransaction 将一次阶段执行涉及的全部现场改动划分为四条清晰轨道:
    1. scratch   临时现场改动 (刚体世界临时参数, 视图层选择, 当前帧, 临时隔离), 退出时必然撤回
    2. mutations 对已有持久数据的改动 (资产记录, 碎块动画与位姿), 仅未提交时逆序撤回
    3. ledger    本次新建数据块与待删缓存 (ObjectLedger), 仅未提交时精确回收
    4. retire    旧数据淘汰清理队列, 仅提交成功后安全执行, 单步失败不影响已提交的新成果
"""

import traceback

import bpy


def run_all(steps):
    """依次执行收尾步骤; 单步失败只打印堆栈, 不中断其余步骤, 也不覆盖调用方正在处理的原异常

    steps 无参函数序列, 按顺序执行
    """
    for step in steps:
        try:
            step()
        except Exception:
            traceback.print_exc()


def _plain(value):
    """把属性原值转成撤回时能原样写回的安全副本

    矩阵, 向量等可复制的值取副本, 避免被后续写入覆盖;
    Blender 数据块 (网格, 动作等) 保存引用本身, 不能调用它们的 copy 新建数据块
    value 属性当前的值
    返回 可以安全保存的值
    """
    if isinstance(value, bpy.types.ID):
        return value
    # 依次尝试字典, 列表, 通用复制三种转换, 都没有时说明是不可变的基本类型
    for method in ("to_dict", "to_list", "copy"):
        convert = getattr(value, method, None)
        if callable(convert):
            return convert()
    return value


class MutationLog:
    """写前快照 - 改动已有数据之前记下原值, 撤回时按相反顺序恢复"""

    def __init__(self):
        """初始化撤回动作列表"""
        self.undos = []

    def set(self, owner, attribute, value):
        """记下 owner 的属性原值后写入新值

        owner 持有属性的对象
        attribute 属性名
        value 要写入的新值
        """
        old = _plain(getattr(owner, attribute))
        self.undos.append(lambda: setattr(owner, attribute, old))
        setattr(owner, attribute, value)

    def add(self, undo):
        """登记一个自定义的撤回动作, 用于集合成员或矩阵平移等非单属性改动

        undo 无参的撤回函数
        """
        self.undos.append(undo)

    def undo(self):
        """逆序执行全部撤回动作; 单项失败不跳过其余项, 最后抛出第一个错误"""
        failures = []
        for undo in reversed(self.undos):
            try:
                undo()
            except Exception as error:
                traceback.print_exc()
                failures.append(error)
        self.undos.clear()
        if failures:
            raise failures[0]


class ObjectLedger:
    """新建数据账本 - 只记录本次显式创建的数据块与待删缓存, 未提交时精确回收"""

    def __init__(self):
        """初始化按 bpy.data 集合名分类的登记表与待删队列"""
        # 材质排在最后: 先回收引用它的物体与网格, 材质才会变为零用户
        self.ids = {
            "objects": [],
            "meshes": [],
            "armatures": [],
            "collections": [],
            "actions": [],
            "materials": [],
        }
        # 已取消链接的废弃数据, 等 flush 时一次批量删除
        self.graveyard = []

    def track(self, kind, item):
        """登记本次创建的数据并原样返回, 便于写成 item = ledger.track(...)

        kind 数据块类别, 取 ids 里的键之一
        item 刚创建的数据块
        返回 item 本身
        """
        self.ids[kind].append(item)
        return item

    def bury(self, *items):
        """登记待删数据, 调用方须先取消链接

        items 要批量删除的数据块
        """
        self.graveyard.extend(items)

    def flush(self):
        """一次批量删除全部待删数据, 已失效的引用跳过"""
        alive = []
        for item in self.graveyard:
            try:
                _ = item.name
            except ReferenceError:
                continue
            alive.append(item)
        if alive:
            bpy.data.batch_remove(alive)
        self.graveyard.clear()

    def _rollback_graveyard(self):
        """回收待删队列里的数据; 返回失败时的第一个异常"""
        failures = []
        for item in self.graveyard:
            try:
                _ = item.name
            except ReferenceError:
                continue
            try:
                bpy.data.batch_remove([item])
            except Exception as error:
                traceback.print_exc()
                failures.append(error)
        self.graveyard.clear()
        return failures[0] if failures else None

    def rollback(self):
        """删除本次登记创建的全部数据; 已被替换或删除的项跳过, 全部尝试后抛出第一个错误"""
        first = self._rollback_graveyard()
        failures = [] if first is None else [first]
        # 按类别顺序逆序删除: 先删物体, 再删无用户网格/骨架/材质与空集合
        for kind, items in self.ids.items():
            if not items:
                continue
            data = getattr(bpy.data, kind)
            for item in reversed(items):
                try:
                    if data.get(item.name) != item:
                        continue
                    if kind in {"objects", "actions"}:
                        data.remove(item, do_unlink=True)
                    elif (kind in {"meshes", "armatures", "materials"} and item.users == 0) or (
                        kind == "collections" and not item.objects and not item.children
                    ):
                        data.remove(item)
                except ReferenceError:
                    continue
                except Exception as error:
                    traceback.print_exc()
                    failures.append(error)
        if failures:
            raise failures[0]


class StageTransaction:
    """统一两阶段事务 - 协调临时现场, 持久改动, 新建数据与提交后旧数据淘汰"""

    def __init__(self):
        """初始化四条事务轨道与提交标记"""
        # 临时现场改动: 无论成败退出时都撤回
        self.scratch = MutationLog()
        # 持久数据改动: 仅未提交时撤回
        self.mutations = MutationLog()
        # 新建数据账本: 仅未提交时回收
        self.ledger = ObjectLedger()
        # 提交后淘汰清理步骤: 仅提交成功后执行
        self._retirements = []
        # 提交状态标记
        self.committed = False

    def track(self, kind, item):
        """把新建数据登记到账本并返回对象本身

        kind 数据块类别
        item 新建数据块
        返回 item 本身
        """
        return self.ledger.track(kind, item)

    def bury(self, *items):
        """登记已取消链接的待删数据

        items 待删数据块
        """
        self.ledger.bury(*items)

    def flush(self):
        """立即批量删除待删队列里的数据"""
        self.ledger.flush()

    def retire(self, step):
        """登记提交成功后的旧数据淘汰清理动作

        step 无参清理函数, 仅在 commit 之后执行
        """
        self._retirements.append(step)

    def commit(self):
        """标记本次事务已提交; 退出时保留持久改动与新建数据, 并执行淘汰清理队列"""
        self.committed = True

    def finish(self):
        """执行事务收尾: 未提交时撤回持久改动并回收新建数据, 必然还原临时现场, 提交后执行淘汰队列"""
        steps = [] if self.committed else [self.mutations.undo, self.ledger.rollback]
        steps.append(self.scratch.undo)
        if self.committed:
            steps.extend(self._retirements)
        run_all(steps)
        self._retirements.clear()

    def __enter__(self):
        """进入事务上下文

        返回 事务对象自身
        """
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback):
        """退出事务上下文并统一收尾; 不吞掉异常"""
        self.finish()
        return False
