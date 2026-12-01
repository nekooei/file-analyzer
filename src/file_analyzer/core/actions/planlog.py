"""Human-readable and JSON logs for one plan."""

from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime


class PlanLog:
    def __init__(self, logs_dir: str, plan_id: str) -> None:
        safe = "".join(ch for ch in plan_id if ch.isalnum() or ch in "-_") or "plan"
        os.makedirs(logs_dir, exist_ok=True)
        self.plan_id = plan_id
        self.text_path = os.path.join(logs_dir, f"plan-{safe}.log")
        self.json_path = os.path.join(logs_dir, f"plan-{safe}.json")
        self._events: list[dict[str, object]] = []
        self._lock = threading.Lock()
        self._load()

    def event(self, level: str, message: str, **fields: object) -> None:
        record: dict[str, object] = {
            "ts": datetime.now(UTC).isoformat(),
            "level": level,
            "message": message,
        }
        record.update(fields)
        line = f"{record['ts']} {level.upper()} {message}"
        with self._lock:
            self._events.append(record)
            with open(self.text_path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line + "\n")
                handle.flush()
            self._write_json()

    def _load(self) -> None:
        if not os.path.isfile(self.json_path):
            return
        try:
            with open(self.json_path, encoding="utf-8") as handle:
                loaded: object = json.load(handle)
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(loaded, dict):
            return
        events = loaded.get("events")
        if not isinstance(events, list):
            return
        for item in events:
            if isinstance(item, dict):
                self._events.append({str(key): value for key, value in item.items()})

    def _write_json(self) -> None:
        payload = {"plan_id": self.plan_id, "events": self._events}
        temporary = self.json_path + ".tmp"
        with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(temporary, self.json_path)
