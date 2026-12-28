# Don't Remove Credit @AnkitShakyaX

import time
import math
import os
import asyncio

from datetime import datetime, timedelta
from pyrogram.errors import FloodWait, MessageNotModified


class Timer:
    def __init__(self, time_between=5):
        self.start_time = time.monotonic()
        self.time_between = time_between

    def can_send(self):
        now = time.monotonic()

        if now - self.start_time >= self.time_between:
            self.start_time = now
            return True

        return False


def hrb(value, digits=2, delim="", postfix=""):
    if value is None:
        return None

    chosen_unit = "B"

    for unit in ("KiB", "MiB", "GiB", "TiB"):
        if value >= 1024:
            value /= 1024
            chosen_unit = unit
        else:
            break

    return f"{value:.{digits}f}{delim}{chosen_unit}{postfix}"


def hrt(seconds, precision=0):
    seconds = max(0, int(seconds))

    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)

    pieces = []

    if days:
        pieces.append(f"{days}d")

    if hours:
        pieces.append(f"{hours}h")

    if minutes:
        pieces.append(f"{minutes}m")

    if seconds or not pieces:
        pieces.append(f"{seconds}s")

    return "".join(
        pieces[:precision] if precision else pieces
    )


timer = Timer()

UPDATE_INTERVAL = 5
_last_updates = {}


async def progress_bar(current, total, reply, start):

    if total <= 0:
        return

    now = time.monotonic()
    key = (reply.chat.id, reply.id)

    if now < _last_updates.get(key, 0):
        if current >= total:
            _last_updates.pop(key, None)
        return

    _last_updates[key] = now + UPDATE_INTERVAL

    diff = max(time.time() - start, 0.001)

    percentage = min(100, current * 100 / total)
    speed = current / diff

    remaining = max(0, total - current)
    eta = hrt(remaining / speed, 1) if speed > 0 else "-"

    completed = min(11, int(percentage * 11 / 100))

    bar = "◆" * completed + "◇" * (11 - completed)

    text = (
        "╭──⌯══ 𝗨𝗽𝗹𝗼𝗮𝗱𝗶𝗻𝗴 📤 ══⌯──╮\n"
        f"├⚡ {bar}\n"
        f"├⚙️ Progress ➤ | {percentage:.1f}% |\n"
        f"├🚀 Speed ➤ | {hrb(speed)}/s |\n"
        f"├📟 Processed ➤ | {hrb(current)} |\n"
        f"├🧲 Size ➤ | {hrb(total)} |\n"
        f"├🕑 ETA ➤ | {eta} |\n"
        "╰─══🇮🇳 @HeySumit 🇮🇳══─╯"
    )

    try:
        await reply.edit(text)

    except FloodWait as e:
        _last_updates[key] = (
            time.monotonic() + e.value + 1
        )

    except MessageNotModified:
        pass

    except Exception:
        pass

    finally:
        if current >= total:
            _last_updates.pop(key, None)

        if len(_last_updates) > 500:
            cutoff = time.monotonic() - 600

            for k, v in list(_last_updates.items()):
                if v < cutoff:
                    _last_updates.pop(k, None)
