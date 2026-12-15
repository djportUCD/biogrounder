"""An optional record of what happened in one run: one JSON line per model call, outside lookup and wait.

Off unless asked for (`--record`, or BIOGROUNDER_RECORD=1). Each line is written as it happens, so a run that
fails leaves the record of how far it got. It holds the text and the whole model requests, and stays on this
computer. Keys are never in it: they travel in headers, which are not recorded, or in the parameters of SECRET."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Awaitable, Callable, Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any

SECRET = frozenset({"api_key", "apikey", "key", "token", "email"})
LONG = 300  # characters of one parameter shown; a text sent to an annotator is in the 'start' line already
# Where the services put the list of what they found.
LISTS = ("docs", "terms", "hits", "items", "results", "reports", "idlist", "cell-line-list")

_current: ContextVar[Record | None] = ContextVar("biogrounder_record", default=None)


class Record:
    def __init__(self, path: Path):
        self.path = path
        self.problem = ""  # why it could not be written; a record that fails never stops the run
        self._began = time.perf_counter()
        self._open = True

    def write(self, step: str, **fields: Any) -> None:
        if not self._open or self.problem:
            return
        line = {"step": step, "at": round(time.perf_counter() - self._began, 2), **fields}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
        except (OSError, ValueError) as exc:
            self.problem = f"{type(exc).__name__}: {exc}"

    @contextlib.contextmanager
    def active(self, **start: Any) -> Iterator[Record]:
        """Everything done inside, in this task and the ones it starts, is written to this record. A task that
        outlives the run (a shared request, a job left in the queue) adds nothing after the end."""
        token = _current.set(self)
        self.write("start", **start)
        try:
            yield self
        except BaseException as exc:
            self.write("end", outcome="failed", error=f"{type(exc).__name__}: {exc}")
            raise
        else:
            self.write("end", outcome="done")
        finally:
            self._open = False
            _current.reset(token)


def current() -> Record | None:
    return _current.get()


def write(step: str, **fields: Any) -> None:
    if (rec := _current.get()) is not None:
        rec.write(step, **fields)


def since(start: float) -> float:
    return round(time.perf_counter() - start, 2)


def asked(url: str, *params: dict | None) -> dict:
    """What a lookup asked: the address and its parameters, without keys, and with long values cut."""
    out: dict[str, Any] = {"url": url}
    for group in params:
        for k, v in (group or {}).items():
            if k.lower() in SECRET:
                continue
            out[k] = f"{v[:LONG]}... ({len(v)} characters)" if isinstance(v, str) and len(v) > LONG else v
    return out


def hits_in(answer: Any) -> int | None:
    """How many records an answer holds, before BioGrounder picks among them. None for a file or XML."""
    if answer is None:
        return 0
    if isinstance(answer, list):
        return len(answer)
    if not isinstance(answer, dict):
        return None
    level = [answer]
    for _ in range(3):  # the list may sit inside 'response', '_embedded', 'esearchresult', ...
        for d in level:
            for name in LISTS:
                if isinstance(found := d.get(name), list):
                    # Reactome groups what it found: results -> entries.
                    return sum(
                        len(x["entries"]) if isinstance(x, dict) and isinstance(x.get("entries"), list) else 1
                        for x in found
                    )
        level = [v for d in level for v in d.values() if isinstance(v, dict)]
    return 1 if answer else 0


async def lookup(source: str, what: dict, come_from: str, call: Callable[[], Awaitable[Any]]) -> Any:
    """Make one outside lookup, and write down what was asked, whether it answered, and how much it found."""
    if (rec := _current.get()) is None:
        return await call()
    start = time.perf_counter()
    line: dict[str, Any] = {"source": source, "asked": what, "answer_from": come_from}
    try:
        answer = await call()
    except asyncio.CancelledError:
        rec.write("lookup", **line, answered=False, error="no longer waited for", seconds=since(start))
        raise
    except Exception as exc:
        rec.write("lookup", **line, answered=False, error=f"{type(exc).__name__}: {exc}", seconds=since(start))
        raise
    rec.write("lookup", **line, answered=True, hits=hits_in(answer), seconds=since(start))
    return answer
