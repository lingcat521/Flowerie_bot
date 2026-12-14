"""X mention trend analysis: cluster recent mentions into topic clusters.

The clusterer is intentionally small and explainable: tokenise, drop stopwords,
then group mentions that share a token. A cluster's heat is the number of
distinct mentions it covers; callers that have author data can additionally pass
min_authors to require independent authors (the insight page uses 2), so a
single noisy account cannot create a hot topic on its own.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

#: Words that carry no topic signal. English + a few Chinese particles.
STOPWORDS = frozenset({
    "the", "a", "an", "and", "or", "but", "if", "then", "than", "so", "to", "of",
    "in", "on", "at", "for", "with", "by", "from", "as", "is", "are", "was", "were",
    "be", "been", "being", "it", "its", "this", "that", "these", "those", "i", "you",
    "he", "she", "we", "they", "me", "my", "your", "our", "their", "not", "no", "yes",
    "rt", "via", "just", "now", "today", "http", "https", "www", "com", "amp",
    "的", "了", "是", "在", "和", "也", "就", "都", "而", "及", "与", "着", "或",
    "一个", "我们", "你们", "他们", "这个", "那个", "什么", "怎么", "还是",
})

_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_'-]{1,24}")
_ZH_RUN = re.compile(r"[\u4e00-\u9fff]+")
_URL = re.compile(r"https?://\S+")


@dataclass
class Mention:
    tid: str
    text: str
    created: float
    author: str = ""


@dataclass
class Cluster:
    token: str
    mentions: list = field(default_factory=list)

    @property
    def heat(self) -> int:
        """Distinct mentions, not raw token count."""
        return len({m.tid for m in self.mentions})

    @property
    def authors(self) -> int:
        return len({m.author for m in self.mentions if m.author})

    @property
    def latest(self) -> float:
        return max((m.created for m in self.mentions), default=0.0)

    def summary(self) -> dict:
        sample = sorted(self.mentions, key=lambda m: -m.created)[:3]
        return {
            "token": self.token,
            "heat": self.heat,
            "authors": self.authors,
            "latest": self.latest,
            "samples": [{"tid": m.tid, "text": m.text[:120], "author": m.author}
                        for m in sample],
        }


def tokens_of(text: str) -> set:
    """Lowercase content tokens; URLs are stripped before tokenising.

    English uses word tokens; Chinese uses overlapping 2-grams (sliding window)
    so the same topic phrase at different offsets still shares tokens.
    """
    body = _URL.sub(" ", str(text or "")).lower()
    tokens = {t for t in _TOKEN.findall(body) if t not in STOPWORDS and len(t) > 1}
    for run in _ZH_RUN.findall(body):
        for i in range(len(run) - 1):
            token = run[i:i + 2]
            if token not in STOPWORDS:
                tokens.add(token)
    return tokens


def cluster(mentions, *, min_heat: int = 2, max_clusters: int = 12,
            max_token_df_ratio: float = 0.6, min_authors: int = 1) -> list:
    """Group mentions by shared token.

    Tokens appearing in more than max_token_df_ratio of all mentions are treated
    as background vocabulary rather than topics. Clusters below min_heat
    distinct mentions (or below min_authors distinct authors, if requested) are
    dropped: one mention is not a trend.
    """
    unique = {}
    for mention in mentions:
        tid = getattr(mention, "tid", None)
        if isinstance(tid, str) and tid not in unique:
            unique[tid] = mention
    items = list(unique.values())
    total = len(items)
    if total == 0:
        return []
    df = {}
    token_of = {}
    for mention in items:
        toks = tokens_of(mention.text)
        token_of[mention.tid] = toks
        for token in toks:
            df[token] = df.get(token, 0) + 1
    # 样本太少时"出现在大多数提及里"没有统计意义：门槛放到最大，
    # 否则两条同话题的提及会被当成背景词而丢掉。
    ceiling = total if total < 5 else max(1, int(total * max_token_df_ratio))
    buckets = {}
    for mention in items:
        for token in token_of[mention.tid]:
            if df[token] > ceiling:
                continue
            buckets.setdefault(token, []).append(mention)
    clusters = [Cluster(token, group) for token, group in buckets.items()]
    clusters = [c for c in clusters
                if c.heat >= min_heat and (min_authors <= 1 or c.authors >= min_authors)]
    clusters.sort(key=lambda c: (-c.heat, -c.authors, -c.latest))
    return clusters[:max_clusters]


def in_window(mentions, *, window_seconds: float, now: float | None = None) -> list:
    stamp = float(now if now is not None else time.time())
    lo = stamp - float(window_seconds)
    return [m for m in mentions if lo <= float(getattr(m, "created", 0) or 0) <= stamp]


def trend(mentions, *, window_seconds: float = 86400.0, now: float | None = None,
          min_heat: int = 2, max_clusters: int = 12, min_authors: int = 1) -> list:
    """End-to-end: window filter then cluster, returning serialisable summaries."""
    return [c.summary() for c in cluster(in_window(mentions, window_seconds=window_seconds, now=now),
                                         min_heat=min_heat, max_clusters=max_clusters,
                                         min_authors=min_authors)]
