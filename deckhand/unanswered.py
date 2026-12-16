from __future__ import annotations

import sqlite3
import time

from deckhand import chat
from deckhand.store.local import default_path
from deckhand.store.state import LocalState

REFUSED = "unanswered-refused"
REASON = "the person wrote to you and you have said nothing since; answer them in chat, then ask this dialog again"
# The call's row reaches the transcript about 0.2 s after the hook starts, with any text said before it.
WAIT, STEP = 2.0, 0.1


# A message is refused over once, so a captain that stays silent still gets its dialog.
def refuses(path: object, tool_use_id: object) -> bool:
    if not isinstance(path, str) or not path or not isinstance(tool_use_id, str):
        return False
    try:
        message = _unanswered(path, tool_use_id)
        if message is None:
            return False
        with LocalState(default_path()) as rows:
            if (rows.get(REFUSED) or {}).get("uuid") == message:
                return False
            rows.put(REFUSED, {"uuid": message})
        return True
    except (OSError, ValueError, RecursionError, sqlite3.Error):
        return False


def _unanswered(path: str, tool_use_id: str) -> str | None:
    for _ in range(round(WAIT / STEP)):
        if chat.called(path, tool_use_id):
            break
        time.sleep(STEP)
    else:
        if not chat.called(path, tool_use_id):
            return None
    return chat.unanswered(path)
