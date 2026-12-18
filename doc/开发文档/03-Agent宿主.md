# Agent 宿主与 MCP 参考

本文面向开发者和集成方，说明本地 Agent 宿主、CLI、MCP 工具与证据格式。普通使用说明见[Agent 工作流](../使用说明/08-Agent工作流.md)。
宿主实现位于 `source/agent/`，随插件扩展一起分发，不需要单独部署后端。


通过本地宿主操作已经保存的可信场景。Blender 里的 N 面板仍可继续使用；两种入口共享产物插件、参数校验以及网格、物理、模拟和绑定实现。后台读取的是磁盘上的文件版本，看不到未保存的编辑。

## 首次运行

需要 Python 3.13 和 Blender 5.2。在仓库里，从根目录运行；使用独立分发包时，先解压并进入解压后的目录。准备一个只有一个场景、一个视图层的自包含 blend 文件。源网格应当有面、封闭且不自相交，并选择本地、独立、未隐藏的原始网格。先处理父级、修改器、形态键、外链和已有刚体。已有驱动会影响计算结果。不要打开不受信任的文件；禁用自动脚本并不能隔离文件系统。

下面是 PowerShell 示例。把路径换成自己的受信文件，并确保输出目录是当前用户的私有目录。作业和证据默认保存在其中，不会自动清理。

```powershell
$blender = 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe'
$workspace = Join-Path $env:LOCALAPPDATA 'QuickDestruction\jobs'
$launch = (Get-ChildItem -Recurse -Filter launch.py | Where-Object { $_.FullName -like '*agent*' } | Select-Object -First 1).FullName
$arguments = @($launch,'--workspace',$workspace,'--blender',$blender)
$inputFile = 'D:\Scenes\wall.blend'
$registered = python @arguments register $inputFile | ConvertFrom-Json
function Invoke-DestructionTool($name, $parameters) {
    $reply = $parameters | ConvertTo-Json -Depth 12 -Compress | python @arguments call $name
    if ($LASTEXITCODE -ne 0) { throw "调用 $name 失败" }
    $reply | ConvertFrom-Json
}
$scene = Invoke-DestructionTool qd_inspect @{ input_ref=$registered.input_ref }
$scene.sources | Format-Table label, eligible, vertices, blockers
$wall = @($scene.sources | Where-Object { $_.label -eq 'Wall' -and $_.eligible })
if ($wall.Count -ne 1) { throw '需要唯一且可处理的 Wall' }
$plan = Invoke-DestructionTool qd_plan_fracture @{
    snapshot_ref=$scene.snapshot_ref
    source_ref=$wall[0].source_ref
    seed=42
    seed_limit=24
}
$plan
```

确认计划后，在同一个 PowerShell 会话中提交。种子上限并不保证最终碎块数量。若要串联模拟与绑定，先用 `python @arguments list` 查看 `qd_plan_build` 的完整参数。

```powershell
$key = [guid]::NewGuid().ToString()
$job = Invoke-DestructionTool qd_run @{ plan_ref=$plan.plan_ref; request_key=$key }
do {
    Start-Sleep -Seconds 2
    $result = Invoke-DestructionTool qd_job @{ request_key=$key }
    $result.job_state
} while ($result.job_state -in 'accepted','running','verifying','cancel_requested')
$result | ConvertTo-Json -Depth 12
if ($result.publication -eq 'published' -and $result.artifact_ref) {
    Join-Path $workspace "$($result.job_ref)\published\model.blend"
}
```

不要把这次意图键用于另一个计划。提交后如果连接断开，用同一个键查询；不要为了消除超时提示而连续新建任务。建议把作业键保存到自己的任务记录里。取消命令是 `Invoke-DestructionTool qd_cancel @{ job_ref=$job.job_ref }`，以最终状态为准。一个工作区同时只接受一个计算作业。

单源破碎预检会返回处理对象、将执行的产物、验收项和构建摘要。版本升级或扩展源码变更后，不要把旧任务当成当前构建的实测结果。收到 `BUILD_CHANGED` 时，保留原有成果，用对应构建继续编辑，或从原始输入重新规划。后台不会自动把手工编辑迁移到新构建。

## 接入 MCP

### stdio

把 MCP 客户端命令设为 Python 3.13，参数指向扩展内 `agent/launch.py`，参数等价于 `python <扩展目录>/agent/launch.py --workspace <目录> --blender <Blender> serve`。使用本地 stdio 和 2026-07-28 修订。

### Streamable HTTP 常驻服务

需要在多个客户端间共享一套本地服务时，改用：

```text
python <扩展目录>/agent/launch.py --workspace <目录> --blender <Blender> http --host 127.0.0.1 --port 8765
```

- 端点固定为 `http://<host>:<port>/mcp`；`--host` 只接受环回地址（默认 `127.0.0.1`）。
- 首次启动会在工作区生成高熵 token 文件 `<workspace>/.http-token`，服务状态写入 `<workspace>/.http-state.json`（含实际 URL、端口和 PID，不包含 token）。
- 每个 HTTP 请求都需携带 `Authorization: Bearer <token>`；同时校验 `Host` 与 `Origin`，只允许本机环回来源，拒绝任意网页跨站调用。
- 默认每 60 秒最多 180 个请求、请求体上限 4 MiB、同步 worker 并发 2；请求带 `Accept: text/event-stream` 时按 SSE 返回单条响应，否则返回 JSON。通知请求返回 HTTP 202 且无响应体。
- HTTP 传输与 stdio 共用 `source/agent/mcp.py` 的协议分发、工具契约、`Service` 和 `Store`。`Mcp-Session-Id` 只用于传输会话复用，不是身份凭证；客户端断开连接不会取消已受理的作业，取消仍需 `qd_cancel`。
- 启动命令和 HTTP 客户端配置可通过 Blender 面板的“复制 HTTP 启动命令”与“复制 HTTP MCP 配置”生成。调用者需要从操作员那里取得 `input_ref`；不开放让模型自行登记路径、修改源码、执行表达式或指定覆盖文件的工具。旧握手客户端请使用 CLI。不要在多个互不信任的用户之间共用工作区。

| 任务 | 操作与下一步 |
|---|---|
| 看场景 | qd_inspect。返回的源引用随快照绑定，15 分钟后需要重新检查。next_cursor 非空时继续传入相同的 input_ref 和 cursor |
| 只切割 | qd_plan_fracture。适用于单源 CUT，预检会拒绝非封闭或自相交的网格 |
| 构建作品 | qd_plan_build。选择 CUT、PARTS 或 UV_ISLANDS，指定终点 fracture、physics、simulation 或 rig；模拟默认从 0 帧开始，可以指定 frame_start。没有驱动、使用自然下落时可选 FREE。可以传 additional_sources 让多个源同组计算，PARTS 会把多源合并为一个资产 |
| 修改已发布版本 | qd_plan_update。传 artifact_ref 和需要调整的参数。查看 execute 与 reused；保留旧版文件，派生版本使用新的意图键 |
| 局部编辑 | qd_plan_edit。传 artifact_ref、operation 和 fragments。operation 支持 split、merge、pin、unpin。fragments 来自同一版 qd_job 证据里的 fragment_ref，不能拿旧版本的路径去匹配新对象 |
| 预测驱动 | qd_preview_motion。传物理或动画作品的 artifact_ref，查看预编译事件和每帧模拟秒。动态碰撞需要烘焙；affected 为 null 表示尚不可知 |
| 执行 | qd_run。所有计划都必须在有效期内首次提交；拿到作业编号并不代表成功 |
| 检查 | qd_job。先看 execution、verification、publication，再看 checks。附带 evidence_ref 可以展开每个碎块或轨迹的明细 |
| 复核 | qd_verify。artifact_ref 必须是成功发布作业返回的成果引用，不能传 qd_inspect 的资产引用。check_profile 可省略，默认 full；fracture_basic 只验收几何，full 会复查该交付目标的依赖。复核不会生成新模型 |
| 方案差异 | qd_compare。输入两个同源、同宿主、同帧、同目标的产物编号，差值方向是右减左 |
| 单帧快照 | qd_view。传已发布模型的 artifact_ref、frame、view。按当前碎块姿态单独取景，适合放大查看细节 |
| 整段审阅 | qd_plan_animation 规划连续帧和视角。qd_run 提交，qd_job 跟踪并查看验收，qd_frame 取回原始帧号对应的图片和实测数据 |
| 受控试验 | qd_plan_experiment。传 snapshot_ref、source_ref、seed、limits、minimum、maximum。limits 是 2 到 4 个不同的种子上限；试验总预算 180 秒，按实际有效块数过滤，合格者优先推荐三角形更少的方案 |
| 选定试验 | qd_plan_select。传试验的 job_ref 和一个合格的 candidate_ref。提交后会再次验收已有候选再发布，不会重新破碎 |
| 导出 | qd_plan_export。面向已发布的绑定，指定 engine 和 final_pose。独立作业回读 FBX 后才发布，不会写入普通更新的输出目录 |

## 从动画模型驱动破碎

先区分要破碎的物体和负责撞击的物体。前者用 `sources` 中的 `source_ref`，后者用 `driver_candidates` 中的 `object_ref`。模型作为破碎源被标为 `EVALUATED_INPUT` 时，仍可能适合作为碰撞体；请检查 `can_collider`、`has_action` 和已有的 `drivers`。三份列表共用 `next_cursor`，每页各最多 32 项；跨页选择时必须保留同一个快照。`driver_fields` 列出各角色允许的 `params`。

下面沿用上文的 PowerShell 函数。假设场景里有一个中心在 (0,0,3) 附近的 `Wall` 和一个独立的网格 `Ram`。示例在 `Ram` 没有动作时创建动画；如果它已有 K 帧动画、父级或骨架运动，可以直接沿用，只需省略 `motion`。请按模型尺寸调整坐标。

```powershell
$ram = @($scene.driver_candidates | Where-Object { $_.label -eq 'Ram' -and $_.can_collider })
if ($ram.Count -ne 1) { throw '需要唯一的网格撞击体 Ram' }
$hit = @{
    role='COLLIDER'
    object_ref=$ram[0].object_ref
    params=@{
        impact_scale=0.5
        physical_collision=$true
        collision_end_frame=10
        contact_margin=0.01
        spread_radius=3
        wave_speed=22
        speed=2
    }
}
if (-not $ram[0].has_action) {
    $hit.motion=@(
        @{ frame=0; location=@(-2,0,3); rotation=@(0,0,0) }
        @{ frame=14; location=@(2,0,3); rotation=@(0,0.9,1.6) }
    )
}
$plan = Invoke-DestructionTool qd_plan_build @{
    snapshot_ref=$scene.snapshot_ref
    source_ref=$wall[0].source_ref
    target='rig'
    method='CUT'
    seed=42
    seed_limit=32
    material='WOOD'
    activation='FROZEN'
    anchor_bottom=$false
    rig_mode='SHARDS'
    frame_start=0
    end_frame=16
    forces=@($hit)
}
$plan.drivers
$plan.motion_targets
```

按前文 `qd_run`、`qd_job` 的方式提交，并保存返回的 `$result`。计划会列出所有已配置的驱动；启用的驱动共同参与。`FROZEN` 适用于等待撞击后再起动，固定或排除的碎块不接收起动事件。关闭 `physical_collision` 只关闭临时被动刚体的推挤，它们仍能接收撞击和扩散。`collision_end_frame` 为 -1 时持续有效；指定末帧之后，已经排期的波前仍可继续。`spread_radius` 为 0 时只处理直接撞击。速度按每模拟秒计算，距离单位为 BU。

`motion` 接受 2–256 个严格递增的整数帧。位置是世界坐标，`rotation` 是 XYZ 欧拉角，单位为弧度；两者要么都提供，要么都省略。通道使用线性插值。只对独立网格写入，不能直接改写父级驱动、约束、NLA 或驱动器。已有物体动作默认受保护；明确给出 `replace_motion=true` 时，会在新副本中解除该物体的原动作并写入新动作，原动作里的其他通道也不再生效。原文件保持不变。

### 七类驱动及求解参数

`forces` 每次接受 1–16 项。下表列出创建方式和主要参数，完整字段以 `qd_inspect` 返回的 `driver_fields` 为准。新建驱动时，在世界空间明确给出位置或折线。`axis` 使用非零方向向量，`points` 为 2–256 个连续且不同的世界坐标点。现有物体通过 `object_ref` 绑定，不能同时作为破碎目标，也不能在同一个请求中重复修改。

| role | 定位 | params 示例 |
|---|---|---|
| COLLIDER | 网格 object_ref | impact_scale、contact_margin、physical_collision、collision_end_frame、spread_radius、wave_speed |
| EXPLOSION | location、radius | frame、speed、lift、spread、falloff、core_ratio |
| PUSH | location、radius、axis | frame、speed、front_only、mass_response |
| VORTEX | location、radius、axis | frame、speed、inward、rise |
| CURVE_FLOW | points 或已有曲线 | frame、tube_radius、speed、attraction |
| PROJECTILE | points、已有曲线或 location 与 axis | frame、bullet_speed、penetration、entry_radius、channel_radius、exit_radius 和对应的 speed 字段 |
| ZONE | location、radius | zone_action 可选 ANCHOR、FROZEN、SLEEPING、FREE、EXCLUDE |

所有角色都可以通过 `params.enabled` 切换启用状态。更新时使用 `qd_plan_update`，传 `artifact_ref` 和本次要修改的 `forces`。传回原驱动的 `object_ref` 可以只修改部分参数；省略引用并给出创建参数会新增驱动。旧驱动不会因为其他参数更新而重复创建。`driver` 简写和 `forces` 互斥。

```powershell
$update = Invoke-DestructionTool qd_plan_update @{
    artifact_ref=$result.artifact_ref
    forces=@(@{
        role='COLLIDER'
        object_ref=$ram[0].object_ref
        params=@{ impact_scale=0.8; collision_end_frame=-1 }
    })
}
$update.execute
```

构建和派生更新可以直接覆盖物理参数 density、friction、restitution、linear_damping、angular_damping、resistance、anchor_height、collision_shape、margin_mode、margin；显式覆盖的优先级高于材料预设。固定边距需要选 `FIXED`，底部高度需要启用 `anchor_bottom`。模拟可以设置 frame_start、end_frame、quality、substeps、solver_iterations、time_scale。`FINAL` 会按需要提高子步，实际值见回放证据里的 `settings`。

### 判读碰撞和实际运动

- `qd_preview_motion` 的 `scheduled_total` 统计有排期的块数；`scheduled_affected` 只统计在起始帧到结束帧前一帧之间有事件的块数。`outside_window_events` 按事件计数，包括到最后一帧才交接的事件。`first_event`、`last_event` 保留完整的排期。启用碰撞体时，`coverage` 为 `requires_bake`，`affected` 为 null。用 `qd_job` 的 `playback` 查看实际移动的块数和首动帧。
- 用 `qd_job` 加 `evidence_ref` 查看每块轨迹。`scheduled` 保留同帧合并前的计划来源，`contact` 描述动态碰撞交接。`kind` 为 `direct` 表示直接撞击，`wave` 表示扩散。`contact_frame` 和 `point` 是波源接触帧和世界坐标，`frame` 是该块的交接帧。`velocity`、`spin` 是交给求解器的线速度与角速度。实际运动常常到下一帧才出现。
- `contact_count` 只统计触发冻结碎块的动态交接，不等于 Bullet 的全部接触次数。旧烘焙缺少记录时显示 null。要检查撞击模型，可在下文 `qd_plan_animation` 中加入 `include_colliders=$true`。播放器会用橙红色绘制碰撞体，点击“下一次触发”可以跳转。`qd_frame` 可以取回 `contacts`、`scheduled` 和碰撞体的世界矩阵。全程构图太远时，按 `contact_frames` 前后各扩一两帧重新做局部审阅。
- 联合画面按整体投影检查，遮挡可能掩盖内部碎块。默认的纯碎块或纯绑定审阅可以单独提交。碰撞体只参与模拟和审阅，不会成为破碎资产的导出骨骼。

## 逐帧、多角度审阅破碎动画

先准备已烘焙的作品。只完成 `qd_plan_fracture` 的示例没有动画。下面沿用前文的 PowerShell 函数、`$workspace` 和 `$result`，要求 `$result` 来自目标为 `simulation` 或 `rig` 的成功构建。

```powershell
$review = Invoke-DestructionTool qd_plan_animation @{
    artifact_ref=$result.artifact_ref
    subject='fragments'
    views=@('front','right','top','iso')
    resolution=512
}
$review.timeline
$review.estimated_bytes
```

如果输入来自 Blender 面板，先保存、登记并用 `qd_inspect` 检查。把上面的 `artifact_ref` 一行换成下面两个字段；用 `$scene.assets` 选定确切资产，不能混用不同快照的引用。

```powershell
    snapshot_ref=$scene.snapshot_ref
    asset_refs=@($scene.assets[0].asset_ref)
```

默认审阅碎块。要检查绑定变形，改用 `subject='rig'`，前提是已有有效绑定。默认使用四个视角（如上）；另可选 `back`、`left`、`bottom`、`rear_iso`，一共可以指定 1 到 8 个不重复方向。分辨率可选 256、512、768。省略 `start` 和 `end` 时覆盖完整烘焙，两个端点都包含。多个资产的烘焙区间不同时，必须显式指定共同的起止帧。检查 `timeline.full_range`；局部通过只对所选区间有效。

图片数等于帧数乘视角数。先检查空间估算和时间预算，确认后在 15 分钟内提交。大场景可以先以低分辨率查看全段，再用较高分辨率复查问题区间。

```powershell
$reviewKey = [guid]::NewGuid().ToString()
$reviewJob = Invoke-DestructionTool qd_run @{ plan_ref=$review.plan_ref; request_key=$reviewKey }
do {
    Start-Sleep -Seconds 1
    $report = Invoke-DestructionTool qd_job @{ job_ref=$reviewJob.job_ref }
    $report.job_state
    $report.progress
} while ($report.job_state -in 'accepted','running','verifying','cancel_requested')
if ($report.publication -eq 'published' -and $report.verification -eq 'passed') {
    Join-Path $workspace "$($report.job_ref)\published\index.html"
    $shot = Invoke-DestructionTool qd_frame @{
        job_ref=$report.job_ref
        frame=$report.timeline.start
        view=$report.timeline.views[0]
    }
    $shot.motion
    $shot.skin
    $shot.edge_error_px
    [IO.File]::WriteAllBytes((Join-Path $env:TEMP "$reviewKey.png"), [Convert]::FromBase64String($shot.image.data))
} else {
    $report.errors
    $report.first_issues
}
```

打开输出的 `index.html`：左右键逐帧，空格播放，点击单个画面放大；逐帧 PNG 位于同级的 `frames/` 子目录。复制时带上整个 `published` 目录；不要把额外文件写进交付目录，宿主会核对文件集合。各方向在本段内锁定镜头，不同作业的取景可能不同。图片是碎块分色检查图，保留透明背景，不含原场景的灯光、材质外观和无关物体。

Agent 可以先看 `qd_job` 的报告，再用同一个 `job_ref` 和 `evidence_ref` 翻页查看明细。MCP 的 `qd_frame` 在 `content` 内返回图片，CLI 在 `image.data` 内返回 Base64。`motion.displaced` 表示当前偏离静止姿态的块数，包含只旋转的块；最大位移以 Blender 单位计。`skin` 只覆盖可映射且已显示的碎块，空数组表示该帧没有蒙皮测量。连续相同画面可能来自起动前的静止。

如果独立回读完成但验收失败，用 `first_issues` 里的 `frame`、`view` 调 `qd_frame`；`image_status` 为 `diagnostic` 的图片仅供排查。空图、贴边、投影不符、锚定漂移或蒙皮超差都会阻止发布。中断、文件缺失或提前失败时可能没有可读图片。工程检查通过后，仍须审看动作节奏、遮挡与穿插。

## 读懂检查结论

派生计划的 `members` 按阶段列出资产 ID。首次构建还没有分配 ID，使用源物体名。编辑单个资产时，物理可以局部更新，但共同模拟仍会重算整组。重切前先看 `impact.lost_pins`，非零表示对应数量的手动固定会失效。重切后要按新版本的 `fragment_ref` 重新定位，旧序号不再代表同一碎块。`impact.outside_window` 列出起动帧落在窗口外的已启用驱动。波前延迟也要看运动预览。

碰撞体在预采样和生效区间内必须保持可以对应的面索引；修改拓扑会停止烘焙。修改网格、插值、动作槽、单个求解键、刚体参数或交接记录后，应重新检查并从失效阶段重建。旧副本缺少实际生效参数或求解样本时，先重新应用物理并烘焙。面板不切换场景帧；`qd_inspect` 和整段审阅会重新计算碰撞输入，所以即使只审阅最后几帧，也需要核对前面的状态。

动画证据页的 `frames` 按帧和视角记录图像检查，`samples` 按帧记录运动、碰撞体、交接和蒙皮，`qd_frame` 会合并返回两部分。`skin_coverage` 给出各资产的可比帧数、检查帧数和累计可比顶点数；`skin_frames` 只计所有资产同时有测量的帧。原模型切换前可能没有可比顶点。`combined_silhouette` 只核对联合投影边界，遮挡和穿插仍需结合多视角判断。

`qd_job` 返回 `cancelled` 时没有发布物。若读证据出现 `CONTENT_CHANGED`，请保留原作业以便排查，不要沿用旧的分页结论。文件内容缺失、改变或缺少可校验摘要，都可能触发这个错误。

驱动随机采样使用碎块路径、静止世界质心和驱动种子（`shards.motion_key`），同一份输入在任何新资产上重算也会得到相同轨迹。旧格式资产不迁移，也不按旧随机键重算。需要对比时，请固定构建版本、输入和场景设置，保存原作品并对照 `playback` 的 `track_hash`。跨机器或不同求解器版本的结果仍需单独验证。

需要驱动时，在 `qd_plan_build` 中使用可选的 `driver` 对象，例如 `{"role":"EXPLOSION","location":[0,0,3],"radius":4,"speed":3,"frame":1}`。位置和半径使用世界空间 Blender 单位；起动帧必须早于结束帧。也可以使用 `PUSH` 或 `VORTEX`。场景里已有的驱动仍然参与计算。多源版本作为整组派生，不接受静默缩小参与者集合。

试验结束时 `publication` 为 `staged`，表示尚未交付。`trials` 给出每次试验的实际块数、三角形数和是否满足硬约束，`recommended` 只是一项建议。没有合格结果时不会发布。模型参数优化与审美判断分开进行，不能只凭三角形数决定外观优劣。

几何检查会读取求值网格，统计有效碎块、无效碎块和三角形。`closed_volume` 只统计封闭网格的体积；`checked` 小于 `total` 时不代表整体体积。物理检查覆盖有限正质量、实际刚体设置、局部几何和世界成员关系。模拟重开后按路径核对求解样本，实测首动帧、锚定漂移和轨迹摘要。绑定按抽样帧核对有效来源顶点和蒙皮误差。

`qd_plan_export` 在 `pose_samples` 中列出每个 FBX 的姿态对照帧数。动画文件回读会检查层级、非空网格、动作区间和各动画通道的整数帧覆盖。默认对照首、中、末帧的骨骼世界形变矩阵和蒙皮世界包围盒；传入 `"all_frames": true` 可以逐帧对照。分量绝对误差上限为 0.001。一次计划最多传输 200 万个样本分量，超出时会拒绝计划。静态终局文件没有骨架动画，只检查结构。仍需在目标引擎内验证导入效果。

格式 3 使用独立的资产 ID 和版本 ID。旧格式没有迁移脚本；请保留旧文件，并用原始模型创建新作品。首次生成时，宿主会检查原始文件摘要以及场景对象的几何、变换、可见性和材质槽，允许副本隐藏源物体，但不会修改已登记的原始文件。失败诊断和未发布的候选可能留在作业目录里，不能把它们当作正式成果。
