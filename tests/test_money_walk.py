"""The shop's books against PayPal's. Random walks first (tests/money_walk.py: anybody presses anything, the network drops,
PayPal's messages come late, twice and out of order), then the cases they turned up, one by one."""
import random

import httpx
import pytest

from opencounter import counter, onboard, paypal, shop, web
from tests.money_walk import KEY, MAYA, Walk, walk


@pytest.mark.parametrize("first", range(1, 25, 4))
def test_whatever_people_press_the_books_are_paypals(first):
    for seed in range(first, first + 4):
        why, log = walk(seed)
        assert not why, f"number {seed}: {why}\n" + "\n".join(log[-25:])


@pytest.fixture
def w(tmp_path, monkeypatch):
    """A shop with a calm PayPal that says yes to every payment."""
    monkeypatch.setenv("MAKER_KEY", KEY)
    x = Walk(1, tmp_path, monkeypatch.setattr)
    x.pp.storm = 0
    x.pp.r = type("Yes", (random.Random,), {"random": lambda s: .99})()
    s = shop.shop()
    for li in s["listings"]:
        li["stock"] = 3
    shop.save_shop(s)
    return x


def order(w, car="sg-014", chat=None):
    out = counter.start_checkout(car, 1, "CO", "x", "demo-shopper")
    assert out["ok"], out
    if chat is not None:
        shop.replace_older(out["order_id"], chat)
        chat.append(out["order_id"])
    pid = shop.order(out["order_id"])["paypal_order_id"]
    return out["order_id"], pid


def yes(w, pid):
    w.pp.orders[pid]["status"] = "APPROVED"


def paid(w, car="sg-014"):
    oc, pid = order(w, car)
    yes(w, pid)
    assert w.call("POST", "/api/paypal/approved", json={"order_id": oc, "paypal_order_id": pid}).json()["paid"] is True
    return oc, pid


def deliver(w):
    while w.pp.mail:
        kind, res = w.pp.mail.pop(0)
        assert w.c.post("/paypal/webhook", json={"event_type": kind, "resource": res}).status_code == 200


def test_the_back_button_after_paying_does_not_say_nothing_was_charged(w):
    oc, _ = paid(w)
    page = w.call("GET", f"/paypal/cancel?oc={oc}").text
    assert "Nothing was charged" not in page and "Paid $65.50 through PayPal" in page and shop.order(oc)["status"] == "paid"


def test_five_dollars_back_is_not_the_whole_order(w):
    oc, pid = paid(w)
    w.pp.give_back(w.pp.orders[pid], 5)
    deliver(w)
    o = shop.order(oc)
    assert o["status"] == "paid" and shop.received_usd(o) == o["total_usd"] - 5
    assert "$5.00 of it went back to you" in w.call("GET", f"/thanks/{oc}").text
    w.pp.give_back(w.pp.orders[pid], None)
    deliver(w)
    assert shop.order(oc)["status"] == "refunded" and shop.received_usd(shop.order(oc)) == 0


def test_a_car_refunded_before_it_was_shipped_is_for_sale_again(w):
    (a, pa), (b, pb) = paid(w), paid(w)
    assert shop.listing("sg-014")["stock"] == 1
    w.call("POST", f"/api/maker/orders/{b}/tracking", lena=True, json={"tracking_number": "9400100000000000"})
    for p in (pa, pb):
        w.pp.give_back(w.pp.orders[p], None)
        w.pp.mail += w.pp.mail[-1:]                                        # and PayPal says it twice
    deliver(w)
    assert shop.listing("sg-014")["stock"] == 2                             # the shipped one is gone, the other is on the bench


def test_the_demo_never_puts_back_more_cars_than_lena_made(w, monkeypatch):
    monkeypatch.setattr(shop, "DEMO", True)
    made = shop.listing("sg-014")["stock"]
    shop.put_back_lines([{"listing_id": "sg-014", "qty": 2}])
    assert shop.listing("sg-014")["stock"] == made


def test_a_payment_the_bank_took_back_is_not_paid_again_by_reloading_the_page(w):
    oc, pid = paid(w)
    left = shop.listing("sg-014")["stock"] + 1
    w.pp.tell("PAYMENT.CAPTURE.REVERSED", {"id": "REV", "custom_id": oc})
    deliver(w)
    w.call("GET", f"/paypal/return?oc={oc}&token={pid}")
    assert shop.order(oc)["status"] == "reversed" and shop.listing("sg-014")["stock"] == left


def silent(w, monkeypatch, after):
    """PayPal does what it is asked, if `after`, and the answer never arrives; nor does any other."""
    real = w.pp.request

    def wire(method, url, **kw):
        if after:
            real(method, url, **kw)
        raise httpx.ReadTimeout("x")
    monkeypatch.setattr(paypal.httpx, "request", wire)
    return lambda: monkeypatch.setattr(paypal.httpx, "request", real)


@pytest.mark.parametrize("after", [True, False])
@pytest.mark.parametrize("wait", [90, 7 * 3600])          # past six hours PayPal has forgotten the request: "already captured"
def test_when_paypal_goes_silent_nobody_says_nothing_was_charged(w, monkeypatch, after, wait):
    oc, pid = order(w)
    yes(w, pid)
    back = silent(w, monkeypatch, after)
    a = w.call("POST", "/api/paypal/approved", json={"order_id": oc, "paypal_order_id": pid})
    assert a.status_code == 503 and "don't pay again" in a.text and "othing was charged" not in a.text and a.json()["again"] is False
    assert "don't pay again" in w.call("GET", f"/thanks/{oc}").text
    assert "not to pay again" in counter.order_status(oc)["note"]
    assert "Nothing was charged" not in w.call("GET", f"/paypal/cancel?oc={oc}").text        # and it can't be cancelled now
    back()
    w.clock.at += wait
    w.lena_looks()
    assert shop.order(oc)["status"] == "paid" and w.pp.kept(oc)[0] == 65.5
    assert "note" not in counter.order_status(oc) or "again" not in counter.order_status(oc)["note"]


@pytest.mark.parametrize("st", ["cancelled", "replaced", "error"])
def test_paypals_word_wins_over_an_order_we_had_written_off(w, st):
    oc, pid = order(w)
    yes(w, pid)
    w.pp.route("POST", f"/v2/checkout/orders/{pid}/capture", {}, "somebody")
    shop.update_order(oc, status=st)
    deliver(w)
    o = shop.order(oc)
    assert o["status"] == "paid" and o["ship_to"]["name"] == "Sam Rivera" and shop.listing("sg-014")["stock"] == 2


def test_a_card_that_was_refused_can_be_tried_again_from_the_same_receipt(w):
    oc, pid = order(w)
    yes(w, pid)
    w.pp.r = type("No", (random.Random,), {"random": lambda s: .05})()
    a = w.call("POST", "/api/paypal/approved", json={"order_id": oc, "paypal_order_id": pid})
    assert a.status_code == 502 and "Nothing was charged" in a.text and a.json()["again"] is True
    w.pp.r = type("Yes", (random.Random,), {"random": lambda s: .99})()
    yes(w, pid)                                                                             # another card, and yes again
    w.pp.mail.clear()
    w.pp.tell("CHECKOUT.ORDER.APPROVED", w.pp.order(pid))                                     # and the tab closed
    deliver(w)
    assert shop.order(oc)["status"] == "paid"


def test_opening_the_return_page_before_saying_yes_does_not_spoil_the_order(w):
    oc, pid = order(w)
    a = w.call("GET", f"/paypal/return?oc={oc}&token={pid}")
    assert a.status_code == 409 and shop.order(oc)["status"] == "awaiting_approval"


def test_the_second_buyer_of_the_last_car_is_not_told_paid(w):
    s = shop.shop()
    next(x for x in s["listings"] if x["id"] == "sg-014")["stock"] = 1
    shop.save_shop(s)
    (a, pa), (b, pb) = order(w), order(w)
    yes(w, pa), yes(w, pb)
    first, second = (w.call("POST", "/api/paypal/approved", json={"order_id": o, "paypal_order_id": p}).json() for o, p in ((a, pa), (b, pb)))
    assert first["paid"] is True and second["paid"] is False and "refunded you in full" in second["say"]


def test_a_refund_paypal_would_not_do_is_owed_not_forgotten(w, monkeypatch):
    oc, pid = order(w)
    shop.take_stock("sg-014", 3)
    yes(w, pid)

    def refuse(*a, **k):
        raise paypal.PayPalError(422, {"name": "UNPROCESSABLE_ENTITY", "details": [{"issue": "TRANSACTION_DISPUTED"}]})
    monkeypatch.setattr(paypal, "refund", refuse)
    a = w.call("POST", "/api/paypal/approved", json={"order_id": oc, "paypal_order_id": pid}).json()
    assert shop.order(oc)["status"] == "refund_due" and a["paid"] is False and "othing was charged" not in str(a)


WHO = {"full_name": "Sam Rivera", "phone": "512-555-0134", "email": "sam@example.com", "address_line_1": "12 Oak St", "city": "Austin",
       "state": "TX", "postal_code": "78701"}
CAR = [{"model": "fastback", "year": "1968", "body_colour": "grey", "interior_colour": "brown", "quantity": 2}]


def invoice(w, **now):
    oc = counter.start_commission_checkout(CAR, "TX", "Sam Rivera", "512-555-0134", "x", customer=WHO)["order_id"]
    i = next(x for x in w.pp.invoices.values() if x["oc"] == oc)
    return oc, i


def says(w, i, **now):
    i.update(now)
    w.pp.tell("INVOICING.INVOICE.UPDATED", {"invoice": {"detail": {"invoice_number": i["oc"]}}})
    deliver(w)
    return shop.order(i["oc"])


def test_a_shipped_build_stays_shipped_when_paypal_repeats_itself_and_a_refund_is_seen(w):
    oc, i = invoice(w)
    assert says(w, i, status="PAID", paid=i["usd"])["status"] == "paid"
    shop.update_order(oc, status="shipped")
    assert says(w, i)["status"] == "shipped"
    o = says(w, i, status="PARTIALLY_REFUNDED", back=20.0)
    assert o["status"] == "shipped" and shop.received_usd(o) == round(i["usd"] - 20, 2)
    assert says(w, i, status="REFUNDED", back=i["usd"])["status"] == "refunded"


def test_a_deposit_that_went_back_is_not_a_build(w):
    _, i = invoice(w)
    assert says(w, i, status="PARTIALLY_PAID", paid=i["least"])["status"] == "deposit_paid"
    o = says(w, i, status="REFUNDED", back=i["least"])
    assert o["status"] == "refunded" and shop.received_usd(o) == 0


def test_an_invoice_that_may_be_in_the_mail_has_no_second_way_to_pay(w, monkeypatch):
    real = w.pp.request

    def wire(method, url, **kw):
        a = real(method, url, **kw)
        if url.endswith("/send"):
            raise httpx.ReadTimeout("x")
        return a
    monkeypatch.setattr(paypal.httpx, "request", wire)
    out = counter.start_commission_checkout(CAR, "TX", "Sam Rivera", "512-555-0134", "x", customer=WHO)
    assert not out["ok"] and "invoice" in out["reason"] and not w.pp.orders
    i = next(iter(w.pp.invoices.values()))
    assert i["status"] == "SENT" and says(w, i, status="PARTIALLY_PAID", paid=i["least"])["status"] == "deposit_paid"


def test_an_order_paypal_never_made_is_not_waiting_for_a_buyer(w, monkeypatch):
    silent(w, monkeypatch, False)
    slug = onboard.publish_many([{"title": "Brass bell", "price_usd": 24, "stock": 3}], "OH", "Maya Stone", "Maya's", paypal_email=MAYA)["slug"]
    assert w.call("POST", f"/api/c/{slug}/checkout", json={"quantity": 1, "us_state": "TX"}).status_code == 502
    assert [o["status"] for o in shop.orders()] == ["error"]


def test_lena_is_told_when_paypal_does_not_take_her_tracking_number(w, monkeypatch):
    oc, _ = paid(w)
    back = silent(w, monkeypatch, False)
    send = lambda: w.call("POST", f"/api/maker/orders/{oc}/tracking", lena=True, json={"tracking_number": "9400100000000000"}).status_code
    assert send() == 502 and shop.order(oc)["status"] == "paid"
    back()
    assert send() == 200 and shop.order(oc)["status"] == "shipped"
