"""Every screen right, the shop wrong: one order counted three ways, a buyer whose words name one car and whose order
is another, a stranger's checkout switched off because two people tapped the same suggestion. Each test takes two places
that speak about the same thing and holds them to one answer. PayPal and the model are fakes."""
import re
import time
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from opencounter import assistant, counter, misses, paypal, sample, shop, shopper, web
from tests.test_lessons import NoModel

GONE = ["error", "cancelled", "replaced", "refunded_out_of_stock", "refund_due", "refunded", "payment_failed", "reversed"]


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(shop, "DATA", tmp_path)
    monkeypatch.setattr(shopper, "_spent", {})
    monkeypatch.setattr(paypal, "configured", lambda: True)
    n = iter(range(1, 99))
    monkeypatch.setattr(paypal, "create_order", lambda **kw: {"id": f"PP-{next(n)}", "links": [{"rel": "payer-action", "href": "https://paypal.test/x"}]})
    monkeypatch.setattr(shopper, "_client_", lambda: NoModel())
    shop.seed(force=True)


@pytest.fixture
def c():
    return TestClient(web.app)


def captured(state="TX", status="COMPLETED"):
    return {"purchase_units": [{"payments": {"captures": [{"id": "CAP-1", "status": status}]},
                                "shipping": {"name": {"full_name": "Sam Rivera"}, "address": {"admin_area_2": "Austin", "admin_area_1": state}}}],
            "payer": {"name": {"given_name": "Sam"}}}


def say(c, who, text, conv="", history=()):
    r = c.post("/api/shopper", headers={"x-visitor": who},
               json={"conv_id": conv, "messages": [*history, {"role": "user", "content": text}]}).json()
    return r, [*history, {"role": "user", "content": text}, {"role": "assistant", "content": r["reply"]}]


ANNA = "Anna Lee, 303-555-0142, anna@example.com, 100 Main St, Denver, CO 80202"
BEN = "Ben Adler, 303-555-0177, ben@example.com, 72 Lake Rd, Denver, CO 80202"
SAME = "1 green fastback to Colorado, a present for my dad who loves old films"   # as long as the home page's first button


def buys(c, who, details, first=SAME, conv="", h=()):
    r, h = say(c, who, first, conv, h)
    r, h = say(c, who, details, r["conv_id"], h)
    assert r["checkout"], r["reply"]
    return r, h


def test_two_shoppers_with_the_same_words_both_keep_their_checkout(c):
    a, _ = buys(c, "v-anna", ANNA)
    b, _ = buys(c, "v-ben", BEN)
    assert shop.order(a["checkout"]["order_id"])["status"] == "awaiting_approval"
    assert shop.order(b["checkout"]["order_id"])["status"] == "awaiting_approval"


def test_an_agents_order_over_mcp_is_not_replaced_by_a_shopper_with_the_same_words(c):
    m = counter.start_checkout("sg-014", 1, "CO", SAME)
    buys(c, "v-anna", ANNA)
    assert shop.order(m["order_id"])["status"] == "awaiting_approval"


def test_a_changed_cart_replaces_the_first_order_however_long_the_chat_is(c):
    a, h = buys(c, "v-anna", ANNA)
    talk = "He had one just like it when he was young and still talks about it every single summer. " * 6
    h += [{"role": "user", "content": talk}, {"role": "assistant", "content": "What a lovely story."}]
    b, _ = say(c, "v-anna", "Make it 2 green fastbacks to Colorado", a["conv_id"], h)
    assert b["checkout"], b["reply"]
    assert shop.order(a["checkout"]["order_id"])["status"] == "replaced"
    assert shop.order(b["checkout"]["order_id"])["status"] == "awaiting_approval"


# ---- one order, one count ----
def test_an_order_that_fell_through_counts_nowhere(c):
    o = shop.new_order("sg-014", 1, "TX", "x", "demo-shopper")
    shop.log_turn("c1", "x", "y", [], o["id"])
    for st in GONE:
        shop.update_order(o["id"], status=st)
        ins = web.maker_insights(7)
        assert sum(sum(s["units"]) for s in ins["series"]) == 0, st
        assert ins["conversion"] == 0, st
        assert sum(d["orders"] for d in web.maker_daily(7)) == 0, st
        s = web.maker_agent_sales(7)
        assert s["her_chat"] + s["via_mcp"] + s["made_to_order"] == 0, st
        f = assistant.facts()["last 7 days"]
        assert f["orders"] == 0 and f["cars_by_model"] == {} and f["chats_with_order"] == 0, st
        row = c.get("/api/maker/orders").json()[0]
        assert row["counts"] is False and row["received_usd"] == 0, st


def test_a_live_order_counts_once_everywhere(c):
    o = shop.new_order("sg-014", 2, "TX", "x", "demo-shopper")
    shop.log_turn("c1", "x", "y", [], o["id"])
    for st in ("awaiting_approval", "pending", "paid", "shipped"):
        shop.update_order(o["id"], status=st)
        assert sum(sum(s["units"]) for s in web.maker_insights(7)["series"]) == 2
        assert sum(d["orders"] for d in web.maker_daily(7)) == web.maker_agent_sales(7)["her_chat"] == assistant.facts()["last 7 days"]["orders"] == 1
        assert c.get("/api/maker/orders").json()[0]["counts"] is True


def build(**kw):
    o = shop.new_commission_order([{"model": "fastback", "year": "1968", "body_colour": "grey", "interior_colour": "brown", "quantity": 12}],
                                  "TX", "Sam Rivera", "415-555-0134", "x", "t")
    return shop.update_order(o["id"], invoice_id="INV2-X", invoice_checked=time.time(), **kw)


def test_a_deposit_is_the_deposit_not_the_whole_price(c):
    o = build(status="deposit_paid", paid_usd=480.6, paid_at=time.time())
    sample_lesson = shop.add_coaching("c0", "If someone asks about shipping to Canada, say Lena ships inside the US only.")
    time.sleep(0.01)
    shop.log_turn("c2", "Do you ship to Canada?", "US only.", [], o["id"])
    assert sample_lesson and o["total_usd"] > 900
    m = misses.agent_misses(shop.conversations(), shop.coaching(), shop.orders(), 0, shop.lesson_matches)
    assert m["orders_usd"] == 480.6 and m["taught"][0]["orders_usd"] == 480.6
    assert assistant.facts()["today"]["paid_usd"] == 480.6
    assert c.get("/api/maker/orders").json()[0]["received_usd"] == 480.6


def test_the_period_is_the_same_days_on_every_screen(monkeypatch):
    t = datetime(2026, 12, 25, 15, 0, tzinfo=timezone.utc)                      # 10 in the morning in Columbus
    monkeypatch.setattr(shop, "_clock", lambda: t)
    o = shop.new_order("sg-014", 1, "TX", "x", "demo-shopper")
    shop.log_turn("c1", "x", "y", [], o["id"])
    late = datetime(2026, 12, 18, 23, 0, tzinfo=timezone.utc).timestamp()        # six in the evening, seven days before
    shop.update_order(o["id"], created=late)
    cs = shop._json("conversations.json", {}); cs["c1"].update(started=late, updated=late); cs["c1"]["turns"][0]["at"] = late
    shop._save_json("conversations.json", cs)
    counts = (sum(d["orders"] for d in web.maker_daily(7)), web.maker_agent_sales(7)["her_chat"], web.maker_insights(7)["chats"],
              sum(sum(s["units"]) for s in web.maker_insights(7)["series"]), assistant.facts(t.timestamp())["last 7 days"]["orders"])
    assert set(counts) == {0}, counts


def test_a_safety_answer_is_not_trouble_on_one_screen_and_fine_on_the_other():
    shop.log_turn("c1", "Is it safe for a toddler?", "I can say only what the listing says, so I don't know that.",
                  [{"label": "reading the listing", "result": "safety and age: quoted from the listings only"}], None)
    assert web.maker_insights(7)["stuck"] == []


def test_a_changed_cart_is_one_order_in_the_buyer_list(c):
    cust = {"full_name": "Sam Rivera", "phone": "512-555-0142", "email": "sam@example.com", "address_line_1": "100 Congress Ave",
            "city": "Austin", "state": "TX", "postal_code": "78701"}
    a = shop.new_order("sg-014", 1, "TX", "x", "demo-shopper", customer=cust)
    shop.new_order("sg-014", 2, "TX", "x", "demo-shopper", customer=cust)
    shop.update_order(a["id"], status="replaced")
    assert len(c.get("/api/maker/customers").json()[0]["orders"]) == 1


# ---- dates follow the money ----
def test_a_car_paid_for_days_later_does_not_ship_in_the_past(monkeypatch):
    monkeypatch.setattr(shop, "_clock", lambda: datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc))
    o = shop.new_order("sg-015", 1, "TX", "x", "t")
    shop.update_order(o["id"], paypal_order_id="PP-1")
    monkeypatch.setattr(shop, "_clock", lambda: datetime(2027, 1, 8, 15, 0, tzinfo=timezone.utc))      # Friday
    monkeypatch.setattr(paypal, "capture", lambda pp, oc: captured())
    assert web._settle(o["id"])["estimate"]["ships_on"] == "Monday 2027-01-11"


def test_a_build_is_dated_from_the_deposit_and_ships_after_the_balance(c, monkeypatch):
    monkeypatch.setattr(shop, "_clock", lambda: datetime(2027, 1, 4, 15, 0, tzinfo=timezone.utc))
    o = build()
    weeks = o["quote"]["build_weeks"]
    monkeypatch.setattr(shop, "_clock", lambda: datetime(2027, 1, 14, 15, 0, tzinfo=timezone.utc))
    inv = {"status": "PARTIALLY_PAID", "paid": "480.60"}
    monkeypatch.setattr(paypal, "get_invoice", lambda iid: {"status": inv["status"], "payments": {"paid_amount": {"value": inv["paid"]}}})
    d = web._sync_invoice(o["id"])
    ships = date.fromisoformat(d["estimate"]["ships_on"].split()[-1])
    assert ships >= date(2027, 1, 14) + timedelta(weeks=weeks)
    assert d["quote"]["ready_to_ship_by"] == d["quote"]["delivery"]["ships_on"] == d["estimate"]["ships_on"]
    inv.update(status="PAID", paid=str(o["total_usd"]))
    web._sync_invoice(o["id"])
    page = c.get(f"/thanks/{o['id']}").text
    assert "starts building" not in page and "Lena builds it" not in page          # it's built: that's why she asked for the balance


def test_the_balance_is_asked_for_only_while_it_is_owed(c, monkeypatch):
    sent = []
    monkeypatch.setattr(paypal, "remind_invoice", lambda *a: sent.append(a) or {})
    for st, code in (("awaiting_approval", 400), ("paid", 400), ("shipped", 400), ("deposit_paid", 200)):
        o = build(status=st, visitor="v-sam")
        assert c.post(f"/api/maker/orders/{o['id']}/balance", headers={"x-visitor": "v-sam"}).status_code == code, st
    assert len(sent) == 1


# ---- a payment PayPal confirms later ----
def hook(c, monkeypatch, kind, oc, cap="CAP-1"):
    monkeypatch.setattr(paypal, "verify_webhook", lambda h, e: True)
    return c.post("/paypal/webhook", json={"event_type": kind, "resource": {"id": cap, "custom_id": oc}})


def pending(monkeypatch, qty=1):
    o = shop.new_order("sg-015", qty, "TX", "x", "t")
    shop.update_order(o["id"], paypal_order_id="PP-1")
    monkeypatch.setattr(paypal, "capture", lambda pp, oc: captured(status="PENDING", state="CA"))
    assert web._settle(o["id"])["status"] == "pending"
    return o


def test_a_pending_payment_that_clears_takes_the_car_off_the_shelf(c, monkeypatch):
    had = shop.listing("sg-015")["stock"]
    o = pending(monkeypatch)
    hook(c, monkeypatch, "PAYMENT.CAPTURE.COMPLETED", o["id"])
    done = shop.order(o["id"])
    assert done["status"] == "paid" and shop.listing("sg-015")["stock"] == had - 1
    assert done["ship_state"] == "CA" and done["ship_to"]["name"] == "Sam Rivera"
    hook(c, monkeypatch, "PAYMENT.CAPTURE.COMPLETED", o["id"])
    assert shop.listing("sg-015")["stock"] == had - 1                                # PayPal repeats its messages


def test_a_pending_payment_that_clears_after_the_last_car_went_is_refunded(c, monkeypatch):
    o = pending(monkeypatch)
    shop.take_stock("sg-015", shop.listing("sg-015")["stock"])
    back = []
    monkeypatch.setattr(paypal, "refund", lambda cap, oc, amount_usd=None, note="": back.append(cap) or {})
    hook(c, monkeypatch, "PAYMENT.CAPTURE.COMPLETED", o["id"])
    assert shop.order(o["id"])["status"] == "refunded_out_of_stock" and back == ["CAP-1"]


def test_the_buyers_page_never_says_received_when_the_money_went_back(c):
    o = shop.new_order("sg-014", 1, "TX", "x", "t")
    for st in ("refunded", "payment_failed", "reversed", "error"):
        shop.update_order(o["id"], status=st)
        page = c.get(f"/thanks/{o['id']}").text
        assert "Order received" not in page and "Lena has it" not in page, st


# ---- the sample week tells one story ----
def test_in_the_sample_week_the_order_is_what_the_chat_says(c):
    sample.build()
    orders = {o["id"]: o for o in shop.orders()}
    seen = 0
    for chat in shop.conversations():
        said = " ".join(t["user"] for t in chat["turns"]).lower()
        for oid in chat["orders"]:
            o = orders[oid]; seen += 1
            assert o["channel"] != "mcp", (chat["id"], "a person typed this in the shop's own chat")
            if o.get("kind") == "commission":
                continue
            title = o["title"].lower()
            assert any(w in said and w in title for w in ("green", "blue", "orange", "yellow", "red")), (said[:90], title)
            n = re.search(r"\b(\d) (green|blue|orange|yellow|red)", said)
            assert o["qty"] == (int(n.group(1)) if n else 1), (said[:90], o["qty"])
            assert o["customer"]["full_name"].lower() in said and o["customer"]["postal_code"] in said
    assert seen >= 15 and any(o["channel"] == "mcp" for o in orders.values())


def test_a_sample_order_ships_after_it_was_placed_not_after_today():
    sample.build()
    for o in shop.orders():
        placed = shop.local(o["created"]).date()
        ships = date.fromisoformat(o["estimate"]["ships_on"].split()[-1])
        limit = 5 + 7 * (o.get("quote") or {}).get("build_weeks", 0)
        assert placed < ships <= placed + timedelta(days=limit + 1), (o["id"], placed, ships)


def test_a_sample_order_marked_shipped_has_reached_its_ship_day():
    sample.build()
    for o in shop.orders():
        if o["status"] == "shipped":
            assert date.fromisoformat(o["estimate"]["ships_on"].split()[-1]) <= shop.today(), o["id"]


def test_an_address_kept_while_paypal_checks_is_never_shown(c, monkeypatch):
    pending(monkeypatch)
    assert "pending_ship" not in c.get("/api/maker/orders").text and "Sam Rivera" not in c.get("/api/maker/orders").text


def test_the_sample_week_shows_all_three_kinds_of_sale_at_any_hour():
    for h in range(0, 168, 7):
        sample.build(time.time() - h * 3600)
        w = web.maker_agent_sales(14)
        assert w["via_mcp"] == 4 and w["her_chat"] >= 3 and w["made_to_order"] >= 1, (h, w)


# ---- the words and the shelf ----
SAID = ("I can only sell you 2 of the Green American Fastback, 1968 — that's all that's in stock. The total is $124.50 "
        "including shipping. Approve it in PayPal when you're ready — nothing is charged until you do.")


def test_the_agent_does_not_say_two_is_all_there_is_when_there_are_three():
    out = counter.start_checkout("sg-014", 2, "CO", "two green ones")
    said = shopper._true_stock(SAID, out, False)
    assert "all that" not in said and said.startswith("Done: 2 × Green American Fastback, 1968.") and "$124.50" in said
    shop.take_stock("sg-014", 1)                                            # now two really is all there is
    assert shopper._true_stock(SAID, out, False) == SAID
    plain = "Your order is ready. Nothing is charged until you approve."
    assert shopper._true_stock(plain, out, False) == plain and shopper._true_stock(SAID, None, False) == SAID


def test_a_dropped_question_takes_its_yes_no_with_it():
    q = "The total is $124.50. Would you like Lena to email you when new models come out? (yes / no)"
    assert shopper._no_second_news_question(q) == "The total is $124.50."
