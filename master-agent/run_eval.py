import sys
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from app.factory import AgentFactory

QUESTIONS = [
    # ==================== ORDER-SERVICE (1 to 10) ====================
    (
        "order-service",
        "O1",
        "In BinPackingFulfillmentService, how does tryPlaceInBox generate candidate anchor points (x, y, z) inside a carton, how are rotational permutations evaluated, and in CarrierServiceType and calculateShippingQuotes, what are the exact dimensional weight divisors and fuel surcharge percentage?"
    ),
    (
        "order-service",
        "O2",
        "In InventoryAllocationService, how is the split-shipment penalty calculated when an order must be fulfilled across N warehouses, how does calculateHaversineDistanceKm compute Great-Circle distance, and what dispatch strategy is selected when multiple facilities hold partial inventory?"
    ),
    (
        "order-service",
        "O3",
        "In OrderAuditLedgerService and OrderEvent, what exact fields and separator are serialized in computeSha256() to compute the SHA-256 event hash, what is the genesis block hash constant GENESIS_PREVIOUS_HASH, and how does verifyOrderIntegrity detect a compromised ledger event?"
    ),
    (
        "order-service",
        "O4",
        "In OrderSagaOrchestrator, what are the sequential 7 execution steps of executeCheckoutSaga, and if a downstream failure occurs during inventory reservation or payment authorization, what exact compensating transactions are executed in the rollback catch block?"
    ),
    (
        "order-service",
        "O5",
        "In DemandForecastingService, what are the exact mathematical equations (level, trend, and forecast) and default smoothing coefficients (alpha and beta) used for Holt's linear trend forecasting, and how are the safety stock and reorder point (ROP) calculated from historical lead time and standard deviation?"
    ),
    (
        "order-service",
        "O6",
        "In B2BOrderService, CorporateAccount, and CreditTerms, what are the allowed payment terms (NET_30, NET_60, NET_90), how does early-payment discount calculation work, and what exact validation and execution steps occur in settlePurchaseOrder?"
    ),
    (
        "order-service",
        "O7",
        "In ReverseLogisticsService.createRmaRequest and ItemCondition, how does the 30-day window check qualify an RMA, what are the exact physical graded conditions (BRAND_NEW_SEALED, OPEN_BOX_LIKE_NEW, etc.) along with their restocking penalty percentages, and which conditions permit inventory replenishment?"
    ),
    (
        "order-service",
        "O8",
        "In PricingEngineService.calculateOrderPrice, how are SKU volume pricing tiers (PricingTier) evaluated against promotional spend rules (DiscountRule), how is coupon code redemption validated, and how does the engine ensure item discounts do not produce negative prices?"
    ),
    (
        "order-service",
        "O9",
        "In TaxJurisdiction and DiscountRuleRepository, what are the exact state, municipal, and digital goods tax rates configured for California (CA), New York (NY), Illinois (IL), and Delaware (DE), including any reduced rates for food or medical items?"
    ),
    (
        "order-service",
        "O10",
        "In InventoryStock and StockReservation, how is getNetAvailableQuantity() calculated, what are the four lifecycle states of a StockReservation, and what is the exact difference between commitReservation() versus releaseReservation() on inventory counts?"
    ),

    # ==================== PAYMENT-SERVICE (11 to 20) ====================
    (
        "payment-service",
        "P1",
        "In FraudEngineService and RiskScore, how is the composite risk score calculated, what are the exact percentage weights for each anomaly dimension, what are the numeric score levels (LOW, MODERATE, ELEVATED, HIGH, CRITICAL), and what conditions trigger an immediate DECLINE versus a CHALLENGE_3DS?"
    ),
    (
        "payment-service",
        "P2",
        "In SmartRoutingEngine, what exact consecutive failure count trips the circuit breaker, how long is the cooldown window, how does half-open state behave, and how does the engine select a fallback acquirer from RoutingRule when the primary acquirer is open?"
    ),
    (
        "payment-service",
        "P3",
        "In DoubleEntryLedgerService and JournalEntry, how is cryptographic SHA-256 hash chaining constructed across financial entries, what is the genesis block hash constant, what exact fields are hashed in computeHash(), and what invariant must hold between debits and credits for every posting?"
    ),
    (
        "payment-service",
        "P4",
        "In EscrowSettlementService and EscrowAgreement, what validation is performed on recipient split basis points and milestone percentages during contract creation, how is milestone disbursement computed, why does DISPUTED status lock releases, and what accounts are posted in the ledger upon milestone release?"
    ),
    (
        "payment-service",
        "P5",
        "In SubscriptionRecord and DunningState, what is the complete 7-step sequence of dunning states following successive billing failures, and how do they map to the subscription status (ACTIVE, PAST_DUE, PAUSED, CANCELED)?"
    ),
    (
        "payment-service",
        "P6",
        "In SubscriptionBillingService.calculateProrationCredit, what is the exact formula used to compute credit when a customer switches plans mid-cycle, and how are unused days versus remaining days calculated?"
    ),
    (
        "payment-service",
        "P7",
        "In DisputeResolutionService and DoubleEntryLedgerService, what is the statutory defense deadline for submitting evidence, what standard dispute fee is assessed, what initial payment status is required, and what exact double-entry ledger accounts are debited and credited when recordChargeback is called?"
    ),
    (
        "payment-service",
        "P8",
        "In WebhookDispatchService, what signing algorithm and formatting does it use to generate event signatures, what is the default signing secret constant, and what is the exact string payload that gets signed?"
    ),
    (
        "payment-service",
        "P9",
        "According to PaymentStatus.java, what are the allowed state transitions from INITIATED, AUTHORIZED, and CAPTURED, and which statuses are considered terminal?"
    ),
    (
        "payment-service",
        "P10",
        "In DoubleEntryLedgerService.recordPaymentCapture, what are the exact account IDs, posting directions (DEBIT/CREDIT), and amounts posted when a transaction of gross amount G with platform fee F is captured?"
    ),
]


def run():
    start_num = 1
    end_num = len(QUESTIONS)

    if len(sys.argv) == 2 and sys.argv[1].isdigit():
        start_num = int(sys.argv[1])
        end_num = start_num
    elif len(sys.argv) >= 3 and sys.argv[1].isdigit() and sys.argv[2].isdigit():
        start_num = int(sys.argv[1])
        end_num = int(sys.argv[2])

    print("================================================================================", flush=True)
    print(f"CodeSentinel Evaluation Suite: Running questions {start_num} to {end_num} of {len(QUESTIONS)}", flush=True)
    print("================================================================================\n", flush=True)

    master = AgentFactory().build_master()

    for idx in range(start_num - 1, end_num):
        expected_repo, q_id, q_text = QUESTIONS[idx]
        num = idx + 1
        print(f"\n{'=' * 80}", flush=True)
        print(f"[{num}/20] QUESTION {q_id} (Target Repo: {expected_repo})", flush=True)
        print(f"Query: {q_text}", flush=True)
        print(f"{'-' * 80}\n", flush=True)

        start_t = time.time()
        try:
            resp = master.chat(q_text)
            duration = time.time() - start_t
            repos = ", ".join(resp.route.repos) or "nobody"
            print(f"[routed to: {repos} | method: {resp.route.method} | duration: {duration:.2f}s]\n", flush=True)
            print(resp.answer, flush=True)
        except Exception as exc:
            print(f"ERROR: {exc}", flush=True)

        print(f"\n{'=' * 80}\n", flush=True)


if __name__ == "__main__":
    run()
