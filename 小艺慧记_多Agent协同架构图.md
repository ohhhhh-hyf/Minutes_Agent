# 小艺慧记多 Agent 协同框架架构图

> 适用于转正答辩展示，可直接用支持 Mermaid 的编辑器（VS Code / Typora / Obsidian / [mermaid.live](https://mermaid.live) / draw.io 导入）渲染为矢量架构图。

---

## 一、 全景架构图（Mermaid）

```mermaid
flowchart TB
    subgraph L1["1. 统一接入与基座适配层 (main.py + infra/llm)"]
        REQ["统一请求契约<br/>texts(transcript/actions_text/keypoints/notes/ocr) + docs + extra(time/agenda_plan) + memory_link"]
        LLM_GW["基座模型路由网关 (config.py)<br/>OpenAI HTTP / SFT WebSocket / DeepSeek 秒级切换"]
        REQ --> LLM_GW
    end

    LLM_GW -->|"task = minutes"| MIN_FLOW
    LLM_GW -->|"task = actions"| ACT_FLOW

    subgraph MIN_FLOW["2. 纪要提取多 Agent 协同流水线 (tasks/minutes)"]
        direction TB
        MEM_PRE{"是否传入 memory_link?"}
        MEM_GET["记忆检索注入 (memory/render)<br/>Mem0 + BGE-M3 + Qdrant 召回历史上下文"]
        
        AG_CHK{"是否有 agenda_plan 或 docs 议程图?"}
        VLM["VLM 议程识别<br/>extract_agenda_from_image"]
        
        subgraph NORM_MIN["普通纪要分支"]
            CLF["模板分类器 (classify_template)<br/>匹配领域模板"]
        end

        subgraph AG_MIN["议题纪要分支 (agenda/alignment)"]
            ALIGN["双轨原文对齐打标<br/>实名说话人 / 路标词+主题词"]
            SAND["首尾双锚定 Prompt 组织<br/>Top Anchor(锁定议题顺序) + 多源上下文 + Tail Anchor(临门重申 1:1 严格输出)"]
            ALIGN --> SAND
        end

        GEN_MIN["流式纪要生成 LLM (stream_minutes_agent)<br/>+ 后处理 (postprocess)"]

        MEM_PRE -->|"是"| MEM_GET --> AG_CHK
        MEM_PRE -->|"否"| AG_CHK
        AG_CHK -->|"docs 图片"| VLM --> AG_MIN
        AG_CHK -->|"有 agenda_plan"| AG_MIN
        AG_CHK -->|"无议程"| NORM_MIN
        NORM_MIN --> GEN_MIN
        AG_MIN --> GEN_MIN
    end

    subgraph VIS_FLOW["3. 图文混排 Agent 流水线 (tasks/minutes/visual, 后台并发)"]
        direction LR
        SEC_SUM["第0秒并发: 智能章节摘要<br/>(Section Summary)"]
        V_PARSE["Parser<br/>章节解析"]
        V_PLAN["SectionPlanner<br/>配图决策(流/表/树/时间线)"]
        V_EXT["VisualExtractor + MasterPlanner<br/>结合纪要与原文抽取结构化 IR"]
        V_VAL["Validator + Renderer<br/>IR 校验与图文合成"]
        SEC_SUM --> V_PARSE --> V_PLAN --> V_EXT --> V_VAL
    end

    subgraph MEM_POST["4. 长期记忆沉淀闭环 (tasks/minutes/memory)"]
        MEM_EXT["记忆抽取 (extractor)"]
        MEM_REC["语义对账更新 (reconciler)<br/>Batch Embedding 去重并更新至 Qdrant"]
        MEM_EXT --> MEM_REC
    end

    GEN_MIN -->|"纪要 + 原文"| V_PARSE
    GEN_MIN -->|"开启 memory_link 异步触发"| MEM_EXT

    subgraph ACT_FLOW["5. 待办提取双通道 + 语义去重流水线 (tasks/actions)"]
        direction TB
        ACT_IN{"actions_text 是否非空?"}
        
        subgraph DUAL["asyncio.gather 双通道并发"]
            U_CH["用户通道 (origin=user)<br/>自适应上下文(<=5000字全量 / 前600后300切片)<br/>回查语境充实书面化 + 剥离人名时间 + 强合并少拆分"]
            A_CH["原文通道 (origin=ai)<br/>transcript + keypoints/notes/ocr<br/>宁缺毋滥硬门槛(明确主责+交付物+终点, 排除已完成/假设)"]
        end

        subgraph DEDUPE["跨通道去重融合 (tasks/actions/dedupe)"]
            D_S1["Stage 1: 规则精确匹配 (0调用)"]
            D_LLM["Stage 2: 轻量 LLM 下标配对 (仅输出 pairs)<br/>+ Python 确定性校验(下标/owner/deadline 门控)<br/>异常自动降级规则模糊匹配"]
            D_MRG["字段确定性融合 (_merge_fields)<br/>保留用户 title/item + 取更全 owner/更准 deadline + 配合方并集"]
            D_S1 --> D_LLM --> D_MRG
        end

        CAL_CHK{"是否传入会议 time?"}
        CAL_A["态 A: CalendarLLM + Fast-Path<br/>相对时间推导绝对 ISO 时间 -> actions_update.json"]
        CAL_B["态 B: 0ms 跳过 Calendar -> actions.json"]

        ACT_IN -->|"非空"| DUAL --> DEDUPE --> CAL_CHK
        ACT_IN -->|"为空 (单路直通)"| A_CH --> CAL_CHK
        CAL_CHK -->|"非空"| CAL_A
        CAL_CHK -->|"为空"| CAL_B
    end

    subgraph EVAL["6. 离线量化评测闭环 (actions_judge: LangGraph + DeepSeek)"]
        EV_IN["Excel 批量读取 -> LangGraph 状态机打分 -> 写回评分/错误分析/平均分"]
    end

    CAL_A -.->|"MOS/质量评测"| EVAL
    CAL_B -.->|"MOS/质量评测"| EVAL
```

---

## 二、 极简层级速览（纯文本版，方便 PPT 排版对照）

```text
[统一入口 main.py] -> [基座路由网关 infra/llm (HTTP / SFT WebSocket / DeepSeek 秒级切换)]
   │
   ├──► [task = minutes 纪要流水线]
   │       ├─ 若传 memory_link ──► [记忆检索] Mem0 + BGE-M3 + Qdrant 召回历史上下文
   │       ├─ 议程分支判断：
   │       │    ├─ 无议程 ──► [普通纪要] 模板分类器匹配领域模板
   │       │    └─ 有 agenda_plan / docs 议程图(VLM识别)
   │       │         ──► [议题纪要] 双轨原文对齐打标 + 首尾双锚定 Prompt (Top+Tail Anchor)
   │       ├─ [流式纪要生成 + 后处理]
   │       ├─ (后台并发) 纪要 + 原文 ──► [图文 Agent] SectionSummary -> Parser -> Planner -> Extractor/Master -> Validator -> Renderer
   │       └─ (若开 memory_link) ──► [记忆沉淀] extractor 抽取 -> reconciler Batch Embedding 对账更新入库
   │
   └──► [task = actions 待办流水线]
           ├─ [双通道并发] (actions_text 非空时)
           │    ├─ 用户通道 (origin=user): 自适应上下文(5000字直通/前600后300切片) + 语境充实 + 剥离人名时间 + 强合并
           │    └─ 原文通道 (origin=ai): 宁缺毋滥硬门槛 + 排除已完成/假设
           ├─ [语义去重融合 dedupe/]
           │    └─ Stage1 规则精确 -> Stage2 轻量 LLM 下标配对(硬门控校验/异常降级模糊) -> _merge_fields 融合
           └─ [Calendar 双态]
                ├─ 有 time (态A): CalendarLLM + Fast-Path -> 绝对 ISO 时间 (actions_update.json)
                └─ 无 time (态B): 0ms 跳过 (actions.json)
```

---

## 三、 答辩核心技术亮点（可放在架构图侧边栏）

1. **基座解耦与秒级切换**：`infra/llm` 统一抽象 HTTP / SFT WebSocket 接口，业务层零耦合，支撑线上、自部署及后训练模型横向对比。
2. **议题纪要「双轨对齐 + 首尾双锚定 Prompt」**：Python 规则先按实名说话人或路标词对齐原文块，Prompt 采用头部锁定议题顺序 + 尾部临门重申 `1:1` 严格生成（Sandwiched Prompting），解决长会议“Lost-in-the-Middle”漏议题问题。
3. **图文纪要「第 0 秒并发 + IR 驱动渲染」**：主链路启动即并发生成章节摘要；纪要完成后结合原文走 `Parser → Planner → Extractor/Master → Validator → Renderer` 输出结构化 IR 再渲染，避免直接生图失真。
4. **记忆闭环「前检后沉」**：同 `memory_link` 下次开会前先向量检索注入背景；会后异步抽取并与历史记忆 Batch Embedding 对账更新，实现跨场次连续追踪。
5. **待办「双通道隔离 + 下标配对去重 + Calendar 双态」**：用户通道保高召回与碎片合并，原文通道保宁缺毋滥，代码侧确定性赋标 `origin`；跨通道通过轻量 LLM 输出配对下标 + Python 硬门控复核融合，兼顾语义去重与零幻觉；最后按是否传 `time` 走态 A/B 日历推导。
