"""
memory/manager.py - RAG 记忆系统

架构设计：
  ┌─────────────────────────────────────────────────────────┐
  │                     MemoryManager                       │
  │                                                         │
  │  短期记忆（ShortTermMemory）                              │
  │  ├── 纯内存，滑动窗口，保存最近 N 条对话摘要               │
  │  └── 用于快速注入当前会话的近期上下文                      │
  │                                                         │
  │  长期记忆（LongTermMemory）                               │
  │  ├── ChromaDB 向量数据库，持久化到 .memory/chroma/        │
  │  ├── sentence-transformers 生成 embedding               │
  │  ├── 支持语义相似度检索（余弦距离）                         │
  │  └── 元数据过滤：kind / tags / source                    │
  └─────────────────────────────────────────────────────────┘

记忆类型（kind）：
  fact        - 关于项目/用户/环境的事实
  summary     - 对话或任务的摘要（短期晋升长期）
  preference  - 用户偏好、习惯
  error       - 已知错误与解决方案
  session     - 短期对话缓冲（自动管理）

检索策略：
  1. 语义检索（ChromaDB cosine similarity）
  2. 元数据过滤（kind / tags）
  3. 混合排序：相关性 * 时间衰减

用法：
  mem = MemoryManager()
  mem.save("用户偏好 pytest 做单元测试", kind="preference", tags=["test"])
  results = mem.search("测试框架")          # 语义搜索，能匹配到上面
  snippet  = mem.context_snippet("pytest") # 格式化注入系统提示词
"""

from __future__ import annotations

import json
import math
import time
import uuid
from typing import Optional

import chromadb
from chromadb.config import Settings
from sentence_transformers import SentenceTransformer

from config.settings import MEMORY_DIR


# ── 常量 ──────────────────────────────────────────────────────────────────────
EMBEDDING_MODEL   = "all-MiniLM-L6-v2"   # 384 维，速度快，效果好，约 80 MB
COLLECTION_NAME   = "agent_memory"
SHORT_TERM_MAX    = 20                    # 短期记忆最大条数
TIME_DECAY_HALF   = 7 * 24 * 3600        # 时间衰减半衰期：7 天（秒）
VALID_KINDS       = {"fact", "summary", "preference", "error", "session"}


# ── 短期记忆 ──────────────────────────────────────────────────────────────────
class ShortTermMemory:
    """
    会话级滑动窗口缓冲区。
    存储最近 N 条摘要/事实，随会话销毁，不持久化。
    当条数超过上限时，自动将最旧的内容晋升到长期记忆。
    """

    def __init__(self, max_items: int = SHORT_TERM_MAX):
        self._max   = max_items
        self._items: list[dict] = []    # {"content", "kind", "tags", "timestamp"}

    def add(self, content: str, kind: str = "session", tags: list[str] = None) -> None:
        self._items.append({
            "content":   content,
            "kind":      kind,
            "tags":      tags or [],
            "timestamp": time.time(),
        })
        # 滑出旧条目（调用方负责晋升长期记忆）
        if len(self._items) > self._max:
            self._items.pop(0)

    def pop_oldest(self) -> dict | None:
        """取出最旧的一条（用于晋升长期记忆）。"""
        return self._items.pop(0) if self._items else None

    def is_full(self) -> bool:
        return len(self._items) >= self._max

    def recent(self, n: int = 5) -> list[dict]:
        return self._items[-n:]

    def clear(self) -> None:
        self._items.clear()

    def render(self) -> str:
        if not self._items:
            return "(short-term memory empty)"
        lines = ["[Short-term memory]"]
        for item in self._items[-10:]:
            t = time.strftime("%H:%M:%S", time.localtime(item["timestamp"]))
            lines.append(f"  [{t}] ({item['kind']}) {item['content'][:80]}")
        return "\n".join(lines)


# ── 长期记忆 ──────────────────────────────────────────────────────────────────
class LongTermMemory:
    """
    基于 ChromaDB 的持久化向量记忆库。
    使用 sentence-transformers 生成 embedding，支持语义相似度检索。
    """

    def __init__(self):
        chroma_dir = MEMORY_DIR / "chroma"
        chroma_dir.mkdir(parents=True, exist_ok=True)

        # ChromaDB 持久化客户端
        self._client = chromadb.PersistentClient(
            path=str(chroma_dir),
            settings=Settings(anonymized_telemetry=False),
        )
        self._col = self._client.get_or_create_collection(
            name=COLLECTION_NAME,
            metadata={"hnsw:space": "cosine"},  # 余弦相似度
        )

        # Embedding 模型（首次使用时下载，后续缓存）
        print("[memory] Loading embedding model...")
        self._encoder = SentenceTransformer(EMBEDDING_MODEL)
        print(f"[memory] Ready. Collection has {self._col.count()} memories.")

    # ── 写入 ──────────────────────────────────────────────────────────────────
    def save(
        self,
        content:   str,
        kind:      str = "fact",
        tags:      list[str] = None,
        source:    str = "agent",
        mem_id:    str = None,
    ) -> str:
        """
        保存一条长期记忆，返回 mem_id。
        若 mem_id 已存在则执行 upsert（更新）。
        """
        if kind not in VALID_KINDS:
            kind = "fact"
        mem_id = mem_id or str(uuid.uuid4())[:8]
        now    = time.time()

        embedding = self._encoder.encode(content).tolist()
        metadata  = {
            "kind":       kind,
            "tags":       json.dumps(tags or [], ensure_ascii=False),
            "source":     source,
            "timestamp":  now,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        self._col.upsert(
            ids        = [mem_id],
            embeddings = [embedding],
            documents  = [content],
            metadatas  = [metadata],
        )
        return mem_id

    def update(self, mem_id: str, content: str = None, tags: list[str] = None) -> str:
        """更新已有记忆的内容或标签。"""
        try:
            result = self._col.get(ids=[mem_id], include=["documents", "metadatas"])
        except Exception:
            return f"Error: Memory '{mem_id}' not found"
        if not result["ids"]:
            return f"Error: Memory '{mem_id}' not found"

        old_content = result["documents"][0]
        old_meta    = result["metadatas"][0]
        new_content = content if content is not None else old_content
        new_tags    = json.dumps(tags, ensure_ascii=False) if tags is not None else old_meta["tags"]

        new_embedding = self._encoder.encode(new_content).tolist()
        new_meta = dict(old_meta)
        new_meta["tags"]       = new_tags
        new_meta["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

        self._col.update(
            ids        = [mem_id],
            embeddings = [new_embedding],
            documents  = [new_content],
            metadatas  = [new_meta],
        )
        return f"Updated memory {mem_id}"

    def delete(self, mem_id: str) -> str:
        """删除一条记忆。"""
        try:
            self._col.delete(ids=[mem_id])
            return f"Deleted memory {mem_id}"
        except Exception as e:
            return f"Error: {e}"

    # ── 检索 ──────────────────────────────────────────────────────────────────
    def search(
        self,
        query:  str,
        kind:   Optional[str] = None,
        tags:   Optional[list[str]] = None,
        limit:  int = 10,
        min_relevance: float = 0.25,   # 余弦相似度阈值（0~1）
    ) -> list[dict]:
        """
        语义相似度检索，结合时间衰减排序。

        返回结果字段：
          id, content, kind, tags, source, timestamp, created_at,
          relevance（相似度 0~1），score（综合得分）
        """
        if self._col.count() == 0:
            return []

        query_embedding = self._encoder.encode(query).tolist()

        # 构造元数据过滤条件
        where: dict | None = None
        if kind and tags:
            where = {"$and": [
                {"kind": {"$eq": kind}},
                # 标签用 JSON 字符串存储，用 $contains 模糊匹配
                {"tags": {"$contains": tags[0]}},
            ]}
        elif kind:
            where = {"kind": {"$eq": kind}}
        elif tags:
            where = {"tags": {"$contains": tags[0]}}

        n_results = min(limit * 3, max(self._col.count(), 1))
        try:
            result = self._col.query(
                query_embeddings = [query_embedding],
                n_results        = n_results,
                where            = where,
                include          = ["documents", "metadatas", "distances"],
            )
        except Exception:
            return []

        items = []
        now   = time.time()
        for i, mem_id in enumerate(result["ids"][0]):
            distance   = result["distances"][0][i]       # 余弦距离 0~2
            relevance  = max(0.0, 1.0 - distance / 2)   # 转换为 0~1
            if relevance < min_relevance:
                continue

            meta     = result["metadatas"][0][i]
            content  = result["documents"][0][i]
            ts       = meta.get("timestamp", now)

            # 时间衰减因子：recent=1.0，超过半衰期后衰减到 0.5
            age_seconds  = max(0, now - ts)
            decay_factor = math.exp(-0.693 * age_seconds / TIME_DECAY_HALF)

            # 综合得分：相关性权重 0.7，时效权重 0.3
            score = relevance * 0.7 + decay_factor * 0.3

            items.append({
                "id":         mem_id,
                "content":    content,
                "kind":       meta.get("kind", "fact"),
                "tags":       json.loads(meta.get("tags", "[]")),
                "source":     meta.get("source", "agent"),
                "timestamp":  ts,
                "created_at": meta.get("created_at", ""),
                "relevance":  round(relevance, 3),
                "score":      round(score, 3),
            })

        # 按综合得分降序，取 top-k
        items.sort(key=lambda x: x["score"], reverse=True)
        return items[:limit]

    def list_all(self, kind: Optional[str] = None, limit: int = 20) -> list[dict]:
        """按时间倒序列出所有记忆（管理视图）。"""
        total = self._col.count()
        if total == 0:
            return []
        where = {"kind": {"$eq": kind}} if kind else None
        try:
            result = self._col.get(
                where   = where,
                limit   = min(limit, total),
                include = ["documents", "metadatas"],
            )
        except Exception:
            return []
        items = []
        for i, mem_id in enumerate(result["ids"]):
            meta = result["metadatas"][i]
            items.append({
                "id":         mem_id,
                "content":    result["documents"][i],
                "kind":       meta.get("kind", "fact"),
                "tags":       json.loads(meta.get("tags", "[]")),
                "source":     meta.get("source", ""),
                "timestamp":  meta.get("timestamp", 0),
                "created_at": meta.get("created_at", ""),
            })
        items.sort(key=lambda x: x["timestamp"], reverse=True)
        return items[:limit]

    def count(self) -> int:
        return self._col.count()


# ── 统一记忆管理器 ────────────────────────────────────────────────────────────
class MemoryManager:
    """
    统一管理短期记忆和长期记忆的门面类。

    短期 → 长期晋升策略：
      - 短期缓冲区满（20 条）时，自动将最旧的一条晋升到长期记忆
      - 手动调用 promote_session() 可将所有短期记忆批量晋升

    外部接口（供 core/tools.py 使用）：
      save(content, kind, tags)         → 直接写入长期记忆
      add_session(content)              → 写入短期记忆（自动晋升）
      search(query, kind, limit)        → 语义检索长期记忆
      context_snippet(query, limit)     → 格式化注入 system prompt
      update(mem_id, content, tags)     → 更新长期记忆
      delete(mem_id)                    → 删除长期记忆
    """

    def __init__(self):
        MEMORY_DIR.mkdir(parents=True, exist_ok=True)
        self.short = ShortTermMemory()
        self.long  = LongTermMemory()

    # ── 写入接口 ──────────────────────────────────────────────────────────────
    def save(
        self,
        content: str,
        kind:    str = "fact",
        tags:    list[str] = None,
        source:  str = "agent",
    ) -> str:
        """直接写入长期记忆，返回 mem_id。"""
        mem_id = self.long.save(content, kind=kind, tags=tags, source=source)
        return f"Saved memory [{mem_id}] ({kind})"

    def add_session(self, content: str, tags: list[str] = None) -> None:
        """
        写入短期记忆。
        若缓冲区已满则将最旧条目晋升到长期记忆。
        """
        if self.short.is_full():
            oldest = self.short.pop_oldest()
            if oldest:
                self.long.save(
                    oldest["content"],
                    kind   = oldest.get("kind", "summary"),
                    tags   = oldest.get("tags", []),
                    source = "promoted_from_short_term",
                )
        self.short.add(content, kind="session", tags=tags or [])

    def promote_session(self) -> int:
        """
        将所有短期记忆晋升到长期记忆（会话结束时调用）。
        返回晋升条数。
        """
        count = 0
        while True:
            item = self.short.pop_oldest()
            if item is None:
                break
            self.long.save(
                item["content"],
                kind   = "summary",
                tags   = item.get("tags", []),
                source = "promoted_from_short_term",
            )
            count += 1
        return count

    def update(self, mem_id: str, content: str = None, tags: list[str] = None) -> str:
        return self.long.update(mem_id, content=content, tags=tags)

    def delete(self, mem_id: str) -> str:
        return self.long.delete(mem_id)

    # ── 检索接口 ──────────────────────────────────────────────────────────────
    def search(
        self,
        query:         str,
        kind:          Optional[str] = None,
        limit:         int = 10,
        min_relevance: float = 0.25,
    ) -> list[dict]:
        """语义检索长期记忆。"""
        return self.long.search(query, kind=kind, limit=limit,
                                min_relevance=min_relevance)

    def list_all(self, kind: Optional[str] = None, limit: int = 20) -> list[dict]:
        return self.long.list_all(kind=kind, limit=limit)

    # ── 上下文注入 ────────────────────────────────────────────────────────────
    def context_snippet(self, query: str = "", limit: int = 5) -> str:
        """
        为系统提示词生成记忆注入片段。

        同时包含：
          1. 长期记忆：语义检索最相关的 limit 条
          2. 短期记忆：最近 3 条（补充即时上下文）
        """
        lines = []

        # 长期记忆
        if query:
            long_mems = self.search(query, limit=limit)
        else:
            long_mems = self.list_all(limit=limit)

        if long_mems:
            lines.append("<long_term_memory>")
            for r in long_mems:
                tag_str = f" [tags: {', '.join(r['tags'])}]" if r.get("tags") else ""
                rel_str = f" (relevance: {r['relevance']})" if query else ""
                lines.append(
                    f"  [{r['kind']}]{tag_str} {r['content']}"
                    f"  — {r['created_at']}{rel_str}"
                )
            lines.append("</long_term_memory>")

        # 短期记忆
        recent = self.short.recent(3)
        if recent:
            lines.append("<short_term_memory>")
            for item in recent:
                t = time.strftime("%H:%M", time.localtime(item["timestamp"]))
                lines.append(f"  [{t}] {item['content'][:120]}")
            lines.append("</short_term_memory>")

        return "\n".join(lines)

    # ── 显示 ──────────────────────────────────────────────────────────────────
    def render(self) -> str:
        """供 REPL /memory 命令使用。"""
        lines = []
        long_mems = self.list_all(limit=20)
        if long_mems:
            lines.append(f"=== Long-term memory ({self.long.count()} total) ===")
            for r in long_mems:
                tag_str = f" [{', '.join(r['tags'])}]" if r.get("tags") else ""
                lines.append(
                    f"  [{r['id']}] ({r['kind']}{tag_str}) {r['content'][:80]}"
                    f"  — {r['created_at']}"
                )
        else:
            lines.append("=== Long-term memory: empty ===")

        short_render = self.short.render()
        lines.append(short_render)
        return "\n".join(lines)
