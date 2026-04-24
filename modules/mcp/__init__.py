"""modules/mcp - MCP 协议客户端 + 本地插件系统"""
from .client import MCPClient, MCPManager
from .plugin import PluginManager

__all__ = ["MCPClient", "MCPManager", "PluginManager"]
