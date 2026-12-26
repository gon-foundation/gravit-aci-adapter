"""Gravit in front of ACI's MCP server.

ACI's Open Payment Platform MCP server lets an AI assistant capture, reverse,
refund, rebill and record chargebacks. Its documentation leaves the control to
the MCP client ("Configure MCP client approval policies for destructive tools").
The guard moves that control out of the agent's reach: the agent talks to the
guard, only the guard holds ACI's X-Token.

* reading tools pass;
* tools that move money need a signed envelope and independent evidence;
* a tool that the guard does not know does not exist for the agent.

ACI documents `referenceId` as the required argument. The names `amount` and
`currency` are ASSUMED: check them against tools/list of the test system
(`python -m gravit_aci.probe` does, read only). An argument the guard does not know is refused.
"""

from typing import Any, Awaitable, Callable, Dict, List, Optional

from gravit_verifier import EvidenceRecord
from safr_gravit.gateway import Envelope

from .core import Core, is_payment_id
from .opp import from_amount, to_amount

READ = {"get_transactions", "search_transactions"}
GATED = {"perform_capture": "CP", "perform_reversal": "RV", "perform_refund": "RF", "perform_rebill": "RB",
         "perform_chargeback": "CB", "perform_chargeback_reversal": "CR"}
ARGUMENTS = {"referenceId", "amount", "currency"}
ACTION_FIELDS = {"type", "amount", "currency", "counterparty", "account", "reference"}
ENVELOPE_FIELDS = {"envelope_id", "agent_id", "session_id", "mandate_id", "action", "action_trace", "context", "agent_signature"}
GRAVIT_SCHEMA = {"type": "object", "description": "Signed governance envelope and evidence records",
                 "properties": {"envelope": {"type": "object"}, "records": {"type": "object"}},
                 "required": ["envelope", "records"]}

Upstream = Callable[[str, Dict[str, Any]], Awaitable[Dict[str, Any]]]


class Guard(Core):
    def __init__(self, gateway, upstream: Upstream, lookup: Callable[[str], Dict[str, Any]], counterparty: str,
                 entity_id: str, approvers=None) -> None:
        """`lookup` reads the referenced payment from ACI, not from the agent."""
        super().__init__(gateway, approvers)
        self.upstream, self.lookup = upstream, lookup
        self.counterparty, self.entity_id = counterparty, entity_id

    def tools(self, upstream_tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """What the agent sees: known tools only; gated ones also ask for the envelope."""
        out = []
        for t in upstream_tools:
            if t["name"] in READ:
                out.append(t)
            elif t["name"] in GATED:
                schema = t.get("inputSchema") or {"type": "object"}
                out.append({**t, "inputSchema": {**schema, "properties": {**schema.get("properties", {}), "gravit": GRAVIT_SCHEMA},
                                                 "required": sorted({*schema.get("required", []), "gravit"})}})
        return out

    async def call(self, name: str, arguments: Dict[str, Any], now: str) -> Dict[str, Any]:
        if name in READ:
            return {"status": "passed", "content": await self.upstream(name, arguments)}
        if name not in GATED:
            return self.refuse(f"unknown tool {name!r}", None, now)
        args = dict(arguments)
        gravit = args.pop("gravit", None)
        try:
            if set(gravit["envelope"]) - ENVELOPE_FIELDS:
                raise ValueError
            env = Envelope(**gravit["envelope"])
            records = {k: [EvidenceRecord.from_json(r) for r in v] for k, v in gravit["records"].items()}
        except (TypeError, KeyError, ValueError, AttributeError):
            return self.refuse(f"{name} needs a signed envelope", None, now)
        problem = self.binding_problem(name, args, env)
        if problem:
            return self.refuse(problem, env, now)
        d = self.decide(env, records, now)
        return d if d["status"] != "permitted" else await self._forward(name, d["decision"], now)

    async def release(self, approval: Dict[str, Any], now: str) -> Dict[str, Any]:
        d = self.decision(approval.get("decision"))
        name = d["envelope"]["action"].get("type") if d else None
        if name not in GATED:
            return {"status": "denied", "reason": "not a held tool call"}
        a = self.approve(approval, now)
        return a if a["status"] != "permitted" else await self._forward(name, a["decision"], now)

    def binding_problem(self, name: str, args: Dict[str, Any], env: Envelope) -> Optional[str]:
        """The call must be the action that was signed, on a payment that ACI knows."""
        a = env.action
        if not isinstance(a, dict) or set(a) != ACTION_FIELDS:
            return f"the action has exactly the fields {sorted(ACTION_FIELDS)}"
        if a["type"] != name:
            return f"the envelope is for {a['type']!r}, the call is {name!r}"
        if a["counterparty"] != self.counterparty:
            return "the envelope is for another merchant"
        if a["account"] != self.entity_id:  # a refund is paid from the merchant's ACI entity
            return "the envelope is for another ACI entity"
        if set(args) - ARGUMENTS:
            return f"unknown arguments {sorted(set(args) - ARGUMENTS)}"
        if not is_payment_id(args.get("referenceId")) or args["referenceId"] != a["reference"]:
            return "the call names another payment than the envelope"
        try:
            payment = self.lookup(a["reference"])
            original = from_amount(payment["amount"])
            currency = payment["currency"]
        except Exception as e:  # whatever goes wrong here, nothing is known about the payment
            return f"the referenced payment could not be read at ACI: {type(e).__name__}"
        if a["currency"] != currency:
            return f"currency {a['currency']!r}, the payment was in {currency!r}"
        if not isinstance(a["amount"], int) or isinstance(a["amount"], bool) or not 0 < a["amount"] < 10 ** 12:
            return "amount is not a positive integer in hundredths"
        if name == "perform_reversal":
            if set(args) != {"referenceId"} or a["amount"] != original:
                return "a reversal voids the whole amount"
            return None
        if name != "perform_rebill" and a["amount"] > original:
            return "amount is larger than the original payment"
        if args.get("amount") != to_amount(a["amount"]) or args.get("currency") != a["currency"]:
            return "amount or currency of the call differ from the envelope"
        return None

    async def _forward(self, name: str, decision: str, now: str) -> Dict[str, Any]:
        """Sends what was decided, built from the log and not from the agent's call."""
        a = self.decision(decision)["envelope"]["action"]
        op = GATED[name]
        request = {"operation_id": f"gravit-{decision[:40]}-{op}", "op": op, "decision": decision, "amount": a["amount"],
                   "currency": a["currency"], "entity_id": self.entity_id, "reference": a["reference"], "tool": name}

        def once() -> Optional[str]:
            if not self.may_run(decision):
                return "no permission for this decision"
            if any(r["operation_id"] == request["operation_id"] for r in self.journal("aci-request")):
                return "already sent to ACI"
            if op in ("RF", "CP"):  # ACI probably checks this too; several small refunds must not pass here either
                before = sum(r["amount"] for r in self.journal("aci-request")
                             if r["op"] == op and r["reference"] == a["reference"]
                             and (self.result(r["operation_id"]) or {}).get("status") != "declined")
                try:
                    original = from_amount(self.lookup(a["reference"])["amount"])
                except Exception as e:
                    return f"the referenced payment could not be read at ACI: {type(e).__name__}"
                if before + a["amount"] > original:
                    return "the total would exceed the original payment"
            return None
        problem = self.write({"type": "aci-request", "at": now, **request}, once)
        if problem:
            return {"status": "denied", "reason": problem}
        args = {"referenceId": a["reference"]}
        if name != "perform_reversal":
            args.update(amount=to_amount(a["amount"]), currency=a["currency"])
        try:
            response = await self.upstream(name, args)
        except Exception as e:
            error = type(e).__name__  # sent, and nothing is known about the effect

            def send() -> Dict[str, Any]:
                return {"error": error}
        else:
            def send() -> Dict[str, Any]:
                return response if isinstance(response, dict) else {}
        return self.finish(request, send, now)
