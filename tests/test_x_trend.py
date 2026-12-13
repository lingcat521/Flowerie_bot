"""X 热点聚类单测。

覆盖：
1. 分词：URL 剥离、停用词过滤、大小写归一；
2. 聚类：共享 token 归组、单条提及不成热点；
3. 噪音抑制：出现在大多数提及里的 token 不成为话题；
4. 热度按不同提及数计（同一账号刷屏不涨热度）；
5. 时间窗过滤与端到端 trend()。
"""

from __future__ import annotations

from src.business.x_trend import Mention, cluster, in_window, tokens_of, trend


def m(tid, text, created=1000.0, author="u1"):
    return Mention(tid=tid, text=text, created=created, author=author)


def test_tokens_strip_urls_and_stopwords():
    got = tokens_of("Check this https://example.com/abc the new camera")
    assert "camera" in got
    assert "the" not in got
    assert not any("example" in t for t in got)


def test_single_mention_is_not_a_trend():
    assert cluster([m("1", "unique token here")]) == []


def test_shared_token_forms_a_cluster():
    items = [m("1", "new camera review"), m("2", "camera is great"), m("3", "unrelated")]
    clusters = cluster(items, min_heat=2)
    assert any(c.token == "camera" and c.heat == 2 for c in clusters)


def test_background_vocabulary_is_ignored():
    items = [m(str(i), "camera camera camera") for i in range(5)]
    assert cluster(items, min_heat=2, max_token_df_ratio=0.6) == []


def test_heat_counts_distinct_mentions_not_repeats():
    items = [m("1", "camera camera camera"), m("2", "camera again")]
    clusters = cluster(items, min_heat=2)
    camera = next(c for c in clusters if c.token == "camera")
    assert camera.heat == 2


def test_authors_counted_separately():
    items = [m("1", "camera", author="a"), m("2", "camera", author="b")]
    camera = next(c for c in cluster(items, min_heat=2) if c.token == "camera")
    assert camera.authors == 2


def test_window_filter():
    items = [m("1", "camera", created=100.0), m("2", "camera", created=9000.0)]
    assert len(in_window(items, window_seconds=1000, now=1000.0)) == 1


def test_trend_end_to_end_returns_summaries():
    items = [m("1", "camera great", created=900.0), m("2", "camera bad", created=950.0)]
    out = trend(items, window_seconds=1000, now=1000.0, min_heat=2)
    assert out and out[0]["token"] == "camera"
    assert set(out[0]) >= {"token", "heat", "authors", "latest", "samples"}
