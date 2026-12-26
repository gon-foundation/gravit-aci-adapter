import threading

import pytest

from gravit_aci import testkeys as k
from gravit_aci.opp import classify, from_amount, to_amount
from gravit_aci.module import account_of, instrument_fields
from scenarios.setup import CARD, SHOP, WALLET_TOKEN, World

LATER = "2026-12-26T10:00:00Z"


@pytest.fixture
def w():
    return World()


def ops(w):
    return [c["paymentType"] for c in w.opp.calls]


@pytest.mark.parametrize("code,status", [("000.000.000", "success"), ("000.100.110", "success"), ("000.400.110", "success"),
                                         ("000.400.000", "review"), ("000.200.000", "pending"), ("800.400.500", "pending"),
                                         ("900.100.300", "unknown"), ("800.100.152", "declined"), (None, "unknown")])
def test_result_codes(code, status):
    assert classify({"result": {"code": code}}) == status


def test_answer_without_result_is_unknown():
    assert classify({}) == classify({"result": "ok"}) == "unknown"


@pytest.mark.parametrize("minor,text", [(1, "0.01"), (4_999, "49.99"), (10 ** 11, "1000000000.00")])
def test_amounts(minor, text):
    assert to_amount(minor) == text and from_amount(text) == minor


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, "1", 10 ** 12])
def test_wrong_amounts(bad):
    with pytest.raises(ValueError):
        to_amount(bad)


def test_decision_travels_with_the_payment(w):
    out = w.pay("p", 4_999)
    call = w.opp.calls[0]
    assert call["customParameters[SHOPPER_gravitDecision]"] == out["decision"]
    assert call["amount"] == "49.99" and 8 <= len(call["merchantTransactionId"]) <= 255


def test_instrument_cannot_change_the_payment(w):
    a = {"type": "payment", "amount": 100, "currency": "EUR", "counterparty": SHOP, "order_sha3": "ab" * 32, **instrument_fields(WALLET_TOKEN)}
    env = k.envelope("p", "shopping-agent", "shopper-42", a, ["consent", "offer"])
    for field in ("amount", "entityId", "paymentType", "merchantTransactionId"):
        assert w.module.authorize(env, {}, {**WALLET_TOKEN, field: "1"}, LATER)["status"] == "denied"
    assert not w.opp.calls


@pytest.mark.parametrize("change", [{"amount": "100"}, {"amount": 1.0}, {"amount": float("nan")}, {"counterparty": "OTHER"},
                                    {"counterparty": ["x"]}, {"extra": 1}, {"type": "refund"}])
def test_wrong_actions_never_reach_aci(w, change):
    a = {"type": "payment", "amount": 100, "currency": "EUR", "counterparty": SHOP, "order_sha3": "ab" * 32, **instrument_fields(WALLET_TOKEN)}
    env = k.envelope("p", "shopping-agent", "shopper-42", a, ["consent", "offer"])
    env.action = {**a, **change}
    assert w.module.authorize(env, {}, WALLET_TOKEN, LATER)["status"] == "denied"
    assert not w.opp.calls


def test_partial_captures_up_to_the_authorised_amount(w):
    d = w.pay("p", 5_000)["decision"]
    assert [w.module.capture(d, a, LATER)["status"] for a in (2_000, 2_000, 2_000, 1_000)] == ["success", "success", "denied", "success"]


def test_declined_capture_can_be_tried_again_and_an_unknown_one_cannot(w):
    d = w.pay("p", 5_000)["decision"]
    w.opp.fail_next = "800.100.152"
    assert w.module.capture(d, 5_000, LATER)["status"] == "declined"
    w.opp.fail_next = "timeout_after"
    assert w.module.capture(d, 5_000, LATER)["status"] == "unknown"
    assert w.module.capture(d, 5_000, LATER)["status"] == "denied"
    assert len(w.module.unresolved()) == 1


def test_no_capture_without_authorisation(w):
    assert w.module.capture("0" * 64, 1, LATER)["status"] == "denied"
    w.opp.fail_next = "800.100.152"
    assert w.module.capture(w.pay("p", 5_000)["decision"], 5_000, LATER)["status"] == "denied"
    assert ops(w) == ["PA"]


def test_suspension_before_capture_voids_once(w):
    d = w.pay("p", 5_000)["decision"]
    w.event("shopper-42", "mandate-suspended", "2026-12-26T09:30:00Z", suspension_id="S")
    assert w.module.capture(d, 5_000, LATER)["void"] == "success"
    assert w.module.capture(d, 5_000, LATER)["status"] == "denied"
    w.event("shopper-42", "mandate-resumed", "2026-12-26T10:30:00Z", suspension_id="S")
    assert w.module.capture(d, 5_000, "2026-12-26T11:00:00Z")["reason"] == "the authorisation was voided"
    assert ops(w) == ["PA", "RV"]


def test_two_captures_at_the_same_time_take_the_money_once(tmp_path):
    w = World(str(tmp_path / "g.db"))
    d = w.pay("p", 5_000)["decision"]
    out = []
    ts = [threading.Thread(target=lambda: out.append(w.module.capture(d, 5_000, LATER)["status"])) for _ in range(8)]
    [t.start() for t in ts], [t.join() for t in ts]
    assert sorted(out) == ["denied"] * 7 + ["success"]
    assert ops(w) == ["PA", "CP"]


def test_checks_for_another_amount_can_not_be_released_by_a_person(w):
    held = w.pay("p", 25_000, checked_amount=100)
    now = "2026-12-26T09:05:00Z"
    assert held["status"] == "held"
    assert w.module.release(k.approval(held["decision"], now), WALLET_TOKEN, now)["status"] == "denied"
    assert not w.opp.calls


def test_expired_registry_stops_the_capture_and_a_new_one_allows_it(w):
    d = w.pay("p", 5_000)["decision"]
    w.gateway.update_registry(k.test_registry(serial=1, expires="2026-12-26T09:30:00Z"))
    assert "registry has expired" in w.module.capture(d, 5_000, LATER)["reason"]
    assert w.pay("q", 1_000, at=LATER)["status"] == "denied"
    assert ops(w) == ["PA"]
    w.gateway.update_registry(k.test_registry(serial=2, expires="2026-12-27T09:30:00Z"))
    assert w.module.capture(d, 5_000, LATER)["status"] == "success"


def test_approval_rules(w):
    d = w.pay("p", 25_000)["decision"]
    no_evidence = w.pay("q", 25_000, producers={})["decision"]
    now = "2026-12-26T09:05:00Z"
    bad = [k.approval(no_evidence, now), k.approval(d, now, sign_as="shopping-agent"), k.approval(d, now, approver="nobody"),
           k.approval(d, "2026-12-26T08:00:00Z"), k.approval(d, "2026-12-26T09:06:00Z"), {**k.approval(d, now), "extra": 1}, {}]
    assert all(w.module.release(a, WALLET_TOKEN, now)["status"] == "denied" for a in bad)
    assert not w.opp.calls
    assert w.module.release(k.approval(d, now), WALLET_TOKEN, now)["status"] == "success"
    assert w.module.release(k.approval(d, now), WALLET_TOKEN, now)["status"] == "denied"
    assert ops(w) == ["PA"]


def test_approval_does_not_outlive_the_mandate(w):
    d = w.pay("p", 25_000)["decision"]
    w.event("shopper-42", "mandate-revoked", "2026-12-26T09:01:00Z")
    now = "2026-12-26T09:05:00Z"
    assert w.module.release(k.approval(d, now), WALLET_TOKEN, now)["status"] == "denied"


def test_aci_doing_something_else_is_noticed(w):
    real = w.module.transport
    w.module.transport = lambda *a: {**real(*a), "amount": "99.99"}
    out = w.pay("p", 5_000)
    assert out["status"] == "mismatch" and w.module.unresolved() == [out["operation_id"]]


def test_log_still_verifies_as_a_safr_export(w):
    from safr_gravit.audit import verify_export
    w.module.capture(w.pay("p", 5_000)["decision"], 5_000, LATER)
    e = w.log.export(k.key("shop-log"), k.MERCHANT, LATER)
    assert verify_export(e, k.pub("shop-log"), w.witness.checkpoint(), k.pub("log-witness"))["ok"]


@pytest.mark.parametrize("bad", [None, {}, [], {"registrationId": ""}, {"registrationId": "../payments/x"}, {"registrationId": 5},
                                 {**CARD, **WALLET_TOKEN}, {"paymentBrand": "GOOGLEPAY"}, {"paymentBrand": "VISA", "googlePay.paymentToken": "T"},
                                 {"paymentBrand": "APPLEPAY", "googlePay.paymentToken": "T"}])
def test_only_one_known_instrument(w, bad):
    assert account_of(bad) is None
    assert w.pay("p", 1_000, sent_instrument=bad or {"x": "y"})["status"] == "denied"
    assert not w.opp.calls


def test_stored_card_is_charged_by_its_own_path_and_not_written_to_the_log(w):
    assert w.pay("p", 1_000, instrument=CARD)["status"] == "success"
    assert w.opp.calls[0]["path"] == f"/v1/registrations/{CARD['registrationId']}/payments"
    assert "registrationId" not in w.opp.calls[0] and CARD["registrationId"] not in str(w.log.entries)


def test_swapped_instruments_do_not_reach_aci(w):
    other_token, other_card = {**WALLET_TOKEN, "googlePay.paymentToken": "OTHER"}, {"registrationId": "d" * 32}
    assert w.pay("a", 1_000, sent_instrument=other_token)["status"] == "denied"
    assert w.pay("b", 1_000, checked_instrument=other_token)["status"] == "held"
    assert w.pay("c", 1_000, checked_instrument=CARD)["status"] == "held"
    assert w.pay("d", 1_000, instrument=other_card)["status"] == "denied"
    assert not w.opp.calls


def test_release_needs_the_same_instrument_and_does_not_use_up_the_approval(w):
    d, now = w.pay("p", 25_000)["decision"], "2026-12-26T09:05:00Z"
    assert w.module.release(k.approval(d, now), CARD, now)["status"] == "denied"
    assert w.module.release(k.approval(d, now), WALLET_TOKEN, now)["status"] == "success"
