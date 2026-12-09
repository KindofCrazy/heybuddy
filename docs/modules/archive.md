# 多模态资料归档

`heybuddy-archive` 是独立的本地 CLI。资料目录保存原件和独立 SQLite 目录库。资料里的文字、识别结果和用户图注带有不同来源标记。普通聊天仍读取自己的 SQLite Journal 和 Markdown Memory。

## 运行路径

1. `archive/cli.py::main()` 解析可信 CLI 参数。`Catalog.initialize()` 校验资料根目录的 Git 隐私、创建原件目录，并以单独的 SQLite schema 初始化。默认根目录在当前用户的 HeyBuddy 数据目录下。
2. `Archive.ingest()` 复制所选文件至该资料库的临时目录，限制为 64 MiB，同时计算内容 hash。相同内容导入返回当前资料 ID；`replace` 显式指定资料 ID 并预读当前版本。解析器始终读取本次快照。
3. `extract.extract()` 产生带定位的片段。文本 PDF 按页分段，DOCX、TXT 和 Markdown 提取文档正文。给定 `--use-provider` 时，`extract_pdf()` 用 Poppler 渲染没有文本层的页面，由视觉模型转写并标记为扫描页识别。照片描述复用现有图片校验及 Provider 的 `ImageReader`，图注由用户提供并单独标记。原始 EXIF 拍摄时间可按日期检索，时区缺失时保留原本的墙钟时间。音频经 FFmpeg 转为 16 kHz 单声道，再调用本地 whisper.cpp 取得毫秒区间。视频提取音轨（若有），并描述三个采样画面。
4. `labeled_relations()` 从显式的事件、地点、主题、日期标签提取关系。有 `--use-provider` 时，`ArchiveModel.relations()` 还可从前 12 个有界片段提取关系。`verified_relations()` 核对原句、事件和值，再保存有来源的关系。日期规范化为日，区分计划、发生与语义未明确的资料日期。相同规范化事件名称用于连接资料，重名和别名目前需要在资料中明确区分。
5. `Catalog.publish()` 在写事务内重新检查重复和版本冲突，插入版本和片段、维护 FTS5、保存关系，发布原件后才更新当前版本并提交。检索、图谱和时间线只用当前证据，`show --revision` 可回查旧引用。同名事件的另一份资料仍可支持关系。原件发布和数据库提交之间存在崩溃窗口，可能留下未引用原件。
6. `retrieval.search()` 先用 FTS5、短关键词精确匹配和可选的模态/日期过滤选取片段，过滤问句中常见的英语虚词。从问句明确匹配的事件或地点、主题、日期扩展一跳。扩展既读图谱中的边，也查找可核对的同名事件原文，弥补个别资料漏建关系，再按文件去重。`--no-graph` 关闭扩展，保留相同的文本索引。`graph` 返回活跃关系及来源，`timeline` 按日期输出带引用的 Markdown。`rebuild-search` 从现有活跃片段重建全文索引。
7. `Archive.ask()` 从最多四份文件取有限片段，`ArchiveModel.answer()` 通过现有 Provider 发起一次有界、无工具请求。引用 ID 必须来自该次调用提供的片段，由 CLI 格式化为资料版本及页码或时间位置。没有检索证据时直接输出资料不足。引用 ID 校验可以验证出处，陈述是否受证据支持仍需人工或独立评测。

## 本地验证

```powershell
uv sync --locked --extra archive
uv run --locked --extra archive heybuddy-archive --root .heybuddy/course-demo import .\agenda.pdf
uv run --locked heybuddy-archive --root .heybuddy/course-demo import .\venue.png --caption "事件：银枫展览"
uv run --locked heybuddy-archive --root .heybuddy/course-demo search "银枫展览"
uv run --locked heybuddy-archive --root .heybuddy/course-demo graph "银枫展览"
uv run --locked heybuddy-archive --root .heybuddy/course-demo timeline
```

可准备带文本层的 PDF，在同一页写入 `事件：银枫展览`、`地点：湖畔展馆` 和 `计划日期：2026-12-12`。随后搜索“湖畔展馆”，图谱会关联只提到事件的照片。用 `show <资产 ID> --revision <版本> --evidence <片段 ID>` 定位资料；不指定版本时显示当前版本。

音视频依赖 PATH 中的 `ffmpeg`、`ffprobe` 和 `whisper-cli`。请提前准备可信的本地 whisper.cpp 模型，导入时传 `--whisper-model <模型文件>`，中文可以指定 `--language zh`。带音轨的 MP4 要提供模型，默认还要允许视觉提取。需要纯离线转写有音轨的视频时可显式选 `--video-audio-only`。

`import` 和 `replace` 的 `--use-provider` 会把有界资料内容交给项目配置的模型。照片和视频采样帧需要支持 Responses 图片输入的模型。`ask "湖畔展馆有哪些安排？" --use-provider` 读取同一资料库并生成带引用回答。课堂演示建议使用合成资料。

## 异常与限制

支持 JPEG、PNG、WebP，PDF、DOCX、UTF-8 TXT/Markdown，WAV、MP3、M4A、FLAC、OGG，以及 MP4、MOV、MKV、WebM。音视频上限 180 秒，PDF 上限 80 页，其中每次最多识别 8 个无文本页。每份资产最多 256 个片段。缺少外部工具、模型不可用、证据为空、响应不符合结构或临时导入失败时，CLI 返回可识别的错误，已经发布的版本仍可查询。媒体子进程超时或被取消时会被终止，并等待退出。同一文件内容默认不重新识别。常见数字格式已经覆盖四种模态，遗留编码、视频动作识别和重名事件自动消歧仍有边界。原件以内容哈希命名，历史版本占用存储空间。

离线测试见 `tests/test_archive.py`。用 `uv run --locked --extra archive pytest tests/test_archive.py` 验证图片、PDF、引用、版本更新和事务失败。音视频集成检查有 FFmpeg 时运行，语音识别和视觉模型使用替身。固定的文件检索评测见 [archive evaluation](../../evals/archive/README.md)。
