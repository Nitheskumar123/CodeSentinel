"""
Renderers for TraceTree → human-readable output (Phase 6).
"""
from __future__ import annotations

from app.callgraph.tracer import TraceNode, TraceTree

_LINK_ICONS = {
    "call": "→",
    "http": "🌐",
    "message": "📨",
    "root": "★",
}


def render_markdown(tree: TraceTree, max_depth: int = 10) -> str:
    lines: list[str] = []
    root = tree.root
    lines.append(
        f"## Caller trace: {root.owner}#{root.method}"
        + (f"  *(repo: {root.repo})*" if root.repo else "")
    )
    lines.append("")

    def walk(node: TraceNode, indent: int) -> None:
        if indent > max_depth:
            lines.append("  " * indent + "*(depth limit)*")
            return
        icon = _LINK_ICONS.get(node.link_type, "→")
        loc = f"{node.file}:{node.line}" if node.file else ""
        repo_tag = f"[{node.repo}]" if node.repo else ""
        lines.append(
            f"{'  ' * indent}- {icon} **{node.owner}#{node.method}** "
            f"{repo_tag} {loc}"
        )
        for child in node.children:
            walk(child, indent + 1)

    if not root.children:
        lines.append("*No callers found.*")
    else:
        for child in root.children:
            walk(child, 0)

    if tree.truncated:
        lines.append(
            f"\n> ⚠️ Graph truncated at {tree.total_nodes} nodes "
            "(depth or size limit reached)."
        )
    lines.append(f"\n*Total nodes: {tree.total_nodes}*")
    return "\n".join(lines)


def render_mermaid(tree: TraceTree, max_depth: int = 8) -> str:
    lines = ["flowchart TD"]
    node_ids: dict[str, str] = {}
    counter = [0]

    def nid(node: TraceNode) -> str:
        k = node.key
        if k not in node_ids:
            counter[0] += 1
            node_ids[k] = f"N{counter[0]}"
        return node_ids[k]

    def label(node: TraceNode) -> str:
        repo = f"\\n[{node.repo}]" if node.repo else ""
        return f'"{node.owner}#{node.method}{repo}"'

    def walk(parent: TraceNode, node: TraceNode, depth: int) -> None:
        if depth > max_depth:
            return
        pid = nid(parent)
        cid = nid(node)
        arrow = {
            "call": "-->",
            "http": "-.->",
            "message": "==>",
        }.get(node.link_type, "-->")
        lines.append(f"    {cid}[{label(node)}] {arrow} {pid}[{label(parent)}]")
        for child in node.children:
            walk(node, child, depth + 1)

    root = tree.root
    for child in root.children:
        walk(root, child, 1)

    return "\n".join(lines)
