# Provider 与 Responses 重放

Episode 质量复核新增一条明确调用路径：Host 的 `OrganizationPolicy.episode_reasoning_effort` → `EpisodeOrganizer.organize()` → `OrganizerModel.ask(..., reasoning_effort=...)` → Provider/CycleProvider → 已有 OpenAI 映射。库默认仍不传，其他整理类型也不继承该值；不自动猜测某模型支持哪些档位。Organizer 的 incomplete_response 诊断只保留枚举原因与数值 usage，即使没有完整正文也能区分探针输出预算耗尽和普通请求错误，且不会执行重试。失败调用在维护预算中的 usage 由 CycleProvider 观察，不重复累加 model.metrics。

## 架构组成

`llm/base.py::Provider` 是接受内部消息和 ToolDefinition、返回 ModelResponse 的 Protocol。 `llm/openai_provider.py::OpenAIProvider` 是唯一具体适配器，使用官方 AsyncOpenAI Responses API。 SQLite、MemoryFS、CLI 和会话选择都不进入 Provider；Agent 也不使用 SDK 响应对象。

`generate()` 可选关键字 `reasoning_effort` 接受 `none` / `minimal` / `low`，默认 Python None 表示完全不发送该字段。OpenAIProvider 仅对该次请求映射为 `reasoning={"effort": value}`，不修改实例或主对话默认设置；Automation、维护预算和评测 Provider 包装器按需透传，未指定时保持旧请求形状。QQ 完整性判断默认显式请求 none，可配置 minimal / low 或 default（不传参数）；它与普通主对话和 Compaction 独立。支持档位依模型/端点而定，不按名称猜测，也不在错误后重试其他档位；不支持时返回 ProviderError，由判断器回退时间聚合。[官方 reasoning 文档](https://developers.openai.com/api/docs/guides/reasoning)说明各模型支持范围不同，低 effort 不等于关闭推理。`include=reasoning.encrypted_content` 是返回数据选择，并非推理开关。MockTransport 验证位于 `tests/test_provider.py`。

Host 可显式构造 `OpenAIProvider(..., json_mode=True)`，由该 Adapter 在请求中增加 `text={"format":{"type":"json_object"}}`。默认不发送此字段，普通 Runtime 不开启。首个使用者是独立 v2 JSON Pilot；它控制格式，不保证符合具体业务 Schema，也不剥除围栏、修补正文或触发重试，整理器仍执行原有严格校验。具体服务是否支持需由 Host 核实；DeepSeek 的 [Responses 兼容表](https://api-docs.deepseek.com/zh-cn/guides/responses_api/)明确支持 text.format。`tests/test_long_horizon_pilot.py` 用 MockTransport 检查路由和维护的实际 wire 字段及共享预算，原 Provider 测试继续核对默认请求形状。

## 机制流程

1. 接收统一消息和允许工具，将它们转换为目标模型服务的协议。
2. 发送请求并在时间和预算限制内等待响应，不自动重试可能涉及副作用的轮次。
3. 把文本、调用、用量与必要重放数据转回统一结构，把失败转换成安全错误类别。
4. 模型服务的私有对象不传入执行核心；无法确认可安全压缩的数据保持保守处理。

## 实际运行路径

1. Agent 经 ContextBuilder.prepare/for_request 构造预算内的 Core、Summary 和完整 Run 窗口，连同本轮授权的工具定义传给 generate()。
2. `_input()` 转换 system/user 文本和 tool 输出；assistant 若有 provider_data['openai']，重放其原始 JSON 项目；否则使用归一化文本和调用生成输入。避免重复加入调用。
3. generate() 发起 store=False、truncation=disabled 请求，包含 reasoning.encrypted_content，并按可选 max_output_tokens 设置输出上限，然后等待 SDK。
4. 返回完整响应时提取文本、拒绝回答和 function_call；原始 output 转成普通 JSON，保留在 ModelResponse.provider_data 中；可用 usage 的 input_tokens/output_tokens 及可用 reasoning_tokens 转为内部 TokenUsage，不泄漏 SDK 对象。
5. ContextBuilder 经存储接口保存这些消息；重启后重新加载，Provider 继续走同一个 `_input()`，不需要专门的数据库响应转换逻辑。

## 异常与边界

SDK 超时映射 ProviderTimeout，网络和 HTTP 失败映射安全 ProviderError；不传播响应正文或请求体。不完整或不支持的输出明确报错。SDK 自动重试由 CLI 关闭。 Core Memory 作为普通 user JSON 文本映射，不提升为 system；工具授权由 Registry 检查。正常请求只发送 ContextBuilder 提供的有界工作视图，仍需重放的完整 Run 不丢 Provider 数据；改变模型/端点时仍需兼容对应的历史数据。

## 示例与验证

工具调用历史按 reasoning → function_call → function_call_output → 最终文本重放。 `uv run pytest tests/test_provider.py tests/test_persistent_runtime.py` 使用 MockTransport，验证真实 SDK 收到的恢复后输入与重启前预期一致，不访问真实 API。

V0.6 的 Provider Protocol 仅增加可选关键字 max_output_tokens；Compactor 复用同一接口并传空工具列表，返回调用时拒绝执行。摘要不会把旧 reasoning/密文作为模型输入，近期正常重放仍保留原 JSON。见 `tests/test_compaction.py::test_sdk_compaction_has_no_tools_and_recent_wire_pairs_survive`。输出上限含 reasoning，详见[OpenAI 官方说明](https://developers.openai.com/api/docs/guides/reasoning)；本地估算不能替代服务端 usage。

## V0.7.1 未完成响应诊断

generate() 先把 usage 归一化为内部 TokenUsage，再检查 response.status。非 completed 一律拒绝回放/执行，只在 ProviderError.diagnostics 中携带 ProviderDiagnostics：白名单状态、max_output_tokens/content_filter/unknown 原因以及数值用量；未知服务端原因归一为 unknown。不得传递 SDK error.message、未完成正文、reasoning 文本或其他原始响应数据。

TokenUsage.reasoning_tokens 可为空，兼容端点缺失 output_tokens_details；负数或非法计数按 malformed_response 安全拒绝。正常响应仍保留原 Provider JSON 重放契约。ReflectionError 保留阶段与这组安全数据，CLI 显示它们帮助区分额度耗尽和其他停止原因；普通请求的调用接口不扩张。验证见 tests/test_provider.py 的 incomplete 诊断、缺失 details、非法 usage 测试及 tests/test_reflection.py 的 CLI 失败传递。

## V0.7.2：分阶段计量与真实评测

正常 Agent 和 Compaction 继续使用原 Provider。回答后自动检查由 automation/meter.py::MeteredProvider 记录额外 calls/usage/耗时，复用同一接口，不把 SDK 对象引入 Core。独立 evaluation/runner.py::TraceProvider 用阶段 Prompt 标识 main/compaction/worthiness/extract/select/consolidate，调用前保守预留额度，返回后记录真实 usage；reasoning 是 output 子集。没有新增模型适配器或 SDK 自动重试。

真实评测必须显式 --live，只有固定合成数据，保存正常响应 trace 不导出原始推理；pytest 仍 Fake/MockTransport 无 API。匿名汇总的价格由显式 input/output 参数估算，不是账单。入口、失败与预算见 [Evaluation](evaluation.md)。

## 缓存用量与请求诊断

`OpenAIProvider.generate()` 包装实际适配请求 `_generate()`，将 Responses `usage.input_tokens_details.cached_tokens` 映射为 `TokenUsage.cached_input_tokens`。缺失或 null 表示未知，0 表示服务明确报告未命中；计数必须非负且不大于总输入。未完成响应也通过原 ProviderDiagnostics 保留这项数值，不执行或重试其工具。主 Agent 的原响应审计 JSON 自动包含该字段，无需 schema 迁移；既有 token 列和预算仍按完整输入计数，不把缓存 token 从窗口或额度中扣除。

`llm/telemetry.py::model_call()` 用 ContextVar 为主回答、路由、Learning、Reflection、Organizer 和两种 Compaction 标记调用类型，退出、失败与取消时恢复；未标记入口为 other。OrganizerModel 的调用者（Episode/Thread、角色维护、Proactive 等）归 organizer，Curator 复用 Learner 模型，归 learning。不在这些类别间合并解释命中率。

每次实际 Adapter 调用结束时，`personal_agent.llm.telemetry` 的 INFO 日志输出一条 `provider_request` JSON，含调用类别、固定结果状态、耗时、输入/输出/缓存输入 token 和缓存输入比例；未知计数和比例保留 null。以某类别汇总时，对已知用量使用 `sum(cached_input_tokens) / sum(input_tokens)`，另列未知请求数，不平均各请求比例。该日志不会为 Fake Provider 伪造缓存计量。

`PrefixTelemetry.compare()` 对请求设置、工具定义及每条完整内部消息（含必要 Provider 数据和图片引用）生成 SHA-256。每个 Adapter 最多保留 64 组最近请求 hash，按调用类别、Agent/Conversation/source/Thread 隔离。相邻尝试发生变化时只记录最早变化块的固定类别、索引和前后 hash；未比较过、完全一致分别标记 first_request/identical。不输出消息、参数、工具结果、模型名、私人标识或异常正文。JSON kind 只用于白名单诊断标签，不授予权限。

这是本地内部输入的差异提示，不是服务端 tokenizer、wire 前缀长度或命中证明；上一请求可能失败，缓存也可能过期或未持久化。实际命中只依据服务返回的用量。最小离线验证为 `uv run pytest tests/test_cache_telemetry.py tests/test_provider.py`，覆盖缺失/零/非法计数、未完成返回、日志隐私、分类恢复和有界来源隔离。

## 图片输入

`OpenAIProvider` 可接收 `ImageReader`。`_input()` 对携带 images 的 user 消息生成 input_text/input_image 内容块，先按 Host 全请求上限检查引用，再读取并校验 Agent 隔离的图片，在 wire 请求中编码为 JPEG data URL；纯文本格式不变。数据缺失/损坏或超限停止请求，不自动外网补图。`runtime.open_chat()` 装配原 SQLite 的读取器；工具/Provider 数据重放继续复用原路径。结构、预算、失败和测试见[图片输入](images.md)。


## P5 扩展

P5 OpenAIProvider 仅通过 SDK 结构化错误码识别 context_length_exceeded；safe_compaction 拒绝未知 opaque namespace 和 item_reference。BudgetProvider 包装请求预算；MCP 使用独立协议 Adapter，不改变 Provider 消息模型。

## 未来改进

将安全压缩、图片和 usage 完整性作为明确能力契约，覆盖缺失 usage、截断与超限分类。保持副作用请求不自动重试。
