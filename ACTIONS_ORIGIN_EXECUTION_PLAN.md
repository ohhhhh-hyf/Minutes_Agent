# 待办任务 `origin` 字段与双通道抽取 — 执行清单

> 状态：已按最新决策更新（本文件仅为执行清单，尚未修改任何生产代码）
>
> 范围：仅待办任务（`tasks/actions`）及其测试。**不影响纪要、视觉、分类器、记忆等其他任务，也不改动 `infra/calendar` 内部逻辑。**
>
> 唯一受控的跨文件改动：`main.py` 中 `texts.actions_text` 的类型由 `str` 放宽为 `list[str]`（详见第 2 节）。
>
> 本版核心：**用户通道一次调用处理整个 `actions_text` 数组**，输出与原文通道完全相同的 `{"actions":[...]}`；**不引入 skip / index / source_position / merge_key**；拆分、合并、丢弃由模型决定；代码只做**只检查、不修复**的覆盖校验（用于逐条记录 dropped）。

---

## 0. 目标

1. 每条待办新增 `origin` 字段，取值统一小写：`"user"` 或 `"ai"`。
2. `texts.actions_text` 是**字符串数组**；模型应逐条落地（至少 `title` + `item`，owner 允许为空）；代码通过覆盖校验记录 covered / dropped，**只审计、不修复**。
3. 会议原文 AI 抽取与用户标记抽取**分开进行**，再做整合去重。
4. 同一条待办两边都有时只输出一条，`origin="user"`；字段冲突按"用户优先，AI 补缺"。
5. 输出顺序：用户条目在前，AI-only 条目在后。
6. 只有"明显误标"允许丢弃，且需可追溯（日志 + monitor 计数）。
7. 用户通道**只吃 `actions_text` 数组，不附会议原文**。

---

## 1. 已确认决策

| # | 决策项 | 结论 |
|---|---|---|
| 1 | 抽取方式 | **双通道**：用户通道 + 原文通道，各自一次调用 |
| 2 | 用户通道输入 | **整个 `actions_text` 数组，一次调用**（不逐条调用） |
| 3 | 输出 schema | 两个通道统一为 `{"actions":[...]}` |
| 4 | 中间字段 | **不引入** `skip` / `index` / `source_position` / `source_indices` / `merge_key` |
| 5 | 拆分/合并/丢弃 | **由模型决定**（用户通道看得到整个数组） |
| 6 | 去重策略 | **只做用户 vs AI 去重**；用户优先；保守阈值，**宁可重复不可错并** |
| 7 | `deadline` 冲突 | **用户优先** |
| 8 | `owner` 冲突 | **用户优先，AI 补缺** |
| 9 | 用户条目 owner 为空 | **`null`**（字段类型放宽为可空） |
| 10 | 输出顺序 | **用户条目在前，AI-only 在后** |
| 11 | `origin` 大小写 | **统一小写**：`"user"` / `"ai"` |
| 12 | 接口类型 | `actions_text` **只接受 `list[str]`**，不接受单个字符串 |
| 13 | 审计信息 | **日志必做**；`monitor` 增加来源/合并/丢弃计数 |
| 14 | 覆盖校验 | **B：只检查，不修复**；逐条记录 covered / dropped |
| 15 | 用户内部去重 | **完全交给模型**；代码不做 user-user 去重 |
| 16 | 明显误标 | 模型不输出；代码通过覆盖校验记为 dropped（无 skip 字段） |
| 17 | 覆盖判断阈值 | 关键词包含 ≥4 字 / bigram Jaccard ≥0.50 / 关键词重叠 ≥0.50，任一满足 |
| 18 | 用户条目内部顺序 | 按**模型输出顺序**，代码不做事后重排 |
| 19 | `origin` 字段位置 | 追加在原 7 字段之后；Calendar 字段继续排在最后 |
| 20 | `ACTIONS_TEXT_PROMPT_BLOCK` | **删除**；同时删除动态拼接逻辑 |
| 21 | 去重合并阈值 | `MATCH_THRESHOLD` 从 `.env` 读取（`ACTIONS_DEDUPE_MATCH_THRESHOLD`，默认 0.85）；`CONTAINMENT_THRESHOLD=0.60`、`REVIEW_THRESHOLD=0.70` 写死 |
| 22 | Prompt 组装 | **取消动态拼接**；原文通道固定 System Prompt；用户通道独立固定 Prompt；删除 `ACTIONS_TEXT_PROMPT_BLOCK` 与 `【用户标记待办原文】` 条件判断 |

---

## 2. 接口契约变更（阻塞项）

### 2.1 现状

- `main.py:197`：`texts: dict[str, str]`
- `main.py:218-224`：`_check_text_keys` 中 `{k: str(v) for k, v in ...}`

实测结果：

```
actions_text = ["下周五提交报告", "准备测试环境"]  → ValidationError (422)
actions_text = "下周五提交报告"                    → OK（被当成 str）
```

**当前接口根本不接受数组，这是本需求必须先解决的前置问题。**

### 2.2 目标契约

- `texts` 类型改为 `dict[str, str | list[str]]`；
- `actions_text`：**必须是 `list[str]`**，每个元素为非空字符串；传 `str` 直接 422；
- 其他 key（`transcript` / `keypoints` / `notes` / `vision_info`）：保持 `str`；
- 校验失败返回 422，错误信息说明 `actions_text` 必须为字符串数组。

### 2.3 影响面确认

- 纪要链路 `tasks/minutes/multi_source.py:46-93` **只读 keypoints / notes / vision_info，完全不读 actions_text**，因此类型放宽不影响纪要。
- `api_test/actions.py:1022` 当前发送 `"actions_text": ""` → 需改为 `[]`。
- `tests/test_end_to_end.py:434` 当前发送字符串 → 需改为数组。
- `tasks/actions/agent.py` 的 `build_actions_user_message` 不能再把 actions_text 拼成一段文本；用户通道需要直接使用数组。

---

## 3. 总体流程

```
                       ┌─ texts.actions_text (list[str]) ──►【用户通道】──► user_actions
                       │                                      origin=user
输入 texts ────────────┤                                      一次调用 + 数组输入
                       │                                      模型决定拆分/合并/丢弃
                       │
                       └─ transcript + keypoints ──►【原文通道】──► ai_actions
                          notes + vision_info        origin=ai
                                                     一次调用 + 严格准入

user_actions ────────────────────────────────────────────────┐
                                                             ▼
ai_actions ─────────────────────────────────────────────►【normalize（8 字段）】
                                                             │
                                                             ▼
                                              【覆盖校验（只检查，不修复）】
                                                             │
                                                             ▼
                                                   【用户 vs AI 去重】
                                                             │
                                                             ▼
                                                   merged_items（带 origin）
                                                             │
                                              有 time? ──────┴──── 无 time
                                                 │                    │
                                            【Calendar】           直接输出
                                                 │
                                           11 字段输出
```

---

## 4. 数据契约变更

### 4.1 字段结构

**无 Calendar（态 B）— 8 字段：**

```
title, item, owner, deadline, collaborators,
acceptance_criteria, dependency, origin
```

**有 Calendar（态 A）— 11 字段：**

```
title, item, owner, deadline, collaborators,
acceptance_criteria, dependency, origin,
deadline_raw, deadline_display
```

> `deadline` 仍是被 Calendar 覆盖后的绝对时间（`...+08:00`）；
> `deadline_raw` / `deadline_display` 语义不变。

### 4.2 类型变更

| 字段 | 变更 | 说明 |
|---|---|---|
| `origin` | 新增，`Literal["user","ai"]` | 由代码确定性赋值，不让 LLM 输出 |
| `owner` | `str` → `str \| None` | 仅用户条目允许为空；AI 条目仍要求非空 |
| `title` | 用户条目允许由 `item` 派生 | 保证至少 title/item 有值 |
| `item` | 用户条目允许回退原文片段 | 保证不丢条目 |

### 4.3 中间结构

两个通道的 LLM 输出统一为：

```json
{
  "actions": [
    {
      "title": "提交测试报告",
      "item": "提交测试报告",
      "owner": null,
      "deadline": "下周五",
      "collaborators": [],
      "acceptance_criteria": null,
      "dependency": null
    }
  ]
}
```

- **没有 `skip` 字段**：明显误标直接不输出；
- **没有 `index` / `source_position` / `source_indices` / `merge_key`**；
- 用户通道和原文通道结构完全一致；
- `origin` 由代码在通道层赋值；
- 覆盖校验、丢弃记录只存在于代码内部日志，不进入 LLM 输出契约。

---

## 5. 实施清单

### 5.1 API 层（`main.py`，受控改动）

- [ ] `texts` 类型：`dict[str, str]` → `dict[str, str | list[str]]`；
- [ ] `_check_text_keys`：
  - [ ] `actions_text` 必须为 `list[str]`，逐元素校验非空字符串；
  - [ ] `actions_text` 传 `str` → 422；
  - [ ] 其他 key 必须为 `str`；
- [ ] 更新 `texts` 字段的 description；
- [ ] 更新 `api_test/actions.py`：`"actions_text": []`；
- [ ] 更新相关测试中的字符串入参。

### 5.2 Prompt 层（`tasks/actions/prompts.py`）

- [ ] **删除** `ACTIONS_TEXT_PROMPT_BLOCK`；
- [ ] **删除** `build_actions_system_prompt`（整个函数，含 `【用户标记待办原文】` 判断）；
- [ ] **取消动态拼接逻辑**：不再根据上下文标签条件追加 block；
  - [ ] 原文通道使用**固定 System Prompt**；
  - [ ] 用户通道使用**独立固定 System Prompt**；
  - [ ] 删除 `ACTIONS_KEYPOINTS_PROMPT_BLOCK` / `ACTIONS_NOTES_PROMPT_BLOCK` / `ACTIONS_VISION_PROMPT_BLOCK`，内容合并进原文通道固定 Prompt；
- [ ] 新增「用户标记待办抽取」专用 System Prompt（详见第 8 节）：
  - [ ] 输入是整个 `actions_text` 数组；
  - [ ] 输出 `{"actions":[...]}`，与原文通道一致；
  - [ ] 模型自行决定拆分、合并、丢弃；
  - [ ] **禁止输出** `skip` / `index` / `source_position` / `source_indices` / `merge_key`；
  - [ ] 每条至少 `title` + `item`，owner 可为 `null`；
- [ ] 改造现有原文抽取 System Prompt，并重命名为 `AI_ACTIONS_SYSTEM_PROMPT`：
  - [ ] 移除对 `actions_text` 的依赖与"候选"措辞；
  - [ ] 保持严格准入（owner + item 必填）；
  - [ ] 输出仍为 `{"actions":[...]}`，不包含 `origin`；
- [ ] 消息组装拆分：
  - [ ] AI 通道消息：`transcript + keypoints + notes + vision_info`，**排除 actions_text**；
  - [ ] 用户通道消息：直接传 `actions_text` 数组（JSON 数组或逐行列表），**不编号**；
- [ ] 更新 `tasks/actions/__init__.py` 导出：移除 `build_actions_system_prompt`；导出 `USER_ACTIONS_SYSTEM_PROMPT`、`AI_ACTIONS_SYSTEM_PROMPT`、`ACTION_FIELD_SPEC`。

### 5.3 编排层（`tasks/actions/agent.py`）

- [ ] 将当前"单次混合抽取"拆为两次独立抽取：
  - [ ] 用户通道：`actions_text` 非空时才调用；为空则跳过；
  - [ ] 原文通道：始终执行（transcript 必填）；
  - [ ] 两次调用并行执行（`asyncio.gather(return_exceptions=True)`），失败隔离。
- [ ] 每条结果由代码赋 `origin`：
  - [ ] 用户通道 → `"user"`；
  - [ ] 原文通道 → `"ai"`。
- [ ] 顺序：抽取 → normalize → 覆盖校验（只检查，不修复）→ 用户 vs AI 去重 → Calendar；
- [ ] 保持现有双态逻辑与落盘目录逻辑不变。

### 5.4 用户通道

- [ ] 输入：整个 `list[str]`，一次调用；
- [ ] 输出：`{"actions":[...]}`；
- [ ] 模型自行决定：
  - [ ] 行内/跨行拆分；
  - [ ] 跨行强相关合并；
  - [ ] 明显误标直接不输出；
- [ ] 放宽准入：
  - [ ] `item` 或 `title` 至少一个有效即可；
  - [ ] owner 允许为空，输出 `null`；
  - [ ] title 缺失时从 item 派生；item 缺失时回退原文片段。
- [ ] 覆盖校验（只检查，不修复，详见第 6 节）：
  - [ ] 用文本匹配判断每个输入是否被输出覆盖；
  - [ ] 未覆盖 → 记为 dropped（模型主动丢弃），只写日志；
  - [ ] **不修改模型输出**，不做修复调用。
- [ ] **不引入 skip 字段**。

### 5.5 原文通道

- [ ] 输入不包含 `actions_text`；
- [ ] 一次调用；
- [ ] 保持现有严格准入（owner + item 必填）；
- [ ] 输出 `origin="ai"`；
- [ ] keypoints / notes / vision_info 作为消息中的辅助材料保留；
- [ ] 辅助材料的使用规则已合并进固定 System Prompt，不再动态拼接；
- [ ] 输出结构与用户通道完全一致。

### 5.6 去重（已定稿，详见第 9 节）

- [ ] 新增独立模块 `tasks/actions/merge.py`（纯函数、易测试）；
- [ ] **只做用户 vs AI 去重**（用户内部拆分/合并已由模型完成）；
- [ ] 两段式匹配：精确哈希匹配 + 保守模糊匹配；
- [ ] 阈值配置：`MATCH_THRESHOLD` 从 `.env` 的 `ACTIONS_DEDUPE_MATCH_THRESHOLD` 读取（默认 0.85）；`CONTAINMENT_THRESHOLD=0.60`、`REVIEW_THRESHOLD=0.70` 写死；
- [ ] 在 `.env` 增加 `ACTIONS_DEDUPE_MATCH_THRESHOLD=0.85`；
- [ ] 硬门控：owner + 最小化 deadline 检查（两边都有时归一化字符串必须相等，**不解析日期、不依赖 Calendar**）；
- [ ] 字段合并：
  - [ ] `origin` 固定为 `"user"`；
  - [ ] `item` / `title` 保留用户版本；
  - [ ] `deadline` 用户优先，AI 补缺；
  - [ ] `owner` 用户优先，AI 补缺；
  - [ ] `collaborators` 并集去重；
  - [ ] 其余字段用户优先、AI 补缺；
- [ ] 排序：用户条目在前，AI-only 在后；
- [ ] 合并异常降级为"不去重、保留两条"，绝不丢数据。

### 5.7 normalize

- [ ] `normalize_action_item(raw, origin="ai")` 增加 `origin` 参数（默认 `"ai"`，保持现有调用兼容）：
  - [ ] `origin="ai"`：保持现有严格准入；
  - [ ] `origin="user"`：放宽 owner 必填；
- [ ] 返回值统一包含 `origin`；
- [ ] `owner` 为空时输出 `null`；
- [ ] 更新 `STANDARD_ACTION_FIELDS`（当前未被引用，仅文档一致性）。

### 5.8 Calendar 集成

- [ ] **不改 `infra/calendar` 内部逻辑**；
- [ ] 确认 `enrich_actions_deadlines` 浅拷贝会原样保留 `origin`；
- [ ] 用户条目与 AI 条目走同一套 deadline 推导；
- [ ] 无 deadline 的条目保持 `deadline=null`。

### 5.9 响应与落盘

- [ ] `actions` 与 `actions_update` 均包含 `origin`；
- [ ] `data.text` / `data.file_name` 语义不变；
- [ ] `actions.json` / `actions_update.json` 自动带上 `origin`；
- [ ] `monitor` 增加来源/合并/丢弃计数（详见第 10 节）。

---

## 6. 用户通道覆盖校验（只检查，不修复）

> 目的：不要求模型输出索引或 skip，同时逐条记录"哪些输入没有出现在输出里"。
> 覆盖校验只做审计，**不修改模型输出，不做修复调用**。

### 6.1 覆盖判断

对每个输入字符串 `s_i`，检查是否存在至少一条 user action 与它相关：

| 判断方式 | 阈值（初始值） |
|---|---|
| 关键词包含 | 归一化 action 的 item/title 包含 `s_i` 的关键短语（≥4 个中文字符），或反之 |
| 字符相似 | 字符 bigram Jaccard ≥ **0.50** |
| 关键词重叠 | 关键词/交付物词重叠 ≥ **0.50** |

- 任一满足 → 视为 covered；
- 否则 → 视为 dropped（模型没有输出它）。

> 阈值只是初始值，用真实数据 + 日志调参；覆盖校验是审计安全网，不要求 100% 精确。

### 6.2 丢弃记录

- 未覆盖的条目 → 记为 dropped；
- 只写日志和 `monitor.dropped_count`，不进入最终输出；
- **不修改模型输出**；
- **不引入 skip 字段**。

---

## 7. 用户通道拆分/合并/丢弃规则（模型侧）

### 7.1 拆分（能不拆就不拆）

**允许拆**：

- 不同交付物；
- 不同责任人；
- 不同截止时间；
- 明显并列连接词引导的独立任务（"另外 / 同时 / 顺便 / 以及"）。

**禁止拆**：

- 同一任务的执行步骤（"先调研，再写方案"）；
- 任务 + 验收标准；
- 任务 + 依赖条件；
- 同义重复。

### 7.2 合并（强相关才合并）

**允许合并**（需同时满足）：

- 同一目标/交付物；
- 责任人相同或可兼容（一方为空也可）；
- 截止时间相同或兼容（一方为空也可）；
- 合并后不丢失任何独立动作。

**禁止合并**：

- 仅同一会议/主题但交付物不同；
- 责任人不同；
- 截止时间冲突；
- 一条是另一条的验收标准/依赖条件（应作为字段补充）。

### 7.3 丢弃（明显误标）

| 类型 | 例子 |
|---|---|
| 空 / 纯标点 | `""`、`"。。。"` |
| 纯情绪/评价/寒暄 | `"这个方案不错"`、`"哈哈"` |
| 纯时间 | `"下周五"`、`"月底前"` |
| 纯提问无承诺 | `"这个谁负责？"` |
| 重复且无新增信息 | 同一句重复出现 |

> 缺少 owner / deadline **不是**丢弃理由。

---

## 8. Prompt 设计（已定稿）

### 8.1 设计原则

1. 两个通道各用**固定 System Prompt**，不做动态拼接；
2. 用户通道一次调用处理整个数组，**直接传数组，不编号**；
3. 两个通道输出统一为 `{"actions":[...]}`；
4. 不输出 skip / index / source_position / source_indices / merge_key；
5. **不提供 few-shot 示例**，保持与现有待办提取 Prompt 一致的规则式风格；
6. 用户通道：模型自行决定拆分、合并、丢弃；
7. 原文通道：严格准入（owner + item 必填）；
8. 不编造 owner/deadline。

### 8.2 共享字段规范 `ACTION_FIELD_SPEC`

```text
【字段规范】
- title：任务小标题（4～12 字），概括核心任务，不包含截止时间；
- item：剥离时间后的可执行动作与预期交付成果正文；
- owner：具体责任主体/团队；无法确定时为 null；
- deadline：忠实提取原文提及的相对时间原词，禁止推算绝对日期；未提及为 null；
- collaborators：配合方数组，无则 []；
- acceptance_criteria：验收标准或交付判定物；未提及为 null；
- dependency：前置依赖条件；无明确制约为 null。
```

> 代码中抽取为 `ACTION_FIELD_SPEC` 常量；下面两套 Prompt 内联使用，避免两处漂移。原文通道在准入硬门槛中额外要求 owner 非空。

### 8.3 用户通道 System Prompt（完整文案）

```text
你是「用户标记待办结构化专家」。

【输入】
输入是一个字符串数组 actions_text，每个元素是一行用户标记的待办原文。
直接按数组处理，不要为元素添加序号。

【任务】
一次性处理整个数组，自主完成：
1. 待办提取；
2. 行内拆分或跨行合并；
3. 丢弃明显误标。

每一行都必须被处理：要么被提取或合并，要么被判定为明显误标；
不得无理由忽略任何一行。

【拆分规则（能不拆就不拆）】
仅当满足至少一条时才拆：
- 不同交付物；
- 不同责任人；
- 不同截止时间；
- 明显并列连接词引导的独立任务（另外 / 同时 / 顺便 / 以及）。

禁止拆分：
- 同一任务的执行步骤（先…再…然后…）；
- 任务 + 验收标准；
- 任务 + 依赖条件；
- 同义重复。

【合并规则（强相关才合并）】
仅当同时满足以下条件时才合并：
- 同一目标/交付物；
- 责任人相同或可兼容（一方为空也可）；
- 截止时间相同或兼容（一方为空也可）；
- 合并后不丢失任何独立动作。

禁止合并：
- 仅同一会议/主题但交付物不同；
- 责任人不同；
- 截止时间冲突；
- 一条是另一条的验收标准/依赖条件（应作为字段补充）。

【丢弃规则（明显误标才丢弃）】
- 空 / 纯标点；
- 纯情绪、评价、寒暄；
- 纯时间表达、无动作；
- 纯提问且无承诺；
- 重复且无新增信息。
注意：缺少 owner / deadline 不是丢弃理由。

【字段规范】
- title：任务小标题（4～12 字），概括核心任务，不包含截止时间；不得为空；
- item：剥离时间后的可执行动作与预期交付成果正文；不得为空；
- owner：具体责任主体/团队；无法确定时为 null，不得编造；
- deadline：忠实提取原文提及的相对时间原词，禁止推算绝对日期；未提及为 null；
- collaborators：配合方数组，无则 []；
- acceptance_criteria：验收标准或交付判定物；未提及为 null；
- dependency：前置依赖条件；无明确制约为 null。

【输出格式】
仅输出纯 JSON，禁止 Markdown 代码围栏或额外解释：
{"actions":[{"title":"...","item":"...","owner":null,"deadline":"...","collaborators":[],"acceptance_criteria":null,"dependency":null}]}

要求：
- 不要输出 origin / skip / index / source_position / source_indices / merge_key；
- 每条至少包含 title 和 item；
- 输出顺序尽量与输入中首次出现的顺序一致；
- 全场无有效待办时输出 {"actions":[]}。

【输出前自检】
1. 每条是否至少有 title + item？
2. 有没有把同一任务的步骤拆开？
3. 有没有把不同交付物合并？
4. 有没有编造 owner/deadline？
5. 有没有把明显误标输出成待办？
6. 每一行是否都被处理（提取 / 合并 / 丢弃）？
```

### 8.4 原文通道 System Prompt（完整文案）

```text
你是「会议待办事项提取专家」。从会议材料中提取尚未完成、可独立执行、可复核的行动项，输出 actions 数组。

【输入】
- 【会议原文】是核心事实源；
- 辅助材料（【用户核心关键点】/【用户划线原话与笔记】/【视觉信息参考(OCR)】）仅用于线索召回与术语校准；与原文冲突以原文为准。

【准入硬门槛（必须同时满足，否则不提取）】
1. 明确责任主体：必须有原文明示或当场认领的具体责任人或团队；
   不得用“大家 / 相关人员 / 团队 / 负责人”等泛称替代具体责任人；
   未明确指定责任主体的，不提取，严禁输出 owner 为 null 或空。
2. 明确交付结果：必须产出客观可检验的交付物或具体成果；
   日常岗位职责、例行审批流程、个人学习反思、工作态度或泛泛建议，不提取。
3. 明确完成终点：必须是能在未来特定节点被验证并结项关闭的专项工作；
   长期持续、无确定终点的日常例行工作不提取。
4. 目标整体聚合：同一责任人针对同一目标的连续行动，必须合并为一条完整待办，
   避免按执行过程拆分为多条碎片。

【辅助材料使用规则】
- 【用户核心关键点】：只用于线索召回；事项必须回原文核对后再生成；
  不得单独证明 owner / deadline / 验收标准；观点、评价、背景不写成待办。
- 【用户划线原话与笔记】：划线原话可用于线索召回；
  个人批注、主观评论、随手标记严禁作为事实；
  不得仅凭笔记新增 owner / deadline / 验收 / 依赖。
- 【视觉信息参考(OCR)】：仅补充术语拼写、参数、数字指标与时间节点；
  严禁凭空创造无关待办；与原文冲突以原文为准。

【字段规范】
- title：任务小标题（4～12 字），概括核心任务，不包含截止时间；不得为空；
- item：剥离时间后的可执行动作与预期交付成果正文；不得为空；
- owner：具体责任主体（严格非空；提取不出明确责任人不提取该条目）；
- deadline：忠实提取原文提及的相对时间原词，严禁擅自脑补年份；未提及其他模糊时限一律设为 null；
- collaborators：配合方数组，无配合方填 []；
- acceptance_criteria：验收标准或交付判定物；未提及设为 null；
- dependency：前置依赖条件，无明确因果制约设为 null。

【输出格式】
仅输出纯 JSON 数据，严禁 Markdown 代码围栏或额外解释：
{"actions":[{"title":"...","item":"...","owner":"...","deadline":"...","collaborators":[],"acceptance_criteria":"...","dependency":null}]}
- 不要输出 origin / skip / index / source_position / source_indices / merge_key；
- 输出顺序尽量与原文出现顺序一致；
- 全场无符合条件的待办时输出 {"actions":[]}。

【输出前自检】
1. 每条是否 owner + item 非空？
2. 是否把同一责任人同一目标的连续行动合并？
3. 是否编造了 owner/deadline？
4. 是否输出了不符合准入的条目？
```

### 8.5 消息组装

**用户通道：**

```text
【用户标记待办原文】
["下周五前提交测试报告，另外让李四准备预发环境", "这个方案不错", "报告记得抄送老王"]
```

**原文通道：**

```text
【会议原文】
...

【用户核心关键点】
...（有则出现）

【用户划线原话与笔记】
...（有则出现）

【视觉信息参考(OCR)】
...（有则出现）
```

### 8.6 与现有 Prompt 的差异

| 项 | 处理 |
|---|---|
| `ACTIONS_TEXT_PROMPT_BLOCK` | **删除** |
| `build_actions_system_prompt` | **删除** |
| `ACTIONS_KEYPOINTS_PROMPT_BLOCK` / `ACTIONS_NOTES_PROMPT_BLOCK` / `ACTIONS_VISION_PROMPT_BLOCK` | **删除**，内容合并进原文通道固定 Prompt |
| `ACTION_ITEMS_GENERATION_SYSTEM_PROMPT` | 重命名为 `AI_ACTIONS_SYSTEM_PROMPT` |
| 新增 `USER_ACTIONS_SYSTEM_PROMPT` | 用户通道专用 |
| 新增 `ACTION_FIELD_SPEC` | 两通道共享字段规范 |
| `build_actions_user_message` | 拆为 `build_user_actions_message` / `build_ai_actions_message` |

---

## 9. 去重逻辑（代码侧，已定稿）

> 去重发生在 Calendar 之前。deadline 不做日期解析，只做最小化字符串相等检查。
>
> 用户内部的拆分/合并已由模型完成，代码**只做用户 vs AI 去重**。

### 9.1 去重对象

- 只做 **user_actions × ai_actions**；
- **不做**用户内部代码级去重；
- **不做** AI-AI 代码级去重；
- 匹配成功后 `item` / `title` 保留用户版本，AI 只补其它字段。

### 9.2 两段式匹配

**Stage 1：精确匹配（哈希）**

- 对 `item` 做文本归一化（NFKC、英文小写、去空白/标点、去完整时间短语、去语气填充词）；
- 构建 AI 索引：`norm_text(item) → [ai_item, ...]`；
- 用户条目查表命中后，再检查 owner / deadline 硬门控；
- 通过则合并；
- 复杂度 `O(U + A)`。

**Stage 2：保守模糊匹配（只处理剩余项）**

- `score = max(difflib_ratio, bigram_jaccard, containment_score)`；
- 包含关系且长度比 ≥ `CONTAINMENT_THRESHOLD` → 直接匹配；
- 否则 `score ≥ MATCH_THRESHOLD` → 候选；
- 硬门控先于分数。

**Stage 3：灰度日志**

- `REVIEW_THRESHOLD ≤ score < MATCH_THRESHOLD` → 只记日志，不合并。

### 9.3 归一化

| 对象 | 规则 | 说明 |
|---|---|---|
| `item` 文本 | NFKC、英文小写、去空白/标点、去完整时间短语、去语气填充词 | 用于文本相似度；可以删时间词 |
| `owner` | 去空白/标点 | 不做模糊匹配 |
| `deadline` | 只去空白/标点，**保留时间词** | 用于最小化相等检查；不能删时间词 |

> 注意：`item` 文本归一化和 `deadline` 归一化是两套规则，不能混用。

### 9.4 硬门控

**owner：**

| 情况 | 判定 |
|---|---|
| 两边都为空 | 兼容 |
| 一方为空 | 兼容 |
| 两边都有且归一化后相等 | 兼容 |
| 两边都有且不等 | **不匹配** |

**deadline（最小化检查）：**

| 情况 | 判定 |
|---|---|
| 两边都为空 | 兼容 |
| 一方为空 | 兼容 |
| 两边都有且归一化后相等 | 兼容 |
| 两边都有且不等 | **不匹配** |

- **不做** fast-path；
- **不做**日期解析；
- **不依赖** Calendar；
- 代价：同一时间的不同写法（"下周五" vs "11月6日"）会被判不匹配，宁可重复。

### 9.5 阈值

| 参数 | 值 | 来源 | 含义 |
|---|---|---|---|
| `MATCH_THRESHOLD` | 默认 **0.85** | **`.env` 的 `ACTIONS_DEDUPE_MATCH_THRESHOLD`** | 模糊分数达到才合并 |
| `CONTAINMENT_THRESHOLD` | **0.60** | 写死 | 包含关系的最小长度比 |
| `REVIEW_THRESHOLD` | **0.70** | 写死 | 灰度区下界，只记日志 |

**配置规则：**

- `ACTIONS_DEDUPE_MATCH_THRESHOLD` 解析为 `float`；
- 合法范围 `0.0 ~ 1.0`；
- 缺失 / 非法 / 越界 → 回落 `0.85`，并记录 warning；
- 启动时读取，修改 `.env` 后需重启服务生效；
- 单元测试可通过函数参数注入阈值，不依赖真实 `.env`。

### 9.6 匹配算法

- 候选对按 `(-score, user_idx, ai_idx)` 排序；
- 贪心 1:1：双方都未匹配、通过硬门控、达到阈值 → 合并；
- 每个用户条目最多匹配一个 AI 条目；
- 每个 AI 条目最多被匹配一次；
- 不使用匈牙利全局最优，保证稳定、可解释。

### 9.7 字段合并

| 字段 | 策略 |
|---|---|
| `origin` | 固定 `"user"` |
| `item` / `title` | 保留用户版本 |
| `owner` | 用户优先，AI 补缺 |
| `deadline` | 用户优先，AI 补缺 |
| `collaborators` | 并集去重（用户在前） |
| `acceptance_criteria` | 用户优先，AI 补缺 |
| `dependency` | 用户优先，AI 补缺 |

- 所有"用户 vs AI 冲突但用户胜出"的字段，记冲突日志。

### 9.8 输出顺序

- 用户条目按**模型输出顺序**在前（代码不做事后重排）；
- 未匹配的 AI 条目按原文顺序在后。

### 9.9 日志

- 精确命中；
- 模糊命中（含 score）；
- 灰度候选（0.70~0.85）；
- 门控拒绝（owner / deadline）；
- 字段冲突；
- 用途：调阈值、回溯误合并/漏合并。

### 9.10 去重方案评估

| 维度 | 表现 |
|---|---|
| **有效** | 用户内部由模型合并；代码只处理用户 vs AI，避免漏并/错并 |
| **高效** | 精确哈希 `O(U+A)`；模糊只算剩余项；无 LLM |
| **轻量** | 仅标准库 `difflib` + 字符串操作；无 embedding、无额外调用 |
| **准确** | owner/deadline 硬门控 + 高阈值 + 用户优先，防止错并 |
| **稳定** | 无随机、确定性排序、固定阈值 |
| **局限** | 语义相近但文本差异大的用户/AI 条目可能不合并（重复），符合"宁可重复不可错并" |

---

## 10. 日志与 monitor

### 10.1 日志事件（必做）

| 事件 | 内容 |
|---|---|
| `[ACTIONS:USER:INPUT]` | 数组长度、各元素截断预览 |
| `[ACTIONS:USER:OUTPUT]` | 模型输出条数 |
| `[ACTIONS:USER:COVERAGE]` | covered / dropped |
| `[ACTIONS:USER:DROPPED]` | 未被输出覆盖、记为 dropped 的原文 |
| `[ACTIONS:DEDUPE:USER_AI]` | 用户 vs AI 合并对 + score |
| `[ACTIONS:DEDUPE:GRAY]` | 灰度候选 + score |
| `[ACTIONS:DEDUPE:CONFLICT]` | 字段 + 两方值 + 最终选择 |
| `[ACTIONS:COUNTS]` | 汇总计数 |

### 10.2 monitor 计数（新增，向后兼容）

```json
"monitor": {
  "cost_time": 1.23,
  "total_count": 6,
  "calendar_executed": true,
  "user_input_count": 5,
  "user_output_count": 4,
  "ai_output_count": 3,
  "merged_count": 1,
  "dropped_count": 1
}
```

- `user_input_count`：actions_text 数组长度；
- `user_output_count`：最终 `origin="user"` 的条数；
- `ai_output_count`：最终 `origin="ai"` 的条数；
- `merged_count`：用户 vs AI 合并条数；
- `dropped_count`：覆盖校验未匹配、被记为 dropped 的条目数。

> 详细审计（covered / dropped、合并来源）只进日志，默认不进响应。

---

## 11. 测试清单

- [ ] API 契约：
  - [ ] `actions_text` 传 `list[str]` 正常；
  - [ ] `actions_text` 传 `str` 返回 422；
  - [ ] 其他 key 传 `list` 返回 422；
- [ ] Prompt / 消息组装：
  - [ ] 原文通道使用固定 Prompt，不再动态追加 block；
  - [ ] 用户通道使用独立固定 Prompt；
  - [ ] `ACTIONS_TEXT_PROMPT_BLOCK` 已删除；
  - [ ] 旧测试 `test_build_actions_user_message_and_prompt` 按固定 Prompt 更新；
  - [ ] AI 通道消息不包含 actions_text；
  - [ ] 用户通道消息为整个数组，不包含会议原文；
  - [ ] 两个通道输出 schema 一致；
- [ ] 用户通道：
  - [ ] 行内拆分；
  - [ ] 跨行合并；
  - [ ] 同任务步骤不拆；
  - [ ] 明显误标不输出；
  - [ ] 缺 owner 保留且为 `null`；
  - [ ] 覆盖校验：covered / dropped；
  - [ ] 覆盖校验不修改模型输出；
- [ ] 去重阈值配置：
  - [ ] `ACTIONS_DEDUPE_MATCH_THRESHOLD` 合法值生效；
  - [ ] 缺失 / 非法 / 越界回落 0.85；
- [ ] 去重：
  - [ ] 用户 vs AI 重复合并为一条，`origin="user"`；
  - [ ] owner / deadline 冲突用户优先；
  - [ ] 相似度不足不合并；
  - [ ] 输出顺序用户在前；
- [ ] normalize：
  - [ ] `origin` 小写且正确；
  - [ ] AI 条目仍严格要求 owner；
- [ ] 端到端：
  - [ ] 态 A：11 字段、Calendar 正常、origin 保留；
  - [ ] 态 B：8 字段、无 actions_update；
  - [ ] actions_text 多条 + 原文多条混合场景；
  - [ ] monitor 计数正确；
- [ ] 回归：
  - [ ] 纪要（minutes）路径不受影响；
  - [ ] 全量测试除既有环境失败外无新增失败。

> 测试代码由 `developer-test-agent` 负责编写/更新，生产代码不直接写测试。

---

## 12. 验收标准

1. 覆盖校验结果中，非误标条目应尽量为 covered；未覆盖条目必须出现在 dropped 日志中，不得静默丢失。
2. 用户条目 owner 缺失时输出 `null`，不被过滤。
3. 两边重复的待办只出现一次，`origin="user"`。
4. `deadline` / `owner` 冲突时用户值生效，AI 仅补缺。
5. 输出顺序：用户条目在前，AI-only 在后。
6. `origin` 严格为小写 `"user"` / `"ai"`。
7. 态 A 输出 11 字段且 `deadline` 带 `+08:00`；态 B 输出 8 字段。
8. `actions_text` 只接受 `list[str]`，传 `str` 返回 422。
9. 纪要、视觉、分类器、记忆、Calendar 内部逻辑零改动。
10. 既有 actions 测试与新增测试通过（排除已知环境配置失败）。

---

## 13. 隔离边界

- [ ] 不改 `tasks/minutes/**`
- [ ] 不改 `tasks/minutes/visual/**`
- [ ] 不改 `tasks/minutes/classifier/**`
- [ ] 不改 `tasks/minutes/memory/**`
- [ ] 不改 `infra/calendar/**`（仅确认透传 `origin`）
- [ ] 不改 `infra/llm/**`
- [ ] 不改 `infra/vlm/**`
- [ ] 不改纪要 / 流式接口逻辑
- [ ] `main.py` **仅**改动 `texts` 中 `actions_text` 的类型与校验；其他逻辑不动

---

## 14. 后续调参（非阻塞）

1. 覆盖校验阈值的最终取值（先用 0.50 / 4 字 / 0.50，后续用真实日志调）。

---

## 15. 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 去重误合并 | 不同任务被吞 | 保守阈值 + owner/deadline 硬门控 + 宁可重复 |
| 用户通道漏条 | 用户标记未体现 | 覆盖校验（只检查）+ 日志 dropped；不修复 |
| 覆盖校验误判 | dropped 记录不准 | 阈值可调；只影响审计，不影响输出 |
| 覆盖校验只审计不修复 | 意外漏条只记录不补回 | 接受（B 决策）；靠 Prompt 约束 + 日志观察 |
| 模型过度拆分 | 待办碎片化 | "能不拆就不拆" + 文字规则约束 |
| 模型过度合并 | 丢失独立动作 | "强相关才合并" + 禁止合并清单 |
| 多一次 LLM 调用 | 延迟/成本上升 | actions_text 为空时跳过；两通道可并行 |
| `owner` 可空 | 下游类型不兼容 | 明确契约变更，通知下游 |
| 接口类型变更 | 旧调用方 422 | 明确 422 文案；更新 `api_test` 与测试 |
| deadline 写法不同 | 漏合并（重复） | 接受；后续可评估是否加日期解析 |
| 去重阈值配置非法 | 合并行为异常 | 解析失败回落 0.85 + warning |

---

## 16. 一句话总结

把 `actions_text` 升级为"**字符串数组形式的第二事实源**"：用户通道**一次调用**处理整个数组，输出与原文通道完全一致的 `{"actions":[...]}`；两个通道使用**各自固定的 System Prompt**（取消动态拼接）；拆分、合并、丢弃由模型决定；代码负责 `origin`、只检查不修复的覆盖校验（记录 dropped）、用户 vs AI 保守去重（`MATCH_THRESHOLD` 可经 `.env` 配置），最后统一走原有 Calendar 回填。
