"""
modules/mcp/client.py - MCP 协议客户端

通过 stdio 子进程连接 MCP Server，JSON-RPC 2.0 协议握手，
自动发现并将 MCP 工具注册为 Agent 工具。

MCP Server 配置示例（config/mcp_servers.json）：
  [
    {"name": "filesystem", "command": ["npx", "-y", "@modelcontextprotocol/server-filesystem", "."]},
    {"name": "git",        "command": ["uvx", "mcp-server-git"]}
  ]
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from typing import Callable

from config.settings import WORKDIR


class MCPClient:
    """
    连接单个 MCP Server（stdio 模式）。
    通过 JSON-RPC 2.0 与 server 通信，自动发现工具并提供调用接口。
    """

    def __init__(self, name: str, command: list[str]):
        self.name    = name
        self.command = command
        self._proc:   subprocess.Popen | None = None
        self._lock    = threading.Lock()
        self._req_id  = 0
        self._tools:  list[dict] = []
        self._started = False

    def start(self) -> bool:
        try:
            self._proc = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=str(WORKDIR),
            )
            # 初始化握手
            self._send({"jsonrpc": "2.0", "id": 0, "method": "initialize",
                        "params": {"protocolVersion": "2024-11-05",
                                   "clientInfo": {"name": "agent-demo", "version": "1.0"},
                                   "capabilities": {}}})
            resp = self._recv()
            if not resp or "error" in resp:
                return False
            # 发送 initialized 通知
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            # 获取工具列表
            self._send({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            resp = self._recv()
            if resp and "result" in resp:
                raw_tools = resp["result"].get("tools", [])
                self._tools = self._normalize_tools(raw_tools)
            self._started = True
            print(f"[mcp] Connected to '{self.name}', tools: {[t['name'] for t in self._tools]}")
            return True
        except Exception as e:
            print(f"[mcp] Failed to start '{self.name}': {e}")
            return False

    def stop(self):
        if self._proc:
            try:
                self._proc.terminate()
            except Exception:
                pass
            self._proc = None
        self._started = False

    def call_tool(self, tool_name: str, arguments: dict) -> str:
        if not self._started or not self._proc:
            return f"Error: MCP server '{self.name}' not running"
        with self._lock:
            self._req_id += 1
            self._send({
                "jsonrpc": "2.0",
                "id":      self._req_id,
                "method":  "tools/call",
                "params":  {"name": tool_name, "arguments": arguments},
            })
            resp = self._recv(timeout=30)
        if not resp:
            return "Error: No response from MCP server"
        if "error" in resp:
            return f"Error: {resp['error']}"
        result  = resp.get("result", {})
        content = result.get("content", [])
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    parts.append(item.get("text", ""))
            return "\n".join(parts) or str(result)
        return str(result)

    def get_tools(self) -> list[dict]:
        return self._tools

    # ── 内部通信 ──────────────────────────────────────────────────────────
    def _send(self, obj: dict):
        line = json.dumps(obj) + "\n"
        self._proc.stdin.write(line)
        self._proc.stdin.flush()

    def _recv(self, timeout: float = 10.0) -> dict | None:
        """读取下一行 JSON 响应，超时返回 None。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            line = self._proc.stdout.readline()
            if not line:
                time.sleep(0.05)
                continue
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
                # 跳过通知（无 id 字段）
                if "id" not in obj:
                    continue
                return obj
            except json.JSONDecodeError:
                continue
        return None

    @staticmethod
    def _normalize_tools(raw_tools: list) -> list[dict]:
        """将 MCP tool schema 转换为 Anthropic tool schema 格式。"""
        normalized = []
        for t in raw_tools:
            schema = t.get("inputSchema") or {"type": "object", "properties": {}}
            normalized.append({
                "name":         t["name"],
                "description":  t.get("description", ""),
                "input_schema": schema,
            })
        return normalized


class MCPManager:
    """
    从 config/mcp_servers.json 加载所有 MCP Server 配置并管理其生命周期。
    提供统一的工具注册接口，将所有 MCP 工具注入到 agent 的工具集中。
    """

    CONFIG_PATH = WORKDIR / "config" / "mcp_servers.json"

    def __init__(self):
        self._clients: dict[str, MCPClient] = {}

    def load_and_start(self) -> str:
        """读取配置文件并启动所有 MCP Server。"""
        if not self.CONFIG_PATH.exists():
            return "No config/mcp_servers.json found. Skipping MCP."
        try:
            servers = json.loads(self.CONFIG_PATH.read_text())
        except Exception as e:
            return f"Error reading mcp_servers.json: {e}"
        results = []
        for srv in servers:
            name    = srv["name"]
            command = srv["command"]
            client  = MCPClient(name, command)
            if client.start():
                self._clients[name] = client
                results.append(f"  ✓ {name}")
            else:
                results.append(f"  ✗ {name} (failed)")
        if not results:
            return "No MCP servers configured."
        return "MCP servers:\n" + "\n".join(results)

    def stop_all(self):
        for client in self._clients.values():
            client.stop()
        self._clients.clear()

    def get_tool_handlers(self) -> dict[str, Callable]:
        handlers = {}
        for client in self._clients.values():
            for tool in client.get_tools():
                tool_name = tool["name"]
                def make_handler(c: MCPClient, tn: str):
                    return lambda **kw: c.call_tool(tn, kw)
                handlers[tool_name] = make_handler(client, tool_name)
        return handlers

    def get_tool_schemas(self) -> list[dict]:
        schemas = []
        for client in self._clients.values():
            schemas.extend(client.get_tools())
        return schemas

    def list_servers(self) -> str:
        if not self._clients:
            return "No MCP servers connected."
        lines = []
        for name, client in self._clients.items():
            tools = [t["name"] for t in client.get_tools()]
            lines.append(f"  [{name}] tools: {', '.join(tools) or '(none)'}")
        return "\n".join(lines)
