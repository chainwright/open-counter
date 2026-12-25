"""What a maker's shop page sells, read from the page's own structure: no AI and no guess.

Real shop pages (Shopify, Wix, Squarespace, WooCommerce, Big Cartel) rarely carry schema.org data for their product
lists, and their text is full of dollar signs that aren't products: "free shipping over $50", "4 ornaments for $36",
"save $12", instalments. What they all do have is a link to each product. So: find the links to product pages, take
the smallest box around each one that holds one product only, and read the name, the price and "sold out" inside it.
A dollar sign with no product link next to it is never an item.

One pass over the page, linear in its size: the page is a stranger's.
"""
from __future__ import annotations

import html as htmllib
import re
from urllib.parse import unquote, urljoin, urlsplit

_TAG = re.compile(r"<(/?)([a-zA-Z][\w:-]*)((?:[^'\">]|\"[^\"]*\"|'[^']*')*)>")
_ATTR = re.compile(r"([\w:-]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'>]+))")
_RAW = ("script", "style", "noscript", "template", "svg", "select", "textarea", "iframe")   # never a product's words
_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
_INLINE = {"a", "span", "b", "strong", "i", "em", "u", "small", "sup", "sub", "font", "s", "del", "ins", "strike", "bdi", "abbr", "mark"}
_HEAD = {"h1", "h2", "h3", "h4", "h5", "h6"}
_SELF_CLOSING = {"li": ("ul", "ol"), "p": (), "td": ("tr", "table"), "tr": ("table",)}
_WAS = re.compile(r"compare|\bwas\b|old-?price|strike|line-through|original", re.I)
_TITLE = re.compile(r"(?<!sub)(?<!sub-)(?:title|heading)\b|(?:product|item)[_-]*(?:title|name)", re.I)
_PRODUCT = re.compile(r"/(?:products?|product-page|listing|item|items|p)/([^/]+)|/store/(p\d+)/|/(?:shop|store)/([^/]+)/?$", re.I)
_NOT_A_SLUG = re.compile(r"all|cart|checkout|category|categories|collections?|page|p|search|account", re.I)
LABEL = re.compile(   # what shop themes write on and around a product, in full: "New" is a badge, "New Moon mug" is a mug
    r"\+?\s*(?:quick (?:view|shop|add|buy|look)|add to (?:cart|bag|basket|wish ?list)|(?:view|see) (?:products?|details?|options|all|"
    r"items?|full details|more)|(?:learn|read|load|show) more(?: >)?|shop(?: all| now| the sale)?|buy(?: it)? now|(?:select|choose|"
    r"pick)(?: your| an?)? (?:options?|size|colou?r)s?|sold[ -]?out|(?:currently )?(?:out of stock|unavailable)|in stock|new(?: arrivals?| in| item)?|"
    r"(?:on |final |last call )?sale(?: price)?|best[ -]?sellers?|featured(?: products?| items?)?|trending(?: now)?|pre-?order(?: now)?|"
    r"back ?order|coming soon|limited(?: edition)?|low stock|almost gone|last (?:one|chance)|only \d+ (?:left|in stock).*|save(?: up to)?(?: .{0,8})?|"
    r"notify me.*|(?:more )?(?:info|details)|options|(?:regular |unit |our |your )?price.{0,4}|from|now|was|only|each|gift|(?:up to )?\d+% off.*|"
    r"[\d.,]+ (?:out of .*|stars?|(?:total )?reviews?|lbs?|oz|colou?rs?|sizes?)|(?:total |no |customer )?(?:reviews?|ratings?)(?: yet)?|"
    r"previous|next|zoom|qty|quantity|cart|home|menu|close|search|image|photo|product(?: image| photo)?|untitled)\s*[!.:>›»→+]*", re.I)
_SOLD = re.compile(r"\b(sold[ -]?out|out of stock|no longer available|currently unavailable)\b", re.I)
_NOT_SOLD = re.compile(r"variant sold out or unavailable", re.I)   # a label Shopify themes put on every card
_NUM = r"\d{1,3}(?:,\d{3})+|\d+"
_PRICE = re.compile(rf"(?P<cc>[A-Z]{{1,3}}\s?)?\$\s?(?P<n>{_NUM})(?:\.(?P<c>\d{{1,2}}))?(?!\d)(?P<after>\s?[A-Z]{{3}}\b)?")
_PROMO_BEFORE = re.compile(r"\b(over|above|under|spend|save|saved?|off|of|get|add|for|up to|another|extra|worth|credit|earn|minimum)\s*:?\s*$", re.I)
_PROMO_AFTER = re.compile(r"\s*(off\b|credit\b|/\s?mo\b|per month|a month|\+|or more|gift)", re.I)
_SALE = re.compile(r"\b(sale price|special price|current price(?: is)?|now)\s*:?\s*$", re.I)
_REGULAR = re.compile(r"\b(regular price|original price(?: was)?|was|compare at(?: price)?|list price|msrp|reg\.?)\s*:?\s*$", re.I)
_FROM = re.compile(r"\b(from|starting at|as low as|starts at)\s*:?\s*$", re.I)
MANY = "*"
MAX_NODES = 150_000


def _attrs(s: str) -> dict:
    return {m.group(1).lower(): htmllib.unescape(m.group(2) or m.group(3) or m.group(4) or "") for m in _ATTR.finditer(s)}


class _Page:
    """The page as flat lists: nodes in reading order, and the words, each knowing its node."""

    def __init__(self, page: str, base: str):
        self.parent, self.tag, self.first, self.last, self.key, self.words = [-1], ["#"], [0], [0], [""], []
        self.name, self.links = {}, []            # node -> aria-label/title/alt; nodes that link to a product
        self.titled: set[int] = set()             # nodes a theme calls a title: class="product-title", "item-name"
        self.slugs: dict[str, tuple[str, bool]] = {}   # slug, is the address surely a product's
        self._read(page, base)
        for n in range(len(self.parent) - 1, 0, -1):   # a box knows whether it holds one product's links or several
            p = self.parent[n]
            if self.key[n]:
                self.key[p] = self.key[n] if self.key[p] in ("", self.key[n]) else MANY

    def _read(self, page: str, base: str):
        stack, struck, pos, broken, low = [0], [], 0, 0, None
        while True:
            i = page.find("<", pos)
            text = page[pos:i if i >= 0 else len(page)]
            if text.strip():
                self.words.append((htmllib.unescape(text), bool(struck)))
            elif text and self.words and self.words[-1][0][-1:] not in (" ", "\n"):
                self.words.append((" ", False))
            if i < 0 or len(self.parent) > MAX_NODES:
                break
            if page.startswith("<!--", i):
                j = page.find("-->", i)
                if j < 0:
                    break
                pos = j + 3
                continue
            m = _TAG.match(page, i)
            if not m:   # "<3", "<!doctype", or a quote that never closes (each of those is a scan to the end: a few only)
                broken += page[i + 1:i + 2].isalpha()
                j = page.find(">", i)
                if j < 0 or broken > 20:
                    break
                pos = j + 1 if page[i + 1:i + 2] in ("!", "?", "/") or page[i + 1:i + 2].isalpha() else i + 1
                continue
            pos, closing, tag = m.end(), bool(m.group(1)), m.group(2).lower()
            if tag not in _INLINE and tag != "img":
                self.words.append(("\n", False))
            if closing:
                if tag in self.tag[-1:] or tag in (self.tag[n] for n in stack[-60:]):
                    while len(stack) > 1:
                        n = stack.pop()
                        self.last[n] = len(self.words)
                        if struck and struck[-1] == n:
                            struck.pop()
                        if self.tag[n] == tag:
                            break
                continue
            if tag in _RAW and not m.group(3).endswith("/"):
                low = low if low is not None else page.lower()
                j = low.find("</" + tag, pos)
                if j < 0:
                    break
                pos = j
                continue
            if tag in _SELF_CLOSING and self.tag[stack[-1]] == tag:   # <li> after an unclosed <li>
                self.last[stack[-1]] = len(self.words)
                stack.pop()
            if tag == "sup" and self.words and re.search(r"\$\s?[\d,]+\s*$", self.words[-1][0]):
                self.words.append((".", bool(struck)))   # $18<sup>00</sup>
            n = len(self.parent)
            self.parent.append(stack[-1]); self.tag.append(tag); self.key.append("")
            self.first.append(len(self.words)); self.last.append(len(self.words))
            a = _attrs(m.group(3)) if tag in ("a", "img") or "class" in m.group(3) else {}
            if tag == "a":
                k = product_key(a.get("href", ""), base)
                if k:
                    self.key[n] = k[0]
                    self.slugs[k[0]] = k
                    self.links.append(n)
            if tag in _HEAD or _TITLE.search(a.get("class", "")):
                self.titled.add(n)
            said = a.get("aria-label") or a.get("title") or a.get("alt")
            if said and tag in ("a", "img"):
                self.name[n] = said
            if tag in _VOID or m.group(3).endswith("/") and tag not in _INLINE | _HEAD | {"div", "li", "p"}:
                continue
            stack.append(n)
            if tag in ("s", "del", "strike") or _WAS.search(a.get("class", "")):
                struck.append(n)
        for n in stack:
            self.last[n] = len(self.words)

    def text(self, n: int, keep_struck: bool = True) -> str:
        return "".join(w for w, s in self.words[self.first[n]:self.last[n]] if keep_struck or not s)


def product_key(href: str, base: str) -> tuple[str, bool] | None:
    """(the slug that is the same wherever this product is linked from, is the address surely a product's), or None.
    /products/blue-mug surely is; /shop/blue-mug is one on some sites and a category (/shop/mugs) on others."""
    if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
        return None
    try:
        path = unquote(urlsplit(urljoin(base, href)).path)
    except ValueError:
        return None
    m = None
    for m in _PRODUCT.finditer(path):   # /collections/mugs/products/blue-mug: the last one
        pass
    if not m:
        return None
    slug = (m.group(1) or m.group(2) or m.group(3)).lower()
    return None if _NOT_A_SLUG.fullmatch(slug) else (slug, not m.group(3))


def _lines(t: str) -> list[str]:
    return [x for x in (re.sub(r"\s+", " ", y).strip() for y in t.split("\n")) if x]


def _prices(text: str) -> list[tuple[str, str, bool]]:
    """(price, "sale" | "regular" | "", is it only where the prices start) for each price that is an item's own."""
    t = re.sub(r"\s+", " ", text)
    out, end = [], 0
    for m in _PRICE.finditer(t):
        before = t[max(end, m.start() - 40):m.start()]
        gap, end = t[end:m.start()], m.end()
        foreign = (m.group("cc") or "").strip() not in ("", "US", "USD") and (m.group("cc") or "").strip() in _FOREIGN
        if foreign or (m.group("after") or "").strip() in _FOREIGN:
            continue
        if re.fullmatch(r"\s?(-|–|—|to|through)\s?", gap) and out:   # $13 – $20
            out[-1] = (*out[-1][:2], True)
            continue
        if _PROMO_BEFORE.search(before) or _PROMO_AFTER.match(t, m.end()):
            continue
        start = bool(_FROM.search(before))
        before = _FROM.sub("", before)
        kind = "sale" if _SALE.search(before) else "regular" if _REGULAR.search(before) else ""
        out.append((m.group("n").replace(",", "") + ("." + m.group("c") if m.group("c") else ""), kind, start))
    return out


_FOREIGN = {"CA", "C", "CAD", "A", "AU", "AUD", "NZ", "NZD", "HK", "HKD", "S", "SG", "SGD", "R", "BRL", "MX", "MXN", "NT", "TWD"}


def _price(p: _Page, n: int) -> tuple[str, bool] | None:
    found = _prices(p.text(n, keep_struck=False))
    for kind in ("sale", "", "regular"):
        for price, k, start in found:
            if k == kind and float(price) > 0:
                return price, start
    return None


def _good(s: str) -> str:
    s = re.sub(r"\s+", " ", re.split(r"[★☆⭐$]", s or "")[0]).strip(" -–—|·•:")   # "Franklin 2 – Black★ 4.7 (218) $80"
    return s if s and len(s) <= 160 and re.search(r"[^\W\d_]{2}", s) and not LABEL.fullmatch(s) else ""


def _name(p: _Page, n: int, key: str) -> str:
    """The product's name in its box: a title, else the link's own words, else its label or picture's words."""
    end = n + 1
    while end < len(p.parent) and p.first[end] < p.last[n]:
        end += 1
    inside = [x for x in range(n, end) if _within(p, x, n)]
    for x in inside:
        if x in p.titled:
            for line in _lines(p.text(x)):
                if s := _good(line):
                    return s
    links = [x for x in inside if p.key[x] == key and p.tag[x] == "a"]
    for x in links:
        for line in _lines(p.text(x)):
            if s := _good(line):
                return s
    for x in links + [x for x in inside if p.tag[x] == "img"]:
        if s := _good(p.name.get(x, "")):
            return s
    words = re.sub(r"[-_+]+", " ", p.slugs[key][0]).strip()
    return words[:1].upper() + words[1:] if re.search(r"[a-z]{3}", words) else ""


def _within(p: _Page, x: int, n: int) -> bool:
    while x > n:
        x = p.parent[x]
    return x == n


def products(page: str, base: str = "https://shop.example/") -> dict:
    """{"items": [{"name", "price_usd"}], "sold_out": names, "starts_at": names, "unpriced": how many products are
    linked with no price in their own box}, in the page's order."""
    p = _Page(page, base)
    items, sold, starts, done, tried = [], [], [], set(), {}
    for link in p.links:
        key = p.key[link]
        tried[key] = tried.get(key, 0) + 1
        if key in done or tried[key] > 12 or len(done) >= 200:   # menus and colour swatches repeat a link; enough is enough
            continue
        n, price = link, None
        while True:   # up from the link, while the box is still this one product's
            price = _price(p, n) if p.last[n] - p.first[n] < 600 else None
            up = p.parent[n]
            if price or up <= 0 or p.key[up] != key or p.tag[up] in ("body", "main", "html") or p.last[up] - p.first[up] >= 600:
                break
            n = up
        if not price:
            continue
        while True:   # the rest of the box: a name, or a "sold out" badge, may sit beside the price's part of it
            up = p.parent[n]
            if up <= 0 or p.key[up] != key or p.tag[up] in ("body", "main", "html", "section") or len(p.text(up)) > 700 \
                    or len(_prices(p.text(up))) > len(_prices(p.text(n))):
                break
            n = up
        name = _name(p, n, key)
        if not name:
            continue
        done.add(key)
        if _SOLD.search(_NOT_SOLD.sub("", p.text(n))):
            sold.append(name)
            continue
        if price[1]:
            starts.append(name)
        items.append({"name": name, "price_usd": price[0]})
    unpriced = {k for n in p.links if (k := p.key[n]) not in done and p.slugs[k][1]}
    return {"items": items, "sold_out": sold, "starts_at": starts, "unpriced": len(unpriced)}


_SHOP_LINK = (r"/collections/all/?$", r"/(?:shop-all|all-products|collections/(?:shop-all|all-products))/?$", r"/(?:shop|store|products)/?$",
              r"/(?:online-?|web-?)?(?:shop|store)(?:-\w+)?/?$")


def shop_link(page: str, base: str) -> str:
    """The page's own link to all its products (same site), or ''."""
    here = urlsplit(base)
    host = (here.hostname or "").removeprefix("www.")
    found = {}
    for m in re.finditer(r"\shref=[\"']([^\"'<>\s]{1,300})[\"']", page, re.I):
        try:
            u = urlsplit(urljoin(base, htmllib.unescape(m.group(1))))
        except ValueError:
            continue
        h = (u.hostname or "").removeprefix("www.")
        if u.scheme != "https" or not (h == host or h.endswith("." + host)) or u.path.rstrip("/") == here.path.rstrip("/"):
            continue
        for rank, pat in enumerate(_SHOP_LINK):
            if re.search(pat, u.path, re.I):
                found.setdefault(rank, f"https://{u.netloc}{u.path}")
    return found[min(found)] if found else ""


def currency(page: str) -> str:
    """The currency the shop itself says its prices are in ('' when it doesn't say)."""
    m = (re.search(r"Shopify\.currency\s*=\s*\{\s*\"active\"\s*:\s*\"([A-Z]{3})\"", page)
         or re.search(r"<meta[^>]{0,200}(?:og|product):price:currency[^>]{0,60}content=[\"']([A-Z]{3})[\"']", page)
         or re.search(r"\"priceCurrency\"\s*:\s*\"([A-Z]{3})\"", page))
    return m.group(1) if m else ""


def asks_to_sign_in(page: str) -> bool:
    return bool(re.search(r"<input[^>]{0,400}type=[\"']?password", page, re.I))
