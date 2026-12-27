from app.error_detector import ErrorDetector, merge_errors
from app.models import PodLogs

HEADER = ("2026-10-14T10:00:05.123Z ERROR 1 --- [order-service] [nio-8081-exec-2] "
          "o.a.c.c.C.[dispatcherServlet] : Servlet.service() threw exception")
INFO = ("2026-10-14T10:00:00.000Z  INFO 1 --- [order-service] [nio-8081-exec-1] "
        "c.e.o.service.OrderService : Fetching all orders")


def npe(line: int = 38) -> str:
    return "\n".join([
        HEADER,
        'java.lang.NullPointerException: Cannot invoke "Order.getPrice()" because "order" is null',
        f"\tat com.example.orderservice.service.OrderService.calculateTotal(OrderService.java:{line})",
        "\tat com.example.orderservice.controller.OrderController.getTotal(OrderController.java:30)",
        "\tat org.springframework.web.servlet.FrameworkServlet.service(FrameworkServlet.java:883)",
        "\tat java.base/java.lang.Thread.run(Thread.java:840)",
    ])


def logs(text, pod="order-service-abc", label="order-service"):
    return PodLogs(pod=pod, container="order-service", repo_label=label,
                   image="order-service:1.1", text=text)


def test_info_lines_are_ignored():
    assert ErrorDetector().detect(logs(INFO + "\n" + INFO)) == []


def test_stack_trace_becomes_one_compact_error():
    errors = ErrorDetector().detect(logs("\n".join([INFO, npe(), INFO])))
    assert len(errors) == 1
    e = errors[0]
    assert e.exception.endswith("NullPointerException")
    assert e.top_frame.endswith("OrderService.calculateTotal")
    assert e.classes == ["OrderService", "OrderController"]
    assert "FrameworkServlet" not in e.text and "omitted" in e.text
    assert "Fetching all orders" not in e.text


def test_repeated_error_is_merged_with_count():
    errors = ErrorDetector().detect(logs("\n".join([npe(), INFO, npe(), npe()])))
    assert len(errors) == 1 and errors[0].count == 3


def test_fingerprint_ignores_line_numbers():
    a = ErrorDetector().detect(logs(npe(38)))[0]
    b = ErrorDetector().detect(logs(npe(41)))[0]
    assert a.fingerprint == b.fingerprint


def test_different_exception_gives_different_fingerprint():
    other = npe().replace("java.lang.NullPointerException", "java.lang.ArithmeticException")
    assert (ErrorDetector().detect(logs(npe()))[0].fingerprint
            != ErrorDetector().detect(logs(other))[0].fingerprint)


def test_same_error_on_two_replicas_merges():
    a = ErrorDetector().detect(logs(npe(), pod="pod-1"))
    b = ErrorDetector().detect(logs(npe(), pod="pod-2"))
    merged = merge_errors(a + b)
    assert len(merged) == 1 and merged[0].count == 2 and merged[0].pods == ["pod-1", "pod-2"]


def test_unprefixed_stack_trace_is_detected():
    text = "java.lang.IllegalStateException: boom\n\tat com.x.Y.z(Y.java:3)"
    errors = ErrorDetector().detect(logs(text, label=""))
    assert len(errors) == 1 and errors[0].top_frame == "com.x.Y.z"
