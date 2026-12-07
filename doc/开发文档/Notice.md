# 开发注意事项

本文件记录开发与审核中解决过的难题、可复现的验证方法，以及已确认但尚未修复的缺陷。
每条都给出依据（代码位置或实测结果），不写未经验证的推测。

## 一、已确认的缺陷（尚未修复）

### 1. 弹道求交用局部坐标，源物体不在原点时命中全错

- 弹道驱动的入口点、通道、出口点与停深全部错位。
- `common/planning.py:109` 用 `BVHTree.FromObject(source, depsgraph)` 建树，
  它返回的是源物体的**局部坐标**；`planning.py:144-155` 却用世界坐标的路径点做 `ray_cast`。
  同一个函数的失败分支（`planning.py:112-114`）用 `world @ vertex.co` 建世界坐标树，两个分支坐标系不一致。
- 实测（Blender 5.2.2，立方体放在世界 x=5）：世界射线从 (-10,0,0) 沿 +X 射出，
  `FromObject` 命中 (-1,0,0)（局部坐标），正确世界坐标应为 (4,0,0)。
  沿世界路径求全部穿越点得到 x=-1 与 x=1，正确应为 x=4 与 x=6。
  源物体被 `hide_set` 隐藏后 `FromObject` 仍然成功且仍是局部坐标；
  只有 `hide_viewport=True` 时才抛 `ValueError` 走世界坐标分支。
- `tests/blender/verify_dynamics.py` 的弹道用例源物体在原点且变换为单位矩阵，所以测试没发现这个问题。
- 修复可以用 `source.matrix_world.inverted()` 把世界射线换到局部，或两个分支统一用 `FromPolygons([world @ v])`。
- 验证脚本 `tmp/script/probe_bvh_space.py` 把源物体放在非原点后比对穿越点。

### 2. 关闭"锐边"与"断面顶点组"后碎块没有 `qd_interior` 面属性

- 绑定构建的断面盒投影静默失效（读不到属性就跳过，不报错）。
- `tools/MeshFracture/settings.py:527-533` 的 `uses_interior` 是两项的"或"，
  `pipeline.py:199-200` 只在 `finishes_interior` 为真时调用 `interior.finish_interior`，
  而 `qd_interior` 的唯一写入点是 `interior.py:37-46`。
- 实测（Blender 5.2.2，立方体 8 种子）：默认参数下属性存在且断面面数正确；
  两项都关时 8 块碎块全部没有该属性；只关锐边时同样全部缺失；只关断面顶点组时正常。
  保留布尔修改器（`use_debug_bool`）时也不写。
- 文档与实现不符：`doc/开发文档/Architecture.md` 的资产契约表把 `qd_interior` 写成网格破碎总是写入。
  部件转碎块与按 UV 岛拆分（`interior.finish_original`）确实总是写，只有切割路径会漏。
- 验证脚本 `tmp/script/probe_qd_interior.py`。

### 3. 物理修订号在移除后重置，模拟状态可能误报"输入未变"

- `tools/Physics/core/apply.py:195` 的 `rev` 在上一次记录的基础上加一，
  `apply.py:291` 移除物理时清空记录。移除后重新应用，`rev` 又从 1 开始。
  `common/status.py:216` 只比较 `rev` 是否相等。
- 复现步骤：应用物理（rev 1）→ 烘焙 → 移除物理 → 改材料后重新应用（rev 仍是 1）
  → 驱动与环境签名未变时 `simulation_status` 返回"输入未变"，但质量与摩擦已经变了。
- 修复可以让 `rev` 用不清空的单调递增计数，或在移除时保留旧 `rev`。

### 4. 提交阶段的删除不在写前快照里

- 模拟烘焙：`tools/Simulation/core/bake.py:410-421` 删除旧成果动作与旧绑定，
  这两步不在 `result` 快照里。多资产烘焙时删到一半出错，已删的旧成果无法恢复。
- 绑定构建：`tools/Rig/core/build.py:603-619` 先删旧导出集合再改名，
  失败时 `log.undo` 只会把记录恢复到"指向已删除的集合"。
- 修复可以把删除登记成可撤回的动作，或整体移到 `committed` 置真之后。

### 5. 环境刚体签名覆盖不全

- `common/status.py:139-146` 的环境签名只含名字、`matrix_basis`、刚体类型、碰撞形状、
  质量、摩擦、弹性，不含 `rigid_body.enabled` 与 `kinematic`，也不含网格几何。
- 改这两个开关会改变碰撞与"是否为墙"的判定，但成果不会显示已过期。
- 另一处与文档不符：`doc/开发文档/Architecture.md` 写"签名里的浮点数按 1e-6 量化"，
  但 `status.py:144-145` 把质量、摩擦、弹性直接放进 f-string，没有走 `quantize`。

### 6. 起动受阻判定与文档的出入

- 墙的判据：`tools/Simulation/core/blocking.py:305-314` 只检查 `not obj.rigid_body.kinematic`，
  不看物体上是否挂了动作。带动画数据但没开"动画"开关的被动刚体仍算墙。
- 采样步长：`blocking.py:492` 用 `geometry.radius * STEP_RATIO`，`radius` 是局部长度，
  没有乘物体缩放。物体缩放小于 1 时采样比设计更粗，可能漏掉薄墙。
- 常量与注释矛盾：`blocking.py:39-40` 的注释要求 `MAX_STEPS` 不大于 `GRID / 2 ** REFINE`（= 8），
  但 `MAX_STEPS = 16`。二分后仍落在整数格上，只是精度低于注释声称的水平。

### 7. 重烘焙的动作名会带 `.001` 后缀

- `bake.py:320` 先用 `bpy.data.actions.new(RESULT_PREFIX + root.name)` 建新动作，
  旧动作到 `bake.py:414-418` 才删。Blender 遇同名会自动加后缀。
  `tools/Simulation/core/flight.py` 的飞行动画同样。
- 名字只用于显示，功能不受影响；下游应按资产上的模拟记录取动作，不要按名字猜。

### 8. `reset` 阶段 API 不校验资产

- `tools/Simulation/api.py:55-63` 只 `busy.ensure_idle()`，
  没有调用 `asset.validate`（`bake` 在 `session.py:80`、`add_ground` 在 `ground.py:119` 都有）。
- 脚本直接传入被复制的资产根集合或格式未知的集合时不会报错。

### 9. 复合形状的子物体刚体被无条件改写

- `tools/Physics/core/apply.py:225` 无条件调用 `_build_parts`，
  `_build_parts`（`apply.py:150-168`）对所有直接网格子物体建立刚体数据并把碰撞形状改成凸包，
  不管碎块自己的 `collision_shape` 是不是复合。
- 凸包或网格模式下也会给子物体造刚体；移除物理时（`apply.py:288-289`）会把它们一起删掉，
  撤回时也不恢复它们原本是否在刚体世界里。

### 10. 嵌套深度判定把开放曲面也计入遮挡

- `common/hollow.py:87-98` 的 `_enclosed` 只排除自己（`owner[face] != index`），
  没有排除不封闭的块。`reversed_faces`（`hollow.py:126-128`）只保证"不封闭的块自己不翻转"。
- 模型里混有额外开放面片时，嵌套深度的奇偶可能被改变，选错要翻转的封闭曲面。
  文档已按实际行为改写。

### 11. 零缩放的驱动会命中全场景或崩溃

- `common/drivers.py:674` 对奇异矩阵用 `inverted_safe()`，得到零矩阵；
  `common/impulse.py:451` 的 `u` 恒为 0，`falloff_factor(0, ...)` 返回 1，作用范围退化为整个场景。
  区域同理（`impulse.py:516-525`）。
- 崩溃路径：`impulse.py:281-290` 的 `_basis` 里 `normalize(cross(...))` 返回 `None`，
  随后 `cross(direction, None)` 抛 `TypeError`。推力轴为零向量且锥角大于 0 时触发，旋涡同理。

### 12. 基准脚本的帧范围与文档不符

- `scripts/bench_pipeline.py:62` 把场景帧范围设为 1 到 60，
  但 `bench_pipeline.py:75` 调用 `bake(bpy.context, [root], {})` 用的是默认参数
  （`tools/Simulation/settings.py:23/33/43`：`use_scene_range=False`、第 0 到 90 帧），
  实际烘焙 91 帧，而 `bench_pipeline.py:82` 按 `FRAMES = 60` 换算每帧耗时。
- `doc/使用说明/Simulation.md` 的耗时表无法用该脚本直接复现。

## 二、验证方法与经验

### 用真实 Blender 验证 BVH 与数据层行为

`BVHTree.FromObject(object, depsgraph)` 返回局部坐标，这是弹道缺陷的根因。
写探针时要注意：源物体被 `hide_set` 隐藏后 `FromObject` 仍然成功，
只有 `hide_viewport=True` 才会抛 `ValueError`，两种隐藏方式的行为不同。

### `new_from_object` 的 `preserve_all_data_layers`

`tools/Rig/core/seamless.py:120,182` 没有传 `preserve_all_data_layers=True`，
而 `tools/Rig/core/swap.py:120-121` 传了。实测（Blender 5.2.2）两种写法结果完全相同：
UV 层、颜色属性与自定义属性都没有丢失，带修改器时也一样。
所以这处不一致目前没有实际影响，不必当作缺陷处理。

### 单元测试守卫的漏网情形

`tests/unit/test_guards.py` 的分层检查只处理 `ast.Import` 与 `ast.ImportFrom`：

- `from source import framework` 记录到的模块名是 `source`，`startswith("source.framework")` 不匹配，逃过检查；
- `importlib.import_module("source.tools.X")` 与 `__import__` 完全不被记录；
- 契约键只查 `ast.Constant`，`"_" + "qd_asset"` 这类拼接可以绕过。

函数内的延迟 `import` 仍会被 `ast.walk` 捕获。当前代码没有违规，
但守卫规则本身比它声称的弱。

### 注释规范的现状

`AGENTS.md` 要求重要代码有简洁的中文注释，句末不加句号、不写行尾注释、写在代码上一行。
实测 `source/` 下 1632 行注释：纯中文 1385 行，纯英文 0 行，含中文标点 0 处，以句号结尾 0 处。
现状符合规范。

### 跑测试与检查的命令

```powershell
# 单元测试（uv 在本机报 trampoline 错误时，直接用虚拟环境里的解释器）
.\.venv\Scripts\python.exe -m pytest -q

# ruff
uv run ruff format .
uv run ruff check --fix .
uv run ruff check .

# 后台 Blender 探针
& 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe' -b --factory-startup --python-exit-code 1 --python tmp\script\probe_bvh_space.py
```

导入插件模块时要把仓库根目录加入 `sys.path`（以 `source` 为包根），
只加 `source/` 会报 `attempted relative import beyond top-level package`。
