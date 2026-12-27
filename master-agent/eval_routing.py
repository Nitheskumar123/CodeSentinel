import logging
from collections import Counter

from app.factory import AgentFactory
from eval_cases import CASES

O, P = "order-service", "payment-service"
VAGUE = [
    ("How is the shipping cost worked out for a package?", {O}),
    ("What happens to reserved stock when checkout fails?", {O}),
    ("How does the system decide which warehouse ships an order?", {O}),
    ("How are sales taxes applied for different states?", {O}),
    ("How do we forecast demand and decide when to reorder?", {O}),
    ("Which discounts can be combined on one order?", {O}),
    ("How are returned items inspected and refunded?", {O}),
    ("How does the system block risky card payments?", {P}),
    ("What happens when a customer's card keeps failing on a subscription?", {P}),
    ("How are customer disputes and chargebacks handled?", {P}),
    ("How is money split between sellers in an escrow?", {P}),
    ("How do we prove a webhook really came from us?", {P}),
    ("What accounting entries are made when a card is charged?", {P}),
    ("Which payment provider is chosen and what if it is down?", {P}),
    ("How does an order get paid for, end to end?", {O, P}),
]


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    master = AgentFactory().build_master()
    rows = [(c["q"], {c["repo"]}, "named") for c in CASES] + [(q, e, "vague") for q, e in VAGUE]
    methods, ok = Counter(), {"named": [0, 0], "vague": [0, 0]}
    print(f"{'kind':<6} {'result':<6} {'method':<14} routed -> reason")
    for q, expected, kind in rows:
        d = master.route(q)
        good = set(d.repos) == expected
        ok[kind][0] += good
        ok[kind][1] += 1
        methods[d.method] += 1
        print(f"{kind:<6} {'OK' if good else 'MISS':<6} {d.method:<14} {','.join(d.repos) or '-'}"
              + ("" if good else f"   expected {','.join(sorted(expected))} | {q[:60]} | {d.reason[:90]}"))
    print()
    for kind, (hit, total) in ok.items():
        print(f"{kind}: {hit}/{total} = {hit / total:.0%}")
    print("methods:", dict(methods), "| LLM calls used for routing:", methods.get("llm", 0))


if __name__ == "__main__":
    main()

