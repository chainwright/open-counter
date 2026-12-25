"""A maker's own shop page, as shop builders really write it (25 Dec: checked on some thirty live shops of potters,
woodworkers, soap and candle makers). Before this reader, "4 ornaments for $36", "total reviews $189", "free shipping
over $50" and sold-out pieces arrived as items, and a sale piece came in at its old price. The markup below keeps each
builder's skeleton; the shops and things in it are made up."""
import time

import pytest

from opencounter import pricelist, shopper, storefront, webfetch
from tests.test_webfetch import PUBLIC, fresh, html, net  # noqa: F401  (fixtures)

SHOPIFY = """<div class="announcement">Free shipping over $75 · Spend $100, get a $20 store credit</div>
<ul class="grid">
<li><div class="card"><div class="card__media"><a href="/products/fern-mug" aria-label="Fern mug - Moss"></a><span class="badge">Sale</span></div>
 <h3 class="card__heading"><a href="/products/fern-mug?variant=1">Fern mug</a></h3><div class="price price--on-sale">
 <div class="price__regular"><span class="visually-hidden">Regular price</span><span>$40.00 USD</span></div>
 <div class="price__sale"><span class="visually-hidden">Regular price</span><s class="price-item--regular">$40.00 USD</s>
 <span class="visually-hidden">Sale price</span><span>$32.00 USD</span></div>
 <small class="unit-price hidden">Unit price / per</small></div></div></li>
<li><div class="card"><h3><a href="/collections/all/products/moon-jar">Moon jar</a></h3><span class="badge">Sold out</span>
 <div class="price"><span>Regular price</span><span>$180.00 USD</span></div></div></li>
<li><div class="card"><h3><a href="/products/new-moon-bowl">New Moon bowl</a></h3><select><option>Variant sold out or unavailable</option></select>
 <span class="visually-hidden">Variant sold out or unavailable</span><div>From $ 48.00</div><div>or 4 payments of $12.00 with Shop Pay</div></div></li>
</ul>"""
WIX = """<ul><li><a href="https://shop.example.com/product-page/star-ornament"><img alt="star.jpg"></a><div>Quick View</div>
<a href="https://shop.example.com/product-page/star-ornament"><p>Star Ornament</p><span>Price</span><span>$10.00</span></a><div>4 ornaments for $36</div><button>Add to Cart</button></li>
<li><a href="https://shop.example.com/product-page/celadon-bowl"><p>Celadon Bowl</p><span>Price</span><span>$50.00</span></a><div>Out of Stock</div></li></ul>"""
WOO = """<ul class="products"><li class="product"><a href="https://shop.example.com/product/oat-soap/"><h2 class="woocommerce-loop-product__title">Oat soap</h2>
<span class="price"><del><span>&#36;</span>9.00</del> <span class="screen-reader-text">Original price was: &#36;9.00.</span><ins><span>&#36;</span>7.50</ins><span class="screen-reader-text">Current price is: &#36;7.50.</span></span></a>
<a href="?add-to-cart=12">Add to cart</a></li>
<li class="product"><a href="https://shop.example.com/product/body-butter/"><h2>Body butter</h2><span class="price">&#36;13.00 &ndash; &#36;20.00</span></a><a href="/product/body-butter/">Select options</a></li></ul>"""
SQUARESPACE = """<div class="products-flex"><div class="grid-item"><a href="/store/p/pine-candle"><img alt=""></a><div class="grid-meta"><div class="grid-title">Pine candle</div><div class="product-price">$18<sup>50</sup></div></div></div>
<div class="grid-item"><a href="/store/p/wax-melt"><div class="grid-title">Wax melt</div><div>$8.00</div></a></div></div>"""


def read(page):
    r = storefront.products(page, "https://shop.example.com/")
    return [(i["name"], float(i["price_usd"])) for i in r["items"]], r["sold_out"], r["starts_at"]


@pytest.mark.parametrize("page,want", [
    (SHOPIFY, ([("Fern mug", 32.0), ("New Moon bowl", 48.0)], ["Moon jar"], ["New Moon bowl"])),
    (WIX, ([("Star Ornament", 10.0)], ["Celadon Bowl"], [])),
    (WOO, ([("Oat soap", 7.5), ("Body butter", 13.0)], [], ["Body butter"])),
    (SQUARESPACE, ([("Pine candle", 18.5), ("Wax melt", 8.0)], [], [])),
], ids=["shopify", "wix", "woocommerce", "squarespace"])
def test_each_builders_page_gives_its_products_todays_prices_and_what_is_sold_out(page, want):
    assert read(page) == want


def test_a_name_comes_from_the_title_then_the_link_then_the_picture_then_the_address():
    card = lambda inner: f'<div><div>{inner}</div><div><a href="/products/other">Other</a> $3</div></div>'
    assert read(card('<a href="/products/x1">Quick view</a><h4>Oak spoon</h4>$22'))[0][0] == ("Oak spoon", 22.0)
    assert read(card('<a href="/products/x1">Franklin 2 – Black★ 4.7 (218) $80</a>'))[0][0] == ("Franklin 2 – Black", 80.0)
    assert read(card('<a href="/products/x1"><img alt="Blue pitcher"></a><p>$64</p>'))[0][0] == ("Blue pitcher", 64.0)
    assert read(card('<a href="/products/vanilla-bean-candle"></a><p>$18</p>'))[0][0] == ("Vanilla bean candle", 18.0)
    for real in ("New Moon mug", "Limited press print", "Save the bees card", "From the garden soap", "Only child tee", "Reviewer's notebook"):
        assert read(card(f'<a href="/products/x1">{real}</a> $5'))[0][0][0] == real and pricelist.clean_name(real) == real


def test_a_price_in_another_dollar_or_an_offer_is_not_the_items_price():
    one = lambda t: read(f'<ul><li><a href="/products/a">Bell</a> {t}</li><li><a href="/products/b">Cup</a> $1</li></ul>')[0]
    assert one("CA$30.00")[0] == ("Cup", 1.0) and one("$30.00 CAD")[0] == ("Cup", 1.0)
    assert one("US$30.00")[0] == ("Bell", 30.0) and one("$1,250.00 USD")[0] == ("Bell", 1250.0)
    assert one("<s>$40</s> $30")[0] == ("Bell", 30.0) and one('<span class="compare-at">$40</span> <span>$30</span>')[0] == ("Bell", 30.0)
    assert one("ask for a quote")[0] == ("Cup", 1.0)   # the next thing's price is not this one's
    assert one("Save $5 $25")[0] == ("Bell", 25.0) and one("$25 $5 off with email")[0] == ("Bell", 25.0)


def shop_net(net, **pages):
    net["dns"]["shop.example.com"] = [PUBLIC]
    for path, page in pages.items():
        net["pages"][("shop.example.com", "/" + path.replace("__", "/").strip("_"))] = page if isinstance(page, tuple) else html(page)


@pytest.fixture
def no_model(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("the model was asked")
    monkeypatch.setattr(pricelist, "_ask_model", boom)


def test_the_maker_is_told_what_was_left_out_and_why_and_no_model_is_paid(net, no_model):
    shop_net(net, _=SHOPIFY)
    out = webfetch.from_url("https://shop.example.com/", ())
    assert [(i["title"], i["price_usd"]) for i in out["items"]] == [("Fern mug", 32.0), ("New Moon bowl", 48.0)]
    assert "no AI" in out["read_by"] and "Sold out on your page, so not here: Moon jar." in out["note"] and '"from" price for New Moon bowl' in out["note"]
    many = "<ul>" + "".join(f'<li><a href="/products/p{i}">Piece {i}</a> ${i + 1}</li>' for i in range(20)) + "</ul>"
    shop_net(net, many=many)
    out = webfetch.from_url("https://shop.example.com/many", ())
    assert len(out["items"]) == 12 and out["dropped"] == 0 and "the first 12 of the 20 on your page" in out["note"]


def test_a_front_page_leads_to_the_shops_own_page_of_everything(net, no_model):
    front = '<a href="https://elsewhere.example/shop">x</a><a href="/collections/all">Shop all</a><h1>Hello</h1>'
    shop_net(net, _=front, collections__all=SHOPIFY)
    out = webfetch.from_url("https://shop.example.com/", ())
    assert len(out["items"]) == 2 and out["url"] == "https://shop.example.com/collections/all"
    assert [s[2] for s in net["sent"]] == ["/", "/collections/all"]   # two pages of this shop, never another site's
    one = '<a href="/collections/all">All</a><li><a href="/products/fern-mug">Fern mug</a> $32</li>'
    shop_net(net, one=one, collections__all=(429, {}, b""))   # the second page is refused: the first still stands
    assert [i["title"] for i in webfetch.from_url("https://shop.example.com/one", ())["items"]] == ["Fern mug"]


def test_a_link_to_another_site_is_not_followed(net, no_model):
    net["dns"]["elsewhere.example"] = [PUBLIC]
    shop_net(net, _='<a href="https://elsewhere.example/shop">Shop</a><p>Hello</p>')
    with pytest.raises(webfetch.Refused, match="no prices in dollars"):
        webfetch.from_url("https://shop.example.com/", ())
    assert [s[1] for s in net["sent"]] == ["shop.example.com"]


def test_a_second_page_is_guarded_like_the_first(net, no_model):
    net["dns"]["evil.shop.example.com"] = ["10.0.0.5"]
    shop_net(net, _='<a href="https://evil.shop.example.com/shop">Shop</a>')
    with pytest.raises(webfetch.Refused, match="public internet"):
        webfetch.from_url("https://shop.example.com/", ())
    assert [s[1] for s in net["sent"]] == ["shop.example.com"]


@pytest.mark.parametrize("page,says", [
    ((429, {}, b""), "paste your price list"), ((403, {}, b""), "Nothing is wrong with your shop"), ((404, {}, b""), "no page at that address"),
    ('<a href="/shop">Shop</a>', "your shop's page https://shop.example.com/shop couldn't be read"),
    ("<h1>Shop closed until spring</h1>", "no prices in dollars"), ('<form><input type="password"></form><p>Opening soon</p>', "password"),
    ('<script>Shopify.currency = {"active":"CAD","rate":"1.0"};</script>' + SHOPIFY, "prices are in CAD"),
    ('<div><p>$18</p></div><div><a href="/products/warmer">Warmer</a></div><div><a href="/products/amber">Amber</a></div><div><p>$22</p></div>', "which prices belong"),
])
def test_a_page_that_cant_be_read_says_why_and_what_to_do(net, no_model, page, says):
    shop_net(net, _=page)
    with pytest.raises(webfetch.Refused, match=says):
        webfetch.from_url("https://shop.example.com/", ())


def test_product_data_that_says_out_of_stock_is_not_for_sale(net, no_model):
    ld = lambda name, av: ('{"@type":"Product","name":"%s","offers":[{"price":"20","priceCurrency":"USD","availability":"https://schema.org/%s"},'
                           '{"price":"24","priceCurrency":"USD","availability":"http://schema.org/%s"}]}' % (name, *av))
    page = '<script type="application/ld+json">[%s,%s]</script>' % (ld("Vase", ("OutOfStock", "InStock")), ld("Lamp", ("OutOfStock", "SoldOut")))
    shop_net(net, _=page)
    out = webfetch.from_url("https://shop.example.com/", ())
    assert [(i["title"], i["price_usd"]) for i in out["items"]] == [("Vase", 24.0)] and "Lamp" in out["note"]


def test_a_pasted_list_keeps_the_makers_own_words(monkeypatch):
    items = pricelist.finish(pricelist.parse_rules(
        "Dinner charger $80\nBeetle brooch $18\nLincoln portrait mug $24\nFree shipping on orders over $50\n4 ornaments for $36\nPorsche keyring $9"))[0]
    assert [i["title"] for i in items] == ["Dinner charger", "Beetle brooch", "Lincoln portrait mug", "keyring"]
    assert pricelist.clean_name("Leopard Skin Jasper Earrings in 14K Gold Fill by Studio Something Jewelry") == "Leopard Skin Jasper Earrings in 14K Gold Fill"
    long = pricelist.clean_name("Hand-thrown stoneware serving platter with a wide speckled rim and foot")
    assert len(long) <= 60 and long.endswith("speckled")


@pytest.mark.parametrize("unit", ["<script>", '<a "', "<", "a<", "<div>", "<!--", '<script type="application/ld+json">', '<a href="',
                                  '<div><a href="/products/x">M</a>', '<a href="/products/x">$1 ', "<input ", "<meta ", "<form><nav>"])
def test_a_page_built_to_be_slow_is_read_in_one_pass(unit):
    """5 MB of the worst repeats took minutes with the old patterns; four times the page may take about four times as long."""
    def cost(n):
        page, t = (unit * (n // len(unit) + 1))[:n], time.process_time()
        storefront.products(page, "https://shop.example.com/"); storefront.shop_link(page, "https://shop.example.com/")
        webfetch.jsonld_products(page); webfetch.visible_text(page)
        return time.process_time() - t
    assert cost(1_200_000) < 4
