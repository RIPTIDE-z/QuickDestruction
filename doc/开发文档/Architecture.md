# 架构与接口

后台执行、观测与扩展入口见[产物插件与作业宿主](产物插件与作业宿主.md)。

## 分层

```text
source/
  domain/            纯 Python 产物图、意图与验收规则
  application/       观测作用域, 验收器装配与证据报告
  blender/           场景快照、工作进程用例、动画与导出回读
  worker.py          独立进程入口
  __init__.py        扩展入口，延迟导入装配模块
  registration.py    工具清单、场景参数组与挂载参数组生成、阶段与框架算子注册、翻译合并与逆序清理
  framework/         工具与阶段契约、统一管线调度、通用预设、面板与算子基类、参数绘制、可取消模态长任务
  common/            跨工具复用的纯计算、事务与数据契约
  tools/<Tool>/      业务工具，一个工具一个包
```

```mermaid
flowchart TB
    subgraph tools
        PL[Pipeline 管线总览]
        MF[MeshFracture 网格破碎]
        PH[Physics 物理设置]
        DR[Drivers 破坏驱动]
        SI[Simulation 模拟烘焙]
        RG[Rig 绑定构建]
        GE[GameExport 游戏导出]
    end
    subgraph framework
        F[contract, pipeline, ui, operators, presets, longtask]
    end
    subgraph common
        C1[asset, shards: 资产与碎块契约]
        C2[drivers, impulse, ballistics, planning: 驱动与计划]
        C3[status, busy: 状态与运行锁]
        C4[rigidbody, geometry, hollow, names, transaction, schema ...]
    end
    subgraph domain
        D1[graph, evidence, intent]
    end
    subgraph application
        A1[review: Scope, Reviewer, assemble]
    end
    framework --> common --> domain
    tools --> framework
    tools --> common
    tools --> application
    tools --> domain
    blender --> common
    blender --> application
    blender --> framework
    blender --> tools
    application --> domain
```

- 依赖方向为 `tools -> framework -> common -> domain`；工具也可以直接调用 `common`、`application` 和 `domain`。`blender` 是适配层，调用 `common`、`application`、`framework` 以及各工具 API，`application` 依赖 `domain`。`domain`、`application` 不导入 `bpy`、`mathutils` 或具体工具。
- 工具之间不互相导入，跨工具数据经由 `common` 契约读写并保存在 `.blend` 数据块上。
- `blender` 通过各工具的 `api.py` 调用业务功能。以 FBX 为例，适配层控制作业目录、跨进程样本预算和独立文件导入，GameExport 负责选择动作、求值姿态和核对曲线覆盖。绑定审阅从 Rig 获取逐帧可比顶点数、误差和容差。适配层不读取工具私有函数或内部常量。
- 验收观测器随所属工具放在 `tools/<Tool>/observations.py`，`tool.py` 只引用本工具的观测声明；`blender` 不再被 `tools` 反向导入。运行期由 `application.review.assemble` 把各阶段声明和依赖图组合成 `Reviewer`。
- `tests/unit/test_guards.py` 用 AST 守卫以下约束：工具包中不出现 `_qd_` 字面量；工具之间不互相导入；`common` 不导入 `framework` 或 `tools`；`framework` 不导入 `tools`、`application` 或 `blender`；`tools` 不导入 `blender`；`domain` 和 `application` 不接触 Blender 适配器。
- 纯参数与纯计算模块（`schema`、`shards`、`impulse`、`ballistics`、`drivers` 的规格与快照、各工具 `settings`）顶层不导入 Blender，可用 `pytest` 脱离 Blender 直接测试。

### `common` 模块职责

| 模块 | 职责 |
| --- | --- |
| `schema.py` | 参数规格：RNA 定义、读取、校验与预设写回 |
| `shards.py` | 碎块标记：来源、层级、路径、所属资产、父碎块、静止姿态、质心原点偏移、手动固定标记；仅下标访问，不依赖 Blender |
| `asset.py` | 资产契约（`FORMAT = 3`），保存资产及作品版本、父版本、来源、静止矩阵、可见性、配方、阶段记录和共同会话；提供 `fragment_ref` 版本化碎块引用 |
| `drivers.py` | 驱动契约：`DRIVER_SCHEMA`（七种角色）、各角色显示字段、`DriverSnapshot`、退化变换检测、摘要量化、曲线折线化、碰撞体输入核对 |
| `impulse.py` | 冲量模型：把驱动快照、碎块信息与弹道撞击编译成每块碎块的激活方式与起动事件；纯计算 |
| `ballistics.py` | 弹道计算：穿越点配对、穿透预算扣减、入口坑/通道/出口坑撞击生成；纯计算 |
| `planning.py` | 计划编译输入：读取碎块数值与固定标记、世界坐标源网格求交、子步建议；模拟与预览共用 |
| `busy.py` | 全局运行锁：保证同一时间只有一个长任务，破碎、物理、模拟、绑定与导出入口共用 |
| `status.py` | 阶段状态：破碎、物理、模拟、绑定、导出的未完成/已过期（附原因）/输入未变判定与场景/环境/驱动签名；`physics_status(root, scene)` 同时核对刚体属性与刚体世界成员；`keyframe_issues` 按写前求解样本核对动作槽与通道；`contacts`、`scheduled` 解析模拟记录；只读，可在绘制期调用 |
| `rigidbody.py` | 刚体世界：确保世界与成员集合、点缓存检查、批量链接/移出、删除刚体、模拟步长、预设地面标记 |
| `geometry.py` | 网格几何量：封闭性判定、带符号体积与体积质心、凸包体积、世界坐标求交树、`geometry_digest` 几何摘要 |
| `hollow.py` | 壳体朝向：按嵌套深度找出朝向不符的封闭曲面（忽略开放面片）；切割与绑定构建共用 |
| `names.py` | 名称检查：找出含非 ASCII 字符的名称，收集网格材质名；绑定构建与游戏导出共用 |
| `transaction.py` | 统一四轨两阶段事务 `StageTransaction`（临时现场 `scratch`、写前快照 `MutationLog`、新建账本 `ObjectLedger`、提交后淘汰队列 `retire`） |
| `blender_context.py`、`errors.py`、`translate.py`、`localization.py` | BMesh 与选择上下文管理、领域错误、取词与语言文件加载 |

## 工具接入契约

1. 在 `source/tools/` 下新建包，`__init__.py` 只写文档字符串。
2. 在 `tool.py` 声明 `TOOL = ToolSpec(...)`；场景参数规格写在 `settings.py` 的 `SCHEMA`，挂到其他数据块上的规格在 `settings.OBJECT_SCHEMAS` 汇总便于语言文件检查。
3. 在 `source/registration.py` 导入并加入 `TOOLS`（决定注册与侧栏排列顺序）。

```python
TOOL = ToolSpec(
    tool_id="drivers",
    locales=Path(__file__).with_name("locales"),
    classes=CLASSES,
    attachments=(Attachment(bpy.types.Object, "qd_driver", DRIVER_SCHEMA),),
)
```

| 字段 | 含义 |
| --- | --- |
| `tool_id` | 唯一标识（小写字母开头，后接小写字母、数字或下划线）；派生 `Scene.qd_settings.<tool_id>`、`presets/<tool_id>` 与翻译上下文 `QuickDestruction.<tool_id>` |
| `locales` | 工具语言文件目录 |
| `classes` | 按注册顺序排列的算子与面板类 |
| `schema` | 场景参数规格；没有场景参数时为 `None` |
| `presets` | 是否启用通用预设（启用时必须提供 `schema`） |
| `attachments` | 挂载到其他数据块的参数组 `Attachment(目标类型, 属性名, 规格)`；属性名须以 `qd_` 开头 |
| `hooks` | `(启动函数, 停止函数)` 元组，注册层在类与挂载组之后启用，注销或失败时逆序停止（如 Drivers 的视口预览回调） |
| `stage` | 可选的 `StageSpec`，声明直接依赖、观测器、验收规则、参数展开、执行生成器、清理函数、状态判定与是否自动更新 |

| 接入规范 | 要求 |
| --- | --- |
| 命名 | 类名使用 `QD_<TOOL_ID大写>_` 前缀，算子 ID 使用 `qd_<tool_id>.`；注册前检查标识、类名、`bl_idname` 与挂载属性冲突 |
| 面板与算子 | 面板继承 `ToolPanel` 与 `Panel`；算子继承 `ToolOperator` 与 `Operator`，实现 `run(context)`，返回非空文本作为 INFO 报告 |
| 翻译 | 手写面板、菜单与算子均需声明英文 `bl_description`，规则见[翻译维护](Translations.md) |

注册顺序为：翻译 -> 框架通用算子与预设类 -> 工具类 -> `Scene.qd_settings` -> 挂载参数组 -> 管线阶段表 -> 预设 -> 工具钩子。注册失败或注销时逆序清理；某一步失败时仍继续其余步骤并保留失败记录，待下次注销时重试。

## 参数、界面、错误与预设

- `Schema` 统一管理参数 RNA 定义、读取、校验与预设写回；字段顺序约束写在 `orders`，联动回调写在字段关键字参数里（联动源字段须排在被改写字段之前）。
- `parameter_panels(parent, schema, core, groups, active)` 自动生成子面板与弹出面板，并校验每个参数恰好出现一次。支持 `CheckGrid`（两列布尔）、`Expand`（展开枚举按钮）、`ParamGroup.draw`（自定义绘制）、`ParamGroup.show`（按条件生成 `poll`）。`active(owner, key)` 为假时置灰但仍可编辑。
- `framework/ui.py` 的 `draw_recipe_sync` 与 `framework/operators.py` 的 `qd.load_recipe` 为全部五个阶段提供统一的配方对比提示和“读取已应用的设置”操作。
- `ToolOperator` 捕获 `DomainError` 并按上下文翻译报告，参数错误使用 `InvalidParameterError`，其他异常打印堆栈；业务回滚由工具自身负责。
- 通用预设保存在扩展用户目录的 `presets/<tool_id>/`（与代码目录分离），采用同目录临时文件替换写入，读取上限 1 MiB，格式为 `{"format_version": 1, "tool_id": "...", "values": {...}}`。载入支持撤销；保存、删除和打开目录不进撤销栈。

## 资产与碎块契约

每个源物体的一次生成结果构成一个以源物体集合为根的破碎资产。资产身份是根集合上的 UUID，碎块身份是 UUID 加路径，名称只用于显示。

| 位置 | 属性 | 写入方 | 含义 |
| --- | --- | --- | --- |
| 根集合 | `_qd_asset`、`_qd_format`、`_qd_revision`、`_qd_parent_revision` | 网格破碎 / 后台作业 | 资产 UUID、清单格式版本（当前为 `3`）、作品版本标识、派生版本的父版本标识 |
| 根集合 | `_qd_source_ref`、`_qd_source`、`_qd_source_state`、`_qd_gap`、`_qd_hollow` | 网格破碎 | 源物体 ID 指针、生成时源名、源物体原始可见性快照（含多物体 `members`）、切割间隙、空腔标记 |
| 根集合 / 源物体 | `_qd_recipes` | 各阶段 / 管线 | 五个阶段生效参数的 JSON 持久化映射；还原到源物体时保留在源物体上以便存盘重开后一键重建 |
| 根集合 | `_qd_physics`、`_qd_physics_rev` | 物理设置 | 生效物理配置与摘要；单调递增的物理修订号计数器（移除物理时不清空） |
| 根集合 | `_qd_sim`、`_qd_sim_action` | 模拟烘焙 | 会话标识、物理修订号、帧范围、移动数、`anchored` 序号、成果动作指针，以及写前求解与回读核对用的 `tracks_json`、`slots_json`、`colliders_json`、`scheduled_json`、`contacts_json` |
| 根集合 | `_qd_rig`、`_qd_rig_collection` | 绑定构建 | 绑定记录（标识、会话与修订号、参数摘要、起动帧、骨骼映射与切换参数）与导出集合指针 |
| 根集合 | `_qd_export` | 游戏导出 | 对应的绑定标识与已写出文件路径列表 |
| 碎块 | `_qd_source`、`_qd_level`、`_qd_path`、`_qd_parent`、`_qd_asset` | 网格破碎 | 来源名、层级、路径、父碎块标记、所属资产 UUID |
| 碎块 | `_qd_rest`、`_qd_origin_shift`、`_qd_pinned` | 物理设置 | 首次应用物理时的静止世界矩阵；质心原点累计偏移向量（供无损还原）；是否手动固定不动 |
| 碎块网格 | 面属性 `qd_interior`、`qd_interior_uv` | 网格破碎 | 断面标记（供绑定构建铺断面 UV）；已展开侧壁长条标记（盒投影跳过） |
| 蒙皮网格 | 点属性 `qd_shard`、`qd_vertex`，面属性 `qd_shard_face` | 绑定构建 | 顶点与面对应的碎块序号与原顶点号，供逐帧校验使用，不进入 FBX |
| 预设地面 | `_qd_ground` | 模拟烘焙 | 场景预设地面标记，每场景一块 |
| 场景 | `_qd_sim_runs` | 模拟烘焙 | 会话标识到参与资产、驱动、环境刚体、场景签名与求解设置的映射（自动清理无引用的旧会话） |
| 自有动作与导出物体 | `_qd_asset`、`_qd_stage` | 模拟烘焙、绑定构建 | 删除或替换前核对归属；导出集合不带 `_qd_asset`，避免误判为资产根 |
| 骨架物体 | `_qd_idle_action` | 绑定构建 | 原物体切换时的待机动作 ID 指针 |
| 弹体子物体 | `_qd_flight_rest` | 模拟烘焙 | 写入飞行动画前的原始位置，复位时还原 |

`asset.resolve(objects)` 对复制资产、未知格式、旧版本碎块、孤儿碎块和多资产同名源直接报错，不做猜测；复制资产通过网格破碎的“重建副本身份”换发新 UUID。

## 数据归属与状态判定

每份数据只有一个写入方：
- 网格破碎写入碎块几何、断面标记、碎块身份、源物体可见性快照与资产清单。
- 物理设置写入质心原点与 `_qd_origin_shift`、`_qd_rest`、`_qd_pinned`、刚体固有属性、`_qd_physics` 与 `_qd_physics_rev`。
- 破坏驱动写入 `Object.qd_driver` 及驱动物体变换。
- 模拟烘焙写入刚体世界设置与成员、刚体开关、成果动作、会话记录、预设地面与弹体飞行动画。
- 绑定构建与游戏导出分别写入绑定记录、导出集合和导出记录；各阶段写回自己的配方键。

`common/status.py` 只读判定五个阶段状态：

| 阶段 | 未完成 | 已过期（满足任一） |
| --- | --- | --- |
| 破碎 | 无资产根或无碎块 | 资产路径异常 |
| 物理 | 无 `_qd_physics` | 碎块数变化；有碎块失去刚体；刚体属性或刚体世界成员与生效记录不一致；资产路径异常 |
| 模拟 | 无 `_qd_sim` 或成果动作被删 | 物理过期；物理修订号变化；会话记录缺失；同会话其他资产变动/缺失/成果不再属该会话；驱动、环境刚体或场景签名变化 |
| 绑定 | 无 `_qd_rig` | 导出集合缺失；模拟成果缺失、会话变化、物理修订号变化或模拟已过期 |
| 导出 | 无 `_qd_export` | 绑定标识变化；磁盘上已导出文件缺失 |

签名里的浮点数统一按 `1e-6` 绝对精度量化并去掉负零，避免微末残差误报变化。

## 统一事务、受阻判定与长任务

- 统一四轨两阶段事务（`common/transaction.py` `StageTransaction`）：物理、模拟烘焙与绑定构建共用一套事务机制。`scratch` 保存无论成败都必须还原的临时现场（如刚体世界参数、成员、当前帧）；`mutations`（`MutationLog`）记录写前快照并在失败或取消时逆序还原；`ledger`（`ObjectLedger`）追踪新建的物体、集合、网格、骨架与动作以便失败回收；`retire` 登记待替换的旧数据，仅在提交成功后执行删除且异常隔离。
- 烘焙步骤：校验（不改场景）-> 编译计划（`planning.compile_asset`）与受阻判定（`blocking.Walls`）-> 写入临时设置与交接关键帧 -> 逐帧推进采样与途中再交接 -> 写新成果动作与弹体飞行动画 -> 提交记录与配方 -> `retire` 队列清理旧动作与旧绑定。
- 起动受阻判定（`Simulation/core/blocking.py`）：将冻结碎块、锚定碎块以及环境里 `kinematic=False` 的启用被动网格刚体视为墙。对碎块按质心缩小 2% 分段采样并用 `BVHTree.overlap` 求交，去掉朝墙相对速度分量以沿墙滑动；受阻时单独测试去掉自转的平移，按“前方优先”的拓扑顺序加至多三轮处理同帧起动的邻块环。
- 统一管线调度（`framework/pipeline.py`）根据 `StageSpec.needs` 拓扑排序。回退时保留目标及其前置依赖，并逆序清理其他阶段。增量更新按各资产的目标和配方分组，遇到共同模拟配置冲突时先拒绝。默认跳过 `auto_update=False` 的导出阶段。
- 可取消长任务（`framework/longtask.py`）：管线更新、模拟烘焙与绑定构建共用模态长任务和 `common/busy.py` 的全局运行锁。推进期间禁用写按钮，但放行视口导航；按 Esc 关闭生成器即回滚。载入文件前（`load_pre`）与注销算子时，通过运行锁统一取消，并释放计时器、进度条和状态栏。

## 阶段 API

以下示例在 Blender 内运行（假设扩展已安装并启用在 `user_default` 仓库）：

```python
import bpy

from bl_ext.user_default.quick_destruction.common import drivers
from bl_ext.user_default.quick_destruction.tools.Drivers.api import add_driver
from bl_ext.user_default.quick_destruction.tools.GameExport.api import export_fbx
from bl_ext.user_default.quick_destruction.tools.MeshFracture.api import generate_fragments
from bl_ext.user_default.quick_destruction.tools.Physics.api import apply_physics, pin_shards
from bl_ext.user_default.quick_destruction.tools.Rig.api import build_rig
from bl_ext.user_default.quick_destruction.tools.Simulation.api import bake

context = bpy.context
source = context.active_object
fracture = generate_fragments(context, [source], {"recursion": 1}, rng=None)
root = fracture.source_to_asset[source]
pin_shards(fracture.shards[:2])
apply_physics(context, [root], {"material": "CONCRETE", "activation": "FROZEN"})
add_driver(context, drivers.EXPLOSION, location=source.location, frame=10)
bake(context, [root], {})
build_rig(context, [root], {})
export_fbx(context, root, {"engine": "UNREAL", "directory": "D:/out"})
```

`apply_physics`、`reset_rest` 与 `bake` 在读取世界矩阵前会自动刷新视图层，脚本修改物体变换后不必手动调用 `context.view_layer.update()`。

| 模块 / 工具 | 公开 API 函数 |
| --- | --- |
| `framework.pipeline` | `rollback_to`、`rollback_unlocked`、`revert_to_source`、`purge_source_data`、`update_pipeline_steps`、`rebuild_from_source_steps`、`pending_stages` |
| Pipeline | `inspect_geometry` |
| MeshFracture | `generate_fragments`、`convert_parts`、`convert_uv_islands`、`fracture_steps`、`clear_fracture`、`revert_to_source`、`source_issues`、`make_asset_unique` |
| Physics | `apply_physics`、`physics_steps`、`remove_physics`、`reset_rest`、`pin_shards`、`unpin_shards`、`clear_pinned`、`pinned_shards` |
| Drivers | `add_driver`、`make_driver`、`remove_driver`、`plan_preview`、`affected_shards` |
| Simulation | `bake`、`bake_steps`、`reset`、`add_ground` |
| Rig | `build_rig`、`build_rig_steps`、`clear_rig`、`check` |
| GameExport | `export_fbx`、`export_steps`、`clear_export`、`existing_files`、`export_paths`、`needs_directory` |

## 各工具模块结构

| 工具 / 框架 | 核心模块 | 职责 |
| --- | --- | --- |
| `application` | `review.py` | 观测作用域 `Scope`、验收器 `Reviewer` 与按依赖图合成验收配置的 `assemble` |
| `blender` | `observations.py`、`jobs.py`、`editing.py`、`delivery.py`、`preview.py` | 源物体状态基线、后台作业执行与验收、版本化编辑与驱动预览、FBX 导出回读、整段动画渲染与回读 |
| `framework` | `contract.py`、`pipeline.py`、`operators.py`、`ui.py`、`presets.py`、`preset_files.py`、`longtask.py`、`constants.py` | 工具与阶段契约、管线级联回退与按配方调度、通用配方载入算子、面板基类、预设与可取消长任务 |
| Pipeline | `api.py`、`interaction.py`、`constants.py`、`tool.py` | 管线总览面板、五阶段状态汇总、一键更新/重建、回退菜单、彻底清除与几何验收入口 |
| MeshFracture | `observations.py`、`core/pipeline.py`、`sampling.py`、`cells.py`、`cell_objects.py`、`boolean.py`、`intersect.py` | 首次切割、递归编排、胞体构造、Exact 求交与内外复核 |
| MeshFracture | `core/operand.py`、`selection.py`、`uncut.py`、`point_colors.py`、`cleanup.py`、`islands.py` | 临时操作数、选中部件过滤、不切部件放置、点域颜色换算、孤岛拆分与共面合并 |
| MeshFracture | `core/parts.py`、`uv_split.py`、`overlap.py`、`materials.py`、`interior.py`、`naming.py`、`diagnosis.py`、`isolation.py`、`recursion.py`、`allocation.py` | 部件转碎块、UV 岛配对与侧壁条带 UV、重叠检测、断面收尾、命名、体检与隔离 |
| Physics | `observations.py`、`core/apply.py` | 刚体验收采集、刚体建立、质心原点偏移与无损还原、复合形状子块补偿、静止姿态、材料写入、手动固定管理与事务回滚 |
| Drivers | `api.py`、`interaction.py`、`preview.py` | 驱动增删改、受影响碎块与视口计划预览（箭头、锚定十字、弹道路径与撞击标记） |
| Simulation | `observations.py`、`core/session.py`、`blocking.py`、`bake.py`、`keys.py`、`flight.py`、`ground.py`、`reset.py` | 会话编译、受阻判定、事务烘焙、关键帧交接、弹体动画、预设地面与复位 |
| Rig | `observations.py`、`core/tracks.py`、`partition.py`、`bones.py`、`merge.py`、`transfer.py`、`swap.py`、`interior.py`、`seamless.py`、`build.py`、`check.py` | 轨迹读取、Morton 划分、建骨架与蒙皮、轨迹换算、原物体切换、断面 UV、静止整体合并与逐帧校验 |
| GameExport | `observations.py`、`core/fbx.py` | 导出文件验收采集、目标路径解析、动画范围平移、终局静态姿态烘焙、骨架临时改名与 FBX 导出封装 |
