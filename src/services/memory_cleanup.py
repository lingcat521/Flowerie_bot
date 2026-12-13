"""Opt-in note retention; UTC calendar slots, scoped persistent checkpoints."""
from datetime import datetime, timezone

CHECKPOINT = "__flowerie_cleanup_slot__"
DEFAULTS = dict(enabled=False, max_notes=50, keep=25, period="monthly", time="03:00")


def cleanup_notes(repository, user_id, group_id, settings, now):
    options = {**DEFAULTS, **settings}
    if options["enabled"] is not True:
        return 0
    maximum, keep = int(options["max_notes"]), int(options["keep"])
    if not 0 < keep < maximum:
        raise ValueError("cleanup requires 0 < keep < max_notes")
    period = options["period"]
    if period not in ("daily", "monthly", "yearly"):
        raise ValueError("invalid cleanup period")
    hour, minute = map(int, options["time"].split(":"))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("invalid cleanup time")
    current = datetime.fromtimestamp(now, timezone.utc)
    if period == "monthly" and current.day != 1:
        return 0
    if period == "yearly" and (current.month, current.day) != (1, 1):
        return 0
    if (current.hour, current.minute) < (hour, minute):
        return 0
    slot = f"{period}:{current.date()}:{hour:02}:{minute:02}"
    return repository.retain_notes(user_id, group_id, maximum, keep, slot, CHECKPOINT)


def memory_cleanup_settings(store):
    """Resolve live global values; account-level overrides are not consumed here."""
    from src.config_store.resolution import resolve
    return {key: resolve(store, "global", "", "memory.cleanup_" + key)[0]
            for key in DEFAULTS}
