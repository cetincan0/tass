import json
import re
from datetime import datetime
from pathlib import Path

_CONVERSATION_ID_RE = re.compile(r"^[\w\-.]+$")


def _validate_id(conversation_id: str) -> None:
    """Reject IDs that could escape the conversations directory."""
    if not _CONVERSATION_ID_RE.match(conversation_id):
        raise ValueError(f"Invalid conversation id: {conversation_id!r}")


def _same_cwd(stored: str | None, cwd: str) -> bool:
    """Whether a stored cwd refers to the same directory, following symlinks."""
    if not stored:
        return False
    try:
        return Path(stored).resolve() == Path(cwd).resolve()
    except OSError:
        return False


def first_user_message(messages: list[dict]) -> str:
    """Text of the first non-empty user message."""
    for msg in messages:
        if msg.get("role") != "user":
            continue
        content = msg.get("content", "").strip()
        if content:
            return content
    return ""


def _preview(first_message: str) -> str:
    text = first_message.strip()
    if not text:
        return ""
    return text[:60] + ("..." if len(text) > 60 else "")


class ConversationManager:
    def __init__(self):
        self.dir = Path.home() / ".tass" / "conversations"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._created_at: dict[str, str] = {}  # cache to avoid re-reading files

    def list_conversations(self, cwd: str) -> list[dict]:
        """Conversations saved for this cwd, newest first."""
        conversations = []
        for f in self.dir.glob("*.json"):
            try:
                data = json.loads(f.read_text())
            except json.JSONDecodeError:
                continue
            # The stored cwd is the source of truth, not the file location.
            if not _same_cwd(data.get("cwd"), cwd):
                continue
            first_message = data.get("first_message") or first_user_message(data.get("messages", []))
            conversations.append({
                "id": data.get("id", f.stem),
                "updated_at": data.get("updated_at", ""),
                "cwd": data.get("cwd", ""),
                "message_count": len(data.get("messages", [])),
                "preview": _preview(first_message) or data.get("preview", ""),
            })
        conversations.sort(key=lambda c: c["updated_at"], reverse=True)
        return conversations

    def load(self, conversation_id: str) -> dict | None:
        _validate_id(conversation_id)
        path = self.dir / f"{conversation_id}.json"
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text())
        except json.JSONDecodeError:
            return None
        if "messages" not in data:
            return None
        # cache created_at so future saves don't re-read
        self._created_at[conversation_id] = data.get("created_at", datetime.now().isoformat())
        return data

    def save(self, conversation_id: str, messages: list[dict], cwd: str, first_message: str | None = None):
        _validate_id(conversation_id)
        path = self.dir / f"{conversation_id}.json"

        created_at = self._created_at.get(conversation_id)
        if created_at is None and path.exists():
            try:
                created_at = json.loads(path.read_text()).get("created_at")
            except json.JSONDecodeError:
                created_at = None
        if created_at is None:
            created_at = datetime.now().isoformat()
        self._created_at[conversation_id] = created_at

        data = {
            "id": conversation_id,
            "cwd": cwd,
            "created_at": created_at,
            "updated_at": datetime.now().isoformat(),
            # Kept outside messages so compaction can't drop it.
            "first_message": first_message or first_user_message(messages),
            "messages": messages,
        }
        path.write_text(json.dumps(data, indent=2))
