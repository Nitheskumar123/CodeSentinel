import re
from dataclasses import dataclass, field

CLASS = r"(?:[a-zA-Z_]\w*\.)+[A-Z]\w*(?:Exception|Error)"
LINE_START_RE = re.compile(rf"^(Caused by:\s*)?({CLASS})(?::\s*(.*))?$")
FRAME_RE = re.compile(r"at\s+(?:[\w.]+/)?([\w.$]+)\.([\w$<>]+)\(([\w$]+\.java):(\d+)\)")

FRAMEWORK_PREFIXES = (
    "java.", "javax.", "jakarta.", "jdk.", "sun.", "com.sun.",
    "org.springframework.", "org.apache.", "io.netty.", "ch.qos.",
)


@dataclass(frozen=True)
class Frame:
    class_name: str
    method: str
    file_name: str
    line: int

    @property
    def source_suffix(self) -> str:
        """com.example.orderservice.service.OrderService + OrderService.java
        becomes com/example/orderservice/service/OrderService.java"""
        outer = self.class_name.split("$")[0]
        pkg = outer.rsplit(".", 1)[0] if "." in outer else ""
        return f"{pkg.replace('.', '/')}/{self.file_name}" if pkg else self.file_name


@dataclass
class ParsedError:
    exception: str = ""
    message: str = ""
    frames: list[Frame] = field(default_factory=list)


def parse_stack_trace(text: str) -> ParsedError:
    exc, msg = "", ""
    for line in text.splitlines():
        m = LINE_START_RE.match(line.strip())
        if not m:
            continue
        # first exception wins, but a "Caused by:" (the root cause) overrides it
        if not exc or m.group(1):
            exc, msg = m.group(2), (m.group(3) or "")

    if not exc:
        m = re.search(CLASS, text)
        exc = m.group(0) if m else ""

    frames, seen = [], set()
    for m in FRAME_RE.finditer(text):
        class_name, method, file_name, line = m.group(1), m.group(2), m.group(3), int(m.group(4))
        if class_name.startswith(FRAMEWORK_PREFIXES):
            continue
        key = (class_name, method, line)
        if key in seen:
            continue
        seen.add(key)
        frames.append(Frame(class_name, method, file_name, line))

    return ParsedError(exception=exc, message=msg, frames=frames)