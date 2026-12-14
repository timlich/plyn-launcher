"""The little the launcher keeps between restarts: its Plex client id and the signed-in token."""
from __future__ import annotations

import json
import os
import threading
import uuid


class State:
    def __init__(self, data_dir: str):
        self._path = os.path.join(data_dir, "state.json")
        self._lock = threading.Lock()
        os.makedirs(data_dir, exist_ok=True)
        try:
            with open(self._path, encoding="utf-8") as f:
                self._data = json.load(f)
            if not isinstance(self._data, dict):
                self._data = {}
        except (OSError, ValueError):
            self._data = {}
        if not self._data.get("client_id"):
            # Stable per install: plex.tv lists the launcher once under Authorized Devices.
            self._data["client_id"] = str(uuid.uuid4())
            self._save()

    def get(self, key: str, default=None):
        with self._lock:
            return self._data.get(key, default)

    def update(self, **values) -> None:
        with self._lock:
            for k, v in values.items():
                if v is None:
                    self._data.pop(k, None)
                else:
                    self._data[k] = v
            self._save()

    def _save(self) -> None:
        tmp = self._path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self._data, f, indent=2)
        os.replace(tmp, self._path)
