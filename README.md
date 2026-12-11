# QuickDestruction

> 本插件代码由 AI 辅助编写，稳定性仍在持续验证中。

QuickDestruction 是面向 Blender 5.2 及以上版本的模型破碎与破坏模拟插件。所有工具以独立面板排在 3D 视图侧栏的 **QuickDestruction** 标签页（中文界面显示为“快速破坏”）里，自上而下对应完整流程：

- [x] **MeshFracture／网格破碎**：提供 Voronoi 切割、部件转碎块和按 UV 岛拆分三种方式，每个源物体的输出是一个破碎资产。Voronoi 算法派生自 [object_fracture_cell](https://projects.blender.org/extensions/object_fracture_cell)。
- [x] **Physics／物理设置**：按材料建立刚体、计算质量、把原点移到质心，设置受击前状态、底部锚定和手动固定碎块。
- [x] **Drivers／破坏驱动**：用可移动、可缩放的物体布置爆炸与推力，物体形状就是作用范围，并在视口里预览每块碎块的起动速度和锚定标记。
- [x] **Simulation／模拟烘焙**：把选中的资产和驱动放入刚体世界模拟，逐帧烘焙为关键帧，过程中可按 Esc 取消。
- [x] **Rig／绑定构建**：把烘焙好的动画转成骨架与蒙皮网格，自动逐帧校验。支持原物体切换和合并锚定碎块。
- [x] **GameExport／游戏导出**：把绑定导出为 FBX，内置虚幻引擎与 Unity 轴向预设（尚未在引擎内逐项验证）。

## 安装

在项目根目录运行，把路径替换为本机 Blender 可执行文件：

```powershell
.\install.bat 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe'
```

脚本会调用指定的 Blender 打包、安装并启用扩展，再核对文件一致性和注册状态。开发验证时可用环境变量指定临时用户目录，详见[开发文档](doc/开发文档/Developer.md)。

加上 `-package` 参数只打包不安装，ZIP 文件输出到项目根目录：`.\install.bat 'C:\Program Files\Blender Foundation\Blender 5.2\blender.exe' -package`。安装完成后重启 Blender 生效。

## 基本用法

1. 在物体模式下选中网格，按 **N** 打开侧栏，切到 **QuickDestruction** 标签页。
2. **网格破碎**：选择破碎方式并点击生成按钮。
3. **物理设置**：选中碎块，设置材料、受击前状态或手动固定不动的碎块，点击 **应用物理**。
4. **破坏驱动**：点击 **爆炸** 或 **推力**，移动和缩放物体摆放范围。计划预览默认开启，可直接查看起动速度和锚定标记。
5. **模拟烘焙**：需要地面时先点 **添加预设地面**，再选中碎块点击 **烘焙模拟**，完成后按播放查看动画。
6. **绑定构建**：点击 **构建绑定**。
7. **游戏导出**：点击 **导出 FBX**。

完整操作与调整方法见[快速上手](doc/使用说明/快速上手.md)。各步支持 **Ctrl+Z** 撤销，带参数的面板都支持保存预设。

## 文档

| 文档 | 内容 |
| --- | --- |
| [快速上手](doc/使用说明/快速上手.md) | 从模型到导出的完整流程、修改重来与常见边界 |
| [MeshFracture](doc/使用说明/MeshFracture.md) | Voronoi 切割、部件转碎块、按 UV 岛拆分、命名与资产身份 |
| [Physics](doc/使用说明/Physics.md) | 材料预设、受击前状态、底部锚定、固定碎块与应用细节 |
| [Drivers](doc/使用说明/Drivers.md) | 爆炸与推力、衰减公式、计划预览，以及旧驱动类型的规则 |
| [Simulation](doc/使用说明/Simulation.md) | 烘焙流程、起动受阻、取消复位、状态判定与实测耗时 |
| [Rig](doc/使用说明/Rig.md) | 绑定构建、共用骨架、原物体切换、合并锚定碎块与检查项 |
| [GameExport](doc/使用说明/GameExport.md) | 引擎预设、动画范围裁剪、终局姿态文件与 FBX 导出 |
| [Architecture](doc/开发文档/Architecture.md) | 分层约束、工具接入、资产契约、数据归属与阶段 API |
| [Translations](doc/开发文档/Translations.md) | 语言文件格式与自动检查规则 |
| [Developer](doc/开发文档/Developer.md) | 环境配置、代码检查、测试、测速与打包安装 |
| [Notice](doc/开发文档/Notice.md) | 遗留问题、已修缺陷经验与验证命令 |
