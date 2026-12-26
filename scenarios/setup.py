"""A fictitious shop on ACI. One shopping agent pays, one support agent refunds."""

from pathlib import Path

import gravit_verifier
from safr_gravit.audit import AuditLog, Witness
from safr_gravit.gateway import Gateway, Mandate
from safr_gravit.store import Store

from gravit_aci import testkeys as k
from gravit_aci.mcp_guard import Guard
from gravit_aci.module import PaymentModule, account_of, instrument_fields
from gravit_aci.opp import FakeOpp, payment_lookup
from gravit_aci.webhook import Observer

BINDINGS = Path(gravit_verifier.__file__).resolve().parent.parent / "bindings"  # of the installed verifier tag
T0 = "2026-12-26T09:00:00Z"
SHOP = "EXAMPLE-SHOP"
ENTITY = "e" * 32
WALLET_TOKEN = {"paymentBrand": "GOOGLEPAY", "googlePay.paymentToken": "TEST"}
CARD = {"registrationId": "c" * 32}

PAY = Mandate(mandate_id="shopper-42", version="1", issuer=k.OPERATORS["wallet-mandates"], event_liveness_seconds=None,
              allowed_agents=["shopping-agent"], allowed_actions=["payment"], currency="EUR", max_amount=50_000,
              escalate_above=20_000, aggregate_limit=30_000, aggregate_window_seconds=86_400, allowed_counterparties=[SHOP],
              allowed_accounts=["wallet:GOOGLEPAY", account_of(CARD)],
              required_checks=["consent", "offer"], observe_new_counterparty=False)
REFUND = Mandate(mandate_id="refund-desk", version="1", issuer=k.OPERATORS["shop-mandates"], event_liveness_seconds=None,
                 allowed_agents=["support-agent"], allowed_actions=["perform_refund", "perform_reversal"], currency="EUR",
                 max_amount=50_000, escalate_above=10_000, aggregate_limit=30_000, aggregate_window_seconds=86_400,
                 allowed_counterparties=[SHOP], allowed_accounts=[ENTITY], required_checks=["goods_returned"], observe_new_counterparty=False)

PAY_CHECKS = {"consent": ["wallet", "credential-provider"], "offer": ["shop-catalogue", "price-witness"]}
REFUND_CHECKS = {"goods_returned": ["carrier", "shop-warehouse"]}


class World:
    def __init__(self, path=":memory:", upstream=None):
        self.opp = FakeOpp()
        self.witness = Witness(k.key("log-witness"), k.MERCHANT)
        self.log = AuditLog(self.witness, Store(path))
        agents = {a: k.pub(a) for a in ("shopping-agent", "support-agent")}
        self.gateway = Gateway(agents, {m.mandate_id: m for m in (PAY, REFUND)}, k.test_registry(), str(BINDINGS), self.log, k.CONTROL_GROUPS)
        approvers = {"duty-manager": k.pub("duty-manager")}
        self.module = PaymentModule(self.gateway, self.opp, {SHOP: ENTITY}, approvers)
        self.observer = Observer(self.gateway)
        self.tool_calls = []
        self.guard = Guard(self.gateway, upstream or self.fake_tool, payment_lookup(self.opp, ENTITY), SHOP, ENTITY, approvers)

    async def fake_tool(self, name, args):
        self.tool_calls.append((name, args))
        if name in ("get_transactions", "search_transactions"):
            return {"transactions": list(self.opp.payments.values())}
        op = {"perform_refund": "RF", "perform_reversal": "RV", "perform_capture": "CP"}[name]
        return self.opp("POST", f"/v1/payments/{args['referenceId']}", {"paymentType": op, **{x: args[x] for x in ("amount", "currency") if x in args}})

    def pay(self, eid, amount, at=T0, producers=PAY_CHECKS, results=None, checked_amount=None,
            instrument=WALLET_TOKEN, checked_instrument=None, sent_instrument=None, **kw):
        """`checked_...`: what the operators signed, if not this. `sent_instrument`: what is handed
        to the module, if not the instrument in the signed action."""
        action = {"type": "payment", "amount": amount, "currency": "EUR", "counterparty": SHOP, "order_sha3": "ab" * 32,
                  **instrument_fields(instrument)}
        env = k.envelope(eid, "shopping-agent", "shopper-42", action, ["consent", "offer"], **kw)
        asked = k.envelope(eid, "shopping-agent", "shopper-42", {**action, "amount": checked_amount or amount,
                                                                **instrument_fields(checked_instrument or instrument)}, ["consent", "offer"])
        return self.module.authorize(env, k.records(asked, producers, at, results), sent_instrument or instrument, at)

    def refund_call(self, eid, payment_id, amount, at=T0, producers=REFUND_CHECKS, tool="perform_refund", call_amount=None, **kw):
        """The arguments an agent sends to the guard."""
        action = {"type": tool, "amount": amount, "currency": "EUR", "counterparty": SHOP, "account": ENTITY, "reference": payment_id}
        env = k.envelope(eid, "support-agent", "refund-desk", action, ["goods_returned"], **kw)
        recs = {s: [r.__dict__ for r in v] for s, v in k.records(env, producers, at).items()}
        a = call_amount or amount
        return {"referenceId": payment_id, "amount": f"{a // 100}.{a % 100:02d}", "currency": "EUR", "gravit": {"envelope": env.__dict__, "records": recs}}

    def event(self, mandate, kind, at, **kw):
        out = self.gateway.receive_event(k.event(mandate, "wallet-mandates" if mandate == "shopper-42" else "shop-mandates", kind, at, **kw))
        assert out["accepted"], out
