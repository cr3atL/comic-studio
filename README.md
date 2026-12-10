# 漫创工坊 ComicStudio

Windows 上的漫画与漫剧创作工作台，支持漫画分镜整理、图像处理、配音，以及导出剪映草稿、SRT 和 MP4。

仓库跟踪程序源码、测试、启动脚本和预设配置。工程数据、导出文件、运行日志、浏览器缓存和便携版二进制组件均排除在 Git 跟踪范围之外。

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

每次发布都更新[程序版本](源码备份_comic-studio/comicstudio_version.py)和[更新记录](CHANGELOG.md)，将新版本放在更新记录最上方。测试通过后把源码提交到 `main` 并推送，然后在仓库根目录使用已登录的 GitHub CLI 发布。

```powershell
python .\源码备份_comic-studio\publish_release.py
```

发布脚本核对工作区、远端 `main`、版本顺序及更新记录，并从该提交的标签创建 GitHub Release。可在 GitHub 的 Releases 页面下载对应标签的源码归档。
