# 五分钟课堂演示

按 slides 备注顺序讲解。演示用与真实评测相同的合成资料。演示程序从只读评测结果复制一份独立资料库，因此可以在新目录反复排练。

## 主题检索和拒答

使用[独立验收](README.md#主题与拒答独立验收)生成的目录。可以在其中检索和问答。现场导入或替换时，请使用另一个演示副本。

```powershell
$catalog = ".heybuddy/course-v3/delivery-run/catalog"
uv run --locked --extra archive heybuddy-archive --root $catalog search --topic 电影
uv run --locked --extra archive heybuddy-archive --root $catalog show <PDF资料ID>
uv run --locked --extra archive heybuddy-archive --root $catalog ask "Where was Harbor Film Night scheduled?" --use-provider
uv run --locked --extra archive heybuddy-archive --root $catalog ask "Did Ada actually attend Harbor Film Night?" --use-provider
```

先打开 PDF 中触发电影主题的 `silent film` 证据。第一道问答应引用 PDF 给出 Onyx Pavilion。第二道只找到 Ada 预订座位的记录，输出“资料不足，无法回答”。网络不可用时可展示 `report.json` 已保存的结果，仍现场运行搜索与证据定位。

## 原始资料导入和时间线修订

在已完成 `raw-v2` 的项目目录运行。将 `--root` 指向保存课程账本和 `raw-v2` 的实验目录，`--work` 必须是全新、未跟踪的目录。

```powershell
uv run --locked --extra archive python evals/archive/course_demo.py --root .heybuddy/course-v2/run --work .heybuddy/course-v2/classroom-demo --live
```

这次演示包括：

1. 导入一份新的原始文本备忘录。
2. 搜索 `Maple Annex`，限定音频，从地点找到 Cedar Open Studio 的录音和转写时间位置。
3. 实时询问活动地点及入口标牌内容，核对答案同时引用 PDF 和图片。
4. 替换一份修订行程，观察时间线日期改变并核对旧原件仍能定位。

网络不可用时省略 `--live`。此时搜索、导入、替换和时间线仍现场执行，问答步骤明确展示已保存的真实回答。无论哪种方式，都用新的 `--work` 路径重跑，保留上一次演示结果。

展示用时安排见 slides 中的演讲者备注。技术 PDF 记录评测口径、样本数量和失败案例。
