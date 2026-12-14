# 漫创工坊 ComicStudio

Windows 上的漫画与漫剧创作工作台，支持漫画分镜整理、图像处理、配音，以及导出剪映草稿、SRT 和 MP4。

启动时先显示创作大厅。点击作品封面或选择分集可打开双屏工作台。点击「返回大厅」或关闭工作台窗口会保存并回到大厅。再次打开分集时恢复其标签页、阅读位置和分镜编辑位置。「恢复最近删除」可找回上一次移除的作品或分集及其媒体和编辑历史。

大厅「工具 → 文案与改稿指南」可离线查看漫画采集、按配音气口断句和逐格改稿示例。配套资料为[黑夜漫谈 AI 文案指令 SOP v1.3](docs/writing/script-sop.md) 和[新人改文手册](docs/writing/editing-handbook.md)。

## 下载与安装

从[正式版本](https://github.com/cr3atL/comic-studio-v10/releases/latest)下载 Windows x64 附件。

- **首次安装或补齐工具**　下载名称以 `-portable.zip` 结尾的便携包，完整解压到可写的新目录，双击「漫创工坊.exe」。从 1.2.4 起，完整包包含 LaMa 擦图、OpenCV 快速修补、Real-ESRGAN 超分、Piper 中文离线配音、字体、特效、转场、音效、OCR 和 FFmpeg。超分需要支持 Vulkan 的显卡和驱动。工作台采集使用本机安装的 Google Chrome Stable。
- **从 V10 迁移**　关闭旧程序。原目录含 `_internal/python312.dll` 且使用同一套 V10 运行组件时，将 `-migration.zip` 解压至原目录即可。如果运行环境不同或版本不明，先把完整便携包解压到一个新目录，再把旧版的 `data/`、`settings.json`（如有）和自备工具复制到新目录。原来单独存放的作品仍可通过原设置中的 `data_dir` 打开。
- **下一次更新**　大厅发现正式新版后，点击「更新到…」即可升级。完成后大厅自动显示本版更新日志，也可以从侧栏的「更新说明」回看。私有仓库阶段可使用已授权的 GitHub CLI 账户或环境变量 `COMICSTUDIO_READ_TOKEN` 提供读取权限；公开仓库支持免登录检查。
- **单独补素材**　`comicstudio-media-v*.zip` 和 `comicstudio-ocr-v*.zip` 均包含 `assets/` 目录，可解压到便携程序根目录。独立工具及自备模型仍可沿用原便携目录中的配置。

## 从源码启动

在仓库根目录使用 PowerShell 和 Python 3.12 执行。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe .\源码备份_comic-studio\desktop\main_app.py
```

运行数据保存在 `data/`，本机设置保存在 `settings.json`。使用离线 OCR、LaMa 擦字、Real-ESRGAN 超分、Piper 配音、FFmpeg 渲染或内置媒体素材时，请从便携包补齐对应的 `tools/` 组件与 `assets/` 素材目录。重新打包便携版需要原始 V10 可执行文件与 `_internal/` 运行环境，详见[源码说明](源码备份_comic-studio/README.md)。

## 运行测试

```powershell
Push-Location .\源码备份_comic-studio
..\.venv\Scripts\python.exe -m unittest discover -s tests
Pop-Location
```

## 版本与发布

首个正式版本为 `1.0`，Git 标签为 `v1.0`。后续使用 `主版本.次版本.修订号`。兼容性修复递增修订号（如 `1.0.1`），新增兼容功能递增次版本（如 `1.1.0`），不兼容变更递增主版本（如 `2.0.0`）。已发布的版本号与标签固定。

每次发布都更新[程序版本](源码备份_comic-studio/comicstudio_version.py)和[更新记录](CHANGELOG.md)，将新版本放在记录最上方。正式包使用仓库内的 RSA 公钥验签，发布方在独立签名环境保管对应私钥。测试完成后从同一个源码提交构建便携包和签名清单，校验草稿的附件后再发布为最新正式版。具体命令见[源码说明](源码备份_comic-studio/README.md)。
