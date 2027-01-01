<!--
Copyright 2026 @lyty1997

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
-->

<!--
SPDX-FileCopyrightText: 2026 lyty1997
SPDX-License-Identifier: AGPL-3.0-or-later

This file contains material from the public DocRestore baseline at
19ca6b1444758d076d5c3e66b78f68d0066a4694. Original portions remain under Apache-2.0.
DocRestore Pro modified this file after 2026-07-03.
-->

# LLM 精修层（llm/）

## 1. 职责

LLM 精修层负责对 OCR 合并去重后的 markdown 进行“格式修复 + 结构还原 + 缺口检测”，并提供两类增强能力：

- **缺口自动补充（Gap fill）**：当精修检测到内容跳跃时，结合 re-OCR 结果从原始文本中提取缺失片段并插回。
- **整篇文档级精修（Final refine）**：对分段精修重组后的整篇 markdown 再做一遍跨段去重与全局格式清理。

> **ℹ️ 云端 `detect_pii_entities` 已于 S4 删除（2026-06-15）**：人名/机构名检测改**本地 NER**
> （`privacy/ner.py::PIIGuard.detect_entities`，spaCy，名字不出本机）。Pipeline 不再调用任何
> 云端 PII 实体检测方法；`CloudLLMRefiner.detect_pii_entities`、基类
> `BaseLLMRefiner.detect_pii_entities` 默认实现与 `LLMRefiner` Protocol 中的该方法声明已整链删除。
> 详见 [privacy.md](privacy.md) §10.5 / [pii-local-ner.md](pii-local-ner.md)。

同时支持 **云端与本地两种 provider**：

- 云端：通过 LiteLLM 调用各类云模型（Claude / GPT / GLM 等）。
- 本地：通过 OpenAI 兼容 API（vLLM / ollama / llama.cpp 等）调用本地模型。

> 设计原则：**严禁压缩、概括或改写有效内容**；仅修复格式错误、删除明显重复、插入缺口标记/补充缺口内容。

## 2. 文件清单

| 文件 | 职责 |
|---|---|
| `llm/base.py` | `LLMRefiner` Protocol + `BaseLLMRefiner` 公共实现（litellm 调用、refine/fill_gap/final_refine） |
| `llm/circuit_breaker.py` | 同一模型与端点共享失败窗口，每轮半开只允许一个探测 |
| `llm/cloud.py` | `CloudLLMRefiner(BaseLLMRefiner)`（云端 provider 选型标识的薄子类；云端实体检测已 S4 删除，人名/机构名改本地 NER） |
| `llm/local.py` | `LocalLLMRefiner(BaseLLMRefiner)`（共用精修接口，单卡模式在限流后准备本机推理） |
| `llm/prompts.py` | prompt 模板 + GAP 解析（`parse_gaps()` 等） |
| `llm/code_refine.py` | `CodeLLMRefiner`（代码模式字符级精修 / rewrite 模式） |
| `llm/code_repair.py` | `DiagnosticCodeRepairer`（诊断驱动 scoped patch）+ `CodeConsistencyAuditor`（重诊断 + 接受门） |

> 文档分段器 `DocumentSegmenter` 已迁至 `processing/segmenter.py`（见 [处理层文档](processing.md)）。分段不依赖 LLM，属于纯文本处理。

## 3. 对外接口

### 3.1 LLMRefiner Protocol（llm/base.py）

Pipeline 通过此 Protocol 调用 LLM 精修能力。所有方法都是协议成员（基类默认实现），运行时不再做 `hasattr` 能力探测。

```python
class LLMRefiner(Protocol):
    async def refine(
        self, raw_markdown: str, context: RefineContext,
    ) -> RefinedResult: ...

    async def fill_gap(
        self,
        gap: Gap,
        current_page_text: str,
        next_page_text: str | None = None,
        next_page_name: str | None = None,
    ) -> str: ...

    async def final_refine(self, markdown: str) -> RefinedResult: ...
```

> Protocol 不含任何 PII 实体检测方法：原 `detect_pii_entities` 已于 S4 删除（2026-06-15），人名/机构名检测迁至本地 NER（`privacy/ner.py::PIIGuard.detect_entities`，名字不出本机）。

**调用约定**：
- 输入：单段 markdown 文本（`raw_markdown`）与 `RefineContext`（段序号等上下文）
- 输出：`RefinedResult(markdown, gaps, truncated)`
  - `gaps`：从 LLM 输出中解析出的 `Gap` 列表（LLM 通过注释标记表达缺口位置）
  - `truncated`：是否疑似发生了模型输出截断（详见第 6 节）

## 4. 依赖的接口

| 来源 | 使用 |
|---|---|
| `models.py` | `RefinedResult`, `Gap`, `RefineContext`, `Segment` |
| `pipeline/config.py` | `LLMConfig` |

LLM 层不依赖 OCR/processing/output 的实现细节，只消费文本并产出文本与结构化标记。

## 5. 内部实现

### 5.1 `BaseLLMRefiner`（llm/base.py）

`BaseLLMRefiner` 是云端/本地两种实现共享的公共实现，封装：

- LiteLLM 调用参数拼装（model、重试、超时、base_url/api_key 等）
- 单段精修 `refine()`
- Gap 补充 `fill_gap()`
- 整篇精修 `final_refine()`
- 输出截断标记（`finish_reason == "length"` → `truncated=True`）

接口结构：

```python
class BaseLLMRefiner:
    def __init__(self, config: LLMConfig) -> None: ...

    def _build_kwargs(
        self, messages: list[dict[str, str]]
    ) -> dict[str, object]: ...

    async def refine(
        self, raw_markdown: str, context: RefineContext
    ) -> RefinedResult: ...

    async def fill_gap(
        self,
        gap: Gap,
        current_page_text: str,
        next_page_text: str | None = None,
        next_page_name: str | None = None,
    ) -> str: ...

    async def final_refine(self, markdown: str) -> RefinedResult: ...
```

> 基类不再含 PII 实体检测：原 `detect_pii_entities()` 默认实现已于 S4 删除（2026-06-15），人名/机构名检测迁至本地 NER。

服务导入和纯本地还原不加载 LiteLLM。第一次已获准的模型调用在原有出云检查线程内、
检查通过后加载依赖，随后复用 Python 的模块缓存。首次调用承担加载开销。禁止的请求在
加载前拒绝。加载失败直接向调用方报告，不能改用其他提供方或绕过限流。

同一模型和端点共享[熔断状态](https://learn.microsoft.com/en-us/azure/architecture/patterns/circuit-breaker)。
每次准入只结算一次。等待并发额度、交接 GPU、加载和核验模型时中断或失败，
释放本次探测资格，下一次可立即重探。实际请求被取消也不计提供方失败。
只有实际调用的成功或异常才结算相应结果。冷却后只放行一次探测，成功重置窗口，
失败按既定退避重新熔断。排队跨过熔断窗口的请求在发送前重新申请资格，
上轮迟到的成功、失败和取消均不得改变新一轮状态。

关键点：
- `refine()`：
  1) `build_refine_prompt()` 生成 messages
  2) `litellm.acompletion()` 调用
  3) `parse_gaps()` 从 LLM 输出提取 `Gap` 标记并清理标记本体
- `fill_gap()`：
  - 使用 `build_gap_fill_prompt()` 让 LLM 从 re-OCR 文本中“抽取缺失片段”
  - 若模型返回 `GAP_FILL_EMPTY_MARKER = "无法补充"`，则返回空字符串表示无法填充
  - 本地和云端适配器只接受正常完成且能逐字定位在本页、下一页或两页接缝的片段。
    不截取数字或英文词的一部分。未通过时保留缺口，在质量报告记录待复核原因。
- `final_refine()`：
  - 使用 `build_final_refine_prompt()` 对整篇文档去重（跨段重复、页眉水印等）

### 5.2 `CloudLLMRefiner`（llm/cloud.py）

`CloudLLMRefiner(BaseLLMRefiner)` 现为基类的薄子类，仅作 `provider == "cloud"` 的选型标识，纯继承基类的 `refine()/fill_gap()/final_refine()`。

- 原覆盖的 `detect_pii_entities` 及配套私有 helper（`_extract_json_payload` / `_coerce_str_list` / `_CODE_FENCE_RE`）已于 S4 删除（2026-06-15）。
- 人名/机构名检测迁至本地 NER（`privacy/ner.py::PIIGuard.detect_entities`，名字不出本机），不再有云端 LLM 实体识别路径。

### 5.3 `LocalLLMRefiner`（llm/local.py）

`LocalLLMRefiner(BaseLLMRefiner)` 为本地 provider 的实现：

- 纯继承基类的 `refine()/fill_gap()/final_refine()`
- 不再有任何 PII 实体检测方法（原 `detect_pii_entities` 已整链 S4 删除）；PII 实体词表由本地 NER +
  正则 + 自定义敏感词生成。精修内容是否离开本机仍取决于实际 `api_base`，`provider=local` 本身不是
  `local_only` 证明

### 5.4 prompt 模板与 GAP 解析（llm/prompts.py）

`prompts.py` 负责所有提示词模板与解析逻辑：

普通文档的分段及整篇提示均限定[可核实的结构恢复](../recovery-285.md#普通文档的结构恢复)。
视觉行号、有效字符和空白都能定位时才可将独立代码表改成围栏。提示只提供候选约束，
来源复核与本轮是否请求模型无关，读取旧缓存同样要复核。
相邻重拍由归并器判断。模型不得仅按同文、相似度、出现次数、页眉页脚用语或截断猜测删文。
分段、终稿和重复标题重试遵循同一边界。程序根据原文位置和版面证据处理已确认的重复。

- 分段精修：
  - `REFINE_SYSTEM_PROMPT`
  - `REFINE_USER_TEMPLATE`
  - `build_refine_prompt(raw_markdown, context)`
- 整篇精修：
  - `FINAL_REFINE_SYSTEM_PROMPT`
  - `FINAL_REFINE_USER_TEMPLATE`
  - `build_final_refine_prompt(markdown)`
- Gap 补充：
  - `GAP_FILL_SYSTEM_PROMPT`
  - `GAP_FILL_USER_TEMPLATE`
  - `GAP_FILL_EMPTY_MARKER = "无法补充"`
  - `build_gap_fill_prompt(gap, current_page_text, next_page_text?, next_page_name?)`
- 标题提取：
  - `extract_first_heading(markdown) -> str`（取首个标题作 `PipelineResult.doc_title`）

GAP 标记解析：

- `parse_gaps(refined_markdown) -> (cleaned_markdown, gaps)`
- 解析目标形如：
  - `<!-- GAP: after_image=文件名, context_before="前文", context_after="后文" -->`
- **容错策略**：正则尽力匹配；字段缺失或格式畸形的标记直接忽略，不报错不中断。

> 重要：精修 prompt 只依赖页边界标记 `<!-- page: <原图文件名> -->` 与 GAP 标记，不再依赖任何“段间衔接标记”。

### 5.5 Provider 选择与 PII 接缝

同册复识可[合并待识别页](scheduling-resources.md#按需复识和逐条补缺)。
`fill_gap` 仍逐条检查本页、下一页与上下文，核实实际输入和允许的请求目标后发送。
复识缓存、此前的识别或实体检测成功均不能代替本次检查。

Provider 选择由 Pipeline 完成：

- `LLMConfig.provider == "cloud"` → `CloudLLMRefiner`
- `LLMConfig.provider == "local"` → `LocalLLMRefiner`

PII 接缝策略：

- 两个 refiner 都不再承担 PII 实体检测（原云端 `detect_pii_entities` 已于 S4 删除）。
- 人名/机构名检测统一走本地 NER（`privacy/ner.py::PIIGuard.detect_entities`），与 provider 无关，名字不出本机；脱敏正则与自定义敏感词照常生效。

### 5.6 CodeLLMRefiner（llm/code_refine.py，代码模式字符级精修）

包装 `BaseLLMRefiner._call_llm`，对每个 `SourceFile.merged_text` 跑独立 LLM 调用；**不复用** markdown refine 的截断回退 / GAP 解析。两种模式由 `LLMConfig.code_refine_mode` 选择：

| 模式 | 行为 | 解析键 | 行数约束 |
|---|---|---|---|
| `refine`（默认） | 字符级修正（白名单：OCR 噪声、明显拼写错） | `corrected_code` / `corrections` / `unresolved` | 严格 `输出 == 输入`，违反则回退原文 |
| `rewrite` | 允许重排格式、合并断行、补编译必需语法元素 | `rewritten_code` / `summary` | 不强制行数（结构修复优先） |

入口：`async def refine(source: SourceFile) -> CodeRefineResult`。大文件按 `_should_chunk_refine` 自动分片 refine 后拼接，行号偏移由 `_offset_corrections` / `_offset_unresolved` 修正。失败/超时/解析失败一律回退原文 + 标 `code.refine.*` flag，不抛异常打断同任务其他文件。

返回 `CodeRefineResult(refined_text, flags, corrections=[CodeCorrection], unresolved=[CodeUnresolved])`，由 Pipeline 写回 `SourceFile.merged_text` 与 `flags`。

### 5.7 DiagnosticCodeRepairer（llm/code_repair.py，诊断驱动 scoped repair）

适用于诊断器报告 `syntax_dirty` 的 `SourceFile`。流程：

1. **build_repair_contexts**（线程内跑，含 rglob/read_text 阻塞 IO）按诊断 `failing_lines` ± `window_radius` 切出多个小窗口；窗口互不重叠（`_merge_line_windows` 保证间隔）。
2. 逐窗口调 LLM 拿 scoped patch（`ScopedPatch` 含 `edit_range` + `new_text`）。
3. **行号重映射**：patch/edit_range 都是原文行号，按前面 patch 累计 `line_offset` 平移到 `current` 文本坐标系再应用（B7 C2 关键修复）。
4. **行数守恒兜底**：标记 truncating patch（`_is_truncating_patch`）按 reject 处理，避免 LLM 把窗口尾巴截没。
5. **隔离诊断共置兄弟文件**：repair 在临时副本里跑诊断时，把同目录头文件一起放进去，否则缺失 include 会被判 `dependency_dirty(score 0)` 骗过接受门（B7 C13 自审 followup）。

失败/无窗口/全部 reject 时返回原文 + `code.repair.no_windows` 或 `code.repair.reject_*` flag。

### 5.8 CodeConsistencyAuditor（llm/code_repair.py，repair 后接受门）

repair 后的二次审查。流程：

1. 若 repair **改变了行数**，必须基于改写后文本**重新诊断**（`diagnose_source_files([audit_source])`），不能复用 pre-refine 的原文行号诊断（否则授权窗口对不上行号，B7 C3 关键修复）。
2. `audit()` 接受 `previous_result` 与重诊断结果，按"诊断分数未恶化"判定接受 patch；恶化则拒绝并回退到 repair 前文本。
3. 把 audit 的 `flags` / `unresolved` 合并进最终 `CodeRefineResult`。

## 6. 截断检测（Truncation detection）

精修输出的“被截断”会导致：
- 文档尾部缺失
- 代码块/表格/列表不闭合
- GAP 标记不完整

系统采用两级检测并把结果写入 `RefinedResult.truncated`：

1) **模型级信号**：当 `litellm` 返回 `finish_reason == "length"`，直接判定 `truncated=True`。

2) **启发式信号（Pipeline 层）**：当模型未显式标记截断，但输出行数相对输入行数出现异常下降（行数比例阈值 + 最小输入行数），Pipeline 会把该段结果标记为疑似截断并输出告警日志。

   启发式阈值来自 `LLMConfig`，按任务粒度生效：

   | 字段 | 默认 | 含义 |
   |---|---|---|
   | `truncation_ratio_threshold` | `0.3` | 输出行数少于 `输入行数 × (1 - ratio)` 时视为截断 |
   | `truncation_min_input_lines` | `20` | 输入行数 ≤ 此值时不触发启发式（样本小误判率高） |

   仅当 refiner 自报的 `truncated=False` 时才做启发式（避免双重判定）。

最终，Pipeline 会汇总所有段与整篇精修的截断告警，作为结果 warnings 返回给上游。

## 7. 数据流（与 Pipeline 的对接）

LLM 层在完整处理流程中的典型调用路径如下（省略非 LLM 模块细节）：

```
MergedDocument.markdown
    │
    ├─（可选）PII 脱敏：本地 NER PIIGuard.detect_entities()（名字不出本机；原云端 detect_pii_entities 已 S4 删除）
    │
    ▼
processing.segmenter.DocumentSegmenter.segment()
    │
    ▼
BaseLLMRefiner.refine()  × N 段
    │    └─ parse_gaps() → gaps
    ▼
Pipeline._reassemble()  # 简单 join
    │
    ├─（可选）缺口补充：BaseLLMRefiner.fill_gap()  + OCR.reocr_page()
    │
    └─（可选）整篇精修：BaseLLMRefiner.final_refine()
         └─ parse_gaps()（最终精修也可能产生新的 gap）
```

### 分段和完整请求的硬预算

[#301](https://github.com/lyty1997/Muse-Wiki/issues/301) 采用两层约束。调速器只给出期望长度。
普通文档段以本次新增的 Markdown 正文 Unicode 码点数计，包含标记、换行和空白。
前段带入的重叠与分隔单独记录，不能再拼进正文。旧配置默认 8000，普通任务显式覆盖优先，
专用轮换 API 固定 3000。上限须为正。正文到达上限时在合法行界提前切开。
不能为凑长度破坏页标、图片目标、遮盖代号与跨页保护区。没有合法切点时保留完整来源，
超长段不送模型。末段及截断重试仍受约束。按页幻灯片、代码、补缺及整稿有自己的操作合同。
段缓存绑定实际切点和重叠归属，私有续跑仍先复核可确定的历史证据再补发。

实际传输必须先通过来源和隐私核验。取得执行槽后，按已核实的模型、同一代次、实际模板、
特殊 token 和本次最终消息计数，包括重叠、重试提示及附加字段。输入 token 数、实际输出上限和
32 token 安全余量之和不得超过任一可用槽的有效上下文。等号允许。重试内容变化必须重新计数。
显式输出上限必须完整预留。未指定则沿用已核实的服务正上限，服务本身无限制时至少保留
与完整输入等量的改写空间，将扣除输入和余量后的可用容量作为本次生成上限。
工程上不使用字符换算或 [LiteLLM 的通用回退计数](https://docs.litellm.ai/docs/completion/token_usage)
证明具体部署安全。完整上下文与授权是两道独立检查，预算不足不能扩大授权或删减提示。

固定单元只在原有本机轮换独占区对本轮已授权的纯文本实际载荷执行
[模板和分词](https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md)，
使用同一服务的每槽读数。无法计入工具、预测等扩展时拒发。外部自建与云端不主动探测，
缺少同等可信的上下文和计数证据时也不发送。保留已有命中复核和各模式的来源回退或错误，
通过任务警告、质量报告或直接调用异常明示。不能把预算拒绝算作成功样本或上游故障。

普通多册任务的自适应切点按[分册缓存约束](scheduling-resources.md#分册与阶段编排)
回放。切点记录与模型回复分开，不能作为命中、授权、可用上下文或模型执行的证明。

### 单卡轮换

Linux 开发入口 `scripts/start.sh` 从 `~/.config/muse-wiki/llama-swap-model` 读取单行模型别名，
环境变量 `DOCRESTORE_LLAMA_SWAP_MODEL` 优先，显式空值关闭。仅限一个后端进程独占一个
用户自装的 `muse-wiki-llama.service`。该服务须以前台进程监听 `127.0.0.1:18081`，
提供免密 OpenAI 兼容接口，模型别名须与配置一致。不启用开机自启，不共用外部推理负载。
只允许服务端配置启用，生产 runtime 不读取此选项，请求不能指定单元名或可执行文件。

轮换可用时仍区分本机单元和其他任务。独立端点、云端和关闭精修的任务保持流水。
有冲突的本机精修可固定采用保守整册或有限交错，见[分册与阶段编排](scheduling-resources.md#分册与阶段编排)。
首个实际模型请求在出云策略检查后释放 OCR worker 和推理服务，
确认退出后再启动专用单元，核对进程代次、监听归属、模型 ID 和可证实的上下文。
专用单元必须为前台进程并使用整组回收。复识按本册配置恢复引擎。失败不回退云端。
引擎管理器保留未能确认退出的进程身份。分册在交付前和退出时
核对该状态。受管进程终止未确认时停止交付，禁止复用或重新拉起，优先上报
[`PROCESS_TERMINATION_UNCONFIRMED`](pipeline.md)，包括精修回退、并行精修和并发取消路径。
已确认释放后，模型暂时不可用仍可按既有策略保留原文，后续分册可再次尝试。
切换只控制本机既有单元，模型安装、校验及更新仍由部署人管理。
完成精修后模型可保持驻留，需要设备的下一阶段、预热和正常退出会先卸载它。空闲时可执行
`systemctl --user stop muse-wiki-llama.service` 释放显存。以
`DOCRESTORE_LLAMA_SWAP_MODEL= ./scripts/start.sh` 启动可临时禁用轮换。

## 8. 托管本地 LLM 的目标边界

常规本地模式由用户自行安装模型、启动 Ollama/vLLM/`llama-server`，并在任务配置中填写
`model` 和 `api_base`。上面的开发预设可代为启停已安装的服务并填写端点。
仓库目前没有产品级模型 catalog、下载校验、受管进程、更新回滚或一键部署 UI。

目标态会新增独立的 `managed_local` 路径：Linux runtime 管理固定推理 binary 和 GGUF 模型生命周期，
向本层内部注入 loopback 端点与精确模型身份；现有用户自建端点保留为 `external_local` 高级模式。
用户只会看到通过完整任务质量门的模型，下载/更新和本机性能校准均由用户显式发起；模型切换采用可见
停机，不运行双模型。严格本地任务在托管模型不满足准入条件时失败关闭，不自动切换云端；用户另行选择
`no_refine` 时只生成明确标记的本地草稿。

托管模式使用两层身份：`inference_identity_fingerprint` 固定模型 SHA、runtime build、chat template、
semantic profile 与完整采样参数，供任务快照、readiness 和 service generation/task lease 共用；
`operation_fingerprint` 再绑定具体 prompt、版本化 operation context 和输入/输出预算；cache v2 还绑定
包含实际 retry hint/messages/sampling/max tokens 的 canonical request body digest。每个
segment/slide/gap/final/code 请求必须让实际 generation 对即将发送的完整 chat body 一次计数，证明
`counted_prompt + reserved_output + guard` 不超过每槽认证 context，不能沿用当前字符上限或分别 token 化后
相加作为正确性证明。随机 socket、短期 API key 和 PID
不属于稳定身份。阶段与工作量见 [托管本地 LLM 路线](../managed-local-llm-roadmap.md)，L1 组件、registry、
事务、sandbox、API 和 Pipeline 接缝见 [L1 详细设计](../managed-local-llm-design.md)。这些内容是目标设计，
不代表当前接口已实现。
