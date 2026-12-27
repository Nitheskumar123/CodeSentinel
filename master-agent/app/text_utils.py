import re

_CAMEL_SPLIT = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+(?:\.\d+)?")
_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}\b)")

STOP = frozenset(
    "a an the is are was were be of to in on for and or how what which when where why does do did "
    "it its this that these those with from by as at into than then there their exact exactly "
    "used use uses using under between versus vs per each any all both".split()
)


def split_identifier(name: str) -> list[str]:
    parts: list[str] = []
    for piece in name.split("_"):
        parts.extend(p for p in _CAMEL_SPLIT.split(piece) if p)
    return [p.lower() for p in parts]


def tokenize(text: str) -> list[str]:
    text = _THOUSANDS.sub("", text)  # 5,000 -> 5000
    out: list[str] = []
    for w in _WORD.findall(text):
        out.append(w.lower())
        if w[0].isdigit():
            if "." in w:
                trimmed = w.rstrip("0").rstrip(".")  # 139.0 -> 139
                if trimmed and trimmed != w:
                    out.append(trimmed)
            continue
        parts = split_identifier(w)
        if len(parts) > 1:
            out.extend(parts)
    return out


def query_tokens(text: str) -> list[str]:
    return [t for t in tokenize(text) if (t not in STOP and len(t) > 1) or t.isdigit()]
