"""Read a maker's own shop page to bring in her range (/open, "From your website").

This is an outbound call whose target a visitor types, so it is guarded like one (our rule, 03.11):
- https only, port 443, no user:password in the URL;
- the host is resolved once; every address it resolves to must be public (no private, loopback, link-local or cloud
  metadata, CGNAT, multicast or reserved ranges, IPv4 or IPv6), and the connection goes to that vetted address (with
  the certificate checked against the host name), so a DNS answer that changes between the check and the connect
  (DNS rebinding) can't send it anywhere else;
- at most 3 redirects, each one checked from scratch the same way;
- about 8 seconds (a deadline checked between reads, plus socket timeouts), 5 MB at most (counted after any gzip), text/html only, no cookies sent or kept.
Products come from the page's own product links and their boxes (storefront.py) or its schema.org JSON-LD (Product /
Offer); without either, the page's visible text goes to the same price-list reader as a pasted list (a price is kept
only if it is written on the page). A front page that shows few products or none has a link to all of them: that one
page of the same shop is read too, under the same guards.
"""
from __future__ import annotations

import gzip
import html as htmllib
import ipaddress
import json
import re
import socket
import ssl
import time
import zlib
from urllib.parse import urljoin, urlsplit

MAX_BYTES = 5_000_000   # a small shop's own Wix page is over 2 MB of HTML
TIMEOUT_S = 8.0
MAX_REDIRECTS = 3
UA = "OpenCounter-RangeReader/1.0 (+https://open-counter.onrender.com/open; reads the shop page its owner asked for)"


class Refused(ValueError):
    """A URL or response we won't read; the message is shown to the maker."""


def _resolve(host: str) -> list[str]:
    """Every address the host resolves to (monkeypatched in tests)."""
    infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return sorted({i[4][0] for i in infos})


def public_ip(a: str) -> bool:
    try:
        ip = ipaddress.ip_address(a.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and (ip.ipv4_mapped or ip.sixtofour or ip.teredo):
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if inner is not None and not public_ip(str(inner)):
            return False
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local
                                 or ip.is_private or ip.is_unspecified)


def check_url(url: str) -> tuple[str, str, str]:
    """(host, path?query, vetted address) for a URL we may read, or Refused."""
    u = str(url or "").strip()
    if len(u) > 2000:
        raise Refused("That address is too long.")
    if not re.match(r"^https://", u, re.I):
        raise Refused("Use your shop's https:// address.")
    p = urlsplit(u)
    host = (p.hostname or "").rstrip(".").lower()
    if p.username or p.password or "@" in p.netloc:
        raise Refused("Use the shop's plain address, without a user name or password in it.")
    try:
        port = p.port
    except ValueError:
        raise Refused("That address has a port we can't read.")
    if port not in (None, 443):
        raise Refused("Use the shop's normal https address (no port number).")
    if not host or not re.fullmatch(r"[a-z0-9.-]+|\[?[0-9a-f:.]+\]?", host):
        raise Refused("That doesn't look like a web address.")
    if is_instagram(host):
        raise Refused(INSTAGRAM_SAYS)
    if host in ("localhost",) or host.endswith((".localhost", ".local", ".internal", ".lan", ".home", ".corp")):
        raise Refused("That address isn't on the public internet.")
    try:
        addrs = [str(ipaddress.ip_address(host.strip("[]")))]   # an IP literal: checked as it is, no DNS
    except ValueError:
        addrs = None
    try:
        addrs = addrs or _resolve(host)
    except (socket.gaierror, UnicodeError, OSError):
        raise Refused("We couldn't find that website.")
    if not addrs or not all(public_ip(a) for a in addrs):
        raise Refused("That address isn't on the public internet.")
    path = (p.path or "/") + (("?" + p.query) if p.query else "")
    return host, path, addrs[0]


INSTAGRAM_SAYS = ("Instagram doesn't let other sites read its pages, and we don't scrape it. For Instagram, add "
                  "screenshots of your posts instead (the \"Instagram screenshots\" tab).")


def is_instagram(host: str) -> bool:
    h = (host or "").lower().rstrip(".")
    return h in ("instagram.com", "instagr.am") or h.endswith((".instagram.com", ".instagr.am"))


def _request(ip: str, host: str, path: str, deadline: float):
    """GET over TLS to the vetted address with the host's name for SNI and certificate checks. Returns
    (status, headers dict lower-case, body bytes capped). Monkeypatched in tests."""
    import http.client

    class Pinned(http.client.HTTPSConnection):
        def connect(self):
            sock = socket.create_connection((ip, 443), timeout=max(0.5, deadline - time.time()))
            self.sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)

    conn = Pinned(host, 443, timeout=max(0.5, deadline - time.time()))
    try:
        conn.request("GET", path, headers={"Host": host, "User-Agent": UA, "Accept": "text/html,application/xhtml+xml",
                                           "Accept-Encoding": "gzip, identity", "Connection": "close"})
        r = conn.getresponse()
        headers = {k.lower(): v for k, v in r.getheaders()}
        if r.status in (301, 302, 303, 307, 308):
            return r.status, headers, b""
        body = bytearray()
        while len(body) <= MAX_BYTES:
            if time.time() > deadline:
                raise Refused("That page took too long to load.")
            chunk = r.read(65536)
            if not chunk:
                break
            body += chunk
        return r.status, headers, bytes(body)
    finally:
        conn.close()


def _decoded(headers: dict, body: bytes) -> bytes:
    enc = (headers.get("content-encoding") or "identity").lower().strip()
    if enc in ("", "identity"):
        return body
    if enc in ("gzip", "x-gzip", "deflate"):
        d = zlib.decompressobj(16 + zlib.MAX_WBITS if "gzip" in enc else zlib.MAX_WBITS)
        out = d.decompress(body, MAX_BYTES + 1)
        if len(out) > MAX_BYTES:
            raise Refused("That page is too big to read (over 5 MB).")
        return out
    raise Refused("That page came back in a format we can't read.")


def _answered(status: int) -> str:
    """What an answer other than a page means for the maker, and what she can do about it."""
    if status in (401, 403, 429, 503):
        return (f"That site doesn't let another program read it right now (it answered {status}). Nothing is wrong with "
                "your shop: paste your price list, or add a photo of it, instead.")
    if status in (404, 410):
        return f"There's no page at that address (it answered {status}). Copy the address from your browser."
    return f"That page answered {status}. Try again in a minute, or paste your price list instead."


def fetch(url: str, seconds: float = TIMEOUT_S) -> tuple[str, str]:
    """(final URL, HTML text) of one public web page, or Refused."""
    deadline = time.time() + seconds
    for _ in range(MAX_REDIRECTS + 1):
        host, path, ip = check_url(url)
        try:
            status, headers, body = _request(ip, host, path, deadline)
        except Refused:
            raise
        except (socket.timeout, TimeoutError):
            raise Refused("That page took too long to load.")
        except ssl.SSLError:
            raise Refused("That site's https certificate didn't check out.")
        except OSError:
            raise Refused("We couldn't reach that website.")
        if status in (301, 302, 303, 307, 308):
            loc = headers.get("location") or ""
            if not loc:
                raise Refused("That page redirects nowhere.")
            url = urljoin(f"https://{host}{path}", loc)
            continue
        if status != 200:
            raise Refused(_answered(status))
        if int(headers.get("content-length") or 0) > MAX_BYTES or len(body) > MAX_BYTES:
            raise Refused("That page is too big to read (over 5 MB).")
        ctype = (headers.get("content-type") or "").lower()
        if not ctype.startswith(("text/html", "application/xhtml+xml")):
            raise Refused("That address isn't a web page (we read HTML pages only).")
        raw = _decoded(headers, body)
        m = re.search(r"charset=([\w-]+)", ctype)
        try:
            return f"https://{host}{path}", raw.decode(m.group(1) if m else "utf-8", errors="replace")
        except LookupError:
            return f"https://{host}{path}", raw.decode("utf-8", errors="replace")
    raise Refused("That page redirects too many times.")


# ---- what's on the page ----
def _walk(x, out: list):
    if isinstance(x, list):
        for v in x:
            _walk(v, out)
    elif isinstance(x, dict):
        t = x.get("@type")
        types = t if isinstance(t, list) else [t]
        if any(str(v).lower() in ("product", "productgroup") for v in types):
            out.append(x)
        for k in ("@graph", "itemListElement", "item", "mainEntity"):   # not hasVariant: one line per product
            if k in x:
                _walk(x[k], out)


def _offer_price(offers) -> tuple[str | None, str]:
    for o in offers if isinstance(offers, list) else [offers]:
        if not isinstance(o, dict):
            continue
        cur = str(o.get("priceCurrency") or (o.get("priceSpecification") or {}).get("priceCurrency") or "USD").upper()
        p = o.get("price") or o.get("lowPrice") or (o.get("priceSpecification") or {}).get("price")
        if p not in (None, ""):
            return str(p), cur
    return None, ""


def _sold_out(offers) -> bool:
    """Every offer says it can't be bought (schema.org/OutOfStock, SoldOut, Discontinued)."""
    said = [str(o.get("availability") or "") for o in (offers if isinstance(offers, list) else [offers]) if isinstance(o, dict)]
    return bool(said) and all(re.search(r"OutOfStock|SoldOut|Discontinued", x, re.I) for x in said)


def products_from_jsonld(page: str) -> list[dict]:
    """schema.org Products with a USD price that can be bought, as raw items for pricelist.finish()."""
    return jsonld_products(page)[0]


def jsonld_products(page: str) -> tuple[list[dict], list[str]]:
    """(raw items, the names of the ones the page says are sold out)."""
    found: list = []
    low, end = page.lower(), 0
    for m in re.finditer(r"<script\b[^<>]{0,500}application/ld\+json[^<>]{0,500}>", page, re.I):
        if m.start() < end:
            continue
        end = low.find("</script", m.end())
        if end < 0:
            break
        try:
            _walk(json.loads(htmllib.unescape(page[m.end():end].strip())), found)
        except (json.JSONDecodeError, RecursionError):
            continue
    items, sold = [], []
    for p in found[:60]:
        offers = p.get("offers")
        if not offers and isinstance(p.get("hasVariant"), list):   # a product group: the first variant she can sell
            kinds = [v.get("offers") for v in p["hasVariant"] if isinstance(v, dict) and v.get("offers")]
            offers = next((o for o in kinds if not _sold_out(o)), kinds[0] if kinds else None)
        if isinstance(offers, list) and not _sold_out(offers):
            offers = [o for o in offers if not _sold_out(o)]
        price, cur = _offer_price(offers)
        if price is None or cur != "USD":
            continue
        if _sold_out(offers):
            sold.append(htmllib.unescape(str(p.get("name") or "")))
            continue
        desc = p.get("description")
        items.append({"name": htmllib.unescape(str(p.get("name") or "")), "price_usd": price,
                      "description": htmllib.unescape(str(desc))[:400] if isinstance(desc, str) else None})
    return items, sold


_HIDDEN = re.compile(r"<(script|style|noscript|svg|template|head|select|nav|footer|header|form|dialog)\b", re.I)


def _without(page: str) -> str:
    """The page without scripts, menus, footers and comments. One pass: a block that never closes is looked for once,
    not again from every place it opens (the page is a stranger's, and can be built to be slow)."""
    out, pos, low, never = [], 0, page.lower(), set()
    for m in re.finditer(r"<!--|" + _HIDDEN.pattern, page, re.I):
        if m.start() < pos:
            continue
        tag = (m.group(1) or "--").lower()
        if tag in never:
            continue
        end = low.find("-->" if tag == "--" else "</" + tag, m.end())
        if end < 0:
            never.add(tag)
            continue
        end = low.find(">", end)
        out += [page[pos:m.start()], " "]
        pos = end + 1 if end >= 0 else len(page)
    return "".join(out) + page[pos:]


def visible_text(page: str) -> str:
    t = _without(page)
    t = t[:t.rfind(">") + 1] + t[t.rfind(">") + 1:].replace("<", " ")   # no tag is left open at the end
    t = re.sub(r"<(?:br|/p|/div|/li|/tr|/h\d|/section|/article)\b[^>]*>", "\n", t, flags=re.I)
    t = htmllib.unescape(re.sub(r"<[^>]+>", " ", t))
    lines = [re.sub(r"[ \t\xa0]+", " ", x).strip() for x in t.splitlines()]
    return "\n".join(x for x in lines if x)


_PRICED = re.compile(r"\$\s?\d|\d(?:\.\d\d)?\s?USD\b", re.I)


def priced_lines(text: str) -> str:
    """Only the parts of a page that carry a price: each priced line with the two lines before it (where a product's
    name usually is). Menus, country pickers and footers drop out, so the reader's 6,000 characters go to products."""
    lines = text.splitlines()
    keep = sorted({j for i, x in enumerate(lines) if _PRICED.search(x) for j in range(max(0, i - 2), i + 1)})
    return "\n".join(lines[j] for j in keep) if keep else text


def _read(url: str, page: str) -> dict:
    """What one page sells: {"raw", "by", "sold_out", "starts_at"}. A product's own page is read from its product data;
    a page of many products from their links and boxes; whichever finds more."""
    from . import storefront
    got = storefront.products(page, url)
    ld, ld_sold = jsonld_products(page)
    if (ld or ld_sold) and (storefront.product_key(url, url) or len(ld) + len(ld_sold) >= len(got["items"]) + len(got["sold_out"])):
        return {"raw": ld, "by": "the page's schema.org product data (no AI)", "sold_out": ld_sold, "starts_at": [],
                "unpriced": 0}
    return {"raw": got["items"], "by": "following the product links on the page (no AI)", "sold_out": got["sold_out"],
            "starts_at": got["starts_at"], "unpriced": got["unpriced"]}


def from_url(url: str, who=()) -> dict:
    """A maker's shop page → items to confirm: its product links and product data first, then its text through the
    list reader. Says what it left out and why, so she isn't left with a short list and no reason."""
    from . import pricelist, storefront
    t0 = time.time()
    final, page = fetch(url)
    got = _read(final, page)
    if len(got["raw"]) < pricelist.MAX_ITEMS and not storefront.product_key(final, final):
        more = storefront.shop_link(page, final)   # a front page with a few favourites: the shop's own "all products"
        if more:
            try:
                final2, page2 = fetch(more, max(2.0, TIMEOUT_S - (time.time() - t0)))
                got2 = _read(final2, page2)
                if len(got2["raw"]) + len(got2["sold_out"]) > len(got["raw"]) + len(got["sold_out"]):
                    final, page, got = final2, page2, got2
            except Refused as e:   # the first page still stands, if it had anything
                if not got["raw"] and not got["sold_out"] and not _PRICED.search(visible_text(page)):
                    raise Refused(f"That page has no prices on it, and your shop's page {more} couldn't be read: {e}")
    money = storefront.currency(page)
    if money and money != "USD":
        raise Refused(f"That shop's prices are in {money}. A counter here ships from the US and sells in dollars: paste your "
                      "price list with dollar prices instead.")
    items, dropped = pricelist.finish(got["raw"])
    names = lambda xs: ", ".join(pricelist.clean_name(x) for x in xs[:3]) + (f" and {len(xs) - 3} more" if len(xs) > 3 else "")
    notes = []
    if items and dropped and len(items) == pricelist.MAX_ITEMS:
        notes.append(f"A counter holds {pricelist.MAX_ITEMS} items: these are the first {pricelist.MAX_ITEMS} of the "
                     f"{len(items) + dropped} on your page.")
        dropped = 0   # said better just now
    if got["sold_out"]:
        notes.append(f"Sold out on your page, so not here: {names(got['sold_out'])}.")
    if starts := [x for x in got["starts_at"] if pricelist.clean_name(x) in [i["title"] for i in items]]:
        notes.append(f"Your page shows only a \"from\" price for {names(starts)}: check which size or kind you mean.")
    if not items and not got["sold_out"] and got["unpriced"] > 1 and _PRICED.search(visible_text(page)):
        # products and prices on one page, but nothing that ties them together: a guess would put a wrong price on a thing
        raise Refused("We opened that page but couldn't tell which prices belong to which products. Give the address of your "
                      "shop's page that lists them, or paste your price list instead.")
    if items or got["sold_out"]:
        return {"items": items, "dropped": dropped, "read_by": got["by"], "source": "website", "url": final,
                "seconds": round(time.time() - t0, 1), **({"note": " ".join(notes)} if notes else {})}
    if storefront.asks_to_sign_in(page) and not _PRICED.search(visible_text(page)):
        raise Refused("That page asks for a password, so there's nothing on it we can read. Paste your price list instead.")
    text = priced_lines(visible_text(page))[:pricelist.MAX_TEXT]
    if not text.strip():
        raise Refused("That page has no text we can read (it may build itself with JavaScript). Paste your price list instead.")
    if not _PRICED.search(text):
        raise Refused("We opened that page and found no prices in dollars on it. Give the address of the page that lists what you "
                      "sell, or paste your price list instead.")
    out = pricelist.from_text(text, who)
    if not out["items"]:
        raise Refused("We opened that page but couldn't tell which prices belong to which products. Paste your price list instead.")
    return {**out, "source": "website", "url": final, "seconds": round(time.time() - t0, 1)}
