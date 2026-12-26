"""Payment module: decide, authorise (PA), decide again, capture (CP) or void (RV).

ACI separates the authorisation from the capture. The adapter uses the time
between them: a mandate that was suspended or revoked after the authorisation
stops the money before it moves.
"""

from typing import Any, Dict, List, Optional

from gravit_verifier import EvidenceRecord
from safr_gravit.gateway import Envelope, sha3

from .core import Core, is_payment_id
from .opp import Transport, to_amount

ACTION_FIELDS = {"type", "amount", "currency", "counterparty", "account", "instrument_sha3", "order_sha3"}
WALLETS = {"GOOGLEPAY": "googlePay.paymentToken", "APPLEPAY": "applePay.paymentToken"}


def account_of(instrument: Any) -> Optional[str]:
    """What is debited, as the mandate names it (`allowed_accounts`), or None if the
    instrument is not exactly one of the two known kinds.

    A stored card (`registrationId`) is named by the hash of its id. A wallet token is
    new for every payment, so the mandate can only name the wallet; that the token
    is the customer's is what the operators confirm, who sign `instrument_sha3`."""
    if not isinstance(instrument, dict) or not all(isinstance(v, str) and v for v in instrument.values()):
        return None
    if set(instrument) == {"registrationId"} and is_payment_id(instrument["registrationId"]):
        return "registration:" + sha3(instrument["registrationId"])
    brand = instrument.get("paymentBrand")
    if brand in WALLETS and set(instrument) == {"paymentBrand", WALLETS[brand]}:
        return "wallet:" + brand
    return None


def instrument_fields(instrument: Dict[str, str]) -> Dict[str, Any]:
    """The two members of the action that bind the instrument to the decision."""
    return {"account": account_of(instrument), "instrument_sha3": sha3(instrument)}


class PaymentModule(Core):
    def __init__(self, gateway, transport: Transport, merchants: Dict[str, str], approvers=None) -> None:
        """`merchants`: counterparty in the mandate -> ACI entityId that receives the money."""
        super().__init__(gateway, approvers)
        self.transport = transport
        self.merchants = merchants

    def authorize(self, env: Envelope, records: Dict[str, List[EvidenceRecord]], instrument: Dict[str, str],
                  now: str) -> Dict[str, Any]:
        problem = self.action_problem(env) or self.instrument_problem(env.action, instrument)
        if problem:
            return self.refuse(problem, env, now)
        d = self.decide(env, records, now)
        return d if d["status"] != "permitted" else self._authorize(d["decision"], instrument, now)

    def release(self, approval: Dict[str, Any], instrument: Dict[str, str], now: str) -> Dict[str, Any]:
        """Continue a held payment after a person approved it."""
        d = self.decision(approval.get("decision"))
        if d is None or d["envelope"]["action"].get("type") != "payment":
            return {"status": "denied", "reason": "not a held payment"}
        problem = self.instrument_problem(d["envelope"]["action"], instrument)  # before the approval is used up
        if problem:
            return {"status": "denied", "reason": problem}
        a = self.approve(approval, now)
        return a if a["status"] != "permitted" else self._authorize(a["decision"], instrument, now)

    @staticmethod
    def instrument_problem(action: Dict[str, Any], instrument: Any) -> Optional[str]:
        if account_of(instrument) is None:
            return "the payment instrument is not one stored card or one wallet token"
        if any(action.get(f) != v for f, v in instrument_fields(instrument).items()):
            return "the payment instrument is not the one in the signed action"
        return None

    def action_problem(self, env: Envelope) -> Optional[str]:
        a = env.action
        if not isinstance(a, dict) or set(a) != ACTION_FIELDS or a["type"] != "payment":
            return f"a payment action has exactly the fields {sorted(ACTION_FIELDS)}"
        if not isinstance(a["counterparty"], str) or a["counterparty"] not in self.merchants:
            return "no ACI entity is configured for this counterparty"
        if not isinstance(a["amount"], int) or isinstance(a["amount"], bool) or a["amount"] >= 10 ** 12:
            return "amount is not an integer in hundredths"
        return None

    def _authorize(self, decision: str, instrument: Dict[str, str], now: str) -> Dict[str, Any]:
        d = self.decision(decision)
        a = d["envelope"]["action"]
        op_id = f"gravit-{decision[:40]}-PA"
        request = {"operation_id": op_id, "op": "PA", "decision": decision, "amount": a["amount"], "currency": a["currency"],
                   "entity_id": self.merchants[a["counterparty"]], "reference": None}
        path, how = "/v1/payments", instrument
        if "registrationId" in instrument:
            path, how = f"/v1/registrations/{instrument['registrationId']}/payments", {}
        params = {**how, "entityId": request["entity_id"], "paymentType": "PA", "amount": to_amount(a["amount"]),
                  "currency": a["currency"], "merchantTransactionId": op_id,
                  "customParameters[SHOPPER_gravitDecision]": decision}  # visible to ACI's reports and risk rules

        def once() -> Optional[str]:
            if not self.may_run(decision):
                return "no permission for this decision"
            return "already sent to ACI" if any(r["operation_id"] == op_id for r in self.journal("aci-request")) else None
        return self.execute(request, lambda: self.transport("POST", path, params), now, once)

    def capture(self, decision: str, amount: int, now: str) -> Dict[str, Any]:
        """Capture all or part. If the mandate ended meanwhile, void the authorisation instead."""
        auth = next((r for r in self.journal("aci-request") if r["decision"] == decision and r["op"] == "PA"), None)
        done = self.result(auth["operation_id"]) if auth else None
        if done is None or done["status"] != "success":
            return {"status": "denied", "reason": "no successful authorisation for this decision"}
        to_amount(amount)  # raises for a wrong amount
        path = f"/v1/payments/{done['payment_id']}"
        d = self.decision(decision)

        def earlier(op: str) -> List[Dict[str, Any]]:
            """Every one that ACI did not definitely decline still counts."""
            return [r for r in self.journal("aci-request") if r["decision"] == decision and r["op"] == op
                    and (self.result(r["operation_id"]) or {}).get("status") != "declined"]

        # The mandate is asked in the same transaction that reserves the capture.
        ended: List[str] = []
        n = sum(1 for r in self.journal("aci-request") if r["decision"] == decision and r["op"] == "CP") + 1
        request = {"operation_id": f"gravit-{decision[:40]}-CP{n}", "op": "CP", "decision": decision, "amount": amount,
                   "currency": auth["currency"], "entity_id": auth["entity_id"], "reference": done["payment_id"]}

        def allowed() -> Optional[str]:
            if any(r["operation_id"] == request["operation_id"] for r in self.journal("aci-request")):
                return "another capture is running"
            if earlier("RV"):
                return "the authorisation was voided"
            problem = self.mandate_problem(d["mandate"]["mandate_id"], now)
            if problem:
                # Unknown (expired registry, no heartbeat) can pass: nothing is captured, nothing voided.
                if not problem.startswith("mandate is unknown"):
                    ended.append(problem)
                return problem
            if sum(r["amount"] for r in earlier("CP")) + amount > auth["amount"]:
                return "captures would exceed the authorised amount"
            return None
        params = {"entityId": auth["entity_id"], "paymentType": "CP", "amount": to_amount(amount), "currency": auth["currency"],
                  "merchantTransactionId": request["operation_id"]}
        out = self.execute(request, lambda: self.transport("POST", path, params), now, allowed)
        if not ended:
            return out
        void = {**request, "operation_id": f"gravit-{decision[:40]}-RV", "op": "RV", "amount": auth["amount"]}
        if earlier("CP"):
            return {**out, "void": "not possible: part of the amount was captured before"}
        v = self.execute(void, lambda: self.transport("POST", path, {"entityId": auth["entity_id"], "paymentType": "RV",
                                                                     "merchantTransactionId": void["operation_id"]}),
                         now, lambda: "already voided" if earlier("RV") else None)
        return {**out, "void": v["status"]}
