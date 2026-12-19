"""Lossless incremental readers and a small normalized event display adapter."""

from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path
import re


_CONTROL = re.compile(r"\x1b(?:\][^\x07]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-_])")
_TIME = re.compile(r"^(\d{4}-\d\d-\d\d[T ][^ ]+)")


def sanitize_terminal(text: str) -> str:
    """Remove terminal controls while preserving normal newlines and tabs."""
    text = _CONTROL.sub("", str(text))
    return "".join(ch for ch in text if ch in "\n\t\r" or ord(ch) >= 32 and ord(ch) != 127)


def _tail_bytes(path: Path, count: int) -> tuple[list[bytes], bytes, int]:
    """Return the last count complete newline terminated records and EOF offset."""
    size = path.stat().st_size
    if count <= 0 or size == 0:
        return [], b"", size
    chunk_size = 8192
    cursor = size
    chunks: list[bytes] = []
    newlines = 0
    while cursor > 0 and newlines <= count:
        take = min(chunk_size, cursor)
        cursor -= take
        with path.open("rb") as stream:
            stream.seek(cursor)
            chunk = stream.read(take)
        chunks.insert(0, chunk)
        newlines += chunk.count(b"\n")
    data = b"".join(chunks)
    records = data.splitlines(keepends=True)
    complete = [
        record[:-1]
        for record in records
        if record.endswith(b"\n")
    ]
    partial = records[-1] if records and not records[-1].endswith(b"\n") else b""
    if len(complete) > count:
        complete = complete[-count:]
    return complete, partial, size


class IncrementalLineReader:
    """Read whole records while handling partial lines, rotation and truncation."""

    def __init__(self, path: Path, tail: int = 100):
        self.path = Path(path)
        self.tail = tail
        self.identity: tuple[int, int] | None = None
        self.offset = 0
        self.pending = b""
        self._prime = True
        self._stream = None
        self.mtime_ns = None
        self._anchor = b""
        self.closed = False

    def close(self):
        if self._stream is not None:
            self._stream.close()
            self._stream = None
        self.closed = True

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()
        return False

    def _capture_anchor(self):
        if not self._stream or self.offset <= 0:
            self._anchor = b""
            return
        start = max(0, self.offset - 4096)
        self._stream.seek(start)
        self._anchor = self._stream.read(self.offset - start)
        self._stream.seek(self.offset)

    def _stat_identity(self):
        stat = self.path.stat()
        return (stat.st_dev, stat.st_ino), stat.st_size

    def initial(self) -> list[bytes]:
        if not self.path.is_file():
            self._prime = False
            return []
        self.identity, size = self._stat_identity()
        self.mtime_ns = self.path.stat().st_mtime_ns
        records, self.pending, self.offset = _tail_bytes(self.path, self.tail)
        self.offset = size
        self._stream = self.path.open("rb")
        self._stream.seek(self.offset)
        self._capture_anchor()
        # Preserve a final unterminated record so a later append can complete it.
        self._prime = False
        return records

    def poll(self) -> list[bytes]:
        output = []
        try:
            identity, size = self._stat_identity()
        except FileNotFoundError:
            if self._stream:
                output.extend(self._read_open_stream())
            return output
        if self.identity != identity:
            if self._stream:
                output.extend(self._read_open_stream())
                self._stream.close()
            if self.pending:
                output.append(self.pending + b" [partial record ended by rotation]")
                self.pending = b""
            self._stream = self.path.open("rb")
            self.identity = identity
            self.offset = 0
            self._anchor = b""
            self.mtime_ns = self.path.stat().st_mtime_ns
            output.extend(self._read_open_stream())
            self._capture_anchor()
            return output
        if self._anchor and size >= self.offset:
            start = self.offset - len(self._anchor)
            self._stream.seek(start)
            current_anchor = self._stream.read(len(self._anchor))
            if current_anchor != self._anchor:
                self._stream.seek(0)
                self.offset = 0
                self.pending = b""
                self._anchor = b""
        if size < self.offset:
            self._stream.seek(0)
            self.offset = 0
            self.pending = b""
            self._anchor = b""
        elif size == self.offset and self.path.stat().st_mtime_ns != self.mtime_ns:
            # Same inode and size can still mean truncate-and-rewrite.
            self._stream.seek(0)
            self.offset = 0
            self.pending = b""
            self._anchor = b""
        if size == self.offset:
            self.mtime_ns = self.path.stat().st_mtime_ns
            return output
        output.extend(self._read_open_stream())
        self._capture_anchor()
        self.mtime_ns = self.path.stat().st_mtime_ns
        return output

    def _read_open_stream(self):
        if self._stream is None:
            return []
        block = self._stream.read()
        self.offset = self._stream.tell()
        buffer = self.pending + block
        records = buffer.split(b"\n")
        self.pending = records.pop()
        return records


def decode_line(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def normalize_jsonl(raw: bytes, *, source: str, task: str, path: Path, seq: int) -> dict:
    text = decode_line(raw)
    read_at = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    record = {
        "occurred_at": None,
        "read_at": read_at,
        "sequence": seq,
        "source": source,
        "task": task,
        "experiment": None,
        "attempt": None,
        "session": None,
        "stage": None,
        "type": "unknown",
        "level": "info",
        "body": text,
        "raw_ref": str(path),
        "raw": text,
    }
    try:
        event = json.loads(text)
    except (TypeError, ValueError):
        record["level"] = "warning"
        record["body"] = "无法解析的原始 JSONL 记录：" + text
        return record
    if not isinstance(event, dict):
        record["body"] = f"未知事件记录（{type(event).__name__}）：{text}"
        return record
    event_type = event.get("type", "unknown")
    item = event.get("item") if isinstance(event.get("item"), dict) else {}
    item_type = item.get("type")
    record["occurred_at"] = event.get("timestamp") or event.get("created_at")
    record["session"] = event.get("thread_id") or event.get("session_id")
    record["experiment"] = event.get("experiment") or event.get("experiment_id")
    record["attempt"] = event.get("attempt")
    record["stage"] = event.get("stage")
    record["type"] = item_type or event_type
    record["level"] = "error" if event_type in ("error", "turn.failed") else "info"

    if item_type == "agent_message" and event_type in ("item.completed", "item.updated"):
        message = item.get("text", item.get("message", ""))
        try:
            structured = json.loads(message) if isinstance(message, str) else None
        except ValueError:
            structured = None
        if isinstance(structured, dict) and isinstance(structured.get("analysis"), str):
            record["body"] = structured["analysis"]
        else:
            record["body"] = message
        record["type"] = "codex_message"
    elif item_type == "command_execution":
        command = item.get("command") or item.get("command_line") or ""
        output = item.get("aggregated_output") or item.get("output") or ""
        stdout = item.get("stdout") or ""
        stderr = item.get("stderr") or ""
        exit_code = item.get("exit_code")
        duration = item.get("duration_seconds") or item.get("duration")
        record["command_id"] = item.get("id") or item.get("item_id") or event.get("item_id")
        record["command"] = command
        record["exit_code"] = exit_code
        record["duration_seconds"] = duration
        record["type"] = "command"
        if event_type.endswith("started"):
            record["body"] = "执行命令：" + command
        elif event_type.endswith(("completed", "failed")):
            record["body"] = "命令结束" + (f" exit={exit_code}" if exit_code is not None else "")
            if duration is not None:
                record["body"] += f" 耗时={duration}s"
            streams = []
            if stdout:
                streams.append("stdout:\n" + str(stdout))
            if stderr:
                streams.append("stderr:\n" + str(stderr))
            if output and not (stdout or stderr):
                streams.append("output:\n" + str(output))
            combined = "\n".join(streams)
            if combined:
                record["body"] += "\n" + combined
        else:
            record["body"] = command or text
        if re.search(r"\btrain(?:\.py)?\b", command, re.I):
            record["stage"] = "train"
        elif re.search(r"\bevaluate(?:\.py)?\b", command, re.I):
            record["stage"] = "evaluate"
    elif item_type == "file_change":
        changes = item.get("changes", [])
        record["type"] = "file_change"
        record["body"] = "修改文件：" + ", ".join(
            row.get("path", "?") for row in changes if isinstance(row, dict)
        )
    elif event_type in ("error", "turn.failed"):
        record["body"] = event.get("message") or event.get("error") or text
    elif event_type not in (
        "thread.started", "turn.started", "turn.completed", "item.started",
        "item.updated", "item.completed", "item.failed", "raw_response_item",
    ):
        record["body"] = f"未知 Codex 事件 {event_type}；原始记录：{text}"
        record["level"] = "warning"
    else:
        record["body"] = event.get("message") or event_type
    return record


class EventAdapter:
    """Adds stable event context and links completed command output to its start."""

    def __init__(self):
        self.commands = {}

    def codex(self, raw, *, task, path, seq):
        record = normalize_jsonl(raw, source="codex", task=task, path=path, seq=seq)
        command_id = record.get("command_id")
        if record.get("type") == "command" and command_id:
            if record.get("command"):
                self.commands[command_id] = record["command"]
            elif command_id in self.commands:
                command = self.commands[command_id]
                record["command"] = command
                record["body"] = f"命令 {command} 输出/结束\n{record['body']}"
        return record


def normalize_text(raw: bytes, *, source: str, task: str, path: Path, seq: int) -> dict:
    text = sanitize_terminal(decode_line(raw))
    timestamp = None
    match = _TIME.match(text)
    if match:
        candidate = match.group(1)
        try:
            timestamp = _dt.datetime.fromisoformat(candidate).isoformat()
        except ValueError:
            timestamp = None
    level = "error" if re.search(r"\b(error|failed|traceback|exception|fatal|oom)\b|out of memory", text, re.I) else "info"
    return {
        "occurred_at": timestamp,
        "read_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        "sequence": seq,
        "source": source,
        "task": task,
        "experiment": None,
        "attempt": None,
        "session": None,
        "stage": path.stem if path.stem in ("train", "evaluate", "worker") else None,
        "type": "scheduler_status" if source == "scheduler" else "process_output",
        "level": level,
        "body": text,
        "raw_ref": str(path),
        "raw": text,
    }


def format_record(record: dict, *, color: str = "never", raw: bool = False, limit: int = 6000) -> str:
    body = record.get("raw", "") if raw else str(record.get("body", ""))
    body = sanitize_terminal(body)
    if not raw and len(body) > limit and (
        record.get("source") in ("train", "evaluate", "worker")
        or record.get("stage") in ("train", "evaluate")
    ):
        omitted = len(body) - limit
        body = body[:limit] + f"\n[…省略 {omitted} 字符；完整内容见 {record.get('raw_ref')}，使用 --raw 查看]"
    occurred = record.get("occurred_at") or "发生时间未知"
    prefix = f"[{occurred} | {record.get('source')} | {record.get('type')} | {record.get('level')}] "
    rendered = prefix + body
    if color == "always":
        code = "31" if record.get("level") == "error" else "36" if record.get("source") == "codex" else "0"
        rendered = f"\x1b[{code}m{rendered}\x1b[0m"
    return rendered

