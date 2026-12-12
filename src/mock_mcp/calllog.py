"""Records every tool call so harness tests can assert on what the agent did."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections import deque
from typing import Any


class CallLog:
    def __init__(self, max_entries: int = 1000, path: str = "") -> None:
        self._entries: deque[dict[str, Any]] = deque(maxlen=max_entries)
        self._lock = threading.Lock()
        self._seq = 0
        self._path = path

    def record(self, tool: str, args: dict[str, Any], outcome: str, duration_ms: float, detail: str = "") -> None:
        with self._lock:
            self._seq += 1
            entry = {
                "seq": self._seq,
                "ts": round(time.time(), 3),
                "tool": tool,
                "args": args,
                "outcome": outcome,  # ok | tool_error | injected_error | exception
                "duration_ms": round(duration_ms, 1),
            }
            if detail:
                entry["detail"] = detail
            self._entries.append(entry)
            line = json.dumps(entry, default=str)
        if self._path:
            try:
                with open(self._path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError as e:  # never break a tool call over logging
                print(f"mock-mcp: call log write failed: {e}", file=sys.stderr)

    def entries(self, tool: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._entries)
        return [e for e in items if tool is None or e["tool"] == tool]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._seq = 0
