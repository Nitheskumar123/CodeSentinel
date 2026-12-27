import pytest
pytest.importorskip("tree_sitter_java")

from app.chunker import AstChunker


def java(n: int) -> str:
    body = "\n".join(f"        total += {i};" for i in range(n))
    return f"""package com.x;

import java.util.List;

public class Demo {{
    private int a = 1;

    public int small() {{
        return a;
    }}

    public int big() {{
        int total = 0;
{body}
        return total;
    }}
}}
"""


def test_chunks_cover_whole_file_without_gaps():
    content = java(0)
    spans = sorted((c.start_line, c.end_line) for c in AstChunker(2000, 50).chunk("Demo.java", content))
    assert spans[0][0] == 1 and spans[-1][1] == len(content.split("\n"))
    assert all(b[0] == a[1] + 1 for a, b in zip(spans, spans[1:]))


def test_big_method_is_split_into_pieces_with_one_unit():
    content = java(300)
    chunks = AstChunker(1500, 50).chunk("Demo.java", content)
    pieces = [c for c in chunks if c.unit]
    assert len(pieces) > 1 and len({c.unit for c in pieces}) == 1
    spans = sorted((c.start_line, c.end_line) for c in chunks)
    assert all(b[0] == a[1] + 1 for a, b in zip(spans, spans[1:]))


def test_method_name_is_in_the_chunk_header():
    chunks = AstChunker(2000, 10).chunk("Demo.java", java(0))
    assert any("Demo.small" in c.text.split("\n")[2] for c in chunks)
