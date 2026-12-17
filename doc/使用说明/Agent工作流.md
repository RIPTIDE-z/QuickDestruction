# 使用本地 Agent 工具

通过宿主操作已保存的可信场景。Blender 内继续使用 N 面板。两者共享产物插件、参数校验以及网格、物理、模拟和绑定实现。后台读取磁盘版本，看不到未保存的编辑。

## 首次运行

使用 Python 3.13 和 Blender 5.2。仓库内从根目录运行，独立包先解压并进入包含 host 和 source 的目录。准备一个只有一个场景、一个视图层的自包含 blend。源网格应有面，封闭且无自相交。选择本地、独立、未隐藏的原始网格。先处理父级、修改器、形态键、外链和已有刚体。已有驱动会影响计算。不要打开不受信文件，禁用自动脚本并不能隔离文件系统。

下面是 PowerShell 示例。换成自己的受信文件，确保输出目录是当前用户的私有目录。默认把作业和证据保存在其中，不会自动清理。

```powershell
$blender = 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe'
$workspace = Join-Path $env:LOCALAPPDATA 'QuickDestruction\jobs'
$arguments = @('-m','host','--workspace',$workspace,'--blender',$blender)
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

确认计划后，在同一个 PowerShell 会话提交。种子上限不保证最终碎块数量。若要串联模拟与绑定，先查看 `python @arguments list` 中 qd_plan_build 的完整参数。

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

不要把本次意图键用于另一个计划。提交后断线时用同一键查询，不能为了消除超时提示连续新建任务。作业键建议保存到自己的任务记录。取消命令为 `Invoke-DestructionTool qd_cancel @{ job_ref=$job.job_ref }`，以最终状态为准。一个工作区同时只接受一个计算作业。

单源破碎预检返回处理对象、将执行的产物、验收项和构建摘要。版本升级或扩展源码变更后，不要把旧任务当成当前构建的实测结果。收到 BUILD_CHANGED 时保留原有成果，用对应构建继续编辑，或从原始输入重新规划。后台不会自动把手工编辑迁移到新构建。

## 接入 MCP

将客户端工作目录设为包含 host 与 source 的根目录，命令指向 Python 3.13，参数等价于 `python @arguments serve`。使用本地 stdio 和 2026-07-28 修订。调用者需要从操作员取得 input_ref，不开放模型自行登记路径、修改源码、执行表达式或指定覆盖文件的工具。旧握手客户端请使用 CLI。不要在多个互不信任的用户之间共用工作区。

| 任务 | 操作与下一步 |
|---|---|
| 看场景 | qd_inspect。返回的源引用随快照绑定，15 分钟后重新检查。next_cursor 非空时继续传入相同 input_ref 与 cursor |
| 只切割 | qd_plan_fracture。适用于单源 CUT，预检拒绝非封闭或自相交的网格 |
| 构建作品 | qd_plan_build。选 CUT、PARTS 或 UV_ISLANDS，指定终点 fracture、physics、simulation 或 rig，模拟默认从 0 帧起，可指定 frame_start。没有驱动的自然下落可选 FREE。可传 additional_sources 同组计算，PARTS 将多源合并为一个资产 |
| 修改已发布版本 | qd_plan_update。传 artifact_ref 和需调整的参数。查看 execute 与 reused，保留旧版文件，派生版本使用新意图键 |
| 局部编辑 | qd_plan_edit。传 artifact_ref、operation 和 fragments。operation 支持 split、merge、pin、unpin。fragments 来自同版 qd_job 证据的 fragment_ref，不能拿旧版本路径匹配新对象 |
| 预测驱动 | qd_preview_motion。传物理或动画作品的 artifact_ref，查看预编译事件与每帧模拟秒。动态碰撞需要烘焙，affected 为 null 表示尚不可知 |
| 执行 | qd_run。所有计划必须在有效期内首次提交，接收作业编号还不能证明成功 |
| 检查 | qd_job。先看 execution、verification、publication，再看 checks。附 evidence_ref 展开每个碎块或轨迹的明细 |
| 复核 | qd_verify。fracture_basic 仅验收几何，full 复查该交付目标的依赖。复核不生成新模型 |
| 方案差异 | qd_compare。输入两个同源、同宿主、同帧、同目标的产物编号，差值方向为右减左 |
| 单帧快照 | qd_view。传已发布模型的 artifact_ref、frame、view。按当前碎块姿态单独取景，适合放大看细节 |
| 整段审阅 | qd_plan_animation 规划连续帧和视角。qd_run 提交，qd_job 跟踪并查看验收，qd_frame 取回原始帧号对应的图片与实测数据 |
| 受控试验 | qd_plan_experiment。传 snapshot_ref、source_ref、seed、limits、minimum、maximum。limits 是 2 到 4 个不同的种子上限，试验总预算 180 秒，按实际有效块数过滤，合格者优先推荐三角形少的方案 |
| 选定试验 | qd_plan_select。传试验的 job_ref 与一个合格的 candidate_ref。提交后再次验收已有候选才发布，不重新破碎 |
| 导出 | qd_plan_export。面向已发布的绑定，指定 engine 和 final_pose。独立作业回读 FBX 后才发布，不会写入普通更新的输出目录 |

## 从动画模型驱动破碎

区分要破碎的物体和负责撞击的物体。前者用 sources 中的 source_ref，后者用 driver_candidates 中的 object_ref。模型作为破碎源被标为 EVALUATED_INPUT 时，仍可能适合作为碰撞体。检查 can_collider、has_action 和现有 drivers。三份列表共用 next_cursor，每页各取至多 32 项，跨页选择须保留同一快照。driver_fields 列出各角色允许的 params。

下面沿用上文的 PowerShell 函数。假定场景里有一个中心在 (0,0,3) 附近的 Wall 和一个独立的网格 Ram。示例在 Ram 没有动作时创建动画。已有 K 帧、父级或骨架运动可直接沿用，只需省略 motion。请按模型尺寸调整坐标。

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

按前文 qd_run、qd_job 的方式提交并保存返回的 $result。计划中会列出所有已配置的驱动，启用中的驱动共同参与。FROZEN 适用于等待撞击后起动，固定或排除的碎块不接收起动事件。关闭 physical_collision 只关闭临时被动刚体的推挤，仍能接收撞击和扩散。collision_end_frame 为 -1 时持续有效；指定末帧后，已排期的波前仍可继续。spread_radius 为 0 时仅直接撞击。速度按每模拟秒计算，距离为 BU。

motion 接受 2–256 个严格递增的整帧，位置为世界坐标，rotation 为 XYZ 欧拉角弧度，须全部提供或全部省略。通道采用线性插值。只对独立网格写入，不能直接改写父级驱动、约束、NLA 或驱动器。已有物体动作默认受保护。明确给出 replace_motion=true 时，会在新副本解除该物体原动作并写入新动作，包括原动作中的其他通道也不再生效。原文件保持不变。

### 七类驱动及求解参数

forces 每次接受 1–16 项。下表列出创建方式与主要参数，完整字段以 qd_inspect 返回的 driver_fields 为准。新建驱动在世界空间明确给定位置或折线。axis 使用非零方向向量，points 为 2–256 个连续不同的世界坐标点。现有物体按 object_ref 绑定，不能同时作为破碎目标，不能在同一请求重复修改。

| role | 定位 | params 示例 |
|---|---|---|
| COLLIDER | 网格 object_ref | impact_scale、contact_margin、physical_collision、collision_end_frame、spread_radius、wave_speed |
| EXPLOSION | location、radius | frame、speed、lift、spread、falloff、core_ratio |
| PUSH | location、radius、axis | frame、speed、front_only、mass_response |
| VORTEX | location、radius、axis | frame、speed、inward、rise |
| CURVE_FLOW | points 或已有曲线 | frame、tube_radius、speed、attraction |
| PROJECTILE | points、已有曲线或 location 与 axis | frame、bullet_speed、penetration、entry_radius、channel_radius、exit_radius 和对应的 speed 字段 |
| ZONE | location、radius | zone_action 可选 ANCHOR、FROZEN、SLEEPING、FREE、EXCLUDE |

所有角色可通过 params.enabled 切换。更新时使用 qd_plan_update，传 artifact_ref 和本次要改的 forces。传回原驱动的 object_ref 可只修改部分参数，省略引用并给出创建参数会新增驱动。旧驱动不会因其他参数更新而重复创建。driver 简写和 forces 互斥。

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

构建和派生更新可直接覆盖物理参数 density、friction、restitution、linear_damping、angular_damping、resistance、anchor_height、collision_shape、margin_mode、margin。显式覆盖优先于材料预设。固定边距需选 FIXED，底部高度需启用 anchor_bottom。模拟可设 frame_start、end_frame、quality、substeps、solver_iterations、time_scale。FINAL 会按需要提高子步，实际值见回放证据的 settings。

### 判读碰撞和实际运动

- qd_preview_motion 的 scheduled_total 统计有排期的块数，scheduled_affected 只统计在起始帧至结束帧前一帧有事件的块数。outside_window_events 按事件计数，包括最后一帧才交接的事件。first_event、last_event 保留完整排期。启用碰撞体时 coverage 为 requires_bake，affected 为 null。用 qd_job 的 playback 查看实际移动块数及首动帧。
- 用 qd_job 加 evidence_ref 查看每块轨迹。scheduled 保留同帧合并前的计划来源，contact 描述动态碰撞交接。kind 为 direct 表示直接撞击，wave 表示扩散。contact_frame 和 point 是波源接触帧和世界坐标，frame 是该块交接帧。velocity、spin 是交给求解器的线速度与角速度。实际运动常在下一帧才出现。
- contact_count 只统计触发冻结碎块的动态交接，不等于 Bullet 的全部接触次数。旧烘焙缺记录显示 null。要检查撞击模型，在下文 qd_plan_animation 中加入 include_colliders=$true。播放器以橙红色绘制碰撞体，点击“下一次触发”跳转。qd_frame 可取 contacts、scheduled 和碰撞体世界矩阵。全程构图太远时，按 contact_frames 前后各扩一两帧重做局部审阅。
- 联合画面按整体投影检查。遮挡可能掩盖内部碎块，默认的纯碎块或纯绑定审阅可以单独提交。碰撞体仅参与模拟和审阅，不会成为破碎资产的导出骨骼。

## 逐帧、多角度审阅破碎动画

先准备已烘焙的作品。仅完成 qd_plan_fracture 的示例没有动画。下面沿用前文的 PowerShell 函数、$workspace 和 $result，要求 $result 来自目标为 simulation 或 rig 的成功构建。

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

如果输入来自 Blender 面板，先保存、登记并用 qd_inspect 检查。将上面的 artifact_ref 一行换成以下两个字段。用 $scene.assets 选定确切资产，不能混用不同快照的引用。

```powershell
    snapshot_ref=$scene.snapshot_ref
    asset_refs=@($scene.assets[0].asset_ref)
```

默认审阅碎块。要检查绑定变形，改用 `subject='rig'`，需要已有有效绑定。默认四视角如上，另可选 back、left、bottom、rear_iso，共可指定 1 到 8 个不重复方向。分辨率可选 256、512、768。省略 start 和 end 会覆盖完整烘焙，两个端点均包含。不同烘焙区间的多个资产须显式指定共同起止帧。检查 timeline.full_range，局部通过只对所选区间有效。

图片数等于帧数乘视角数。先检查空间估算和时间预算，确认后在 15 分钟内提交。大场景可先低分辨率查看全段，再用较高分辨率复查问题区间。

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

打开输出的 index.html，左右键逐帧，空格播放，点击单个画面放大。复制时带上整个 published 目录。不要把额外文件写进交付目录，宿主会核对文件集合。各方向在本段内锁定镜头，不同作业的取景可能不同。图片为碎块分色检查图，保留透明背景，不含原场景灯光、材质外观和无关物体。

Agent 可以先看 qd_job 的报告，再用同一 job_ref 和 evidence_ref 翻页查看明细。MCP 的 qd_frame 在 content 内返回图片，CLI 在 image.data 内返回 Base64。motion.displaced 表示当前偏离静止姿态的块数，包含只旋转的块。最大位移以 Blender 单位计。skin 仅覆盖可映射且已显示的碎块，空数组表示该帧没有蒙皮测量。连续相同画面可来自起动前静止。

若独立回读完成但验收失败，用 first_issues 里的 frame、view 调 qd_frame，image_status 为 diagnostic 的图片仅供排查。空图、贴边、投影不符、锚定漂移或蒙皮超差会阻止发布。中断、文件缺失或提前失败可能没有可读图片。工程检查通过后仍须审看动作节奏、遮挡与穿插。

## 读懂检查结论

派生计划的 members 按阶段列出资产 ID。首次构建尚未分配 ID，使用源物体名。编辑单个资产时，物理可以局部更新，共同模拟仍会重算整组。重切前先查看 impact.lost_pins，非零表示对应数量的手动固定会失效。重切后按新版本的 fragment_ref 重新定位，旧序号不能代表同一碎块。impact.outside_window 列出起动帧落在窗口外的已启用驱动。波前延迟还要看运动预览。

碰撞体必须在预采样和生效区间内保持可对应的面索引。修改拓扑会停止烘焙。修改网格、插值、动作槽、单个求解键、刚体参数或交接记录后，应重新检查并从失效阶段重建。旧副本缺少实际生效参数或求解样本时，先重新应用物理并烘焙。面板不切换场景帧，qd_inspect 和整段审阅会复算碰撞输入，即使只审阅最后几帧也需要核对前面的状态。

动画证据页的 frames 按帧和视角记录图像检查，samples 按帧记录运动、碰撞体、交接和蒙皮。qd_frame 合并返回两部分。skin_coverage 给出各资产的可比帧数、检查帧数和累计可比顶点数，skin_frames 只计所有资产同时有测量的帧。原模型切换前可能没有可比顶点。combined_silhouette 只核对联合投影边界，遮挡和穿插仍需结合多视角判断。

qd_job 返回 cancelled 时没有发布物。若读证据出现 CONTENT_CHANGED，请保留原作业以便排查，勿沿用旧分页结论。文件内容缺失、改变或缺少可校验摘要都可能触发该错误。

驱动随机采样使用碎块路径、静止世界质心和驱动种子。更换版本后已有烘焙保持原轨迹，重新烘焙的随机偏转和旋转可能改变。需要对比时，请固定构建版本、输入和场景设置，保存原作品并对照 playback 的 track_hash。跨机器或不同求解器版本的结果仍需单独验证。

需要驱动时，在 qd_plan_build 中使用可选的 driver 对象。例如 `{"role":"EXPLOSION","location":[0,0,3],"radius":4,"speed":3,"frame":1}`。位置和半径使用世界空间 Blender 单位。起动帧必须早于结束帧。也可使用 PUSH 或 VORTEX。已有场景内的驱动仍然参与计算。多源版本作为整组派生，不接受静默缩小参与者集合。

试验结束时 publication 为 staged 表示尚未交付。trials 给出每次试验的实际块数、三角形数和是否满足硬约束，recommended 只是一项建议。没有合格结果时不会发布。模型参数优化与审美判断分开进行，不能仅凭三角形数决定外观优劣。

几何检查会读取求值网格，统计有效碎块、无效碎块和三角形。closed_volume 只统计封闭网格体积，checked 小于 total 时不代表整体体积。物理检查覆盖有限正质量、实际刚体设置、局部几何和世界成员关系。模拟重开后按路径核对求解样本，实测首动帧、锚定漂移和轨迹摘要。绑定按抽样帧核对有效来源顶点和蒙皮误差。

qd_plan_export 在 pose_samples 中列出每个 FBX 的姿态对照帧数。动画文件回读会检查层级、非空网格、动作区间和各动画通道的整数帧覆盖。默认对照首、中、末帧的骨骼世界形变矩阵和蒙皮世界包围盒，传入 `"all_frames": true` 可逐帧对照。分量绝对误差上限为 0.001。一次计划最多传输 200 万个样本分量，超出时拒绝计划。静态终局文件没有骨架动画，只检查结构。仍需在目标引擎内验证导入效果。

格式 3 使用独立资产 ID 和版本 ID。旧格式没有迁移脚本，请保留旧文件，使用原始模型创建新作品。首次生成时宿主检查原始文件摘要及场景对象的几何、变换、可见性和材质槽，允许副本隐藏源。不会修改已登记的原始文件。失败诊断和未发布的候选可能留在作业目录，不能把它们当作正式成果。
