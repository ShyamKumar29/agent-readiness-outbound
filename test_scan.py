"""Self-checks for the rules in scan.py, with no network. Run: python test_scan.py"""
from scan import DELIVERY_RE, emails_in, has_product_markup, pick_hook, product_facts, robots_blocked, search_verdict


def test_product_facts_reads_json_ld():
    page = ('<script type="application/ld+json">{"@type":"Product","name":"Sapphire Ink","offers":'
            '{"@type":"Offer","price":"250.00","availability":"https://schema.org/InStock"}}</script>')
    assert product_facts(page) == {"name": "Sapphire Ink", "price": "250.00", "availability": "InStock"}
    assert has_product_markup(page) and not has_product_markup("<h1>About us</h1>")


def test_product_facts_reads_variants_and_reports_gaps():
    page = ('<script type="application/ld+json">{"@graph":[{"@type":["ProductGroup"],"name":"Planner",'
            '"hasVariant":[{"@type":"Product","offers":{"price":499}}]}]}</script>')
    facts = product_facts(page)
    assert facts["price"] == "499" and "availability" not in facts
    assert product_facts("<h1>Plain page</h1>") == {"name": "Plain page"}
    meta = '<meta property="product:price:amount" content="99"><meta property="og:availability" content="instock">'
    assert product_facts(meta) == {"price": "99", "availability": "instock"}


def test_robots_separates_shopping_agents_from_training_crawlers():
    url = "https://ink.in/products/blue"
    shop, train = robots_blocked("User-agent: ChatGPT-User\nDisallow: /\n\nUser-agent: GPTBot\nDisallow: /\n", url)
    assert shop == ["ChatGPT-User"] and train == ["GPTBot"]
    assert robots_blocked("User-agent: *\nDisallow: /checkout\n", url)[0] == []
    assert len(robots_blocked("User-agent: *\nDisallow: /\n", url)[0]) == 6


def test_emails_skip_scripts_and_placeholders_and_decode_cloudflare():
    hidden = "12" + "".join(f"{ord(ch) ^ 0x12:02x}" for ch in "care@ink.in")
    pages = ['<a href="mailto:owner@gmail.com">mail</a><p>abc@xyz.com</p><script>"vendor@app.studio"</script>',
             f'<span data-cfemail="{hidden}"></span>']
    assert emails_in(pages, "www.ink.in") == ["care@ink.in", "owner@gmail.com"]


def test_search_verdict():
    assert search_verdict('<main><div><a href="/products/blue">Blue</a><span>Rs. 250</span></div></main>', "ink")[0] == "PASS"
    assert search_verdict('<main><div><a href="/products/blue">Blue</a><span>$12.00 USD</span></div></main>', "ink")[0] == "PASS"
    assert search_verdict('<main><div><a href="/product/blue">Blue</a><b class="km_price">3755</b></div></main>', "ink")[0] == "PASS"
    assert search_verdict('<main><div><a href="/products/blue">Blue</a></div></main>', "ink")[0] == "FAIL"
    custom = '<main><div><a href="/catalogue/books/kolam">Kolam</a><span>₹ 250</span></div></main>'
    assert search_verdict(custom, "kolam")[0] == "FAIL" and search_verdict(custom, "kolam", "/catalogue/")[0] == "PASS"
    assert search_verdict("<main></main>", "ink")[0] == "FAIL"


def test_delivery_rule():
    for said in ("Books are shipped within 3–6 working days", "Ships between Dec 08 and Dec 09",
                 "Delivery within 4-6 business days", "orders before 1PM are shipped the same day",
                 "We ship with Bluedart and estimate that your package will reach you within 5-6 working days"):
        assert DELIVERY_RE.search(said), said
    for silent in ("FREE Delivery on all orders above ₹999!", "Shipping calculated at checkout", "Ships worldwide",
                   "Estimated Delivery Enter pincode to know estimated delivery date Free Delivery on order above Rs 2000 "
                   "7 days returns and exchanges"):
        assert not DELIVERY_RE.search(silent), silent


def test_hook_is_the_most_serious_failure():
    assert pick_hook({"access": "PASS", "robots": "UNKNOWN", "product": "FAIL", "search": "FAIL"}) == "product"
    assert pick_hook({"access": "PASS", "product": "PASS"}) == ""


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
    print("all checks pass")
