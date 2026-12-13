"""Select conversational anchors within the room's existing bounded history."""

import re
from itertools import islice

from src.core.conversation import terms
from src.core.sanitizer import sanitize_untrusted_text

_POINTER = re.compile(r"刚才|之前|上面|前面|那个呢|继续说|接着说|你说的|然后呢|后来呢|结果呢")


def anchor(history, turn, msg_id, quoted_id):
    turn["mid"] = str(msg_id) if msg_id is not None else ""
    same_author, related = [], []
    query = terms(_POINTER.sub("", turn["message"]))
    pointer = _POINTER.search(turn["message"])
    for prior in islice(reversed(history), 1, 61):
        if prior.get("is_bot") or not prior.get("mid") or turn["time"] - prior["time"] > 600:
            continue
        if quoted_id is not None and prior["mid"] == str(quoted_id):
            return prior.get("thread", prior["mid"]), "quote"
        if prior["user_id"] == turn["user_id"]:
            same_author.append(prior)
        overlap = len(query & terms(str(prior["message"])))
        if overlap >= 2:
            related.append((overlap, prior))
    if related:
        _, match = max(related, key=lambda x: x[0])
        return match.get("thread", match["mid"]), "topic"
    if pointer and same_author:
        recent = {row.get("thread", row["mid"]) for row in same_author[:3]}
        if len(recent) == 1:
            return recent.pop(), "follow_up"
        return turn["mid"], "ambiguous"
    return turn["mid"], "new"


def mark_turn(history, event, directed):
    turn = history[-1]
    turn["directed"] = directed
    turn["thread"], turn["relation"] = anchor(history, turn, event.message_id, event.reply_id)
    return turn


def focus(history, turn, context):
    if turn.get("relation") == "ambiguous":
        return context + "\n[当前发言人有多个未明确区分的话题，先询问所指内容。]"
    if not turn.get("thread") or turn.get("relation") in ("new", None):
        return context
    linked = [row for row in islice(reversed(history), 60) if row is not turn and row.get("thread") == turn["thread"]][
        :4
    ]
    if not linked:
        return context
    messages = []
    for row in reversed(linked):
        text, _ = sanitize_untrusted_text(str(row.get("message", ""))[:160])
        speaker = "花璃" if row.get("is_bot") else f"用户{row['user_id']}"
        messages.append(f"{speaker} {text}")
    return context + "\n[当前话题的相关原话，仅作背景]\n" + "\n".join(messages)


def mark_answer(history, turn, has_sticker, user_id):
    if not history:
        return
    count = 2 if has_sticker and history[-1]["message"] == "[表情包]" else 1
    if (
        len(history) > count
        and history[-count - 1] is turn
        and all(history[-i].get("is_bot") for i in range(1, count + 1))
    ):
        history[-1]["answered_user"] = user_id
        history[-1]["thread"] = turn.get("thread")
