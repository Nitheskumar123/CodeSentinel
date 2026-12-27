import hashlib
import re

from app.models import DetectedError, PodLogs
from app.stack_trace import FRAME_RE, FRAMEWORK_PREFIXES, ParsedError, parse_stack_trace

_START_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}")           # a new log record
_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?)")
_LEVEL_RE = re.compile(r"^\S+\s+(TRACE|DEBUG|INFO|WARN|ERROR|FATAL)\b")
_STACK_LINE_RE = re.compile(r"^\s+at\s+\S+\(", re.M)
_EXC_RE = re.compile(r"\b(?:[a-zA-Z_]\w*\.)+[A-Z]\w*(?:Exception|Error)\b")


def split_records(text: str) -> list[list[str]]:
    """A record = one timestamped line plus its continuation lines (the stack trace)."""
    records: list[list[str]] = []
    current: list[str] = []
    for line in text.splitlines():
        if _START_RE.match(line):
            if current:
                records.append(current)
            current = [line]
        elif line.strip():
            current.append(line)
    if current:
        records.append(current)
    return records


def compact(text: str, max_chars: int) -> str:
    """Drop Spring/Tomcat/JDK frames: the LLM only needs your code's frames."""
    out, skipped = [], 0
    for line in text.splitlines():
        m = FRAME_RE.search(line)
        if m and m.group(1).startswith(FRAMEWORK_PREFIXES):
            skipped += 1
            continue
        if skipped:
            out.append(f"\t... {skipped} framework frames omitted")
            skipped = 0
        out.append(line)
    if skipped:
        out.append(f"\t... {skipped} framework frames omitted")
    return "\n".join(out)[:max_chars]


def make_fingerprint(parsed: ParsedError, first_line: str) -> str:
    """exception type + top frame of your code. Line numbers are excluded on purpose,
    so an edit that shifts lines does not turn a known error into a 'new' one."""
    if parsed.frames:
        f = parsed.frames[0]
        where = f"{f.class_name}.{f.method}"
    else:
        message = parsed.message or first_line.split(" : ", 1)[-1]
        where = re.sub(r"\d+", "N", message)[:120]
    key = f"{parsed.exception or 'unknown'}|{where}"
    return hashlib.sha1(key.encode()).hexdigest()[:16]


def merge_errors(errors: list[DetectedError]) -> list[DetectedError]:
    merged: dict[tuple[str, str], DetectedError] = {}
    for e in errors:
        key = (e.repo_label, e.fingerprint)
        if key in merged:
            m = merged[key]
            m.count += e.count
            m.last_seen = max(m.last_seen, e.last_seen)
            m.pods += [p for p in e.pods if p not in m.pods]
        else:
            merged[key] = e
    return sorted(merged.values(), key=lambda e: -e.count)       # most frequent first


class ErrorDetector:
    def __init__(self, max_chars: int = 3000):
        self._max = max_chars

    def detect(self, logs: PodLogs) -> list[DetectedError]:
        found = []
        for lines in split_records(logs.text):
            text = "\n".join(lines)
            if self._is_error(lines[0], text):
                found.append(self._build(logs, lines[0], text))
        return merge_errors(found)

    @staticmethod
    def _is_error(first_line: str, text: str) -> bool:
        m = _LEVEL_RE.match(first_line)
        level = m.group(1) if m else ""
        if level in ("ERROR", "FATAL"):
            return True
        if level == "":                                           # no log prefix: need a real stack trace
            return bool(_EXC_RE.search(text) and _STACK_LINE_RE.search(text))
        return False                                              # INFO / WARN / DEBUG are ignored

    def _build(self, logs: PodLogs, first_line: str, text: str) -> DetectedError:
        parsed = parse_stack_trace(text)
        top = parsed.frames[0] if parsed.frames else None
        classes = list(dict.fromkeys(f.class_name.split("$")[0].rsplit(".", 1)[-1] for f in parsed.frames))
        ts = _TS_RE.match(first_line)
        return DetectedError(
            pod=logs.pod, container=logs.container, repo_label=logs.repo_label, image=logs.image,
            last_seen=ts.group(1) if ts else "",
            exception=parsed.exception, message=parsed.message,
            top_frame=f"{top.class_name}.{top.method}" if top else "",
            classes=classes, fingerprint=make_fingerprint(parsed, first_line),
            text=compact(text, self._max), pods=[logs.pod],
        )
