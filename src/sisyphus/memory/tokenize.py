"""Zero-dependency deterministic tokenizer for English and Chinese text.

Splits hyphenated identifiers (dsh-opencode-bridge -> dsh, opencode, bridge) and
uses CJK bigrams so retrieval and trigger behavior do not depend on optional
jieba installation or whole-sentence whitespace splitting.
"""

import re
from typing import List, Set

_EN_TOKEN_RE = re.compile(r"[a-z0-9]+")
_HYPHEN_RUN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

STOPWORDS: Set[str] = {
    "的", "了", "是", "在", "和", "就", "都", "而", "及", "我们", "你们", "他们",
    "这个", "那个", "一下", "一个", "没有", "可以", "什么", "怎么", "就是",
    "the", "and", "for", "that", "this", "with", "are", "was", "you", "our", "to", "of", "in", "or", "it",
}


def tokenize(text: str) -> List[str]:
    """Tokenize text into lowercase EN/alnum tokens (len>=2) and CJK bigrams."""
    if not text:
        return []
    lower = text.lower()
    tokens: List[str] = []

    # Hyphenated identifiers: emit both subwords and contiguous hyphen-joined spans
    # (dsh-opencode-bridge -> dsh, opencode, bridge, opencode-bridge, ...).
    for run in _HYPHEN_RUN_RE.findall(lower):
        parts = run.split("-")
        for part in parts:
            if len(part) >= 2:
                tokens.append(part)
        if 2 <= len(parts) <= 5:
            for i in range(len(parts)):
                for j in range(i + 2, len(parts) + 1):
                    tokens.append("-".join(parts[i:j]))

    for t in _EN_TOKEN_RE.findall(lower):
        if len(t) >= 2:
            tokens.append(t)

    for run in _CJK_RUN_RE.findall(lower):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))

    tokens = list(dict.fromkeys(tokens))
    if not tokens and lower.strip():
        tokens = [t for t in re.findall(r"\S+", lower) if t]
    return tokens


def keywords(text: str) -> Set[str]:
    """Keyword set for similarity / overlap calculations."""
    return {t for t in tokenize(text) if t not in STOPWORDS}
