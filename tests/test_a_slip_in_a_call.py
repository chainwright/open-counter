"""The model writes the arguments of every tool call, so some of them are wrong. A wrong one used to end the shopper's
turn with a server error. PayPal and the model are fakes: nothing is paid for."""
import json
from types import SimpleNamespace as NS

import pytest

from opencounter import paypal, sample, shop, shopper


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(shop, "DATA", tmp_path)
    monkeypatch.setattr(shopper, "_spent", {})
    monkeypatch.setattr(paypal, "configured", lambda: True)
    shop.seed(force=True)
    sample.build()


class Calls:
    """A model that makes the given calls, one list per step, then says its last words."""

    def __init__(self, *steps, words="The green one is a friendly choice for a nephew who likes old cars."):
        self.steps, self.words, self.heard = list(steps), words, []
        self.chat = self.completions = self

    def with_options(self, **_):
        return self

    def create(self, **kw):
        self.heard.append([dict(m) for m in kw["messages"]])
        calls = None
        if self.steps:
            calls = [NS(id=f"c{i}", function=NS(name=n, arguments=a if isinstance(a, str) else json.dumps(a)),
                        model_dump=lambda i=i, n=n, a=a: {"id": f"c{i}", "type": "function",
                                                          "function": {"name": n, "arguments": str(a)}})
                     for i, (n, a) in enumerate(self.steps.pop(0))]
        return NS(choices=[NS(message=NS(content="" if calls else self.words, tool_calls=calls))],
                  usage=NS(prompt_tokens=1, completion_tokens=1))

    def results(self, step=1):
        return [json.loads(m["content"]) for m in self.heard[step] if m["role"] == "tool"]


def ask(monkeypatch, model, text="Hmm, what would suit my nephew? He likes the green fastback."):
    monkeypatch.setattr(shopper, "_client_", lambda: model)
    return shopper.run([{"role": "user", "content": text}], "v-slip")


@pytest.mark.parametrize("name,args", [
    ("search_counter", {"query": "car", "max_price_usd": "30"}), ("search_counter", {"query": None}),
    ("search_counter", '["car"]'), ("search_counter", "null"), ("search_counter", '{"query": "car'),
    ("quote_commission", {"cars": ["red fastback"], "us_state": "TX"}),
    ("quote_commission", {"cars": "red fastback", "us_state": "TX"}),
    ("start_checkout", {"item_id": "sg-014", "quantity": 1, "us_state": "TX", "customer": "Ann Lee"}),
    ("start_checkout", {"items": "fastback", "us_state": "TX"})])
def test_a_wrong_argument_is_told_to_the_model_and_the_shopper_gets_an_answer(monkeypatch, name, args):
    m = Calls([(name, args)])
    r = ask(monkeypatch, m)
    assert r["reply"] and not r["checkout"]
    assert not shop.orders() or all(o.get("visitor") != "v-slip" for o in shop.orders())
    out = m.results()[0]
    assert out["ok"] is False and "schema" in out["error"]
    assert not any(w in json.dumps(r) for w in ("schema", "TypeError", "AttributeError"))     # nothing of it reaches the person


def test_the_calls_next_to_a_wrong_one_keep_their_answers(monkeypatch):
    m = Calls([("search_counter", {"query": "car", "max_price_usd": "30"}), ("item_details", {"item_id": "sg-014"})])
    ask(monkeypatch, m)
    bad, good = m.results()
    assert bad["ok"] is False and good["id"] == "sg-014"


def test_the_model_can_correct_itself_in_the_next_step(monkeypatch):
    m = Calls([("search_counter", {"query": "", "max_price_usd": "sixty"})], [("search_counter", {"query": "", "max_price_usd": 60})])
    r = ask(monkeypatch, m)
    assert m.results(2)[1]["results"]
    assert [s["result"] == shopper.SLIPPED for s in r["steps"] if s["tool"] == "search_counter"] == [True, False]


def test_an_order_that_broke_after_its_invoice_was_sent_is_never_started_a_second_time(monkeypatch):
    sent = []
    # PayPal took the invoice, but its answer has no link in it: the shop's own code trips right after the sending
    monkeypatch.setattr(paypal, "create_deposit_invoice", lambda **kw: sent.append(1) or {"id": "INV2-1", "deposit_usd": 50.0})
    typed = "Two grey 1967 fastbacks, brown inside. Judge Test, 512-555-0142, judge@example.com, 100 Congress Ave, Austin, TX 78701"
    had = len(shop.orders())
    args = {"cars": [{"model": "fastback", "year": "1967", "body_colour": "grey", "interior_colour": "brown", "quantity": 2}],
            "us_state": "TX", "name": "Judge Test", "phone": "512-555-0142",
            "customer": {"full_name": "Judge Test", "phone": "512-555-0142", "email": "judge@example.com",
                         "address_line_1": "100 Congress Ave", "city": "Austin", "state": "TX", "postal_code": "78701"}}
    call = NS(function=NS(name="start_commission_checkout", arguments=json.dumps(args)))
    _, out, _ = shopper._run_tool(call, typed, typed)
    assert sent == [1] and len(shop.orders()) == had + 1
    assert out["ok"] is False and "Don't call this again" in out["reason"]


def test_a_finished_order_survives_a_broken_step_line(monkeypatch):
    done = {"ok": True, "order_id": "OC-1", "approve_url": "https://paypal.test/1"}
    monkeypatch.setattr(shopper, "_call_tool", lambda *a: done)
    monkeypatch.setattr(shopper, "_summary", lambda *a: 1 / 0)
    assert shopper._run_tool(NS(function=NS(name="start_checkout", arguments="{}")), "", "")[1] is done
