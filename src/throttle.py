"""One ChemicalBook queue per shared state file, including across invocations."""
import asyncio
import json
import math
import os
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from tempfile import NamedTemporaryFile


class Paused(RuntimeError):
    """No further site requests are permitted in this run."""


def _deadline(value, now):
    value = (value or "").strip()
    if not value:
        return 0
    try:
        if value.isascii() and value.isdecimal():
            return now + int(value)
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, date.timestamp())
    except (TypeError, ValueError, OverflowError, OSError):
        # A malformed header never unpauses the queue.
        return 0


def _lock(stream):
    if os.name == "nt":
        import msvcrt
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


class Throttle:
    """Keep the exclusive lock through navigation and the verdict on its response."""

    def __init__(self, path: Path, interval=60, hourly=60, daily=300, resume=False):
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError("interval must be finite and positive")
        if any(type(v) is not int or v <= 0 for v in (hourly, daily)):
            raise ValueError("hourly and daily must be positive integers")
        self.path = Path(path).expanduser().resolve()
        self.interval = interval
        self.hourly = hourly
        self.daily = daily
        self.resume = resume
        self._file = None

    def __enter__(self):
        if self._file is not None:
            raise RuntimeError("Throttle already open")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = self.path.with_name(self.path.name + ".lock").open("a+b")
        try:
            try:
                _lock(self._file)
            except OSError as exc:
                raise Paused(f"Queue busy or lock unavailable: {self.path}") from exc
            self.state = self._load()
            if self.state["paused"]:
                remaining = self.state["until"] - time.time()
                if remaining > 0:
                    raise Paused(f"Retry-After: {math.ceil(remaining)} seconds remaining")
                if not self.resume:
                    raise Paused(self.state["paused"])
                self.state.update(paused="", until=0)
                self._save()
            self.resume = False
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *args):
        self._file.close()
        self._file = None

    def _load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            history = data["history"]
            if (not isinstance(history, list) or not isinstance(data["paused"], str)
                    or any(type(t) not in (int, float) or not math.isfinite(t) or t < 0
                           for t in [*history, data["until"]])
                    or sorted(history) != history or (data["until"] and not data["paused"])):
                raise ValueError
            return data
        except FileNotFoundError:
            return {"history": [], "paused": "", "until": 0}
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            raise Paused(f"Invalid queue state, inspect {self.path}") from exc

    def _save(self):
        # The lock is on a stable sibling inode, not on the replaced JSON.
        stream = NamedTemporaryFile("w", dir=self.path.parent, encoding="utf-8", delete=False)
        tmp = Path(stream.name)
        try:
            with stream:
                json.dump(self.state, stream, ensure_ascii=False, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            tmp.replace(self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def pause(self, reason: str, retry_after: str = ""):
        if self._file is None:
            raise RuntimeError("Throttle must be used inside a with block")
        self.state["paused"] = reason or "Manual review required"
        self.state["until"] = max(self.state["until"], _deadline(retry_after, time.time()))
        self._save()

    def resume_manual(self):
        """Clear an operator-confirmed challenge, never an active server cooldown."""
        if self.state["paused"] != "blocked" or self.state["until"] > time.time():
            raise Paused("Verification or server cooldown still active")
        self.state.update(paused="", until=0)
        self._save()

    async def wait(self):
        """Reserve before dispatch. Failed or interrupted requests still count."""
        while True:
            if self._file is None:
                raise RuntimeError("Throttle must be used inside a with block")
            if self.state["paused"]:
                raise Paused(self.state["paused"])
            now = time.time()
            history = self.state["history"]
            due = history[-1] + self.interval if history else now
            if len(history) >= self.hourly:
                due = max(due, history[-self.hourly] + 3600)
            if len(history) >= self.daily:
                due = max(due, history[-self.daily] + 86400)
            if due <= now:
                self.state["history"] = [t for t in history if t > now - 86400] + [now]
                self._save()
                return
            # Recheck the pause and wall clock during long quota waits.
            await asyncio.sleep(min(due - now, 30))
