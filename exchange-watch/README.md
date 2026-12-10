# Exchange watch

Checks shopmyexchange.com (AAFES) and mynavyexchange.com (NEX) for RTX 5090
graphics cards every 15 minutes, at every store, and alerts your phone when one
can be bought. On a hit it also tries to put the card in your cart.

It runs on your own computer and drives a normal Chrome window that you sign in
to yourself. Your passwords are never stored or typed by the script.

## Setup (once)

1. Install [Python 3.9+](https://www.python.org/downloads/) and Google Chrome.
2. In this folder:

   ```
   pip install -r requirements.txt
   ```

   (Only if you do not have Chrome: `playwright install chromium` and set
   `"browser_channel": ""` in the config.)
3. Copy `config.example.json` to `config.json` and set up alerts:
   - **Phone push (ntfy, free):** install the ntfy app, subscribe to a topic
     with a long random name, and put that name in `notify.ntfy.topic`. Anyone
     who knows the topic name can read the alerts, so make it hard to guess.
   - **SMS:** fill in `notify.twilio_sms` with a Twilio account and set
     `"enabled": true`. (Carrier email-to-text gateways have mostly been shut
     down, so Twilio is the dependable route. If yours still works, use the
     `email` block with the gateway address in `to_addrs`.)
4. Sign in to both sites:

   ```
   python exchange_watch.py --login
   ```

5. Check alerts reach you: `python exchange_watch.py --test-notify`

## Running

```
python exchange_watch.py
```

Leave the window open. It checks, waits 15 minutes, and repeats. Other modes:

- `--once` runs a single check and exits, for Task Scheduler or cron
  (`*/15 * * * * cd /path/to/exchange-watch && python exchange_watch.py --once`).
  The computer must be awake and you must be logged in to the desktop.
- `--dry-run` checks and prints without sending alerts or touching the cart.

## What it checks

| | AAFES | NEX |
|---|---|---|
| Finds cards by | site search for each `search_terms` entry | same |
| Ship to home | yes | yes |
| Every store | one request returns all stores (needs sign-in) | selects each of the ~270 stores in turn and reads the product's availability |
| Time per run | seconds | about 6-7 minutes per matching product |

A product counts only if its name matches `include_regex` and not
`exclude_regex`, so laptops and prebuilt PCs with a 5090 inside are ignored.

## Things to know

- **Sold-out cards can be hidden from search.** A card that has a page but is
  not listed is only seen once the site lists it again. To watch a specific
  page regardless, add it to `aafes_extra_product_ids` (the number at the end
  of the AAFES product URL) or `nex_extra_product_urls`.
- **NEX "My Store" changes during a scan.** Set `nex_home_store_id` to your
  usual store's id (the number in the store locator link, e.g. `751`) and it is
  switched back after each run.
- **`"nex_store_scope": "pickup"`** limits the NEX scan to the ~37 stores that
  offer in-store pickup, the only ones the site can show pickup stock for. That
  takes about a minute instead of six.
- **Sign-ins expire.** You get an alert when a site signs you out; run
  `--login` again. Online stock keeps being checked in the meantime.
- **Add to cart is best effort.** It presses the page's own Add to Cart button
  and tells you in the alert whether that worked. Checkout is always yours.
- Alerts repeat every `realert_minutes` while the item stays in stock.
- `debug/` keeps the latest raw answers from each site for troubleshooting.
