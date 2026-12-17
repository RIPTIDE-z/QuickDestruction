# QuickDestruction

> 本插件代码由 AI 辅助编写，稳定性仍在持续验证中。

QuickDestruction 是用于 Blender 5.2 及以上版本的模型破碎与破坏模拟插件。全部工具都排在 3D 视图侧栏的 QuickDestruction 标签页（中文界面显示为“快速破坏”）里，自上而下对应完整流程：

- [x] Pipeline／破坏管线：查看当前资产五个阶段的状态，按保存的配方一键更新过期阶段或从源物体重建；支持按阶段逆序级联回退、还原到源物体和彻底清除插件数据。
- [x] MeshFracture／网格破碎：支持 Voronoi 切割、部件转碎块和按 UV 岛拆分三种方式。默认原地重建，保留资产身份与下游配方；也可以创建独立变体或一键还原源物体。Voronoi 算法派生自 [object_fracture_cell](https://projects.blender.org/extensions/object_fracture_cell)。
- [x] Physics／物理设置：按材料建立刚体、计算质量、把原点移到质心，并设置受击前状态、底部锚定和手动固定碎块；移除物理时无损还原碎块原点。
- [x] Drivers／破坏驱动：用可移动、可缩放的物体布置爆炸和推力，物体形状就是作用范围，并在视口预览每块碎块的起动速度和锚定标记。
- [x] Simulation／模拟烘焙：把选中的资产和驱动放进刚体世界模拟，逐帧烘焙为关键帧；烘焙期间可按 Esc 取消。
- [x] Rig／绑定构建：把烘焙好的动画转成骨架与蒙皮网格，自动逐帧校验；支持原物体切换、合并锚定碎块和独立清除绑定。
- [x] GameExport／游戏导出：把绑定导出为 FBX，内置虚幻引擎与 Unity 轴向预设（尚未在引擎内逐项验证）。

## Agent 与人工工作流

从磁盘上的普通网格创建新作品，或使用本地 CLI、MCP 检查、重算、比较和验收独立副本，见[Agent 工作流](doc/使用说明/Agent工作流.md)。原有 N 面板继续提供完整的手工编辑；管线面板新增了“检查几何”。格式 3 不迁移旧资产，请保留旧文件，并使用原始模型重建。

## 安装

在项目根目录运行以下命令，把路径替换为本机 Blender 可执行文件：

```powershell
.\install.bat 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe'
```

脚本会打包、安装并启用扩展，再核对文件一致性和注册状态。开发验证时可用环境变量指定临时用户目录，见[开发文档](doc/开发文档/Developer.md)。

加 `-package` 参数只打包不安装，ZIP 输出到项目根目录：`.\install.bat 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe' -package`。安装后重启 Blender 生效。

## 基本用法

需部署后台客户端时，另运行以下命令。从同一扩展 ZIP 生成独立分发包，解压后在包含 host、source 的目录下用 Python 3.13 运行。无需把宿主复制进 Blender 插件目录。

```powershell
.\install.bat 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe' -package /nopause
uv run python scripts/build_agent.py .\quick_destruction-1.0.0.zip
```

### N 面板

1. 在物体模式下选中网格，按 N 打开侧栏，切到 QuickDestruction 标签页。
2. 网格破碎：选定破碎方式，点击生成按钮。
3. 物理设置：选中碎块，设置材料、受击前状态或固定碎块，点击应用物理。
4. 破坏驱动：点击爆炸或推力，移动和缩放驱动物体调整范围。计划预览默认开启，可直接查看起动速度和锚定标记。
5. 模拟烘焙：需要地面时先点添加预设地面，再选中碎块点击烘焙模拟，完成后按空格播放查看。
6. 绑定构建：点击构建绑定。
7. 游戏导出：点击导出 FBX。
8. 迭代与回退：需要重跑过期阶段、按阶段回退、还原到源物体或改模后按配方重建，都在顶部的破坏管线面板操作。

完整操作与调整方法见[快速上手](doc/使用说明/快速上手.md)。各步都支持 Ctrl+Z 撤销，带参数的面板也都支持保存预设和读回当前资产已应用的设置。

## 文档

| 文档 | 内容 |
| --- | --- |
| [快速上手](doc/使用说明/快速上手.md) | 从模型到导出的完整流程、迭代回退与常见边界 |
| [MeshFracture](doc/使用说明/MeshFracture.md) | Voronoi 切割、部件转碎块、按 UV 岛拆分、原地重建与资产身份 |
| [Physics](doc/使用说明/Physics.md) | 材料预设、受击前状态、底部锚定、固定碎块与无损移除 |
| [Drivers](doc/使用说明/Drivers.md) | 爆炸与推力、衰减公式、计划预览与兼容驱动类型 |
| [Simulation](doc/使用说明/Simulation.md) | 烘焙流程、起动受阻、取消复位、状态判定与实测耗时 |
| [Rig](doc/使用说明/Rig.md) | 绑定构建、共用骨架、原物体切换、合并锚定碎块与检查项 |
| [GameExport](doc/使用说明/GameExport.md) | 引擎预设、动画范围裁剪、终局姿态文件与 FBX 导出 |
| [Architecture](doc/开发文档/Architecture.md) | 分层约束、统一管线与事务、工具接入、资产契约与阶段 API |
| [Translations](doc/开发文档/Translations.md) | 语言文件格式与自动检查规则 |
| [Developer](doc/开发文档/Developer.md) | 环境配置、代码检查、测试、测速与打包安装 |
| [Notice](doc/开发文档/Notice.md) | 遗留缺陷、已修问题经验与验证命令 |
