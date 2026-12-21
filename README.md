# Purchase Desk: purchasing server on top of Sage 50

A purchasing dashboard for a food import and wholesale business. It reads stock, sales and supplier data from a
nightly copy of **Sage 50 Accounts**, works out what needs ordering and when, and takes the buyer from
"this product will run out" to a finished purchase order and supplier email.

I built and run it for a real wholesaler in Ireland, where it is used every day by the purchasing team.
This repository is a cleaned copy for my portfolio: the company's details, suppliers, products and figures have
been replaced with made-up examples, and it runs on generated sample data.

![Purchase Desk with demo data](docs/screenshot.png)

## The problem

An importer buys from overseas suppliers with lead times of several weeks. Order too late and a line runs out
while the next shipment is still at sea; order too much and stock sits in the cold store. Sage 50 holds stock,
sales and supplier records, but it has no view of "how long will this last, compared with how long it takes to
arrive", and no place to build, approve and track a purchase order as a team.

## What it does

- **Reorder radar.** For every product it works out weekly demand from goods-out movements (last 8 weeks, with
  the most recent 4 weighted 60/40), how many weeks the free stock plus stock on order will last, and compares that
  with the product's lead time plus a safety margin. Products are flagged *Order now* or *Order soon* as early as
  the order has to be placed, with a suggested quantity rounded up to whole cases and a small timeline bar showing
  stock cover against lead time.
- **Orders by supplier.** Everything that needs ordering from one supplier is grouped into a draft purchase order.
  Lines can be unticked, quantities changed and extra products added, then the order goes for approval.
- **Approval to PO.** Approving gives the order a PO number, adds it to the purchase-order list with the payment
  date from the supplier's terms, and drafts the supplier email. A printable PO sheet can be saved as PDF.
- **Purchase orders.** Amounts in the supplier's currency, payment due dates, overdue flags, and whether the PO
  has been entered in Sage yet.
- **Over-stock and low-stock lists**, stock held at outside cold stores with a "request transfer" email, and a
  missing-items log (short deliveries, damages, lost sales) with a supplier claim email.
- **Products & lead times.** Lead time, maximum cover and case size per product are set here and the radar
  recalculates straight away. Sage CSV exports can also be dropped in by hand.
- Works on a phone: below 760 px every table turns into a stack of cards. Light and dark themes.

## How it works

```
Sage 50 ──(nightly read-only copy, done by the company's main dashboard)──► sage_mirror.sqlite + 3 JSON files
                                                                                  │
                                                          serve.py builds 3 CSV feeds (cached, read-only)
                                                                                  │
                                       web/index.html imports the feeds, does the reorder maths in the browser,
                                       and saves the team's shared working state back through /api/state
```

- **`serve.py`** is a single-file Python server using only the standard library (`http.server`, `sqlite3`,
  `csv`). It never connects to Sage. It opens the nightly SQLite copy read-only and closes it after every request:
  on Windows an open handle stopped the nightly job from swapping the file in, so no connection is kept. While the
  nightly copy is being replaced it keeps serving the last good CSV.
- It finds each product's **last cost** from the newest Goods In movement, and when a product record has no
  supplier it finds the **last supplier** by joining Goods In stock movements to purchase invoices on Sage's
  purchase-order reference.
- **Shared state** (orders, POs, settings) is one JSON file, written atomically (temp file, fsync, rename) with
  one backup per day and the last 90 kept.
- **`web/index.html`** is one HTML file with no framework or build step: plain JavaScript, CSS custom properties,
  container queries for the responsive tables, and an inline SVG timeline. Opened without the server it runs on
  built-in sample data saved in the browser.

## Run it

Needs Python 3.9 or newer. No packages to install.

```
python serve.py
```

Then open http://localhost:8100/. With no Sage folder configured it starts in demo mode and generates a made-up
Sage copy in `sample_data/` (see `tools/make_sample_data.py`), dated relative to today.

You can also just open `web/index.html` in a browser to try the page on its built-in sample data.

Settings are environment variables: `PURCHASE_DESK_PORT` (8100), `PURCHASE_DESK_HOST` (127.0.0.1),
`PURCHASE_DESK_SAGE_DATA` (folder with the nightly Sage copy; unset means demo mode) and `PURCHASE_DESK_DATA`
(where `state.json`, backups and the log go; default `./data`).

## Tests

```
python -m unittest discover -s tests
```

The tests build a fresh sample Sage copy and check the CSV feeds (last cost, last-purchase supplier, allocated
stock, the 12-week window), serving the cached copy while the nightly update runs, the state file, and the HTTP
routes.

## Not built yet

These parts of the page show the planned workflow, but are not connected in this version:

- **Supplier email.** Emails are drafted in a pop-up for the buyer to copy into their mail program; nothing is
  sent, and the "Supplier emails for approval" list uses example messages.
- **Writing to Sage.** Approving a PO or a supplier email only updates the dashboard's own state; the PO is entered
  in Sage by hand and marked as entered here.

## Files

| Path | What it is |
| --- | --- |
| `serve.py` | the server |
| `web/index.html` | the whole front end |
| `tools/make_sample_data.py` | builds the made-up Sage copy for demo mode |
| `tests/test_serve.py` | tests |
| `docs/screenshot.png` | the screenshot above |
