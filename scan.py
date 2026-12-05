"""Scan online stores the way an AI shopping agent reads them, then draft one cold email per store.

    python scan.py leads.csv        # writes out/results.csv, out/drafts.md and out/report.html

Every check is a plain rule on the store's own public pages. No model is used: the facts in a cold
email must be exact, and a rule is free, fast and easy to check by hand. Nothing is ever sent.
"""
import concurrent.futures as cf
import csv
import datetime
import html
import json
import re
import sys
from pathlib import Path
from urllib.parse import quote_plus, unquote, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
AGENT_UA = "Mozilla/5.0 (compatible; AgentReadinessCheck/0.1; AI shopping agent)"
SENDER = "[Your name]\nGeneral Machines"

# Agents that open a store for a shopper, or feed AI search answers. Blocking them costs sales.
SHOPPING_AGENTS = {
    "ChatGPT-User": ("ChatGPT", "the agent ChatGPT sends when a shopper asks it to open a page"),
    "OAI-SearchBot": ("ChatGPT", "the crawler that puts stores into ChatGPT search"),
    "Claude-User": ("Claude", "the agent Claude sends when a shopper asks it to open a page"),
    "Claude-SearchBot": ("Claude", "the crawler that puts stores into Claude's search"),
    "Perplexity-User": ("Perplexity", "the agent Perplexity sends when a shopper asks it to open a page"),
    "PerplexityBot": ("Perplexity", "the crawler that puts stores into Perplexity's answers"),
}
# Training crawlers. Blocking them is a fair choice and does not stop shopping agents, so it is only noted.
TRAINING_BOTS = ["GPTBot", "ClaudeBot", "CCBot", "Google-Extended", "Applebot-Extended", "Meta-ExternalAgent"]

CHECKS = ["access", "robots", "product", "search", "delivery", "returns"]  # most serious first: the first FAIL leads the email
PRICE_RE = re.compile(r"(₹|\$|€|£|\brs\.?|\binr|\busd)\s?\d", re.I)
PRICE_CLASS_RE = re.compile(r"price|money|amount", re.I)
_SHIP = r"\b(?:deliver|dispatch|ship|arriv|reach)\w*"
_WHEN = (r"(?:\b\d+\s*(?:(?:-|–|to)\s*\d+\s*)?(?:working |business )?(?:days?|hours?|hrs|weeks?)\b"
         r"(?!\s*(?:easy\s+)?(?:return|exchange|replace|refund|warranty|money))"  # "7 days returns" is not a delivery time
         r"|same[- ]day|next[- ]day|\btomorrow\b|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}\b)")
DELIVERY_RE = re.compile(rf"{_SHIP}[^.!?]{{0,100}}?{_WHEN}|{_WHEN}[^.!?]{{0,30}}?{_SHIP}", re.I)
PINCODE_RE = re.compile(r"pin\s?code", re.I)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
JUNK_EMAIL_RE = re.compile(r"\.(png|jpe?g|gif|webp|svg|css|js)$|sentry|wixpress|^(abc|xyz|test|name|you|your|user|email)@"
                           r"|@(example|domain|email|xyz|yourdomain|yourstore|test)\.", re.I)
PRODUCT_PATH_RE = re.compile(r"/products?/[^/?#]+")
NOT_PRODUCT_RE = re.compile(r"blog|about|contact|polic|privacy|terms|account|cart|checkout|collection|categor|tag|author"
                            r"|page|info|news|event|faq|login|search|wishlist|company|career|job|press|workshop", re.I)
STOPWORDS = {"with", "pack", "from", "edition", "india", "online", "free", "best", "combo"}


def get(url, ua=BROWSER_UA):
    try:
        return requests.get(url, headers={"User-Agent": ua, "Accept-Language": "en-IN,en;q=0.9"}, timeout=20)
    except requests.RequestException:
        return None


def challenged(r):
    return r.headers.get("cf-mitigated") == "challenge" or "<title>just a moment" in r.text[:5000].lower()


def walled(r):
    """True when a bot wall answered instead of the store."""
    return r.status_code in (401, 403, 429, 503) or challenged(r)


def describe(r):
    if r is None:
        return "no response"
    return f"HTTP {r.status_code}" + (" and a Cloudflare challenge page" if challenged(r) else "")


def visible_text(page):
    soup = BeautifulSoup(page, "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    return soup.get_text(" ", strip=True)


def walk(x):
    """Every dict inside parsed JSON, depth first."""
    if isinstance(x, dict):
        yield x
        for v in x.values():
            yield from walk(v)
    elif isinstance(x, list):
        for v in x:
            yield from walk(v)


def ld_products(soup):
    """Product and ProductGroup nodes in the page's JSON-LD."""
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.get_text(), strict=False)
        except ValueError:
            continue
        for node in walk(data):
            types = node.get("@type")
            if any(t in ("Product", "ProductGroup") for t in (types if isinstance(types, list) else [types])):
                yield node


def has_product_markup(page):
    soup = BeautifulSoup(page, "html.parser")
    og = soup.find("meta", property="og:type")
    return bool((og is not None and "product" in (og.get("content") or "").lower())
                or soup.find(attrs={"itemtype": re.compile(r"schema\.org/Product$", re.I)})
                or next(ld_products(soup), None))


def product_facts(page):
    """Name, price and stock as an agent reads them: JSON-LD first, then microdata and meta tags."""
    soup = BeautifulSoup(page, "html.parser")
    facts = {}
    for node in ld_products(soup):
        if node.get("name"):
            facts.setdefault("name", html.unescape(str(node["name"])))
        for offer in walk(node.get("offers")):
            price = offer.get("price") or offer.get("lowPrice")
            if price not in (None, ""):
                facts.setdefault("price", str(price))
            if offer.get("availability"):
                facts.setdefault("availability", str(offer["availability"]).rsplit("/", 1)[-1])
    for key in ("price", "availability"):
        if key not in facts:
            tag = (soup.find(attrs={"itemprop": key})
                   or soup.find("meta", property=re.compile(rf"^(product|og):{key}(:amount)?$")))
            value = tag and (tag.get("content") or tag.get("href") or tag.get_text(strip=True))
            if value:
                facts[key] = value if key == "price" else value.rsplit("/", 1)[-1]
    if not facts.get("name") and soup.find("h1"):
        facts["name"] = soup.find("h1").get_text(" ", strip=True)
    return facts


def robots_blocked(robots_txt, url):
    """Which shopping agents and which training crawlers robots.txt keeps away from url."""
    rp = RobotFileParser()
    rp.parse(robots_txt.splitlines())
    return ([a for a in SHOPPING_AGENTS if not rp.can_fetch(a, url)],
            [a for a in TRAINING_BOTS if not rp.can_fetch(a, url)])


def shows_price(node):
    return bool(PRICE_RE.search(node.get_text(" "))) or any(
        re.search(r"\d", el.get_text()) for el in node.find_all(class_=PRICE_CLASS_RE))


def search_verdict(page, term, prefix="/products/"):
    """Does a plain read of the search results show products, with prices next to them?
    prefix is where this store keeps product pages, e.g. /catalogue/."""
    soup = BeautifulSoup(page, "html.parser")
    scope = soup.find("main") or soup.body or soup
    is_product = lambda path: bool(PRODUCT_PATH_RE.search(path)) or (path.startswith(prefix) and len(path) > len(prefix))
    links = [a for a in scope.find_all("a", href=True) if is_product(urlparse(a["href"]).path)]
    if not links:
        return "FAIL", f'the results page for "{term.lower()}" comes back with no products at all'
    for a in links[:10]:
        node = a
        for _ in range(6):  # climb from the product link to its card
            node = node.parent or node
            if shows_price(node):
                return "PASS", f'results for "{term}" show prices'
    return "FAIL", f'the results for "{term.lower()}" show no prices, so an agent has to open every product to compare'


def cf_emails(page):
    """Emails hidden by Cloudflare's email obfuscation: hex bytes XORed with the first byte."""
    found = []
    for hexstr in re.findall(r'data-cfemail="([0-9a-fA-F]+)"', page) + re.findall(r"email-protection#([0-9a-fA-F]+)", page):
        key = int(hexstr[:2], 16)
        found.append("".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2)))
    return found


def emails_in(pages, host):
    """Public emails a visitor can see (mailto links and page text, not scripts), the store's own domain first."""
    found = []
    for page in pages:
        soup = BeautifulSoup(page, "html.parser")
        mailto = [unquote(a["href"][7:]).split("?")[0] for a in soup.find_all("a", href=True)
                  if a["href"].lower().startswith("mailto:")]
        for e in mailto + EMAIL_RE.findall(visible_text(page)) + cf_emails(page):
            e = e.strip(" .").lower()
            if EMAIL_RE.fullmatch(e) and not JUNK_EMAIL_RE.search(e) and e not in found:
                found.append(e)
    domain = host.removeprefix("www.")
    return sorted(found, key=lambda e: not e.endswith("@" + domain))


def pick_hook(row):
    return next((c for c in CHECKS if row.get(c) == "FAIL"), "")


def search_term(name):
    words = [w for w in re.findall(r"[A-Za-z]{4,}", name or "") if w.lower() not in STOPWORDS]
    return max(words, key=len) if words else "notebook"


def platform_of(r):
    text = r.text.lower()
    if "cdn.shopify.com" in text or "x-shopid" in r.headers:
        return "shopify"
    if "woocommerce" in text or "/wp-content/" in text:
        return "woocommerce"
    return "other"


def sitemap_locs(url):
    r = get(url)
    return [html.unescape(loc) for loc in re.findall(r"<loc>\s*(.*?)\s*</loc>", r.text)] if r is not None and r.ok else []


def find_product(base, platform, soup, sitemaps):
    """One product page: Shopify's products.json, a product link on the home page, a product sitemap,
    or a home page link whose page carries product markup. '' when none can be confirmed."""
    if platform == "shopify":
        r = get(base + "/products.json?limit=20")
        try:
            for p in r.json()["products"]:
                if any(v.get("available") for v in p.get("variants", [])) and "gift" not in p["handle"]:
                    return f"{base}/products/{p['handle']}"
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
    host = urlparse(base).netloc
    anchors = [(urljoin(base, a["href"]).split("#")[0], a) for a in soup.find_all("a", href=True)]
    links = [u for u in dict.fromkeys(u for u, _ in anchors) if urlparse(u).netloc == host]
    url = next((u for u in links if PRODUCT_PATH_RE.search(urlparse(u).path)), "")
    if url:
        return url
    for sitemap in sitemaps or [base + "/sitemap.xml"]:
        locs = sitemap_locs(sitemap)
        child = next((loc for loc in locs if "product" in loc.lower() and ".xml" in loc.lower()), None)
        urls = sitemap_locs(child) if child else locs
        url = next((u for u in urls if PRODUCT_PATH_RE.search(urlparse(u).path)), "")
        if not url and child:  # a product sitemap: trust its pages
            url = next((u for u in urls if urlparse(u).path.strip("/")), "")
        if url:
            return url
    slugs = [u for u in links if urlparse(u).path.count("/") >= 2 and "-" in urlparse(u).path.strip("/").rsplit("/", 1)[-1]
             and not NOT_PRODUCT_RE.search(urlparse(u).path)]
    priced = {u for u, a in anchors if u in slugs and any(shows_price(p) for p in list(a.parents)[:3])}
    slugs.sort(key=lambda u: u not in priced)  # links sitting next to a price are most likely product cards
    for u in slugs[:6]:
        r = get(u)
        if r is not None and r.status_code == 200 and has_product_markup(r.text):
            return u
    return ""


def returns_page(base, soup, platform):
    """URL of a readable returns policy reachable from the home page, or ''."""
    links = [urljoin(base, a["href"]) for a in soup.find_all("a", href=True)
             if re.search(r"refund|return|cancell?ation|exchange", a["href"] + " " + a.get_text(" "), re.I)]
    if platform == "shopify":
        links.append(base + "/policies/refund-policy")
    for url in dict.fromkeys(links[:3] + links[-1:]):
        r = get(url)
        if r is not None and r.status_code == 200 and not walled(r):
            if len(re.findall(r"return|refund", visible_text(r.text), re.I)) >= 3:  # a policy, not just a footer link
                return url
    return ""


FACTS_LINE = "We simulated 101,416 AI shopping journeys: agents failed on product facts in 37.5% of them, and at payment in under 1%."


def draft(row):
    hook, brand, domain = row["hook"], row["brand"], row["domain"]
    sells = row.get("sells") or "what you sell"
    name = " ".join(re.split(r"\s[-–|]\s", row.get("product_name") or "")[0].split()[:5])
    page = f"your {name} page" if name else f"{domain}{urlparse(row.get('product_url', '')).path}"
    if hook == "access":
        subject = f"{domain} vs AI shopping agents"
        finding = (f"I opened {domain} the way many AI shopping agents do, with a plain request that says "
                   f"it's an agent, and got {row['access_detail']}.")
        stakes = (f"So when a shopper asks an agent to find {sells}, any agent your firewall doesn't already "
                  "know is turned away at the door." if "loads fine" in row["access_detail"] else
                  f"So when a shopper asks an agent to find {sells}, agents that read pages without a full "
                  "browser stop right there.")
        fix = "Letting declared AI agents reach product pages fixes it."
    elif hook == "robots":
        agent = row["robots_blocked"].split(", ")[0]
        name, what = SHOPPING_AGENTS[agent]
        subject = f"you're blocking {name}'s shopping agent"
        finding = f"Your robots.txt blocks {agent}. That isn't a training crawler: it's {what}."
        stakes = f"So when someone asks {name} to find {sells}, your store gets skipped."
        fix = "You can keep blocking training crawlers like GPTBot and still let shopping agents in."
    elif hook == "product":
        if row["product_detail"].startswith("blank"):
            subject = "your product pages, as an AI agent reads them"
            finding = (f"I read {page} the way many AI agents do, without running JavaScript, and it comes back "
                       "blank: no title, no price, no stock.")
        else:
            subject = "can AI agents see your prices?" if "price" in row["product_detail"] else "can AI agents see your stock?"
            finding = (f"On {page}, the {row['product_detail']} isn't in the page's structured data, "
                       "so an AI agent has to guess it from the layout.")
        stakes = FACTS_LINE
        fix = "Putting price and stock in the page's HTML as JSON-LD fixes it; most store themes already have a slot for it."
    elif hook == "search":
        subject = f"searching {brand} as an AI agent"
        finding = f"I searched {domain} the way an agent reads a page: {row['search_detail']}."
        stakes = ("We simulated 101,416 AI shopping journeys, and most wrong refusals (4,419 of 7,655) came "
                  "before the agent opened a single product page.")
        fix = "Putting the results, with price and stock, in the page's HTML fixes it."
    elif hook == "delivery":
        subject = "when would it arrive?"
        finding = (f"On {page}, the delivery date sits behind an \"enter pincode\" box, so an agent reading the page "
                   "can't tell when an order would arrive." if "pincode" in row["delivery_detail"] else
                   f"I read {page} the way an AI agent does, and nothing on it says when an order would ship or arrive.")
        stakes = FACTS_LINE
        fix = 'One line like "Ships in 2 days, arrives in 3 to 5" on product pages fixes it.'
    else:  # returns
        subject = f"{brand}'s returns policy"
        finding = f"An AI agent checking {domain} before it buys can't find a returns policy linked from your home page."
        stakes = "It's one of the facts an agent looks for before it spends someone's money."
        fix = "A plain returns page linked in the footer fixes it."
    body = (f"Hi {brand} team,\n\n{finding} {stakes}\n\n{fix} Want the one-page scan for {domain}? "
            f"Reply \"scan\" and I'll send it.\n\n{SENDER}")
    return subject, body


def finish(row):
    known = [row.get(c) for c in CHECKS if row.get(c) in ("PASS", "FAIL")]
    row["score"] = round(100 * known.count("PASS") / len(known)) if known else ""
    row["hook"] = pick_hook(row)
    if not row["hook"]:
        row["status"] = "drop: passed every check, nothing worth writing about"
    else:
        row["subject"], row["body"] = draft(row)
    return row


def scan(lead):
    if lead.get("skip"):  # dropped by hand, with the reason in leads.csv
        return {**lead, "status": f"drop: {lead['skip']}"}
    domain = re.sub(r"^https?://", "", lead["domain"].strip().lower()).strip("/")
    row = {**lead, "domain": domain, "status": "ok"}
    agent, browser = get(f"https://{domain}", AGENT_UA), get(f"https://{domain}")
    if agent is None and browser is None:
        return {**row, "status": "drop: site did not load"}

    # 1. Can a declared AI agent read the home page at all?
    if agent is not None and not walled(agent):
        row["access"], row["access_detail"] = "PASS", "a declared AI agent can read the home page"
    elif browser is not None and not walled(browser):
        row["access"], row["access_detail"] = "FAIL", f"{describe(agent)}, while a request with a browser's user agent loads fine"
    else:
        row["access"], row["access_detail"] = "FAIL", f"{describe(agent)}, even with a browser's user agent"
    home = next((r for r in (browser, agent) if r is not None and not walled(r)), None)
    if home is None:
        return finish(row)  # nothing more to read: the wall itself is the finding

    u = urlparse(home.url)
    base = f"{u.scheme}://{u.netloc}"
    soup = BeautifulSoup(home.text, "html.parser")
    row["title"] = soup.title.get_text(" ", strip=True)[:80] if soup.title else ""
    row["platform"] = platform_of(home)
    robots = get(base + "/robots.txt")
    robots_ok = robots is not None and robots.status_code == 200 and "<html" not in robots.text[:500].lower()
    sitemaps = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", robots.text) if robots_ok else []
    row["product_url"] = product_url = find_product(base, row["platform"], soup, sitemaps)
    if not product_url:
        return {**row, "status": "drop: couldn't confirm a product page automatically"}

    # 2. Does robots.txt keep shopping agents away from product pages?
    if robots_ok:
        shop, train = robots_blocked(robots.text, product_url)
        row["robots"] = "FAIL" if shop else "PASS"
        row["robots_detail"] = f"blocks {', '.join(shop)}" if shop else "shopping agents may read product pages"
        row["robots_blocked"], row["training_blocked"] = ", ".join(shop), ", ".join(train)
    elif robots is None or robots.status_code in (401, 403, 429) or robots.status_code >= 500:
        row["robots"], row["robots_detail"] = "UNKNOWN", "robots.txt did not load"
    else:
        row["robots"], row["robots_detail"] = "PASS", "no robots.txt, so every agent is allowed"

    # 3. Are price and stock machine-readable on the product page? 5. Does it say when an order arrives?
    p = get(product_url)
    facts = {}
    if p is None or p.status_code != 200 or walled(p):
        for check in ("product", "delivery"):
            row[check], row[check + "_detail"] = "UNKNOWN", "product page did not load"
    else:
        facts, text = product_facts(p.text), visible_text(p.text)
        row["product_name"] = facts.get("name", "")
        missing = [label for key, label in (("price", "price"), ("availability", "stock status")) if not facts.get(key)]
        row["product"] = "FAIL" if missing else "PASS"
        row["product_detail"] = (f"price {facts['price']}, {facts['availability']}" if not missing else
                                 "blank page without JavaScript" if len(text) < 200 else " and ".join(missing))
        when = DELIVERY_RE.search(text)
        row["delivery"], row["delivery_detail"] = (
            ("PASS", when.group(0)[:100]) if when else
            ("FAIL", "delivery date is behind a pincode box") if PINCODE_RE.search(text) else
            ("FAIL", "nothing on the product page says when an order would ship or arrive"))

    # 4. Do the search results carry the deciding facts?
    term = search_term(facts.get("name"))
    q = quote_plus(term)
    row["search_url"] = {"shopify": f"{base}/search?q={q}&type=product",
                         "woocommerce": f"{base}/?s={q}&post_type=product"}.get(row["platform"], f"{base}/search?q={q}")
    s = get(row["search_url"])
    if s is None or s.status_code != 200 or walled(s):
        row["search"], row["search_detail"] = "UNKNOWN", "search page did not load"
    else:
        prefix = "/" + urlparse(product_url).path.strip("/").split("/")[0] + "/"
        row["search"], row["search_detail"] = search_verdict(s.text, term, prefix)
        if row["platform"] == "other" and row["search"] == "FAIL":  # we only guessed this store's search URL
            row["search"], row["search_detail"] = "UNKNOWN", "search URL unknown for this platform"

    # 6. Is there a returns policy an agent can find?
    url = returns_page(base, soup, row["platform"])
    row["returns"], row["returns_detail"] = ("PASS", url) if url else ("FAIL", "no returns policy linked from the home page")

    # Contact: the store's public email, from the home and contact pages.
    pages = [home.text]
    contact = next((urljoin(base, a["href"]) for a in soup.find_all("a", href=True) if "contact" in a["href"].lower()), None)
    c = get(contact) if contact else None
    if c is not None and c.status_code == 200:
        pages.append(c.text)
    row["email"] = next(iter(emails_in(pages, u.netloc)), "")
    return finish(row)


def safe_scan(lead):
    try:
        row = scan(lead)
    except Exception as e:  # one broken store must not lose the whole run
        row = {**lead, "status": f"drop: scan error {type(e).__name__}: {e}"}
    found = (f"DRAFT  {row['hook']}: {row.get(row['hook'] + '_detail', '')}" if row["status"] == "ok"
             else "skip   " + row["status"].removeprefix("drop: "))
    print(f"  {row['domain']:<24}{found[:90]}\n", end="", flush=True)  # one write per line, so threads don't interleave
    return row


def write_outputs(rows, out):
    out.mkdir(exist_ok=True)
    fields = list(dict.fromkeys(k for r in rows for k in r))
    with open(out / "results.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fields)
        writer.writeheader()
        writer.writerows(rows)

    drafted = [r for r in rows if r["status"] == "ok"]
    dropped = [r for r in rows if r["status"] != "ok"]
    md = ["# Outreach drafts (nothing sent)\n",
          f"{len(drafted)} drafts from {len(rows)} stores scanned on {datetime.date.today()}. Every store sells books, "
          "stationery or pens on its own site: the hardest category for agents in CartTrace-100k. Each email opens "
          "with the store's most serious finding and is tagged with it, so replies can be compared by hook.\n"]
    for i, r in enumerate(drafted, 1):
        md += [f"## {i}. {r['brand']} ({r['domain']})\n",
               f"- To: {r.get('email') or 'no public email found: find another channel before sending'}",
               f"- Why: {r.get('category', '')} on its own "
               f"{ {'shopify': 'Shopify', 'woocommerce': 'WooCommerce'}.get(r.get('platform'), 'custom') } site, and the scan found a gap "
               f"they can fix in a day: {r.get(r['hook'] + '_detail', '')}",
               f"- Hook: {r['hook']}, score {r['score']}/100, checked page: {r.get('product_url', '')}\n",
               f"**Subject:** {r['subject']}\n", r["body"], "\n---\n"]
    md.append("## Dropped\n")
    md += [f"- {r['brand']} ({r['domain']}): {r['status'].removeprefix('drop: ')}" for r in dropped]
    (out / "drafts.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    mark = {"PASS": "✓", "FAIL": "✗", "UNKNOWN": "?"}
    esc = lambda v: html.escape(str(v if v is not None else ""))
    order = sorted(rows, key=lambda r: (r["status"] != "ok", r["score"] if isinstance(r.get("score"), int) else 999))
    trs = "".join(
        f"<tr><td>{esc(r['brand'])}<br><small>{esc(r['domain'])}</small></td><td>{esc(r.get('platform'))}</td>"
        f"<td>{esc(r.get('score'))}</td>"
        + "".join(f"<td class='{r.get(c, '')}' title='{esc(r.get(c + '_detail'))}'>{mark.get(r.get(c), '')}</td>" for c in CHECKS)
        + f"<td>{esc(r.get('hook') if r['status'] == 'ok' else r['status'])}</td><td>{esc(r.get('email'))}</td></tr>"
        for r in order)
    emails = "".join(f"<h3>{i}. {esc(r['brand'])}</h3><p><small>To: {esc(r.get('email') or 'no public email found')}</small><br>"
                     f"<b>Subject:</b> {esc(r['subject'])}</p><pre>{esc(r['body'])}</pre>" for i, r in enumerate(drafted, 1))
    (out / "report.html").write_text(f"""<!doctype html><meta charset="utf-8"><title>What an AI shopping agent sees</title>
<style>body{{font:14px system-ui,sans-serif;margin:2rem;color:#222}}table{{border-collapse:collapse}}
td,th{{padding:6px 10px;border-bottom:1px solid #ddd;text-align:left;vertical-align:top}}small{{color:#666}}
.PASS{{color:#137333}}.FAIL{{color:#c5221f;font-weight:700}}.UNKNOWN{{color:#999}}
pre{{white-space:pre-wrap;font:inherit;max-width:42rem;background:#f5f5f5;padding:1rem;border-radius:6px}}</style>
<h1>What an AI shopping agent sees</h1>
<p>{len(rows)} stores scanned on {datetime.date.today()}. Hover a mark for the evidence. Nothing was sent.</p>
<table><tr><th>Store</th><th>Platform</th><th>Score</th>{''.join(f'<th>{c}</th>' for c in CHECKS)}<th>Email leads with</th><th>Contact</th></tr>
{trs}</table>
<h2>The {len(drafted)} drafts</h2>
{emails}
""", encoding="utf-8")

    print(f"\n{len(rows)} stores scanned: {len(drafted)} drafts, {len(dropped)} dropped. See {out}/drafts.md and {out}/report.html")
    for c in CHECKS:
        vals = [r.get(c) for r in rows]
        print(f"  {c:<8} fail {vals.count('FAIL'):>2}  pass {vals.count('PASS'):>2}  unknown {vals.count('UNKNOWN'):>2}")


if __name__ == "__main__":
    with open(sys.argv[1] if len(sys.argv) > 1 else "leads.csv", newline="", encoding="utf-8") as f:
        leads = list(csv.DictReader(f))
    sys.stdout.reconfigure(errors="replace")  # a store name the console can't print must not crash the run
    print(f"Scanning {len(leads)} stores the way an AI shopping agent reads them...\n", flush=True)
    with cf.ThreadPoolExecutor(6) as pool:
        rows = list(pool.map(safe_scan, leads))
    write_outputs(rows, Path("out"))
