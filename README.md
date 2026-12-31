# bili-recipe-notes

本项目从 Bilibili、抖音公开视频和本地 MP4 生成**个人学习用**菜谱笔记，提供 React 厨房管理工作台、家庭点餐客户端和 Python CLI。

家庭服务器使用同一套 React 前端与 FastAPI 服务：`http://服务器:8765/admin/` 是需要管理员密码的管理工作台，`http://服务器:8765/` 是多人共享点餐客户端。管理页按首页、菜谱库、审核工作台、采集与生成、任务中心、设置与数据组织；模型和目录等低频配置统一放在设置页。点餐默认也需要独立密码，通过后输入设备名称即可加入，之后菜谱、心得、套餐和当前本餐会自动同步；管理员可关闭点餐页面、调整密码要求或锁定新设备加入。点餐菜单支持主菜、肉类、海鲜、主食、面条、糕点等重叠分类与搜索组合筛选，管理页可逐项或批量上下架菜谱，首次升级默认全部上架。当前上架菜品还可一键生成适合转发的 Chef Zhai 菜单长图，或导出 300 DPI 的 A4 分页图片用于打印。开发说明见 [`mobile/README.md`](mobile/README.md) 和 [`web/README.md`](web/README.md)。

点餐页再次进入时先在线验证访问权限，再显示本机缓存并后台更新菜单。首次同步每页下载 40 条菜单摘要。点击菜名或图片时按需获取详情，后台优先补齐本餐、收藏和常做的菜（至少两条心得，最多 30 道）。其他详情保留最近查看的 100 道，超出后保留摘要。星标收藏仅保存在当前浏览器，清除站点数据会丢失收藏和未同步操作。IndexedDB 按菜谱 ID 保存变更和分页位置，中断后可继续。图片缓存预算 128 MiB，优先淘汰久未使用的图片，待上传的心得照片受保护。

## 管理员与点餐密码

在管理页的 **设置与数据 → 存储用量** 可按用途查看当前菜谱库和数据目录的磁盘占用。选帧下载按任务是否已结束单列，刷新可重新统计。

在同一页登记视频链接，也可从菜谱详情进入。确认纯广告、节日祝福或直播预告后，系统在 `.link-only/sources.json` 保存链接与简介，并将对应历史菜谱、字幕、图片和下载移入回收站。后续任务按视频及分 P 跳过下载和生成。“恢复采集”允许重新提交，“还原”会恢复原文件并解除跳过，遇到同名文件会停止。含多道菜的来源需单独核对。

首次启动或升级后，管理接口默认锁定，没有通用默认密码。打开 `/admin/`，使用服务器数据目录中的 `state/admin-setup-token` 一次性初始化口令，设置自己的管理员密码（8–128 个字符）。默认数据目录下的口令文件是 `data/state/admin-setup-token`；初始化后文件会删除。只有能读取服务器文件的人可以完成首次设置，普通访客不能抢先注册管理员。

登录后在 **设置与数据 → 访问与密码** 中管理：

- 管理员密码：始终需要，修改时核对当前密码，其他管理员登录立即失效。
- 开启点餐页面：默认开启；关闭后已有设备也不能同步、查看图片或提交点餐。
- 点餐需要密码：默认开启。为家人设置独立点餐密码；尚未设置时访客不能进入。关闭密码要求后，可直接进入点餐页面，但不能访问管理工作台。

管理员登录有效时可预览已开启的点餐页面。点餐密码和设备凭证不能用于管理员登录。改动点餐开关、密码要求或密码会撤销旧点餐会话，重新开启或改密后需要重新登录。管理员登录有效期 12 小时，点餐登录有效期 7 天；可主动退出。旧版 Streamlit 兼容管理页同样要求管理员密码。

页面和后端 API 都执行权限检查，访问配置实时生效。新页面登录前不会展示离线缓存；已打开页面定期检查权限，失联或登录失效后回到验证页面。旧设备授权记录保留，但仅凭旧设备令牌不能绕过新增密码。旧 Flutter 客户端暂未实现密码登录：默认密码保护下不能连接；管理员主动关闭点餐密码要求后可继续使用旧客户端。

密码使用带随机盐的 PBKDF2 哈希保存，会话只保存令牌哈希；登录失败有次数限制。配置存于数据目录 `state/access-control.json`，不通过常规设置接口返回，也不随导出包迁移。迁移服务器后需重新设置管理员访问。忘记管理员密码时，可在服务器本机执行下面的命令，交互输入新密码；该操作撤销全部已登录会话：

```bash
.venv/bin/python -m bili_recipe_notes.access_control reset-admin
```

管理页的 **任务中心 → 新建 AI 任务 → 菜品介绍**可启动介绍生成任务，使用“设置与数据”中的模型配置；菜谱库批量操作和菜谱详情也提供入口。默认将全部可展示且已上架、没有有效介绍的菜加入待执行列表，首批执行 10 道后自动暂停；其余菜保留在列表中，可调整下批数量继续。任务支持进度、预计剩余时间、暂停、续跑和失败重试，关闭浏览器后继续运行。未补充介绍的菜仍展示已有用料与做法。这个任务与 AI 审核归类独立，不改变审核或上下架决定。

可选“联网查找背景与起源”会向 Bing 发送菜名和部分主料名称，读取最多 3 条搜索摘要，不抓取完整网页。背景与起源只采用摘要中的可核查原文片段，注明来源与“可能相关／尚待核实”等匹配提示；菜名或用料对不上、模型判定不匹配或没有引用依据时不补写历史。搜索失败仍可生成本菜简介，并显示检索失败提示。搜索结果不是已核实史实，也不代表对应视频中的这份菜。

每份菜谱的原稿介绍保存在 `recipe.dish-info.json`，整理稿介绍独立保存在 `recipe.reading-info.json`。任务与覆盖前历史保存在输出根目录 `.dish-info/`。原始菜谱、字幕、笔记和审核文件保持原样。新介绍优先使用有效的整理稿，并以 `based_on_reading` 标记，只在相应版本展示。旧库在原文件中保存的整理稿介绍仍可读取。缺少可靠做法的整理稿跳过生成。菜谱核心内容、来源或所依据的整理稿改变后，旧介绍自动失效。两份介绍随部署包和工作交接包迁移。

## 合规边界

- 本工具用于个人学习笔记。
- B 站优先提取字幕。抖音需要在匿名浏览器中完整播放和读取公开视频。只处理有权使用的内容，不去除水印。
- 不鼓励批量下载、公开搬运、二次发布。
- 如果视频没有字幕，工具可以提取音频用于本地转写。
- 截图仅用于个人笔记中的关键步骤配图。

## 安装

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

开发、运行测试或构建二进制时改用 `pip install -r requirements-dev.txt`。

Windows (PowerShell):

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Python 3.10+。

### 抖音与本地视频

在 **采集与生成** 中可混合粘贴 B 站和抖音链接，每行一条。抖音支持 `www.douyin.com/video/<数字ID>`、`v.douyin.com` 分享短链和含一条视频链接的分享文案。后台解析短链后按作品 ID 去重。管理页能直接刷新 B 站主页。已核对的抖音清单可从“已保存的链接清单”载入，例如[贾冰开饭啦](docs/learning/douyin-jiabing/README.md)。小红书链接暂未接入，已有授权的 MP4 可通过“添加本地 MP4 视频”导入，每次一份，最大 512 MiB。

使用抖音采集时，在运行服务的同一 Python 环境和账号下安装浏览器。已有兼容的 Chromium 时可将 `BILI_RECIPE_CHROMIUM` 设为其可执行文件的绝对路径。未指定时优先使用 Python 可执行文件同目录的 `chromium`，其次使用 Playwright 管理的浏览器。

```bash
python -m playwright install chromium
python -m bili_recipe_notes --batch --batch-url 'https://www.douyin.com/video/<数字ID>'
python -m bili_recipe_notes --batch --local-video '番茄炒蛋.mp4'
```

抖音仅采集免登录可播放、能完整校验的 MP4，单条最多 96 MiB。音视频分轨播放时，只接收当前匿名播放器实际加载的公开分段，按字节范围与 MP4 分段索引核对完整性，校验时长、画面尺寸与解码结果，再用 FFmpeg 无损合并。播放受限、缺段、切换视频或超时会停止该条采集，可在任务中心重试或改用本地视频。采集使用独立的临时浏览器，不读取已有浏览器账号或 B 站登录配置。视频地址只保留标准作品链接。

抖音优先使用播放器提供的字幕。缺少字幕时，抖音和本地视频使用 Whisper 转写，缺少可用口播时用 RapidOCR 按时间识别画面文字。来源记录中的 `transcript_source` 为 `subtitle`、`whisper` 或 `ocr`。画面识别只在没有可用文本时启动，可能漏掉短暂出现的调料和用量，请结合原视频核对。完全没有文本的任务会标记失败。

按菜提取抖音视频时，模型引用分配给本菜的字幕行号，程序据此填写原文和视频时间并校验范围。转写中的同音字和用量仍需核对。开启保留媒体后，断点续跑及同一视频的子菜谱选帧会校验并复用原片，各道菜仍按自己的时间范围选帧。

如果切换了 Conda 环境或升级了 Python，旧 `.venv` 可能仍指向已不存在的解释器，出现 `No such file or directory` 或 `bad interpreter`。在旧目录上重复执行 `python -m venv .venv` 不一定能修复。请先退出虚拟环境（若已激活，执行 `deactivate`），激活要使用的 Conda 环境（例如 `conda activate py314`），再备份并重建：

```bash
mv .venv ".venv.$(date +%Y%m%d-%H%M%S).bak"
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

### ffmpeg 安装提示

需要系统可执行 `ffmpeg`，例如：

- macOS: `brew install ffmpeg`
- Ubuntu/Debian: `sudo apt install ffmpeg`
- Windows: `winget install ffmpeg`

Conda 环境也可使用 `conda install -n py314 -c conda-forge ffmpeg`（将 `py314` 替换为实际环境名）。

### 本地视觉模型选取菜品特写

来源为 PDF 的菜谱使用同一正式封面选图任务，支持 `pdf://`、`file://` 和 HTTP PDF。按 `pdf_pages` 的起止页码（从 1 开始）选择范围；缺省时使用 `#page=` 指定页，否则搜索全书。使用 pypdfium2 以 150 DPI 渲染，每页通过无损视频传输给现有本地／远端视觉接口评分，导出未填充的原渲染页，并记录 `page_number`。这提供整页候选，尚不自动裁剪页内菜品照片。PDF 页面渲染失败会记录为单条任务失败，批次仍会继续处理其他菜谱。

远端 OCR 已可通过正式 `start_frame_selection_batch` / `resume_frame_selection_batch` 服务接口启用：设置 `backend="remote"` 和 SSH 连接参数后，原视频下载、字幕上下文、粗筛、邻近精筛或全片补采样、原分辨率导出和候选校验沿用原有软件流程。设置 `allow_fallback=True` 时，即使没有完全匹配也导出最接近的候选，以“待人工确认”展示并注明降级；不自动替换封面。模型整批共用、结束释放显存。远端参数目前通过 Python 服务接口配置，界面尚无配置表单。此前仅比较现有步骤截图的试运行脚本保留作历史实验，不再作为正式任务流程。部署与验证见 [远端 OCR 说明](scripts/ocr_remote/README.md)。

选帧工具以 Git submodule 存放在 `external/video-frame-choose/`，固定版本由主仓库的 gitlink 记录。它使用独立 Python 环境和本地 Qwen2.5-VL 模型，避免与主应用的依赖混装。当前机器已迁入原工具的 `.venv/`、模型链接及旧验证记录，并修复虚拟环境的搬迁路径；其他机器需按 [工具 README](external/video-frame-choose/README.md) 准备环境和权重。

React 管理页“任务中心”支持批量后台选图，首页与菜谱库也提供入口。“审核工作台 → 成品图”可直接点击“AI 选这道菜的特写”，或从现有步骤图、视频截图、上传照片中选择。批量默认将全部已上架、可展示且未人工确认封面的菜品加入待执行列表，跳过相同要求和参数下已有的有效结果；首批执行 10 道后自动暂停，其余菜保留待执行。可修改选图要求、本地模型目录、运行设备、线程数及粗筛/精筛帧数；这里使用独立视觉模型，与“设置与数据”中的文本模型配置分开。

任务中心和管理首页的任务摘要每 5 秒刷新。任务详情显示菜品总进度、找到候选/无匹配/失败/跳过数量、待人工确认数量、当前视频的粗筛与精筛帧进度、已运行时间和预计剩余时间。关闭浏览器后任务继续；可在当前菜品完成后暂停、继续未完成项、重试失败项或仅重试无匹配项。“仅重试无匹配”遵守本批执行数量，保留其余待执行列表和历史记录。多个菜谱库共用同一数据根目录时，模型进程会排队运行，避免同时加载多份模型。

默认要求查找清晰的成品展示，将菜名和字幕作为独立上下文，已确认的技巧或非菜谱不进入默认成品选图；自定义选图要求按原文执行。模型先独立描述画面，再分别核对食物是否完成、外观是否与菜名兼容及展示方式，不要求描述逐字复述菜名。完成状态直接检查原图并结合此刻字幕核对；有歧义时最多追加一轮原图复核，两次判断不一致的候选保留为“待人工确认”。观察、局部字幕和复核理由随候选保存。不限定盘、碗或蒸笼；“尽量”“优先”等偏好参与排序，明确的禁止条件仍须满足。粗筛按视频实际时间均匀分配帧数，首末帧保留；帧数上限不足时，实际间隔会大于设置的基础间隔。精筛在有相关线索时检查邻近画面，粗筛没有有效线索时搜索全片遗漏的时间段。选图策略升级后，旧的“无匹配”和“待人工确认”结果会失效，可新建任务重选；已有成功候选仍可查看和确认。

结果、日志和任务状态独立保存在当前菜谱库的 `.frame-selection/` 中，批量任务不会改写原菜谱、笔记、步骤图或封面。没有人工确认封面的菜谱，菜单会优先展示通过核验的成品原帧。在“审核工作台 → 成品图”选择候选，拖动裁剪框或使用位置和缩放滑块，点击“确认裁剪并设为封面”可指定优先展示的人工封面，并记录原视频位置与裁剪范围。明确不匹配的画面不会导出。身份或完成状态仍不确定的视频画面列为“待人工确认”，不会自动更新封面。没有可用候选则标为无匹配，可调整参数重选或继续手工选图。菜谱内容或来源变化后，旧候选需重新生成。下载视频默认在本条选图结束后清理，也可选择保留。已有本地视频始终保留。

在本工程根目录运行：

```bash
.venv/bin/python -m bili_recipe_notes.frame_selection \
  --input /absolute/path/cooking.mp4 \
  --output data/experiments/frame-selection/new-run \
  --requirement "找到一张制作完成、盛在盘中的菜品特写，主体清晰，尽量没有手和锅铲遮挡"
```

省略 `--requirement` 时默认查找成品菜特写。默认调用子模块的 `.venv/bin/python`（Windows 为 `.venv/Scripts/python.exe`），可用 `--python` 或 `BILI_RECIPE_FRAME_PYTHON` 指定已安装选帧依赖的解释器；`--model` 可指定已有本地模型目录。`--device`、`--threads`、`--interval`、`--coarse-limit`、`--fine-limit` 等参数传给工具，完整说明见子模块 README。当前环境仅验证 CPU；选帧可能需要数分钟。

结果为新目录中的 `best_frame.png` 与 `result.json`，保留原视频分辨率、真实帧序号、PTS、相对时间戳、选择理由和候选判断。该入口只生成独立结果，不替换菜谱封面或步骤图，也不覆盖旧选帧结果。默认找不到匹配画面时只保存 `not_found` 元数据并返回退出码 2；只有显式传入 `--allow-fallback` 才允许导出标记为降级的候选。图片仍需人工查看，单次采样不保证覆盖所有短镜头。

已用王刚《番茄炒鸡蛋》完整视频实测：32 张候选选中 02:06 的装盘成品特写，输出 1920×1080 PNG；与原视频所选帧像素完全一致。本机 CPU 约耗时 12 分钟，截图保留原有字幕和水印。[验证记录与复现命令](docs/frame-selection-validation.md)。

选帧子模块的远程来源为 `git@github.com:swenzhai/video-frame-choose.git`。在具备该仓库 SSH 访问权限的机器上，从主工程根目录同步配置并初始化固定版本：

```bash
git submodule sync -- external/video-frame-choose
git submodule update --init -- external/video-frame-choose
```

本机的 `data/sources/git/video-frame-choose.git` bare 仓库保留作为备份。依赖环境和模型权重不纳入 Git；源码迁移与环境准备分别处理。子模块内原 AGENTS.md 的旧工程绝对路径应替换为当前 `external/video-frame-choose/`，推荐直接使用上述主工程入口。

### Whisper 模型下载失败

没有可用字幕的视频会使用 Whisper 转写。安装 `faster-whisper` 不会自动下载模型；首次使用默认 `small` 模型时需要访问 Hugging Face。如果批次集中报 `transcribe_audio`、`Connection reset by peer` 和找不到本地 snapshot，可在已激活的 `.venv` 中通过可访问的镜像预下载模型（Linux/macOS）：

```bash
HF_ENDPOINT=https://hf-mirror.com HF_HUB_DISABLE_XET=1 python -c "from faster_whisper.utils import download_model; print(download_model('small'))"
HF_HUB_OFFLINE=1 python -c "from faster_whisper import WhisperModel; WhisperModel('small', device='cpu', compute_type='int8'); print('模型离线加载成功')"
```

模型缓存在当前用户的 `~/.cache/huggingface/hub`（设置了 `HF_HOME` 或 `HF_HUB_CACHE` 时以对应路径为准）。下载并验证后，继续原批次或重试失败项。若希望完全避免模型联网检查，可在启动 UI 或批次前设置 `export HF_HUB_OFFLINE=1`；此时所选模型必须已经缓存。

## 数据目录与迁移

应用代码和个人数据分开保存，默认数据根目录为项目下的 `data/`：

```text
data/
├── recipes/                 # 菜谱、原始字幕、来源、审核和媒体
│   ├── <UP主>/
│   │   └── <菜名>--<BVID>/
│   │       ├── recipe.dish-info.json  # 原稿介绍、来源与输入指纹，随菜谱长期备份
│   │       ├── recipe.reading-info.json # 整理稿介绍，随菜谱长期备份，版本失效时停用
│   │       ├── recipe.ai-review.json  # 分类、证据、人工决定及整理建议，随来源长期备份
│   │       └── .step-media/  # steps.json 记录步骤与图片的对应关系，<SHA-256>.jpg 保存配图、画面字幕及书页摘录证据
│   ├── douyin-<作者ID>--<作者名>/  # 抖音菜谱，缺少 ID 时使用抖音-<作者名>
│   ├── 本地视频/             # 本地 MP4 生成的菜谱，指定作者时为本地-<作者名>
│   ├── .ai-review/          # 审核任务、独立来源的恢复入口和历史快照，随审核长期备份
│   ├── .dish-info/          # 菜品介绍任务、日志与历史快照
│   ├── .link-only/sources.json  # 按视频及分 P 长期保留的采集排除清单，恢复采集时移除
│   ├── .recycle-bin/<ID>/   # 来源清理的清单和原文件，还原或到期清理，不打入部署包
│   ├── .frame-selection/
│   │   ├── covers/          # 长期封面，best.json、全幅原帧和可选展示裁图，按 SHA-256 保存无损 WebP
│   │   ├── candidates/      # 审核工作台的最新候选记录及待审图片
│   │   ├── tasks/           # 任务状态，供暂停和续跑使用
│   │   ├── tmp/             # 新任务的下载、抽帧过程和日志，任务结束后可清理
│   │   └── runs/            # 旧版任务目录，旧库迁移封面引用后可清理已结束的任务
│   ├── .admin/cover-candidates/  # 管理页的手工封面候选
│   ├── .admin-tools/        # 步骤图候选、修订历史和临时工作目录
│   └── curation-review/     # 整理报告与人工决定
├── creators/                # 按 UID 保存视频链接与 UP 主资料
│   └── <UID>-<UP名称>/
│       ├── video_links.txt
│       └── creator.json
├── state/                   # 配置、批次、知识库、数据库和私人状态
│   ├── config.json
│   ├── batches/
│   ├── creator-tasks/       # UP 主链接更新任务
│   ├── removed-task-history.json # 管理台已移除的任务版本，长期保留；删除此文件可恢复列表展示
│   ├── full-refresh/        # 完整更新的断点、子任务标识、报告和日志，交付后可按任务删除
│   ├── automation.json      # 调度策略、当日进度及异常，停服删除文件和备份可恢复默认设置
│   ├── resource-locks/      # 跨进程资源槽，所有服务和任务退出后可清空
│   ├── admin-operations/    # 后台操作、补图、补采、分轮选帧的参数和进度，交付后可按已结束的任务清理
│   ├── knowledge_base.json
│   ├── mobile-sync.sqlite3
│   ├── mobile-sync.before-v*-to-v*.bak # 数据库升级前的回退副本，确认升级和独立备份可用后可手动删除
│   ├── household.json       # 家庭偏好、库存和最近一次七天计划，随私人数据备份，停服删除文件及 .bak 可重置
│   ├── database-backups/    # 校验后的 SQLite 快照，保留到人工移走或删除，不打入部署包
│   ├── maintenance.json     # 保留规则、定时运行日期和最近 100 次清理记录，停服后移除可重置
│   ├── mobile-media/
│   └── cookies/
├── cache/image-variants/    # 按原图摘要和尺寸分桶缓存展示用 WebP，可重建，停服可清空
├── tmp/                     # 临时工作目录，运行中和待续跑、待核对的任务需要保留
│   ├── step-media/<任务ID>/<菜谱或来源摘要>/ # 原片、采样帧、书页与候选清单，全部关联任务交付后清理
│   ├── source-recovery/<任务ID>/ # 补采来源、字幕和待发布的新菜，确认正式输出已入库后清理
│   ├── frame-review/<任务ID>/<菜谱摘要>/ # 完整视频、粗筛和精筛画面、字幕上下文及判断，发布封面后清理
│   ├── douyin/<任务ID>/     # 本轮完整视频，转写及步骤截图共用
│   └── video-import/<任务ID>/ # 本地视频上传和校验的暂存文件
├── sources/                 # PDF、结构化原资料等输入材料
│   ├── videos/              # <SHA-256>.mp4 与同名 JSON，按内容去重的本地原视频和元数据
│   └── admin-imports/       # 管理页上传的文档和交接包
├── exports/                 # 部署包、工作交接包和默认归档
│   ├── backups/             # 私人 ZIP 和校验文件，或分卷 .json、.json.sha256 和共享 .pack，按恢复点轮转
│   ├── admin-downloads/     # 管理页导出结果及受控下载记录
│   └── obsidian-vault/
└── logs/                    # 运行日志
```

`state/mobile-sync.sqlite3` 中的 `admin_recipe_cards` 表保存管理首页和菜谱库所需的最新卡片摘要，包括隐藏状态和审核进度。后台索引和菜单在同一事务中更新摘要，移除已不存在的条目，读取失败时保留上次可用结果。该表可由菜谱和审核记录重建，不保留历史，无需单独备份或手动清理。旧库首次建立摘要期间可浏览已有菜单，待审核总数暂显示为“—”。

多平台菜谱与已有 B 站菜谱使用相同的备份及回收规则。新增来源在 `source.json` 和 `job.json` 保存 `platform`、`video_id`，B 站沿用原分 P 与同步标识。抖音使用 `douyin:<作品ID>`，本地视频使用 `local:<SHA-256>`。默认清理下载的抖音原片，`--keep-media` 时保留在对应菜谱的 `media/video.mp4`，不再需要时可手动删除。本地导入在任务提交前即保存原片，长期用于重试、补图和选帧，部署包不含 MP4，请单独备份 `sources/videos/`。确认没有任务和菜谱依赖后，停服并成对删除对应 MP4 与 JSON。重新上传相同文件可恢复原片引用。

可将数据放到独立磁盘或共享挂载目录。Linux/macOS 在启动 CLI、UI 或服务之前设置：

```bash
export BILI_RECIPE_DATA_DIR=/srv/bili-recipe-data
```

Windows PowerShell：

```powershell
$env:BILI_RECIPE_DATA_DIR = "D:\bili-recipe-data"
```

CLI 也可通过 `--data-dir /srv/bili-recipe-data` 为本次运行指定数据根目录。所有进程使用相同设置即可访问同一份数据。`--out` 仍可指定其他菜谱输出目录；配置、数据库与 UP 主清单统一归属于数据根目录。默认数据目录中，Git 长期保留每位 UP 主目录 `data/creators/<UID>-<UP名称>/` 下的 `video_links.txt` 和 `creator.json`。提交新清单时请同时提交这两个文件，管理页会读取其中的视频链接和抓取信息。新增 UP 主沿用相同目录结构即可，更新后可用 `git diff` 核对链接增删。若链接大量减少，先查看同目录 `creator.json` 中的 `complete` 和 `warnings`，确认抓取完整后再提交。自定义数据根目录建议放在仓库外，其中的清单需另行备份。

已有 `outputs*`、`cunlv`、`creators`、`.bili-recipe-notes`、`deployments` 和 `obsidian-vault` 可使用一次性迁移命令整理：

```bash
python -m bili_recipe_notes --migrate-data preview
python -m bili_recipe_notes --migrate-data apply
```

先停止 UI、手机 API 和后台任务，再执行迁移。预览会列出来源和目标位置；执行时保留原始菜谱、字幕、图片和审核内容，按 UP 主建立子目录，更新运行状态中的路径并保留迁移记录。同名目录不会自动合并：来自不同旧目录的数据会保留来源子层，确保同名菜谱和不同版本都保留。升级后先完成迁移，再使用新默认目录启动服务。后续搬家只需复制数据根目录并设置环境变量，无需再分散查找数据库和链接清单。

`state/layout.json` 保存旧路径到当前数据目录的映射，搬家时请一并保留。旧配置、批次和知识库中的路径在读取时自动适配，无需改写原始文件；迁移清单和文件校验值保存在 `state/migrations/`。

### 存储维护与恢复

“存储用量”分别统计数据备份包、分轮选帧、原片与补图、补采的占用。硬链接共享的文件只计算一次。补采、补图和选帧批次在每条开始前检查任务所在磁盘，沿用“完整更新与资源调度”的最低剩余空间，默认 5 GiB，设为 0 可关闭。即使没有开启每日自动更新，这些批次也会检查。低于阈值时保留已完成的结果，腾出空间后可在任务中心继续。单条正在执行的任务仍可能占用空间，请按视频大小留出余量。

进入“设置与数据 → 存储用量”保存规则后预览并确认清理。可删除已交付的选帧临时下载、到期中间文件和日志、过期管理下载、回收站和未引用的历史封面。失败任务默认保留 14 天，日志、导出、回收站默认 30 天。每道菜每类图片至少保留最新 3 份，保护最佳、最新及同步索引引用。暂停待续、无法确认状态或显式保留的视频需人工检查。预览后文件变化需重新预览。回收站和临时目录随 `--out` 移动。永久清理后无法从回收站还原。

定时清理、每日单库备份和每日单库加分卷备份均默认关闭。家庭服务运行时每 15 分钟检查一次，按 UTC 日期执行。分卷策略适用于数据根目录下的 `recipes/`，首次全量，之后按天增量，每隔 7 天重新全量，在 `exports/backups/` 保留最近 14 个分卷恢复点。单库快照仍需手动移走或清理。恢复前先关闭服务和各个后台任务，再执行恢复命令，恢复前会自动保存当前数据库。

```bash
python -m bili_recipe_notes --backup-database
python -m bili_recipe_notes --restore-database sync-20261216-080000-12345678.sqlite3
```

用实际备份文件名替换示例。备份包含设备、订单、心得、套餐、冲突、操作回执、菜单状态和同步修订。菜谱和媒体索引可重建，菜谱变更历史每个标识保留最后一条更新或删除标记。不要单独删除操作回执或删除标记。请另外备份 `recipes/`、`state/mobile-media/`、`state/household.json` 和其他长期数据，定期将数据库快照移到备份盘。

恢复后，数据库 `meta.restore_epoch` 会更新，当前网页客户端下次同步会自动放弃旧分页断点，重新拉取菜单、心得和套餐。旧客户端需手动重新全量同步。快照之后新增的设备需要重新加入。恢复前请核对未同步的本机操作和备份时间，较新订单可能缺少服务端记录。

### SQLite 升级与索引

升级前停止旧版服务和任务，统一更新所有进程。新版首次打开旧库时在 `state/` 自动备份，再升级到 v10。旧版无法直接打开 v10 库。空闲页留给 SQLite 复用，单库备份和迁移包在副本上执行 `VACUUM`。在“设置与数据 → 存储用量”查看数据库大小、可复用空间、剩余磁盘、待更新数和 FTS5 状态。可用空间低于 5 GiB 或库体积的三倍时提示检查。

菜谱和变更日志在同一事务更新。自 v8 起，最新上架内容按 ID 和修订号引用，已有日志只在正文和修订完全一致时去重。离线设备仍能收到最新内容和删除标记。下架快照、同步修订、操作回执、设备、订单、心得、菜单状态和来源分类随数据库长期备份，勿手动裁剪。

`admin_recipe_cards` 存列表字段，`ingredients`、`recipe_ingredients` 存标准食材及关联，`recipe_search_keys`、`recipe_search` 存全文索引，`index_folders`、`index_images` 记录重复来源目录及共享图片。它们随库备份，可由菜谱、媒体和审核决定重建。`index_queue` 保存待更新目录，成功后自动清除，失败时重试。平时每 10 秒最多处理 100 个排队目录，空队列不等待索引锁。

v10 在同一数据库中增加 `index_dependencies`，只保存每个输出目录的相对依赖路径和文件状态摘要。`meta` 的 `index_checkpoint`、`index_discovery`、`index_rediscover` 和 `relocated_paths` 记录上次全量检查、目录变化和路径映射状态。这些数据随库备份，只保留当前状态，与索引一并更新。目录记录移除时关联依赖自动清除，无需单独备份或定期裁剪。

旧版同步编号可能忽略 PDF 链接中的页码，或把区分大小写的 BV 号当成同一视频。发现冲突时，索引将原编号留给先前已展示的来源，其他页或视频各自取得稳定编号。相同页或相同视频的存档仍按原有规则选择最新版本。各目录原有的 `sync-meta.json` 保持不变。SQLite 的 `meta` 用 `recipe_scope:<原编号>` 长期记录编号归属，随数据库备份恢复，即使移走某个版本也应保留，以免订单、收藏和心得错配。

启动时直接提供已提交的菜单。后台核对排队项、目录和文件状态，未变化的菜谱跳过正文、字幕和图片解码。离线新增、修改或移除的菜谱及其同源副本会重新核对。首次升级、恢复备份、切换菜谱库、审核规则变化和部分多菜来源的变动需要完整检查，每天当地时间凌晨 3 点后也会完整检查一次。目录暂不可用时保留已入库内容，检查挂载后可自动重试。服务运行期间直接修改外部文件或使用自定义 `--out` 时，可在存储用量页点击“全量检查并更新索引”。Linux 启动脚本将检查模式、重建数和耗时写入 `logs/admin-web.log`，`startup` 表示启动核对，`full` 表示全量检查。

点餐列表和详情分别请求最长边为 320 和 800 像素的展示图。服务器按需生成 `cache/image-variants/<两位前缀>/<摘要>.webp`，256 个桶各限 2 MiB，总预算 512 MiB。旧图随访问时间淘汰，原图长期保留，派生缓存无需备份。

## 使用方式

### 命令行

```bash
python -m bili_recipe_notes "https://www.bilibili.com/video/BVxxxx"
```

可选参数：

- `--cookies cookies.txt`
- `--out data/recipes`
- `--no-screenshot`
- `--max-steps 10`（最终版保留 4–12 个关键阶段，默认最多 10 个）
- `--max-images 3`（只保存 1–4 张关键步骤图片，默认最多 3 张）
- `--review`（额外生成逐项审核文件）
- `--whisper-model small`
- `--language zh`
- `--keep-media`
- `--no-llm-summary`
- `--require-llm`（LLM 失败时不使用规则降级，保留失败状态以便重试）
- `--require-screenshot`（无法生成步骤截图时保留失败状态以便重试）
- `--llm-provider opencode|codex|openai|local|none`
- `--codex-model MODEL` / `--codex-profile PROFILE`
- `--local-llm-command "COMMAND ..."`
- `--llm-extra-instructions "附加提示词"`
- `--llm-extra-instructions-file prompt.txt`（从 UTF-8 文件载入高级提示词）
- `--creator-home`（输入博主主页链接，提取全部视频链接）
- `--creator-links-file all_links.txt`（额外指定链接清单副本；默认按 UP 主保存到 `data/creators/`）
- `--batch`（创建持久化批次并在当前终端顺序执行）
- `--batch-file links.txt`（从文本文件读取批量 URL，可重复使用；传 `-` 时从 stdin 读取）
- `--batch-url URL`（额外加入一个 URL，可多次指定）
- `--batch-id ID`（为新批次指定便于记忆的稳定 ID）
- `--target-stage raw|recipe`（只形成原始版，或继续到完整菜谱版）
- `--create-only`（只创建 pending 批次，不执行下载、字幕、Whisper 或 LLM）
- `--resume-batch ID` / `--retry-batch ID`（继续未完成阶段 / 只重试失败阶段）
- `--list-batches` / `--show-batch ID`（查看批次列表或逐条状态）
- `--migrate-data preview|apply`（预览或执行旧数据统一迁移）
- `--normalize-output-folders preview|apply`（预览或执行旧输出目录规范化）
- `--export-curation-review [PATH]`（生成同名/近似名菜谱审核表）
- `--export-deployment-bundle [PATH]`（导出菜谱、UP 主清单、图片、知识库及完整数据库的数据迁移包；源码与运行环境由 Git 管理）
- `--export-handoff ID`（把批次和已完成工作导出为跨平台交接包）
- `--import-handoff PATH`（校验并导入 `.handoff.zip`）
- `--handoff-destination PATH`（指定交接包导出文件或目录）

提取博主全部视频链接示例：

```bash
python -m bili_recipe_notes "https://space.bilibili.com/123456/video" --creator-home --out data/recipes
```

执行后会在 `data/creators/<UID>-<UP名称>/video_links.txt` 保存该主页下全部视频 URL，并保存 `creator.json`，便于后续补抓和批量整理菜谱。

### 一个视频包含多道菜

启用文本模型生成新菜谱时，系统先读取完整字幕，识别实际独立制作的菜品及其字幕范围，再逐道提取用料、步骤和配图。同一道菜的酱汁、馅料、复炸、最后浇汁不会仅因工序不同而拆开；独立教学的同名不同做法可以分别保留。交错制作支持多个不连续片段，字幕与截图始终使用原视频时间。

多菜视频的完整来源和字幕保留在视频目录，各菜独立保存在 `dishes/<dish_id>/`，分别进入菜谱库、菜单、审核、选图和归档。AI 选图和自动步骤截图只搜索该菜分配到的时间范围。`dish-plan.json` 记录识别依据及逐菜生成进度；某道菜失败会继续生成其余菜，重试复用识别计划并跳过已完成的菜，保留人工审核和封面决定。任务按视频统计处理进度，同时显示识别菜数与各菜状态。

字幕无法可靠确定菜数或归属、共享准备无法分配、证据不足、模型调用失败时，会保存原因并将该视频留为可重试的生成失败项，不把不确定的多菜字幕混成一道。完整原始字幕仍可查看。`--no-llm-summary` 或 `--llm-provider none` 的规则模式不识别多菜，日志会明确提示。升级不自动拆分已有菜谱；如需重新处理旧视频并保留旧版，请在另一个输出目录生成。

### CLI 批量处理

批量 CLI 与 UI 使用同一套批次文件和两阶段流水线。命令默认在当前终端前台顺序运行，每完成一个阶段都会保存状态；终端意外关闭后可按批次 ID 续跑，不需要保持 UI 开启。

从 UP 主已保存链接清单运行到原始版：

```bash
python -m bili_recipe_notes \
  --batch \
  --batch-file "data/creators/419872064-老饭骨/video_links.txt" \
  --batch-id laofangu-raw \
  --target-stage raw \
  --cookies data/state/cookies/bilibili-edge.txt \
  --whisper-model medium \
  --no-screenshot
```

只保存为待执行批次，暂时不做任何视频处理：

```bash
python -m bili_recipe_notes \
  --batch \
  --batch-file links.txt \
  --batch-id my-recipes \
  --target-stage raw \
  --create-only
```

稍后继续到原始版：

```bash
python -m bili_recipe_notes \
  --resume-batch my-recipes \
  --target-stage raw \
  --cookies data/state/cookies/bilibili-edge.txt \
  --whisper-model medium
```

已有原始版后继续生成完整菜谱，不会重新获取已有字幕或转写：

```bash
python -m bili_recipe_notes \
  --resume-batch my-recipes \
  --target-stage recipe \
  --llm-provider codex \
  --require-llm \
  --require-screenshot \
  --codex-model gpt-5.5 \
  --max-steps 10 \
  --max-images 4
```

如果不需要 LLM 和截图，可以只使用规则提取：

```bash
python -m bili_recipe_notes \
  --resume-batch my-recipes \
  --target-stage recipe \
  --llm-provider none \
  --no-llm-summary \
  --no-screenshot
```

直接传入少量 URL：

```bash
python -m bili_recipe_notes "https://www.bilibili.com/video/BV1xxxx" \
  --batch \
  --batch-url "https://www.bilibili.com/video/BV2xxxx" \
  --batch-id two-videos \
  --target-stage recipe
```

也可以从管道读取，每行一个 URL；空行和以 `#` 开头的注释会被忽略，重复链接自动去重：

```bash
printf '%s\n' \
  'https://www.bilibili.com/video/BV1xxxx' \
  'https://www.bilibili.com/video/BV2xxxx' | \
python -m bili_recipe_notes --batch --batch-file - --batch-id piped-videos --target-stage raw
```

查看状态和重试失败项：

```bash
python -m bili_recipe_notes --list-batches
python -m bili_recipe_notes --show-batch my-recipes
python -m bili_recipe_notes \
  --retry-batch my-recipes \
  --target-stage recipe \
  --cookies data/state/cookies/bilibili-edge.txt
```

Windows PowerShell 的参数完全相同，只需按 PowerShell 语法换行：

```powershell
python -m bili_recipe_notes `
  --batch `
  --batch-file "data\creators\419872064-老饭骨\video_links.txt" `
  --batch-id laofangu-win `
  --target-stage raw `
  --cookies "data\state\cookies\bilibili-edge.txt" `
  --whisper-model medium
```

批次状态保存在 `data/state/batches/<批次ID>.json`，输出仍写入 `--out` 指定的目录。每次续跑都会采用当前命令传入的 Whisper、LLM、截图和审核设置；Cookie 不会写入工作产物，换电脑后应传入该电脑自己的 Cookie 文件。批次中只要有条目失败，CLI 会返回退出码 `1`；全部成功或没有待处理条目时返回 `0`。

完整菜谱目录采用 `<UP主>/规范菜名--BVID`，分 P/CID 视频会继续附加稳定分段 ID。原始阶段暂时使用 `<UP主>/待整理--BVID`，菜谱抽取成功后自动改成最终名称；UP 主子目录便于人工浏览，视频宣传标题保存在元数据中。旧目录可先预览、确认无冲突后再迁移：

```bash
python -m bili_recipe_notes --normalize-output-folders preview --out data/recipes
python -m bili_recipe_notes --normalize-output-folders apply --out data/recipes
```

迁移会同步更新 `job.json`、批次状态和移动端索引，并在 `data/state/migrations/` 保存旧路径到新路径的清单。运行中的后台批次存在时会拒绝迁移。

准备合并最终版菜谱前，可先生成不会修改原始输出的审核表：

```bash
python -m bili_recipe_notes --export-curation-review --out data/recipes
```

默认生成 `data/recipes/curation-review/recipe-review.csv` 和 `recipe-review.json`。工具会聚合同名菜谱，谨慎提示仅相差一个字的近似名称，并根据步骤完整度、视频时长、质量分、字幕重合和推广信号推荐 `primary_candidate`、`variant_candidate`、`short_clip_candidate`、`exclude_candidate` 或 `name_review_candidate`。也可以在管理页的“菜谱版本整理”中对照各来源的用料、步骤、字幕证据和原视频，记录主版本、不同做法、相关短剪或排除意见。人工结果独立保存在 `data/recipes/curation-review/curation-decisions.json`，重新扫描不会覆盖；这些意见不会自动合并、隐藏或修改原菜谱。

### AI 审核归类

在“任务中心 → 新建 AI 任务”选择“AI 审核与归类”，或先在菜谱库勾选菜品再创建批量任务。“审核工作台”也可对当前一道菜重新审核。任务在后台顺序运行，进度每 5 秒更新；“完成当前条后暂停”保留已保存结果，之后可以继续未完成项或重试失败项。续跑默认沿用原任务设置，也可勾选使用当前设置。超时等短暂错误默认最多尝试 3 次并退避重试；配置错误或连续失败达到阈值时暂停，保留原因和尝试记录。

默认跳过有效审核。菜谱用料、步骤、字幕、来源上下文或审核规则变化后会提示重审；评分、封面、截图、检索分类标签和 Markdown 排版不使审核失效。旧版只有菜谱文件哈希的审核需要重新审核，原有人工展示决定继续有效。

#### 逐项纠正和补充核实

审核工作台的“AI 已纠正”列出至少有一处有效纠正的菜谱。原稿和整理稿同时保留。逐项展开可查原文、改正后的内容、理由、引用时间、烧录字幕、画面或原书页码。原稿确有错误时，原稿的 `item_checks` 仍为 `needs_review`，对应的有效整理稿另记为“AI 已纠正”。例如原稿多写一次盐，纠正记录指向整理稿中唯一一次加盐的操作。原量与书页或画面配料表相符、仅缺少口述字幕时，另记“AI 已核实”，不计入纠正数。

已解决的条目退出待确认队列。部分纠正的菜谱仍会列出剩余疑点。分类不确定、证据失效或人工提出异议时仍需核对。人工决定优先，AI 不填写人工意见或完成人工确认。“可照做”和“仅供参考”继续单独判断。原稿、审核依据、对应整理条目或所引证据变更后，受影响的结论自动失效。

核对一项后，用 `ai_corrections.prepare_corrections` 绑定刚刚检查的审核文件摘要，交给正式审核队列。下例假定已核实原稿第一个步骤误写了火候，整理稿的第二步有正确操作和对应字幕。

```python
from bili_recipe_notes.ai_corrections import prepare_corrections
from bili_recipe_notes.ai_review_runner import start_ai_review_batch
from bili_recipe_notes.file_cache import file_sha256

prepared = prepare_corrections(
    folder, review_sha256=file_sha256(folder / "recipe.ai-review.json"),
    items={"steps:0": {"targets": ["steps:1"], "reason": "按字幕改为中火，去掉原稿多写的时长。"}},
)
task = start_ai_review_batch(out_dir, provider="codex", correction_reviews={folder: prepared})
```

原项和 `targets` 分别按原稿和整理稿的位置编号，均从 0 开始。只有核实过的原稿待核项可提交。可以用 `lines` 指向同份整理稿的补充引用行，用 `notes` 指向已核实的同版说明，两者都用从 0 开始的有序下标。剔除误列内容时用 `omit=True`，同时指出实际采用的条目和排除依据。原稿正确、原书或画面字幕等能补足证据时用 `verify=True`，不能与剔除同时使用。审核者应逐项核实对应关系，不能把行号相同、字面相似、有整理稿或可照做直接当作证据。

原话断句不清、原稿实际正确时，可用作者发布的同版视频说明补核。先对照发布者、原片内容、配方版本和上下文，逐项确认引文含义。仅在已核对的整理稿附注中有对应 YouTube 视频链接、原片有带时间的字幕时，才可给 `verify=True` 的条目附加 `author={"url": url, "description": description, "quote": quote}`，并在 `notes` 选中该附注。`description` 为核对过的说明原文，`quote` 为其中唯一出现的 4 至 60 字直接引文。程序核查原文位置、链接和用量等参数，任务和历史只保存出处、短引文及说明摘要值。阅读时不联网。作者说明不能单独支持自动隐藏或代替分类证据。

若标题仍是整段视频文案、步骤还是口播，可在同一任务中勾选“整理口播稿”。不指定菜谱时，系统从可见菜谱中筛选只有占位步骤名的稿件，以及沿用视频标题的待确认内容。也可从菜谱库勾选需要整理的条目。任务要求已有有效基础审核，默认跳过已有有效整理建议，不重复归类。缺少字幕时仅允许引用同一上级目录中菜谱 ID、视频来源标识和菜谱核心内容均一致、且字幕来源可唯一确定的存档。无法核实时保留原稿并报告原因。

整理后的标题、食材、调料、步骤、字幕行号和待核对问题保存在 `recipes/<作者>/<菜谱>/recipe.ai-review.json` 的 `reading_suggestion` 中，随审核记录长期备份。批次进度和变更前快照沿用 `recipes/.ai-review/`。管理详情可切换“查看原稿”，编辑、质量检查、选图和人工逐项核对都使用原稿。菜谱库与点餐菜单同步展示有效建议，缺少可靠做法的内容只给出主题和待核对说明。整理建议不改变上下架状态，也不代表已人工确认。菜谱、分类或引用的字幕来源发生变化后回退到原稿，单独核对过的画面字幕也会随对应证据图片变更而失效。重新整理会在保存前归档旧建议，无需清理原始文件。

补图与来源复核使用后台服务的 Python 接口。通过 `step_media.start_step_media_batch` 采样，逐张核对后用 `publish_steps` 发布每道最多四张补图，保留原有步骤图。视频记录真实时间和 PTS，PDF 摘图记录原书页码及裁剪范围。`retain_captions` 可保留逐帧核对过的画面字幕证据，`reading_review.prepare_revision` 生成绑定当前审核版本的修订，交给 `start_ai_review_batch(reading=True, only_pending=False, reading_revisions=...)` 写入。菜品介绍也可用 `prepare_dish_info` 核对后交给 `start_dish_info_batch(prepared=...)`。来源变化时应重新核对。

有本地 PDF 来源时，逐页核对后用 `step_media.retain_page_excerpts` 保存必要的原书局部摘图和文字。证据中保留 PDF 页码范围、页图摘要、裁剪坐标和摘图摘要，随同一整理修订队列提交。书页依据只用于整理建议或核对提示，不写成视频字幕，也不能替代原有的分类、隐藏与人工核对。页码范围变化或摘图失效后，建议自动失效。

只读核对原书时，可用 `book_evidence.excerpt(folder, page, pdf_sha256=已核对的原书摘要, crop=[左, 上, 右, 下], text=原页文字)` 生成引用。页码按 PDF 文件从 1 开始，须在本条 `pdf_pages` 范围内，坐标按页宽和页高的比例填写。将引用追加到整理修订的 `evidence['frames']`，与已有引用一起提交。审核记录只保存文字和定位信息。管理页从资料目录的原书按需读取区域，不写入图片。原书缺失、更换或页码范围改变时，整理稿和图片链接失效。恢复同一原书和页码后，下一次索引会恢复有效整理稿，保留原有上下架决定。

如果本条结尾跨到下一条的首页，先核对末页和下一页的正文是否连续。只读摘录续页时，给同一次修订中的 `book_evidence.excerpt` 另传 `following=下一条目录名` 和 `continuation_of=本条末页摘录标识`。末页摘录须排在续页之前，取其 `local_page`，旧版已存书页取 `page_sha256`。续页仅限同一父目录、同一原书、下一条的首页且页码紧邻，只截取本条的结尾。更改相邻条目的来源或页码将使引用失效。此操作不扩展步骤图或封面的候选范围。

修订整理稿时，若已逐条核对现有菜品介绍对新稿仍然适用，可将 `dish_info.load_dish_info` 返回的完整介绍作为 `checked_info` 传给 `reading_review.prepare_revision`。需要采用原稿介绍时，使用 `load_dish_info(folder, original=True)` 单独核实原稿版本。队列保存前再次校验选定的介绍、新稿、来源和引用。审核记录只保存关联摘要，原介绍文件和生成时间不变。任一内容改变后该关联失效，新生成的有效介绍优先。未显式核对的旧介绍仍按原规则失效。

旧介绍和已核实的做法冲突时，可在同一整理修订中传入 `review_intro={'summary': '…', 'method': '…', 'steps': [0, 2]}`。两段文字只概括已核对的操作，`steps` 按升序列出从 0 开始的整理步骤编号。队列核验参数及引用，把简介随整理稿保存在审核记录里。此方式与 `checked_info` 互斥，不改动介绍文件，也不补写背景或起源。简介仅在对应整理稿有效时展示，优先展示匹配当前整理稿的独立介绍。下次修订时需按新步骤重新核对这份简介。

原句数字清楚、单位误转时，先核对前后操作、画面和同一作者发布的同版说明，确认对应同一步骤和用量。只在能排除歧义时给 `prepare_revision` 传入 `checked_units` 列表。每项用 `section`、`row` 指定整理条目，`line` 指向该条目直接引用的带时间原句，编号从 0 开始。`heard` 逐字记录误写片段，`amount` 保留原数字并校正单位。另填本地 `bvid`、`uploader`、同版说明的 `url` 和含该数值与单位的简短原文 `quote`。审核者负责逐条比对同版来源，程序离线核验本地关联和数值，不联网判断内容是否一致。

只报数字时不能直接推定单位。豆沙馅的连续称量可用同版配方补核，须引用报数前后各两句和报数原句，逐一对上豆沙种类、完整的三位数、下一种粉料的名称和克数、切碎后加入的配料。同版短引文须明确列出两种重量。校读只对该食材有效，原始引用和时间仍可查。

带分数的整数、分子、分母和单位必须逐一吻合。校读小数时保留原句中的全部数字和单位，若同版原文省略单位，还要核对紧跟该数值的食材名称。酱料的勺数误转成“熟”时，须同时核对原句和同版中的酱料名，不能用来校读火候。“颗”本身也是量词，老抽、生抽酱油、味精、胡椒粉须按同一调料名和同一数值校读为克，大蒜、花椒等按颗计的食材不能套用。生抽酱油名称有误转时，原句和同版说明都须明确从锅边淋入。

调料单独报数时要一并引用相邻的名称。“两颗半”只有在原句明确调料、同版配方将同一项写成 2.5 克时才能校读。“大概”“左右”等估计仍写作“约”。名称也有误转时，还要比对相邻调料的顺序和数值。调料的“颗”误作计数时，也可用同一 BV 下作者本人的置顶配方，链接须带具体的 `#reply` 编号。审核者应核对发布者、视频和所指环节，不能将同一调料在不同环节的用量合并。

有些误转必须连同操作核实。高压锅压制的分钟误写成“度”，必须有压锅动作和相同的时长数字。油温误转为“50成热”，只有在同版明确写五成、后接相同食材和下锅动作时才校读。姜蒜“各时5克”的“时”按“十”校读时，两种食材、均分用语、个位数、克数单位和切法必须一致。校读后的文字要写在对应步骤或用料中。出处使用 YouTube 同版视频，核对调料克数、油温和姜蒜合用重量时也可以引用下厨房作者原文或新浪同版食谱。

大蒜备料中的“克”和“颗”都可能成立。原句单独写准备大蒜并切成小粒或剁碎时，只有同版原文的数字和切法都一致，才可把对应食材行的“克”校读为“颗”。例如“准备大蒜2克切成小粒备用”须有“准备大蒜（2颗）切成小粒备用”这样的同版依据。原句是“几克”且同版用料表明确写“大蒜（几颗）”时，只能恢复为“几颗”。青花椒的“几克”也须核到同版“准备几颗青花椒放入碗中备用”的完整操作。不可据此估算克重，也不将校读套用到相邻食材或其他步骤。

火候也要逐条核对。例如干炒中的“保持中和”，须引用同一操作中的干炒、紧随其后的防糊提示，并与同版“保持中火防止炒糊”比对。煎鱼的“转中途”只有鱼名、下锅动作和煎制时长都相符时才能校读为中火。

调料名在数量之后时，味精、胡椒粉、盐、白糖或蜂蜜须明确独立成句。“两颗的泡打粉”这类独立报量还须在同版配方里核到“2克泡打粉”或“2g泡打粉”，避免把旁边的鸡蛋个数当成克数。不能将相邻配料的数量移给下一种。同种调料用于多道工序时，只校读有依据的那一次。连续报量的配菜须核对至少三行连续字幕，至少两个名称能逐字对上，重量不能全相同，同版配料表的顺序、每个数字和每个名称都要匹配。每一行单独引用自己的时间点。单独说的“几颗洋葱”等计数不能用此方式校读为克。

口述称重时，数字和称重对象有时分属两句。例如“二点四则”只有紧跟白芷的名称和增香用途，并有同版说明中对应的白芷克数时才可校读。分剂时的“两十二克左右”须紧接单个剂子的说明，核对同版每剂重量后仍保留“约”。两种情况都要在本条引用中纳入相邻的原句，不能把单个分量当作一批的总重。

回看原片时，审核者逐字核对烧录字幕并确认所指的下料环节。在 `checked_units` 中使用原始单集 B 站视频的 `?t=秒数` 链接，`quote` 填实际读到的画面短句。程序离线核对来源、时间和文字关联。回看证据以“原片回看字幕”单独展示，保存短引文和播放位置，不作为本地截图或分类依据。

- 仅校读油温成数时，`amount` 形式支持同一条有起止时间的“油温…之后加入…”原句。除油温误字外，下料动作和食材必须完全相同，整理步骤须包含原片短句。
- 逐句校读用料、单位或动作时，以 `phrase` 和 `offset` 两个字段替代 `amount`。`heard` 保留该行完整转写，`phrase` 逐字选择烧录字幕中用于整理稿的连续短语，如“鸡蛋黄1个”。用料名和用量必须同时出现，步骤应直接包含选取的短语。调料和步骤分别引用时，提交两条绑定各自位置的记录。同一原句的回看时间和引文要一致，管理页只展示一次画面短引。校读过的行仅使用所选短语核对参数，错误转写仍可查。
- 一张原片字卡对应多行短转写时，`following` 按顺序逐字列出其后 1 至 5 行。整理条目必须引用整段，同一条目不能交叠校读。原片先报用料、下一帧单报克数时，可在两行转写上附 `next_frame`，分别填第二帧的 `quote` 和 `url`。两帧应相邻，间隔不超过 4 秒。原料名必须出现在首帧末尾，次帧不能另报原料。两帧独立留存和展示，原稿和转写不变。
- 连续下两种料，第二帧只写“姜片”这样的两字切配名称时，可在第二种食材上引用两帧。首帧的料名须与转写和原稿一致。将第二帧的完整名称填入 `phrase` 和 `next_frame.quote`，两帧各给实际时间，`offset` 为 0。原稿须列出相应食材，转写与画面只能相差食材名首字。还要引用本菜前面明确说明该切配食材用途的原句。此项只校读后一种食材的名称，不能补用量。
- 只有原片在同一时点逐字写清“糖再加十克”，且原稿用料中有糖时，才可把“糖在加时刻”校读为这句完整操作。核对是否为追加量或点评建议，不能推算总量。
- 比例和后面的说明合成一张字卡时，画面可能在这两句转写结束后才出现。步骤可引用结束后两秒内且早于下一句的合并字卡，保留实际秒数和两句原文，`offset` 为 0。比例须完整出现在字卡开头，主料名须能对上原稿，后一个用量和料名须与首句末尾一致，还须有第二句对应的连续文字。单句或用量冲突仍待核。
- 原项准确而转写有误时，核对各句所指原料、操作和阶段后可用回看短语补充核实。须有原项对应的同名同量用料，或原操作中出现的短语和整理稿可支持的参数。纠正过的原项不能标为核实。画面和口述确有分歧时仍须保留差异。
- 时间一致时，`offset` 填整数 0。若一段画面比对应转写整体提前或延迟，需逐句确认连续两条以上不同的画面字幕。填写相同偏移量（画面时间减去转写时间，最多正负 4 秒），播放位置扣除偏移后须落在原句起止时间内。只有一个孤立的错时画面、画面含糊或前后相矛盾时，保留待核项。

缺数字、原句缺单位、只有画面观察或来源互相矛盾时保留疑问。校读只用于指定条目，引用中同时展示转写原句、时间、AI 校读和同版出处。修订时需重新核对关联，整段说明中的其他参数不能用于补全做法。原稿、审核结论和人工决定保持不变。

核实原稿步骤图中的文字后，可调用 `reading_review.original_caption(folder, index, sha256=已核实的图片摘要, text=画面文字)`，将返回的记录追加到整理修订的 `evidence['frames']`，按追加后的行号引用。它保留原字幕和已有配图，只有原图摘要、步骤编号和截图时间仍一致时才有效。单菜旧图缺少截图时间时显示为无时间的画面证据。分段菜谱只接受时间落在本菜范围内的截图。

若原视频自动截取的封面帧保留了关键字幕，可用 `reading_review.original_cover_caption(folder, sha256=已核实的图片摘要, text=画面文字)` 按同样方式引用。只读取原稿标为 `auto_finished_dish` 的 `images/cover.jpg`，要求有本菜范围内的原片时间。管理页可查看该帧和引用位置。换图或时间变化会使引用它的整理稿失效，恢复原图和时间后可重新生效。菜单另选封面、原稿逐项审核和人工决定相互独立。

若选帧任务已保留关键原片画面，可用 `selected_evidence.selected_frame(folder, sha256=未裁剪原图摘要, text=烧录字幕)` 引用。记录画面动作时传 `observation=True`，只补充有文字依据的步骤，不能据此填写分量、时间或火力。新引用需要本菜当前有效、状态为 `ok` 的视频原帧，不接受生成图和展示裁剪。管理页的补充依据会列出原图、时间和引用位置。换封面不影响已引用的原图，原图损坏或丢失时整理稿失效。存储清理保留审核和历史快照引用的画面。

若旧整理稿将无字幕画面的动作误记为字幕，逐帧核实后可用 `reading_review.retained_observation(folder, index, sha256=原图摘要, text=观察到的动作)` 替换 `evidence['frames']` 中对应记录。`index` 是当前整理稿 `source_captions` 的下标，从 0 开始。保存前会再次核对原有证据图、所属来源、时间和 PTS，无需换图。画面观察只能补充已有文字依据的步骤，不能充当用料、用量、火候或时长的依据。

若该画面原本决定了步骤的起止位置，纠正后仍要保留原配图的时间范围，可传入 `timing_step=步骤下标`（从 0 开始）。只有原先引用这帧且修订后仍引用它的步骤可以保留该时间点。其他步骤引用它时只显示观察文字。需要沿用已有补图时，仍要用 `checked_images` 核对原图。画面本身不能证明操作持续了多久。

本目录没有字幕、整理稿已绑定同源存档字幕时，可以用 `reading_review.archive_caption(folder, index, sha256=已核实的图片摘要, text=画面文字)` 引用该存档中带时间的原步骤截图。这里只接受菜谱标识、来源标识和核心内容一致的既有存档，`index` 是存档里的步骤下标。加 `observation=True` 可记录画面动作，只用于补充已有文字依据的步骤。管理页将存档截图和本菜原图分开标明。此引用不替代原稿逐项核对所需的同目录字幕，也不改变配图和人工决定。图片、时间或来源失效后，对应整理稿失效，手机菜单在索引更新后按已有副本和展示规则处理。

没有整理稿时，管理页和手机菜单会在原稿前展示“对照原片”。可在 `ai_review.prepare_review` 中传入 `frame_notes=[{"items": ["steps:0"], "text": "示范从上气后计时。", "frames": [caption]}]`，其中 `caption` 来自上面的 `original_caption`。通过 `start_ai_review_batch` 的 `prepared_reviews` 提交，复核既有审核时显式指定 `only_pending=False`。截图提示单独保存在审核记录里，不改变逐项结论或原稿。仅在截图、时间和审核仍有效时展示，已有人工意见的条目优先保留人工决定。提示里的用量始终对应原片份量。

字幕能澄清部分操作、原稿条目仍有疑点时，可在同一次 `prepare_review` 中另传 `transcript_notes=[{"items": ["steps:0"], "text": "字幕只说中火，时长待核对。", "lines": [12]}]`。请逐项核对后撰写面向读者的提示，`lines` 按顺序引用原始字幕行号，从 0 开始。管理页和手机菜单只展示专门填写的提示和所引原句，可按时间跳转原片。审核理由、人工备注不用于生成提示。原稿或字幕变化、对应条目已有人工作出决定、已有整理稿或内容隐藏时，相关提示不再展示。提示不改变原稿和待核对状态，也不随用量倍率换算。

已有原书摘图的 PDF 原稿也可使用上述队列。核对书页后，用 `frame_notes.book_caption(folder, index, sha256=已核实的摘图摘要, text=摘图文字)` 生成提示依据。`index` 是配图对应的原稿步骤下标，从 0 开始。管理页和手机菜单会显示“对照原书”及 PDF 页码。仅当原稿、页码范围、页图摘要、裁剪位置和摘图仍匹配时才显示提示，不生成新配图，也不据此将待核对项标为已通过。

步骤文字变动后，原补图默认失效。若已查看每张补图，确认仍对应新稿的同一步骤，可在上述修订中传入 `checked_images={步骤下标: 图片SHA256}`，下标从 0 开始，必须覆盖整份补图清单。系统核验清单来自相同来源的原稿、当前整理稿或审核历史中的有效版本，重新检查时间、页码、图片内容与步骤对应关系。关联摘要只写入独立审核记录，无需改动配图清单和图片。

给已有步骤补充片头用量、片尾总结等依据时，把新引用加进步骤的行号列表，并向 `prepare_revision` 传入 `keep_step_times=[0, 2]` 等需要保持原时间的步骤下标。原先确定时间的行必须保留，系统会在准备和写入时核实它们与上一版相同。新增引文仍参与参数核对和依据展示，步骤时间和配图只使用原有定位依据。再次修订时，仍要保留时间的步骤需继续传入下标。

查看原图并核对对应操作后，可在 `prepare_revision` 中传入 `checked_placements={整理稿步骤下标: (原稿步骤下标, 图片SHA256)}`，下标从 0 开始。移动整理稿中已有的配图时，截图时间应落在目标步骤直接引用的定位字幕内，或该步已核对同一张图的字幕。单菜旧图没有截图时间，或原图落在字幕间隙而未展示时，目标步骤必须直接引用同一张图的 `original_caption` 或 `original_observation`。仅在其他步骤或补充说明中引用不能作为依据。没有时间的截图仍然不标时间，不改变字幕定位。

同一张原图只能指定一次，可在同一次修订中交换两张图的位置，不能挤掉已有图片或补图。系统只调整整理稿里的展示位置，原图和原稿不变。图片、时间或步骤变化后，这组调整整体失效。作为证据的原图变化时，对应整理稿也会失效。

如果本条最后一个步骤在下一条的首页才结束，先核对原文是否连续。只有同批、同一 PDF、紧邻的下一页可作为续页。调用上述接口时传入下一条的 `continuation_id`，先摘录本条末页，再用本条候选页数作为续页编号，截取前一条的结尾。续页证据绑定末页摘要，不扩大原条目的配图和封面范围。

若变体配方明确写有“从第 N 页的步骤 M 继续操作”，先核对本条中的这句话，用 `book_evidence.excerpt` 记录其原书区域。再给同一接口传入 `reference`，其中 `folder` 为紧邻的前一条目录名，`anchor` 为指引的 `local_page`，`page` 和 `step` 为印刷页码和步骤号。两条必须来自同一本书，页码偏移一致，且引用限于指定页和紧接的下一页。按顺序核对指引、目标页和接续内容，分量选用书中对应版本的一栏。原书或条目页码变化后重新核对。

有字幕但没有生成菜谱的独立来源也可以审核。用 `ai_review.prepare_review` 绑定当前内容和旧审核，再调用 `ai_review_runner.start_ai_review_batch(prepared_reviews=...)`。任务中心的审核详情提供证据和恢复入口。自动隐藏沿用相同的证据、置信度和人工决定规则。恢复后可继续处理来源，不会直接发布菜谱。

复审更改分类时，默认让旧整理建议失效。如果已逐条核过整理稿和所引用的字幕、画面或书页，确认适用于新分类，可将核对过的 `reading_review.load_reading` 完整结果作为 `checked_reading` 传给 `ai_review.prepare_review`。保存前会再次检查内容、证据和人工分类，任一冲突都保留旧记录。该选项只保留有步骤的整理稿，不能用整理稿替代原稿的逐项字幕证据，也不能代替人工确认。

已核实有完整教学、仍未生成菜谱的来源可单独补采。用 `step_media.start_source_media_batch` 取得完整原片，核实字幕、各道菜的范围、菜名与做法证据后，调用 `source_recovery.prepare_recovery` 和 `start_recovery_batch`。任务在临时目录生成并验证，成功后发布到 `recipes/<作者>/<新菜名>--<视频标识>/`，保留旧失败目录。新目录中的来源、字幕、画面证据、各道菜和任务结果与普通菜谱一起长期备份。来源、旧审核或视频有变化时需重新核对。确认菜单、证据和备份均可用后，可移除对应的 `tmp/source-recovery/<任务ID>/`。失败或待续跑时保留输入。

封面需要分轮核对时，通过 `frame_review.start_review_batch` 准备原片和粗筛候选，核对两轮画面及字幕后，将批次标识作为 `review_batch` 交给选帧队列的 `reviewed` 后端。发布前重新验证原片、候选像素、上下文和 PTS，按原分辨率导出。确认正式图片可见且已入库后，调用 `step_media.discard_candidates`、`frame_review.discard` 清理对应的临时目录。各菜谱（包括多菜来源的子目录）的 `.step-media/` 随部署包和交接包迁移，应和审核快照、菜谱长期保留。只有确认展示、同步、当前审核和历史记录均不再引用，才可清理相应文件。

分轮核对也支持数据根目录 `sources/` 内的本地 PDF。菜谱须用 `pdf_pages` 指定连续的 1 至 30 页。程序逐页渲染，预览中的 `page_number` 从 1 开始。用 `frame_review.assess` 提交逐页判断，精筛没有新增页面时可提交空字典。导出前核对原书哈希及所选原页的像素，保留原页尺寸，不支持手动裁切。没有匹配画面时保留原有最佳封面。确认任务已结束、结果已保存且不再需要重试后，可调用 `frame_review.discard` 移除临时文件。

选帧可用 `media_batch` 复用补采原片，补图也可用 `frame_batch` 复用分轮核对原片。多菜视频始终按各菜时间段选图。仅当新增的单菜覆盖全部画面字幕、原片摘要一致时，可显式指定 `whole_source=True` 搜索无字幕的片头或片尾。核对通过的成品在分屏或合照中时，可用 `display_crop` 指定左、上、右、下的相对坐标。发布时同时校验全图与展示裁图，审核仍可打开原帧。两张图都应备份，清理历史封面时保留有效记录及同步索引引用的图片。

AI 会把内容归为“菜谱”“烹饪技巧”“非菜谱”或“无法确认”，并对菜谱逐项核对食材、调料和步骤的字幕依据。其他分类可仅给出内容判断和证据。只有证据明确、置信度至少为 `0.9` 的烹饪技巧或非菜谱才会默认隐藏，不再主动进入菜谱展示和点餐。完整做菜视频不会仅因含推广口播被隐藏，同名菜谱的合理做法变体也会保留。证据不足的内容继续展示并标记待人工确认。

“审核工作台 → 内容与证据”并列展示生成版原文、可检索的字幕和 AI 意见，支持跳转到原视频时间点、修正内容分类、逐项记录核对结论，并从队列选择下一条待确认内容。菜谱需要所有用料和步骤明确核实后才能完成人工确认；技巧或非菜谱只需核实分类。通过字幕确认时保留原文引用，通过视频确认时填写依据说明。人工逐项确认随内容变化失效，但单纯 AI 规则升级不会清除人工确认。

在审核页查看隐藏项，可以阅读归类理由并人工恢复展示；人工分类和展示决定会在后续复审中保留。菜谱库、详情、烹饪模式和点餐共用展示规则，人工恢复可覆盖 AI 与旧来源排除分类；菜单的手动下架仍需在“菜谱库”重新上架，手机菜单在下一次同步时更新。“清除人工展示覆盖”后恢复按分类和有效审核决定展示。

审核工作台默认列出首页统计的待核实内容。“AI 已核实”和“已人工确认”分别列出两种结论，“全部未人工确认”保留完整的人工复核入口。原句拆在连续字幕中时，分类证据可以用换行分隔逐行完整原文，并标注首行准确起始秒数。程序核对每行原文及相邻起止时间，跳行、剪接、重复短句和单纯推广都不能作为自动隐藏的充分依据。

“按待核原因筛选”依次区分缺少有效审核、分类待核、菜谱缺同目录字幕、仅有原稿步骤，以及有整理稿且仍有或未列疑问的内容。各组仅统计待核实记录，整理稿未列疑问也不会自动通过原稿。选择“只看疑点”可保留原稿编号，按已有人工决定和 AI 逐项意见筛选待复核项。右栏可切换原始字幕、分类引文、整理稿和补充依据，按用料或步骤名查找引用的画面、书页或同源存档。证据图片取自当前菜谱或已绑定且核实的同源存档，改图或整理稿失效后原链接不可用。

“按 AI 做菜判断筛选”只展示逐道核过的当前版本。“可按主流程做”表示备料、调味、先后顺序和关键操作已有依据，仍可能有不影响主做法的细节待核实。“仅供参考”会说明影响操作的缺口。判断针对原稿或整理稿中的一版，切换到另一版时不显示。未做判断、判断过期或被隐藏的菜谱不进入这两组。原稿逐项结论、人工确认、展示和上下架决定保持独立。

核对完一道菜后，调用 `ai_cooking_review.prepare_cooking_review(folder, review_sha256=核对时的审核文件摘要, edition='reading', verdict='ready')`。无整理稿时用 `edition='original'`。仅供参考用 `verdict='reference'`，并在 `reason` 中说明关键缺口。将逐份判断交给 `ai_review_runner.start_ai_review_batch(out_dir, cooking_reviews={folder: 判断})`，默认跳过有效记录。队列保存前重新比对版本与证据，先记历史快照，再将判断保存到 `recipe.ai-review.json`。不根据疑问数推断可操作性，也不把做菜判断当成人工确认。原料、步骤、来源、引用或相关逐项意见发生变化后须重新核对。

菜谱详情和手机菜单按原稿编号标注待核对的食材、调料和步骤。全部条目都待核对时只显示一次提醒。用料备注和所属阶段会随用料显示，便于分辨酵头、主面团等不同阶段的同名原料。手机端只同步待核对条目的编号，不下发逐项审核理由和人工说明。原稿的核对标记不套用到整理稿上。

查看整理稿时，管理页和手机菜单会在用料前展开需要对照原视频或原书的说明，方便备料时核对不同工序的用量。调整份量时，说明里的数值仍按原配方显示。

在“成品图”查看已有自动封面的独立 AI 意见。逐张对照当前展示图和菜名后，使用 `ai_cover_review.prepare_cover_review` 提交所见图片的 SHA-256、来源类型、菜名、`matched` 或 `needs_review` 结论及画面依据，再交给 `ai_review_runner.start_ai_review_batch(cover_reviews=...)` 保存。“待确认封面”列出尚未核对和仍有疑点的可见菜谱，“AI 建议复核”可单独筛出疑点。核图只更新独立审核记录，不选图、不裁剪，不改变人工决定、原图和生成图的来源标识。展示图、菜名、来源类型或基础审核失效时，旧意见不再计入已核图。

审核记录独立写入菜谱目录的 `recipe.ai-review.json`，批次状态位于输出根目录的 `.ai-review/`，每次变更前的记录保存在 `.ai-review/history/`，可在“审核历史”查看。原始报告、字幕、来源、任务与质量报告，以及既有 `recipe.json`、`note.md`、人工审核文件和媒体均不会被本流程改写、删除或移动。AI 的修改意见也只保存在审核记录中。普通浏览缺失质量报告时仅在内存中计算，不自动补写文件。

移动端后台按变更增量更新索引和图片哈希，文件读取使用内存缓存并检查失效；单次异常后自动退避重试，保留上次可用菜谱。管理首页和设置页显示索引状态，`/api/v1/health` 和需设备认证的 `/api/v1/index-status` 提供运行状态。

项目内的 [AGENTS.md](AGENTS.md) 和 [菜谱审核 Agent 指南](docs/agents/recipe-audit.md) 规定了审核工作流、分类边界、证据要求及人工恢复规则，可用于指导 AI 后续整理。原有“审核确认”的生成版修改流程位于“菜谱详情 → 菜谱修订工具 → 生成版逐项审核”，需要明确确认后才会写入菜谱。

### 一键备份与恢复（Linux/macOS）

在项目根目录运行脚本，默认使用项目的 Python 虚拟环境和 `data/`。两条命令都支持 `BILI_RECIPE_DATA_DIR`。备份需要 `recipes/` 和 `state/mobile-sync.sqlite3`，采用 SQLite 在线快照。其他文件逐个读取，建议在没有导入、编辑、选帧和订单写入时打包，以便数据库和文件对应。

```bash
./backup.sh
./restore.sh --verify-only
```

默认在 `exports/backups/` 生成 `recipe-backup-<UTC时间>-<随机码>.zip` 和同名 `.zip.sha256`。新包通过清单、逐文件哈希和数据库检查后，脚本才轮转同目录中符合该命名的完整文件对。默认保留 3 份，`./backup.sh /mnt/backup/recipes --keep 7` 可写入专用备份盘并保留 7 份，`--keep 0` 保留全部。请另存一份到其他磁盘。`--verify-only` 默认对数据目录内最新的脚本备份进行临时解压和数据库校验，也可以指定 ZIP 路径。需要为解压内容预留空间。

ZIP 上限为 20 万个文件、解压后 20 GiB、清单 128 MiB。大库建议使用分卷备份。直接执行第二条命令也可以，目录中没有恢复点时自动全量。

```bash
./backup.sh /mnt/backup/recipes --volume-mib 4096 --keep 14
./backup.sh /mnt/backup/recipes --incremental --keep 14
./restore.sh --verify-only /mnt/backup/recipes/recipe-backup-实际文件名.json
./restore.sh /mnt/backup/recipes/recipe-backup-实际文件名.json
```

每卷可设 1 至 4096 MiB。增量备份仍读取源文件并重新计算 SHA-256，复用上次清单中相同的数据块，只写新增块和完整清单，发布前校验全部引用。分卷上限为 200 万个文件、恢复后 256 GiB、清单 768 MiB。分卷与 ZIP 各自轮转，手动命令默认各保留 3 份，`--keep 0` 保留全部。在定时备份目录手动创建分卷时建议使用相同的 `--keep 14`。新恢复点可能仍引用很早的分卷，脚本只移除没有保留清单引用的旧卷。**迁移时整目录复制 `.json`、`.json.sha256` 和 `.pack`，不要单独删除旧卷。** 未指定文件时恢复脚本会在默认目录选最新的 ZIP 或分卷清单。`--verify-only` 需要临时目录有足够的恢复空间。

**私有备份未加密**，包括设备认证信息、订单、心得、菜谱与审核、封面和步骤图、实践照片，以及 `state/household.json` 家庭偏好、库存、计划和固定备份。普通部署包和单库快照不含家庭文件。脚本沿用部署包的媒体范围，原始音视频（尤其是 `sources/videos/*.mp4`）、外部归档、本机登录、Cookie、封面生成服务令牌、调度和维护配置需单独保管。只恢复来自可信来源的备份，校验和可以检测损坏，不能验证发送者身份。

在新机器安装同版本应用，将 ZIP 和 `.zip.sha256` 一起复制过去。把示例文件名换成实际文件名，优先恢复到独立空目录，启动服务时沿用同一环境变量。

```bash
export BILI_RECIPE_DATA_DIR=/srv/kitchen/data
./restore.sh /mnt/backup/recipes/recipe-backup-实际文件名.zip
```

脚本先核对整包 SHA-256，再逐文件校验到目标同级的 `.数据目录名.restore-<随机码>/`，检查 SQLite 完整性、外键和同步引用，刷新 `restore_epoch` 后切换目录。正常结束或报错时清理暂存区，意外中断后可在确认没有恢复进程时清理遗留的暂存区和 `.数据目录名.restore.lock`。新机器需要重新设置管理员访问。

目标非空时默认拒绝覆盖。**先停止目标服务和所有后台任务**，再按需执行 `./restore.sh --replace /路径/备份.zip`。Linux 额外检查当前项目的服务和任务。脚本保留本机访问配置、Cookie、封面服务配置、调度及维护策略，并复制本机 `sources/videos/`，需预留相应空间。目标使用独立挂载盘时请选择挂载点内的子目录。原目录（包括历史备份）保留在同级 `.数据目录名.before-restore-<时间及随机码>/`，切换失败自动回退。确认新库可用后可将旧目录移到备份盘或手动清理。需要回退时停服，移开新目录并将旧目录改回原名。

### 迁移到另一台电脑

需要把当前菜谱数据、知识库和整理进度搬到另一台已从 Git 获取源码的服务器时，生成数据迁移包：

```bash
python -m bili_recipe_notes --export-deployment-bundle --out data/recipes
```

默认写入 `data/exports/deployments/bili-recipe-notes-<时间>.deployment.zip`。包内包含菜谱 JSON/Markdown、字幕、图片、UP 主链接清单、知识库、批次、整理和审核记录，以及移动同步 SQLite 的一致快照、实践照片、`sources/` 原资料和默认 Obsidian 归档。数据库保留设备配对、套餐、本餐、实践记录、来源分类、人工上下架和推荐状态，JSON 固定备份一并保留。导出结束前会逐文件校验大小和 SHA-256。

部署包和脚本备份均跳过 `recipes/.frame-selection/tmp/` 及旧 `runs/` 下的过程 JSON、日志，保留旧封面图片、长期封面、候选和任务记录。ZIP 上限为 200,000 项、解压后共 20 GiB、清单 128 MiB。打包前预估数量和大小，校验时按实际 ZIP 条目复查，整包哈希按块读取。超过容量时可停服后将完整数据目录复制到新盘，保留 `state/layout.json`，再设置 `BILI_RECIPE_DATA_DIR`。

数据包包含私人使用记录和设备认证信息，应作为私有备份保存。源码、依赖、启动脚本、Cookie、运行环境、Git 历史、运行日志、缓存、原始音视频和已有 ZIP 不进入数据包；外部自定义 Obsidian vault 需单独备份。需要原样保留 Cookie、媒体和历史导出包时，停止所有后台任务和服务后直接复制整个数据根目录。

目标服务器先从 Git 获取同版本应用源码和运行环境，再把数据包解压到临时目录；将包内的 `bili-recipe-notes/data/` 放到项目根目录，或放到独立磁盘并设置 `BILI_RECIPE_DATA_DIR`。恢复前先停止目标服务并备份已有数据，避免覆盖同名内容。

Windows PowerShell 示例（项目位于 `C:\apps\bili-recipe-notes`）：

```powershell
Expand-Archive .\bili-recipe-notes-*.deployment.zip -DestinationPath C:\temp\bili-recipe-data
Copy-Item -Recurse -Force C:\temp\bili-recipe-data\bili-recipe-notes\data C:\apps\bili-recipe-notes\
```

Linux/macOS 示例（项目位于 `/srv/apps/bili-recipe-notes`）：

```bash
unzip bili-recipe-notes-*.deployment.zip -d /tmp/bili-recipe-data
rsync -a /tmp/bili-recipe-data/bili-recipe-notes/data/ /srv/apps/bili-recipe-notes/data/
```

恢复后按项目现有方式启动应用，移动菜谱索引会自动更新。首次进入“菜谱版本整理”后点击“更新整理清单”，让报告路径适配新服务器。包内另附 `DATA-MIGRATION.md`，可离线查看恢复说明。

### React 管理工作台

先构建网页，再启动统一服务（Node.js 24+；Python 3.10+）：

```bash
cd web
corepack pnpm@12.6.0 install --frozen-lockfile
corepack pnpm@12.6.0 build
cd ..
.venv/bin/python -m bili_recipe_notes.ui_launcher
```

Windows PowerShell 将最后一行替换为 `.\.venv\Scripts\python.exe -m bili_recipe_notes.ui_launcher`。默认监听 `127.0.0.1:8765` 并打开 `/admin/`；点餐入口为同一服务的 `/`。服务器无浏览器时加 `--no-browser`；家庭局域网访问可加 `--host 0.0.0.0`，端口通过 `--port` 指定。

| 主导航 | 用途 |
| --- | --- |
| 首页 | 菜谱与待处理数量、运行中任务、最近菜谱和快捷入口 |
| 菜谱库 | 搜索、分类/展示/上下架筛选、分页多选；详情、烹饪、编辑和 AI 操作 |
| 审核工作台 | 原文/字幕/逐项意见、分类与恢复、AI 或手工封面候选、裁剪确认和历史 |
| 采集与生成 | 视频或清单导入、UP 主链接更新；创建待处理批次或立即后台执行 |
| 任务中心 | 统一进度、当前条目、失败原因、日志及各任务支持的暂停/续跑/重试 |
| 设置与数据 | 模型、转写、品牌、登录、设备、目录、工作交接和环境检查 |

知识库、草稿归档和菜谱版本整理位于侧栏次级入口。“菜单与同步管理”从菜谱库或设置进入，可生成菜单图片、推荐菜品、生成加入二维码、处理实践心得和同步冲突。菜谱详情的修订工具提供笔记优化/重写、字幕修订与重新提取、步骤图片和二次分析。“导出菜谱”可生成 Markdown、Obsidian Markdown、PDF、Word 或 ZIP，完成后从任务中心下载；PDF/Word 依赖缺失时会提示格式降级。

菜谱库和审核队列用 URL 保存筛选和页码，支持浏览器前进/后退。编辑草稿暂存在当前标签页；过期编辑拒绝覆盖。菜谱浏览读取后台索引，任务轮询不触发整库扫描。更改默认菜谱目录后需重启服务，当前索引和任务仍使用原目录。管理页面面向家庭局域网，统一使用管理员密码登录。

源码快捷启动脚本同样启动 React/FastAPI 服务：

- Windows：`start-ui-windows.bat`
- macOS：`start-ui-mac.command`
- Linux：`start-ui-linux.sh`

脚本会检查网页构建产物，创建 `.venv` 并安装需要的 Python 依赖，然后监听 `0.0.0.0:8765`。macOS 在缺少网页构建产物时会自动执行锁定依赖安装与构建（需 Node.js 24+ 和 Corepack 或 pnpm）；其他平台首次使用前先完成上述网页构建。Linux/macOS 若缺少执行权限，可对对应脚本运行 `chmod +x`。Linux/macOS 的服务输出追加到 `data/logs/admin-web.log`；后台任务仍使用各自持久状态。

macOS 若构建时报 Rolldown `different Team IDs` 签名错误，通常是使用了某个应用内置的 Node。安装独立运行环境后重试：

```bash
brew install node@24
export PATH="/opt/homebrew/opt/node@24/bin:$PATH" # Intel Mac 使用 /usr/local/opt/node@24/bin
npm install --global pnpm@12.6.0
./start-ui-mac.command
```

启动脚本在找不到 Node 或检测到应用内置 Node 时，会尝试 Homebrew 的 Node 24。已有网页构建产物时无需重新构建；不需要重签 Rolldown 或关闭 macOS 签名验证。

Linux 一键关闭网页后台（包含本工程的新版服务和旧版 Streamlit 管理页）：

```bash
./stop-ui-linux.sh
```

可从任意目录通过脚本的绝对路径执行。脚本按工程目录、当前用户和服务启动命令识别进程，发送正常退出信号，默认等待 15 秒；重复执行也可用。`--dry-run` 只查看将关闭的服务，`--timeout 30` 可延长等待；卡住时可用 `--force` 在等待超时后强制退出。独立生成、审核、介绍、选图和 UP 主清单任务会继续运行，需要暂停时先在任务中心操作；服务内的数据导出等任务会随服务退出而中断，可重启后继续或重试。

默认配置保存到 `data/state/config.json`。完整页面映射、模块职责、数据位置和验证命令见 [React 管理界面说明](docs/react-admin-migration.md)，前端开发方式见 [web/README.md](web/README.md)。

### 旧版 Streamlit 管理页

旧管理页作为兼容入口保留，需要单独启动：

```bash
python -m bili_recipe_notes.ui_launcher --legacy-ui
```

手动打开 `http://127.0.0.1:8501`。需设置其他 Streamlit 参数时，可以直接运行：

```bash
ARROW_DEFAULT_MEMORY_POOL=system python -m streamlit run bili_recipe_notes/ui.py \
  --server.address=127.0.0.1 --server.port=8501 --server.headless=true
```

Windows PowerShell 可先设置 `$env:ARROW_DEFAULT_MEMORY_POOL = "system"`，再执行同样的 `python -m streamlit run` 命令。远程兼容页可通过 `ssh -N -L 8501:127.0.0.1:8501 用户名@服务器地址` 转发访问。新旧页面共用数据；快捷启动脚本默认启动 React，不会自动启动这个兼容页。旧页面顶部也提供新版 `/admin/` 入口。

### 后台任务与恢复

在管理台的模型设置中可开启每日完整更新，默认关闭。服务每分钟检查一次服务器当地时间，默认凌晨 3 点后逐个刷新已登记的 UP 主清单，再提交一次新增视频处理。菜谱盘剩余不足 5 GiB 时默认等待，清单异常会记录提醒。可以单独发起手动更新。保存策略后，下载、文本模型和选帧或生图的跨进程并发默认分别为 2、1、1，可分别调至 1 到 8。策略仅用于本机，不随部署包迁移。

完整更新依次执行生成、审核、选帧、可选的示意图补充、介绍和索引。默认本地选帧、关闭补图、开启介绍，远端选帧需配置 `user@host` 和引擎。任务详情可查看子队列、等待原因和质量汇总。暂停对应子任务后可从完整更新继续，失败可重试。续跑沿用任务策略，可切换当前配置。已完成且输入仍有效的子任务会复用，人工下架或隐藏的菜谱跳过选帧和介绍。等待恢复期间保留完整更新及对应子任务文件。

“任务中心”和首页的运行摘要每 5 秒更新。任务详情显示处理数量、当前内容、失败原因、日志及可估算的剩余时间。状态筛选可区分待开始、进行中、需要处理和已完成；选中历史任务不会停止其他后台任务。

同一批视频继续处理会复用原生成任务，按每个视频的最终结果汇总；主动选择重新生成的批次保留独立记录，不自动合并。任务中心的“整理重复任务”还可清理以前的重复重试：同一菜谱库、相同视频集合、相同目标阶段只保留一条非运行中的任务，核实已有输出后用成功结果替换历史失败；仍未完成的视频保留在该任务中，方便继续处理。整理会删除多余任务记录及其无用运行记录，已成功任务不再展示空日志。进行中和已暂停的任务暂不整理。菜谱、字幕、图片和各项 AI 审核记录不受影响。

AI 审核、介绍与选图的“加入列表数量”决定本次队列范围，0 表示当前范围全部；“本批执行数量”决定一次运行的条目数，0 表示执行全部待办。默认全部入队、先跑 10 条，也可点击“仅加入待执行列表”稍后启动。达到本批数量后自动暂停，任务详情显示列表总量、待执行数和本批处理数；设置下批数量后点击“执行下一批待办”，无需重新创建任务。任务列表的“有待执行条目”筛选也包含这种自动暂停的任务。

生成批次沿用原进程控制，Linux/macOS 支持即时暂停，Windows 暂不提供该按钮。AI 审核、介绍和选图在当前菜谱完成后暂停。暂停或中断后，可继续未完成项或重试失败项；原始资料批次完成后可继续生成完整菜谱。

关闭浏览器不停止后台任务。数据交接、知识提取、批量归档、菜单图片和修订工具在服务进程内执行；服务退出后会显示中断，需要在重启后的任务中心继续或重试。逐条归档和知识提取保留已成功结果。

### 浏览和整理菜谱库

管理台菜谱库可按质量分筛选，详情列出问题。沿用有效的质量报告，缺失或损坏时按用量、步骤、配图和笔记等在内存中重新评估。字幕缺失或全部为空扣 10 分，部分行不可用扣 5 分。分数用于安排复核顺序，未判断字幕内容是否覆盖整个视频。版本整理页按 UP 主并排展示配料用量与步骤，保留各来源的原始份量和顺序。

“菜谱库”从已有索引搜索菜名、食材、UP 主及标签，支持分类、上下架和展示状态筛选。默认展示可见菜谱；已隐藏内容可以通过筛选找到，并进入审核工作台核对或恢复。每页展示 24 道，多页勾选可用于上下架或安排 AI 审核、介绍、选图任务。

搜索支持组合条件，如 `西红柿 鸡蛋 -辣椒`、`作者:测试厨房`、`食材:洋芋 30分钟以内`。作者和食材按字段匹配，时间条件只匹配可解析的总用时。每次最多 512 字、32 项。可用时启用 SQLite FTS5 中文双字索引，缺少模块时回退普通搜索。点餐搜索和家庭库存推荐共用番茄与西红柿、土豆与马铃薯等别名。填写忌口后，摘要须经服务器按同一修订筛选才参与推荐。食材和步骤可能有遗漏，涉及过敏时请人工核对。

在虚拟环境运行 `RECIPE_SCALE_TEST=1 python -m pytest tests/test_catalog_scale.py -q -s` 可在临时目录分阶段构造 1 万、3 万和 5 万道菜谱，验证全量索引、冷启动复用、单条更新、首页、列表分页和搜索。输出包含新建服务存储对象到完成启动核对的耗时、重建数及后端热查询中位耗时，未计网络传输和浏览器渲染。

“菜谱版本整理”独立保存同名/近似名来源的取舍意见，保留合理做法变体；“草稿与归档”处理当前笔记的 Obsidian 状态及批量归档。两者均可从菜谱库快速进入。

### 烹饪技巧专栏

“厨房知识库”独立于菜谱和点餐流程，集中浏览与搜索通用技巧、原理、适用场景、标签和来源依据，并提供确认、编辑、复习和实践记录。旧 Streamlit 的“烹饪技巧”只读专栏仍可通过兼容入口使用。

知识库也支持上传可复制文字的 PDF、菜谱截图/书页图片，或外部 OCR 导出的 TXT/Markdown。图片会先通过本机 Tesseract OCR 转成文字，再自动提取通用技巧，并保留图片来源和 OCR 原文摘录。候选与已确认知识可分别筛选，文档提取在后台运行；合并、版本恢复和 Markdown/CSV/Anki 导出位于知识库的“导出与整理”。

图片 OCR 需要本机安装 Tesseract 及 `chi_sim` 中文语言包；若不方便安装，也可以先用手机或其他工具 OCR 后上传 TXT。

### 完整菜谱查看

在菜谱库点击图片或菜名进入详情，查看简介、完整用料、准备事项、工具、步骤图片、火候、时长、小贴士、待确认事项与原视频。背景知识另行标注外部来源和匹配限制。详情提供“开始烹饪”、编辑、审核、AI 选图/介绍和修订工具入口；返回菜谱库时恢复之前的筛选。

### 本餐点菜与套餐

点餐页的“计划”按用餐人数、口味、参加用餐的家庭成员偏好、家里已有的材料和最近五餐给出建议。成员的喜欢和不喜欢影响排序，忌口会过滤文字匹配项。过敏请人工核对原料和调料，文字匹配可能遗漏别名和未列明的配料。可按冰箱里的食材和调料名筛选，查看缺少的材料，点入详情或加入本餐。

七天计划按当前筛选优先搭配荤菜、素菜和主食，轮换已有菜式。可点选日期增删菜品。采购清单按每道菜原配方一份累计，同名同单位的明确数字会相加，其他用量保留原文。所有点餐设备共享一份计划，联网保存，在其他设备重新打开或载入。并发冲突时保留本页修改并提示核对。家庭设置不随部署包或数据库快照迁移。

底部和菜品详情的“计时”支持多个独立倒计时，可分别暂停和继续。名称与截止时间按设备保存在浏览器本地存储的 `kitchen-timers:<设备 ID>`，取消或完成后移除。刷新后按截止时间恢复，关闭页面、锁屏和系统节电可能影响响铃，重新进入后会显示到期提示。

管理页顶部“开始点餐”打开独立的 `/` 点餐端。页面提供图片菜单、分类和搜索、菜品详情、加菜、份量与口味备注；本餐在多台已加入的设备间共享，也可保存和载入套餐、查看采购清单。

旧 Streamlit 的“本餐点菜”兼容入口另保留按总人数、儿童人数和饭局类型推荐组合的功能；独立 React 点餐端使用共享本餐与已保存套餐。

本餐中的每道菜可以单独调整份量倍率和备注，实践心得可在点餐端记录并同步。共享本餐、套餐与实践数据保存在移动同步数据库中；旧 Streamlit 的独立套餐库使用 `data/state/meal-plans.json`。

### 移动烹饪模式

在 React 菜谱详情点击“开始烹饪”，可以聚焦当前步骤并前后切换。用料支持勾选和倍率显示，明确的简单数字与单位可以缩放；范围、分数、“少许”“适量”以及复杂用量保留原文。换算和勾选只影响当前页面，不覆盖 `recipe.json`。

旧 Streamlit 的“烹饪模式”另保留按目标人数换算、公制换算和购物清单下载。

### 草稿、人工修改与 Obsidian 归档

每次抓取和 AI 抽取成功后，`recipe.json` 与 `note.md` 都先作为可修改的工作副本保留。完整流程为：

```text
抓取/转写 → AI 菜谱草稿 → 可选逐项审核 → 可选完整编辑 → Obsidian 归档
                                          ↘ 无需修改时直接归档
```

“草稿与归档”页显示待归档、已归档、归档后有修改、归档异常四种状态，支持搜索、分页和多选后台归档。归档后笔记发生变化会提示重新归档。批量操作保护 Obsidian 中的手写内容；遇到冲突会记录该条失败并继续处理其他菜谱。确认当前内容后，也可在编辑页的“笔记与归档”单独归档。

Vault 默认结构：

```text
data/exports/obsidian-vault/
├── 菜谱/
│   ├── 中餐/
│   ├── 汤羹/
│   ├── 西餐/
│   └── 糕点/
├── 烹饪技巧/
│   ├── 火候/
│   ├── 调味/
│   └── 食材处理/
└── 附件/
```

菜谱笔记使用 YAML frontmatter 保存分类、菜系、标签、原视频和稳定来源 ID；只复制最终 note 实际引用的关键图片。同一个视频重新生成、修改标题或改变分类后仍会更新同一条归档，不会产生重复笔记。

归档前可以填写 1–5 星“个人喜爱度”。系统会根据总耗时、步骤数量和复杂技法自动给出“烹饪难度”和“时间投入”评级，三个评级都可以在 React 编辑页的“基本信息”中手动调整。最终评级同时写入菜谱正文、Obsidian YAML frontmatter、`recipe.json` 和 `archive.json`，便于以后按喜爱度或投入成本检索。

AI 提炼的通用烹饪技巧先标记为“AI 候选”。在知识库中人工编辑并点击“确认并收录为干货”后，才会同步到 Vault 的 `烹饪技巧/`；最终技巧笔记不会包含置信度或内部审核证据。

批量任务状态会保存到：

```text
data/state/batches/
```

UP 主全量链接会按 UID 独立保存：

```text
data/creators/<UID>-<UP名称>/
├── video_links.txt
└── creator.json
```

抓取后可以默认全选并排除少量非菜谱视频；链接文档始终保留抓到的全部视频，批次只包含最终勾选项。可以仅创建待执行批次，不立即下载字幕或调用 LLM。在“采集与生成”中可填写统一的 UP 主名称；生成后会保留视频原始 `uploader`，并额外写入规范化的 `creator_name`。

如果自动抓取不完整或没有返回视频，已有清单会保留，任务可稍后重试。在作者公开主页核对过作品后，也可通过 Python 服务 `admin_creator_worker.start_creator_task(project_root, url, checked_uploads=...)` 提交清单。参数由 `creator_lists.CheckedUploads` 校验。`uploader` 是作者名，`total` 是主页的视频总数，`video_ids` 按发布时间从新到旧排列，置顶作品按实际日期归位。`titles` 可按作品编号提供菜名。仅提供公开主页和作品信息，无需浏览器凭据。

- B 站使用 `https://space.bilibili.com/<UID>/video`。先核实当前账号和连续投稿，提供全部新增 BV 号，接着列出与上次清单开头连续重合的 BV 号。后台核对总数、顺序和两份旧文件后才会追加。清单中的 `method=checked_increment` 表示本次只核对了近期投稿和衔接部分。
- 抖音使用 `https://www.douyin.com/user/<作者ID>`。提供全部作品编号，非做菜短片可在 `excluded` 中按编号注明原因。后台会检查作品总数，并保留旧清单收录的全部链接。清单保存在 `data/creators/douyin-<作者ID>--<作者名>/`，可在管理页载入。抖音主页不会自动抓取，后续“处理新增视频并更新数据库”会读取已保存的链接。

“采集与生成”中的来源归类可把广告、预告或无用内容标记为非菜谱或烹饪技巧。记录保存在移动同步 SQLite 的 `video_sources` 表中，源文件不会被删除，但不会再进入点餐菜单；以后导入同一链接会在执行前自动排除。烹饪技巧来源会在“知识库”页面单独列出，可直接载入历史视频提取通用技巧。误判可在同页恢复为菜谱来源。

新生成菜谱会在步骤截图之外专门从视频后段、出锅或装盘步骤选取 `images/cover.jpg`。手机点餐和导出图片菜单优先使用这张成品图；旧菜谱没有独立封面时改为优先使用最后一张步骤图，避免把切菜、备料画面当作菜单缩略图。

需要人工把关时，进入“审核工作台 → 成品图”。可以选择现有步骤图、AI 特写候选、视频自动候选、按秒截图或上传真实成品照片，再拖动 4:3 裁剪框确认。已确认封面可以重新裁剪；明确设置“暂无合适图片”后保留无图状态。确认后更新移动同步索引，菜谱或来源变化后的旧候选不可应用。

### 在 Mac、Windows 与 Linux 间交接工作

“设置与数据 → 数据与交接”可以把一个批次后台导出为 `.handoff.zip`。交接包会保存：

- 批次内的全部视频 URL，包括尚未执行的条目；
- 已完成原始阶段的 `source.json`、`transcript.json` 与阶段状态；
- 已完成菜谱阶段的 `recipe.json`、`note.md`、质量报告、审核文件和步骤图片；
- 与该批次匹配的 UP 主 `video_links.txt` 和 `creator.json`。

交接包不会保存 Bilibili Cookie、临时音频/视频、Obsidian 本机归档路径或原电脑绝对路径。导入另一台电脑后，文件路径会自动映射到当前“输出目录”；完成度较低的传入结果不会覆盖更完整的本地结果，同等完成度采用传入版本并在覆盖前保留 `.bak`。然后到“任务中心”选择该批次，点击“继续未完成”即可从已有阶段继续。

推荐的实际用法：在 Mac 导出后用 AirDrop、U 盘、局域网共享或网盘传送 ZIP；Windows 处理完成后再导出同一批次并传回 Mac。每台电脑都需要单独安装运行环境，并在需要访问登录态视频时从本机 Edge 重新导入 Cookie。大于 200 MB 的交接包建议直接传文件，不通过浏览器下载按钮。

Linux 服务器不需要启动 UI。导入交接包：

```bash
python -m bili_recipe_notes \
  --import-handoff /srv/transfer/my-recipes.handoff.zip \
  --out data/recipes
```

成功后最后一行会输出 `BATCH_ID=<批次ID>`。查看并继续运行：

```bash
python -m bili_recipe_notes --show-batch my-recipes
python -m bili_recipe_notes \
  --resume-batch my-recipes \
  --target-stage recipe \
  --cookies /srv/secrets/bilibili.txt \
  --whisper-model medium
```

处理完成后从 Linux 导出到共享目录：

```bash
python -m bili_recipe_notes \
  --export-handoff my-recipes \
  --out data/recipes \
  --handoff-destination /srv/transfer/out
```

成功后最后一行会输出 `HANDOFF_PATH=<交接包路径>`，可把该文件传回 Mac 或另一台服务器继续导入。同一批次在两台电脑上合并时仍采用前述完成度规则，Cookie 不会进入交接包。

个人厨艺知识库会保存到：

```text
data/state/knowledge_base.json
```

知识库独立于单个视频输出目录，用于长期积累从不同视频中提炼出的通用技巧、原理、适用场景和视频依据。
相似知识会尽量自动合并，并保留多个来源视频。你也可以在 UI 中手动编辑、合并、复习和记录实践。

配置、批次、知识库和质量报告采用原子替换写入；覆盖前会把上一版保留为同目录下的 `*.bak`。如果 JSON 已损坏，程序会明确报错并停止覆盖。此时应先检查并恢复对应的 `.bak`，不要用空文件覆盖原数据。

部署包会携带 `data/state/knowledge_base.json` 和固定备份；批次交接包也会携带知识库，保证迁移电脑时不会丢失个人烹饪技巧。

生成和修复后的质量报告会保存到每个菜谱输出目录：

```text
data/recipes/<UP主>/规范菜名--BVID/quality.json
```

### LLM provider

默认 provider 是 `opencode`。UI 也提供：

- `none`：不重写，直接使用规则版 Markdown
- `codex`：使用本机 Codex CLI 的 `codex exec` 非交互模式，需要本机已安装并登录 Codex CLI
- `openai`：使用 OpenAI Responses API，需要设置环境变量 `OPENAI_API_KEY`
- `local`：把提示词通过 stdin 传给本地命令

Codex 模式可在 UI 里填写模型名和 profile；两者都可留空，留空时使用 Codex CLI 默认配置。OpenAI 模式的模型名可在 UI 里修改，默认值保存在本地配置中。

#### LLM CLI 高级提示词

在“设置与数据 → 模型与登录”填写附加提示词，供 `opencode`、`codex` 或 `local` 使用；旧 Streamlit 侧栏另保留“严格证据、家庭实用、专业厨房”预设。附加指令会用于：

- 结构化菜谱抽取
- 手动重写/优化笔记
- 二次分析
- 知识库提取

高级提示词只作为附加指令，不会替换程序内置的 JSON/Markdown 格式、来源保留和不杜撰约束。OpenAI API provider 不使用这项 CLI 专属配置。

例如：

```bash
python -m bili_recipe_notes "https://www.bilibili.com/video/BVxxxx" \
  --llm-provider codex \
  --llm-extra-instructions-file my-recipe-prompt.txt
```

UI 中的菜谱预览会把 `note.md` 内的 `images/...` 相对路径解析到对应输出目录；`note.md` 本身仍保留相对路径，便于连同 `images/` 一起移动或打包。

### cookies.txt 说明

部分视频需登录态。可将浏览器导出的 Netscape 格式 cookies 保存为 `cookies.txt`，通过 `--cookies` 传入。

“设置与数据”的登录配置支持从已登录的 Edge 手动导入和刷新。工具只保留 Bilibili 域 Cookie，验证登录成功后保存到 `data/state/cookies/bilibili-edge.txt`，不会在日志或批次文件中写入 Cookie 内容。

如果遇到 Bilibili `HTTP Error 412: Precondition Failed`：

- CLI/UI 会自动刷新匿名请求指纹并重试，默认最多尝试 5 次，等待时间依次为 30、60、120、240 秒；前台 CLI 会在终端显示等待和重试进度。
- 5 次仍失败后才会把当前阶段标记为失败，批处理可以继续处理其他条目，不需要手动终止程序。
- 先关闭 UI 重新双击启动文件，启动脚本会自动检查并重装项目锁定的 `yt-dlp` 版本。
- 需要升级时先更新 `requirements.txt` 中的版本号，再执行 `python -m pip install -r requirements.txt`。
- 如果视频需要登录态，重新从浏览器导出最新 `cookies.txt`，并在 CLI/UI 中传入。

## 输出示例

```text
data/recipes/<UP主>/规范菜名--BVID/
├── source.json          # 原视频元数据；原始阶段即生成
├── recipe.json
├── recipe.review.json   # 开启逐项审核时生成
├── recipe.ai-review.json # AI 审核归类的独立记录；不覆盖生成版
├── note.md
├── extra_analysis.md
├── transcript.json
└── images/
    ├── step_01.jpg
    └── ...
```

`note.md` 是面向检索和快速回顾的最终版：默认最多 10 个关键阶段、4 张关键步骤图，不显示置信度、字幕证据或审核意见。完整证据仍保留在 `recipe.json`；开启审核版后，也会写入 `recipe.review.json`，可在 UI 中像解决 merge 项一样逐项确认，全部解决后再应用到最终版。

## 二进制版本发布（含 Windows）

仓库已提供 GitHub Actions 工作流 `.github/workflows/release-binaries.yml`：

- 打 `v*` tag（如 `v0.2.0`）会自动构建 Linux / macOS / Windows 的 CLI 和 UI 可执行文件。
- 构建后会自动附加到 GitHub Release。
- Pull Request 会运行 Python 测试、语法检查、CLI 打包启动冒烟测试，以及 Web 锁定依赖安装、构建和同步行为测试。
- 本地也可手动构建 CLI：`python -m PyInstaller --clean --noconfirm bili-recipe-notes.spec`。

本地 UI 打包脚本：

- Windows: `package-ui-windows.bat`，输出 `dist/BiliRecipeNotesUI.exe`
- macOS: `package-ui-mac.command`，输出 `dist/BiliRecipeNotesUI`

macOS 首次运行打包脚本前可能需要：

```bash
chmod +x package-ui-mac.command
```

## 开发与验证

新功能主要通过 FastAPI 和 React 管理台实现。旧版 Streamlit 保留已有入口和兼容性修复，移动端管理、版本整理与共享控件分别位于 `ui_mobile_page.py`、`ui_curation_page.py` 和 `ui_shared.py`。

| 入口 | 模块分工 |
| --- | --- |
| `mobile_sync.py` | 数据库和同步事务。`sync_index` 处理索引，`sync_assets` 维护资源引用，`sync_snapshot` 分页，`sync_meals` 和 `sync_practices` 处理订单及心得 |
| `pipeline.py` | 保留 CLI 和任务调用入口。`pipeline_state` 定义任务及产物校验，`pipeline_capture` 采集，`pipeline_generation` 生成，`pipeline_batch` 处理批次 |
| `recipe_extractor.py` | 提取流程。`recipe_models` 统一菜谱结构与分类，`recipe_prompt` 构造提示词，`recipe_parsing` 解析和校验模型输出 |
| `knowledge_base.py` | 提取与整理烹饪知识。`knowledge_storage` 负责持久化和备份，`knowledge_export` 负责导出 |

在项目根目录运行后端测试和编译检查。前端使用锁文件安装，测试包括类型检查、构建和同步行为。`scripts/flux_klein/smoke_test.py` 需要独立的生图服务和测试环境，只在显式运行时请求服务。

```bash
python -m pytest -q
python -m compileall -q bili_recipe_notes tests
cd web
corepack pnpm@12.6.0 install --frozen-lockfile
corepack pnpm@12.6.0 test
```

## 后续计划

见 [TODO.md](TODO.md)。当前支持本机管理与受信局域网内的家庭点餐，多家庭账号隔离和公网部署仍在计划之外。

## 示例数据

`examples/sample_transcript.json` 提供了最小 transcript 样例。

### 批量 AI 生成示意封面

在菜谱库多选后点击“批量生成示意封面”，或到“任务中心 → 新建 AI 任务 → 封面任务模式 → AI 生成示意封面”。每道菜生成一张 1024×1024 图片。提示词优先说明构图和风格，再提供菜名、食材及调料名称和最后三步的操作摘要，不发送逐项字幕证据、截图路径或审核意见。勾选参考图时使用当前展示封面（无图条目记录失败）。单条详情也提供生成入口。

复用正式封面持久队列，支持执行数量限制、暂停、续跑和失败重试，单条失败继续下一道。选帧与生图共用长期目录 `.frame-selection/covers/<菜谱标识>/`。`best.json` 记录最佳结果。发布时将图片编码为原分辨率无损 WebP，解码核对像素后按 SHA-256 保存，同一道菜的相同图片复用一份。同步数据库记录图片路径、格式、大小和摘要。最新候选保存在 `candidates/`，审核时可到“审核工作台 → 成品图”核对和裁剪。确认后的 AI 来源保留 `ai_generated` 标记和非实拍说明。新任务的日志与中间产物位于 `tmp/`，清理已结束的任务目录后仍可读取最佳封面和最新候选。

后端从当前数据目录 `state/cover-generation.json` 读取 `url` 和 `token`，也支持 `BILI_COVER_GENERATION_URL` / `BILI_COVER_GENERATION_TOKEN` 环境变量。配置文件权限应为 600；令牌不传给前端、不写入任务记录。当前连接 `http://10.21.176.48:8766`，配置文件已在本机设置。服务端部署见 [Klein 服务说明](scripts/flux_klein/README.md)。远端连续请求复用同一模型进程，队列结束或暂停主动释放；连接异常或无请求 120 秒后自动释放。

生成封面默认优先使用已有封面作参考，无图时自动改为文生图；覆盖所有可展示菜品（含手动下架），已有人工封面仅作为参考，不自动替换。AI 来源标记保存在候选记录、无损 WebP 的 EXIF 图像描述和人工确认后的 `cover_source_kind=ai_generated` 字段中。提示词明确禁止生成文字，并要求去除参考图中的字幕、包装文字和水印；模型仍可能不完全遵循，需在确认封面时检查。任务详情按成功条目的实测耗时估计剩余时间，首条完成前采用 90 秒/道经验值；无空闲 GPU 时暂停，可稍后恢复。

封面展示优先级：人工确认的封面 → 有效且判定通过的成品原帧 → 有效 AI 生成图 → 既有回退图片。没有理想视频封面时，管理页与点餐页自动使用 AI 图，并在同步数据库保留 `cover_source_kind=ai_generated` 和非实拍说明；不改写原始菜谱。候选新增、过期或图片损坏会使增量索引缓存失效，重新选择可用封面。
