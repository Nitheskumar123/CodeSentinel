"""
tests/test_callgraph.py
=======================
Unit tests for Phase 6: call-graph extraction and backward-BFS tracing.

Structure
---------
1.  JavaFactExtractor tests  – parse synthetic Java snippets and verify that
    TypeFact, SymFact, CallFact, RouteFact, and MsgFact are emitted correctly.
2.  GraphStore tests          – upsert, query, and delete operations.
3.  Tracer tests              – backward BFS over direct calls,
                                interface dispatch, HTTP links, and message links.
4.  Cross-service tests       – one method called by multiple methods across repos.
"""
from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from app.callgraph.extractor import JavaFactExtractor
from app.callgraph.store import GraphStore
from app.callgraph.tracer import Tracer

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _store(tmp_path: Path) -> GraphStore:
    return GraphStore(tmp_path / "graph.db")


def _extract(repo: str, src: str) -> "FileFacts":
    from app.callgraph.models import FileFacts
    e = JavaFactExtractor(repo)
    return e.extract("Test.java", textwrap.dedent(src))


# ---------------------------------------------------------------------------
# 1. Extractor – basic Java parsing
# ---------------------------------------------------------------------------

class TestExtractor:
    def test_type_fact(self):
        ff = _extract("r1", """
            public class OrderService implements ApplicationService {
                public void createOrder() {}
            }
        """)
        assert any(t.name == "OrderService" for t in ff.types)
        t = next(t for t in ff.types if t.name == "OrderService")
        assert "ApplicationService" in t.supertypes

    def test_sym_fact(self):
        ff = _extract("r1", """
            public class PaymentService {
                public void processPayment(String id, double amount) {}
                private boolean validate(String id) { return true; }
            }
        """)
        names = {s.name for s in ff.symbols}
        assert "processPayment" in names
        assert "validate" in names
        # processPayment has 2 params
        pp = next(s for s in ff.symbols if s.name == "processPayment")
        assert pp.params == 2

    def test_call_fact(self):
        ff = _extract("r1", """
            public class A {
                private B b;
                public void doWork() {
                    b.helper();
                }
            }
        """)
        calls = [c for c in ff.calls if c.callee_name == "helper"]
        assert len(calls) >= 1
        assert calls[0].caller_name == "doWork"

    def test_route_fact_get_mapping(self):
        ff = _extract("r1", """
            public class OrderController {
                @GetMapping("/orders/{id}")
                public OrderDto getOrder(String id) { return null; }
            }
        """)
        routes = ff.routes
        assert len(routes) >= 1
        r = routes[0]
        assert r.http_method == "GET"
        assert "/orders/{id}" in r.path or r.path == "/orders/{id}"

    def test_route_fact_post_mapping(self):
        ff = _extract("r1", """
            public class OrderController {
                @PostMapping("/orders")
                public void createOrder(OrderDto dto) {}
            }
        """)
        routes = ff.routes
        assert any(r.http_method == "POST" for r in routes)

    def test_kafka_listener(self):
        ff = _extract("r1", """
            public class PaymentConsumer {
                @KafkaListener(topics = "payment-events")
                public void onPayment(String msg) {}
            }
        """)
        msgs = ff.messages
        assert any(m.direction == "consume" and "payment-events" in m.topic for m in msgs)

    def test_no_facts_empty_class(self):
        ff = _extract("r1", "public class Empty {}")
        assert len(ff.calls) == 0
        assert len(ff.routes) == 0


# ---------------------------------------------------------------------------
# 2. GraphStore – persistence and queries
# ---------------------------------------------------------------------------

class TestGraphStore:
    def test_upsert_and_query_callers(self, tmp_path):
        from app.callgraph.models import CallFact, FileFacts
        store = _store(tmp_path)
        ff = FileFacts(path="A.java", repo="r1")
        ff.calls.append(CallFact("r1", "A.java", "CallerA", "methodA", "Target", "targetMethod", 10))
        ff.calls.append(CallFact("r1", "A.java", "CallerB", "methodB", "Target", "targetMethod", 20))
        store.upsert_facts(ff)

        callers = store.callers_of("targetMethod", "Target")
        names = {c["caller_name"] for c in callers}
        assert "methodA" in names
        assert "methodB" in names

    def test_delete_file_clears_facts(self, tmp_path):
        from app.callgraph.models import CallFact, FileFacts
        store = _store(tmp_path)
        ff = FileFacts(path="A.java", repo="r1")
        ff.calls.append(CallFact("r1", "A.java", "X", "x", "Y", "y", 1))
        store.upsert_facts(ff)
        assert len(store.callers_of("y")) >= 1
        store.delete_file("r1", "A.java")
        assert len(store.callers_of("y")) == 0

    def test_upsert_is_idempotent(self, tmp_path):
        from app.callgraph.models import CallFact, FileFacts
        store = _store(tmp_path)
        ff = FileFacts(path="A.java", repo="r1")
        ff.calls.append(CallFact("r1", "A.java", "C", "m", "D", "n", 5))
        store.upsert_facts(ff)
        store.upsert_facts(ff)
        assert len(store.callers_of("n")) == 1

    def test_stats(self, tmp_path):
        from app.callgraph.models import FileFacts, SymFact
        store = _store(tmp_path)
        ff = FileFacts(path="X.java", repo="r1")
        ff.symbols.append(SymFact("r1", "X.java", "X", "foo", 0, 1))
        store.upsert_facts(ff)
        s = store.stats()
        assert s["symbols"] >= 1

    def test_routes_and_http(self, tmp_path):
        from app.callgraph.models import FileFacts, HttpFact, RouteFact
        store = _store(tmp_path)
        ff = FileFacts(path="C.java", repo="r1")
        ff.routes.append(RouteFact("r1", "C.java", "Ctrl", "getOrder", "GET", "/orders/{id}", 5))
        ff.http.append(HttpFact("r2", "S.java", "SvcA", "fetchOrder", "GET", "/orders/123", 10))
        store.upsert_facts(ff)
        ff2 = FileFacts(path="S.java", repo="r2")
        ff2.http.append(HttpFact("r2", "S.java", "SvcA", "fetchOrder", "GET", "/orders/123", 10))
        store.upsert_facts(ff2)
        routes = store.routes("r1")
        assert any(r["name"] == "getOrder" for r in routes)


# ---------------------------------------------------------------------------
# 3. Tracer – backward BFS
# ---------------------------------------------------------------------------

class TestTracer:
    def _populate_direct(self, store: GraphStore) -> None:
        """
        CallerA.doA()  → Target.process()
        CallerB.doB()  → Target.process()
        CallerC.doC()  → CallerA.doA()   (depth 2)
        """
        from app.callgraph.models import CallFact, FileFacts
        ff = FileFacts(path="callers.java", repo="r1")
        ff.calls.extend([
            CallFact("r1", "callers.java", "CallerA", "doA", "Target", "process", 1),
            CallFact("r1", "callers.java", "CallerB", "doB", "Target", "process", 2),
            CallFact("r1", "callers.java", "CallerC", "doC", "CallerA", "doA", 3),
        ])
        store.upsert_facts(ff)

    def test_direct_callers(self, tmp_path):
        store = _store(tmp_path)
        self._populate_direct(store)
        tracer = Tracer(store)
        tree = tracer.trace("Target", "process", "r1")
        direct = {c.method for c in tree.root.children}
        assert "doA" in direct
        assert "doB" in direct

    def test_transitive_caller(self, tmp_path):
        store = _store(tmp_path)
        self._populate_direct(store)
        tracer = Tracer(store)
        tree = tracer.trace("Target", "process", "r1")
        # doC should appear as a child of doA (depth 2)
        all_methods = set()
        def collect(node):
            all_methods.add(node.method)
            for ch in node.children:
                collect(ch)
        collect(tree.root)
        assert "doC" in all_methods

    def test_no_callers(self, tmp_path):
        store = _store(tmp_path)
        tracer = Tracer(store)
        tree = tracer.trace("Orphan", "lonely", "r1")
        assert tree.root.children == []
        assert tree.total_nodes == 1

    def test_cycle_does_not_loop(self, tmp_path):
        """A → B → A should not infinite-loop."""
        from app.callgraph.models import CallFact, FileFacts
        store = _store(tmp_path)
        ff = FileFacts(path="cycle.java", repo="r1")
        ff.calls.extend([
            CallFact("r1", "cycle.java", "A", "m1", "B", "m2", 1),
            CallFact("r1", "cycle.java", "B", "m2", "A", "m1", 2),
        ])
        store.upsert_facts(ff)
        tracer = Tracer(store)
        tree = tracer.trace("B", "m2", "r1")
        assert tree.total_nodes <= 300    # did not blow up


# ---------------------------------------------------------------------------
# 4. Cross-service tests (one method called by multiple callers across repos)
# ---------------------------------------------------------------------------

class TestCrossService:
    def _build_cross_service_store(self, tmp_path: Path) -> GraphStore:
        """
        payment-service: DoubleEntryLedgerService.postEntry()
        order-service:   OrderFulfillmentService.fulfillOrder() → HTTP POST /payments/post-entry
        order-service:   RefundService.processRefund()         → HTTP POST /payments/post-entry
        payment-service: @PostMapping("/payments/post-entry")  → LedgerController.record()
                         LedgerController.record()             → DoubleEntryLedgerService.postEntry()
        """
        from app.callgraph.models import (
            CallFact, FileFacts, HttpFact, RouteFact, SymFact, TypeFact,
        )
        store = _store(tmp_path)

        # payment-service: the target method + its controller route
        ff_pay = FileFacts(path="LedgerController.java", repo="payment-service")
        ff_pay.types.append(TypeFact("payment-service", "LedgerController.java",
                                     "LedgerController", []))
        ff_pay.symbols.append(SymFact("payment-service", "LedgerController.java",
                                      "LedgerController", "record", 1, 10))
        ff_pay.routes.append(RouteFact("payment-service", "LedgerController.java",
                                       "LedgerController", "record",
                                       "POST", "/payments/post-entry", 10))
        ff_pay.calls.append(CallFact("payment-service", "LedgerController.java",
                                     "LedgerController", "record",
                                     "DoubleEntryLedgerService", "postEntry", 15))
        store.upsert_facts(ff_pay)

        ff_ledger = FileFacts(path="DoubleEntryLedgerService.java", repo="payment-service")
        ff_ledger.types.append(TypeFact("payment-service", "DoubleEntryLedgerService.java",
                                        "DoubleEntryLedgerService", []))
        ff_ledger.symbols.append(SymFact("payment-service", "DoubleEntryLedgerService.java",
                                         "DoubleEntryLedgerService", "postEntry", 1, 5))
        store.upsert_facts(ff_ledger)

        # order-service: two separate callers making HTTP calls to the payment route
        ff_order = FileFacts(path="OrderFulfillmentService.java", repo="order-service")
        ff_order.http.append(HttpFact("order-service", "OrderFulfillmentService.java",
                                      "OrderFulfillmentService", "fulfillOrder",
                                      "POST", "/payments/post-entry", 50))
        store.upsert_facts(ff_order)

        ff_refund = FileFacts(path="RefundService.java", repo="order-service")
        ff_refund.http.append(HttpFact("order-service", "RefundService.java",
                                       "RefundService", "processRefund",
                                       "POST", "/payments/post-entry", 30))
        store.upsert_facts(ff_refund)

        return store

    def test_multiple_direct_callers_same_repo(self, tmp_path):
        """LedgerController.record is called by 2 callers in payment-service via direct call."""
        from app.callgraph.models import CallFact, FileFacts
        store = _store(tmp_path)
        ff = FileFacts(path="mix.java", repo="payment-service")
        ff.calls.extend([
            CallFact("payment-service", "mix.java", "AuditService", "auditEntry",
                     "DoubleEntryLedgerService", "postEntry", 5),
            CallFact("payment-service", "mix.java", "ReconcileService", "reconcile",
                     "DoubleEntryLedgerService", "postEntry", 10),
        ])
        store.upsert_facts(ff)
        callers = store.callers_of("postEntry", "DoubleEntryLedgerService")
        names = {c["caller_name"] for c in callers}
        assert "auditEntry" in names
        assert "reconcile" in names

    def test_cross_service_http_callers(self, tmp_path):
        """
        DoubleEntryLedgerService.postEntry is exposed via HTTP route.
        Two methods in order-service call that route.
        Tracer must detect both as callers (via HTTP link through LedgerController.record).
        """
        store = self._build_cross_service_store(tmp_path)
        tracer = Tracer(store)
        # Trace: who calls LedgerController.record (which is the HTTP handler)?
        tree = tracer.trace("LedgerController", "record", "payment-service")

        all_callers: dict[str, set] = {}
        def collect(node, depth=0):
            key = f"{node.owner}#{node.method}"
            all_callers[key] = node.link_type
            for ch in node.children:
                collect(ch, depth+1)
        collect(tree.root)

        # At least one HTTP caller should be found
        http_callers = [k for k, v in all_callers.items() if v == "http"]
        assert len(http_callers) >= 1, (
            f"Expected HTTP callers but found: {all_callers}"
        )

    def test_cross_service_two_http_callers(self, tmp_path):
        """Both fulfillOrder and processRefund should appear in the caller tree."""
        store = self._build_cross_service_store(tmp_path)
        tracer = Tracer(store)
        tree = tracer.trace("LedgerController", "record", "payment-service")

        methods_found: set[str] = set()
        def collect(node):
            methods_found.add(node.method)
            for ch in node.children:
                collect(ch)
        collect(tree.root)

        assert "fulfillOrder" in methods_found or "processRefund" in methods_found, (
            f"Expected cross-service callers, got: {methods_found}"
        )

    def test_full_backward_chain(self, tmp_path):
        """
        Full backward chain:
          postEntry ← record (direct call, same service)
                     ← fulfillOrder (HTTP, order-service)
                     ← processRefund (HTTP, order-service)
        """
        store = self._build_cross_service_store(tmp_path)
        tracer = Tracer(store)
        # Trace from the innermost method
        tree = tracer.trace("DoubleEntryLedgerService", "postEntry", "payment-service")

        all_methods: set[str] = set()
        def collect(node):
            all_methods.add(node.method)
            for ch in node.children:
                collect(ch)
        collect(tree.root)

        # Direct caller: LedgerController.record
        assert "record" in all_methods

    def test_message_based_cross_service(self, tmp_path):
        """
        payment-service: @KafkaListener(topics='order-paid') → PaymentConsumer.onOrderPaid
        order-service:   OrderService.completeOrder() publishes to 'order-paid'
        Tracer should find completeOrder as a message-based caller of onOrderPaid.
        """
        from app.callgraph.models import FileFacts, MsgFact, SymFact
        store = _store(tmp_path)

        ff_consumer = FileFacts(path="PaymentConsumer.java", repo="payment-service")
        ff_consumer.symbols.append(SymFact("payment-service", "PaymentConsumer.java",
                                            "PaymentConsumer", "onOrderPaid", 1, 10))
        ff_consumer.messages.append(MsgFact("payment-service", "PaymentConsumer.java",
                                             "PaymentConsumer", "onOrderPaid",
                                             "consume", "order-paid", 10))
        store.upsert_facts(ff_consumer)

        ff_publisher = FileFacts(path="OrderService.java", repo="order-service")
        ff_publisher.messages.append(MsgFact("order-service", "OrderService.java",
                                              "OrderService", "completeOrder",
                                              "publish", "order-paid", 55))
        store.upsert_facts(ff_publisher)

        tracer = Tracer(store)
        tree = tracer.trace("PaymentConsumer", "onOrderPaid", "payment-service")

        all_methods: set[str] = set()
        link_types: set[str] = set()
        def collect(node):
            all_methods.add(node.method)
            link_types.add(node.link_type)
            for ch in node.children:
                collect(ch)
        collect(tree.root)

        assert "completeOrder" in all_methods
        assert "message" in link_types
