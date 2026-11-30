"""api_test/minutes_memory_stream.py -- 会议纪要流式直出 + 长期记忆双轨增强测试脚本.

用法:
    1. 确保后台服务已启动 (在 Minutes_Agent 根目录下执行: uvicorn main:app --host 127.0.0.1 --port 8000)
    2. 按需调整 USER_ID、SERIES、TIME 或下方 TRANSCRIPT 会议文本
    3. 运行: python api_test/minutes_memory_stream.py
    4. 效果:
       - 阶段一: 实时打字机流式输出正文 (零延迟推流，此时为纯净基础纪要)
       - 阶段二: 流式完成后，展示最终附带句末溯源打标与文末历史卡片的完整 markdown
       - 阶段三: 核验磁盘落盘文件:
         * 基础纪要: minutes.md
         * 记忆增强纪要: minutes_memory.md
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path
import requests

# ── 服务接口配置 ──
BASE_URL = os.getenv("API_BASE_URL", "http://10.33.240.226:8004")
STREAM_URL = f"{BASE_URL}/api/agent/v1/stream"

# ── 租户与记忆链接参数 ──
USER_ID = os.getenv("API_USER_ID", "1")
MEMORY_LINK = "1"           # 核心阀门：携带 memory_link 触发跨场次记忆追踪
MEETING_TIME = "2026/11/10 14:00"      # 会议时间（用于待办追溯与 Calendar 映射）

# ── 会议转写文本（可直接在此替换测试文本）──
# 示例场景：李工在上一场认领了网关连接池排查，本场汇报已修复结项；赵工认领了新的对账缓存重构
TRANSCRIPT = """
wsh 00:00:28
我转我就咱就得提前一周，其实就只有一周时间。

sjk 00:00:34
就我们后面其实如果不考虑不行，图片那个如果它是云的接口，就我们需要管一下那部分是吧？然后还有我们自己的服务的那边。

wsh 00:00:43
我靠这微服务得开发那个什么还得搞，那这一周可能有点急，

sjk 00:00:51
微服务你和和叶飞那边需要对了一段，现在是做了哪些？

wsh 00:00:59
唉我最近不是刚拿到它那个代码嘛，我就给它改成那个MVP,再改成web socket接口嘛，然后它那个然后还有就是接一些接风控接乱七八糟的东西。然后他那边再改那个它的流式输出嘛，他那边改流式输出，我就直接复用他的逻辑就完了。就是不是的。

sjk 00:01:24
他给你然后你去做流失的分工，然后就就是之前流失那套是吧？

wsh 00:01:28
对，他那边应该是。搞那个他正在搞那个流式输出的那个逻辑在开发嘛，我在封装这个WiFi,整体的WiFi,所有接口，还有那个线程池那些东西。

sjk 00:01:43
行，那相当于。调模型那块到时候是在他那个里面到时候去看一下。

wsh 00:01:48
不我这个调调MVP,模型可能我需要搞一下，但是它可以把那个流式的逻辑改。改一下。

sjk 00:01:55
好好ok.因为这块好改吗？我。

hyf 00:02:01
就现在做了一个实验感觉。不难改，大概。那明天能搞定。

sjk 00:02:07
Ok然后摘要那块之前效果调完，然后现在去改一下是吧？

hyf 00:02:14
呃在议题的摘要还有什么模板摘要都比较稳定，但是就是一直有等等等。能不能多搞点测试用例来。再测。

sjk 00:02:28
我们自己找的有主要是有一些我这边看一下，我们找的要么就是只有那个图片也有对应的文本，就这种可能需要自己照一下。我跟测试去说一下，他们那边专测之前也会整理一批数据。

hyf 00:02:43
Ok还有就是那个其实译成图片理解，它需要按照我给定的格式传进来，这个格式到时候我提供给你也行。

sjk 00:02:53
译成图片理解。这图片内容吗？那个是你跟思华那边微服务去，对是不是？思华那边从

wsh 00:03:03
对就是这块应该是微服务去调嘛，然后我给它封装成叶飞需要的格式嘛，是这意思吗？嗯嗯。

hyf 00:03:13
我理解应该

wsh 00:03:14
是这样。

hyf 00:03:14
不是视觉那边要。按照这种格式给到我们。

sjk 00:03:18
唉它也是给到思华微服务侧，然后微服务去跟你对吧？这样的。

wsh 00:03:25
对。

hyf 00:03:25
对，但是。字段不是应该好。我这边确定，然后让他们给我们这个字段，我

wsh 00:03:31
这个不好说，这个可能是他们提就是调用方他们提供字段那个。

sjk 00:03:37
之前那个se罗燕给端侧。定的是这种形式，可以跟他们联调再看一下，因为可能这个就是大的主题吧，然后地点如果一起里面有的话要

hyf 00:03:52
差不多，ok ok.

sjk 00:03:53
下下面这个其实就是子议题，然后序号还有名称，类别这个之前没定，然后还有时间和时间范围这种类似这种形式。

hyf 00:04:02
那到时候再和他们对对齐就行。Ok ok行。

sjk 00:04:12
软件和产品都都在看。ok.

wsh 00:04:16
唉他们说那个唉CBA那边说不让咱用他们投了这个话，

sjk 00:04:21
那就我们自己搞一个呗，那不刚好吗？

wsh 00:04:24
好，那感觉这短时间内搞的搞得定吗？我觉得唉。你至少得搞两个桶，你测试得搞一个桶，你现网得搞一个桶。

sjk 00:04:36
那他他们刚用应该也不会说立刻吧。那我们慢慢改过来呗。如果搞这个桶需要走什么流程会很久吗？

wsh 00:04:51
这个那天落雁拉我，他们这个应该就这好像是跟您好像有点。事，他不是说需要大军哥那边点头。

sjk 00:05:01
唉对，那昨天说的那个hps那个呢？

wsh 00:05:05
唉那个就是大军哥那边要求咱们这边企业就是目前落雁那边在梳理这个整体链路上hps的这个这个架构嘛就是。就是拉了我这边拉了ASR.Asr应该之前接过aps,然后还有就是声源这边的就是应该要接，应该是整体电路都一起接，我理解。感觉是反正当时他就说估计得至少得5人月以上的活动量吧，咱们就只说会计这边就是

sjk 00:05:44
嗯嗯。哪怕新需求也还得。拆呀。

sjk 00:06:05
然后那这个转测时间可能才能安排一下你。你这次的那个是什么时候。然后其他的晚上回来嘛。没事，一会我去找一下他吧，之前先有个人，然后还是是那个录音机那个上次说那个成为人民众测的。重命名他们有没有？谢谢。20字命名，然后转写文本表达它是事实。双折叠的，然后热热点的问题失败那也有问题，就这样他们去看看。那是没有。

sjk 00:06:45
完全端侧。然后这个模型其实昨天也跟司法对了嘛，要不就是去通过MVP去调。11115上补的那个模型，11115现在宇翔那边在调调那个优化的那部分，然后也可以直接再次完成我们的模型。这就跟你现在开发一样的，可以去等等，到时候其实就是一直。

hyf 00:07:11
Ok唉。

wsh 00:07:12
这个

wsh 00:07:18
好像不能没事，我想要估计直接又那个

sjk 00:07:22
开源镜像
""".strip()


def main():
    if not TRANSCRIPT.strip():
        print("[提示] TRANSCRIPT 文本为空，请在脚本顶部填入待测试的会议转写内容。")
        return

    # 严格对齐工程 TaskRequest 契约规范，显式携带 memory_link 字段
    payload = {
        "task": "minutes",
        "texts": {
            "transcript": TRANSCRIPT,
            "keypoints": "",
            "notes": "",
            "vision_info": "",
        },
        "docs": [],
        "memory_link": MEMORY_LINK,  # 顶层传递记忆链接名称
        "extra": {
            "template": "general_minutes",  # 指定通用模板（留空则自动智能分类）
            "time": MEETING_TIME,           # 会议时间
        },
        "lang": "zh",
    }

    req_id = uuid.uuid4().hex
    headers = {
        "X-Request-Id": req_id,
        "X-User-Id": USER_ID,
    }

    session = requests.Session()
    # 本地服务禁用代理，避免系统代理劫持本地 127.0.0.1 导致连接超时
    if "127.0.0.1" in BASE_URL or "localhost" in BASE_URL:
        session.trust_env = False

    print("=" * 80)
    print(f"[发起请求] 接口地址 : {STREAM_URL}")
    print(f"[请求元数据] 用户 ID   : {USER_ID}")
    print(f"[请求元数据] 记忆链接 : {MEMORY_LINK} (触发跨场次长期记忆)")
    print(f"[请求元数据] 会议时间 : {MEETING_TIME}")
    print(f"[请求元数据] 请求 ID   : {req_id}")
    print("=" * 80)
    print("\n>>> 阶段一: 实时打字机流式直出 (纯净基础纪要实时推流，零 TTFT 损耗) >>>\n")

    try:
        resp = session.post(
            STREAM_URL,
            json=payload,
            headers=headers,
            stream=True,
            timeout=300,
        )
    except Exception as exc:
        print(f"\n[错误] 请求服务失败: {exc}")
        print("请确认后台服务已启动 (在 Minutes_Agent 根目录下执行: uvicorn main:app --host 127.0.0.1 --port 8000)")
        return

    if resp.status_code != 200:
        print(f"\n[错误] HTTP 请求失败 {resp.status_code}: {resp.text}")
        return

    final_payload_data = {}
    stream_chunks_count = 0
    start_stream_time = time.perf_counter()

    for line in resp.iter_lines():
        if not line:
            continue
        try:
            line_str = line.decode("utf-8").strip()
            if not line_str:
                continue
            event = json.loads(line_str)
        except Exception:
            continue

        evt_type = event.get("type")

        # 1. 实时 Chunk 流式呈现
        if evt_type == "chunk":
            chunk_text = event.get("text") or ""
            sys.stdout.write(chunk_text)
            sys.stdout.flush()
            stream_chunks_count += 1

        # 2. 推流完成事件：携带记忆增强后的最终 markdown 及产物落盘信息
        elif evt_type == "done":
            final_payload_data = event.get("data") or {}
            cost_time = event.get("monitor", {}).get("cost_time", "")
            print("\n")
            print("=" * 80)
            print(f"[流式阶段完成] 实时推流已结束 (接收 Chunk: {stream_chunks_count} 个, 耗时: {cost_time}s)")
            print("=" * 80)

        elif evt_type == "error":
            print(f"\n[错误事件] {event.get('message')}")
            break

    # 3. 最终重新展示附加记忆后的完整 Markdown
    final_full_markdown = (
        final_payload_data.get("content")
        or final_payload_data.get("text")
        or ""
    )

    print("\n" + "#" * 80)
    print("【阶段二：最终呈现 —— 附加跨场次记忆与溯源打标的完整会议纪要 (minutes_memory.md)】")
    print("#" * 80 + "\n")

    if final_full_markdown:
        print(final_full_markdown)
    else:
        print("[警告] 未能获取到最终纪要内容。")

    print("\n" + "=" * 80)
    print("【阶段三：磁盘双份存储落盘核验】")
    print("=" * 80)

    minutes_file_path = final_payload_data.get("minutes_file")
    memory_file_path = final_payload_data.get("memory_file")

    # 核验 1: 原始基础纪要 (minutes.md)
    if minutes_file_path:
        p_min = Path(minutes_file_path)
        if p_min.is_file():
            size = p_min.stat().st_size
            print(f"  [√] 原始基础纪要落盘成功: {p_min}")
            print(f"      - 文件名: {p_min.name} (大小: {size} 字节, 纯净无记忆标)")
        else:
            print(f"  [!] 原始基础纪要路径未找到: {minutes_file_path}")

    # 核验 2: 记忆增强纪要 (minutes_memory.md)
    if memory_file_path:
        p_mem = Path(memory_file_path)
        if p_mem.is_file():
            size = p_mem.stat().st_size
            print(f"  [√] 记忆增强纪要落盘成功: {p_mem}")
            print(f"      - 文件名: {p_mem.name} (大小: {size} 字节, 包含句末插标与文末历史卡片)")
        else:
            print(f"  [!] 记忆增强纪要路径未找到: {memory_file_path}")
    elif MEMORY_LINK:
        print("  [*] 未生成独立的 memory_file（请检查服务日志中记忆快轨执行状态）")

    print("=" * 80)
    print("[测试脚本运行完毕]\n")


if __name__ == "__main__":
    main()
