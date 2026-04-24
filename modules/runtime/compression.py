"""
modules/runtime/compression.py - 上下文压缩

- microcompact: 清除旧 tool_result，节省上下文空间
- auto_compact:  当 token 超阈值时，调用 LLM 生成摘要并替换历史
"""
import json
import time

from config.settings import TRANSCRIPT_DIR, MODEL
from core.llm import get_client


def estimate_tokens(messages: list) -> int:
    """粗略估算 token 数：字符数 / 4。"""
    return len(json.dumps(messages, default=str)) // 4


def microcompact(messages: list) -> None:
    """
    将较早的 tool_result 内容清空为 [cleared]，
    保留最近 3 条不动。
    """
    indices = []
    for msg in messages:
        if msg["role"] == "user" and isinstance(msg.get("content"), list):
            for part in msg["content"]:
                if isinstance(part, dict) and part.get("type") == "tool_result":
                    indices.append(part)
    if len(indices) <= 3:
        return
    for part in indices[:-3]:
        if isinstance(part.get("content"), str) and len(part["content"]) > 100:
            part["content"] = "[cleared]"


def auto_compact(messages: list) -> list:
    """
    将完整对话保存到 .transcripts/，
    然后用 LLM 生成摘要，返回仅含摘要的精简历史。
    """
    TRANSCRIPT_DIR.mkdir(exist_ok=True)
    path = TRANSCRIPT_DIR / f"transcript_{int(time.time())}.jsonl"
    with open(path, "w") as f:
        for msg in messages:
            f.write(json.dumps(msg, default=str) + "\n")

    conv_text = json.dumps(messages, default=str)[-80000:]
    client = get_client()
    resp = client.messages.create(
        model=MODEL,
        messages=[{"role": "user", "content": f"Summarize for continuity:\n{conv_text}"}],
        max_tokens=2000,
    )
    summary = resp.content[0].text
    return [
        {"role": "user", "content": f"[Compressed. Transcript: {path}]\n{summary}"},
    ]
