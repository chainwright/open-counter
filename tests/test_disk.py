"""The disk is full, or won't be written, on an ordinary day in the shop. First anybody presses anything while it comes and
goes, and the server is killed in the middle of it (tests/money_walk.py); then the cases that turned up, one by one."""
import json

import pytest

from opencounter import counter, shop
from tests.money_walk import walk
from tests.test_money_walk import order, w, yes   # noqa: F401  (w is a fixture)


@pytest.mark.parametrize("how", ["disk", "restarts"])
@pytest.mark.parametrize("first", (1, 5, 9))
def test_the_books_are_paypals_on_a_bad_disk_too(first, how):
    for seed in range(first, first + 4):
        why, log = walk(seed, 60, how)
        assert not why, f"number {seed}, {how}: {why}\n" + "\n".join(log[-25:])


def on_disk(name):
    return json.loads((shop.DATA / name).read_text())


def test_a_failed_write_leaves_the_file_as_it_was(w):
    before = on_disk("shop.json")
    w.full = True
    s = shop.shop()
    s["listings"][0]["stock"] = 0
    shop.save_shop(s)
    assert on_disk("shop.json") == before and shop.shop()["listings"][0]["stock"] == 0    # the shop knows, the disk not yet
    assert shop.behind()
    w.full = False
    assert not shop.behind() and on_disk("shop.json")["listings"][0]["stock"] == 0
    assert not list(shop.DATA.glob("*.tmp"))


def test_nothing_new_is_promised_that_a_restart_would_forget(w):
    w.full = True
    n = len(shop.orders())
    for out in (counter.start_checkout("sg-014", 1, "CO", "x", "mcp"), counter.leave_contact("512-555-0134", "Sam", "call me")):
        assert not out["ok"] and "can't save" in out["reason"] and "nothing was charged" in out["reason"]
    assert len(shop.orders()) == n and not shop.requests_() and not w.pp.orders
    r = w.c.post(f"/api/c/{w.maya}/checkout", json={"quantity": 1, "us_state": "TX", "item_id": f"{w.maya}-1"})
    assert r.status_code == 503 and "can't save" in r.json()["detail"]


def test_no_money_is_taken_that_cannot_be_written_down(w):
    oc, pid = order(w)
    yes(w, pid)
    w.full = True
    r = w.c.post("/api/paypal/approved", json={"order_id": oc, "paypal_order_id": pid})
    assert r.status_code == 503 and "Nothing was charged" in r.json()["error"] and not r.json()["again"]
    assert w.pp.orders[pid]["cap"] is None
    said = {"event_type": "CHECKOUT.ORDER.APPROVED", "resource": w.pp.order(pid)}
    assert w.c.post("/paypal/webhook", json=said).status_code == 503                      # so PayPal says it again
    w.full = False
    assert w.c.post("/paypal/webhook", json=said).status_code == 200 and shop.order(oc)["status"] == "paid"


def test_killed_after_the_money_and_before_the_note_the_order_is_found_again(w, monkeypatch):
    oc, pid = order(w)
    yes(w, pid)
    route = w.pp.route

    def then_the_disk_fills(method, path, b, rid):
        a = route(method, path, b, rid)
        if path.endswith("/capture"):
            w.full = True
        return a
    monkeypatch.setattr(w.pp, "route", then_the_disk_fills)
    assert w.c.post("/api/paypal/approved", json={"order_id": oc, "paypal_order_id": pid}).json()["paid"] is True
    shop._held.clear()                                                                     # the server is killed
    w.full = False
    o = shop.order(oc)
    assert o["status"] == "awaiting_approval" and o["unsure"]                              # marked before the money moved
    assert "nothing charged" not in w.c.get(f"/thanks/{oc}").text.lower()
    w.clock.at += 90
    monkeypatch.setattr(w.pp, "route", route)
    w.lena_looks()
    assert shop.order(oc)["status"] == "paid" and w.pp.kept(oc)[0] == shop.order(oc)["total_usd"]


def test_an_invoice_we_sent_and_never_noted_is_still_ours(w):
    who = {"full_name": "Sam Rivera", "phone": "512-555-0134", "email": "sam@example.com", "address_line_1": "12 Oak St",
           "city": "Austin", "state": "TX", "postal_code": "78701"}
    oc = counter.start_commission_checkout([{"model": "fastback", "year": "1968", "body_colour": "grey", "interior_colour": "brown",
                                             "quantity": 2}], "TX", "Sam Rivera", "512-555-0134", "x", "t", customer=who)["order_id"]
    iid = shop.order(oc)["invoice_id"]
    shop.update_order(oc, invoice_id=None, payment=None)                                   # stopped before writing its number
    w.pp.invoices[iid].update(paid=w.pp.invoices[iid]["usd"], status="PAID")
    r = w.c.post("/paypal/webhook", json={"event_type": "INVOICING.INVOICE.PAID",
                                          "resource": {"invoice": {"id": iid, "detail": {"invoice_number": oc}}}})
    assert r.status_code == 200 and shop.order(oc)["status"] == "paid" and shop.order(oc)["invoice_id"] == iid
