"""X public-only context, branch decisions and local publishing rules."""

import base64
import io
import re
import unicodedata
from difflib import SequenceMatcher
from urllib.parse import urlsplit

from PIL import Image, ImageOps

from .store import fingerprint
from .x_journal import require

PROFILES = {
    "creator": "个人创作者，真诚简洁，不编造亲身经历",
    "project": "项目维护者，优先核实版本和复现条件，不虚构进度",
    "community": "社区交流，澄清误会，尊重不同意见，不参与争执",
}
FIELDS = "author_id,conversation_id,created_at,entities,referenced_tweets,edit_history_tweet_ids,reply_settings,attachments,public_metrics"
RESOLVED = re.compile(r"已解决|解决了|找到了|不用了|没事了|fixed it|solved|never mind", re.I)
STOP = re.compile(r"不要再?回复|别再?回我|停止回复|stop replying|do not reply|unsubscribe", re.I)
COMMIT = re.compile(r"明天|稍后|下周|后天|周[一二三四五六日]|将会|我会|tomorrow|will (?:fix|update)", re.I)


def xid(value):
    value = str(value)
    require(re.fullmatch("[1-9][0-9]{0,24}", value))
    return value


def post_id(value):
    value = value.strip()
    if value.isdecimal():
        return xid(value)
    url = urlsplit(value)
    require(url.scheme == "https" and url.netloc in {"x.com", "www.x.com", "twitter.com", "www.twitter.com"})
    parts = url.path.strip("/").split("/")
    require(len(parts) == 3 and parts[1] == "status" and re.fullmatch(r"[A-Za-z0-9_]+", parts[0]))
    return xid(parts[2])


def normalize(post, identity, expanded=()):
    refs = {r["type"]: xid(r["id"]) for r in post.get("referenced_tweets", [])}
    key = xid(post["id"])
    author = xid(post["author_id"])
    mentions = post.get("entities", {}).get("mentions", [])
    called = any(
        str(m.get("id")) == identity["user"]
        or (
            not m.get("id") and identity["handle"] and m.get("username", "").casefold() == identity["handle"].casefold()
        )
        for m in mentions
    )
    quoted = any(
        str(s.get("id")) == refs.get("quoted") and str(s.get("author_id")) == identity["user"] for s in expanded
    )
    text = post["text"]
    require(isinstance(text, str))
    data = dict(
        author=author,
        root=xid(post.get("conversation_id", key)),
        parent=refs.get("replied_to", ""),
        quote=refs.get("quoted", ""),
        text=text,
        created=post.get("created_at", ""),
        eligible=bool((called or quoted) and author != identity["user"] and not refs.get("retweeted")),
        invitation="mention" if called else "quote" if quoted else "none",
        edit=[xid(x) for x in post.get("edit_history_tweet_ids", [key])],
        rules=post.get("reply_settings", ""),
        media=post.get("attachments", {}).get("media_keys", []),
    )
    return key, dict(data, digest=fingerprint(data))


def ingest(t, post, identity, expanded, *, inbox=True, baseline=False):
    key, data = normalize(post, identity, expanded)
    previous = t.get("post", key)
    if previous and previous.get("removed"):
        return False
    for old in data["edit"][:-1]:
        linked = t.get("post", old)
        if linked and not linked.get("removed"):
            t.forget("post", old, linked["rev"])
    if key != data["edit"][-1]:
        return False
    if previous and previous["digest"] == data["digest"] and (previous["inbox"] or not inbox):
        return False
    if previous:
        t.invalidate("post:" + key, erase=True)
    data.update(inbox=inbox or bool(previous and previous["inbox"]), baseline=baseline, state="new", seen=t.now)
    if STOP.search(data["text"]):
        t.put("stop", data["author"], {"blocked": True})
        data["state"] = "muted"
    if data["inbox"]:
        # A shared root does not imply a shared speaker or reply branch.
        for other in t.rows("post"):
            if (
                other.get("removed")
                or not other["inbox"]
                or other["author"] != data["author"]
                or other["root"] != data["root"]
            ):
                continue
            if other["key"] == key:
                continue
            if (other["key"] == data["parent"] or (other["parent"] and other["parent"] == data["parent"])) and int(
                other["key"]
            ) < int(key):
                if other["state"] == "new":
                    t.put(
                        "post",
                        other["key"],
                        dict(other, state="resolved" if RESOLVED.search(data["text"]) else "merged"),
                    )
                t.invalidate("post:" + other["key"])
    t.put("post", key, data)
    return True


def context(get, key):
    path = []
    seen = set()
    while key and key not in seen and len(path) < 6:
        row = get("post", key)
        if not row or row.get("removed"):
            break
        seen.add(key)
        path.append(row)
        key = row["parent"]
    if path and path[0]["root"] not in seen:
        root = get("post", path[0]["root"])
        if root and not root.get("removed"):
            path.append(root)
    return path


def decide(row, blocked=False, profile="project"):
    text = row["text"]
    if blocked or row["state"] != "new" or STOP.search(text):
        return "quiet"
    if RESOLVED.search(text):
        return "resolved"
    if not row["eligible"]:
        return "uninvited"
    if re.search("造谣|骗子|举报|诈骗|骚扰|threat|scam", text, re.I):
        return "review"
    if re.search("错误|纠正|不对|有误|incorrect|correction", text, re.I):
        return "correct"
    if re.search("故障|闪退|看不到|报错|不能用|bug|crash|error", text, re.I):
        return "clarify"
    if re.search(r"[?？]|如何|怎么|为什么|请问|什么时候", text):
        return "answer"
    if profile == "creator" and re.search("作品|创作|画风", text):
        return "feedback"
    if profile == "community" and re.search("活动|报名|日程", text):
        return "review"
    return "quiet"


def normalized(text):
    return re.sub(r"[\W_]+", "", unicodedata.normalize("NFKC", text).casefold())


def similar(body, old):
    a, b = normalized(body), normalized(old)
    return bool(a and b and (a == b or (min(len(a), len(b)) > 12 and SequenceMatcher(None, a, b).ratio() >= 0.88)))


def segments(text):
    # Conservative Twitter weighting, including an upper bound for links and emoji sequences.
    parts = [x.strip() for x in re.split(r"(?m)^---[ \t]*\r?$", text.strip())]
    require(1 <= len(parts) <= 12 and all(parts), "length")
    for part in parts:
        weight = sum(
            1 if ord(c) <= 4351 or 8192 <= ord(c) <= 8205 or 8208 <= ord(c) <= 8223 or 8242 <= ord(c) <= 8247 else 2
            for c in unicodedata.normalize("NFC", part)
        )
        weight += sum(max(0, 23 - len(m)) for m in re.findall(r"https?://[a-zA-Z0-9./_%?=&+#:-]+", part))
        require(weight <= 280 and "\0" not in part and len(re.findall(r"\$[A-Za-z]+", part)) <= 1, "length")
    return parts


def image_asset(raw, alt, source):
    require(0 < len(raw) <= 850000 and 0 < len(alt.strip()) <= 500 and 0 < len(source.strip()) <= 160)
    try:
        with Image.open(io.BytesIO(raw), formats=["JPEG", "PNG", "WEBP"]) as img:
            require(img.width * img.height <= 10000000 and not getattr(img, "is_animated", False))
            image = ImageOps.exif_transpose(img)
            image.thumbnail((1920, 1920))
            buf = io.BytesIO()
            clean = Image.new("RGBA", image.size)
            clean.paste(image.convert("RGBA"))
            clean.save(buf, "PNG")
    except (OSError, Image.DecompressionBombError, ValueError) as exc:
        raise ValueError("invalid image") from exc
    require(buf.tell() <= 5_000_000, "length")
    return dict(alt=alt.strip(), source=source.strip(), image=base64.b64encode(buf.getvalue()).decode())
