# 开发注意事项

本文件记录当前尚未修复的缺陷、已解决问题的沉淀经验，以及开发期常用验证命令，全部条目均对照源码与实测结果编写。

## 一、遗留缺陷与已知行为

### 1. 起动受阻判定的采样步长未乘物体缩放

- 位置：`source/tools/Simulation/core/blocking.py` 的 `Walls._scan`（`wanted = ceil(reach / max(geometry.radius * STEP_RATIO, 1e-6))`）。
- 问题：`geometry.radius` 是局部坐标下的半径，没有乘以 `max(matrix.to_scale())`。当物体缩放远小于 1 时，粗采样步长比设计更粗，快速起动的碎块可能跨过薄墙。
- 补充：`MAX_STEPS = 16`、`GRID = 64` 时粗段宽为 4 格，经 `REFINE = 3` 次整数二分（`4 -> 2 -> 1 -> 0`）后，第 3 次二分与前一次落在同一整数格，实际分辨率为 1 格，与 `MAX_STEPS = 8` 相同。

### 2. 重烘焙后的动作名会带 `.001` 后缀

- 位置：`source/tools/Simulation/core/bake.py` 的 `_write_results`、`_schedule_retirements` 与 `source/tools/Simulation/core/flight.py`。
- 现象：两阶段提交要求先建立新动作，提交之后再由 `StageTransaction` 的 `retire` 队列删除旧动作，重名时 Blender 会为新动作加上 `.001` 后缀。
- 处理原则：动作名只用于显示，下游一律通过资产上的模拟记录指针 `asset.sim_action(root)` 读取动作，不要按名称查找。

## 二、已修复问题与解决经验

以下问题已在代码中解决，保留记录以避免重复踩坑：

| 问题 | 根因 | 修复方式与源码位置 |
| --- | --- | --- |
| 弹道求交在源物体不在原点时错位 | `BVHTree.FromObject` 返回局部坐标，而路径点是世界坐标，失败回退分支又用世界坐标 | 两个分支统一改用 `geometry.world_tree(mesh, world)` 构建世界坐标树（`source/common/planning.py` `_source_tree`） |
| 关闭锐边与断面顶点组后缺少 `qd_interior` 面属性 | `finishes_interior` 曾依赖两项开关的“或”，关闭后跳过断面收尾 | `finishes_interior` 改为直接跟随 `bakes_booleans`，烘焙布尔结果时总是写入 `qd_interior`（`source/tools/MeshFracture/settings.py`、`core/interior.py`） |
| 移除物理后重新应用导致修订号回退为 1 | `rev` 曾基于可被清空的 `_qd_physics` 记录递增，重应用后与旧模拟记录撞号 | 在根集合增加只增不减的 `_qd_physics_rev` 计数器，移除物理时不清空（`source/common/asset.py` `next_physics_rev`） |
| 提交阶段删除旧成果不在事务回滚保护内 | 曾在提交前直接删除旧动作与旧导出集合，中途失败无法回滚 | 统一收口到 `StageTransaction` 的 `retire` 队列，仅在提交成功后执行淘汰并隔离异常；绑定构建提交前先用 `_yield_names` 让出最终名字（`source/common/transaction.py`、`bake.py`、`Rig/core/build.py`） |
| 环境刚体签名漏掉开关且浮点未量化 | 未包含 `enabled` 与 `kinematic`，且直接格式化浮点数 | 补入两个开关，所有浮点统一走 `drivers.quantize`（`source/common/status.py` `environment_signature`） |
| `reset` 阶段 API 未校验资产 | 未调用 `asset.validate`，传入副本或未知格式集合不会报错 | 在 `source/tools/Simulation/core/reset.py` 入口补上 `asset.validate(roots)` |
| 非复合形状时仍改写子物体刚体 | 无条件对直接网格子物体建立凸包刚体，移除时一并删除 | 限定仅 `collision_shape == "COMPOUND"` 时处理子物体，且移除时按各资产实际生效碰撞形状操作（`source/tools/Physics/core/apply.py`） |
| 嵌套深度判定把开放曲面计入遮挡 | `_enclosed` 仅排除自身，未排除不封闭的连通块 | 过滤条件增加 `closed[owner[face]]`（`source/common/hollow.py` `_enclosed`） |
| 零缩放驱动退化为全场景覆盖或崩溃 | 奇异矩阵用 `inverted_safe()` 得到零矩阵，归一化距离恒为 0，叉积得到零向量 | `snapshot()` 检测作用空间行列式 `<= DEGENERATE_DETERMINANT` 时直接抛 `DriverError`（`source/common/drivers.py`） |
| 基准脚本实际烘焙 91 帧却按 60 帧折算 | 调用 `bake` 传空配置使用了默认 0 到 90 帧 | 显式传入 `{"frame_start": 0, "frame_end": FRAMES - 1}`（`scripts/bench_pipeline.py`） |
| 存盘重开后配方中 `set` 与 `bool` 校验失败 | Blender IDProperty 不支持 `set` 或字符串数组，且可能将 `bool` 退化为 `int`；`Schema.validate` 严格校验类型 | 资产与源物体上的阶段配方统一转为 Schema 数据形态后以 JSON 字符串持久化在 `_qd_recipes` 中（`source/common/asset.py` `set_recipe` / `all_recipes`） |

## 三、开发验证经验

### BVH 与物体隐藏状态

- `BVHTree.FromObject(obj, depsgraph)` 返回局部坐标，需要世界坐标求交时应先把顶点变换到世界坐标再调用 `BVHTree.FromPolygons`（项目已封装 `common.geometry.world_tree`）。
- `obj.hide_set(True)`（视口眼睛图标隐藏）不影响依赖图求值，`obj.hide_viewport = True`（全局停用视口）会使求值网格不可用，退回原始网格时要保证两条路径坐标系一致。

### `new_from_object` 的数据层保留

`source/tools/Rig/core/seamless.py` 调用 `bpy.data.meshes.new_from_object(evaluated)` 时未传 `preserve_all_data_layers=True`，`swap.py` 传了。Blender 5.2.2 实测两种写法均完整保留 UV 层、颜色属性与自定义属性，含修改器时一致，无需额外统一。

### 单元测试守卫的范围边界

`tests/unit/test_guards.py` 通过 AST 检查分层方向与 `_qd_` 契约键：
- 已覆盖 `import`、`from ... import ...`（包括 `from source import framework`）以及 `importlib.import_module` / `__import__` 的字符串字面量参数。
- 契约键检查依赖 `ast.Constant`，通过字符串拼接构造 `_qd_` 键或动态拼装模块名仍需靠人工代码审阅把关。

### 常用检查与测试命令

```powershell
# 单元测试（若 uv 遇到本机 trampoline 问题，可直接调用虚拟环境解释器）
.\.venv\Scripts\python.exe -m pytest -q

# 代码格式化与检查
uv run ruff format .
uv run ruff check --fix .
uv run ruff check .

# 全套测试（单元测试 + 后台与界面 Blender 测试）
.\.venv\Scripts\python.exe scripts/run_tests.py 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe'

# 运行单个临时探针脚本（仓库根目录加入 sys.path，以 source 为包根）
& 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe' -b --factory-startup --python-exit-code 1 --python tmp\script\probe.py
```

在临时脚本中导入插件模块时，要把仓库根目录加入 `sys.path` 并从 `source.` 导入；只把 `source/` 加入 `sys.path` 会触发 `attempted relative import beyond top-level package`。
