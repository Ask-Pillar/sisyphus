"""Zero-dependency deterministic tokenizer for English and Chinese text.

Splits hyphenated identifiers (dsh-opencode-bridge -> dsh, opencode, bridge),
keeps dotted version numbers intact (v2.6.6 -> v2.6.6, 2.6.6) so a common
prefix like "v2" does not pollute exact version queries, and uses CJK bigrams.
Retrieval and trigger behavior do not depend on optional jieba installation.
"""

import re
from typing import List, Set

_VERSION_RE = re.compile(r"[a-z]*\d+(?:\.\d+)+")
_EN_TOKEN_RE = re.compile(r"[a-z0-9]+")
_HYPHEN_RUN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ORDINAL_RE = re.compile(r"^(\d+)(?:st|nd|rd|th)$")
_STOPWORD_PHRASES = [
    "的", "了", "是", "在", "和", "就", "都", "而", "及", "我们", "你们", "他们",
    "这个", "那个", "一下", "一个", "没有", "可以", "什么", "怎么", "就是",
    "哪些", "哪个", "哪个", "如何", "为什么", "有没有", "是不是", "能否", "能否",
    "多少", "什么时候", "哪里", "放在", "放在", "关于", "介绍", "说明",
    "the", "and", "for", "that", "this", "with", "are", "was", "you", "our", "to", "of", "in", "or", "it",
]
STOPWORDS: Set[str] = set(_STOPWORD_PHRASES)
# Multi-character CJK stopwords (= bigrams) are removed at token level.
_CJK_STOPWORDS: Set[str] = {w for w in _STOPWORD_PHRASES if len(w) >= 2 and re.search(r"[\u4e00-\u9fff]", w)}


def _raw_tokens(text: str) -> List[str]:
    """Full token stream (with duplicates, preserving versions/hyphen spans/CJK bigrams)."""
    if not text:
        return []
    lower = text.lower()
    tokens: List[str] = []

    # 1) Dotted versions first (v2.6.6 -> v2.6.6, 2.6.6; 1.4.6 -> 1.4.6), then mask
    #    the span so the generic alnum regex does not re-emit the noisy "v2" prefix.
    def _version(match: re.Match) -> str:
        raw = match.group(0)
        tokens.append(raw)
        if raw[0].isalpha() and re.match(r"[a-z]+\d", raw):
            tokens.append(raw.lstrip("abcdefghijklmnopqrstuvwxyz"))
        return " "

    rest = _VERSION_RE.sub(_version, lower)

    # 2) Hyphenated identifiers: emit subwords and contiguous hyphen-joined spans
    #    (dsh-opencode-bridge -> dsh, opencode, bridge, opencode-bridge, ...).
    def _hyphen(match: re.Match) -> str:
        run = match.group(0)
        parts = run.split("-")
        for part in parts:
            if len(part) >= 2:
                tokens.append(part)
        if 2 <= len(parts) <= 5:
            for i in range(len(parts)):
                for j in range(i + 2, len(parts) + 1):
                    tokens.append("-".join(parts[i:j]))
        return " "

    rest = _HYPHEN_RUN_RE.sub(_hyphen, rest)

    for t in _EN_TOKEN_RE.findall(rest):
        if len(t) >= 2:
            tokens.append(t)
            ordinal = _ORDINAL_RE.match(t)
            if ordinal:
                tokens.append(ordinal.group(1))

    for run in _CJK_RUN_RE.findall(rest):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))

    if not tokens and lower.strip():
        tokens = [t for t in re.findall(r"\S+", lower) if t]
    return tokens


def tokenize(text: str) -> List[str]:
    """Deduplicated token list for keyword sets / similarity."""
    return list(dict.fromkeys(_raw_tokens(text)))


def terms(text: str) -> List[str]:
    """Ordered token stream with duplicates for BM25/TF-IDF; drops stopwords."""
    return [t for t in _raw_tokens(text) if t not in STOPWORDS and t not in _CJK_STOPWORDS]


def keywords(text: str) -> Set[str]:
    """Keyword set for similarity / overlap calculations."""
    return {t for t in tokenize(text) if t not in STOPWORDS}
