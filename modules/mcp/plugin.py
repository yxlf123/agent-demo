"""
modules/mcp/plugin.py - 本地插件系统

扫描 plugins/ 目录，每个子目录为一个插件。
插件通过 plugin.json 声明元数据，通过 plugin.py 实现工具函数。

目录结构示例：
  plugins/
    my_plugin/
      plugin.json   ← {"name":"my_plugin","tools":["do_thing"]}
      plugin.py     ← def do_thing(**kwargs): ...
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Callable

from config.settings import PLUGINS_DIR


class PluginManager:
    """扫描并加载 plugins/ 目录下的所有插件。"""

    def __init__(self):
        PLUGINS_DIR.mkdir(parents=True, exist_ok=True)
        self._tools: dict[str, Callable]  = {}   # tool_name → handler
        self._schemas: list[dict]         = []   # Anthropic tool schema
        self._plugins: dict[str, dict]    = {}   # plugin_name → meta
        self._load_all()

    def _load_all(self):
        for plugin_dir in sorted(PLUGINS_DIR.iterdir()):
            if not plugin_dir.is_dir():
                continue
            meta_file = plugin_dir / "plugin.json"
            code_file = plugin_dir / "plugin.py"
            if not meta_file.exists() or not code_file.exists():
                continue
            try:
                meta = json.loads(meta_file.read_text())
                self._load_plugin(plugin_dir.name, meta, code_file)
            except Exception as e:
                print(f"[plugins] Failed to load '{plugin_dir.name}': {e}")

    def _load_plugin(self, name: str, meta: dict, code_file: Path):
        spec   = importlib.util.spec_from_file_location(f"plugin_{name}", code_file)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        self._plugins[name] = meta
        for tool_name in meta.get("tools", []):
            fn = getattr(module, tool_name, None)
            if fn is None:
                print(f"[plugins] '{name}': function '{tool_name}' not found")
                continue
            self._tools[tool_name] = fn
            schema = meta.get("schemas", {}).get(tool_name, {
                "name":         tool_name,
                "description":  meta.get("description", f"Plugin tool: {tool_name}"),
                "input_schema": {"type": "object", "properties": {}, "required": []},
            })
            self._schemas.append(schema)
            print(f"[plugins] Registered tool '{tool_name}' from plugin '{name}'")

    def get_tool_handlers(self) -> dict[str, Callable]:
        return dict(self._tools)

    def get_tool_schemas(self) -> list[dict]:
        return list(self._schemas)

    def list_plugins(self) -> str:
        if not self._plugins:
            return "No plugins loaded."
        lines = []
        for name, meta in self._plugins.items():
            tools = ", ".join(meta.get("tools", []))
            lines.append(f"  [{name}] tools: {tools}")
        return "\n".join(lines)
