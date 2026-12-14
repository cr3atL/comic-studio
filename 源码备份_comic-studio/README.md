# 漫创工坊 ComicStudio

一款本地离线运行的漫剧/漫画全流程创作工作台（无账号限制、无会员限制），自动只读复用本机已下载的 Real-ESRGAN 超分引擎、LaMa 擦字模型与多语言字体库。

## 核心功能
- **分镜总览**：批量导入图片、排序、编辑分镜旁白与时长、一键还原原图
- **漫画智能切图**：自动识别条漫/长图留白缝隙切分，或按固定高度等分切割
- **视频抽帧去重**：OpenCV 抽帧 + 图像结构/直方图相似帧去重
- **桌面擦图**支持画笔涂抹和撤销。完整便携包内含 LaMa 和 OpenCV。LaMa 组件缺失或运行失败时会改用 OpenCV，复杂纹理的修补效果可能有差异。
- **Real-ESRGAN 动漫超分**：Vulkan GPU 加速 2x / 3x / 4x 批量画质增强
- **多语言嵌字与配音**：点击图片定位嵌字（支持简/繁/英/日/韩/泰字体）+ Edge-TTS 免费批量配音并自动同步分镜时长
- **一键导出剪映草稿**：自动生成标准剪映 PC 草稿（图片轨 + 运镜关键帧 + 配音轨 + BGM + 同步字幕轨）
- **导入剪映草稿**：支持直接选择加密 .jypack，离线读取主画面、字幕和配音。加密包的多轨时间线另存为项目目录里的 jianying/恢复草稿.jypack，可导回剪映。

## 启动方式
生产版双击上一级目录里的 `漫创工坊.exe`。开发机安装 PyQt6、PyQt6-WebEngine、Pillow、
NumPy、OpenCV、Edge-TTS 和 PyCryptodome 后，可用 `python desktop/main_app.py` 启动桌面版。
`app.py` 和 `static/` 是独立的旧版 Flask 网页工作台。

## 诊断与发布

- 普通启动写入便携目录的 `data/logs/comicstudio.log`。右下角的「日志」按钮打开目录。
- 剪映草稿导入在普通日志记录解密结果、备份配置补齐、缺失素材和导入结果。
- `--debug` 记录详细进度，便携包根目录的「诊断模式启动.bat」会传入该参数。
- 本地验证可使用 Python 3.12 与保留的 V10 原始 EXE 构建单独的测试程序。从上一级便携目录执行以下命令，测试 EXE 会复用同目录下的 `_internal`。正式版使用下一节的双程序构建流程，保留支持安装恢复的「漫创工坊.exe」入口。

```powershell
python .\源码备份_comic-studio\rebuild_portable.py .\漫创工坊.exe.v10-original.bak .\漫创工坊-待验证.exe
```

测试 EXE 可传入 `--diagnostics-check` 进行无界面启动自检。自检结果写入普通日志。

## 构建带自动更新的便携版

在仓库根目录使用与现有运行时匹配的 Windows x64 Python 3.12、项目依赖及系统 .NET Framework 4 编译器。原始 EXE、`_internal/`、`tools/` 和官方素材来自构建机的便携目录。签名私钥路径由发布端通过 `COMICSTUDIO_SIGNING_KEY` 提供。首次生成启动器使用仓库内固定的公钥。

构建完整便携包时，`build_portable_bundle.py` 按 `portable_tools.sha256` 逐个校验并装入 LaMa 程序和模型、Real-ESRGAN 超分、Piper 中文离线配音、字体及 FFmpeg。工具文件缺失或内容不符时构建失败。更换运行组件时需复核文件来源和所需依赖，同步更新清单。增量更新和迁移包不包含整套工具。旧安装目录未配齐组件时，请使用完整便携包。

```powershell
$src = ".\源码备份_comic-studio"
$program = ".\release-assets\program-1.2.0"
$out = ".\release-assets\v1.2.0"
$pub = Join-Path $src "release_public_key.pem"
python "$src\rebuild_portable.py" ".\漫创工坊.exe.v10-original.bak" $program --public-key $pub
python "$src\official_assets.py" build --output-dir $out
python "$src\release_assets.py" $program $out --private-key $env:COMICSTUDIO_SIGNING_KEY
python "$src\build_portable_bundle.py" $out --commit (git rev-parse HEAD)
```

签名清单会绑定当前提交、版本、更新说明与包摘要。若某次更新还需替换特定运行文件或程序目录中的素材清单，可用 `release_assets.py --components` 提供明确的 JSON 路径数组，并把这些文件放入构建目录。

源码提交推送到 `origin/main` 后，使用已获得发布权限的 GitHub CLI 创建并核验草稿。加入 `--publish` 会把核验通过的草稿设为最新正式版。

```powershell
python "$src\publish_release.py" --assets $out --public-key $pub --extra "$out\ComicStudio-1.2.0-windows-x64-portable.zip" --extra "$out\comicstudio-media-v1.2.0.zip" --extra "$out\comicstudio-ocr-v1.2.0.zip" --extra ".\assets\official_assets.json" --publish
```
