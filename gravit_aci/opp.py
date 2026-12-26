"""Client for ACI's Open Payment Platform (OPP) and a simulator with the same interface.

Taken from ACI's public documentation (read 26 Dec 2026): POST /v1/payments and
/v1/payments/{id}, form encoding, Bearer token, entityId, the payment types PA, DB,
CP, RV and RF, the amount format and the result code patterns. NOT yet tried
against ACI's test system: that needs an entity id and a token from ACI.
/v1/registrations/{id}/payments (stored card) is from the documentation of Peach
Payments, which runs on the same platform.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List

TEST_URL = "https://eu-test.oppwa.com"

SUCCESS = re.compile(r"^(000\.000\.|000\.100\.1|000\.[36]|000\.400\.[1][12]0|000\.500\.)")
REVIEW = re.compile(r"^(000\.400\.0[^3]|000\.400\.100)")
PENDING = re.compile(r"^(000\.200|800\.400\.5|100\.400\.500)")
# communication and system errors: the payment may or may not exist
UNCERTAIN = re.compile(r"^(900\.[1234]00|000\.400\.030|800\.[56]|999\.|600\.1|800\.800\.[84])")

Transport = Callable[[str, str, Dict[str, str]], Dict[str, Any]]


class Unknown(Exception):
    """No usable answer: the operation may or may not have happened. Never retry blindly."""


def classify(response: Dict[str, Any]) -> str:
    result = response.get("result")
    code = result.get("code") if isinstance(result, dict) else None
    if not isinstance(code, str):
        return "unknown"
    for name, pattern in (("success", SUCCESS), ("review", REVIEW), ("pending", PENDING), ("unknown", UNCERTAIN)):
        if pattern.match(code):
            return name
    return "declined"


def to_amount(minor: int) -> str:
    """4999 -> '49.99'. Amounts are integers in hundredths everywhere in this adapter."""
    if isinstance(minor, bool) or not isinstance(minor, int) or not 0 < minor < 10 ** 12:
        raise ValueError(f"amount {minor!r} is not a positive number of hundredths")
    return f"{minor // 100}.{minor % 100:02d}"


def from_amount(text: Any) -> int:
    if not isinstance(text, str) or not re.fullmatch(r"[0-9]{1,10}(\.[0-9]{2})?", text):
        raise ValueError(f"amount {text!r} is not in ACI's format")
    whole, _, cents = text.partition(".")
    return int(whole) * 100 + int(cents or 0)


def http_transport(token: str, base_url: str = TEST_URL, timeout: float = 30) -> Transport:
    def send(method: str, path: str, params: Dict[str, str]) -> Dict[str, Any]:
        data = urllib.parse.urlencode(params)
        url = base_url + path + ("?" + data if method == "GET" else "")
        req = urllib.request.Request(url, method=method, data=data.encode() if method == "POST" else None,
                                     headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            raw = e.read()  # OPP reports declines with a 4xx status and a normal JSON body
        except OSError as e:
            raise Unknown(str(e)) from e
        try:
            body = json.loads(raw)
        except ValueError as e:
            raise Unknown("answer is not JSON") from e
        if not isinstance(body, dict):
            raise Unknown("answer is not a JSON object")
        return body
    return send


class FakeOpp:
    """A simulator for tests. `calls` holds what reached "ACI"."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, str]] = []
        self.payments: Dict[str, Dict[str, Any]] = {}
        self.fail_next = ""  # "timeout_after": processed, but the answer is lost; or a result code

    def __call__(self, method: str, path: str, params: Dict[str, str]) -> Dict[str, Any]:
        if method == "GET":
            return self.payments[path.rsplit("/", 1)[1]]
        self.calls.append({"path": path, **params})
        mode, self.fail_next = self.fail_next, ""
        n = len(self.calls)
        p = {"id": f"{n:032x}", "paymentType": params["paymentType"], "result": {"code": "000.100.110"}}
        p.update({k: params[k] for k in ("amount", "currency", "merchantTransactionId") if k in params})
        if path.startswith("/v1/payments/"):
            p["referencedId"] = path.rsplit("/", 1)[1]
        if mode and mode != "timeout_after":
            p["result"] = {"code": mode}
        self.payments[p["id"]] = p
        if mode == "timeout_after":
            raise Unknown("timed out")
        return p


def payment_lookup(transport: Transport, entity_id: str) -> Callable[[str], Dict[str, Any]]:
    """Reads one payment for the MCP guard. ASSUMED path: ACI documents
    /v1/payments/{id} for the status after a redirect and a separate query
    service for older payments. To be settled with ACI's test system."""
    def lookup(payment_id: str) -> Dict[str, Any]:
        payment = transport("GET", f"/v1/payments/{payment_id}", {"entityId": entity_id})
        if payment.get("id") != payment_id or classify(payment) != "success":
            raise Unknown("not a successful payment")
        return payment
    return lookup
