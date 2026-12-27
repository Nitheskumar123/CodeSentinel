from app.chunker import LineChunker
from app.stack_trace import parse_stack_trace

SAMPLE = """2026-10-12 10:00:01 ERROR 1 --- [nio-8081-exec-1] dispatcherServlet : Servlet.service() threw exception
java.lang.NullPointerException: Cannot invoke "com.example.orderservice.model.Order.getPrice()" because "order" is null
\tat com.example.orderservice.service.OrderService.calculateTotal(OrderService.java:38) ~[classes/:1.0]
\tat com.example.orderservice.controller.OrderController.getTotal(OrderController.java:30)
\tat java.base/jdk.internal.reflect.DirectMethodHandleAccessor.invoke(DirectMethodHandleAccessor.java:103)
"""


def test_stack_trace_parsing():
    parsed = parse_stack_trace(SAMPLE)
    assert parsed.exception.endswith("NullPointerException")
    assert len(parsed.frames) == 2                       # JDK frame filtered out
    assert parsed.frames[0].method == "calculateTotal"
    assert parsed.frames[0].line == 38
    assert parsed.frames[0].source_suffix == "com/example/orderservice/service/OrderService.java"


def test_chunker_lines_and_overlap():
    content = "\n".join(f"line {i}" for i in range(1, 201))
    chunks = LineChunker(max_chars=200, overlap_lines=2).chunk("a/B.java", content)
    assert len(chunks) > 1
    assert chunks[0].start_line == 1
    assert chunks[1].start_line <= chunks[0].end_line     # overlap exists
    assert chunks[-1].end_line == 200                     # nothing lost