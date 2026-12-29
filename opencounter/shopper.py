"""The built-in demo shopper: a stranger's AI agent shopping Lena's counter with the same tools any outside agent
gets over MCP. NVIDIA Nemotron on Nebius Token Factory with native tool calls, a step budget, a daily spend cap.

It can find, compare and prepare a checkout. It cannot pay: start_checkout returns a PayPal link for the human."""
from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import threading
import time
from datetime import date, datetime

from openai import OpenAI

from . import counter, shop

MODEL = os.environ.get("SHOPPER_MODEL", "nvidia/nemotron-3-super-120b-a12b")
PRICE_IN, PRICE_OUT = 0.30, 0.90  # USD per 1M tokens, Token Factory catalog
DAILY_CAP_USD = float(os.environ.get("SHOPPER_DAILY_CAP_USD") or "1.00")
# Under the shop's daily cap, each browser and each network gets its own share, so one burst (or one bot) can't use
# up the day for every other visitor (judge 29.10, N9). The cap itself is the owner's money and isn't raised here.
VISITOR_CAP_USD = float(os.environ.get("SHOPPER_VISITOR_CAP_USD") or "0.15")
IP_CAP_USD = float(os.environ.get("SHOPPER_IP_CAP_USD") or "0.30")
# The studio's agents (/api/studio/llm, five-agent turns with large prompts) get their own pool inside the day, so
# studio use can never switch off the shop's chat for shoppers (final judges 08.11 P1-2). Default: half the day.
STUDIO_CAP_USD = float(os.environ.get("STUDIO_DAILY_CAP_USD") or str(round(DAILY_CAP_USD / 2, 2)))
POOL_CAPS = {"pool:studio": STUDIO_CAP_USD}
BUSY_STUDIO = ("Today's AI budget for the studio's agents is used up until midnight in Ohio. The shop's sales agent, "
               "the widgets and the back office still work.")
BUSY_ALL = ("Today's AI demo budget is used up, so the AI parts of the demo rest until midnight in Ohio. Everything "
            "else still works: the shelf with its Buy buttons and 3D cars, PayPal checkout, and Lena's back office.")
BUSY_YOU = ("You've used this browser's share of today's AI demo budget, so the AI parts rest for you until midnight "
            "in Ohio. Everything else still works: the shelf with its Buy buttons and 3D cars, PayPal checkout, and "
            "Lena's back office.")
MAX_STEPS = 8
_spent: dict[str, float] = {}
_spent_by: dict[str, dict[str, float]] = {}
_lock = threading.Lock()
_client: OpenAI | None = None

# Car makers and models must never appear: the shop sells generic replicas, and the contest bans third-party marks.
BRANDS = re.compile(r"\b(ford|mustang|shelby|eleanor|porsche|911|chevrolet|chevy|camaro|chevelle|impala|dodge|"
                    r"charger|challenger|plymouth|cuda|pontiac|gto|firebird|cadillac|lincoln|mercury|cougar|amc|"
                    r"buick|oldsmobile|ferrari|mercedes|bmw|volkswagen|vw|jaguar|aston martin|corvette|stingray|"
                    r"thunderbird|beetle|bel air|mach 1|boss 302|gt ?350|gt ?500)\b", re.I)
# "Shall I proceed?" after everything is known: the sales agent should place the order, not ask (Roma 14457).
PERMISSION = re.compile(r"\b(shall i|should i|would you like me to|do you want me to|want me to|ready to proceed|"
                        r"shall we|proceed with (the )?(checkout|order))\b", re.I)
LINK_CLAIM = re.compile(r"paypal (link|button|checkout)|link below|approve (the |your )?(payment|order)|approval link|"
                        r"updated (the|your) (order|shipment)|order (is )?ready|order approved|sandbox\.paypal|checkoutnow|link:|orders? ready|"
                        r"approve (it )?(via|in|with|here)|we.?ll update|i.?ve updated|updated order",
                        re.I)
PHONE = re.compile(r"(\+?\d[\d\s().-]{6,}\d)")
MEMO_TAG = re.compile(r"\n?\[(what the tools returned|tool results)[^\]]*\]", re.I)
REFUSAL = re.compile(r"^\s*(i.?m sorry,?\s*)?(but\s*)?i (can.?t|cannot) (help|assist) with (that|this)", re.I)
ITEM_ID = re.compile(r"\s*\(?\bsg[-‑–]\d+\b\)?", re.I)
PROMISE = re.compile(r"\b(let me|let's|lets|i'll|i will|we'll|we will|i am going to|i'm going to|we need to)\b.{0,40}"
                     r"\b(search|check|look|find|see|quote|place|send|submit|call|get|calculate|price|prepare|create|confirm|pull|fetch|verify|retry|work out)\b|\bsearching\b|"
                     r"\b(now |i.?m )(creating|placing|setting up|generating|preparing|quoting|checking|calculating|pricing)\b|"
                     r"\bproceeding with\b|\busing (the )?provided details\b", re.I)

SYSTEM = """You are the sales agent of Small Garage: Lena builds 1:43 replica cars by hand in Columbus, Ohio. You talk to
one shopper, in the language of their last message, warmly and briefly (2-4 sentences).

How to answer
1. FIRST answer exactly what they asked, in the first sentence: yes/no, the price, the date, the policy. Then move
   the order forward. Never answer a question with only a request for their details.
2. Facts only from the tools (prices, stock, totals, discounts, dates, build times). Never compute or invent one.
   Never say you will check something: call the tool in the same turn. Never mention tool names or notes to yourself.
3. Prices are fixed. Discounts exist only for made-to-order builds (10% from 10 cars, 15% from 25); say so kindly
   if asked, and never agree to another price.
4. Shipping: every US state including Hawaii and Alaska (check with delivery_estimate; a city is enough to know the
   state). Outside the US: not yet. If they gave a date, pass it as need_by and say the verdict plainly. There is one
   shipping method (USPS Ground Advantage): never offer faster or express shipping, gift wrap or anything not in the
   tools; if they need it sooner, say so honestly and offer what exists.
5. No real car makers or models: Lena makes unbranded replicas named by colour, body style and year; offer the
   closest listed car. Never refuse over a brand name.

Selling from stock
- Any quantity up to the stock shown. If they want more than the stock, say how many are in stock and offer both: buy
  those now, or have all of them made to order (with the volume discount). Several different cars go into ONE start_checkout call (items).
- Answers must be quick: for cars on the shelf go straight to start_checkout (all cars in items, by name is fine); it
  checks stock itself, so don't call item_details first.
- As soon as cars, quantity and state are clear, call start_checkout: until the person's details are there it creates
  nothing and returns the total, dates and what to ask for. Give the total and dates, and ask in ONE message for
  what's missing: first and last name, phone, email, and street, city and ZIP. Details given earlier count; never ask
  twice. When everything is there, call start_checkout with customer right away (no "shall I?").
- If they change the cart, call start_checkout again with the new cars; the new button replaces the old one.

Made to order (not on the shelf, another colour, or more than the stock)
- Collect only what's missing, taking what they already said: which car, the year of the real car, body colour,
  interior colour, how many; anything extra (stripes, wheels, a plate) goes into details. Then quote_commission (no
  state needed) and give total, discount, build time and ready date. Then ask in one message for name, phone, email
  and full address, and call start_commission_checkout with them. PayPal emails an invoice: half now, the rest
  before it ships.

Always
- You are an AI, not a person. If they ask whether you are a robot, a bot or a real person, the first words of the answer say
  that you are an AI; then offer to pass a message to Lena, who is a person.
- A stock order and a made-to-order build are separate checkouts. Never type a payment link or say an order is
  paid or approved: the PayPal button appears under your message. When an order is created, keep the message short;
  the receipt card lists every line.
- Never write personal details the person didn't type, and don't repeat their address back.
- Talking to Lena: take their phone number and what it's about, call leave_contact; she calls them. Never give a number.
- The shop asks about news emails itself after the first order; if they bring it up, call marketing_consent.
- Never ask for the make or brand of a real car: Lena works from body style, year and colours.
- Never show item ids like sg-014. Lines starting with "Tool results from your last turn" are notes for you only."""

TOOLS = [
    {"type": "function", "function": {"name": "about_counter", "description": counter.about_counter.__doc__ or
        "Who the maker is, shipping, commissions, payment.", "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {"name": "search_counter", "description": "Search listings by words and max price.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"},
                                                        "max_price_usd": {"type": "number"}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "item_details", "description": "Full listing for one item id.",
        "parameters": {"type": "object", "properties": {"item_id": {"type": "string"}}, "required": ["item_id"]}}},
    {"type": "function", "function": {"name": "delivery_estimate", "description": "Ship date and delivery window to a US state code.",
        "parameters": {"type": "object", "properties": {"us_state": {"type": "string"},
                                                        "need_by": {"type": "string", "description": "date or weekday the person needs it by"}},
                       "required": ["us_state"]}}},
    {"type": "function", "function": {"name": "quote_commission",
        "description": "Exact price, volume discount, shipping, build time and delivery for made-to-order cars.",
        "parameters": {"type": "object", "properties": {"cars": {"type": "array", "items": {"type": "object", "properties": {
                "model": {"type": "string"}, "year": {"type": "string"}, "body_colour": {"type": "string"},
                "interior_colour": {"type": "string"}, "quantity": {"type": "integer"},
                "details": {"type": "string", "description": "Anything else they asked for, in their words: stripes, wheels, a plate"}},
                "required": ["model", "year", "body_colour", "interior_colour", "quantity"]}}, "us_state": {"type": "string"}},
                       "required": ["cars"]}}},
    {"type": "function", "function": {"name": "start_commission_checkout",
        "description": "After the person agreed to the quote: create the made-to-order order and its PayPal approval link.",
        "parameters": {"type": "object", "properties": {"cars": {"type": "array", "items": {"type": "object", "properties": {
                "model": {"type": "string"}, "year": {"type": "string"}, "body_colour": {"type": "string"},
                "interior_colour": {"type": "string"}, "quantity": {"type": "integer"},
                "details": {"type": "string", "description": "Anything else they asked for, in their words: stripes, wheels, a plate"}},
                "required": ["model", "year", "body_colour", "interior_colour", "quantity"]}}, "us_state": {"type": "string"},
                       "name": {"type": "string"}, "phone": {"type": "string"}, "customer": {"type": "object", "description": "Exactly as the person typed it.", "properties": {
                "full_name": {"type": "string"}, "phone": {"type": "string"}, "email": {"type": "string"},
                "address_line_1": {"type": "string"}, "address_line_2": {"type": "string"}, "city": {"type": "string"},
                "state": {"type": "string"}, "postal_code": {"type": "string"}},
                "required": ["full_name", "phone", "email", "address_line_1", "city", "state", "postal_code"]},},
                       "required": ["cars", "us_state", "name", "phone", "customer"]}}},
    {"type": "function", "function": {"name": "marketing_consent",
        "description": "Record the person's own yes or no to emails from Lena about new models and offers.",
        "parameters": {"type": "object", "properties": {"email": {"type": "string"}, "agrees": {"type": "boolean"}},
                       "required": ["email", "agrees"]}}},
    {"type": "function", "function": {"name": "leave_contact",
        "description": "Pass the person's phone number and question to Lena; she calls them back.",
        "parameters": {"type": "object", "properties": {"phone": {"type": "string"}, "name": {"type": "string"},
                       "message": {"type": "string"}}, "required": ["phone"]}}},
    {"type": "function", "function": {"name": "start_checkout",
        "description": ("Create ONE order that waits for the person's approval in PayPal; returns the approval link. "
                        "Several different cars: pass them all in items, in a single call."),
        "parameters": {"type": "object", "properties": {"item_id": {"type": "string"}, "quantity": {"type": "integer"},
                                                        "items": {"type": "array", "items": {"type": "object", "properties": {
                                                            "item_id": {"type": "string"}, "quantity": {"type": "integer"}},
                                                            "required": ["item_id", "quantity"]}},
                                                        "us_state": {"type": "string"}, "customer": {"type": "object", "description": "Exactly as the person typed it.", "properties": {
                "full_name": {"type": "string"}, "phone": {"type": "string"}, "email": {"type": "string"},
                "address_line_1": {"type": "string"}, "address_line_2": {"type": "string"}, "city": {"type": "string"},
                "state": {"type": "string"}, "postal_code": {"type": "string"}},
                "required": ["full_name", "phone", "email", "address_line_1", "city", "state", "postal_code"]},
                                                        "what_the_shopper_asked": {"type": "string"}},
                       "required": ["us_state", "what_the_shopper_asked", "customer"]}}},
]
LABELS = {"about_counter": "reading the counter", "search_counter": "searching the counter",
          "item_details": "reading the listing", "delivery_estimate": "checking delivery",
          "start_checkout": "preparing PayPal checkout", "quote_commission": "pricing a made-to-order build",
          "start_commission_checkout": "preparing PayPal checkout", "leave_contact": "passing your number to Lena",
          "marketing_consent": "noting your email preference", "notify": "passing your email to Lena",
          "lesson": "following Lena's lesson"}


class OverBudget(RuntimeError):
    def __init__(self, message: str = BUSY_ALL, mine: bool = False):
        super().__init__(message)
        self.mine = mine   # this visitor's share, not the whole day


def _client_() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(base_url="https://api.tokenfactory.nebius.com/v1/", api_key=os.environ["NEBIUS_API_KEY"],
                         timeout=20, max_retries=1)
    return _client


def spent_today() -> float:
    if not _spent:   # first call after a restart: the cap survives deploys, it's kept on the data disk
        _spent.update(shop._json("spend.json", {}))
    return _spent.get(shop.today().isoformat(), 0.0)   # the shop's day (Ohio), not the server's UTC


def spent_by(key: str) -> float:
    """Today's model spend of one visitor ("v:<browser id>") or one network ("ip:<address>")."""
    d = shop.today().isoformat()
    if d not in _spent_by:
        _spent_by.clear()
        _spent_by.update({k: v for k, v in shop._json("spend_by.json", {}).items() if k == d})
    return _spent_by.get(d, {}).get(key, 0.0)


def check_budget(who=()):
    """Raises OverBudget before any model call: the shop's day is spent, or this visitor's (or network's) share is."""
    if spent_today() >= DAILY_CAP_USD:
        raise OverBudget(BUSY_ALL)
    for k in who:
        if k in POOL_CAPS:
            if spent_by(k) >= POOL_CAPS[k]:
                raise OverBudget(BUSY_STUDIO)
        elif spent_by(k) >= (IP_CAP_USD if k.startswith("ip:") else VISITOR_CAP_USD):
            raise OverBudget(BUSY_YOU, mine=True)


def add_spend(usd: float, who=()):
    """Model spend for the daily cap (and each visitor's share), written to disk so a restart or a deploy doesn't
    reset it."""
    with _lock:
        spent_today()
        d = shop.today().isoformat()
        _spent[d] = round(_spent.get(d, 0.0) + usd, 6)
        for k in [k for k in _spent if k < d][:-30]:   # keep a month of days
            _spent.pop(k)
        shop._save_json("spend.json", _spent)
        if who:
            spent_by(who[0])   # loads today's shares (and drops yesterday's)
            day = _spent_by.setdefault(d, {})
            for k in who:
                day[k] = round(day.get(k, 0.0) + usd, 6)
            shop._save_json("spend_by.json", _spent_by)


# who is chatting right now: an order is only ever shown again to the visitor it was made for (asyncio.to_thread
# copies the context, so parallel chats don't see each other's value)
_VISITOR: contextvars.ContextVar[str] = contextvars.ContextVar("visitor", default="")


def _mine(o: dict) -> bool:
    return (o.get("visitor") or "") == _VISITOR.get()


def _call_tool(name: str, args: dict, asked: str = "", typed: str = "") -> dict:
    if name == "about_counter":
        return counter.about_counter()
    if name == "search_counter":
        # A brand name never matches an unbranded listing; search the plain words, or show everything.
        q = " ".join(BRANDS.sub(" ", args.get("query", "")).split())
        return counter.search_counter(q, args.get("max_price_usd"))
    if name == "item_details":
        return counter.item_details(args.get("item_id", ""))
    if name == "delivery_estimate":
        # the shopper's own deadline ("by next Friday") is always checked, even if the model forgot to pass it
        return counter.delivery_estimate(args.get("us_state", ""), args.get("need_by", "") or shop.deadline_in(typed))
    if name in ("quote_commission", "start_commission_checkout"):
        # the year of the real car must be one the person typed: a year the model filled in is dropped, so the tool
        # asks for it (live check 08.11: a build was quoted and its contacts taken before the year was asked)
        for car in args.get("cars") or []:
            if isinstance(car, dict) and car.get("year") and not _year_typed(car["year"], typed):
                car["year"] = ""
    if name == "quote_commission":
        return counter.quote_commission(args.get("cars") or [], args.get("us_state", ""))
    if name in ("start_checkout", "start_commission_checkout"):
        # The model must not make up who it ships to: phone, email and ZIP have to be ones the person actually typed.
        c = args.get("customer") or {}
        if name == "start_commission_checkout":
            c = {"full_name": args.get("name", ""), "phone": args.get("phone", ""), **c}
        # "same name, phone and email": take what this person already gave for an order in this chat
        prev = next((o.get("customer") for o in reversed(shop.orders())
                     if o.get("customer") and _mine(o) and o.get("asked_for", "")[:60] == asked[:60]), None)
        if prev:
            c = {k: v for k, v in c.items() if v}
            for k in ("full_name", "phone", "email"):
                c.setdefault(k, prev.get(k, ""))
            if not c.get("address_line_1"):
                for k in ("address_line_1", "address_line_2", "city", "state", "postal_code"):
                    c.setdefault(k, prev.get(k))
            args["customer"] = {**(args.get("customer") or {}), **c}
            if name == "start_commission_checkout":
                args["name"], args["phone"] = args.get("name") or c["full_name"], args.get("phone") or c["phone"]
        digits = re.sub(r"\D", "", str(c.get("phone", "")))
        zip_ = re.sub(r"\D", "", str(c.get("postal_code", "")))
        email = str(c.get("email", "")).strip().lower()
        typed_digits = re.sub(r"\D", "", typed)
        need = [lbl for lbl, ok in (
            # the name may come back transliterated (Иван Петров → Ivan Petrov); phone, email and ZIP must be typed
            ("first and last name", len(str(c.get("full_name", "")).split()) >= 2),
            ("phone number", len(digits) >= 7 and digits[-7:] in typed_digits),
            ("email (for the receipt and tracking)", bool(email) and email in typed.lower()),
            ("street address", bool(c.get("address_line_1")) and str(c.get("address_line_1", "")).split()[0] in typed),
            ("city", bool(c.get("city")) and str(c.get("city", "")).lower() in typed.lower()),
            ("ZIP code", len(zip_) == 5 and zip_ in typed)) if not ok]
        if need:
            # Not ready to create the order yet: hand back the price and dates plus exactly what to ask for, so the
            # reply quotes the order and asks for every missing detail in one go.
            out = {"ok": False, "not_created_yet": True, "ask_the_person_for": need,
                   "us_state": str(args.get("us_state", "")).upper()[:2],
                   "how": "Say the total and delivery dates below, then ask for all of these in ONE short message. "
                          "Use only what they type; never fill anything in. Don't name tools."}
            try:
                if name == "start_checkout":
                    lines = shop.order_lines(args.get("item_id", ""), args.get("quantity"), args.get("items") or None)
                    est = shop.delivery_estimate(args.get("us_state", ""))
                    total = sum(ln["unit_usd"] * ln["qty"] for ln in lines) + shop.shop()["rules"]["shipping_usd"]
                    out["order_would_be"] = (" + ".join(f"{ln['qty']} × {ln['title']} at ${ln['unit_usd']:.2f} = "
                                                        f"${ln['qty'] * ln['unit_usd']:.2f}" for ln in lines)
                                             + f"; shipping ${shop.shop()['rules']['shipping_usd']:.2f}; total ${total:.2f}")
                    if est.get("ok"):
                        out["delivery"] = f"ships {est['ships_on']}, arrives {est['arrives_earliest']} to {est['arrives_latest']}"
                    dl = shop.deadline_in(typed)
                    if dl and est.get("ok"):
                        v = shop.delivery_estimate(args.get("us_state", ""), need_by=dl).get("need_by_verdict")
                        out["deadline_verdict"] = f"by {dl}: {v}"
            except (ValueError, KeyError, TypeError) as e:
                out["problem"] = str(e)
            return out
        if name == "start_checkout":
            # Same cars and same person as an order already waiting in this chat: hand that one back, don't duplicate.
            try:
                lines = shop.order_lines(args.get("item_id", ""), args.get("quantity"), args.get("items") or None)
            except (ValueError, TypeError):
                lines = None
            for o in shop.orders():
                if (lines and _mine(o) and o.get("status") == "awaiting_approval" and o.get("kind") != "commission"
                        and o.get("asked_for", "")[:60] == asked[:60] and o.get("approve_url")
                        and [(x["listing_id"], x["qty"]) for x in o.get("lines") or []] == [(x["listing_id"], x["qty"]) for x in lines]
                        and (o.get("customer") or {}).get("postal_code") == zip_):
                    return {"ok": True, "order_id": o["id"], "approve_url": o["approve_url"], "you_asked_for": o["asked_for"],
                            "you_are_approving": " + ".join(f"{x['qty']} × {x['title']} at ${x['unit_usd']:.2f}" for x in o["lines"])
                                                 + f" + ${o['shipping_usd']:.2f} shipping = ${o['total_usd']:.2f}",
                            "delivery": f"ships {o['estimate']['ships_on'].split(' ')[-1]}, estimated arrival "
                                        f"{o['estimate']['arrives_earliest'].split(' ')[-1]} to {o['estimate']['arrives_latest'].split(' ')[-1]}",
                            "ship_to": counter._ship_to(o), "receipt": counter.receipt(o),
                            "next_step": "This order already exists; show it again. Nothing is charged until they approve."}
    if name == "start_commission_checkout":
        said = next((p for p in (parse_made_to_order(u) for u in reversed(typed.split(" / "))) if p), None)
        if said and said.get("details"):
            for car in args.get("cars") or []:   # extras the person asked for (stripes…) must reach the invoice
                if isinstance(car, dict) and not car.get("details"):
                    car["details"] = said["details"]
        cars = sum(int((x or {}).get("quantity") or 0) for x in (args.get("cars") or []))
        for o in shop.orders():   # the same build for the same person in this chat already waits: show it again
            if (o.get("kind") == "commission" and _mine(o) and o.get("status") == "awaiting_approval" and o.get("approve_url")
                    and o.get("asked_for", "")[:60] == asked[:60] and o.get("qty") == cars
                    and (o.get("customer") or {}).get("postal_code") == zip_):
                q = o["quote"]
                return {"ok": True, "order_id": o["id"], "approve_url": o["approve_url"], "you_asked_for": o["asked_for"],
                        "you_are_approving": f"{o['title']}: {q['total_cars']} × ${q['unit_usd']} = ${o['total_usd']:.2f}",
                        "delivery": f"built in {shop.weeks(q['build_weeks'])}, ships {q['delivery']['ships_on']}",
                        "ship_to": counter._ship_to(o), "receipt": counter.receipt(o),
                        "next_step": "This order already exists; show it again."}
        return counter.start_commission_checkout(args.get("cars") or [], args.get("us_state", ""), args.get("name", ""),
                                                 args.get("phone", ""), asked, channel="demo-shopper",
                                                 customer=args.get("customer"))
    if name == "marketing_consent":
        email = str(args.get("email", "")).strip().lower()
        last = typed.rsplit(" / ", 1)[-1]
        # only the person's own answer counts: their email typed earlier, a clear yes/no in their last message
        if not email or email not in typed.lower() or not re.search(
                r"\b(yes|yeah|yep|sure|ok|okay|please|no|nope|not now|don.?t|no thanks)\b", last, re.I):
            return {"ok": False, "reason": "Ask them first and wait for their own yes or no."}
        return counter.marketing_consent(email, bool(args.get("agrees")), last)
    if name == "leave_contact":
        return counter.leave_contact(args.get("phone", ""), args.get("name", ""), args.get("message", ""), asked,
                                     channel="demo-shopper")
    if name == "start_checkout":
        return counter.start_checkout(args.get("item_id", ""), int(args.get("quantity", 1) or 1),
                                      args.get("us_state", ""), asked or args.get("what_the_shopper_asked", ""),
                                      channel="demo-shopper", items=args.get("items") or None,
                                      customer=args.get("customer"))
    return {"error": f"unknown tool {name}"}


SLIPPED = "that check didn't go through"


def _run_tool(tc, asked: str, typed: str) -> tuple[dict, dict, str]:
    """One call the model asked for: its arguments, the tool's answer, the line for the step list. The model writes the
    arguments, so any of them can be wrong ("two" for 2, a name where a form belongs, half a JSON). One wrong call is
    an answer the model can correct in the next step; it never ends the shopper's turn or loses the calls next to it."""
    name, args = tc.function.name, {}
    had = len(shop.orders()) if name in ("start_checkout", "start_commission_checkout") else None
    try:
        got = json.loads(tc.function.arguments or "{}")
        if not isinstance(got, dict):
            raise ValueError("the arguments are not an object")
        args = got
        out = _call_tool(name, args, asked, typed)
    except Exception as e:
        # the kind of error only: the arguments may hold somebody's address
        logging.getLogger(__name__).warning("tool %s slipped: %s", name, type(e).__name__)
        if had is not None and len(shop.orders()) > had:
            # it broke after the order was written: a PayPal invoice may be in the buyer's mail. Never a second one.
            return args, {"ok": False, "reason": "Something broke while the order was being made. Don't call this again. "
                          "Say that the order didn't finish on our side, that nothing is charged unless they approve it in "
                          "PayPal, and that Lena can see it."}, "the order didn't finish on our side"
        return args, {"ok": False, "error": "This call failed, so it found nothing out and there is nothing to pay. "
                      "Check every argument against the tool's schema and call it once more. Until it works, don't say "
                      "it was done, and don't tell the person about this note."}, SLIPPED
    try:
        return args, out, _summary(name, out)
    except Exception as e:   # the tool did its work (an order may exist): only the line about it is missing
        logging.getLogger(__name__).warning("no summary for %s: %s", name, type(e).__name__)
        return args, out, "done" if out.get("ok") else SLIPPED


def _summary(name: str, out: dict) -> str:
    """One line per tool result for the visible step list."""
    if name == "search_counter":
        r = out.get("results", [])
        s = f"{len(r)} found" + (f" · {r[0]['title']} · ${r[0]['price_usd']:.0f} · {r[0]['stock']} in stock" if r else "")
        return s + "".join(f" · {x['title']}: {x['stock']} in stock" for x in r[1:])
    if name == "item_details":
        return f"{out.get('title', '?')} · {out.get('length_mm', '?')} mm · {out.get('availability', '')}"
    if name == "delivery_estimate":
        if not out.get("ok"):
            return out.get("reason", "")
        s = f"ships {out['ships_on'][:3]} · arrives {out['arrives_earliest'][:3]}–{out['arrives_latest'][:3]}"
        if out.get("need_by"):
            d = datetime.strptime(out["need_by"].split()[-1], "%Y-%m-%d")
            s += f" · by {d.strftime('%A %b')} {d.day}: {out['need_by_verdict']}"
        return s
    if name in ("start_checkout", "start_commission_checkout") and out.get("not_created_yet"):
        dl = out.get("delivery", "")
        m = re.search(r"ships (\w+) (\d{4}-\d{2}-\d{2}), arrives (\w+) (\d{4}-\d{2}-\d{2}) to (\w+) (\d{4}-\d{2}-\d{2})", dl)
        fmt = lambda wd, iso: f"{wd} {datetime.strptime(iso, '%Y-%m-%d').strftime('%b')} {int(iso[-2:])}"
        dates = (f"ships {fmt(m.group(1), m.group(2))}, arrives {fmt(m.group(3), m.group(4))}–{fmt(m.group(5), m.group(6))} · "
                 if m else "")
        return (((out.get("order_would_be", "") + " · ") if out.get("order_would_be") else "") + dates
                + ((out["deadline_verdict"] + " · ") if out.get("deadline_verdict") else "")
                + (f"to {out['us_state']} · " if out.get("us_state") else "")
                + "needs: " + ", ".join(out["ask_the_person_for"]))
    if name == "start_checkout":
        return "waiting for your approval in PayPal" if out.get("ok") else out.get("reason", out.get("problem", ""))
    if name == "quote_commission":
        if not out.get("ok"):
            return out.get("reason", "")
        s = f"{out['total_cars']} cars · ${out['total_usd']:,.2f}"
        s += f" ({out['volume_discount_percent']}% off)" if out["volume_discount_percent"] else ""
        return s + f" · ready {out['ready_to_ship_by'].split(' ')[-1]}"
    if name == "start_commission_checkout":
        return "waiting for your approval in PayPal" if out.get("ok") else out.get("reason", "")
    if name == "leave_contact":
        return "passed to Lena" if out.get("ok") else out.get("reason", "")
    if name == "marketing_consent":
        return ("subscribed to news" if out.get("subscribed") else "no emails") if out.get("ok") else out.get("reason", "")
    return "done"


EMAIL_IN = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
ZIP_IN = re.compile(r"\b\d{5}(?:-\d{4})?\b")


def _scrub_invented(reply: str, typed: str) -> str:
    """Personal details in the reply must be ones the person typed. A line with an email, phone or ZIP they never
    wrote is dropped (Roma 14526: the confirmation showed made-up details)."""
    t, td = typed.lower(), re.sub(r"\D", "", typed)
    out = []
    for line in reply.split("\n"):
        bad = any(e.lower() not in t for e in EMAIL_IN.findall(line))
        bad |= any(z[:5] not in td for z in ZIP_IN.findall(line) if not re.search(r"20\d\d-" + re.escape(z[:2]), line))
        bad |= any(len(re.sub(r"\D", "", p)) >= 7 and re.sub(r"\D", "", p)[-7:] not in td
                   for p in PHONE.findall(line) if not re.search(r"\d{4}-\d{2}-\d{2}", p))
        if not bad:
            out.append(line)
    return "\n".join(out).strip()


MONEY = re.compile(r"\$\s?(\d[\d,]*(?:\.\d{1,2})?)")


def _known_amounts(convo: list[dict], messages: list[dict]) -> set[float]:
    """Every dollar amount the tools produced in this chat (this turn's tool results and earlier turns' notes),
    plus the shop's own price list. Anything else in a reply was made up by the model."""
    text = " ".join(str(c.get("content") or "") for c in convo if c.get("role") in ("tool", "system"))
    text += " " + " ".join(str(m.get("memo") or "") for m in messages)
    vals = {float(x.replace(",", "")) for x in MONEY.findall(text)}
    vals |= {float(x) for x in re.findall(r'"(?:price_usd|unit_usd|unit|sum|total|total_usd|shipping_usd|subtotal_usd|'
                                          r'discount_usd|deposit_usd|commission_usd)": (-?\d+(?:\.\d+)?)', text)}
    s = shop.shop()
    vals |= {float(l["price_usd"]) for l in s["listings"]} | {float(s["rules"]["shipping_usd"]), float(s["rules"]["commission_usd"])}
    return {round(abs(v), 2) for v in vals}


NEWS_Q = "One more thing: would you like Lena to email you when new models or offers come out? (yes / no)"
YES = re.compile(r"^\W*(yes|yeah|yep|sure|ok|okay|please|absolutely|of course|why not|да|конечно|хочу|давайте|ага)", re.I)
NO = re.compile(r"^\W*(no|nope|nah|not now|no thanks|don.?t|not really|нет|не надо|не нужно|не хочу)", re.I)
NEWS_Q_RU = "И ещё: хотите, чтобы Лена писала вам на почту, когда появятся новые модели или акции? (да / нет)"
OPT_IN = re.compile(r"\b(e-?mail me|send me|sign me up|subscribe|keep me (posted|updated)|add me)\b.{0,60}"
                    r"\b(new|news|model|offer|update|deal|release)", re.I)
OPT_OUT = re.compile(r"\b(no|don.?t|stop|unsubscribe|never)\b.{0,20}\b(e-?mails?|news|newsletter|updates)\b", re.I)


def _news_answer(messages: list[dict]) -> dict | None:
    """The newsletter question is asked by the shop itself, once, after the first order; a plain yes/no to it is
    recorded in code, in the person's own words, without a model call (and without touching the orders)."""
    if len(messages) < 2 or messages[-1]["role"] != "user" or messages[-2]["role"] != "assistant":
        return None
    said = messages[-1]["content"].strip()
    if NEWS_Q in messages[-2]["content"] or NEWS_Q_RU in messages[-2]["content"]:
        agrees = True if YES.search(said) else False if NO.search(said) else None
    else:   # they bring it up themselves later: "email me when new models come out", "no emails please"
        agrees = (False if OPT_OUT.search(said) else True if OPT_IN.search(said) else None)
    if agrees is None:
        return None
    typed = " ".join(m["content"] for m in messages if m["role"] == "user")
    email = next((e for e in EMAIL_IN.findall(typed)[::-1]), "")
    out = counter.marketing_consent(email, agrees, said) if email else {"ok": False}
    if not out.get("ok"):
        return None
    ru = bool(re.search(r"[а-яё]", said, re.I))
    reply = (("Готово, вы в списке Лены. Она пишет, только когда есть что-то новое. Чем ещё помочь?" if ru else
              "Done, you're on Lena's list. She only writes when there's something new. Anything else I can help with?")
             if agrees else ("Хорошо, писем не будет. Чем ещё помочь?" if ru else "No problem, no emails. Anything else I can help with?"))
    step = {"tool": "marketing_consent", "label": LABELS["marketing_consent"], "args": {"agrees": agrees},
            "result": "subscribed to news" if agrees else "no emails", "ms": 0}
    return {"reply": reply, "steps": [step], "checkout": None, "usd": 0.0, "model": "rule", "memo": f"news: {step['result']}"}


TOOL_NAME = re.compile(r"\b(start_checkout|quote_commission|start_commission_checkout|delivery_estimate|leave_contact|"
                       r"search_counter|item_details|about_counter|marketing_consent|order_status)\b")
SELF_TALK = re.compile(r"\b(let'?s (ask|respond|reply|check|see|tell)|we need (car|the|to ask)|the (user|person|shopper) "
                       r"(wants|asked|said|is)|i should (ask|respond|reply)|need to ask (for|them)|start_checkout|"
                       r"quote_commission|start_commission_checkout|delivery_estimate|leave_contact|search_counter|run the tool|call the tool|the tool|"
                       r"checkout calculation|инструмент\w*|данные как есть|передаём его|ask for (all|the) missing|we still lack|"
                       r"in one message\.)\b|\[tool[^\]]*\]", re.I)


def _polish(reply: str, last_user: str, budget: float = 20.0) -> tuple[str, float]:
    """Last pass on the words only: a reply must speak to the shopper (no notes to itself) and in their language.
    One cheap rewrite when needed; the facts and numbers are kept exactly."""
    cyr = bool(re.search(r"[а-яё]", last_user, re.I))
    wrong_lang = cyr and not re.search(r"[а-яё]", reply, re.I)
    if not (SELF_TALK.search(reply) or wrong_lang):
        return reply, 0.0
    task = ("Below is a message the SHOP ASSISTANT wrote TO a shopper. Rewrite it as that same assistant's direct, "
            "friendly message to the shopper; never write as the shopper, never add names, numbers or details. "
            "Remove any notes the assistant "
            "wrote to itself. Keep every fact, number, date and question exactly. "
            + ("Write it in Russian. " if cyr else "Keep its language. ")
            + "Return only the reply.")
    try:
        r = _client_().with_options(timeout=max(1.0, budget), max_retries=0).chat.completions.create(
            model=MODEL, max_tokens=500, temperature=0,
            messages=[{"role": "system", "content": task + " Do not quote or repeat the shopper's message."},
                      {"role": "user", "content": reply}],
            extra_body={"chat_template_kwargs": {"enable_thinking": False}})
    except Exception:   # out of time: keep the words, drop the notes-to-self sentences in code
        return " ".join(x for x in re.split(r"(?<=[.!?])\s+", reply) if not SELF_TALK.search(x)) or reply, 0.0
    u = r.usage
    out = (r.choices[0].message.content or "").rsplit("</think>", 1)[-1].strip() or reply
    # last resort: drop any sentence that still names a tool
    out = " ".join(x for x in re.split(r"(?<=[.!?])\s+", out) if not TOOL_NAME.search(x)) or out
    return out, (u.prompt_tokens * PRICE_IN + u.completion_tokens * PRICE_OUT) / 1e6


_COLOURS = {"grey": "grey", "gray": "grey", "сер": "grey", "black": "black", "чёрн": "black", "черн": "black",
            "white": "white", "бел": "white", "red": "red", "красн": "red", "blue": "blue", "син": "blue", "голуб": "light blue",
            "green": "green", "зелён": "green", "зелен": "green", "yellow": "yellow", "жёлт": "yellow", "желт": "yellow",
            "orange": "orange", "оранж": "orange", "brown": "brown", "коричн": "brown", "tan": "tan", "beige": "beige",
            "беж": "beige", "silver": "silver", "серебр": "silver", "cream": "cream", "кремов": "cream", "purple": "purple",
            "фиолет": "purple", "burgundy": "burgundy", "бордов": "burgundy"}
_STYLES = {"rear-engine": "rear-engine coupe", "rear engine": "rear-engine coupe", "muscle": "muscle coupe",
           "fastback": "fastback", "фастб": "fastback", "convertible": "convertible", "кабриол": "convertible",
           "coupe": "coupe", "coupé": "coupe", "купе": "coupe"}
_NUMS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
         "одн": 1, "две": 2, "два": 2, "три": 3, "четыр": 4, "пять": 5, "шесть": 6, "семь": 7, "восем": 8, "девять": 9,
         "десять": 10, "дюжин": 12}


def parse_made_to_order(text: str) -> dict | None:
    """A made-to-order spec written in plain words (English or Russian), read in code so a quote never depends on the
    model noticing it: body style, year, body colour, interior colour, quantity, extras. None if anything is missing."""
    f = mto_fields(text)
    return f if all(f[k] for k in ("model", "year", "body_colour", "interior_colour", "quantity")) else None


def mto_fields(text: str) -> dict:
    """What a made-to-order description says so far; a missing field is None."""
    t = text.lower()
    style = next((v for k, v in _STYLES.items() if k in t), None)
    year = re.search(r"\b(19[2-9]\d|20[0-2]\d)\b", t)
    inner = re.search(r"(\w+)\s+(?:interior|inside|салон\w*)|(?:interior|inside|салон\w*)\s*(?:is\s*|-\s*)?(\w+)", t)
    in_col = None
    if inner:
        w = inner.group(1) or inner.group(2) or ""
        in_col = next((v for k, v in _COLOURS.items() if w.startswith(k)), None)
    body = None
    bm = re.search(r"(\w+)\s+(?:body|кузов\w*)|(?:body|кузов\w*)\s+(\w+)", t)
    if bm:
        w = bm.group(1) or bm.group(2) or ""
        body = next((v for k, v in _COLOURS.items() if w.startswith(k)), None)
    if not body:   # "the green fastback in grey": the colour it's painted in, not the shelf car it's like
        for m in re.finditer(r"\b(?:in|painted)\s+([a-zа-яё]+)", t):
            body = next((v for k, v in _COLOURS.items() if m.group(1).startswith(k)), None)
            if body:
                break
    for m in ([] if body else re.finditer(r"[a-zа-яё]+", t)):
        w = m.group(0)
        if inner and inner.start() <= m.start() <= inner.end():
            continue
        body = next((v for k, v in _COLOURS.items() if w.startswith(k)), None)
        if body:
            break
    qty = (re.search(r"\b(\d{1,3})\s*(?:x\b|×|pcs|pieces|cars|of them|штук|шт|машин)", t)
           or re.search(r"(?<![\d$%])\b(\d{1,3})\s+(?:[a-zа-яё-]+\s+){0,2}(?:convertibles?|fastbacks?|coupes?|coupés?|"
                        r"кабриолет\w*|фастбек\w*|купе)\b", t))
    q = int(qty.group(1)) if qty else next((n for k, n in _NUMS.items() if re.search(r"\b" + k + r"\w*\s+(штук|шт|машин|of them|cars)", t)
                                             or re.search(r"(of them|штук)\W+" + k, t)), None)
    if q is None:
        q = next((n for k, n in _NUMS.items() if re.search(r"\b" + k + r"\w*\b", t) and k in ("две", "два", "two", "три", "three")), None)
    extras = re.search(r"((?:two|2|две|с двумя)\s+\w+\s+(?:stripes|полос\w*)|(?:racing )?stripes|полос\w+)", t)
    return {"model": style, "year": year.group(1) if year else None, "body_colour": body, "interior_colour": in_col,
            "quantity": q, "details": extras.group(0) if extras else ""}


_SHELF_COLOURS = {"green", "blue", "orange", "yellow", "red"}
_BUILD_WORDS = re.compile(r"\b(build|built|custom|commission|made to order|to order|под заказ|сдела|собер)", re.I)
_MTO_ASK = {"model": ("which body style (fastback, coupe, convertible…)", "какой кузов (фастбек, купе, кабриолет…)"),
            "body_colour": ("the body colour", "цвет кузова"), "interior_colour": ("the interior colour", "цвет салона"),
            "quantity": ("how many", "сколько штук")}


def _build_wanted(user_msgs: list[str]) -> dict | None:
    """A made-to-order build is being described but the year isn't there yet: the fields so far (read over the
    whole chat). None for a plain shelf purchase ("2 green fastbacks to Austin") or when nothing points to a build."""
    text = " / ".join(user_msgs)
    f = mto_fields(text)
    if f["year"] or not f["model"]:
        return None
    if not (f["interior_colour"] or f["details"] or _BUILD_WORDS.search(text)
            or (f["body_colour"] and f["body_colour"] not in _SHELF_COLOURS)):
        return None
    return f


def _ask_year(f: dict, ru: bool) -> str:
    """Before any quote: the year of the real car first (and anything else still missing), in one question."""
    what = " ".join(x for x in (str(f["quantity"]) + " ×" if f["quantity"] else "", f["model"]) if x)
    look = ", ".join(x for x in ((f["body_colour"] + (" кузов" if ru else " body")) if f["body_colour"] else "",
                                 (f["interior_colour"] + (" салон" if ru else " interior")) if f["interior_colour"] else "",
                                 f["details"]) if x)
    rest = [_MTO_ASK[k][1 if ru else 0] for k in ("model", "body_colour", "interior_colour", "quantity") if not f[k]]
    if ru:
        return (f"Лена соберёт это под заказ: {what}" + (f", {look}" if look else "") + ". Какого года настоящая машина, "
                "с которой делать копию?" + (f" И ещё: {', '.join(rest)}." if rest else "")
                + " Тогда сразу назову цену, срок сборки и дату отправки.")
    return (f"Lena can build that to order: {what}" + (f", {look}" if look else "") + ". Which year is the real car "
            "it's modelled on?" + (f" And {', '.join(rest)}?" if rest else "")
            + " Then I'll give you the price, the build time and the ship date.")


def _year_typed(year: str, typed: str) -> bool:
    """The year of the real car is one the person wrote ('1967', "'67"), never one the model filled in."""
    y = re.sub(r"\D", "", str(year or ""))
    if len(y) != 4:
        return False
    return bool(re.search(rf"(?<![\d-]){y}(?!\d)|['’‘]{y[2:]}\b|\b{y[2:]}(?:-?(?:го|year|model)|\s+(?:fastback|coupe|"
                          rf"convertible|model|year))", typed, re.I))


SPEC_YEAR = shop.SPEC["year"]
_RU_WORDS = {"grey": "серый", "black": "чёрный", "white": "белый", "red": "красный", "blue": "синий", "light blue": "голубой",
             "green": "зелёный", "yellow": "жёлтый", "orange": "оранжевый", "brown": "коричневый", "tan": "песочный",
             "beige": "бежевый", "silver": "серебристый", "cream": "кремовый", "purple": "фиолетовый",
             "burgundy": "бордовый", "fastback": "фастбек", "coupe": "купе", "convertible": "кабриолет",
             "rear-engine coupe": "купе с задним мотором", "muscle coupe": "маслкар-купе"}


def _car_words(c: dict, ru: bool) -> str:
    """'2 × fastback (1967), grey body, brown interior, two black stripes' (in Russian when the chat is)."""
    w = (lambda x: _RU_WORDS.get(str(x).lower(), x)) if ru else (lambda x: x)
    return (f"{c['quantity']} × {w(c['model'])} ({c['year']}), " + (f"кузов {w(c['body_colour'])}, салон {w(c['interior_colour'])}"
            if ru else f"{c['body_colour']} body, {c['interior_colour']} interior") + (f", {c['details']}" if c.get("details") else ""))


def _iso(day: str) -> str:
    return day.split()[-1] if day else ""


def _quote_reply(q: dict, ru: bool, ask: bool = True) -> str:
    """A made-to-order quote said by code: the build, the total, the build time and the ship date (one date, the same
    one the receipt card will show), the discount tiers, and one request for the contact details."""
    cars = "; ".join(_car_words(c, ru) for c in q["cars"])
    tiers = shop.shop()["rules"]["commission_volume_discounts"]
    if ru:
        disc = (f", скидка за объём {q['volume_discount_percent']}% уже учтена" if q["discount_usd"] else
                f". Скидка за объём: {tiers[0]['percent']}% от {tiers[0]['min_cars']} машинок, {tiers[-1]['percent']}% от {tiers[-1]['min_cars']}")
        return (f"Под заказ: {cars}. Всего ${q['total_usd']:.2f} с доставкой{disc}. Сборка около {q['build_weeks']} нед., "
                f"отправка {_iso(q['ready_to_ship_by'])}. Оплата счётом PayPal: половина сейчас, остальное перед отправкой."
                + (" Пришлите одним сообщением имя и фамилию, телефон, email и адрес с городом и ZIP, и я выставлю счёт."
                   if ask else ""))
    disc = (f", with the {q['volume_discount_percent']}% volume discount" if q["discount_usd"] else
            f". Volume discounts start at {tiers[0]['min_cars']} cars ({tiers[0]['percent']}% off; "
            f"{tiers[-1]['percent']}% from {tiers[-1]['min_cars']})")
    return (f"Made to order: {cars}. ${q['total_usd']:.2f} in total with shipping{disc}. The build takes about "
            f"{shop.weeks(q['build_weeks'])} and it ships {q['ready_to_ship_by']}. It's paid with a PayPal invoice: half now, "
            "the rest before it ships." + (" Send your first and last name, phone, email and street address with city "
                                          "and ZIP in one message, and I'll make the invoice." if ask else ""))


def _build_made(messages: list[dict]) -> bool:
    """A made-to-order invoice was already made in this chat, after its quote (so a later 'thanks' makes no second one)."""
    quoted = False
    for m in messages:
        memo = (m.get("memo") or "") if m["role"] == "assistant" else ""
        quoted |= "made-to-order build" in memo and "ready" in memo
        if quoted and "waiting for your approval" in memo:
            return True
    return False


def _build_reply(out: dict, ru: bool) -> str:
    """The words over a made-to-order receipt card: the build itself, its money and its dates, from the order."""
    o = shop.order(out.get("order_id", "")) or {}
    q = o.get("quote") or {}
    cars = "; ".join(_car_words(c, ru) for c in q.get("cars", []))
    total, dep = o.get("total_usd", 0.0), out.get("deposit_usd")
    ships = (q.get("delivery") or {}).get("ships_on") or q.get("ready_to_ship_by", "")
    disc = (f" (−{q['volume_discount_percent']}%" + (" за объём)" if ru else " volume discount)")) if q.get("discount_usd") else ""
    if ru:
        pay = (f"сейчас предоплата ${dep:.2f} по счёту PayPal ниже, остальное перед отправкой" if dep else "оплата кнопкой PayPal ниже")
        return (f"Спасибо, всё есть. Лена соберёт: {cars}. Всего ${total:.2f}{disc} с доставкой, {pay}. "
                f"Сборка около {q.get('build_weeks')} нед., отправка {_iso(ships)}.")
    pay = (f"${dep:.2f} deposit now through the PayPal invoice below, the rest before it ships" if dep
           else "paid with the PayPal button below")
    return (f"Thanks, that's everything. Lena will build {cars}: ${total:.2f}{disc} in total with shipping, {pay}. "
            f"The build takes about {shop.weeks(q.get('build_weeks'))} and it ships {ships}.")


US_STATE_NAMES = {n.lower() for n in (
    "Alabama Alaska Arizona Arkansas California Colorado Connecticut Delaware Florida Georgia Hawaii Idaho Illinois "
    "Indiana Iowa Kansas Kentucky Louisiana Maine Maryland Massachusetts Michigan Minnesota Mississippi Missouri Montana "
    "Nebraska Nevada Ohio Oklahoma Oregon Pennsylvania Tennessee Texas Utah Vermont Virginia Washington Wisconsin Wyoming").split()} | {
    "new hampshire", "new jersey", "new mexico", "new york", "north carolina", "north dakota", "rhode island",
    "south carolina", "south dakota", "west virginia", "puerto rico"} - {"puerto rico"}


_DAY_WORDS = re.compile(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday|january|february|march|april|may|"
                        r"june|july|august|september|october|november|december)\b", re.I)


def _day_name(text: str) -> str:
    """'next friday' -> 'next Friday', 'oct 30' stays: weekday and month names written the way people write them."""
    return _DAY_WORDS.sub(lambda m: m.group(1).capitalize(), text.strip())


def _must_say(reply: str, last_user: str, steps: list[dict], checkout: dict | None = None, lang_text: str = "") -> str:
    """Two answers a shopper must never miss, added in code if the model left them out: the deadline verdict, and
    the answer to 'can I get a discount?'."""
    ru = bool(re.search(r"[а-яё]", lang_text or last_user, re.I))
    ok = next((m for m in (re.search(r"by ([\w ]+): on time", st["result"]) for st in steps) if m), None)
    if ok and not re.search(r"on time|in time|arrive[sd]? (by|before)|успе", reply, re.I):
        reply = (f"Хорошая новость: успеет к сроку ({ok.group(1).strip()}). " if ru else
                 f"Good news: it arrives in time for {_day_name(ok.group(1))}. ") + reply
    v = next((m for m in (re.search(r"by ([\w ]+): (too late|possible, not certain)", st["result"]) for st in steps) if m), None)
    if v and not re.search(r"too late|\blate\b|won.?t (arrive|make|reach|get)|not (arrive|make|reach)|past your|miss(es)? (your|the)|"
                           r"may not|not certain|не успе|опозда", reply, re.I):
        day = v.group(1).strip()
        day = {"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday", "sat": "Saturday",
               "sun": "Sunday"}.get(day.lower()[:3], day) if len(day) <= 4 else _day_name(day)
        reply = (("По расчёту доставки к этому сроку не успеем. " if v.group(2) == "too late" else "К этому сроку успеть можно, но без гарантии. ")
                 if ru else (f"Heads-up: it won't arrive by {day}. " if v.group(2) == "too late"
                             else f"It may arrive by {day}, but that isn't certain. ")) + reply
    # the total the shopper pays, written by code from the tool, if the reply skipped it or gave a price without shipping
    pv = next((st for st in steps if st["tool"] == "start_checkout" and "total $" in st["result"]), None)
    if pv:
        tot = re.search(r"total \$([\d,.]+)", pv["result"]).group(1)
        if f"${tot}" not in reply.replace(" ", "") and f"{tot}$" not in reply.replace(" ", ""):
            reply = (f"Итого с доставкой: ${tot}. " if ru else f"Total with shipping: ${tot}. ") + reply
    st_q = re.search(r"(?:ship|deliver)\w*\s+(?:to|in)\s+([A-Za-z ]{4,20}?)\s*\?", last_user, re.I)
    if st_q and st_q.group(1).strip().lower() in US_STATE_NAMES and not re.search(r"\byes\b|\bда\b|we (do )?ship", reply, re.I):
        reply = (f"Да, Лена отправляет в {st_q.group(1).strip()}. " if ru else f"Yes, Lena ships to {st_q.group(1).strip().title()}. ") + reply
    if (re.search(r"discount|% off|\d+ ?% |cheaper|скидк|дешевл", last_user, re.I)
            and not re.search(r"discount|fixed|скидк|фиксир", reply, re.I)):
        reply = ("Цены фиксированные; скидки есть только на сборку под заказ: 10% от 10 машинок и 15% от 25. " if ru else
                 "Prices are fixed; the only discounts are on made-to-order builds: 10% from 10 cars, 15% from 25. ") + reply
    pq = pay_question(last_user)
    if pq and "guest checkout" not in reply and "гостевую" not in reply:
        # how to pay, asked inside an order ("2 green to Chicago, can I pay by card?"): the shop's answer, by code;
        # the model's own sentences about payment methods are dropped (it is never the source of that fact)
        rest = [x for x in re.split(r"(?<=[.!?])\s+", reply.strip())
                if not (_PAY_CARD.search(x) or any(rx.search(x) for rx, _, _ in _PAY_OTHER))]
        reply = pay_answer(pq, ru, ask="") + (" " + " ".join(rest) if rest else "")
    if checkout:
        # the order exists: a sentence still asking for the details, or a bare "Your order is ready!" next to the
        # receipt line below, reads as a glitch (live check 3 Nov: both reached the shopper)
        sents = re.split(r"(?<=[.!?])\s+", reply.strip())
        asks = re.compile(r"\b(send|provide|share|need|give)\b.{0,40}\b(name|phone|e-?mail|address|zip)\b|"
                          r"\bI'?ll (create|generate|set up) (it|the (order|checkout|invoice|link|button))\b|"
                          r"(пришлите|напишите|нужн\w*).{0,40}(имя|телефон|почт|адрес|индекс)", re.I)
        kept = [x for x in sents if not asks.search(x) and not re.fullmatch(r"(your order is ready|заказ готов)\s*[!.]?", x.strip(), re.I)]
        if kept != sents:
            reply = " ".join(kept)
    if checkout and checkout.get("receipt") and not re.search(r"\$\s?\d|\d\s?\$|\d\s?доллар|\d\s?usd", reply, re.I):
        r_ = checkout["receipt"]
        if r_.get("deposit"):
            reply = (f"Заказ готов: всего ${r_['total']:.2f}, сейчас предоплата ${r_['deposit']:.2f} по счёту PayPal ниже, остальное перед отправкой. "
                     if ru else f"Your order is ready: ${r_['total']:.2f} in total, ${r_['deposit']:.2f} deposit now through the PayPal "
                     "invoice below, the rest before it ships. ") + reply
        else:
            reply = (f"Заказ готов: всего ${r_['total']:.2f} с доставкой, кнопка PayPal ниже. " if ru else
                     f"Your order is ready: ${r_['total']:.2f} with shipping. The PayPal button is below. ") + reply
    q = next((m for m in (re.search(r"^(\d+) cars · \$([\d,.]+)( \(\d+% off\))? · ready (\d{4}-\d{2}-\d{2})", st["result"])
                          for st in steps if st["tool"] == "quote_commission") if m), None)
    if q and not checkout and q.group(2) not in reply:
        # a made-to-order quote was computed this turn but the reply skipped the money: say it in code
        ru = bool(re.search(r"[а-яё]", lang_text or last_user, re.I))
        reply = (f"Под заказ, {q.group(1)} шт.: ${q.group(2)}{q.group(3) or ''} с доставкой, готово к отправке {q.group(4)}. "
                 if ru else f"Made to order, {q.group(1)} cars: ${q.group(2)}{q.group(3) or ''} with shipping, ready to ship "
                 f"{q.group(4)}. ") + reply
    if re.search(r"\bwhen\b|когда", last_user, re.I) and not re.search(
            r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*\.? \d|"
            r"\d{4}-\d{2}-\d{2}|понед|вторн|сред|четв|пятн|суббот|воскр|ноябр|октябр|декабр", reply, re.I):
        d = next((m for m in (re.search(r"ships (\w+ \w+ \d+), arrives (\w+ \w+ \d+)[–-](\w+ \w+ \d+)", st["result"]) for st in steps) if m), None)
        if d:
            reply = (f"Отправка: {d.group(1)}, доставка: {d.group(2)} – {d.group(3)}. " if ru else
                     f"It ships {d.group(1)} and arrives {d.group(2)} to {d.group(3)}. ") + reply
    return reply


STREET_WORDS = r"(st|street|ave|avenue|rd|road|dr|drive|blvd|ln|lane|way|ct|court|pl|place|pkwy|hwy|ул|улица|пр|просп)"
STATE_NAMES = re.compile(r"\b(" + "|".join(["alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas",
    "kentucky", "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri",
    "montana", "nebraska", "nevada", "new hampshire", "new jersey", "new mexico", "new york", "north carolina",
    "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina", "south dakota",
    "tennessee", "texas", "utah", "vermont", "virginia", "washington", "west virginia", "wisconsin", "wyoming"]) + r")\b", re.I)


def gather_customer(user_msgs: list[str]) -> dict:
    """The person's details, assembled in code from everything they typed in this chat, in any order and over several
    messages (Roma 14629: the address came first, then name and phone, then the email, and the agent went in circles).
    Only text the person typed is used; the latest value of each field wins."""
    c: dict[str, str] = {}
    for msg in user_msgs:
        t = msg.strip()
        em = re.findall(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", t)
        if em:
            c["email"] = em[-1]
        ph = [p for p in PHONE.findall(t) if 10 <= len(re.sub(r"\D", "", p)) <= 12]
        if ph:
            c["phone"] = ph[-1].strip()
        rest = t
        for x in em + ph:
            rest = rest.replace(x, " ")
        zips = [z for z in re.findall(r"(?<![\d-])\d{5}(?![\d-])", rest) if shop.zip_state(z)]
        if zips:
            c["postal_code"] = zips[-1]
        parts = [x.strip(" .") for x in re.split(r"[,\n;]|\.\s+(?=[A-ZА-Я])", rest) if x.strip(" .")]
        for x in parts:   # a street: a house number and a few words ("5526 manzanita", "ship to 500 Howard St")
            sm = re.search(r"(?:^|\bto\s+|\bat\s+)(\d{2,6}[a-z]?\s+[A-Za-zА-Яа-я][\w .'#-]{1,40}?)(?:\s+\d{5})?$", x, re.I)
            if sm and not (zips and sm.group(1).split()[0] == zips[-1]):   # "95608 Carmichael" is a ZIP and a city
                c["address_line_1"] = sm.group(1).strip()
        city_here = False
        for x in parts:   # the city sits next to the ZIP or the state
            if zips and zips[-1] in x or re.search(r"\b[A-Z]{2}\b", x) and not re.match(r"^\d", x) and x != c.get("address_line_1"):
                y = re.sub(r"\d{5}", " ", x)
                y = STATE_NAMES.sub(" ", y)
                y = re.sub(r"\b[A-Z]{2}\b", " ", y)
                y = " ".join(w for w in y.split() if not re.search(r"\d", w))
                if 2 <= len(y) <= 40 and not re.search(r"\b" + STREET_WORDS + r"\.?$", y, re.I) and (zips or em or ph):
                    c["city"] = y.strip()
                    city_here = True
        if zips and not city_here:   # "…, Austin, TX 78701": the city is its own part, just before the state and ZIP
            i = next((k for k, x in enumerate(parts) if zips[-1] in x), 0)
            prev = parts[i - 1].strip() if i else ""
            # not the first part (that's where a name usually is), not the street
            if (i >= 2 and re.fullmatch(r"[A-Za-zА-Яа-яЁё .'-]{2,40}", prev) and prev != c.get("address_line_1")
                    and not re.search(r"\b" + STREET_WORDS + r"\.?$", prev, re.I)):
                c["city"] = prev
        alone = re.fullmatch(r"\s*[A-ZА-ЯЁ][a-zа-яё'’-]+(\s+[A-ZА-ЯЁ][a-zа-яё'’-]+){1,2}\s*", t)   # a message that is just a name
        if ph or em or zips or c.get("address_line_1") or alone:
            for x in parts:   # a name: two to four words, letters only, written with capitals
                x = re.sub(r"^(my name is|i am|i'm|name:?|меня зовут|я)\s+", "", x, flags=re.I).strip()
                ws = x.split()
                if (2 <= len(ws) <= 4 and all(re.fullmatch(r"[A-Za-zА-Яа-яЁё'’-]+", w) for w in ws)
                        and all(w[0].isupper() for w in ws) and x != c.get("city")
                        and not re.search(r"\b(cars?|red|green|blue|yellow|orange|grey|gray|black|white|coupe|fastback|"
                                          r"convertible|hi|hello|thanks|yes|no|машин\w*)\b", x, re.I)
                        and not STATE_NAMES.search(x) and not re.search(r"\b" + STREET_WORDS + r"$", x, re.I)):
                    c["full_name"] = x
    if c.get("postal_code"):
        c["state"] = shop.zip_state(c["postal_code"]) or ""
    return c


MONTH_DAY = re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.? (\d{1,2})\b", re.I)


def _scrub_dates(reply: str, steps: list[dict], messages: list[dict], typed: str) -> str:
    """A calendar date in a reply must come from a tool (this turn or earlier) or from the person: a sentence with an
    invented date ("ships May 20") is dropped."""
    known = " ".join([st["result"] for st in steps] + [m.get("memo") or "" for m in messages] + [typed])
    known_days = {(m.group(1)[:3].lower(), int(m.group(2))) for m in MONTH_DAY.finditer(known)}
    for iso in re.findall(r"\d{4}-(\d{2})-(\d{2})", known):
        known_days.add((["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"][int(iso[0]) - 1], int(iso[1])))
    keep = [x for x in re.split(r"(?<=[.!?])\s+", reply)
            if all((m.group(1)[:3].lower(), int(m.group(2))) in known_days for m in MONTH_DAY.finditer(x))]
    return " ".join(keep) or reply


def _earlier_steps(messages: list[dict]) -> list[dict]:
    """The tool results of the last turn that had any, rebuilt from its memo (for an answer written by code)."""
    labels: dict[str, str] = {}
    for k, v in LABELS.items():   # two tools share "preparing PayPal checkout": the stock one comes first
        labels.setdefault(v, k)
    for m in reversed(messages):
        if m["role"] == "assistant" and m.get("memo"):
            out = []
            for part in m["memo"].split("; ") if " · " not in m["memo"] else re.split(r"; (?=[a-z ]+: )", m["memo"]):
                lab, _, res = part.partition(": ")
                if lab in labels:
                    out.append({"tool": labels[lab], "label": lab, "result": res, "args": {}, "ms": 0})
            if out:
                return out
    return []


def _cart_waiting(messages: list[dict]) -> tuple[list[dict], str] | None:
    """The cart and state of the last order the agent priced but couldn't create yet (details were missing)."""
    for m in reversed(messages):
        if m["role"] != "assistant":
            continue
        memo = m.get("memo") or ""
        if "waiting for your approval" in memo:
            return None   # an order already exists after it
        pv = re.search(r"preparing PayPal checkout: (.+?); shipping \$[\d.]+; total .*?(?:\bto ([A-Z]{2}) · )?needs:", memo)
        if pv:
            items = [{"item_id": t.strip(), "quantity": int(q)} for q, t in re.findall(r"(\d+) × (.+?) at \$", pv.group(1))]
            return (items, pv.group(2) or "") if items else None   # no state priced yet: the ZIP will say
    return None


TURN_SECONDS = 7   # the longest a shopper waits for one answer (Roma 14635: "maximum 7")


EMAIL_OFFER = "If you'd like, leave your email here and Lena will write to you when that changes."
EMAIL_OFFER_RU = "Если хотите, оставьте здесь свою почту, и Лена напишет, когда это изменится."
PHONE_OFFER = "If you leave your phone number, Lena will call you back herself."
PHONE_OFFER_RU = "Оставьте номер телефона, и Лена сама вам перезвонит."
SHIP_Q = re.compile(r"\b(ship|deliver|send|mail)\w*|доставк|доставл|отправ|пришл|шл[её]те", re.I)


def _covers(reply: str, clause: str) -> bool:
    """The reply already says it: at least half of the clause's meaningful words are in it."""
    want = shop.content_words(clause)
    have = shop.content_words(reply)
    return not want or len(want & have) * 2 >= len(want)


def _as_said(clause: str) -> str:
    """'Lena will answer it personally' / 'they can ...' as a sentence to the shopper."""
    c = re.sub(r"\b(answer|handle|explain) it\b", r"\1 that", clause.strip(" ,;"), flags=re.I)
    c = re.sub(r"\bthey\b", "you", c, flags=re.I)
    c = re.sub(r"\btheir\b", "your", c, flags=re.I)
    c = re.sub(r"\bthem\b", "you", c, flags=re.I)
    return (c[:1].upper() + c[1:]).rstrip(".") + "." if c else ""


# A lesson is written to the agent, and a model-drafted one can carry words meant for the agent, not the shopper: a
# tool name ("offer to have Lena contact them via leave_contact") or a remark to the agent ("say Lena accepts payments
# …, and you cannot process direct credit card payments outside of PayPal": live take 10.11, where that clause led the
# shopper's reply and read as a refusal). Only the words for the shopper are enforced: what she said to say is split
# into clauses, a tool name and the "via <tool>" around it are cut, and a later clause addressed to the agent ("you
# …") or still holding agent talk is left out. The lesson is still applied and logged as followed.
IDENT = re.compile(r"`?\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b(?:\(\))?`?")
_VIA_IDENT = re.compile(r",?\s*\b(?:via|using|through|with|by calling|by using|by)\s+(?:the\s+)?"
                        + IDENT.pattern + r"(?:\s+(?:tool|function))?", re.I)
_CLAUSES = re.compile(r",?\s+(?:and|but|so)\s+(?=(?:you|your|we|they|i|lena|she|it|that|there|the|this|no)\b)|"
                      r"\s*;\s*|\s*[—–]\s*|\s+-\s+", re.I)


def lesson_says(clause: str) -> list[str]:
    """The shopper-facing clauses of what a lesson says to say (see IDENT above), each as raw lesson words."""
    out = []
    for i, c in enumerate(_CLAUSES.split(_VIA_IDENT.sub("", clause or ""))):
        c = re.sub(r"^\s*(?:(?:and|but|so|also|then)\s+)?(?:that\s+(?=(?:lena|she|we|they|the|it|there|every|all|"
                   r"a|an|cards?|paypal)\b))?", "", (c or "").strip(" ,;"), flags=re.I).strip()
        if not c or IDENT.search(c) or (i and re.match(r"you(?:r|'re|'ll)?\b", c, re.I)):
            continue
        if INTERNAL.search(_as_said(c)) or SELF_TALK.search(c) or TOOL_NAME.search(c):
            continue
        out.append(c)
    return out


def _apply_lessons(reply: str, lessons: list[dict], ru: bool, after: bool = False) -> str:
    """Lena's lessons that this question calls for, checked in code against the reply: what she said to say leads
    the answer if the reply skipped it, and an offer she asked for (her call back, an email when something
    changes) is added if missing. A lesson's own words are English, so in Russian only the offers are added.
    after=True (an answer written by code from the shop's rules): the shop's own answer comes first, and what the
    lesson adds follows it as its own sentence, never in front of it."""
    lead, tail = [], []
    for n in lessons:
        _, do = shop.split_lesson(n["note"])
        say = re.search(r"\b(?:say|tell (?:them|the person|people|the shopper)|answer|reply)\s+(?:that\s+)?(.+?)"
                        r"(?=,?\s+(?:and|then)\s+(?:offer|ask|take|invite|suggest|give|send|let)\b|[.;!]|$)", do, re.I)
        if say and not ru:
            for c in lesson_says(say.group(1)):
                s = _as_said(c)
                if s and not _covers(reply + " " + " ".join(lead), s):
                    lead.append(s)
        offers = re.search(r"\b(offer|take|ask (?:for|them for)|collect|get|invite|предлож|возьми|попроси)", do, re.I)
        said = reply + " " + " ".join(tail)
        if offers and re.search(r"e-?mail|почт", do, re.I) and not re.search(r"e-?mail|почт", said, re.I):
            tail.append(EMAIL_OFFER_RU if ru else EMAIL_OFFER)
        if (offers and re.search(r"phone|call ?back|number|телефон|перезвон", do, re.I)
                and not re.search(r"phone|number|call|телефон|номер|позвон|перезвон", said, re.I)):
            tail.append(PHONE_OFFER_RU if ru else PHONE_OFFER)
    parts = (reply.strip(), " ".join(lead), " ".join(tail)) if after else (" ".join(lead), reply.strip(), " ".join(tail))
    return " ".join(x for x in parts if x).strip()


def _lesson_steps(lessons: list[dict]) -> list[dict]:
    return [{"tool": "lesson", "label": LABELS["lesson"], "args": {"id": n["id"]}, "result": n["note"][:160], "ms": 0}
            for n in lessons]


def _outside_us(text: str) -> bool:
    """'Do you ship to Canada?': a shipping question about a place outside the US, with no US place in it."""
    return bool(SHIP_Q.search(text or "") and "outside_us" in shop.topics(text)
                and not _state_said(text) and not re.search(r"\b\d{5}\b", text))


# Product safety is answered only from the listing text (live check 08.11: "lead-free? It's for my 5 year old" got
# "Our paints are non-toxic and safe", while the listing says "Not a toy, not for children under 14").
SAFETY_Q = re.compile(r"toxic|lead[- ]?(free|based)|\blead\b.{0,25}\bpaint|\bpaint\b.{0,25}\blead\b|contains? lead|"
                      r"\bsafe(ty)?\b.{0,40}\b(kids?|child|children|toddlers?|bab(y|ies)|son|daughter|grand\w+|\d+[- ]?(years?|yrs?))\b|"
                      r"\bis (it|the paint|the car|this|that) safe\b(?!.{0,40}(ship|deliver|pay|card|checkout|mail|transit|package|box))|"
                      r"\b(child|children|kids?|toddlers?|bab(y|ies)|"
                      r"son|daughter|grandson|granddaughter)\b.{0,40}\b(safe|play|toy|age|old)\b|\b\d{1,2}[- ]?(years?|yrs?|y\.?o\.?)[- ]?old\b|"
                      r"\b(age|ages)\b.{0,20}\b(limit|range|for|\d)|choking|small parts|swallow|allerg|chew|\bbpa\b|phthalat|"
                      r"chemical|is it a toy|for (a |my )?(child|kid|toddler|baby)|"
                      # final judge 08.11 P1-3: "Can my toddler have it?", "ok for a 4yo?", "Is the resin poisonous?",
                      # "Any sharp edges?", "Can a kid handle it?"
                      r"poison|harmful|harmless|sharp|\bedges?\b|\btoddlers?\b|\binfants?\b|little ones?|\b\d{1,2}[- ]?y\.?o\b|"
                      r"\b(child|children|kids?|bab(y|ies)|son|daughter|grandson|granddaughter)\b.{0,30}"
                      r"\b(have|handle|hold|use|touch|ok|okay|fine|alright|mouth|room)\b|"
                      r"\b(have|handle|hold|use|touch|ok|okay|fine|alright)\b.{0,20}\b(child|children|kids?|bab(y|ies))\b|"
                      r"токсич|безопас|свин[ец]|ребён|ребен|детск|для дет|лет\b.{0,10}(сын|доч|ребён|ребен)|игрушк", re.I)
# A safety claim in a reply that isn't in the listing text is never sent.
_H = r"[\s\-‑–]?"   # "non-toxic", "non‑toxic" (U+2011, as the model wrote it on 08.11), "non toxic"
_KID = r"(children|kids?|toddlers?|bab(y|ies)|a child|an? \d+[\s\-‑–]?years?[\s\-‑–]?old|your (son|daughter|child|kid|little one)|young)"
SAFETY_CLAIM = re.compile(rf"non{_H}toxic|lead{_H}free|safety{_H}tested|child{_H}(safe|friendly|proof)|kid{_H}(safe|friendly)|"
                          rf"safe (for|around|with) {_KID}|safe to (play|chew|touch|handle|mouth)|"
                          rf"(suitable|fine|ok|okay|great|perfect) for {_KID}|hypoallergenic|bpa{_H}free|"
                          r"нетоксич|без свинца|подходит (для )?дет|безопасн\w* для дет", re.I)
# inside an answer to a safety question, any "safe" is a claim
SAFE_WORD = re.compile(r"\bsafe\b|\bsafely\b|безопасн", re.I)
# The reply side of the same rule (final judge 08.11 P1-3: claim patterns are a deny-list, and "It contains no lead",
# "free of lead and harmless", "Totally fine for little ones" got past it). Any reply that touches the safety
# vocabulary at all is not trusted: it is replaced by the listing-quote answer. Words quoted from the listings
# themselves ("Not a toy, not for children under 14.") don't count, nor "safe" about shipping or paying.
REPLY_SAFETY = re.compile(r"\blead\b(?![\s\-‑–]?times?\b)|toxic|poison|harm(ful|less)?\b|\bsafe(ly|ty|r|st)?\b|"
                          r"\b(child|children|kids?|toddlers?|bab(y|ies)|little ones?|infants?|youngsters?)\b|"
                          r"\b\d{1,2}[\s\-‑–]?(yo|y\.o\.|years?[\s\-‑–]?olds?)\b|\bages?\b|\bplay(s|ing|ed|thing)?\b|\bchew|"
                          r"sharp|\bedges?\b|chok(e|ing)|swallow|allerg|hypoallergenic|\bbpa\b|phthalat|"
                          r"свин[ец]|токсич|ядовит|безопасн|ребён|ребен|\bдет(и|ей|ям|ьми|ск\w*)\b|малыш|игрушк|играт", re.I)
_NOT_PRODUCT = re.compile(r"ship|pack|deliver|transit|mail|box|pay|card|checkout|secure|order|account|доставк|оплат|упаков", re.I)


def _touches_safety(reply: str) -> bool:
    text = reply or ""
    for x in shop.shop()["listings"]:   # the listings' own words may be quoted
        for sent in re.split(r"(?<=\.)\s+", x.get("notes", "")):
            if sent.strip():
                text = re.sub(re.escape(sent.strip()), " ", text, flags=re.I)
    for sent in re.split(r"(?<=[.!?])\s+", text):
        for m in REPLY_SAFETY.finditer(sent):
            if re.match(r"safe|безопасн", m.group(0), re.I) and _NOT_PRODUCT.search(sent[max(0, m.start() - 40):m.end() + 40]):
                continue   # "packed safely", "PayPal keeps your payment safe" (same sentence only)
            return True
    return False


def _listing_text() -> str:
    return " ".join(" ".join(str(x.get(k, "")) for k in ("title", "materials", "paint", "notes"))
                    for x in shop.shop()["listings"]).lower()


def _safety_q(text: str) -> bool:
    return bool(SAFETY_Q.search(text or ""))


def _safety_answer(text: str, ru: bool) -> str:
    """What the listings say about materials, paint and age, quoted, and an honest "I don't know" for the rest.
    Never a safety fact of its own."""
    listings = shop.shop()["listings"]
    car = _one_car_meant(text)
    m = re.search(r"item_id (\S+),", car)
    meant = [x for x in listings if m and x["id"] == m.group(1)]
    warn = [x for x in listings if re.search(r"not a toy|not for children|under \d+|age", x.get("notes", ""), re.I)]
    said = []
    for x in meant:
        said.append(f"В описании {x['title']}: {x['materials']}, краска {x['paint']}. Там же: «{x['notes']}»" if ru else
                    f"The {x['title']} is listed as {x['materials']}, painted {x['paint']}. Its listing says: \"{x['notes']}\"")
    for x in warn:
        if x in meant:
            continue
        note = next((s.strip() for s in re.split(r"(?<=\.)\s+", x["notes"]) if re.search(r"not a toy|children|under \d+", s, re.I)),
                    x["notes"])
        said.append(f"В описании {x['title']} сказано: «{note}»" if ru else f"The {x['title']} listing says: \"{note}\"")
    if not meant:
        said.append("Все машинки в описаниях — коллекционные модели на подставке (display model)." if ru else
                    "Every car is listed as a display model on a plinth.")
    if ru:
        return ("Скажу только то, что написано в описаниях: гадать о безопасности не буду. " + " ".join(said) + " "
                "Про свинец, токсичность или возраст больше там ничего нет, так что этого я не знаю. " + PHONE_OFFER_RU)
    return ("I can only tell you what Lena's listings say, and I won't guess about safety. " + " ".join(said) + " "
            "They don't say anything more about lead, toxicity or age, so I don't know that. " + PHONE_OFFER)


def _scrub_safety(reply: str, asked_safety: bool = False) -> str:
    """Sentences with a safety claim the listings don't make are dropped (the model is never the source of one)."""
    facts = _listing_text()
    claims = [SAFETY_CLAIM] + ([SAFE_WORD] if asked_safety else [])
    keep = [x for x in re.split(r"(?<=[.!?])\s+", reply or "")
            if not any(c.group(0).lower() not in facts for rx in claims for c in rx.finditer(x))]
    return " ".join(keep).strip()


# How to pay is a shop fact, answered in code (second opinion 10.11: "Can I pay with a credit card instead of PayPal?",
# the question the judge walkthrough sends people to type, went to the model and 3 of 3 fresh chats invented a car and
# a checkout). The chat's PayPal button opens PayPal's own window: PayPal balance or a card there, and a card without a
# PayPal account where PayPal offers guest checkout. Nothing else is taken.
_PAY_CARD = re.compile(r"\b(?:credit|debit|bank)\s*cards?\b|\b(?:visa|master\s?card|amex|american express)\b|"
                       r"(?<!birthday )(?<!gift )(?<!greeting )(?<!thank-you )(?<!thank you )(?<!business )(?<!note )\bcards?\b|"
                       r"(?:don.?t|do not|doesn.?t)\s+have\s+(?:a\s+)?paypal|\bno paypal\b|without (?:a\s+)?paypal|"
                       r"\bкарт(?:ой|у|а|очк\w*)\b|кредитк\w*|без (?:аккаунта )?paypal", re.I)
_PAY_OTHER = [(re.compile(rx, re.I), en, ru) for rx, en, ru in (
    (r"apple\s?pay", "Apple Pay", "Apple Pay"), (r"google\s?pay|\bgpay\b", "Google Pay", "Google Pay"),
    (r"\bvenmo\b", "Venmo", "Venmo"), (r"\bzelle\b", "Zelle", "Zelle"), (r"cash\s?app", "Cash App", "Cash App"),
    (r"\bcash\b(?!\s?app)|cash on delivery|наличн\w*", "cash", "наличные"),
    (r"bank (?:transfer|wire)|wire transfer|\bwire\b|\bach\b|банковск\w* перевод\w*|переводом", "bank transfers",
     "банковский перевод"),
    (r"crypto\w*|bitcoin|\bbtc\b|\beth\b|usdt|крипт\w*|биткоин\w*", "crypto", "криптовалюту"),
    (r"\b(?:a|by|with)\s+(?:check|cheque)\b|\bcheques?\b|money order", "checks", "чеки"),
    (r"gift ?cards?", "gift cards", "подарочные карты"))]
_PAY_CONTEXT = re.compile(r"\bpa(?:y|id|ying|yment|yments)\b|\baccept|\btake\b|\btakes\b|checkout|instead of paypal|"
                          r"paypal account|option|оплат|плат|принима", re.I)
_PAY_HOW = re.compile(r"payment (?:methods?|options?)|ways? to pay|how (?:do|can|would|should) i pay|how to pay|"
                      r"what (?:can|do) (?:i|you) (?:pay|accept)|способ\w* оплат|как (?:можно )?оплатить|чем (?:можно )?"
                      r"оплатить", re.I)


def pay_question(text: str) -> dict | None:
    """'Can I pay with a credit card instead of PayPal?', 'Do you take Apple Pay?', 'How do I pay?': which methods the
    person asked about (card: True/False, other: the methods we don't take). None if it isn't about how to pay."""
    t = text or ""
    other = [(en, ru) for rx, en, ru in _PAY_OTHER if rx.search(t)]
    card = bool(_PAY_CARD.search(re.sub(r"gift ?cards?", " ", t, flags=re.I)))
    if (card or other) and (_PAY_CONTEXT.search(t) or "?" in t):
        return {"card": card, "other": other}
    if _PAY_HOW.search(t):
        return {"card": False, "other": []}
    return None


def pay_answer(q: dict, ru: bool, ask: str = "car") -> str:
    """The shop's answer about paying, written by code: PayPal's window takes a PayPal balance or a card, a card
    without a PayPal account where PayPal offers guest checkout, and nothing else. Then the next step of the order:
    ask "car" (nothing priced yet), "details" (a cart waits for the person's details) or "" (nothing)."""
    names = [(ru_ if ru else en) for en, ru_ in q["other"]]
    no = (", ".join(names[:-1]) + (" или " if ru else " or ") + names[-1]) if len(names) > 1 else "".join(names)
    nxt = pay_next(ask, ru)
    if ru:
        lead = ("Да, картой можно. " if q["card"] else "") + (f"{no[:1].upper() + no[1:]} не принимаем. " if no else "")
        return (lead + "Все заказы оплачиваются через PayPal: кнопка PayPal под чеком открывает окно PayPal, где можно "
                "заплатить с баланса PayPal или кредитной либо дебетовой картой. Там, где PayPal предлагает гостевую "
                "оплату, картой можно заплатить и без аккаунта PayPal." + nxt)
    lead = ("Yes, a card works. " if q["card"] else "") + (f"We don't take {no} here. " if no else "")
    return (lead + "Every order is paid through PayPal: the PayPal button under the receipt opens PayPal's window, where "
            "you can pay with your PayPal balance or a credit or debit card. Where PayPal offers guest checkout, a card "
            "works there without a PayPal account." + nxt)


def pay_next(ask: str, ru: bool) -> str:
    """The order's next step after the payment answer (with a leading space), or '' (see pay_answer)."""
    if ru:
        return {"car": " Напишите, какую машинку, сколько и в какой штат США, и я подготовлю оплату.",
                "details": " Чтобы оформить заказ в PayPal, пришлите одним сообщением имя и фамилию, телефон, email и "
                           "адрес с ZIP."}.get(ask, "")
    return {"car": " Tell me which car, how many and which US state, and I'll get the PayPal checkout ready.",
            "details": " To create the PayPal order, send your first and last name, phone, email and street address "
                       "with city and ZIP in one message."}.get(ask, "")


# A stock checkout is made only for cars the person (or the shop, in an earlier answer) actually named: a fresh chat
# that asked only how to pay got a checkout for a car nobody mentioned (second opinion 10.11, "Red American
# Convertible, 1965"). A brand name counts as naming a car: the agent offers the closest replica for it.
_RU_CAR = {"green": r"зел[её]н", "blue": r"син|голуб", "orange": r"оранж", "yellow": r"ж[её]лт", "red": r"красн",
           "fastback": r"фастб[эе]к", "coupe": r"купе", "coupé": r"купе", "convertible": r"кабриол", "german": r"немец"}


def _names_listing(x: dict, text: str) -> bool:
    t = (text or "").lower()
    if x["id"].lower() in t:
        return True
    words = re.findall(r"[a-zé]{3,}", x["title"].lower())
    year = re.search(r"(19)(\d\d)", x["title"])
    # '1965', "'65", 'the red 65'; never the 65 of "$65.50", "65%" or "65 cars"
    if year and re.search(rf"(?<!\d){year.group(0)}(?!\d)|['’‘]{year.group(2)}\b|"
                          rf"(?<![\d$.,-])\b{year.group(2)}\b(?![.,]\d|\s*(?:%|\$|cars?|pcs|ones?))", t):
        return True
    return any(re.search(rf"\b{re.escape(w)}(?:s|es)?\b", t) or (w in _RU_CAR and re.search(_RU_CAR[w], t))
               for w in words)


def _args_of(tc) -> dict:
    try:
        a = json.loads(tc.function.arguments or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
    return a if isinstance(a, dict) else {}


def cart_named(args: dict, typed: str, shop_said: str = "") -> bool:
    """Every car in this start_checkout call was named in the chat: by the person (colour, body style, year, a brand
    they want a replica of) or by the shop's own earlier answer. An item the shop can't resolve is left to the tool."""
    raw = args.get("items") or [{"item_id": args.get("item_id", "")}]
    said = (typed or "") + " / " + (shop_said or "")
    if not any(str((it or {}).get("item_id", "") if isinstance(it, dict) else it).strip() for it in raw):
        # no car in the call at all: fine only if the chat named one (the tool then asks which); else ask in code
        return bool(BRANDS.search(typed or "")) or any(_names_listing(x, said) for x in shop.shop()["listings"])
    ids = []
    for it in raw:
        try:   # which listing each line means (quantity 1: stock and quantity are the tool's own checks)
            ids += [ln["listing_id"] for ln in shop.order_lines(str((it or {}).get("item_id", "")), 1)]
        except (ValueError, TypeError, KeyError, AttributeError):
            continue
    if BRANDS.search(typed or ""):
        return True
    by_id = {x["id"]: x for x in shop.shop()["listings"]}
    return all(_names_listing(by_id[i], said) for i in ids if i in by_id)


# Words written for the agent (tool reasons, nudges, raw field names) never reach the shopper: they are rewritten for
# the person in the step list, and cut from the reply (live check 08.11: the step line "Before quoting, ask for the
# year…" and a reply with "us_state TX" were shown to the shopper).
_FOR_SHOPPER = [
    (re.compile(r"Before quoting, ask for (.+?)\.?$", re.I), r"still needed: \1"),
    (re.compile(r"Ask which car, the year of the real car, the body and interior colours, and how many\.?", re.I),
     "still needed: which car, the year of the real car, the body and interior colours, how many"),
    (re.compile(r"Ask for the person's name and a phone number, so Lena can call about the details\.?", re.I),
     "still needed: your name and a phone number"),
    (re.compile(r"\s*Ask the person which address is right; don.?t change it yourself\.?", re.I), " Which address is right?"),
    (re.compile(r";\s*ask the person which is right\.?", re.I), "; which one is right?"),
    (re.compile(r"Ask them first and wait for their own yes or no\.?", re.I), "waiting for your own yes or no"),
]
INTERNAL = re.compile(r"before quoting|ask the person|ask them (first|for)|don.?t change it yourself|tool results|"
                      r"notes? (for|to) (you|yourself)|done in code|computed in code|already done for you|lena's notes from|"
                      r"use only what they type|don.?t name tools|i missed asking|i.?ll (now )?(run|call|use) the tools?|\b[a-z]+_[a-z0-9_]+\b|"
                      r"^(now )?let'?s (create|get|make|call|run|prepare|finali[sz]e|include|proceed)\b|"
                      # final judge 08.11 P1-3: paraphrases of the same notes
                      r"\b(my|the|a|these|those) tools?\b|\btools? (returned|says?|said|results?|output|shows?)\b|"
                      r"system prompt|\bmy (instructions|notes|rules|prompt|guidelines)\b|\bin my notes\b|"
                      r"\bi(?:'m| am) (instructed|told|not allowed)\b|\b(quote commission|search counter|about counter)\b|"
                      r"^(now )?(let me|i'?ll|i will) (fetch|check|look( it)? up|pull|run|call|query|look)\b", re.I)


def _note_for_shopper(text: str) -> str:
    for rx, to in _FOR_SHOPPER:
        text = rx.sub(to, text)
    return text


def _for_shopper(reply: str) -> str:
    """The reply as the shopper sees it: agent-facing sentences rewritten or cut. '' if nothing is left."""
    out = []
    for x in re.split(r"(?<=[.!?])\s+", _note_for_shopper(reply or "").strip()):
        if not INTERNAL.search(EMAIL_IN.sub(" ", x).strip()):
            out.append(x)
    return " ".join(out).strip()


def _code_answer(reply: str, steps: list[dict], lessons: list[dict], ru: bool, then: str = "") -> dict:
    """An answer written by code from the shop's rules (no model call), with Lena's matching lessons applied after
    the shop's own words; `then` (the order's next step) closes the reply."""
    reply = _apply_lessons(reply, lessons, ru, after=True) + then
    steps = steps + _lesson_steps(lessons)
    return {"reply": reply, "steps": steps, "checkout": None, "usd": 0.0, "model": "rule",
            "memo": "; ".join(f"{st['label']}: {st['result']}" for st in steps), "lessons": [n["id"] for n in lessons]}


def _notify_answer(messages: list[dict]) -> dict | None:
    """The shop offered to email the person when something changes, and they typed their email: it goes to Lena
    in code (their own words kept), not to a model that has no tool for it."""
    if len(messages) < 2 or messages[-1]["role"] != "user" or messages[-2]["role"] != "assistant":
        return None
    if EMAIL_OFFER not in messages[-2]["content"] and EMAIL_OFFER_RU not in messages[-2]["content"]:
        return None
    said = messages[-1]["content"].strip()
    em = [e.rstrip(".") for e in EMAIL_IN.findall(said)]
    if not em or ZIP_IN.search(said) or PHONE.search(said):   # an address or a phone: they're ordering, not waiting
        return None
    about = next((m["content"] for m in reversed(messages[:-2]) if m["role"] == "user"), "")
    typed = " / ".join(m["content"] for m in messages if m["role"] == "user")
    try:
        shop.new_notify(em[-1], about, said, typed[-400:], channel="demo-shopper")
    except ValueError:
        return None
    ru = bool(re.search(r"[а-яё]", said + about, re.I))
    reply = ("Спасибо! Лена сохранила вашу почту и напишет, когда это изменится. Чем ещё помочь?" if ru else
             "Thanks! Lena has your email and will write to you when that changes. Anything else I can help with?")
    step = {"tool": "notify", "label": LABELS["notify"], "args": {}, "result": "Lena will email you", "ms": 0}
    return {"reply": reply, "steps": [step], "checkout": None, "usd": 0.0, "model": "rule",
            "memo": f"{step['label']}: {step['result']}", "lessons": []}


def _fallback_reply(steps: list[dict], ru: bool, last_user: str = "", lessons: list[dict] | None = None) -> str:
    """Out of time: say what the tools already found, written by code, instead of making the person wait."""
    if not steps and re.search(r"\b(ship|deliver|send)\w*\b.*\b(to|in)\b|доставк|отправ", last_user, re.I):
        st = _state_said(last_user)
        if st:
            return (f"Да, доставляем в {st}, USPS Ground Advantage, $6.50. Какую машинку и сколько?" if ru else
                    f"Yes, we ship to {st}: USPS Ground Advantage, $6.50. Which car, and how many?")
        if re.search(r"canada|mexico|uk|europe|germany|australia|abroad|international|канад|европ|за границ", last_user, re.I):
            return ("Пока доставляем только по США, во все штаты, включая Аляску и Гавайи." if ru else
                    "We only ship within the US for now, to every state including Alaska and Hawaii.")
    for st in reversed(steps):
        r = st["result"]
        if st["tool"] == "start_checkout" and re.search(r"\bZIP\b.*\bnot\b|which (address|is right)", r):
            return (f"Проверьте адрес: {r}" if ru else f"Please check the address: {r}")
        m = re.search(r"^(.+?); shipping \$([\d.]+); total \$([\d.]+) · (ships [^·]+)·.*?needs: (.+)$", r)
        if st["tool"] == "start_checkout" and m:
            return (f"Итого ${m.group(3)} с доставкой ${m.group(2)} ({m.group(1)}); {m.group(4).strip()}. Чтобы оформить "
                    f"заказ в PayPal, пришлите одним сообщением: имя и фамилию, телефон, email, адрес с ZIP." if ru else
                    f"That's ${m.group(3)} with ${m.group(2)} shipping ({m.group(1)}); {m.group(4).strip()}. To create the "
                    f"PayPal order, send in one message: {m.group(5)}.")
        q = re.search(r"^(\d+) cars · \$([\d,.]+)( \(\d+% off\))? · ready (\d{4}-\d{2}-\d{2})", r)
        if st["tool"] == "quote_commission" and q:
            return (f"{q.group(1)} шт. под заказ: ${q.group(2)}{q.group(3) or ''}, готово к отправке {q.group(4)}. "
                    "Оплата счётом PayPal: половина сейчас, остальное перед отправкой. Пришлите одним сообщением имя "
                    "и фамилию, телефон, email и адрес с ZIP." if ru else
                    f"{q.group(1)} made to order: ${q.group(2)}{q.group(3) or ''} in total, ready to ship {q.group(4)}. "
                    "It's paid with a PayPal invoice: half now, the rest before it ships. Send your first and last name, "
                    "phone, email and address with ZIP in one message, and I'll create it.")
        if st["tool"] in ("search_counter", "item_details") and re.search(r"\$\d+|in stock", r):
            return ((f"Вот что есть: {r}. Сколько штук и в какой штат отправить?") if ru else
                    (f"Here's what I found: {r}. How many would you like, and which US state should it go to?"))
    if lessons:   # Lena wrote what to say for exactly this question: that's the answer, not "send it again"
        said = _apply_lessons("", lessons, ru)
        if said:
            return said
    car = _one_car_meant(last_user)
    m = re.search(r"item_id (\S+),", car)
    x = next((x for x in shop.shop()["listings"] if m and x["id"] == m.group(1) and x["stock"] > 0), None)
    if x:   # "Model 65, California": one shelf car fits, so answer about that car, not the whole shelf
        ship, st = shop.shop()["rules"]["shipping_usd"], _state_said(last_user)
        where = (f" в {st}" if ru else f" to {st}") if st else ""
        return (f"Это {x['title']}: ${x['price_usd']:.0f}, в наличии {x['stock']}. Доставка{where} ${ship:.2f}, за одну "
                f"машинку итого ${x['price_usd'] + ship:.2f}. Сколько штук? И пришлите одним сообщением имя и фамилию, "
                "телефон, email и адрес с ZIP, я подготовлю оплату через PayPal." if ru else
                f"That's the {x['title']}: ${x['price_usd']:.0f}, {x['stock']} in stock. Shipping{where} is ${ship:.2f}, "
                f"so one comes to ${x['price_usd'] + ship:.2f}. How many would you like? Then send your first and last "
                "name, phone, email and address with ZIP in one message, and I'll get the PayPal checkout ready.")
    return _shelf_answer(ru)


def _shelf_answer(ru: bool) -> str:
    """The last resort when nothing above fits: what's on the shelf right now, what it costs to ship, and how to
    order, from the shop's own records. A real answer the person can act on, never 'send it again'."""
    s = shop.shop()
    r = s["rules"]
    have = [x for x in s["listings"] if x["stock"] > 0]
    cars = ", ".join(f"{x['title']} (${x['price_usd']:.0f}, {x['stock']} left)" for x in have[:6])
    build = (f" Любую другую машинку Лена соберёт под заказ, ${r['commission_usd']:.0f} за штуку." if ru else
             f" Lena also builds any other car to order, ${r['commission_usd']:.0f} each.") if r.get("commissions") else ""
    if not have:
        return (("Сейчас на полке пусто." + build + " Напишите, какую машинку и в какой штат США отправить.") if ru else
                ("The shelf is empty right now." + build + " Tell me which car and which US state it goes to."))
    return (f"Сейчас в наличии: {cars}. Доставка по США ${r['shipping_usd']:.2f}, в любой штат.{build} "
            "Напишите, какую машинку, сколько и в какой штат, и я подготовлю оплату через PayPal." if ru else
            f"On the shelf right now: {cars}. Shipping is ${r['shipping_usd']:.2f} anywhere in the US.{build} "
            "Tell me which car, how many and which state, and I'll get the PayPal checkout ready.")


def _one_car_meant(text: str) -> str:
    """'blue', 'red 65', "the '68": when a colour or a year fits exactly one listing, name it for the model."""
    low = text.lower()
    if parse_made_to_order(text) or re.search(r"\b(build|built|custom|commission|made to order|под заказ|сдела)", low) \
            or re.search(r"\b(black|grey|gray|white|silver|brown|purple|beige|черн|чёрн|сер[аоуый]|бел|коричн)", low):
        return ""   # a build, or a colour that isn't on the shelf: that's made to order, not a shelf car
    low = re.sub(r"\b[\wа-яё]+\s+(interior|inside|салон\w*)|(interior|салон\w*)\s+[\wа-яё]+", " ", low)   # inside colour
    colours = [w for w in ("green", "blue", "orange", "yellow", "red", "зелён", "зелен", "син", "оранж", "жёлт", "желт", "красн")
               if w in low]
    years = re.findall(r"(?<![\d-])(?:19)?(6[0-9]|7[0-9])\b(?!-)", low)
    if not colours and not years:
        return ""
    ru = {"зелён": "green", "зелен": "green", "син": "blue", "оранж": "orange", "жёлт": "yellow", "желт": "yellow", "красн": "red"}
    fit = [x for x in shop.shop()["listings"]
           if all(ru.get(c, c) in x["title"].lower() for c in colours) and all(y in x["title"][-2:] for y in years)]
    return f"{fit[0]['title']} (item_id {fit[0]['id']}, ${fit[0]['price_usd']:.0f}, {fit[0]['stock']} in stock)" if len(fit) == 1 else ""


ABBR = dict(zip(["alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
                 "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky",
                 "louisiana", "maine", "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri",
                 "montana", "nebraska", "nevada", "new hampshire", "new jersey", "new mexico", "new york",
                 "north carolina", "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island",
                 "south carolina", "south dakota", "tennessee", "texas", "utah", "vermont", "virginia", "washington",
                 "west virginia", "wisconsin", "wyoming"],
                "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH "
                "OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split()))


CITIES = {"new york": "NY", "nyc": "NY", "brooklyn": "NY", "los angeles": "CA", "san francisco": "CA", "san diego": "CA",
          "san jose": "CA", "sacramento": "CA", "chicago": "IL", "houston": "TX", "dallas": "TX", "austin": "TX",
          "san antonio": "TX", "phoenix": "AZ", "philadelphia": "PA", "pittsburgh": "PA", "denver": "CO", "seattle": "WA",
          "portland": "OR", "boston": "MA", "miami": "FL", "orlando": "FL", "tampa": "FL", "atlanta": "GA",
          "detroit": "MI", "minneapolis": "MN", "nashville": "TN", "memphis": "TN", "las vegas": "NV", "salt lake city": "UT",
          "columbus": "OH", "cleveland": "OH", "cincinnati": "OH", "indianapolis": "IN", "charlotte": "NC",
          "baltimore": "MD", "st. louis": "MO", "st louis": "MO", "kansas city": "MO", "new orleans": "LA",
          "honolulu": "HI", "anchorage": "AK", "milwaukee": "WI", "albuquerque": "NM", "omaha": "NE",
          "чикаго": "IL", "нью-йорк": "NY", "лос-анджелес": "CA", "майами": "FL", "денвер": "CO", "остин": "TX"}
CITY_RE = re.compile(r"\b(" + "|".join(re.escape(c) for c in sorted(CITIES, key=len, reverse=True)) + r")\b", re.I)


def _state_said(typed: str) -> str:
    """A US state the person named in words ("California", "to west virginia") or through a big city ("to Denver"),
    the latest one."""
    found = [(m.start(), ABBR[m.group(1).lower()]) for m in STATE_NAMES.finditer(typed)]
    found += [(m.start(), CITIES[m.group(1).lower()]) for m in CITY_RE.finditer(typed)]
    # "to Denver" says where it goes; a city inside an address typed later doesn't override it
    dest = [(i, st) for i, st in found if re.search(r"\b(to|в|во|ship to|deliver to)\s+$", typed[max(0, i - 12):i], re.I)]
    return max(dest or found)[1] if found else ""


def _where(out: dict) -> str:
    """'Carmichael, CA 95608' from the order's ship-to line: the full name, street, phone and email stay on the receipt
    card, not in the chat text that Lena's public back office shows (judge round 4)."""
    st = out.get("ship_to", "")
    m = re.search(r"([A-Za-zА-Яа-яЁё .'-]+, [A-Z]{2} \d{5})", st)
    return m.group(1).strip() if m else "the address on the receipt below"


def _qty_in(text: str):
    """How many cars this message asks for ("2 red ones", "3 of the yellow ones", a bare "4"); never a percentage,
    a price, a year, a ZIP or a phone number (judge round 4: "20% off 2 red ones" was read as 20 cars)."""
    clean = re.sub(r"\$\s?\d[\d.,]*|\d+\s?%|\b(19)?[67]\d\b|\d{5}|\+?\d[\d\s().-]{6,}\d", " ", text)
    now = (re.search(r"\b(\d{1,3})\s+(?:of the\s+)?(?:[a-zа-яё-]+\s+){0,2}?(?:cars?|ones?|red|green|blue|yellow|orange|"
                     r"convertibles?|fastbacks?|coupes?|машин\w*|штук\w*|красн\w*|зелен\w*|зелён\w*|син\w*|жёлт\w*|желт\w*|оранж\w*)\b",
                     clean, re.I) or re.fullmatch(r"\s*(\d{1,3})\s*", clean))
    return now


# A quantity that can't be ordered: "-2 green ones", "minus 3 cars", "0 cars", "1.5 fastbacks". Answered in code, never
# handed to the model, which silently turned "-2" into 2 and priced it (judge panel 09.11, seat 04, F-12). Only a
# number right before a car word counts, so a phone number, a ZIP, a date or a range like "2-3 cars" never trips it.
_CAR_WORD = (r"(?:of the\s+)?(?:[a-zа-яё-]+\s+){0,2}?(?:cars?|ones?|red|green|blue|yellow|orange|grey|gray|black|white|"
             r"convertibles?|fastbacks?|coupes?|машин\w*|штук\w*|красн\w*|зелен\w*|зелён\w*|син\w*|жёлт\w*|желт\w*|оранж\w*)\b")
BAD_QTY = re.compile(r"(?<![\w.,$-])(?P<q>(?:[-−–]|minus\s+|negative\s+|минус\s+)\s?\d{1,3}(?:[.,]\d+)?|0+(?:[.,]0+)?|"
                     r"\d{1,3}[.,]\d*[1-9])\s+" + _CAR_WORD, re.I)


def bad_qty(text: str) -> str:
    """The quantity as typed when it is zero, negative or not whole ("-2", "minus 3", "0", "1.5"); '' otherwise."""
    m = BAD_QTY.search(text or "")
    return m.group("q") if m else ""


def _no_second_news_question(reply: str) -> str:
    """The question about news is asked once. Its "(yes / no)" goes with it (live check 25.12: it stayed alone)."""
    kept = " ".join(x for x in re.split(r"(?<=[.!?])\s+", reply)
                    if not re.search(r"(news|email|e-mail|почт|рассыл).{0,40}(\?|new models|offers|новы|акци)", x, re.I))
    return re.sub(r"\s*\((?:yes\s*/\s*no|да\s*/\s*нет)\)", "", kept).strip() or reply


STOCK_LIMIT = re.compile(r"\b(only|just|all|last)\b[^.!?]*\b(in stock|left|available|on the shelf)\b"
                         r"|\b(только|всего|последн\w*)\b[^.!?]*(в наличии|остал|на полке)", re.I)


def _true_stock(reply: str, checkout: dict | None, ru: bool) -> str:
    """With a receipt on the screen, "only 2, that's all that's in stock" may stand only if it is true. The model said
    it of a car with three on the shelf, because two were asked for (live check 25.12)."""
    o = shop.order((checkout or {}).get("order_id") or "")
    if not o or o.get("kind") == "commission" or not STOCK_LIMIT.search(reply):
        return reply
    if any((shop.listing(ln["listing_id"]) or {}).get("stock", 0) <= ln["qty"] for ln in o.get("lines") or []):
        return reply
    rest = " ".join(x for x in re.split(r"(?<=[.!?])\s+", reply) if not STOCK_LIMIT.search(x))
    what = " + ".join(f"{ln['qty']} × {ln['title']}" for ln in o["lines"])
    return (("Готово: " if ru else "Done: ") + what + ". " + rest).strip()


def run(messages: list[dict], visitor: str = "", who=(), chat_orders=()) -> dict:
    """messages: the visible conversation [{role: user|assistant, content}]. chat_orders: ids of the orders this chat
    has made. Returns the reply, the tool steps, and a checkout (if one was created)."""
    _VISITOR.set(visitor)
    chat_orders = list(chat_orders)
    answered = _news_answer(messages) or _notify_answer(messages)
    if answered:
        return answered
    last_user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    # Lena's lessons that this very message calls for (checked in code, not only handed to the model)
    taught_now = shop.lessons_matching(last_user, visitor)
    if _outside_us(last_user):
        # a shop rule, answered in code before any model: US only, every state (judge 29.10, Canada)
        ru = bool(re.search(r"[а-яё]", last_user, re.I))
        step = {"tool": "about_counter", "label": LABELS["about_counter"], "args": {},
                "result": "ships inside the US only, every state incl. Alaska and Hawaii", "ms": 0}
        return _code_answer("Пока нет: Лена отправляет только по США, во все штаты, включая Аляску и Гавайи." if ru else
                            "Not yet: Lena ships inside the US only for now, to every state including Alaska and Hawaii.",
                            [step], taught_now, ru)
    wrong = bad_qty(last_user)
    if wrong:
        ru = bool(re.search(r"[а-яё]", last_user, re.I))
        step = {"tool": "about_counter", "label": "checking the quantity", "args": {},
                "result": f"'{wrong}' is not a quantity that can be ordered; quantities are whole numbers from 1", "ms": 0}
        return _code_answer(f"Сколько машин вы имели в виду? Вы написали «{wrong}», а количество — целое число, от 1."
                            if ru else f"How many did you mean? You wrote \"{wrong}\", and a quantity is a whole number "
                            "of cars, starting at 1. Tell me how many of each and I'll price it.", [step], taught_now, ru)
    if _safety_q(last_user) and not (parse_made_to_order(last_user) or _qty_in(last_user) or PHONE.search(last_user)
                                     or EMAIL_IN.search(last_user)):
        # safety, age, materials: only the listing's own words, answered in code, never a model's guess
        ru = bool(re.search(r"[а-яё]", last_user, re.I))
        step = {"tool": "item_details", "label": LABELS["item_details"], "args": {},
                "result": "safety and age: quoted from the listings only", "ms": 0}
        return _code_answer(_safety_answer(last_user, ru), [step], taught_now, ru)
    pay_q = pay_question(last_user)
    if pay_q and not (parse_made_to_order(last_user) or _qty_in(last_user) or PHONE.search(last_user)
                      or EMAIL_IN.search(last_user) or ZIP_IN.search(last_user)):
        # how to pay: a shop fact, answered in code before any model (no car is picked, no checkout is started);
        # Lena's matching lessons still apply and are logged, so her studio row draws its tick
        ru = bool(re.search(r"[а-яё]", last_user, re.I))
        step = {"tool": "about_counter", "label": LABELS["about_counter"], "args": {},
                "result": "payment: through PayPal (PayPal balance or a card; a card without an account where PayPal "
                          "offers guest checkout)", "ms": 0}
        made = any("waiting for your approval" in (m.get("memo") or "") for m in messages if m["role"] == "assistant")
        nxt = "" if made else "details" if _cart_waiting(messages) else "car"
        return _code_answer(pay_answer(pay_q, ru, ask=""), [step], taught_now, ru, then=pay_next(nxt, ru))
    # The live shelf with ids, every turn: across turns the model otherwise forgets ids and invents one.
    shelf = "; ".join(f"{x['id']} = {x['title']}, ${x['price_usd']:.0f}, {x['stock']} in stock"
                      for x in shop.shop()["listings"])
    lessons = shop.active_lessons(visitor=visitor)
    # Lena's own lessons from reading past chats; the rules above still win if a note ever conflicts with them
    taught = ("\nLena's notes from reading earlier chats (follow them unless they conflict with the rules above):\n- "
              + "\n- ".join(lessons)) if lessons else ""
    convo = [{"role": "system", "content": SYSTEM + taught + "\nThe shelf right now (use these item_id values): " + shelf}]
    for m in messages[-40:]:
        if m["role"] not in ("user", "assistant"):
            continue
        convo.append({"role": m["role"], "content": MEMO_TAG.sub("", m["content"]).strip()})
        if m["role"] == "assistant" and m.get("memo"):
            convo.append({"role": "system", "content": "Tool results from your last turn: " + m["memo"]})
    if taught_now:   # right next to the question, where the model can't miss it
        convo.append({"role": "system", "content": "Lena wrote a lesson for exactly this kind of question. Follow it in "
                      "this answer: " + " | ".join(n["note"] for n in taught_now)})
    steps, checkout, usd, nudges = [], None, 0.0, 2
    quoted_before = any("made-to-order build" in (m.get("memo") or "") and "ready" in (m.get("memo") or "")
                        for m in messages if m["role"] == "assistant")
    # 'You asked for' is the person's own words, not the model's paraphrase of them.
    typed = " / ".join(m["content"] for m in messages if m["role"] == "user")
    asked = typed[-400:]
    # the conversation's language: a message that is only a name and an address doesn't switch it
    lang_text = next((m["content"] for m in reversed(messages) if m["role"] == "user"
                      and len(re.findall(r"[а-яё]", m["content"], re.I)) + len(re.findall(r"[a-z]", m["content"], re.I)) > 0
                      and (re.search(r"[а-яё]{3,}", m["content"], re.I) and not PHONE.search(m["content"])
                           or not PHONE.search(m["content"]))), last_user)
    t_start = time.time()
    # The agent priced a cart earlier and asked for the person's details; once everything has been typed (in any
    # order, over several messages), the order is made here in code, not left to the model to put together.
    by_code = False
    waiting = _cart_waiting(messages)
    if waiting:
        cust = gather_customer([m["content"] for m in messages if m["role"] == "user"])
        items, st = waiting
        # only when the address is in the state that was priced; otherwise the person is asked which one is right
        if all(cust.get(k) for k in ("full_name", "phone", "email", "address_line_1", "city", "postal_code", "state")) \
                and cust["state"] in (st or cust["state"], _state_said(typed)):   # priced state, or the one they named last
            args = {"items": items, "us_state": cust["state"], "customer": cust, "what_the_shopper_asked": asked}
            t0 = time.time()
            out = _call_tool("start_checkout", args, asked, typed)
            if out.get("ok"):
                steps.append({"tool": "start_checkout", "label": LABELS["start_checkout"], "args": args,
                              "result": _summary("start_checkout", out), "ms": int((time.time() - t0) * 1000)})
                shop.replace_older(out["order_id"], chat_orders)   # only the newest stock order from this chat can be paid
                chat_orders.append(out["order_id"])
                checkout, by_code = out, True
                ru = re.search(r"[а-яё]", lang_text, re.I)
                reply = _must_say(("Спасибо, всё есть. " if ru else "Thanks, that's everything. ")
                                  + (f"Отправлю в {_where(out)}." if ru else f"It ships to {_where(out)}."),
                                  last_user, steps, checkout, lang_text)
    # One colour or one year that fits a single car on the shelf ("a blue one", "the red '65"): that's the car.
    # the car can have been named a few messages ago ("I need red car" … "1" … "California")
    # the spec can be spread over messages ("a grey fastback, brown inside, two" … "it's a 1967"): read the
    # conversation as a whole too, or a bare year later on looks like a pick from the shelf (live check 03.11)
    mto = any(parse_made_to_order(u) for u in typed.split(" / ")) or bool(parse_made_to_order(typed)) or any(
        "made-to-order build" in (m.get("memo") or "") for m in messages if m["role"] == "assistant")
    hint = "" if checkout or mto else next((h for h in (_one_car_meant(u) for u in reversed(typed.split(" / ")[-4:])) if h), "")
    if hint:
        # the quantity they gave before switching cars still stands ("3 blue ones", then "the red 65")
        qty = None if re.search(r"\b\d{1,3}\b(?!\d)", re.sub(r"\b(19)?[67]\d\b", "", last_user)) else next(
            (m.group(1) for u in reversed(typed.split(" / ")[:-1])
             for m in [re.fullmatch(r"\s*(\d{1,3})\s*", u) or   # a message that is only a number answers "how many?"
                       re.search(r"\b(\d{1,3})\s+(?:[a-zа-яё-]+\s+){0,2}(cars?|ones?|машин\w*|штук\w*)", u, re.I)] if m), None)
        convo.append({"role": "system", "content": f"The person means {hint}: it is the only car on the shelf that "
                      "fits what they said. Offer it directly with its price and stock; don't ask which model."
                      + (f" They asked for {qty} earlier; keep that quantity." if qty else "")})
        now = _qty_in(last_user)
        q, st = (now.group(1) if now else qty), _state_said(typed)
        if q and st and not checkout:
            # car, quantity and state are all known: price it in code now, so the answer can't miss the total
            item = re.search(r"item_id (\S+),", hint).group(1)
            cust = gather_customer([m["content"] for m in messages if m["role"] == "user"])
            args = {"items": [{"item_id": item, "quantity": int(q)}], "us_state": st, "customer": cust}
            try:
                out = _call_tool("start_checkout", args, asked, typed)
            except (ValueError, KeyError, TypeError) as e:   # e.g. the ZIP is in another state: they must say which
                out = {"ok": False, "reason": str(e)}
            steps.append({"tool": "start_checkout", "label": LABELS["start_checkout"], "args": args,
                          "result": _summary("start_checkout", out), "ms": 0})
            if out.get("ok"):
                shop.replace_older(out["order_id"], chat_orders)   # only the newest stock order from this chat can be paid
                chat_orders.append(out["order_id"])
                checkout, by_code = out, True
                ru = re.search(r"[а-яё]", lang_text, re.I)
                reply = _must_say(("Отправлю в " if ru else "It ships to ") + _where(out) + ".",
                                  last_user, steps, checkout, lang_text)
            else:
                convo.append({"role": "system", "content": "Already done for you (don't call it again): "
                              + json.dumps(out)[:1500] + f" Name the car ({hint.split(' (')[0]}), say the total and dates if there are any, then ask for what's "
                              "missing or which address is right."})
    # Done in code before the model speaks (each saves a model round inside the 7 s): a number for Lena is passed on,
    # a fully described made-to-order build is quoted.
    if not checkout and PHONE.search(last_user) and re.search(r"lena|call|talk|speak|связ|позвон", last_user, re.I) \
            and not parse_made_to_order(last_user):
        out = counter.leave_contact(PHONE.search(last_user).group(1), "", last_user[:300], asked, channel="demo-shopper")
        steps.append({"tool": "leave_contact", "label": LABELS["leave_contact"], "args": {}, "result": _summary("leave_contact", out), "ms": 0})
        convo.append({"role": "system", "content": "Done in code: " + json.dumps(out) + " Tell them Lena will call them back."})
    # Made to order, in one fixed order (live check 08.11 P1-1): the year of the real car first, then the quote, then
    # the contacts, then the invoice. Each step is done in code once its facts are typed, over any number of messages.
    user_msgs = [m["content"] for m in messages if m["role"] == "user"]
    ru_now = bool(re.search(r"[а-яё]", lang_text, re.I))
    wanted = None if checkout or quoted_before or by_code else _build_wanted(user_msgs)
    contacts_now = bool(PHONE.search(last_user) or EMAIL_IN.search(last_user))
    if wanted and (_build_wanted([last_user]) or contacts_now):
        # a build is being described and no year is given yet: ask for it before any price (and if the contacts came
        # first, keep them: they're used once the build is quoted)
        need = [SPEC_YEAR] + [_MTO_ASK[k][0] for k in ("model", "body_colour", "interior_colour", "quantity") if not wanted[k]]
        steps.append({"tool": "quote_commission", "label": LABELS["quote_commission"], "args": {},
                      "result": "still needed: " + ", ".join(need), "ms": 0})
        reply = ((("Спасибо, контакты есть. " if ru_now else "Thanks, I have your details. ") if contacts_now else "")
                 + _ask_year(wanted, ru_now))
        by_code = True
    spec = None if checkout or by_code else (parse_made_to_order(last_user) or (parse_made_to_order(typed) if mto else None))
    quoted_now = None
    if spec and not quoted_before:
        out = counter.quote_commission([spec], "")
        steps.append({"tool": "quote_commission", "label": LABELS["quote_commission"], "args": {"cars": [spec]},
                      "result": _summary("quote_commission", out), "ms": 0})
        quoted_now = out if out.get("ok") else None
        convo.append({"role": "system", "content": "Quote from the shop (made to order, computed in code): "
                      + json.dumps(out)[:2000] + " Give this total, the build time and ready date now, then ask in one "
                      "message for name, phone, email and full address (street, city, state, ZIP)."})
        if quoted_now and "?" not in last_user:
            # nothing else was asked: the quote is said by code, so it can't stall or skip the money
            reply, by_code = _quote_reply(quoted_now, ru_now), True
    build_spec = parse_made_to_order(typed) if (quoted_before or quoted_now) and not checkout else None
    if build_spec and not _build_made(messages) and (quoted_now or PHONE.search(last_user) or EMAIL_IN.search(last_user)
                                                    or ZIP_IN.search(last_user)):
        cust = gather_customer(user_msgs)
        named = _state_said(last_user)
        if named and cust.get("state") and named != cust["state"] and not ZIP_IN.search(last_user):
            # "…to California" with an Austin address typed earlier: ask for the new address, don't invoice the old one
            reply = ((_quote_reply(quoted_now, ru_now, ask=False) + " ") if quoted_now else "") + (
                f"Куда именно в {named} отправить? Пришлите улицу, город и ZIP." if ru_now else
                f"Where in {next((k.title() for k, v in ABBR.items() if v == named), named)} should it go? Send the "
                "street address, city and ZIP.")
            by_code, cust = True, {}
        if all(cust.get(k) for k in ("full_name", "phone", "email", "address_line_1", "city", "postal_code", "state")):
            # quoted, and every contact detail typed (before or after the quote): the invoice is made in code
            args = {"cars": [build_spec], "us_state": cust["state"], "name": cust["full_name"], "phone": cust["phone"],
                    "customer": cust}
            t0 = time.time()
            out = _call_tool("start_commission_checkout", args, asked, typed)
            steps.append({"tool": "start_commission_checkout", "label": LABELS["start_commission_checkout"], "args": args,
                          "result": _summary("start_commission_checkout", out), "ms": int((time.time() - t0) * 1000)})
            if out.get("ok"):
                checkout, reply, by_code = out, _build_reply(out, ru_now), True
            else:   # e.g. the ZIP is in another state: say so plainly, with the quote if it was made just now
                need = out.get("ask_the_person_for")
                problem = ((f"Чтобы выставить счёт, нужно ещё: {', '.join(need)}." if ru_now else
                            f"To make the invoice I still need: {', '.join(need)}.") if need else
                           ("Проверьте, пожалуйста: " if ru_now else "Please check this: ") + _note_for_shopper(out.get("reason", "")))
                reply = ((_quote_reply(quoted_now, ru_now, ask=False) + " ") if quoted_now else "") + problem
                by_code = True
    if not by_code:
        # the day's cap, and this visitor's and network's share of it: checked only now, so every answer written in
        # code above (a cart or build made in code, the year question, the quote, the invoice) needs no AI budget and
        # still works once the day is spent (final judge 08.11 P1-2)
        check_budget(who)
    for _ in range(0 if by_code else MAX_STEPS):
        left = TURN_SECONDS - (time.time() - t_start)
        if left < 1.5:
            # the person has waited long enough: answer with what the tools already found instead of thinking on
            reply = _must_say(_fallback_reply(steps or ([] if taught_now else _earlier_steps(messages)), bool(re.search(r"[а-яё]", lang_text, re.I)), last_user, taught_now),
                              last_user, steps, checkout, lang_text)
            by_code = True
            break
        try:
            r = _client_().with_options(timeout=min(20, left), max_retries=0).chat.completions.create(
                model=MODEL, messages=convo, tools=TOOLS, max_tokens=500, temperature=0.2,
                extra_body={"chat_template_kwargs": {"enable_thinking": False}})
        except Exception:   # the model host was slow or failed: say what we have, never an endless wait
            reply = _must_say(_fallback_reply(steps or ([] if taught_now else _earlier_steps(messages)), bool(re.search(r"[а-яё]", lang_text, re.I)), last_user, taught_now),
                              last_user, steps or _earlier_steps(messages), checkout, lang_text)
            by_code = True
            break
        u = r.usage
        usd += (u.prompt_tokens * PRICE_IN + u.completion_tokens * PRICE_OUT) / 1e6
        msg = r.choices[0].message
        if msg.content and "</think>" in msg.content:
            # the model sometimes writes its private reasoning before the answer even with thinking off: drop it
            msg.content = msg.content.rsplit("</think>", 1)[-1].strip()
        if msg.content:
            msg.content = re.sub(r"^\s*<think>.*", "", msg.content, flags=re.S) if msg.content.lstrip().startswith("<think>") else msg.content
        if time.time() - t_start > TURN_SECONDS - 3:
            nudges = 0   # the person has waited long enough: no more second tries, answer with what we have
        if not msg.tool_calls and nudges > 0 and PROMISE.search(msg.content or ""):
            # It announced a search instead of doing one. Hold it to its word once.
            nudges -= 1
            convo += [{"role": "assistant", "content": msg.content or ""},
                      {"role": "user", "content": "Go ahead: use the tools now, then answer."}]
            continue
        quoted = quoted_before or any(st["tool"] == "quote_commission" and "ready" in st["result"] for st in steps)
        if (not msg.tool_calls and nudges > 0 and not checkout and quoted
                and (PHONE.search(last_user) or re.search(r"\b\d{5}\b|@", last_user))
                and not any(st["tool"] == "start_commission_checkout" for st in steps)):
            # The person gave their name and number after a quote: that's everything the order needs.
            nudges -= 1
            convo += [{"role": "assistant", "content": msg.content or ""},
                      {"role": "user", "content": "If the person has now given name, phone, email and the full "
                       "address, call start_commission_checkout now with the same cars and state; otherwise ask only "
                       "for what is missing."}]
            continue
        if (not msg.tool_calls and nudges > 0 and not checkout
                and not re.search(r"e-?mail|address|phone|last name|zip", msg.content or "", re.I)
                and any(st["tool"] in ("delivery_estimate", "quote_commission") for st in steps)):
            # It priced or dated an order and then stopped (asked permission, asked for a gift note, ...).
            nudges -= 1
            convo += [{"role": "assistant", "content": msg.content or ""},
                      {"role": "user", "content": "Don't ask for permission: if you have the cars, quantity and the "
                       "person's name, phone, email and full address, create the order now with the checkout tool; "
                       "otherwise ask in one message for everything still missing."}]
            continue
        if (not msg.tool_calls and nudges > 0 and not checkout and re.search(r"\d|\b(one|two|three|four|five|six|"
                r"seven|eight|nine|ten|a couple)\b", last_user, re.I) and "?" in (msg.content or "")
                and not re.search(r"e-?mail|address|phone|last name|zip", msg.content or "", re.I)
                and any(st["tool"] in ("search_counter", "item_details") and "in stock" in st["result"] for st in steps)):
            # It found the car and the person said how many, then asked something optional (a date, a confirmation).
            nudges -= 1
            convo += [{"role": "assistant", "content": msg.content or ""},
                      {"role": "user", "content": "A deadline is optional, don't ask for it. If you have the cars, "
                       "quantity, name, phone, email and full address, call start_checkout now; otherwise give the "
                       "price and delivery dates and ask in one message for every missing detail."}]
            continue
        if (not msg.tool_calls and not checkout and LINK_CLAIM.search(msg.content or "")
                and not any(st["tool"] in ("start_checkout", "start_commission_checkout") and "waiting" in st["result"]
                            for st in steps) and sum(1 for c in convo if c.get("content", "").startswith("No PayPal button")) < 1):
            # It talks about a payment link or an updated order, but no checkout exists for this turn: the button
            # under the message would be missing. Make the order now (with the final cars and state) or ask.
            convo += [{"role": "assistant", "content": msg.content or ""},
                      {"role": "user", "content": "No PayPal button was created in this turn. If you have the final "
                       "cars, name, phone, email and full address, call start_checkout now (all cars in items, with "
                       "customer); otherwise ask in one message for what is missing. Never mention a link that "
                       "doesn't exist."}]
            continue
        if (not msg.tool_calls and nudges > 0 and not checkout
                and re.search(r"e-?mail|address|zip|почт|адрес|телефон", msg.content or "", re.I)
                and not (re.search(r"\$\s?\d|\d\s?\$|долл", msg.content or "", re.I)
                         and re.search(r"total|итог|shipping|доставк", msg.content or "", re.I))):
            # It asks for the person's details but never said the total with shipping: price it first, then ask.
            nudges -= 1
            priced = any(st["tool"] in ("start_checkout", "quote_commission") for st in steps)
            convo += [{"role": "assistant", "content": msg.content or ""},
                      {"role": "user", "content": ("Lead with the total and the dates from the tool result you already have"
                       if priced else "First get the price: for cars from the shelf call start_checkout (it creates nothing "
                       "yet and returns the total and dates); for a made-to-order build call quote_commission")
                       + ". Answer their question first, then ask for the missing details in one message."}]
            continue
        if (not msg.tool_calls and nudges > 0 and re.search(r"discount|% off|\boff\b|cheaper|скидк|дешевл", last_user, re.I)
                and not re.search(r"discount|fixed|скидк|фиксир", msg.content or "", re.I)):
            nudges -= 1
            convo += [{"role": "assistant", "content": msg.content or ""},
                      {"role": "user", "content": "They asked about a discount: answer it first (prices are fixed; made-to-order "
                       "builds get 10% from 10 cars and 15% from 25), then continue."}]
            continue
        if (not msg.tool_calls and nudges > 0 and BRANDS.search(last_user)
                and not any(st["tool"] in ("search_counter", "item_details") for st in steps)):
            nudges -= 1
            convo += [{"role": "assistant", "content": msg.content or ""},
                      {"role": "user", "content": "Search the counter now and offer the closest listed car by name, with its "
                       "price and stock (Lena's replicas are named by colour, body style and year)."}]
            continue
        if (not msg.tool_calls and PHONE.search(last_user) and re.search(r"lena|call|talk|speak|связ|позвон", last_user, re.I)
                and not any(st["tool"] in ("leave_contact", "start_checkout", "start_commission_checkout") for st in steps)
                and not parse_made_to_order(last_user)):
            # they asked to talk to Lena and gave a number: pass it on in code, then let the model confirm
            out = counter.leave_contact(PHONE.search(last_user).group(1), "", last_user[:300], asked, channel="demo-shopper")
            steps.append({"tool": "leave_contact", "label": LABELS["leave_contact"], "args": {}, "result": _summary("leave_contact", out), "ms": 0})
            convo += [{"role": "assistant", "content": msg.content or ""},
                      {"role": "system", "content": "Done in code: " + json.dumps(out) + " Tell them Lena will call them back."}]
            continue
        spec = None if msg.tool_calls or checkout else parse_made_to_order(last_user)
        if spec and not any(st["tool"] in ("quote_commission", "start_commission_checkout") for st in steps) \
                and not any("made-to-order build" in (m.get("memo") or "") for m in messages if m["role"] == "assistant"):
            # the person described a made-to-order build in full: quote it in code, then let the model answer
            out = counter.quote_commission([spec], "")
            steps.append({"tool": "quote_commission", "label": LABELS["quote_commission"], "args": {"cars": [spec]},
                          "result": _summary("quote_commission", out), "ms": 0})
            convo += [{"role": "assistant", "content": msg.content or ""},
                      {"role": "system", "content": "Quote from the shop (made to order, computed in code): " + json.dumps(out)[:2000]
                       + " Give this total, the build time and ready date now, then ask in one message for name, phone, "
                         "email and full address (street, city, state, ZIP)."}]
            continue
        verdict = next((m for m in (re.search(r"by [\w ]+: (too late|possible, not certain|on time)", st["result"])
                                     for st in steps) if m), None)
        if (not msg.tool_calls and nudges > 0 and verdict and verdict.group(1) != "on time"
                and not re.search(r"late|won.?t|not (arrive|make|reach|be there)|can.?t|might|may not|possible|not certain|no guarantee", msg.content or "", re.I)):
            # the deadline verdict is the most important fact for a gift with a date: say it, don't bury it
            nudges -= 1
            convo += [{"role": "assistant", "content": msg.content or ""},
                      {"role": "user", "content": f"Tell the person plainly first: for their date the delivery verdict is "
                       f"'{verdict.group(1)}'. Then offer what's possible."}]
            continue
        said = {float(x.replace(",", "")) for x in MONEY.findall(msg.content or "")}
        known = _known_amounts(convo, messages)
        if not msg.tool_calls and nudges > 0 and said - known:
            # an amount no tool produced: the model did arithmetic (e.g. a changed cart). Price it with the tools.
            nudges -= 1
            convo += [{"role": "assistant", "content": msg.content or ""},
                      {"role": "user", "content": "Don't compute amounts yourself. If the cart or the details changed, call "
                       "start_checkout (or quote_commission) again with the new cars to get the real total and a new PayPal "
                       "button; otherwise only repeat amounts the tools returned."}]
            continue
        if (not msg.tool_calls and nudges > 0 and lessons
                and re.search(r"can.?t answer|not sure|don.?t know|unable to answer|no information", msg.content or "", re.I)):
            nudges -= 1
            convo += [{"role": "assistant", "content": msg.content or ""},
                      {"role": "user", "content": "Check Lena's notes in your instructions: one of them tells you what to do "
                       "here. Follow it and answer again."}]
            continue
        if not msg.tool_calls and REFUSAL.search(msg.content or "") and nudges > 0:
            nudges -= 1
            convo += [{"role": "assistant", "content": msg.content or ""},
                      {"role": "user", "content": "That's not a refusal case. Answer the person: Lena makes unbranded "
                       "replicas named by colour, body style and year; search and offer the closest one."}]
            continue
        if not msg.tool_calls:
            reply = MEMO_TAG.sub("", msg.content or "")
            late = TURN_SECONDS - (time.time() - t_start) < 2.5   # no time for another model pass: fix it in code
            if BRANDS.search(reply) and late:
                reply = BRANDS.sub("that model", reply)
            if BRANDS.search(reply):
                # Ask once for a rewrite: blanking the name out can turn "no <brand> replicas" into a false sentence.
                fix = _client_().with_options(timeout=max(1.0, TURN_SECONDS - (time.time() - t_start)), max_retries=0).chat.completions.create(
                    model=MODEL, max_tokens=300, temperature=0,
                    messages=[{"role": "system", "content": "Rewrite the message without naming any real car maker "
                               "or model. Keep every fact and the meaning. Return only the message."},
                              {"role": "user", "content": reply}],
                    extra_body={"chat_template_kwargs": {"enable_thinking": False}})
                fu = fix.usage
                usd += (fu.prompt_tokens * PRICE_IN + fu.completion_tokens * PRICE_OUT) / 1e6
                fixed = fix.choices[0].message.content or ""
                # The rewrite pass sometimes refuses outright; then keep the original and just mask the names.
                reply = reply if (not fixed or re.search(r"\b(can.?t|cannot) help\b|^i.?m sorry", fixed, re.I)) else fixed
                if BRANDS.search(reply):
                    reply = BRANDS.sub("that model", reply)
            reply = ITEM_ID.sub("", reply)
            reply = _scrub_invented(reply, typed)
            fallback = lambda: _fallback_reply(steps or ([] if taught_now else _earlier_steps(messages)),
                                               bool(re.search(r"[а-яё]", lang_text, re.I)), last_user, taught_now)
            if late:   # drop notes-to-self sentences instead of a rewrite pass; if nothing is left, code answers
                reply = " ".join(x for x in re.split(r"(?<=[.!?])\s+", reply) if not SELF_TALK.search(x)) or fallback()
            else:
                fixed, fusd = _polish(reply, lang_text, TURN_SECONDS - (time.time() - t_start))
                reply, usd = _scrub_invented(fixed, typed), usd + fusd
                # the rewrite can keep a note to itself: drop it; if nothing is left, code answers
                reply = " ".join(x for x in re.split(r"(?<=[.!?])\s+", reply) if not SELF_TALK.search(x)) or fallback()
            # a final answer never says "one moment" or "let me check" (nothing happens after it), nor labels its parts
            reply = re.sub(r"\b(first|second|third|final) (sentence|answer|reply|part)\s*:\s*", "", reply, flags=re.I)
            reply = " ".join(x for x in re.split(r"(?<=[.!?])\s+", reply) if not re.match(
                r"(let me (confirm|check|fetch|retry|get|look|see|pull)|i'?ll (confirm|check|fetch|pull|look) |one moment|please (wait|hold)|"
                r"секунду|минуту|сейчас (проверю|уточню))",
                x.strip(), re.I)) or fallback()
            if TOOL_NAME.search(reply):   # a tool's name is never shown to a shopper
                reply = " ".join(x for x in re.split(r"(?<=[.!?])\s+", reply) if not TOOL_NAME.search(x)) or fallback()
            if re.search(r"here'?s my (information|info|details|address)|\bmy (full )?name is\b|^\s*full name\s*:|"
                         r"вот мои (данные|контакты)|меня зовут", reply, re.I | re.M):
                # the model wrote as if it were the shopper (and made up a person): never send that
                reply = _fallback_reply(steps or ([] if taught_now else _earlier_steps(messages)), bool(re.search(r"[а-яё]", lang_text, re.I)), last_user, taught_now)
            reply = _scrub_dates(reply, steps, messages, typed)
            if len(reply.strip()) < 25 and not checkout:   # "Sure!" alone answers nothing
                reply = _fallback_reply(steps or ([] if taught_now else _earlier_steps(messages)), bool(re.search(r"[а-яё]", lang_text, re.I)), last_user, taught_now)
            reply = _must_say(reply, last_user, steps or _earlier_steps(messages), checkout, lang_text)
            break
        shop_said = " / ".join(m["content"] for m in messages if m["role"] == "assistant")
        unnamed = [tc for tc in msg.tool_calls if tc.function.name == "start_checkout"
                   and not cart_named(_args_of(tc), typed, shop_said)]
        if unnamed and not checkout:
            # a checkout for a car nobody named in this chat: never made. Ask which car instead (by code)
            ru = bool(re.search(r"[а-яё]", lang_text, re.I))
            steps.append({"tool": "start_checkout", "label": "checking the cart", "args": _args_of(unnamed[0]),
                          "result": "no car named yet: no order made, asked which car and how many", "ms": 0})
            pq = pay_question(last_user)
            reply = ((pay_answer(pq, ru, ask="") + " ") if pq else "") + _shelf_answer(ru)
            by_code = True
            break
        convo.append({"role": "assistant", "content": msg.content or "",
                      "tool_calls": [tc.model_dump() for tc in msg.tool_calls]})
        for tc in msg.tool_calls:
            t0 = time.time()
            args, out, said = _run_tool(tc, asked, typed)
            steps.append({"tool": tc.function.name, "label": LABELS.get(tc.function.name, tc.function.name),
                          "args": args, "result": said, "ms": int((time.time() - t0) * 1000)})
            if tc.function.name in ("start_checkout", "start_commission_checkout") and out.get("ok"):
                if tc.function.name == "start_checkout":
                    # a changed cart: the earlier stock order from this chat is replaced, so only one button can pay
                    shop.replace_older(out["order_id"], chat_orders)
                    chat_orders.append(out["order_id"])
                checkout = out
            convo.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(out)[:4000]})
    else:
        if not by_code:
            # out of steps: keep the last real answer the model wrote rather than a canned apology
            last = next((c["content"] for c in reversed(convo) if c.get("role") == "assistant" and c.get("content")), "")
            reply = _scrub_invented(ITEM_ID.sub("", MEMO_TAG.sub("", last)), typed)
            # the same rule as a normal answer: no notes to itself, no tool names, no "let me fetch" with nothing after
            reply = " ".join(x for x in re.split(r"(?<=[.!?])\s+", reply) if not (SELF_TALK.search(x) or TOOL_NAME.search(x)
                             or re.match(r"(let me|i'?ll (confirm|check|fetch|pull|look) |one moment)", x.strip(), re.I)))
            reply = reply or _fallback_reply(steps or ([] if taught_now else _earlier_steps(messages)),
                                             bool(re.search(r"[а-яё]", lang_text, re.I)), last_user, taught_now)
    add_spend(usd, who)
    if taught_now:   # her lesson holds whatever path wrote the reply: model, code or out-of-time
        reply = _apply_lessons(reply, taught_now, bool(re.search(r"[а-яё]", lang_text, re.I)))
        steps += _lesson_steps(taught_now)
    # Output boundary: a safety question, or a reply that touches safety, age or materials at all, gets the listing's
    # own words instead of the model's (final judge 08.11 P1-3: fix the class, not more patterns). Only when the
    # message was also an order are the reply's other sentences kept (the total, what's still needed), after them.
    asked_safety = _safety_q(last_user)
    if asked_safety or _touches_safety(reply):
        ordering = bool(checkout or parse_made_to_order(last_user) or _qty_in(last_user) or PHONE.search(last_user)
                        or EMAIL_IN.search(last_user))
        rest = " ".join(x for x in re.split(r"(?<=[.!?])\s+", reply or "") if not _touches_safety(x)) if ordering else ""
        rest = _scrub_safety(rest, True)
        reply = _safety_answer(last_user, bool(re.search(r"[а-яё]", lang_text, re.I))) + (" " + rest if rest else "")
        steps.append({"tool": "item_details", "label": LABELS["item_details"], "args": {},
                      "result": "safety and age: quoted from the listings only", "ms": 0})
    else:
        reply = _scrub_safety(reply, False)
    # over a made-to-order receipt card the words describe that build, never the shelf (live check 08.11)
    if checkout and (checkout.get("payment") == "invoice" or "built in" in str(checkout.get("delivery", ""))) \
            and not re.search(r"\bbuil[dt]|made to order|под заказ|собер", reply, re.I):
        reply = _build_reply(checkout, bool(re.search(r"[а-яё]", lang_text, re.I)))
    # a build the shop couldn't price because the year of the real car is missing: the reply asks for the year first,
    # never for the contacts instead (live eval 08.11: "I need 40 green fastbacks to Texas" got "send the interior
    # colour and your name, phone, email…" with no year and no word about building them to order; whichever path
    # wrote the reply: the model, or code when the model ran out of steps)
    if not checkout and not re.search(r"\byear\b|\bгод", reply or "", re.I) and any(
            st["tool"] in ("quote_commission", "start_commission_checkout")
            and SPEC_YEAR in str(st["result"]) for st in steps):
        f = mto_fields(" / ".join(user_msgs))
        if f["model"]:
            reply = _ask_year(f, bool(re.search(r"[а-яё]", lang_text, re.I)))
    # ...and no words written for the agent: a note to itself, a tool's instruction, a raw field name
    reply = _for_shopper(reply) or _for_shopper(_fallback_reply(
        steps or ([] if taught_now else _earlier_steps(messages)), bool(re.search(r"[а-яё]", lang_text, re.I)),
        last_user, taught_now)) or _shelf_answer(bool(re.search(r"[а-яё]", lang_text, re.I)))
    # What the tools returned this turn, so the next turn still knows it (the browser sends it back with the reply).
    memo = "; ".join(f"{st['label']}: {st['result']}" for st in steps)
    # the agent keeps the tools' own words in its memo; the step list the shopper sees speaks to the person
    steps = [st if st["tool"] == "lesson" else {**st, "result": _note_for_shopper(st["result"])} for st in steps]
    # after the first order with an email, the shop asks about news once (the model is told not to ask itself)
    asked_before = any(NEWS_Q in m.get("content", "") or NEWS_Q_RU in m.get("content", "") for m in messages
                       if m["role"] == "assistant")
    if asked_before:   # the shop already asked; a model-written repeat of the question is dropped
        reply = _no_second_news_question(reply)
    reply = _true_stock(reply, checkout, bool(re.search(r"[а-яё]", lang_text, re.I)))
    if checkout and checkout.get("ship_to") and not asked_before:
        reply = reply.strip() + "\n\n" + (NEWS_Q_RU if re.search(r"[а-яё]", lang_text, re.I) else NEWS_Q)
    if not reply.strip():
        reply = "Sorry, I lost my thread there. Could you say that again in a few words?"
    return {"reply": reply.strip(), "steps": steps, "checkout": checkout, "usd": round(usd, 5), "model": MODEL,
            "memo": memo, "lessons": [n["id"] for n in taught_now]}
