"""Anybody does anything, in any order, on a bad network, and at the end the shop's books equal PayPal's.

A pretend PayPal sits under httpx, so all of our own code runs: it keeps its own books, forgets answers on the way back,
says no to a card, takes days to clear a payment, and sends its messages late, twice and in the wrong order. Shoppers,
agents and Lena press things at random. Two rules hold at every step: nobody sees a crash, and nobody is told "nothing was
charged" when it was. When all is quiet, every order's money, status, shelf and count must match PayPal's.

python -m tests.money_walk <first number> <how many> [steps] [disk|restarts]    disk: it is full for spells; restarts: and the
server is killed now and then"""
import errno
import json
import pathlib
import random
import re
import sys
import time as real_time
from datetime import datetime, timedelta, timezone

import httpx
from fastapi.testclient import TestClient

from opencounter import assistant, counter, misses, onboard, paypal, shop, web

BASE = "https://api-m.sandbox.paypal.com"
KEY = "lena-key-for-the-walk"
MAYA = "sb-maya@business.example.com"                      # a maker with her own PayPal account: we can't refund from it
SAYS_NOTHING = re.compile(r"nothing was charged|nothing charged yet|no money moved|wasn't taken", re.I)


class Clock:
    """The shop's clock, moved by hand. Everything but the hour is the real module."""
    def __init__(self, at):
        self.at = at

    def time(self):
        self.at += 0.01
        return self.at

    def __getattr__(self, k):
        return getattr(real_time, k)


class Answer:
    def __init__(self, code, body):
        self.status_code, self.body, self.content, self.text = code, body, b"x", json.dumps(body)

    def json(self):
        return self.body


def usd(x):
    return {"currency_code": "USD", "value": f"{x:.2f}"}


def no(code, name, issue):
    return Answer(code, {"name": name, "details": [{"issue": issue}]})


class PayPal:
    def __init__(self, r, clock):
        self.r, self.clock, self.orders, self.invoices, self.asked, self.mail, self.storm = r, clock, {}, {}, {}, [], 0.0
        self.n, self.refused = 0, {}

    def id(self, p):
        self.n += 1
        return f"{p}{self.n:05d}"

    def tell(self, kind, res):
        self.mail.append([kind, json.loads(json.dumps(res))])

    # ---- the wire ----
    def request(self, method, url, json=None, headers=None, timeout=None, **_):
        path, rid = url.removeprefix(BASE), (headers or {}).get("PayPal-Request-Id")
        z = self.r.random() if self.r.random() < self.storm else 1
        if z < .3:
            raise httpx.ConnectTimeout("lost on the way there")
        if z < .4:
            return no(503, "SERVICE_UNAVAILABLE", "")
        a = self.route(method, path, json or {}, rid)
        if z < .8:
            raise httpx.ReadTimeout("lost on the way back")
        return no(500, "INTERNAL_SERVER_ERROR", "") if z < 1 else a

    def route(self, method, path, b, rid):
        p = path.strip("/").split("/")
        if path == "/v2/checkout/orders":
            old = self.seen(rid)
            if old:
                return Answer(200, self.order(old))
            u = b["purchase_units"][0]
            pid = self.id("PP")
            self.orders[pid] = {"oc": u["custom_id"], "usd": float(u["amount"]["value"]), "status": "PAYER_ACTION_REQUIRED",
                                "payee": (u.get("payee") or {}).get("email_address"), "cap": None, "state": self.r.choice(["TX", "CA", "NY"])}
            self.asked[rid] = (self.clock.at, pid)
            return Answer(201, self.order(pid))
        if path.startswith("/v2/checkout/orders/"):
            pid, o = p[3], self.orders.get(p[3])
            if not o:
                return no(404, "RESOURCE_NOT_FOUND", "INVALID_RESOURCE_ID")
            if method == "GET":
                return Answer(200, self.order(pid))
            if p[4] == "track":
                return Answer(201, {}) if o["cap"] and o["cap"]["status"] in ("COMPLETED", "PARTIALLY_REFUNDED") else no(422, "UNPROCESSABLE_ENTITY", "CAPTURE_STATUS_NOT_VALID")
            if self.seen(rid):
                return Answer(200, self.order(pid))
            if rid in self.refused:                               # the same question gets the same refusal
                return self.refused[rid]
            if o["cap"]:
                return no(422, "UNPROCESSABLE_ENTITY", "ORDER_ALREADY_CAPTURED")
            if o["status"] != "APPROVED":
                return no(422, "UNPROCESSABLE_ENTITY", "ORDER_NOT_APPROVED")
            z = self.r.random()
            if z < .12:
                o["status"] = "PAYER_ACTION_REQUIRED"
                self.refused[rid] = no(422, "UNPROCESSABLE_ENTITY", "INSTRUMENT_DECLINED")
                return self.refused[rid]
            o["status"], o["cap"] = "COMPLETED", {"id": self.id("CAP"), "status": "PENDING" if z < .25 else "COMPLETED", "back": 0.0}
            self.asked[rid] = (self.clock.at, pid)
            self.tell("PAYMENT.CAPTURE." + o["cap"]["status"], self.capture(o))
            return Answer(201, self.order(pid))
        if path.startswith("/v2/payments/captures/"):
            o = next(x for x in self.orders.values() if x["cap"] and x["cap"]["id"] == p[3])
            if method == "GET":
                return Answer(200, self.capture(o))
            if o["payee"]:
                return no(403, "NOT_AUTHORIZED", "PERMISSION_DENIED")
            if not self.seen(rid):
                if o["cap"]["status"] not in ("COMPLETED", "PARTIALLY_REFUNDED"):
                    return no(422, "UNPROCESSABLE_ENTITY", "CAPTURE_FULLY_REFUNDED")
                self.asked[rid] = (self.clock.at, p[3])
                self.give_back(o, None)
            return Answer(201, {"id": "R", "status": "COMPLETED"})
        if path == "/v2/invoicing/invoices":
            old = self.seen(rid)
            iid = old or self.id("INV2-")
            if not old:
                rows = sum(float(i["unit_amount"]["value"]) * int(i["quantity"]) for i in b["items"])
                br = b["amount"]["breakdown"]
                off = float(((br.get("discount") or {}).get("invoice_discount") or {}).get("amount", {}).get("value", 0))
                self.invoices[iid] = {"oc": b["detail"]["invoice_number"], "status": "DRAFT", "paid": 0.0, "back": 0.0,
                                      "usd": round(rows - off + float(br["shipping"]["amount"]["value"]), 2),
                                      "least": float(b["configuration"]["partial_payment"]["minimum_amount_due"]["value"])}
                self.asked[rid] = (self.clock.at, iid)
            return Answer(201, {"id": iid})
        if path.startswith("/v2/invoicing/invoices/"):
            i = self.invoices[p[3]]
            if method == "GET":
                return Answer(200, self.invoice(p[3]))
            if p[4] == "send" and i["status"] == "DRAFT":
                i["status"] = "SENT"
            return Answer(200, {"href": f"https://www.sandbox.paypal.com/invoice/p/#{p[3]}"})
        if path == "/v1/catalogs/products":
            return Answer(201, {"id": self.id("PROD-")})
        raise AssertionError(f"the pretend PayPal has no {method} {path}")

    def seen(self, rid):
        at, what = self.asked.get(rid, (0, None))
        return what if self.clock.at - at < 6 * 3600 else None     # PayPal keeps a request id for six hours

    # ---- what it shows ----
    def capture(self, o):
        c = o["cap"]
        return {"id": c["id"], "status": c["status"], "custom_id": o["oc"], "invoice_id": o["oc"], "amount": usd(o["usd"])}

    def order(self, pid):
        o = self.orders[pid]
        u = {"reference_id": o["oc"], "custom_id": o["oc"], "amount": usd(o["usd"])}
        out = {"id": pid, "status": o["status"], "purchase_units": [u], "links": [{"rel": "payer-action", "href": f"https://paypal.test/checkoutnow?token={pid}"}]}
        if o["cap"]:
            u["payments"] = {"captures": [self.capture(o)]}
            if o["cap"]["back"]:
                u["payments"]["refunds"] = [{"id": "R", "status": "COMPLETED", "amount": usd(o["cap"]["back"])}]
            u["shipping"] = {"name": {"full_name": "Sam Rivera"}, "address": {"admin_area_2": "Town", "admin_area_1": o["state"]}}
            out["payer"] = {"name": {"given_name": "Sam"}}
        return out

    def invoice(self, iid):
        i = self.invoices[iid]
        out = {"id": iid, "status": i["status"], "detail": {"invoice_number": i["oc"]}, "payments": {"paid_amount": usd(i["paid"])}}
        if i["back"]:
            out["refunds"] = {"refund_amount": usd(i["back"])}
        return out

    # ---- what people do inside PayPal ----
    def give_back(self, o, amount):
        c = o["cap"]
        amount = round(o["usd"] - c["back"], 2) if amount is None else amount
        c["back"] = round(c["back"] + amount, 2)
        c["status"] = "REFUNDED" if c["back"] >= o["usd"] else "PARTIALLY_REFUNDED"
        self.tell("PAYMENT.CAPTURE.REFUNDED", {"id": self.id("R"), "status": "COMPLETED", "custom_id": o["oc"], "amount": usd(amount),
                                               "seller_payable_breakdown": {"gross_amount": usd(amount), "total_refunded_amount": usd(c["back"])}})

    def kept(self, oc):
        """The money that is with the shop now, by PayPal's own books, and what has happened to it."""
        got, was = 0.0, set()
        for o in self.orders.values():
            if o["oc"] == oc and o["cap"]:
                s = o["cap"]["status"]
                was.add(s)
                got += o["usd"] - o["cap"]["back"] if s in ("COMPLETED", "PARTIALLY_REFUNDED") else 0
        for i in self.invoices.values():
            if i["oc"] == oc:
                was.add(i["status"])
                got += i["paid"] - i["back"]
        return round(got, 2), was


class Wrong(AssertionError):
    pass


class Walk:
    def __init__(self, seed, tmp, patch, disk=False):
        self.disk, self.full, self.restarts = bool(disk), False, disk == "restarts"
        real_write = pathlib.Path.write_text

        def write_text(p, *a, **k):
            if self.full and str(p).startswith(str(tmp)):
                open(p, "w").close()                                # what a full disk does: the file is emptied, then the write fails
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(p, *a, **k)
        patch(pathlib.Path, "write_text", write_text)
        self.r, self.said, self.log = random.Random(seed), {}, []
        r = self.r
        self.clock = Clock(datetime(2027, 1, 4 + r.randrange(20), r.randrange(24), tzinfo=timezone.utc).timestamp())
        self.pp = PayPal(r, self.clock)
        patch(shop, "DATA", tmp)
        patch(shop, "DEMO", False)                                    # no car comes back by itself: the shelf is counted
        for m in (shop, web, onboard, misses, assistant):
            if hasattr(m, "time"):
                patch(m, "time", self.clock)
        patch(shop, "_clock", lambda: datetime.fromtimestamp(self.clock.at, timezone.utc))
        patch(paypal, "BASE", BASE)
        patch(paypal, "configured", lambda: True)
        patch(paypal, "_access_token", lambda: "t")
        patch(paypal, "httpx", type("Wire", (), {"request": self.pp.request, "HTTPError": httpx.HTTPError, "Response": httpx.Response}))
        patch(paypal, "verify_webhook", lambda h, e: r.random() >= self.pp.storm)
        patch(paypal, "_via_toolkit", self.no_toolkit)
        shop.seed(force=True)
        s = shop.shop()
        for x in s["listings"]:
            x["stock"] = r.randrange(0, 5)
        shop.save_shop(s)
        self.maya = onboard.publish_many([{"title": "Brass bell", "price_usd": 24, "stock": 3}, {"title": "Oak coaster", "price_usd": 32.5, "stock": 2}],
                                         "OH", "Maya Stone", "Maya's", visitor="v-maya", paypal_email=r.choice([MAYA, ""]))["slug"]
        self.shelf = self.stock()
        self.c = TestClient(web.app, raise_server_exceptions=False)
        self.chat = {}
        self.weather()

    @staticmethod
    def no_toolkit(method, params):
        raise RuntimeError("not here")

    def stock(self):
        return {x["id"]: x["stock"] for x in shop.shop()["listings"]} | {x["id"]: x["stock"] for x in onboard.items(onboard.counter(self.maya))}

    # ---- one press ----
    def call(self, method, url, who="v-1", lena=False, **kw):
        a = self.c.request(method, url, headers={"x-visitor": who, **({"x-maker-key": KEY} if lena else {})}, follow_redirects=True, **kw)
        self.log.append(f"{method} {url} {json.dumps(kw.get('json', ''))[:110]} -> {a.status_code}")
        if a.status_code == 500:
            raise Wrong(f"a crash on {method} {url.split('?')[0]}")
        return a

    def honest(self, text, oc, where):
        got, was = self.pp.kept(oc)
        if SAYS_NOTHING.search(text) and got > 0:
            raise Wrong(f"{where} says nothing was charged; PayPal took {got} ({shop.order(oc)['status']})")

    def mine(self, test=lambda o: True):
        return [o for o in shop.orders() if test(o)]

    def on_paypal(self, test):
        return [(k, o) for k, o in self.pp.orders.items() if test(o)]

    def buy(self):
        r, who = self.r, f"v-{self.r.randrange(4)}"
        ids = [x["id"] for x in shop.shop()["listings"]]
        items = [{"item_id": i, "quantity": r.choice([1, 1, 1, 2])} for i in r.sample(ids, r.choice([1, 1, 2]))]
        self.call("POST", "/api/checkout", who, json={"items": items, "item_id": items[0]["item_id"], "us_state": "TX", "asked_for": "a present"})

    def buy_in_chat(self):
        """The same calls the shop's own agent makes; the second one in a chat replaces the first."""
        chat = self.r.randrange(3)
        out = counter.start_checkout(self.r.choice([x["id"] for x in shop.shop()["listings"]]), self.r.choice([1, 1, 2]), "CO", "one in the chat", "demo-shopper")
        self.log.append(f"chat {chat} orders -> {out.get('order_id') or out.get('reason')}")
        if out.get("ok"):
            shop.replace_older(out["order_id"], self.chat.setdefault(chat, []))
            self.chat[chat].append(out["order_id"])

    def build(self):
        who = {"full_name": "Sam Rivera", "phone": "512-555-0134", "email": "sam@example.com", "address_line_1": "12 Oak St",
               "city": "Austin", "state": "TX", "postal_code": "78701"}
        out = counter.start_commission_checkout([{"model": "fastback", "year": "1968", "body_colour": "grey", "interior_colour": "brown",
                                                  "quantity": self.r.choice([1, 2, 12])}], "TX", "Sam Rivera", "512-555-0134", "a build", "demo-shopper",
                                                customer=who if self.r.random() < .8 else None)
        self.log.append(f"a build -> {out.get('order_id') or out.get('reason')}")

    def at_mayas(self):
        self.call("POST", f"/api/c/{self.maya}/checkout", json={"quantity": self.r.choice([1, 2]), "us_state": "TX", "item_id": f"{self.maya}-{self.r.choice([1, 2])}"})

    def approve(self):
        """Yes in PayPal, and then: the popup reports it, the page comes back, both, or the tab is closed."""
        l = self.on_paypal(lambda o: o["status"] == "PAYER_ACTION_REQUIRED" and shop.order(o["oc"]).get("approve_url"))   # nobody can open a link they never got
        if l:
            pid, o = self.r.choice(l[-6:])
            o["status"] = "APPROVED"
            self.pp.tell("CHECKOUT.ORDER.APPROVED", self.pp.order(pid))
            self.log.append(f"{o['oc']} approved in PayPal")
            for way in self.r.choice([["popup"], ["return"], ["popup", "return"], []]):
                getattr(self, way)(pid, o["oc"])

    def popup(self, pid, oc):
        a = self.call("POST", "/api/paypal/approved", json={"order_id": oc, "paypal_order_id": pid})
        self.honest(a.text, oc, "the chat")
        st = shop.order(oc)["status"]
        if a.status_code == 200 and a.json().get("paid") is not None and a.json()["paid"] != (st in ("paid", "shipped")):
            raise Wrong(f"the chat is told paid={a.json()['paid']} on {st}")

    def return_(self, pid, oc):
        a = self.call("GET", f"/paypal/return?oc={oc}&token={pid}")
        self.honest(a.text, oc, "the return page")
    locals()["return"] = return_

    def reload(self):
        l = list(self.pp.orders.items())
        if l:
            pid, o = self.r.choice(l)
            getattr(self, self.r.choice(["popup", "return"]))(pid, o["oc"])

    def cancel(self):
        l = self.mine()
        if l:
            o = self.r.choice(l[-6:])
            self.honest(self.call("GET", f"/paypal/cancel?oc={o['id']}").text, o["id"], "the cancel page")

    def pay_invoice(self):
        l = [i for i in self.pp.invoices.values() if i["status"] in ("SENT", "PARTIALLY_PAID")]
        if l:
            i = self.r.choice(l)
            part = i["status"] == "SENT" and self.r.random() < .7
            i["paid"], i["status"] = (i["least"], "PARTIALLY_PAID") if part else (i["usd"], "PAID")
            self.log.append(f"{i['oc']} invoice {i['status']}")
            self.pp.tell("INVOICING.INVOICE.PAID", {"invoice": {"detail": {"invoice_number": i["oc"]}}})

    def clears(self, never=.4):
        l = self.on_paypal(lambda o: o["cap"] and o["cap"]["status"] == "PENDING")
        if l:
            _, o = self.r.choice(l)
            o["cap"]["status"] = "DECLINED" if self.r.random() < never else "COMPLETED"
            self.log.append(f"{o['oc']} pending -> {o['cap']['status']}")
            self.pp.tell("PAYMENT.CAPTURE." + ("DENIED" if o["cap"]["status"] == "DECLINED" else "COMPLETED"), self.pp.capture(o))

    def lena_refunds(self):
        l = self.on_paypal(lambda o: o["cap"] and o["cap"]["status"] in ("COMPLETED", "PARTIALLY_REFUNDED") and o["usd"] - o["cap"]["back"] > 6)
        i = [x for x in self.pp.invoices.values() if x["paid"] - x["back"] > 6]
        if i and self.r.random() < .5:
            x = self.r.choice(i)
            x["back"] = round(x["back"] + (5 if self.r.random() < .5 else x["paid"] - x["back"]), 2)
            x["status"] = "REFUNDED" if x["back"] >= x["paid"] else "PARTIALLY_REFUNDED"
            self.log.append(f"{x['oc']} invoice {x['status']} {x['back']}")
            self.pp.tell("INVOICING.INVOICE.REFUNDED", {"invoice": {"detail": {"invoice_number": x["oc"]}}})
        elif l:
            _, o = self.r.choice(l)
            self.pp.give_back(o, 5 if self.r.random() < .5 else None)
            self.log.append(f"{o['oc']} refunded in PayPal, {o['cap']['back']} of {o['usd']} so far")

    def reversed(self):
        l = self.on_paypal(lambda o: o["cap"] and o["cap"]["status"] == "COMPLETED")
        if l and self.r.random() < .4:
            _, o = self.r.choice(l)
            o["cap"].update(status="REVERSED", back=o["usd"])
            self.log.append(f"{o['oc']} reversed by the bank")
            self.pp.tell("PAYMENT.CAPTURE.REVERSED", {**self.pp.capture(o), "id": self.pp.id("REV")})

    def lena_looks(self):
        self.call("GET", "/api/maker/orders", lena=True)

    def lena_ships(self):
        l = self.mine(lambda o: o["status"] == "paid")
        if l:
            self.call("POST", f"/api/maker/orders/{self.r.choice(l)['id']}/tracking", lena=True, json={"tracking_number": "9400 1000 0000 0000 00"})

    def lena_asks_the_rest(self):
        l = self.mine(lambda o: o["status"] == "deposit_paid")
        if l:
            self.call("POST", f"/api/maker/orders/{self.r.choice(l)['id']}/balance", lena=True)

    def message(self):
        """One of PayPal's messages arrives: not always the oldest, sometimes twice. Refused ones come again."""
        if self.pp.mail:
            k = self.r.randrange(len(self.pp.mail))
            kind, res = self.pp.mail[k]
            a = self.c.post("/paypal/webhook", json={"event_type": kind, "resource": res})
            self.log.append(f"webhook {kind} {res.get('custom_id') or ''} -> {a.status_code}")
            if a.status_code < 300 and self.r.random() > .15:
                self.pp.mail.pop(k)

    def weather(self):
        self.pp.storm = self.r.choice([0, 0, .3, .6, .95])

    def hours(self):
        self.clock.at += self.r.choice([40, 90, 1800, 4000, 7 * 3600, 86400, 3 * 86400])

    PRESSES = [("buy", 14), ("buy_in_chat", 8), ("build", 4), ("at_mayas", 5), ("approve", 22), ("reload", 9), ("cancel", 4), ("pay_invoice", 6), ("clears", 4),
               ("lena_refunds", 4), ("reversed", 4), ("lena_looks", 4), ("lena_ships", 6), ("lena_asks_the_rest", 3), ("message", 24), ("hours", 8), ("weather", 5)]

    def run(self, steps):
        names, w = zip(*self.PRESSES)
        for _ in range(steps):
            if self.disk and self.r.random() < .15:                # spells: the disk is full for many presses in a row
                self.full = not self.full
            if self.restarts and self.r.random() < .03:            # killed while full: what was only in memory is gone
                self.log.append(f"restart, unwritten: {[k.rsplit('/')[-1] for k in shop._held]}")
                shop._held.clear()
            getattr(self, self.r.choices(names, w)[0])()
            for o in shop.orders()[-3:]:
                if not o.get("invoice_id"):
                    self.honest(self.call("GET", f"/thanks/{o['id']}").text, o["id"], "the receipt page")
        self.quiet()
        self.agree()

    def quiet(self):
        """The network is fine again, every payment is decided, every message gets through, Lena opens her page."""
        self.pp.storm, self.full = 0, False
        for _ in range(4):
            while self.on_paypal(lambda o: o["cap"] and o["cap"]["status"] == "PENDING"):
                self.clears()
            for _ in range(400):
                if not self.pp.mail:
                    break
                self.message()
            else:
                raise Wrong(f"a message PayPal can never deliver: {self.pp.mail[0][0]}")
            self.clock.at += 90
            self.lena_looks()

    def agree(self):
        rows = {o["id"]: o for o in self.call("GET", "/api/maker/orders", lena=True).json()}
        gone = dict.fromkeys(self.shelf, 0)
        for oc in {x["oc"] for x in [*self.pp.orders.values(), *self.pp.invoices.values()]} | set(rows):
            o, (got, was) = rows[oc], self.pp.kept(oc)
            st = o["status"]
            at = f"{oc} {st}, PayPal {got} {sorted(was)}"
            if st == "refund_due":
                if got <= 0:
                    raise Wrong(f"owes a refund that has been made: {at}")
            elif abs(o["received_usd"] - got) > .005:
                raise Wrong(f"the books differ, shop {o['received_usd']}: {at}")
            if got > 0 and st not in ("paid", "shipped", "deposit_paid", "refund_due"):
                raise Wrong(f"money without an order: {at}")
            if st in ("refunded", "refunded_out_of_stock", "reversed") and not was & {"REFUNDED", "REVERSED"}:
                raise Wrong(f"says the money went back: {at}")
            if got == 0 and was & {"REFUNDED", "REVERSED"} and st not in ("refunded", "refunded_out_of_stock", "reversed"):
                raise Wrong(f"the money went back and the order stands: {at}")
            if st == "pending":
                raise Wrong(f"still waits for PayPal, which has decided: {at}")
            if st == "payment_failed" and not was & {"DECLINED"}:
                raise Wrong(f"says the payment failed: {at}")
            if shop.order(oc).get("unsure"):
                raise Wrong(f"still not sure: {at}")
            if st == "awaiting_approval" and not shop.order(oc).get("approve_url"):
                raise Wrong(f"waits for a buyer who has nowhere to pay: {at}")
            page = self.call("GET", f"/thanks/{oc}").text
            self.honest(page, oc, "the receipt page")
            took = [e for e in o["events"] if e[0] == "paid"]
            if len(took) > 1:
                raise Wrong(f"paid twice: {at}")
            home = st in ("refunded", "reversed") and not any(e[0] == "shipped" for e in o["events"])   # never left the bench
            if took and o.get("kind") != "commission" and not home:
                for ln in o["lines"]:
                    gone[ln["listing_id"]] += ln["qty"]
        for pid, o in self.on_paypal(lambda o: o["status"] == "APPROVED"):
            if rows[o["oc"]]["status"] in ("awaiting_approval", "error"):
                raise Wrong(f"approved, never taken, and nobody knows: {o['oc']}")
        left = {k: v - gone[k] for k, v in self.shelf.items()}
        if left != self.stock():
            raise Wrong(f"the shelf: {({k: (v, self.stock()[k]) for k, v in left.items() if v != self.stock()[k]})}")
        n = sum(1 for o in rows.values() if o["counts"])
        if sum(d["orders"] for d in web.maker_daily(365)) != n:
            raise Wrong("the days and the orders list count differently")


def walk(seed, steps=60, disk=False):
    """One walk on its own disk. Returns what went wrong, or ''."""
    import os
    import tempfile
    from pathlib import Path
    undo = []

    def patch(m, k, v):
        undo.append((m, k, getattr(m, k)))
        setattr(m, k, v)
    os.environ["MAKER_KEY"] = KEY
    with tempfile.TemporaryDirectory() as d:
        w = None
        try:
            w = Walk(seed, Path(d), patch, disk)
            w.run(steps)
            return "", w.log
        except Wrong as e:
            return str(e), w.log
        except (httpx.HTTPError, paypal.PayPalError, KeyError, TypeError, ValueError, AttributeError, IndexError, OSError) as e:   # out of our own code
            import traceback
            return f"a crash in the shop: {type(e).__name__}", (w.log if w else []) + [traceback.format_exc()]
        finally:
            os.environ.pop("MAKER_KEY", None)
            for m, k, v in reversed(undo):
                setattr(m, k, v)


if __name__ == "__main__":
    import logging
    logging.disable(logging.CRITICAL)
    disk = next((x for x in sys.argv if x in ("disk", "restarts")), "")
    a, n, steps = (int(x) for x in ([x for x in sys.argv[1:] if x.isdigit()] + ["60"])[:3])
    bad = {}
    for s in range(a, a + n):
        why, log = walk(s, steps, disk)
        if why:
            bad.setdefault(re.sub(r"OC-\w+|[\d.]+|\[.*\]", "·", why)[:120], []).append((s, why, log))
    for k, v in sorted(bad.items(), key=lambda x: -len(x[1])):
        print(f"{len(v):4} {v[0][1]}   numbers {[x[0] for x in v[:5]]}")
    if n == 1 and bad:
        print("\n".join(next(iter(bad.values()))[0][2]))
    print(f"{n - sum(map(len, bad.values()))} of {n} walks agree, {n * steps} steps")
    sys.exit(bool(bad))
