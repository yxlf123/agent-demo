"""modules/io - 消息总线 + 后台任务"""
from .messaging import MessageBus
from .background import BackgroundManager

__all__ = ["MessageBus", "BackgroundManager"]
