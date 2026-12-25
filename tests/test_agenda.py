"""议程解析与统一对齐纯算法自测 (零第三方依赖、零硬编码实例)."""
import sys
from pathlib import Path

DEMO_ROOT = Path(__file__).resolve().parent.parent
if str(DEMO_ROOT) not in sys.path:
    sys.path.insert(0, str(DEMO_ROOT))

from tasks.minutes.agenda import (
    clean_presenter_names,
    ensure_agenda_plan,
    group_transcript_blocks,
    parse_agenda_text,
    probe_valid_agendas,
    process_agenda_for_minutes,
)


def test_clean_presenter_names():
    """测试汇报人人名清洗 (工号、前缀、空格拆分)."""
    assert clean_presenter_names("汇报人: 张三 00585440") == ["张三"]
    assert clean_presenter_names("李四 00939670; 王五") == ["李四", "王五"]
    assert clean_presenter_names("Presenter: Alice Chen") == ["Alice Chen"]


def test_parse_markdown_table_agenda():
    """测试 Markdown 管道表格解析."""
    table = """
| 序号 | 议题全称 | 汇报人 | 时长 |
| --- | --- | --- | --- |
| 1 | 核心交易链路重构方案 | 张三 008899 | 30min |
| 2 | 跨机房容灾部署规划 | 李四 | 20min |
    """.strip()

    plan = parse_agenda_text(table)
    assert len(plan.items) == 2
    assert plan.items[0].seq == "01"
    assert plan.items[0].title == "核心交易链路重构方案"
    assert plan.items[0].presenters == ["张三"]
    assert plan.items[1].seq == "02"
    assert plan.items[1].title == "跨机房容灾部署规划"
    assert plan.items[1].presenters == ["李四"]


def test_parse_list_agenda():
    """测试列表格式议程解析."""
    text_list = """
1. 用户增长策略与渠道分析 汇报人：王海
2. 运营成本精细化管控 汇报人：刘芳 001234
    """.strip()

    plan = parse_agenda_text(text_list)
    assert len(plan.items) == 2
    assert plan.items[0].title == "用户增长策略与渠道分析"
    assert plan.items[0].presenters == ["王海"]
    assert plan.items[1].title == "运营成本精细化管控"
    assert plan.items[1].presenters == ["刘芳"]


def test_ensure_agenda_plan_from_vlm_dict():
    """测试从 VLM 视觉返回的字典格式解析."""
    vlm_dict = {
        "theme": "2026架构研讨会",
        "attendees": ["张三", "李四"],
        "items": [
            {"seq": "01", "title": "微服务治理演进", "presenters": ["赵工"]},
            {"seq": "02", "title": "茶歇合影留念", "presenters": []},
        ],
    }
    plan = ensure_agenda_plan(vlm_dict)
    assert plan.meta.theme == "2026架构研讨会"
    assert len(plan.items) == 2
    assert plan.items[0].title == "微服务治理演进"


def test_ensure_agenda_plan_deprecated_keys_raise():
    """严格校验：传入废弃别名 agenda_items 或 presenter/topic/speaker 必须报错."""
    import pytest

    with pytest.raises(ValueError, match="仅支持 items"):
        ensure_agenda_plan({"agenda_items": [{"title": "议题"}]})

    with pytest.raises(ValueError, match="仅支持 title, presenters"):
        ensure_agenda_plan({"items": [{"title": "议题", "speaker": "张三"}]})

    with pytest.raises(ValueError, match="仅支持 title, presenters"):
        ensure_agenda_plan({"items": [{"title": "议题", "presenter": "张三"}]})

    with pytest.raises(ValueError, match="仅支持 title, presenters"):
        ensure_agenda_plan({"items": [{"topic": "议题", "presenters": []}]})


def test_format1_named_speaker_timestamp():
    """格式 1: 姓名 xx:xx:xx 换行发言内容，含未讨论议题客观剔除与头尾保护."""
    agenda_table = """
| 序号 | 议题名称 | 汇报人 |
| --- | --- | --- |
| 1 | 核心交易链路重构方案 | 张三 |
| 2 | 茶歇交流 | |
| 3 | 跨机房容灾部署规划 | 李四 |
    """.strip()

    transcript = """
主持人 09:00:00
大家早上好，欢迎参加本次架构评审会，今天我们按计划评审核心方案。

张三 09:05:00
我来汇报一下核心交易链路重构方案。我们重构的主要目标是将端到端延迟降低 50%，采用新的异步消息机制和内存池优化，预计三周内完成灰度发布与全量压测。

主持人 09:40:00
好，辛苦。

李四 09:45:00
下面由我汇报跨机房容灾部署规划。我们计划在华东和华北建立双活机房，跨城网络延迟控制在 15ms 以内，通过多副本状态机确保核心账务数据强一致性。

主持人 10:15:00
感谢两位，今天汇报的方案全部拍板通过，请大家按照排期推进，散会！
    """.strip()

    res = process_agenda_for_minutes(transcript, agenda_table)
    assert res.has_valid_agenda is True
    assert [a.title for a in res.valid_agendas] == ["核心交易链路重构方案", "跨机房容灾部署规划"]

    tagged = res.tagged_transcript
    assert "【现场审定的有效议题清单】" in tagged
    assert "今天我们按计划评审核心方案" in tagged
    assert "【议题 1：核心交易链路重构方案】" in tagged
    assert "【议题 2：跨机房容灾部署规划】" in tagged
    assert "感谢两位，今天汇报的方案全部拍板通过" in tagged


def test_format2_diarized_speaker_timestamp():
    """格式 2: 说话人x xx:xx:xx 换行发言内容，无汇报人且无显式路标词."""
    agenda_text = """
1. 语音降噪算法优化
2. 端侧推理内存压缩
    """.strip()

    transcript = """
说话人1 00:00:05
大家好，今天我们主要对一下两个技术点的进展。

说话人2 00:00:20
我先同步语音降噪算法优化的情况。目前我们在低信噪比环境下的语音降噪效果提升了 4 个 dB，传统谱减法在非平稳噪声下残留较多，新的时频掩蔽算法已经能把背景人声压制住，接下来准备做端到端联合训练。

说话人3 00:05:10
再看下端侧推理内存压缩这边。我们把模型权重从 FP16 量化到 INT8 之后，端侧推理内存占用从 180MB 降到了 52MB，峰值内存压缩超过 70%，而且端侧推理耗时几乎没有劣化。
    """.strip()

    res = process_agenda_for_minutes(transcript, agenda_text)
    assert res.has_valid_agenda is True
    assert [a.title for a in res.valid_agendas] == ["语音降噪算法优化", "端侧推理内存压缩"]


def test_format3_pure_lines_free_discussion():
    """格式 3: 无说话人、无时间戳纯换行文本，无转场路标词."""
    agenda_text = """
1. Q3研发预算分配
2. 新人招聘与面试标准
    """.strip()

    transcript = "\n".join([
        "我们先看看Q3研发预算分配的事情，今年整体预算比去年收紧了15%。",
        "算力采购那块占了研发预算的大头，服务器租赁费用建议按季度分批结算，不要一次性压太多资金。",
        "同意，预算这边先砍掉非核心外包预算，把钱集中保住GPU集群和基础研发投入。",
        "另外关于新人招聘与面试标准，最近几周简历筛选通过率偏低，大家觉得标准是不是卡太死。",
        "技术面试的算法题难度可以适当回调，但系统设计和工程落地能力必须严格把关，新人招聘宁缺毋滥。",
        "行，那下周起HR和各组面试官把新的面试标准对齐一下，加快优质候选人的推进节奏。",
    ])

    res = process_agenda_for_minutes(transcript, agenda_text)
    assert res.has_valid_agenda is True
    assert [a.title for a in res.valid_agendas] == ["Q3研发预算分配", "新人招聘与面试标准"]


def test_out_of_order_and_backtracking():
    """测试议题乱序讨论与话题回环: 议程 T1, T2, T3，实际先讲 T3 再讲 T1，最后绕回 T3 (T2 未讨论)."""
    agenda_text = """
1. 数据库分库分表改造
2. 前端埋点规范升级
3. 支付回调幂等性加固
    """.strip()

    transcript = "\n".join([
        "今天时间紧，我们先直接聊支付回调幂等性加固的问题，线上昨天出现了一笔重复通知。",
        "支付回调这块必须在网关层加分布式锁，同时订单表用唯一流水号做幂等校验，防止重复入账。",
        "好，接下来对一下数据库分库分表改造的排期。",
        "订单表目前单表已经突破八千万行，数据库分库分表改造计划按用户ID哈希拆成16个库，下个月初先切只读流量。",
        "对了，刚才聊的支付回调幂等性加固还有个细节，异步重试队列的退避间隔要拉长到30秒，避免下游抖动触发雪崩。",
    ])

    res = process_agenda_for_minutes(transcript, agenda_text)
    assert res.has_valid_agenda is True
    # T2 未讨论应被客观剔除；实际先聊 T3 再聊 T1，顺序应为 [T3, T1]
    assert [a.title for a in res.valid_agendas] == ["支付回调幂等性加固", "数据库分库分表改造"]
    # 验证回环内容聚拢回 T3
    t3_content = "\n".join(b.content for b in res.valid_agendas[0].matched_blocks)
    assert "异步重试队列" in t3_content


def test_english_bilingual_alignment():
    """测试英文双语场景 (lang='en') 与未讨论项剔除."""
    agenda_text = """
1. Cloud Cost Optimization
2. Coffee Break
3. Search Latency Reduction
    """.strip()

    transcript = "\n".join([
        "Let's start with Cloud Cost Optimization for this quarter.",
        "We noticed idle GPU instances are driving up our monthly cloud cost by 30 percent, so auto-scaling policies and spot instances will be rolled out this week.",
        "Next, regarding Search Latency Reduction, our P99 search latency spiked to 450ms after the index migration.",
        "By adding an in-memory cache layer and tuning shard routing, we already cut search latency down to 120ms in staging.",
    ])

    res = process_agenda_for_minutes(transcript, agenda_text, lang="en")
    assert res.has_valid_agenda is True
    assert [a.title for a in res.valid_agendas] == ["Cloud Cost Optimization", "Search Latency Reduction"]


def test_empty_or_no_match_fallback():
    """测试无议程或未匹配时平滑降级."""
    transcript = "大家随便聊聊天气和周末去哪玩。"
    res = process_agenda_for_minutes(transcript, "")
    assert res.has_valid_agenda is False
    assert res.valid_agendas == []
    assert res.tagged_transcript == transcript

    probed = probe_valid_agendas(transcript, "")
    assert probed == []



def test_group_transcript_blocks_formats():
    """测试多种转写文本格式的解析兼容性."""
    text_ts = """
[00:00:10] 张三: 第一种格式
李四 [00:00:20]: 第二种格式
王五 00:00:30
第三种格式换行内容
    """.strip()
    blocks = group_transcript_blocks(text_ts)
    assert len(blocks) == 3
    assert blocks[0].speaker == "张三"
    assert blocks[0].timestamp == "00:00:10"
    assert blocks[1].speaker == "李四"
    assert blocks[1].timestamp == "00:00:20"
    assert blocks[2].speaker == "王五"
    assert blocks[2].timestamp == "00:00:30"

    text_colon = """
【赵六】
第四种括号格式
孙七：
第五种纯冒号格式
    """.strip()
    blocks_colon = group_transcript_blocks(text_colon)
    assert len(blocks_colon) == 2
    assert blocks_colon[0].speaker == "赵六"
    assert blocks_colon[1].speaker == "孙七"


def test_opening_announcement_guard_single_block():
    """测试开场单发言块集中宣读多项议程（报菜名）时，不提前误激活未讨论的第三项."""
    agenda_dict = {
        "theme": "架构研讨与治理演进",
        "items": [
            {"seq": "01", "title": "交易链路架构演进", "presenters": []},
            {"seq": "02", "title": "跨机房容灾部署规划", "presenters": []},
            {"seq": "03", "title": "运营成本精细化管控", "presenters": []},
        ],
    }

    transcript = """
发言者 1 00:00:05
大家早上好，今天有三个议题：第一项交易链路架构演进，第二项跨机房容灾部署规划，第三项运营成本精细化管控。

发言者 2 00:00:35
各位好，我来汇报交易链路架构演进。我们重构的核心目标是将 P99 时延降低 50%，重构完成后异步队列吞吐能力提升 3 倍，预计下月启动灰度放量。

发言者 3 00:20:20
跨机房容灾部署规划这块我们规划了双活集群架构，两地三中心部署，通过多节点同步复制实现跨机房数据强一致保障。
    """.strip()

    res = process_agenda_for_minutes(transcript, agenda_dict)
    assert res.has_valid_agenda is True
    assert [a.title for a in res.valid_agendas] == ["交易链路架构演进", "跨机房容灾部署规划"]


def test_multiple_newlines_in_all_three_formats():
    """测试三类 ASR 文本在发言人/内容之间包含多个连续换行符时的解析与对齐稳定性."""
    # 格式 1 含多个换行符
    t1 = "张三 09:00:00\n\n\n第一行内容。\n\n第二行补充内容。\n\n\n李四 09:05:00\n\n第三行内容。"
    b1 = group_transcript_blocks(t1)
    assert len(b1) == 2
    assert b1[0].speaker == "张三"
    assert b1[0].content == "第一行内容。\n第二行补充内容。"
    assert b1[1].speaker == "李四"
    assert b1[1].content == "第三行内容。"

    # 格式 2 含多个换行符
    t2 = "说话人1 00:01:00\n\n语音降噪进展。\n\n\n说话人2 00:02:00\n\n端侧内存压缩。"
    b2 = group_transcript_blocks(t2)
    assert len(b2) == 2
    assert b2[0].speaker == "说话人1"
    assert b2[1].speaker == "说话人2"

    # 格式 3 含多个换行符
    t3 = "第一段预算讨论。\n\n\n第二段招聘标准。\n\n第三段补充。"
    b3 = group_transcript_blocks(t3)
    assert len(b3) == 3
    assert [b.content for b in b3] == ["第一段预算讨论。", "第二段招聘标准。", "第三段补充。"]


def test_real_world_topic_mention_only_at_start():
    """真实场景: 议题词只在每个议题第1句出现，后续长篇细节均不含标题词，应持续归属当前议题直到下一议题."""
    ag = """
1. 数据库分库分表改造
2. 支付网关限流改造
    """.strip()

    t = "\n".join([
        "我们先看第一个议题，数据库分库分表改造。",
        "目前单表已经突破八千万行，索引树高度太高导致查询变慢，晚上批处理经常把IO打满。",
        "我们按租户ID取模拆成十六个物理库，每个库下面再按月份做水平分片，历史冷数据归档到对象存储。",
        "跨库查询的聚合逻辑统一收口到查询中间件里，业务代码不需要感知底层路由变化。",
        "灰度切流先从百分之五的只读流量开始，观察一周主从延迟和连接池水位再放量。",
        "接下来看第二个议题，支付网关限流改造。",
        "大促期间下游银行渠道接口经常抖动，如果上游不拦住，线程池很快就会被慢请求拖死。",
        "我们在接入层加了令牌桶和自适应熔断，当错误率超过百分之五时自动触发快速失败兜底。",
    ])

    res = process_agenda_for_minutes(t, ag)
    assert res.has_valid_agenda is True
    assert [a.title for a in res.valid_agendas] == ["数据库分库分表改造", "支付网关限流改造"]
    assert [b.index for b in res.valid_agendas[0].matched_blocks] == [0, 1, 2, 3, 4]
    assert [b.index for b in res.valid_agendas[1].matched_blocks] == [5, 6, 7]


def test_embedding_relative_semantic_bridge():
    """验证加入 sim_matrix 相对语义分后，即使正文与议题零字面重合也能准确切分."""
    ag = "1. 核心功能研发进度评估\n2. 上线风险评估与备用方案"
    t = "\n".join([
        "后台接口大概七七八八了，本周内联调完，6月30号一定能封版交付。",
        "没问题，就是研发这几天需要加点班把核心模块的单测和回归用例补齐。",
        "如果到时候服务器扛不住大促期间的高并发流量，出现雪崩该怎么办？",
        "我这周五之前安排一次全链路压测，同时提前做好网关限流和熔断降级。",
    ])
    # 纯字面零重合时，传入模拟的 BGE-M3 余弦相似度矩阵
    sim_matrix = [
        [0.54, 0.44],
        [0.53, 0.45],
        [0.43, 0.56],
        [0.44, 0.55],
    ]
    res = process_agenda_for_minutes(t, ag, sim_matrix=sim_matrix)
    assert res.has_valid_agenda is True
    assert [a.title for a in res.valid_agendas] == ["核心功能研发进度评估", "上线风险评估与备用方案"]
    assert [b.index for b in res.valid_agendas[0].matched_blocks] == [0, 1]
    assert [b.index for b in res.valid_agendas[1].matched_blocks] == [2, 3]
