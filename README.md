# 漫创工坊 ComicStudio V10

Windows 上的漫画与漫剧创作工作台，支持漫画分镜整理、图像处理、配音，以及导出剪映草稿、SRT 和 MP4。

仓库跟踪程序源码、测试、启动脚本和预设目录。工程数据、导出文件、运行日志、浏览器缓存和便携版二进制组件均排除在 Git 跟踪范围之外。

## 从源码启动

在仓库根目录使用 PowerShell 和 Python 3.12 执行：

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
