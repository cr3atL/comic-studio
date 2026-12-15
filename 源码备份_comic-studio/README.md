# 漫创工坊 ComicStudio

漫剧与漫画创作工作台。切图、编排和导出可在本地完成。AI 初稿与视觉分析可通过本机已登录的 Antigravity CLI 或 Codex CLI 运行。

## 从切整话到智能编排

1. 在本地漫画里点「切整话」。网页选择「滚屏后筛选取景」，也可沿用快速导入。在筛选窗口选择目标画幅，点「取景 / 拆镜」调整范围。连续动作可以保留整格，明确要分成多行时再拆镜。导入后，分镜的关键帧菜单可从原格重新取景。
2. 需要写稿时点「AI 初稿」。先确认所选范围和画幅，再生成。原格用于理解上下文，已有口播保留。纯对白可归入相邻主镜，空文案仍占一行，建议删的镜头由作者决定去留。应用前可检查每一行。
3. 精修文案和删图，完成配音或导入字幕。点「智能编排」，选全部或当前分镜。默认本地运行，当前分镜沿用工程画幅。保留手动设置时尊重已锁定的参数。关闭该选项会允许重新生成手动运镜等内容。
4. 在「复核」拖动时间轴，查看字幕开始时的取景和配效时间。按字幕分段切镜时，文案与声音仍只对应一行。可筛选待复核项、定位原行或撤销已应用的结果。更改图片、口播、配音或字幕后，重新编排受影响的镜头。
5. 导出剪映或 MP4 时保持相同画幅。画幅改变后需要重新计算取景。MP4 可渲染本机可用的素材，剪映专有特效和转场需在剪映中查看。

### 在「智能编排」选择剪辑方案

每次选择一个方案。复核后点「应用编排」写入工程，取消会保留原有分镜。

| 剪辑方案 | 适合的画面 | 编排方式 |
|---|---|---|
| 开发版 | 同一张长图有多个主体，想让画面跟着台词变化 | 按最终字幕匹配主体。可选本地或 AI，在同一行内分段切镜。 |
| V2 版 | 希望每格一个镜头，整集节奏统一 | 本地分析图片比例和文案，按规则安排开场、交替运镜、音效和转场。无需 AI 账号。 |
| 融合升级版 | 既要按台词切镜，也要统一开场和运镜节奏 | 保留字幕对应的多段取景，在适用的镜头加入 V2 运镜与配效规则。可选本地或 AI。 |

V2 版和融合升级版导出时，超过 14 个视觉字宽的字幕会在原句时段内拆成连续的单行字幕。导出剪映草稿时会检查素材引用、轨道时长、字幕和关键帧。部分旧版音效需要本机已有素材，缺失时会提示复核。剪映专有效果请在剪映中确认，MP4 使用本地可渲染的素材。

### 可选的 AI 功能

在「AI 初稿」或「智能编排」中选择已安装并登录的平台。模型栏首项为「默认」。Antigravity 其他选项来自本机 `agy models`，默认沿用其会话设置。Codex 通过本机 CLI 的 `model/list` 获取可用的图片模型，默认使用平台标记的默认模型，未标记时沿用 CLI 设置。点「刷新」可重新查询，读取失败时仅保留「默认」。本地编排不启动 CLI。

使用 AI 会通过本机 CLI 发送所选范围内的原格缩略图、局部图、文案与字幕等信息，可能产生云端会话和账号费用。选中风险镜头复核会额外发送对应实际取景。只在拥有素材授权时使用。

按分镜 ID 核对结果，每 4 镜一批。相邻格用于衔接，原格、图文、平台、模型选择或上下文变化会影响缓存。工程下的 .direction-cache 保存模型返回的结构化内容，可能含文案，不随交接包分发。初稿中断不会写入半份稿，重试可复用已完成批次。编排遇到模型异常时保留已有方案或标记本地回退结果。取消应用不会撤回已发出的请求。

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

## 作品库与更新保护

- 桌面入口在单实例检查前确认作品库。配置中的相对路径以程序目录为基准。已选作品库缺失或不可写时停止自动进入，用户可以重新检测或主动选择。若配置损坏，先保留文件并修复或还原 `settings.json`。
- 试启动使用旧进程提交的实际数据目录，检查原库读写权限，记录在 `.comicstudio-update/data-location.json`。只有与已提交安装 ID 匹配的记录才用于下一次启动。冲突需要用户选择。选择写入 `settings.json`，本次运行仍固定使用原库。
- 备份只收录 `projects/`、`deleted_projects/`、`voices/`、`剪映草稿/` 和 `JianyingPro_Drafts/` 内的创作文件。排除工作区浏览标签记录、常见配置和密钥文件。ZIP64 无加密，逐文件 SHA-256 仅检查完整性。恢复会重定位工程及历史中的库内路径，清空识别出的库外引用，保留原 ZIP。加密草稿和 `.jypack` 原样复制，需在剪映中另行检查引用。
- 自动检查复用一小时内的结果，失败后延迟 1 至 60 分钟再检查。手动检查可跳过本地等待，服务端限流时间优先。临时断网或限流时允许沿用 24 小时内已查询到的新版本。只从固定官方仓库构造该版本的匿名下载地址，清单、签名、包和文件校验保持生效。缓存位于 `.comicstudio-update/release-cache.json`。
- 专项测试可在源码目录运行 `python -m unittest tests.test_data_location tests.test_workspace_backup tests.test_backup_dialog tests.test_update_network`。打包演练 `python tests/update_ui_probe.py` 使用临时密钥和本机测试源，需要原始 V10、运行库和 FFmpeg。请在隔离副本中运行。

## 诊断与发布

- 普通启动写入便携目录的 `data/logs/comicstudio.log`。右下角的「日志」按钮打开目录。
- 剪映草稿导入在普通日志记录解密结果、备份配置补齐、缺失素材和导入结果。
- `--debug` 记录详细进度，便携包根目录的「诊断模式启动.bat」会传入该参数。
- 本地验证可使用 Python 3.12 与保留的 V10 原始 EXE 构建单独的测试程序。从上一级便携目录执行以下命令，测试 EXE 会复用同目录下的 `_internal`。正式版使用下一节的双程序构建流程，保留支持安装恢复的「漫创工坊.exe」入口。

```powershell
python .\源码备份_comic-studio\rebuild_portable.py .\漫创工坊.exe.v10-original.bak .\漫创工坊-待验证.exe
```

测试 EXE 可传入 `--diagnostics-check` 进行无界面启动自检。自检结果写入普通日志。

## 工程与组件维护

- 桌面和网页共用工程存储及回收区。新版网页把读取时的版本随请求发送，冲突时保留磁盘版本。旧网页未传版本时只能发现一次请求期间的竞争。升级后请重新加载网页。旧版程序不参与本版写锁，请勿同时操作同一分集。
- 从本机服务提供的地址访问网页。跨域站点、局域网代理及直接从文件打开的网页无法调用本地接口。
- 缺少图片、配音、备份图或主音轨时，可复制交接问题清单。无引用的空分镜和纯文案可正常交接。跨机器迁移前用「备份与恢复」保留工程历史，另行保管库外素材及个人配置。
- 在大厅「工具 → 组件检查」选择一行，可查看缺失项、调整自定义路径或校验官方文件。自定义工具优先，校验只覆盖官方文件。OCR 模型和字典随 OCR 素材包核验。切换独立组件不会覆盖随包工具。

### 离线组件包

在独立仓库根目录执行。`$runtime` 指向已审核的便携构建输入，`$output` 指向空的本地输出目录，`$previous` 为上个版本的工具清单。

```powershell
python -B .\源码备份_comic-studio\component_pack.py $runtime $output all --previous $previous
```

支持 `ffmpeg`、`fonts`、`lama_model`、`lama_worker`、`piper`、`realesrgan`。去掉 `--previous` 并指定单个组件可生成修复包。Piper 会包含三份已核验的运行库副本。安装时严格读取本程序内置的文件清单，逐项比对 SHA-256，验证后才切换 `.components` 内的激活标记。回退只停用独立包，保留组件文件。换用其他清单的程序不会启用不匹配的独立包。

这些 ZIP 仅用于本地补装和验收。当前正式更新协议不包含独立组件附件。变更基础工具仍需重新评估旧设备兼容性、授权和正式分发方案。

### Windows 自动验收

在独立环境安装 `requirements-ci.lock` 后从源码子目录执行下列命令。GitHub 工作流仅有仓库读取权限，不创建版本或上传文件。

```powershell
node --check static/app.js
python -B asset_review.py
python -B ci_check.py
```

源码检查不依赖本地大文件。补充验收使用真实 OCR 模型、两份素材附件、Windows 原生浏览器以及隔离的程序副本。运行 `asset_review.py --pack-dir <附件目录> --strict --output <新文件.json>` 核对实际附件，退出码 1 表示记录或文件不一致，2 表示还有待复核项。核验范围和证据缺口会写入报告。分发前逐项核对授权记录和交付方式。

## 构建带自动更新的便携版

默认精简发布 **6 个附件**。旧更新器下载增量包、原清单和原签名，迁移包用于兼容安装。新增的 `-release.json` 与 `-release.json.sig` 由发布端核验，覆盖本版 4 份原附件和复用的 4 份基础附件，并绑定版本、提交、发布说明摘要和来源。完整包、媒体、OCR 和素材清单使用 [1.3.0 正式版](https://github.com/cr3atL/comic-studio/releases/tag/v1.3.0) 的固定链接。保留全部被引用的正式附件。

### 1. 离线检查组件

从独立源码仓库根目录执行。使用专门的 Windows x64 CPython 3.12.10 环境，按 [requirements-build.lock](../requirements-build.lock) 安装构建依赖。构建环境用无界面的 OpenCV，避免同时安装其他 OpenCV 发行包。`build_inputs.json` 固定 Python DLL、编译器、参与打包的标准库、签名依赖和原始 V10 程序的摘要。换环境后先查明差异并重新验收，禁止自动用当前机器覆盖锁文件。

`$runtime` 指向已核验的构建输入目录，含 `_internal/`、`tools/` 和 `assets/` 中的 MOV 与 ONNX 文件。其余源码、资源清单和写作指南取自当前仓库。每步检查退出码，遇到非零返回值立即停止。

```powershell
$src = ".\源码备份_comic-studio"
$runtime = (Resolve-Path ".").Path  # 可改为独立的构建输入目录
$pub = Join-Path $src "release_public_key.pem"
python -B "$src\publish_release.py" --check-inputs --runtime-root $runtime
```

此命令只读取文件，不访问 GitHub、不需要私钥。依据 `release_base.json`、`portable_runtime.sha256` 和 `portable_tools.sha256` 核对工具、运行库、素材、许可证、启动器源码、公钥与依赖声明。运行库目录出现多余文件或链接会停止构建。三份写作指南从源码取用。组件变化先审核文件来源与哈希，再决定是否转完整发布。

### 2. 从已测试的干净提交构建

在干净的提交上修改并提交程序版本和更新记录。精简版须在本版 `CHANGELOG.md` 段落中写入以下首次安装链接，再生成签名。旧启动器沿用原公钥和签名仓库标识。不要在签名后编辑 GitHub 发布正文。

> 首次安装请下载 https://github.com/cr3atL/comic-studio/releases/download/v1.3.0/ComicStudio-1.3.0-windows-x64-portable.zip ，解压到新目录，从大厅升级。已安装用户可直接在大厅更新。

```powershell
$version = python -B -c "import sys; sys.path.insert(0, r'$src'); from comicstudio_version import APP_VERSION; print(APP_VERSION)"
$program = ".\release-assets\program-$version"
$out = ".\release-assets\v$version"
python -B "$src\rebuild_portable.py" ".\漫创工坊.exe.v10-original.bak" $program --public-key $pub
python -B "$src\release_assets.py" $program $out --private-key $env:COMICSTUDIO_SIGNING_KEY
$flags = @("--assets", $out, "--public-key", $pub, "--runtime-root", $runtime)
# 精简发布执行以下两行，完整发布改用第 3 步
python -B "$src\publish_release.py" @flags --seal $env:COMICSTUDIO_SIGNING_KEY
python -B "$src\publish_release.py" @flags --plan
```

程序目录应是新路径。构建生成 `build-record.json`，签名前复核提交、构建输入、公钥、程序和启动器，记录不进入客户端。`--seal` 仅在签名环境离线生成全附件清单和签名。`--plan` 仅用公钥复核，打印待传附件、总字节数、摘要和复用链接。预览或发布不会重新签名。精简模式只允许主程序与三份写作指南，版本必须高于基础包。

签名私钥由指定的签名保管人保管，密钥路径位于源码、构建输入和发布目录之外。由另一位指定的恢复负责人保管加密离线备份，按组织流程分离保管口令。发布负责人在正式使用前记录两位负责人和恢复演练日期，使用隔离环境恢复密钥、对测试消息签名并用仓库公钥验证。备份、口令和私钥均不得提交或上传。丢失原私钥时暂停发版，旧启动器无法验证新密钥。

### 3. 组件变化时才制作完整包

确需更新运行工具、模型、运行库或其他基础内容时，先验证老设备是否能直接升级。完整包内的工具不会随增量更新下发。任何需要旧版设备先安装新工具才能启动的版本，不得直接向原更新通道发布。

按第 2 步准备签名附件，跳过精简预览，改用以下完整流程。先同步本版的素材清单版本与摘要。`official_assets.py` 使用当前源码根目录的完整素材，`--runtime-root` 对应的 MOV 与 ONNX 也应与清单一致。

```powershell
python -B "$src\official_assets.py" build --output-dir $out
python -B "$src\build_portable_bundle.py" $out --commit (git rev-parse HEAD) --runtime-root $runtime
$flags += "--full"
python -B "$src\publish_release.py" @flags --seal $env:COMICSTUDIO_SIGNING_KEY
python -B "$src\publish_release.py" @flags --plan
```

`--full` 包含 8 个原附件及 2 个全附件校验文件。额外的 `official_assets.json` 取自仓库 `assets/`。历史 `--extra` 参数只接受标准附件路径。新基础包完成正式发布和验收后，将预览输出的 `next_base` 对象单独提交为 `release_base.json`，同步更新说明链接。禁止把尚未发布的草稿设为基础包。

### 4. 创建草稿与正式发布

确保已授权的 GitHub CLI 可用，当前分支是干净的 main，且与 origin/main 一致。下列第一条命令会推送正式标签并创建或复用草稿，第二条会公开为最新正式版。只预览时使用上面的 `--plan`。

```powershell
python -B "$src\publish_release.py" @flags
# 草稿、跨版本安装与回退验证均通过后执行
python -B "$src\publish_release.py" @flags --publish
```

精简发布在创建标签前与正式公开前核对基础包标签、附件大小、SHA-256 和匿名下载链接。上传中断后用原签名产物重跑草稿命令。只补传仍然缺失的附件，单个未完成上传的文件从头重传。同名冲突或状态异常时保留草稿并停止。

回下载超过 32 MiB 的附件时，实际分块保存在 `%TEMP%\ComicStudio-release-checks`。预留至少相当于大附件总量的空间。中断重试时核对草稿与远端附件身份、摘要及已保存的每段字节，跳过内容一致的段。校验成功即清理对应缓存。`--publish` 只提升已有且附件完整的草稿。提交、远端标签、发布正文、签名、附件集合或摘要异常时停止。若公开请求后连接中断，先核对远端正式版和最新标签，避免重复操作。
