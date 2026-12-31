"""MemoryContext — automatic context builder for per-turn memory injection.

Called before each conversation turn to retrieve relevant memories
and format them as a Markdown block for system prompt injection.

Layers:
    PERSIST — status='pinned' memories, bounded size
    HOT — dynamic retrieval from ContextRetriever
    Initial awareness — git log + project tree on first turn
"""

import logging
import re
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple

from sisyphus.memory.store import Memory, MemoryStore
from sisyphus.memory.refined import RefinedStore

logger = logging.getLogger(__name__)

CONTEXT_HEADER = "<sisyphus_context>\n"
CONTEXT_FOOTER = "</sisyphus_context>"
ENTRY_TEMPLATE = "- [{type}] {title} ({memory_id}) | importance={importance}\n  {content}\n"


def _split_segments(content: str, max_segment: int = 400) -> List[str]:
    """Split memory content into line/sentence segments for passage selection."""
    segments: List[str] = []
    for line in content.splitlines():
        line = line.strip()
        if not line:
            continue
        if len(line) <= max_segment:
            segments.append(line)
            continue
        parts = re.split(r"(?<=[.!?。！？])\s*", line)
        buf = ""
        for part in parts:
            part = part.strip()
            if not part:
                continue
            if buf and len(buf) + len(part) + 1 > max_segment:
                segments.append(buf)
                buf = part
            else:
                buf = (buf + " " + part).strip() if buf else part
        if buf:
            segments.append(buf)
    return segments


def _select_passage(content: str, query: str, limit: int, max_segment: int = 400,
                    max_windows: int = 2) -> str:
    """Return the query-relevant window(s) of a long memory.

    Long session-like memories may hold the answer far past the head; truncating
    from the start drops it (LongMemEval e2e: 34/41 wrong answers were "not
    mentioned" because of this). Pick up to ``max_windows`` disjoint windows
    seeded by the best keyword-overlap segments and expand neighbours within
    the character budget. Falls back to _elide_middle when there is no overlap.
    """
    if not content:
        return ""
    if len(content) <= limit:
        return content
    if not query or not query.strip():
        return _elide_middle(content, limit)
    from sisyphus.memory.tokenize import keywords

    q_tokens = keywords(query)
    if not q_tokens:
        return _elide_middle(content, limit)
    segments = _split_segments(content, max_segment)
    if not segments:
        return _elide_middle(content, limit)
    scores = [len(q_tokens & keywords(seg)) for seg in segments]
    if max(scores) <= 0:
        return _elide_middle(content, limit)

    separator = "\n…\n"
    windows: List[tuple] = []  # (start, end, text)
    used = 0
    # Fair budget per window so the first window cannot starve the second.
    per_window = max(200, limit // max(1, max_windows))
    for seed in sorted(range(len(scores)), key=lambda index: (-scores[index], index)):
        if scores[seed] <= 0 or len(windows) >= max_windows:
            break
        if any(start <= seed <= end for start, end, _ in windows):
            continue
        extra = len(separator) if windows else 0
        remaining = min(per_window, limit - used - extra)
        if remaining <= 0:
            break
        window = segments[seed]
        if len(window) > remaining:
            continue
        left, right = seed - 1, seed + 1
        while True:
            expanded = False
            if left >= 0 and not any(start <= left <= end for start, end, _ in windows):
                candidate = segments[left] + "\n" + window
                if len(candidate) <= remaining:
                    window = candidate
                    left -= 1
                    expanded = True
            if right < len(segments):
                candidate = window + "\n" + segments[right]
                if len(candidate) <= remaining:
                    window = candidate
                    right += 1
                    expanded = True
            if not expanded:
                break
        windows.append((left + 1, right - 1, window))
        used += len(window) + extra

    if not windows:
        return _elide_middle(content, limit)
    windows.sort(key=lambda item: item[0])
    return separator.join(text for _, _, text in windows)


def _elide_middle(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = int(limit * 0.68)
    tail = limit - head - 60
    omitted = len(text) - head - tail
    return (
        text[:head]
        + f"\n  …[省略中间 {omitted} 字，完整内容用 get_memory(id) 或 CLI show]…\n  "
        + text[-tail:]
    )


def _format_entry(memory: Memory, score: float, query: str = "") -> str:
    title = (memory.title or "")[:120]
    raw_content = (memory.content or "").strip()
    content = _select_passage(raw_content, query, 1200)
    return ENTRY_TEMPLATE.format(
        type=memory.types[0] if memory.types else "",
        title=title,
        memory_id=memory.id,
        importance=memory.importance,
        content=content,
    )


def _format_entries(memories: List[Tuple[Memory, float]], max_chars: int, query: str = "") -> str:
    lines: List[str] = []
    char_count = 0
    for mem, score in memories:
        entry = _format_entry(mem, score, query=query)
        if char_count + len(entry) > max_chars:
            break
        lines.append(entry)
        char_count += len(entry)
    return "".join(lines)


def _format_context(memories: List[Tuple[Memory, float]], max_chars: int, query: str = "") -> str:
    budget = max(0, max_chars - len(CONTEXT_HEADER) - len(CONTEXT_FOOTER))
    return CONTEXT_HEADER + _format_entries(memories, budget, query=query) + CONTEXT_FOOTER


class MemoryContext:
    """Per-turn memory context builder.

    Usage (called before each agent turn)::

        ctx = MemoryContext(retriever, store, refresh_interval=5)
        context_block = ctx.build("current query", turn_count=12)
        # inject context_block into system prompt
    """

    def __init__(self, retriever, store: MemoryStore, refresh_interval: int = 5):
        self.retriever = retriever
        self.store = store
        self.refresh_interval = refresh_interval
        self._last_full_turn = 0
        self._cached = ""

    def _full_retrieve(self, query: str, top_k: int):
        try:
            return self.retriever.retrieve(query=query, top_k=top_k, require_match=True)
        except TypeError:
            return self.retriever.retrieve(query=query, top_k=top_k)

    def build(
        self,
        query: str = "",
        turn_count: int = 0,
        max_chars: int = 4000,
    ) -> str:
        """Build context block for this turn.

        Full refresh (3-layer) triggers when:
          - turn_count is 0 (first turn)
          - store has new writes since last refresh (dirty)
          - refresh_interval turns have passed since last full refresh
        In-between turns do a lightweight refined-only retrieval.
        """
        store_dirty = self.store.is_dirty
        needs_full = (
            turn_count == 0
            or store_dirty
            or turn_count - self._last_full_turn >= self.refresh_interval
        )
        if needs_full:
            memories = self._full_retrieve(query, 10)
            self._last_full_turn = turn_count
            self.store.clear_dirty()
        else:
            memories = self.retriever.retrieve_refined_only(query=query, top_k=5)
            if not memories:
                memories = self._full_retrieve(query, 10)

        self._cached = _format_context(memories, max_chars, query=query)
        return self._cached


class AgentMemory:
    """Auto-inject integration entry point.

    Wraps MemoryStore + ContextRetriever + MemoryContext into one
    ``before_turn(query)`` call that returns a context block ready
    for system prompt injection each turn.

    Usage::

        memory = AgentMemory(base_path=Path.home() / ".omo" / "memory")
        context = memory.before_turn("current user query")
        # → inject context into system prompt
        # → agent responds
        memory.after_turn(...)  # optionally record new memories
    """

    def __init__(
        self,
        store: MemoryStore,
        refined: Optional[RefinedStore] = None,
        subagent=None,
        refresh_interval: int = 5,
        reranker: Optional[object] = None,
        cwd: Optional[Path] = None,
    ):
        from sisyphus.memory.retrieval import ContextRetriever

        self.store = store
        self.subagent = subagent
        self.refined = refined or RefinedStore(base_path=store.base_path)
        cache_path = str(store.base_path / "cache" / "embeddings.db")
        self.retriever = ContextRetriever(self.store, self.refined, subagent,
                                          reranker=reranker, cache_path=cache_path)
        self.context = MemoryContext(self.retriever, self.store, refresh_interval)
        self._turn = 0
        self._persist_cache: Optional[str] = None
        self._cwd = Path(cwd) if cwd is not None else Path.cwd()
        self._last_pipeline_turn = 0
        self._pipeline_cooldown = 3
        self._consecutive_misses = 0
        self._backoff_until = 0
        self._last_message = ""

    def _load_persist(self, max_chars: int = 900) -> str:
        """Return pinned memories (status == 'pinned') only, bounded in size."""
        if self._persist_cache is not None and len(self._persist_cache) <= max_chars:
            return self._persist_cache

        pinned = [m for m in self.store.list() if m.status == "pinned"][:5]
        if not pinned:
            self._persist_cache = ""
            return ""

        body = _format_entries([(m, float(m.importance)) for m in pinned], max_chars)
        self._persist_cache = body
        return body

    def _sniff_project(self) -> str:
        if not (self._cwd / ".git").exists():
            return ""
        lines = []
        try:
            result = subprocess.run(
                ["git", "log", "-5", "--oneline"],
                cwd=self._cwd, capture_output=True, text=True, timeout=2,
            )
            if result.returncode == 0 and result.stdout.strip():
                lines.append(f"Recent commits ({self._cwd.name}):\n")
                for commit in result.stdout.strip().split("\n")[:5]:
                    lines.append(f"  {commit}\n")
        except Exception:
            pass
        return "".join(lines)

    def before_turn(
        self,
        query: str = "",
        max_chars: int = 4000,
        turn: Optional[int] = None,
        last_message: Optional[str] = None,
        tools_hint: bool = True,
        include_project: bool = False,
        consecutive_misses: Optional[int] = None,
        backoff_until: Optional[int] = None,
    ) -> str:
        """Return a single <sisyphus_context> block (or '' when nothing relevant to inject).

        ``turn``, ``last_message``, ``consecutive_misses`` and ``backoff_until`` allow
        stateless callers (plugin hook subprocess) to persist state externally.
        """
        if turn is not None and turn > 0:
            self._turn = turn
        else:
            self._turn += 1
        if consecutive_misses is not None:
            self._consecutive_misses = consecutive_misses
        if backoff_until is not None:
            self._backoff_until = backoff_until

        from sisyphus.memory.trigger import should_retrieve_memory

        prev_msg = self._last_message if last_message is None else last_message
        store_dirty = self.store.is_dirty
        force_first = self._turn == 1

        in_backoff = self._backoff_until > 0 and self._turn < self._backoff_until
        if in_backoff and not store_dirty and not force_first:
            self._last_message = query
            return ""

        trigger = should_retrieve_memory(query, self._turn, self._consecutive_misses,
                                         last_message=prev_msg)
        self._last_message = query

        if not trigger.should_trigger and not force_first and not store_dirty:
            self._consecutive_misses += 1
            if self._consecutive_misses >= 4:
                skip = 2 ** min(self._consecutive_misses - 3, 5)
                self._backoff_until = self._turn + skip
            return ""

        self._consecutive_misses = 0
        self._backoff_until = 0

        inner_budget = max(0, max_chars - len(CONTEXT_HEADER) - len(CONTEXT_FOOTER))
        parts: List[str] = []

        if include_project and self._turn == 1:
            project = self._sniff_project()
            if project:
                parts.append(project)

        persist = self._load_persist(max_chars=min(900, inner_budget // 4)) if inner_budget > 600 else ""
        if persist:
            parts.append("Pinned:\n" + persist)

        fixed_len = sum(len(p) for p in parts)
        memories = self._full_retrieve_for_turn(query)
        entries = _format_entries(memories, max(0, inner_budget - fixed_len - 500), query=query)
        if entries:
            parts.append(entries)

        if tools_hint and (entries or self._turn == 1) and sum(len(p) for p in parts) + 430 <= inner_budget:
            parts.append(
                "Memory tools: sisyphus MCP search_memory / get_memory / write_memory (name prefix per client), "
                "or CLI: python3 /Users/landon/PycharmProjects/workspace/.omo/scripts/memory.py search \"<q>\" | show <id> | record <type> \"<title>\" -c \"<content>\"\n"
                "Write only verified long-lived lessons or explicit user requests — no guesses, PIDs, or temporary progress.\n"
                "If retrieved memories do not answer the question, say it is not recorded; do not guess from related memories.\n"
            )

        body = "".join(parts)
        if not body.strip() or len(CONTEXT_HEADER + body + CONTEXT_FOOTER) > max_chars:
            if body.strip() and max_chars > len(CONTEXT_HEADER) + len(CONTEXT_FOOTER):
                body = body[:max_chars - len(CONTEXT_HEADER) - len(CONTEXT_FOOTER)]
            else:
                return ""
        self.store.clear_dirty()
        return CONTEXT_HEADER + body + CONTEXT_FOOTER

    def _full_retrieve_for_turn(self, query: str) -> List[Tuple[Memory, float]]:
        try:
            return self.retriever.retrieve(query=query, top_k=5, require_match=True)
        except TypeError:
            return self.retriever.retrieve(query=query, top_k=5)

    def after_turn(self, turn: str = ""):
        """Call after each agent response. Auto-triggers pipeline and extraction if conditions met."""
        if turn.strip() and self.subagent:
            try:
                result = self.subagent.extract_turn(turn)
                if result.get("status") == "ok":
                    for mem_data in result.get("memories", []):
                        self.store.create_if_new(
                            title=mem_data["title"],
                            type=mem_data.get("type", "lesson"),
                            content=mem_data.get("content", ""),
                            tags=mem_data.get("tags", []),
                        )
            except Exception as exc:
                logger.warning("Extraction failed: %s", exc)

        if self._turn - self._last_pipeline_turn < self._pipeline_cooldown:
            return
        from sisyphus.memory.pipeline import Pipeline
        pipeline = Pipeline(base_path=self.store.base_path.parent, subagent=self.subagent)
        if pipeline._should_dream() or pipeline._should_compress():
            try:
                pipeline.run()
                self._last_pipeline_turn = self._turn
                logger.info("Pipeline auto-triggered at turn %d", self._turn)
            except Exception as exc:
                logger.warning("Pipeline auto-trigger failed: %s", exc)

    def record(
        self,
        title: str,
        type: str = "note",
        content: str = "",
        tags: Optional[List[str]] = None,
        importance: int = 5,
    ) -> Memory:
        """Record a new memory and auto-refresh context next turn."""
        return self.store.create_if_new(
            title=title, type=type, content=content,
            tags=tags, importance=importance,
        )
