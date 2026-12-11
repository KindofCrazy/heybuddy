# 课程版文件检索评测

运行 `uv run --locked python evals/archive/evaluate.py`。脚本新建临时资料库，写入 20 份数字资料的固定提取结果，由生产索引和搜索代码实际执行每条查询。文件名为无意义编号。相同关键词和标签索引分别运行纯关键词和关键词加图谱。

题目包含 20 个单资料问题、5 个需从场地关联至录音的问题、5 个可匹配多份资料的场地问题和 5 个无答案问题。文件相关性在代码中定义，Top 1 未返回计错，Recall@3 按题平均。无答案题单独统计返回任何结果的次数。

这是可重复的合成资料检索检查。音视频转写、图片理解、事件解析准确率和回答事实一致性需要在真实模型和独立标注数据上另外评估。课堂报告应写明样本数、数据来源与指标定义。

## 课程原始文件评测

[实测结果](COURSE_RESULTS.md)使用另一组 16 份合成原始媒体文件。生成器需要 Windows Speech 的 Microsoft Zira 语音和 FFmpeg。运行真实评测前应准备 PATH 中的 `whisper-cli` 和本地 Base.en 权重，并确认项目配置指向 DeepSeek 官方端点。由运行时读取现有本地配置。以下命令使用同一个被 Git 忽略的账本目录。

```powershell
uv run --locked --extra archive python evals/archive/course_corpus.py --out .heybuddy/course-v2/corpus
uv run --locked --extra archive python evals/archive/course_probe.py --live --config-dir . --root .heybuddy/course-v2/run
uv run --locked --extra archive python evals/archive/course_live.py --live --config-dir . --root .heybuddy/course-v2/run --corpus .heybuddy/course-v2/corpus --whisper-model <权重文件> --stage raw-v1
uv run --locked --extra archive python evals/archive/course_formats.py --live --config-dir . --root .heybuddy/course-v2/run
```

`--stage raw-v2` 在保留 `raw-v1` 结果时复用前 12 份资料的实际提取内容，并从后 4 份原件重新提取。两个阶段使用相同清单哈希、问题和相关文件定义。答案词面检查和引用检查独立报告，报告生成前应核对四道题上的各条陈述。

扫描 PDF 测试额外需要 PATH 中的 Poppler `pdftoppm`。[课堂演示](course_demo.md)使用评测后的可丢弃资料库副本。

## 主题与拒答独立验收

[独立验收结果](COURSE_HOLDOUT_RESULTS.md)使用新的 12 份原始资料，并在运行前冻结文件哈希、14 道检索题和 8 道问答题。生成前请准备同样的 Windows 语音、FFmpeg、whisper.cpp 和本地 Base.en 权重。真实评测仍显式使用 `--live`，并在新目录保存独立账本。

```powershell
uv run --locked --extra archive python evals/archive/course_holdout.py freeze .heybuddy/course-v3/frozen-final
uv run --locked --extra archive python evals/archive/course_holdout.py evaluate .heybuddy/course-v3/frozen-final --run .heybuddy/course-v3/delivery-run --config-dir . --whisper-model <权重文件> --live
```

完整结果写入实验目录内的 `report.json`。相关文件和答案标注用于评分。缺证题通过需要实际检索到片段、真实调用且返回零陈述，接口失败计错。
