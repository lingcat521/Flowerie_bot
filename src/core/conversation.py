"""聊天中可解释的本地线索。只做选择和排序，不把输入拼成系统指令。"""
import re
from itertools import islice
from unicodedata import normalize

_WORD = re.compile(r"[a-z0-9_]+|[\u3400-\u9fff]+")
_FILLER = {"一个", "什么", "怎么", "这个", "那个", "我的", "你的", "可以", "知道", "记得", "还是", "时候"}
_FOLLOW_UP = re.compile(r"^(?:我说的是|你理解错了|你搞错了|我的意思是|然后呢|接着呢|还有呢|为什么|为啥|怎么做|怎么弄|继续|展开说|具体点|详细点|那[个么]?(?:要是|如果|怎么|为什么|你|我|这)|真的[吗嘛]|没听懂|没看懂|换一个)")
_END = re.compile(r"^(?:不用回(?:复)?了?|别回(?:复)?了?|不用了|先这样|晚安|拜拜|再见|知道了|明白了|收到|好[的吧]?|谢谢[啦啊]?|ok)[，。！!~～\s]*$", re.I)
_HELP = re.compile(r"有没有人|有谁知道|谁能|求助|求推荐|求解|请教|大家觉得|有懂|有人知道")
_DISTRESS = ("难过", "好累", "崩溃", "失眠", "失落", "好烦", "伤心", "不开心", "想哭", "很害怕", "压力好大")
_TECH = ("报错", "异常栈", "怎么修", "无法启动", "编译失败", "traceback", "error:", "运行失败")
_MOODS = (
    (_DISTRESS, ("安慰", "抱抱", "摸头", "陪伴")),
    (("恭喜", "成功了", "考上了", "太棒了", "通过了", "好耶"), ("庆祝", "恭喜", "鼓掌", "开心")),
    (("好困", "晚安", "睡觉"), ("睡觉", "困倦", "晚安")),
    (("哈哈", "笑死", "好好笑"), ("大笑", "笑哭", "哈哈")),
    (("谢谢", "感谢", "多谢"), ("感谢", "鞠躬", "比心")),
    (("不懂", "怎么回事", "疑惑"), ("疑惑", "问号", "困惑")),
)


def terms(text: str) -> set[str]:
    """中文连续双字及完整英文词。限制大文件、引用等参与匹配的长度。"""
    result = set()
    for word in _WORD.findall(normalize("NFKC", text[:512]).casefold()):
        if word.isascii():
            if len(word) >= 2:
                result.add(word)
        else:
            result.update(word[i:i + 2] for i in range(len(word) - 1))
    return result - _FILLER


def similar_reply(text, recent):
    """保留词序、数字、否定词及问句，仅忽略空白、语气尾音和重复拖音。"""
    def key(value):
        value = normalize("NFKC", str(value)).strip()
        value = re.sub(r"\s+", " ", value).rstrip("。!~…")
        core = value.rstrip("呀啊啦呢哦喔")
        if len(core) >= 2:
            value = core
        if value and not value[-1].isdigit():
            value = value.rstrip(value[-1]) + value[-1]
        return value

    if not recent:
        return False
    if text in recent:
        return True
    current = key(text)
    return bool(current) and any(
        min(len(text), len(old)) * 2 >= max(len(text), len(old)) and current == key(old)
        for old in recent if isinstance(old, str)
    )


def skip_decoration(text):
    text = text[:512].casefold()
    if any(t in text for t in ("你理解错", "你搞错", "别开玩笑", "不要发图", "别再发", "去世", "丧事", "急救","no stickers")):
        return True
    return any(t in text for t in _TECH) or any(t in text for t in ("别发表情", "不要表情", "不要发表情", "别发图"))


def sticker_cues(text):
    text = text[:512]
    return next((tags for triggers, tags in _MOODS if any(t in text for t in triggers)), ())


def response_hint(text):
    """按当前用户的交际目的选择固定提示，不覆盖管理员风格和长度限制。"""
    text = text.strip().casefold()[:300]
    if any(t in text for t in ("只想倾诉","先听我说","别给建议","不需要建议","just listen")):
        return "对方只想倾诉。先听和回应感受，不主动给建议，也不要连续追问。"
    if text.startswith(("不对", "我说的是", "你理解错了", "你搞错了", "我的意思是")):
        return "先核对对方纠正了哪一点，再围绕更正后的问题回答，别继续沿用错误前提。"
    if any(t in text for t in _TECH):
        return "排查问题时先给一个可验证的步骤。缺少报错或环境信息时只追问最关键的一项。"
    if any(t in text for t in _DISTRESS):
        return "先回应对方具体的感受，少讲大道理，不拿对方的困扰开玩笑。"
    if "还记得" in text or "我之前" in text or "我上次" in text:
        return "核对当前发言人的记录和原话。记不清就说明，不要把其他人说的话当成对方的经历。"
    if _FOLLOW_UP.match(text):
        return "如果这是追问，沿用上一轮的对象，直接补充新信息。指代不清时简短确认。"
    if "区别" in text or "哪个好" in text or "怎么选" in text:
        return "先给选择建议和最关键的取舍。缺少决定条件时先问清用途。"
    if _HELP.search(text):
        return "先回应实际问题，给出一个可行的下一步，缺少依据时说明不确定之处。"
    return ""


def closed_turn(text):
    return bool(_END.fullmatch(text.strip()))


def follow_up(state, uid, text, now):
    """仅承接刚刚成功回复的同一人；有人插话或跨会话时不猜测归属。"""
    if len(state.context) < 2 or not _FOLLOW_UP.match(text.strip()):
        return False
    prev, current = state.context[-2], state.context[-1]
    return (current.get("user_id") == uid and current.get("message") == text[:200]
            and prev.get("is_bot") and prev.get("answered_user") == uid
            and 0 <= now - prev.get("time", 0) <= 90)


def participation_factor(recent):
    """只调整普通接话权重。群里求助时积极些，密集对谈或连续输入时多等一等。"""
    last = recent[-1]
    text = str(last.get("message", ""))[:200]
    if _HELP.search(text):
        return 2.0
    if len(recent) >= 4:
        turns = recent[-4:]
        speakers = [m.get("user_id") for m in turns]
        if (not any(m.get("is_bot") for m in turns)
                and 0 <= last.get("time", 0) - turns[0].get("time", 0) <= 25
                and speakers[:2] == speakers[2:]):
            return 0.25
    return 1.0


def active_candidates(groups, allowed, now):
    """权重仅用于选择一个群，发言仍须经过概率、静默窗口、冷却及预算。"""
    candidates, weights = [], []
    for gid in allowed or groups:
        if gid <= 0 or gid not in groups:
            continue
        history = groups[gid].context
        if not history:
            continue
        last = history[-1]
        age = now - last.get("time", 0)
        text = str(last.get("message", "")).strip()
        if (not 15 <= age <= 1800 or last.get("is_bot") or last.get("directed")
                or len(text) < 2 or text.startswith(("/", "[用户")) or closed_turn(text)):
            continue
        recent = list(islice(reversed(history), 10))
        speakers = {m.get("user_id") for m in recent
                    if not m.get("is_bot") and now - m.get("time", 0) <= 300}
        weight = (1 + min(3, len(speakers))) * (3 if _HELP.search(text) else 1)
        candidates.append(gid)
        weights.append(weight / (1 + age / 300))
    return candidates, weights


def allow_memory(config, group_id):
    return (bool(getattr(config, "MEMORY_ENABLED", True))
            and group_id not in (getattr(config, "MEMORY_DISABLED_GROUPS", None) or ())
            and (not group_id or group_id > 0 or getattr(config, "PRIVATE_CHAT_MEMORY_ENABLED", True)))
