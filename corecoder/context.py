"""Multi-layer context compression.

Claude Code uses a 4-layer strategy:
  1. HISTORY_SNIP   - trim old tool outputs to a one-line summary
  2. Microcompact   - LLM-powered summary of old turns (cached)
  3. CONTEXT_COLLAPSE - aggressive compression when nearing hard limit
  4. Autocompact    - periodic background compaction

CoreCoder implements the same idea in 3 layers:
  Layer 1 (tool_snip)   - replace verbose tool results with truncated versions
  Layer 2 (summarize)   - LLM-powered summary of old conversation
  Layer 3 (hard_collapse) - last resort: drop everything except summary + recent
"""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .llm import LLM

_CJK_RE = re.compile(r"[一-鿿㐀-䶿豈-﫿　-〿＀-･]")
_SYMBOL_RE = re.compile(r"[^\w\s]")
_SUMMARY_SECTIONS = ("[已完成]", "[已排除的错误路径]", "[当前阻塞点]", "[下一步动作]")
_OBSERVATION_TOOLS = { "read_file","code_search", "grep", "glob","fetch_url"}#白名单


def _approx_tokens(text: str) -> int:
    """Rough token count: CJK ~1.5 chars/token, symbol-dense code ~2.8,
    other prose ~3.4. Flat 3-chars counting reads a Chinese-heavy session at
    half its real size, so compression would trigger too late; round up."""
    cjk = len(_CJK_RE.findall(text))
    rest = len(text) - cjk
    dense = rest > 0 and len(_SYMBOL_RE.findall(text)) / len(text) > 0.25
    return math.ceil(cjk / 1.5) + int(rest / (2.8 if dense else 3.4))


def estimate_tokens(messages: list[dict]) -> int:
    total = 0
    for m in messages:
        if m.get("content"):
            total += _approx_tokens(m["content"])
        if m.get("tool_calls"):
            total += _approx_tokens(str(m["tool_calls"]))
    return total


class ContextManager:
    def __init__(self, max_tokens: int = 128_000):
        self.max_tokens = max_tokens
        # layer thresholds (fraction of max_tokens)
        self._snip_at = int(max_tokens * 0.50)    # 50% -> snip tool outputs
        self._summarize_at = int(max_tokens * 0.70)  # 70% -> LLM summarize
        self._collapse_at = int(max_tokens * 0.90)   # 90% -> hard collapse

    @staticmethod
    def observation(tool, args, output, round_number):
        if tool not in _OBSERVATION_TOOLS:
            return {}
        if tool == "read_file":
            path = args.get("file_path", "?")
            lines = [int(match[1]) for line in output.splitlines() if (match := re.match(r"^(\d+)\t", line))]
            span = f" L{lines[0]}-L{lines[-1]}" if lines else ""
            subject = f"{path}{span} 的读取结果，如需细节请重新读取"
        else:
            query = args.get("query") or args.get("pattern") or args.get("url") or ""
            subject = f"{tool} {str(query)[:120]} 的检索结果，如需细节请重新检索"
        return {"observation": subject, "round": round_number}

    @staticmethod
    def offload(messages, round_number):
        changed = False
        for message in messages:
            # 保留最近 3 轮的工具结果；从第 4 轮开始卸载较早的大段观察输出。
            if (message.get("observation") and not message.get("pinned")
                    and round_number - message["round"] >= 4 and len(message["content"]) > 1000):
                message["content"] = f"[已卸载: {message['observation']}]"
                changed = True
        return changed

    def maybe_compress(self, messages: list[dict], llm: LLM | None = None) -> bool:
        """Apply compression layers as needed. Returns True if any compression happened."""
        current = estimate_tokens(messages)
        compressed = False

        # Layer 1: snip verbose tool outputs
        if current > self._snip_at and self._snip_tool_outputs(messages):
            compressed = True
            current = estimate_tokens(messages)

        # Layer 2: LLM-powered summarization of old turns
        if current > self._summarize_at and len(messages) > 10 and self._summarize_old(messages, llm, keep_recent=8):
            compressed = True
            current = estimate_tokens(messages)

        # Layer 3: hard collapse - last resort
        if current > self._collapse_at and len(messages) > 4:
            compressed = self._hard_collapse(messages, llm) or compressed

        return compressed

    @staticmethod
    def _snip_tool_outputs(messages: list[dict]) -> bool:
        """Layer 1: Truncate tool results over 1500 chars to their first/last lines.

        This mirrors Claude Code's HISTORY_SNIP which replaces old tool outputs
        with a one-line summary to reclaim context space.
        """
        changed = False
        for m in messages:
            if m.get("role") != "tool" or m.get("pinned") or m.get("observation"):
                continue
            content = m.get("content", "")
            if len(content) <= 1500:
                continue
            lines = content.splitlines()
            if len(lines) <= 6:
                continue
            # keep first 3 + last 3 lines
            snipped = (
                "\n".join(lines[:3])
                + f"\n... ({len(lines)} lines, snipped to save context) ...\n"
                + "\n".join(lines[-3:])
            )
            m["content"] = snipped
            changed = True
        return changed

    @staticmethod
    def _safe_split(messages: list[dict], keep_recent: int) -> int:
        """Index where the kept tail should start.

        Walk the boundary back so a 'tool' result is never separated from the
        assistant message whose tool_calls produced it - an orphaned tool
        message has no preceding tool_calls and OpenAI-compatible APIs reject it.
        """
        split = max(0, len(messages) - keep_recent)
        while split > 0 and messages[split].get("role") == "tool":
            split -= 1
        return split

    def _summarize_old(self, messages: list[dict], llm: LLM | None,
                       keep_recent: int = 8) -> bool:
        """Layer 2: Summarize old conversation, keep recent messages intact."""
        if len(messages) <= keep_recent:
            return False

        split = self._safe_split(messages, keep_recent)
        return self._replace_history(messages, split, llm)

    def _hard_collapse(self, messages: list[dict], llm: LLM | None):
        """保留锚点和最近几个完整消息单元。"""
        split = self._safe_split(messages, 4)
        return self._replace_history(messages, split, llm)

    def _replace_history(self, messages, split, llm):
        old = [message for message in messages[:split] if not message.get("pinned")]
        if not old:
            return False
        anchors = [message for message in messages[:split] if message.get("pinned")]
        summary = self._get_summary(old, llm)
        messages[:] = [
            *anchors,
            {"role": "user", "content": f"[Context compressed - conversation summary]\n{summary}"},
            *messages[split:],
        ]
        return True

    def _get_summary(self, messages: list[dict], llm: LLM | None) -> str:
        if llm is None:
            facts = self._extract_key_info(messages)
            return "\n".join(f"{label}\n{value}" for label, value in zip(_SUMMARY_SECTIONS, (facts, "未知", "未知", "待确认")))
        resp = llm.chat(messages=[
            {"role": "system", "content": (
                "Summarize the conversation as exactly these four headings in order, with content under each. "
                "Preserve paths, decisions and observed errors. Use 未知 for missing facts.\n"
                + "\n".join(_SUMMARY_SECTIONS)
            )},
            {"role": "user", "content": self._flatten(messages)[:15000]},
        ])
        headings = [tag for line in resp.content.splitlines()
                    if (tag := line.lstrip("# ").split("]", 1)[0] + "]") in _SUMMARY_SECTIONS]
        if headings != list(_SUMMARY_SECTIONS):
            raise ValueError("Context summary did not return the four required sections")
        return resp.content

    @staticmethod
    def _flatten(messages: list[dict]) -> str:
        parts = []
        for m in messages:
            role = m.get("role", "?")
            text = m.get("content", "") or ""
            if text:
                limit = 2000 if text.startswith("[Context compressed") else 400
                parts.append(f"[{role}] {text[:limit]}")
        return "\n".join(parts)

    @staticmethod
    def _extract_key_info(messages: list[dict]) -> str:
        """Fallback: extract file paths, errors, and decisions without LLM."""
        import re
        files_seen = set()#保存找到的文件路径，用set是可能有很多文件路径，直接去重
        errors = []#保存找到的错误行

        for m in messages:
            text = m.get("content", "") or ""#找到none或者假的直接返回空字符串
            # extract file paths
            for match in re.finditer(r'[\w./\-]+\.\w{1,5}', text):
                files_seen.add(match.group())
            # extract error lines
            for line in text.splitlines():
                if "error" in line.lower():
                    errors.append(line.strip()[:150])

        parts = []
        if files_seen:
            parts.append(f"Files touched: {', '.join(sorted(files_seen)[:20])}")
        if errors:
            parts.append(f"Errors seen: {'; '.join(errors[:5])}")
        return "\n".join(parts) or "(no extractable context)"
