# agent-readiness-outbound

Cold email for a product that sells to online stores, written as code. It picks stores, reads each one the way an AI shopping agent does, drops the stores with nothing to fix, and drafts a short email that opens with the gap it found on that store.

It was built with Claude Code as an application for the GTM Engineer Intern role at General Machines, as the outbound I would want for StoreScore's launch. It is unofficial and **sends nothing**.

## Run it

```
pip install -r requirements.txt
python test_scan.py          # rule checks, no network
python scan.py leads.csv     # about a minute for 27 stores
```

It writes three files to `out/`:

- `results.csv`: every fact found for every store, with the evidence
- `drafts.md`: one email per store worth writing to, plus the dropped stores and the reason for each
- `report.html`: one table of all the checks, then the drafts. Hover over a mark to see the evidence.

## Who is on the list, and why

The list is Indian independent book, stationery and pen stores that sell from their own website.

- **Category.** In CartTrace-100k, books and stationery was the hardest category for shopping agents: 63.9% of journeys succeeded, the lowest of any category. Discovery tasks in it succeeded only 9.6% of the time.
- **Independent.** The person who reads the email can change the store the same week.
- **Own site.** They control their robots.txt, structured data, search and product pages, so they can act on what the email says.
- **Left out on purpose:** Crossword, Archies, Chumbak, Classmate, Camlin and Navneet. These are big companies with slow buying, and their sites are run by agencies.

Some stores are dropped by the scan itself: no product page could be confirmed, nothing to fix, or dropped by hand with the reason in the `skip` column of `leads.csv`.

## The checks

The checks run in this order. The first one a store fails becomes the opening of its email.

| Check | The rule | Why it matters |
|---|---|---|
| access | Load the home page twice: once with a user agent that says it is an AI agent, once with a browser's. A 401, 403, 429 or 503 response, or a Cloudflare challenge page, fails. | An agent that can't load the page can't buy anything. |
| robots | Use `urllib.robotparser` on robots.txt to test a product URL for ChatGPT-User, OAI-SearchBot, Claude-User, Claude-SearchBot, Perplexity-User and PerplexityBot. Training crawlers such as GPTBot, ClaudeBot and CCBot are noted but don't fail. | Blocking training crawlers is a fair choice. Blocking the agents that shop for people loses sales. |
| product | JSON-LD `Product` or `ProductGroup` offers include a price and an availability, with microdata and meta tags as a fallback. A page that is blank without JavaScript fails. | In CartTrace, 37.5% of journeys failed at reading product facts, and under 1% failed at payment. |
| search | A plain read of the store's search results page shows product links with prices next to them. | Most wrong refusals in CartTrace (4,419 of 7,655) came before the agent opened a single product page. |
| delivery | The text of the product page says when an order ships or arrives. A delivery date behind a pincode box fails. | Delivery is one of the deciding facts a shopper asks about. |
| returns | A page linked from the home page actually explains returns or refunds. | An agent looks for this before it spends someone's money. |

## Why no model

Every claim in an email has to be true, and the store owner can check it in ten seconds. Rules give exact facts, run for free, and can be tested (`test_scan.py`). A model would earn its place in two jobs: sorting thousands of stores into categories, and rewriting an opener in the store's own tone. Even then, the facts would still come from these rules.

## How I checked it

Every failing check was opened against the live page before it was trusted. That caught false failures, and each one became a fixed rule and a new test:

- Krishna Inks shows prices in USD, which the first price rule missed.
- Ekatra writes "will reach you within 5-6 working days", which the first delivery rule missed.
- Karadi Tales keeps its products under `/catalogue/`, which the first search rule missed.

The rules still lean toward passing a store when unsure. A wrong pass only costs one email. A wrong fail would put a false claim in front of a store owner.

## Limits

- These are heuristics, so read every draft before it goes out.
- The access check uses an honest, custom agent user agent. Real agents that the firewall verifies by IP address may get through.
- Cart, checkout, guest checkout and bot checks at payment are not tested.
- Each store gets about ten requests. This is a spot check, not a crawler.
- Results from 2026-12-05 for 27 stores: 9 drafts. Every readable store let agents in. Half of the readable stores (9 of 18) don't say when an order arrives on the product page that was checked.
