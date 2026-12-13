"""Reserved commands carry private values. Route before normal event fan-out."""

PAIR = {"/配对", "/绑定", "/确认绑定", "/解绑", "/绑定状态"}
MEMORY = PAIR | {"/记住", "/私密记忆", "/记忆目录", "/删除记忆"}


def protected_command(event):
    parts = (getattr(event, "text", "") or "").split(maxsplit=1)
    return bool(event.kind == "message" and parts and parts[0] in MEMORY | {"/草稿"})
