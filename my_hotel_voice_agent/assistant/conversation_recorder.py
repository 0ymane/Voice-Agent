import json
import logging
import uuid
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)


class ConversationRecorder:
    """Appends one JSON line per conversation event."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._file = open(path, "a", encoding="utf-8")

    @classmethod
    def for_new_call(cls, directory: Path) -> "ConversationRecorder":
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        return cls(directory / f"{stamp}_{uuid.uuid4().hex[:6]}.jsonl")

    def record(self, kind: str, **details):
        entry = {"time": datetime.now().isoformat(timespec="milliseconds"), "kind": kind, **details}
        try:
            self._file.write(json.dumps(entry, ensure_ascii=False) + "\n")
            self._file.flush()
        except (OSError, ValueError):
            logger.warning("Could not write to the transcript file", exc_info=True)

    def close(self):
        self._file.close()
