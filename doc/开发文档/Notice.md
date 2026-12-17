# 开发注意事项

本文件记录当前尚未修复的缺陷、已解决问题的沉淀经验，以及开发期常用验证命令，全部条目均对照源码与实测结果编写。

## 适配层调用工具时如何保护现场

导出预检和正式写出都应调用 `GameExport.api.verification_targets`，按同一配置解析动作分段、帧偏移和文件名。通过 `sample_export` 取得写出前的期望姿态。它在工具内部临时切换待机动作，结束时恢复动作、槽位、整数帧和子帧。单帧求值函数 `sample_pose` 会改变时间，适合独立回读进程或由外层负责恢复现场的调用。

按帧审阅蒙皮使用 `Rig.api.skin_samples`。绑定内部会补查碎块出现帧，返回给审阅者时只保留请求范围内可见的帧。隐藏时没有可比顶点，不能把空结果解释为零误差。合并、验证和预览分色共用 `common.shards.FACE_SHARD_ATTRIBUTE`，网格内的属性名保持不变。

## 烘焙基线与独立验收

切换帧时，带动作的物体不能用单帧矩阵判断动画是否变化。面板只做不切帧的检查。后台核对碰撞时，先取起始帧前一帧，再按每个驱动的直接碰撞截止帧核对求值网格和世界矩阵。只请求后半段也要保留这段历史。点数一样仍可能换了面索引，遇到无法对应的拓扑应在扫掠前退出，由事务恢复临时刚体。

有七个完整通道也可能绑定到了别的碎块。保存动作前按路径记录求解姿态，绑定后记录实际槽位。Blender 曲线以单精度保存，比较前统一四元数符号和正负零。静止块没有动作，仍要检查静止矩阵。输入基线缺失时不允许从当前画面反推原始结果。

发布和取消由同一事务决定。取消结果只留下终态和发布状态，宿主查询时补充作业引用。证据摘要放入独立引用，读取后对同一份字节校验和解析。失败作业也可查已有证据，不需要创建伪发布目录。对照测试中的故障注入要使用本次构建的新模型，否则测试可能只命中旧基线缺失。

## 复现驱动与检查回放

在线碰撞与预编译驱动必须分开统计。预编译事件为空时，COLLIDER 仍可在烘焙中起动冻结碎块。用同一动画网格分别测试无角色、正常碰撞、接触前截止、关闭真实碰撞四种情况，不能用 affected=0 代替未知。扩散排期可能被直接命中取代，应在实际交接时记录来源和安全约束后的速度。触发帧保持当前位姿，下一帧才出现位移。

派生版本在已发布作品上继续计算。仅执行当前请求的 forces，避免重复创建上次添加的驱动。动作变更前先采集保护基线，重开后再核对驱动配置、关键帧和实际回放。分发包验证时清空 PYTHONPATH，在仓库外独立解压并检查导入位置。

同输入重新破碎会创建新的资产 ID。曾经用它拼接冲量随机种子，导致几何摘要、质量和驱动完全相同的两次构建出现不同轨迹。驱动预览、烘焙和碰撞代理现在共用 `shards.motion_key`，按碎块路径和静止世界质心区分随机流。跨资产查找仍须使用资产 ID。回归时从同一快照提交两份独立计划，使用不同 request_key，对比几何、质量和重开后的 playback.track_hash。同一请求键只会复用作业，无法验证重算。

逐帧求值会对缺失的中间关键帧插值。先核对动作槽和七个变换通道，再重开副本测量运动。检查连续画面时，镜头覆盖整段运动，独立回读进程使用求值顶点预测边界。比较帧号与视角全集、图片摘要和解码后的前景。相邻帧完全相同可能是延迟起动，不应单独判为漏帧。绑定切换前没有可比的碎块顶点，不能填入零误差。

## 一、遗留缺陷与已知行为

### 1. 重烘焙后的动作名会带 `.001` 后缀

- 位置：`source/tools/Simulation/core/bake.py` 的 `_write_results`、`_schedule_retirements` 与 `source/tools/Simulation/core/flight.py`。
- 现象：两阶段提交要求先建立新动作，提交之后再由 `StageTransaction` 的 `retire` 队列删除旧动作，重名时 Blender 会为新动作加上 `.001` 后缀。
- 处理原则：动作名只用于显示，下游一律通过资产上的模拟记录指针 `asset.sim_action(root)` 读取动作，不要按名称查找。

## 二、已修复问题与解决经验

以下问题已在代码中解决，保留记录以免重复踩坑：

| 问题 | 根因 | 修复方式与源码位置 |
| --- | --- | --- |
| 请求方断线后，新作业一直提示忙 | 只有按旧编号查询才会核对监督进程，未收到受理响应的客户端可能从未发出这次查询 | `host/service.py` 在新提交前核对当前占用。先检查启动宽限期、独占锁，再复读索引核对记录，持锁的活进程始终保留。专项检查覆盖失联回收、存活拒绝及同键重发 |
| 不同构建的同名配方可能误用旧结果 | 只看 Blender 版本字符串无法发现同版本代码或 Blender 构建发生变化 | `source/blender/jobs.py` 结合 Blender 构建哈希、扩展清单与 Python 源码内容冻结 build_id。重开、更新和导出遇到不一致会拒绝，不自动丢弃旧版的编辑记录 |
| 同一源单独切割和加入批次后形状不同 | 排序只固定物体处理顺序，先处理的其他物体仍会消耗共享的随机流 | `MeshFracture/core/pipeline.py` 默认逐源创建随机流。单源与增加一个排序更早的网格两种方式，实测 12 块几何摘要逐块一致。显式注入 rng 时仍由调用者决定随机流的范围 |
| 碎块中分重编号后重烘焙报 Array length mismatch | Blender 会记住原动作的槽标识。两块碎块被自动选中同一个槽，第二块批量写入时曲线上已经有 9 帧，新增后变成 18 帧 | `Simulation/core/keys.py:_assign_track` 对交接动作和成果动作显式创建独立槽。复用原失败请求检查 13 块对应 13 个槽，每条通道均为 9 帧 |
| 编辑时固定标记消失 | 回退到破碎阶段会调用物理清理，而清理会清空手动固定状态 | `MeshFracture/api.py:_prepare_edit` 保存、恢复手工固定集合，确保后编辑能按父块标记继承 |
| 缩小后起动受阻采样变稀 | 世界位移和局部半径混用，负缩放也可能使半径符号错误 | `Simulation/core/blocking.py` 的扫掠与采样统一使用最大绝对缩放，整数格相邻就终止二分。仍有粗采样上限，不保证连续碰撞检测 |
| 多资产更新使用第一个配置 | 旧共享批次只读取了首个资产的配方 | `domain/graph.py` 先冻结每个成员的配方，再检查共同批次一致性。先分组，后写入 |
| 原地换根后仍持旧集合 | 同一资产 ID 可绑定到新的数据块 | `framework/pipeline.py` 在破碎生成器返回时重新按稳定 ID 绑定并检查成员集合 |
| 零蒙皮样本可能得到零误差 | 缺失来源映射的网格被跳过 | `Rig/core/check.py` 逐个验证应有顶点覆盖、范围和重复，按世界坐标实测，失败不能报告零误差 |
| 检查图写出成功但全是灰色 | 设置视口颜色不改变 Cycles 的着色节点 | `blender/preview.py` 写入 Principled BSDF 的 Base Color，检查实际 PNG 内容，不能只判文件存在 |
| 监督进程失联或发布后响应丢失 | 磁盘改名与索引提交之间可能中断 | `host/runtime.py` 与 `host/storage.py` 使用独占锁和发布意图核对，按实际文件摘要恢复，禁止自动重复计算 |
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

## 分层与验收观测约束

- `tools/*/tool.py` 不能导入 `blender.observations` 之类适配层模块：观测采集器随工具放在 `tools/<Tool>/observations.py`，运行期由 `application.review.assemble(specs, graph_builder)` 统一装配。
- `Scope` 位于 `application.review`，`fragment_ref` 位于 `common.asset`，模拟记录解析 `contacts/scheduled` 位于 `common.status`，避免工具声明层反向依赖块适配层。
- `physics_status(root, scene)` 的 `scene` 为必选参数，面板、管线阶段与烘焙前置校验统一核对刚体世界成员关系，不能再用无场景调用产生不同结论。
- `ProductGraph`/`StageSpec` 注册阶段拒绝重名、缺失依赖、环、自动产物依赖显式产物、空观测与缺失判据；磁盘副作用由 `auto_update=False` 显式声明。
- Pipeline 的几何验收逻辑放在 `tools/Pipeline/api.py` 的 `inspect_geometry`，交互层只负责调用与报告，保持与其它工具一致的 `api.py`/`interaction.py` 分层。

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
