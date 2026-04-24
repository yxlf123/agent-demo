"""
core/llm.py - Anthropic client 单例封装
全项目统一使用此 client，避免重复初始化。
"""
from anthropic import Anthropic
from config.settings import ANTHROPIC_BASE_URL

_client: Anthropic | None = None


def get_client() -> Anthropic:
    global _client
    if _client is None:
        _client = Anthropic(base_url=ANTHROPIC_BASE_URL)
    return _client
