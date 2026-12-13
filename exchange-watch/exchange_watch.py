#!/usr/bin/env python3
"""
exchange_watch.py - watch shopmyexchange.com (AAFES) and mynavyexchange.com (NEX)
for RTX 5090 graphics cards, at every store, and alert you when one is in stock.

It drives a normal Chrome window that YOU sign in to once (`--login`). The
sign-in is kept in a local browser profile folder next to this script, so your
password is never stored or typed by the script.

    python exchange_watch.py --login        # one time: sign in to both sites
    python exchange_watch.py --test-notify  # check that alerts reach your phone
    python exchange_watch.py --once         # run one check and exit
    python exchange_watch.py                # check every 15 minutes until stopped

See README.md for setup.
"""

import argparse
import base64
import json
import os
import random
import re
import smtplib
import sys
import time
import traceback
import urllib.parse
import urllib.request
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
STATE_PATH = HERE / "state.json"
PROFILE_DIR = HERE / "browser-profile"
DEBUG_DIR = HERE / "debug"
LOCK_PATH = HERE / "run.lock"
LOG_PATH = HERE / "watch.log"
SCAN_LOG_PATH = HERE / "store-scan.log"

AAFES_WWW = "https://www.shopmyexchange.com"
AAFES_API = "https://service.shopmyexchange.com/frontastic"
NEX_WWW = "https://www.mynavyexchange.com"

DEFAULT_CONFIG = {
    "sites": ["aafes", "nex"],
    "search_terms": ["rtx 5090"],
    # A product must match include_regex and must not match exclude_regex
    # (both are tested against the product name, case-insensitive).
    "include_regex": r"\b5090\b",
    "exclude_regex": r"laptop|notebook|desktop|tower|workstation|gaming pc|all-in-one|water ?block|backplate|cable|bracket",
    # AAFES tells us the category; skip complete computers.
    "exclude_categories_regex": r"Desktops|Laptops",
    # AAFES prices are known without signing in; skip cheap accessories. 0 = off.
    "min_price": 1000,
    # Pages to watch even when search does not list them (sold-out items are
    # often hidden from search). AAFES: the number at the end of the product URL.
    "aafes_extra_product_ids": [],
    "nex_extra_product_urls": [],
    # NEX store scan: "all" = every store, "pickup" = only stores that offer
    # in-store pickup (the only ones the site can ever show pickup stock for).
    "nex_store_scope": "all",
    # The NEX scan switches "My Store" on your account store by store. Put your
    # usual store id here and it is switched back after every run.
    "nex_home_store_id": "",
    "add_to_cart": True,
    "interval_minutes": 15,
    # While something stays in stock, repeat the alert this often.
    "realert_minutes": 60,
    # How often to remind you that a site has signed you out.
    "login_reminder_minutes": 180,
    # Pause between requests to the same site, in seconds.
    "request_delay_seconds": 0.6,
    "headless": False,
    # "chrome" = your installed Google Chrome, "msedge" = Edge,
    # "" = the Chromium that `playwright install chromium` downloads.
    "browser_channel": "chrome",
    "notify": {
        "ntfy": {"enabled": False, "server": "https://ntfy.sh", "topic": ""},
        "pushover": {"enabled": False, "app_token": "", "user_key": ""},
        "twilio_sms": {"enabled": False, "account_sid": "", "auth_token": "", "from_number": "", "to_number": ""},
        "email": {"enabled": False, "smtp_host": "smtp.gmail.com", "smtp_port": 587,
                  "username": "", "password": "", "from_addr": "", "to_addrs": []},
    },
}


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def log(msg):
    line = "[%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        print(line.encode("ascii", "replace").decode(), flush=True)
    except (OSError, AttributeError):
        pass  # no console (started with pyw.exe)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def scan_log(line, reset=False):
    """store-scan.log lists every store looked at in the latest check."""
    try:
        with open(SCAN_LOG_PATH, "w" if reset else "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def deep_merge(base, extra):
    out = dict(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config():
    if not CONFIG_PATH.exists():
        log("No config.json found - copy config.example.json to config.json and fill in your alert settings.")
        return dict(DEFAULT_CONFIG)
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return deep_merge(DEFAULT_CONFIG, json.load(f))


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(state):
    tmp = STATE_PATH.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=1)
    os.replace(tmp, STATE_PATH)


def save_debug(name, data):
    """Keep the latest raw answer from each site so problems can be diagnosed."""
    try:
        DEBUG_DIR.mkdir(exist_ok=True)
        path = DEBUG_DIR / name
        with open(path, "w", encoding="utf-8") as f:
            if isinstance(data, str):
                f.write(data)
            else:
                json.dump(data, f, indent=1)
    except OSError:
        pass


def to_int(value, default=0):
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def truthy(value):
    return value is True or str(value).strip().lower() == "true"


class Matcher:
    def __init__(self, cfg):
        self.include = re.compile(cfg["include_regex"], re.I)
        self.exclude = re.compile(cfg["exclude_regex"], re.I) if cfg.get("exclude_regex") else None
        self.exclude_cat = re.compile(cfg["exclude_categories_regex"], re.I) if cfg.get("exclude_categories_regex") else None
        self.min_price = cfg.get("min_price") or 0

    def wants(self, name, categories=(), price=None):
        if not self.include.search(name or ""):
            return False
        if self.exclude and self.exclude.search(name):
            return False
        if self.exclude_cat and any(self.exclude_cat.search(c or "") for c in categories):
            return False
        if self.min_price and price is not None and price < self.min_price:
            return False
        return True


class Hit:
    """One place where one product can be bought right now."""

    def __init__(self, site, product_id, name, url, where, detail="", sku="", store_id=""):
        self.site, self.product_id, self.name, self.url = site, str(product_id), name, url
        self.where, self.detail, self.sku, self.store_id = where, detail, str(sku or ""), str(store_id or "")
        self.cart_note = ""

    @property
    def key(self):
        return "%s|%s|%s" % (self.site, self.product_id, self.where)

    def line(self):
        text = "%s: %s - %s" % (self.site.upper(), self.name[:70], self.where)
        if self.detail:
            text += " (%s)" % self.detail
        if self.cart_note:
            text += " [%s]" % self.cart_note
        return text


# --------------------------------------------------------------------------
# notifications
# --------------------------------------------------------------------------

def _http_post(url, data, headers=None, timeout=20):
    req = urllib.request.Request(url, data=data, headers=headers or {}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status


def notify(cfg, title, body, url="", urgent=True):
    """Send to every enabled channel. Returns the number that succeeded."""
    n = cfg.get("notify", {})
    sent = 0

    c = n.get("ntfy", {})
    if c.get("enabled") and c.get("topic"):
        try:
            headers = {"Title": title.encode("ascii", "replace").decode(),
                       "Priority": "urgent" if urgent else "default",
                       "Tags": "rotating_light" if urgent else "information_source"}
            if url:
                headers["Click"] = url
            _http_post("%s/%s" % (c.get("server", "https://ntfy.sh").rstrip("/"), urllib.parse.quote(c["topic"])),
                       body.encode("utf-8"), headers)
            sent += 1
        except Exception as e:  # noqa: BLE001 - one channel failing must not stop the others
            log("ntfy alert failed: %s" % e)

    c = n.get("pushover", {})
    if c.get("enabled") and c.get("app_token") and c.get("user_key"):
        try:
            fields = {"token": c["app_token"], "user": c["user_key"], "title": title,
                      "message": body[:1000], "priority": "1" if urgent else "0"}
            if url:
                fields["url"] = url
            _http_post("https://api.pushover.net/1/messages.json", urllib.parse.urlencode(fields).encode())
            sent += 1
        except Exception as e:  # noqa: BLE001
            log("Pushover alert failed: %s" % e)

    c = n.get("twilio_sms", {})
    if c.get("enabled") and c.get("account_sid") and c.get("auth_token"):
        try:
            text = ("%s\n%s\n%s" % (title, body, url)).strip()[:600]
            fields = urllib.parse.urlencode({"From": c["from_number"], "To": c["to_number"], "Body": text}).encode()
            auth = base64.b64encode(("%s:%s" % (c["account_sid"], c["auth_token"])).encode()).decode()
            _http_post("https://api.twilio.com/2010-04-01/Accounts/%s/Messages.json" % c["account_sid"], fields,
                       {"Authorization": "Basic " + auth, "Content-Type": "application/x-www-form-urlencoded"})
            sent += 1
        except Exception as e:  # noqa: BLE001
            log("Twilio SMS failed: %s" % e)

    c = n.get("email", {})
    if c.get("enabled") and c.get("to_addrs"):
        try:
            msg = EmailMessage()
            msg["Subject"] = title
            msg["From"] = c.get("from_addr") or c.get("username")
            msg["To"] = ", ".join(c["to_addrs"])
            msg.set_content(("%s\n\n%s" % (body, url)).strip())
            with smtplib.SMTP(c["smtp_host"], int(c.get("smtp_port", 587)), timeout=30) as s:
                s.starttls()
                if c.get("username"):
                    s.login(c["username"], c["password"])
                s.send_message(msg)
            sent += 1
        except Exception as e:  # noqa: BLE001
            log("Email alert failed: %s" % e)

    if sent == 0:
        log("NO ALERT CHANNEL DELIVERED: %s | %s" % (title, body.replace("\n", " / ")))
    return sent


def notify_throttled(cfg, state, key, minutes, title, body, url="", urgent=False):
    last = state.setdefault("notices", {}).get(key, 0)
    if time.time() - last >= minutes * 60:
        notify(cfg, title, body, url, urgent)
        state["notices"][key] = time.time()


# --------------------------------------------------------------------------
# AAFES - shopmyexchange.com
# --------------------------------------------------------------------------

AAFES_FETCH_JS = """
async ([base, path, method, body]) => {
  const m = document.cookie.match(/(?:^|; )fs-session=([^;]+)/);
  const headers = {'Accept': 'application/json', 'Frontastic-Locale': 'en_US'};
  if (method !== 'GET') headers['Content-Type'] = 'application/json';
  if (m) headers['Frontastic-Session'] = decodeURIComponent(m[1]);
  const init = {method, credentials: 'include', headers};
  if (method !== 'GET') init.body = JSON.stringify(body || {});
  try {
    const r = await fetch(base + path, init);
    const text = await r.text();
    let data = null;
    try { data = JSON.parse(text); } catch (e) {}
    return {status: r.status, data, text: data === null ? text.slice(0, 300) : ''};
  } catch (e) {
    return {status: 0, data: null, text: String(e)};
  }
}
"""


class Aafes:
    name = "aafes"

    def __init__(self, page, cfg, matcher):
        self.page, self.cfg, self.matcher = page, cfg, matcher
        self.logged_in = False

    def api(self, path, body=None, method="POST"):
        time.sleep(self.cfg["request_delay_seconds"] * random.uniform(0.7, 1.3))
        return self.page.evaluate(AAFES_FETCH_JS, [AAFES_API, path, method, body])

    def open(self):
        if not self.page.url.startswith(AAFES_WWW):
            self.page.goto(AAFES_WWW + "/", wait_until="domcontentloaded", timeout=60000)
            self.page.wait_for_timeout(2500)
        r = self.api("/action/account/getAccount", method="GET")
        data = r.get("data") or {}
        self.logged_in = r["status"] == 200 and (truthy(data.get("loggedIn")) or bool(data.get("accountId") or data.get("account")))
        return self.logged_in

    def candidates(self):
        found = {}
        for term in self.cfg["search_terms"]:
            r = self.api("/action/product/search?query=" + urllib.parse.quote(term))
            data = r.get("data")
            if r["status"] != 200 or not isinstance(data, dict):
                raise RuntimeError("AAFES search failed (HTTP %s) %s" % (r["status"], r.get("text", "")))
            save_debug("aafes-search.json", data)
            for rec in data.get("records") or []:
                variants = rec.get("variants") or [{}]
                price = variants[0].get("activePrice")
                name = rec.get("displayName") or ""
                if not self.matcher.wants(name, rec.get("parentCategories") or [], price):
                    continue
                pid = str(rec.get("productId") or rec.get("repositoryId"))
                found[pid] = {"id": pid, "name": name, "price": price,
                              "url": AAFES_WWW + (rec.get("relativeUrl") or "/p/" + pid),
                              "sku": str(variants[0].get("skuId") or pid),
                              "listed_in_stock": truthy(rec.get("stockStatus"))}
        for pid in self.cfg.get("aafes_extra_product_ids") or []:
            pid = str(pid)
            found.setdefault(pid, {"id": pid, "name": "AAFES product %s" % pid, "price": None,
                                   "url": "%s/p/%s" % (AAFES_WWW, pid), "sku": pid, "listed_in_stock": False})
        return list(found.values())

    @staticmethod
    def _store_rows(data):
        """The store list's exact wrapper is not documented; find the rows wherever they are."""
        rows = []

        def walk(node):
            if isinstance(node, list):
                if node and all(isinstance(x, dict) for x in node) and any(
                        "isOnStock" in x or "isOnStockShipToStore" in x for x in node):
                    rows.extend(node)
                else:
                    for x in node:
                        walk(x)
            elif isinstance(node, dict):
                for x in node.values():
                    walk(x)

        walk(data)
        return rows

    def check(self, prod):
        hits = []
        # 1. Ship to address (works without signing in).
        r = self.api("/action/mao/getShipToAddressInventoriesAvailability", {"productId": prod["id"]})
        rows = r.get("data") if isinstance(r.get("data"), list) else []
        online = False
        for row in rows:
            qty = to_int(row.get("onHandQuantity") or row.get("totalQuantity"))
            if truthy(row.get("isOnStock")) and qty > 0:
                online = True
                hits.append(Hit("aafes", prod["id"], prod["name"], prod["url"], "Ship to address",
                                "%d available" % qty, sku=prod["sku"]))
        if prod["listed_in_stock"] and not online:
            hits.append(Hit("aafes", prod["id"], prod["name"], prod["url"], "Listed in stock on site", sku=prod["sku"]))

        # 2. Every store, in one request (needs you to be signed in).
        stores_checked = 0
        if self.logged_in:
            r = self.api("/action/channel/getAllChannels", {"productId": prod["id"]})
            if r["status"] == 401:
                self.logged_in = False
            elif r["status"] == 200:
                save_debug("aafes-stores-%s.json" % prod["id"], r.get("data"))
                stores = self._store_rows(r.get("data"))
                stores_checked = len(stores)
                if not stores:
                    log("  AAFES returned no store rows for %s - see debug/aafes-stores-%s.json" % (prod["id"], prod["id"]))
                for s in stores:
                    qty = to_int(s.get("quantity"))
                    sname = s.get("name") or s.get("storeName") or s.get("key") or "store"
                    if isinstance(sname, dict):
                        sname = next(iter(sname.values()), "store")
                    skey = s.get("key") or s.get("channelId") or s.get("id") or ""
                    scan_log("AAFES | %s | %s | in stock: %s | qty: %d" % (prod["id"], sname, truthy(s.get("isOnStock")), qty))
                    if truthy(s.get("isOnStock")) and qty > 0:
                        hits.append(Hit("aafes", prod["id"], prod["name"], prod["url"], "Pickup at %s" % sname,
                                        "%d available" % qty, sku=prod["sku"], store_id=skey))
                    elif truthy(s.get("isOnStockShipToStore")):
                        hits.append(Hit("aafes", prod["id"], prod["name"], prod["url"], "Ship to store %s" % sname,
                                        sku=prod["sku"], store_id=skey))
            else:
                log("  AAFES store list failed for %s (HTTP %s)" % (prod["id"], r["status"]))
        return hits, stores_checked

    def add_to_cart(self, hit):
        """Best effort: click the product page's own Add to Cart button."""
        try:
            self.page.goto(hit.url, wait_until="domcontentloaded", timeout=60000)
            button = self.page.get_by_role("button", name=re.compile(r"add to cart", re.I)).first
            button.wait_for(state="visible", timeout=15000)
            button.click()
            self.page.wait_for_timeout(4000)
            cart = self.api("/action/cart/getCart", method="GET").get("data") or {}
            in_cart = hit.sku and hit.sku in json.dumps(cart.get("lineItems") or [])
            hit.cart_note = "added to cart" if in_cart else "clicked Add to Cart - please confirm in your cart"
        except Exception as e:  # noqa: BLE001
            hit.cart_note = "could not add to cart automatically"
            log("  AAFES add to cart failed: %s" % str(e).splitlines()[0])


# --------------------------------------------------------------------------
# NEX - mynavyexchange.com
# --------------------------------------------------------------------------

NEX_STORES_JS = """
async () => {
  const doc = new DOMParser().parseFromString(await (await fetch('/storelocator/storesearch.jsp')).text(), 'text/html');
  const vals = sel => [...doc.querySelectorAll(sel + ' option')].map(o => o.value).filter(Boolean);
  const queries = [...vals('#selectedState').map(s => 'state=' + s), ...vals('#selectedCountry').map(c => 'rCountry=' + c)];
  const stores = {};
  for (const q of queries) {
    try {
      const r = await fetch('/storelocator/storeresults2.jsp?searchMap=true&' + q, {headers: {Accept: 'application/json'}});
      for (const s of (JSON.parse(await r.text()).stores || []))
        stores[s.id] = {id: s.id, name: (s.name || '').trim(), city: s.city, state: s.state, pickup: s.isBopisEligible === 'true'};
    } catch (e) {}
    await new Promise(res => setTimeout(res, 250));
  }
  return Object.values(stores);
}
"""

# Reads the availability block the product page carries for the currently selected store.
NEX_PDP_JS = """
async (url) => {
  try {
    const r = await fetch(url, {credentials: 'include'});
    const html = await r.text();
    const m = html.match(/var pickupOptions = (\\{.*?\\});/);
    const a = html.match(/var anonymous = (true|false)/);
    const t = html.match(/<title>([^<]*)<\\/title>/i);
    return {status: r.status, options: m ? m[1] : null, anonymous: a ? a[1] === 'true' : null, title: t ? t[1] : ''};
  } catch (e) { return {status: 0, options: null, anonymous: null, title: '', err: String(e)}; }
}
"""

# Uses the site's own "Select a Store" form to change the selected store.
NEX_SET_STORE_JS = """
async ([storeId, productId, skuId]) => {
  try {
    if (!window.__ewStoreForm) {
      const r = await fetch('/storelocator/select_store_search.jsp?page=product&profileupdate=false&productId=' + productId + '&skuId=' + skuId, {credentials: 'include'});
      window.__ewStoreForm = await r.text();
    }
    const doc = new DOMParser().parseFromString(window.__ewStoreForm, 'text/html');
    const form = doc.querySelector('#makeMyStoreModalForm');
    if (!form) return {ok: false, why: 'store form not found'};
    form.querySelector('#modalStoreId').value = storeId;
    const body = new URLSearchParams(new FormData(form)).toString();
    const p = await fetch('/storelocator/select_store_results2.jsp', {
      method: 'POST', credentials: 'include',
      headers: {'Content-Type': 'application/x-www-form-urlencoded; charset=UTF-8', 'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json, text/javascript, */*; q=0.01'},
      body});
    return {ok: p.ok, status: p.status, text: (await p.text()).trim().slice(0, 200)};
  } catch (e) { return {ok: false, why: String(e)}; }
}
"""


class Nex:
    name = "nex"

    def __init__(self, page, cfg, matcher, state):
        self.page, self.cfg, self.matcher, self.state = page, cfg, matcher, state
        self.logged_in = False

    def pause(self):
        time.sleep(self.cfg["request_delay_seconds"] * random.uniform(0.7, 1.3))

    def open(self):
        if not self.page.url.startswith(NEX_WWW):
            self.page.goto(NEX_WWW + "/", wait_until="domcontentloaded", timeout=60000)
            self.page.wait_for_timeout(2500)
        title = self.page.title()
        if "denied" in title.lower():
            raise RuntimeError("NEX refused the page (%s)" % title)
        # The header shows the sign-in form only when signed out.
        self.logged_in = self.page.locator("#_nexcom_sign-in-form").count() == 0
        return self.logged_in

    def candidates(self):
        found = {}
        for term in self.cfg["search_terms"]:
            url = "%s/s?Ntt=%s&Dy=1&Nty=1&Ntk=All" % (NEX_WWW, urllib.parse.quote_plus(term))
            self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
            self.page.wait_for_timeout(2500)
            if "denied" in self.page.title().lower():
                raise RuntimeError("NEX refused the search page")
            links = self.page.eval_on_selector_all(
                ".product-card_name a",
                "els => els.map(a => ({href: a.getAttribute('href'), name: a.innerText.trim()}))")
            for link in links:
                m = re.search(r"/(\d+)(?:[?#].*)?$", link.get("href") or "")
                if not m or not self.matcher.wants(link["name"]):
                    continue
                found[m.group(1)] = {"id": m.group(1), "name": link["name"],
                                     "url": urllib.parse.urljoin(NEX_WWW, link["href"])}
        for url in self.cfg.get("nex_extra_product_urls") or []:
            m = re.search(r"/(\d+)(?:[?#].*)?$", url)
            if m:
                found.setdefault(m.group(1), {"id": m.group(1), "name": "NEX product %s" % m.group(1), "url": url})
        return list(found.values())

    def stores(self):
        cache = self.state.get("nex_stores") or {}
        if cache.get("list") and time.time() - cache.get("at", 0) < 86400:
            stores = cache["list"]
        else:
            stores = self.page.evaluate(NEX_STORES_JS)
            if stores:
                self.state["nex_stores"] = {"at": time.time(), "list": stores}
        if self.cfg.get("nex_store_scope") == "pickup":
            stores = [s for s in stores if s.get("pickup")]
        return sorted(stores, key=lambda s: (not s.get("pickup"), s.get("name", "")))

    def read(self, prod):
        self.pause()
        r = self.page.evaluate(NEX_PDP_JS, prod["url"])
        if r.get("anonymous") is not None:
            self.logged_in = not r["anonymous"]
        if r.get("title") and prod["name"].startswith("NEX product"):
            prod["name"] = r["title"].split("|")[0].strip()
        if not r.get("options"):
            return None
        try:
            return json.loads(r["options"])
        except ValueError:
            return None

    def _hits_from(self, prod, options, store=None, online_only=False):
        hits = []
        for sku in options.get("skus") or []:
            sku_id = sku.get("skuId", "")
            sth = sku.get("shipToHome") or {}
            if store is None or online_only:
                qty = to_int(sth.get("stockAmount"))
                if truthy(sth.get("display")) and qty > 0:
                    hits.append(Hit("nex", prod["id"], prod["name"], prod["url"], "Ship to home", "%d available" % qty, sku=sku_id))
                elif truthy(sku.get("backOrder")):
                    hits.append(Hit("nex", prod["id"], prod["name"], prod["url"], "Ship to home", "backorder open", sku=sku_id))
                elif truthy(sku.get("preOrder")):
                    hits.append(Hit("nex", prod["id"], prod["name"], prod["url"], "Ship to home", "pre-order open", sku=sku_id))
            if store is None:
                continue
            pick = sku.get("storePickup") or {}
            qty = to_int(pick.get("stockAmount"))
            if truthy(pick.get("display")) and qty > 0:
                hits.append(Hit("nex", prod["id"], prod["name"], prod["url"], "Pickup at %s" % store["name"],
                                "%d available" % qty, sku=sku_id, store_id=store["id"]))
            if truthy((sku.get("shipToStore") or {}).get("display")):
                hits.append(Hit("nex", prod["id"], prod["name"], prod["url"], "Ship to store %s" % store["name"],
                                sku=sku_id, store_id=store["id"]))
            if truthy(pick.get("otherStoresPickupAvailable")):
                for other in pick.get("otherStoresPickup") or []:
                    oname = other.get("storeName") or other.get("name") or other.get("storeId") or "nearby store"
                    hits.append(Hit("nex", prod["id"], prod["name"], prod["url"], "Pickup at %s" % oname,
                                    "%d available" % to_int(other.get("stockAmount")), sku=sku_id,
                                    store_id=other.get("storeId", "")))
        return hits

    def set_store(self, store_id, prod, sku_id):
        self.pause()
        return self.page.evaluate(NEX_SET_STORE_JS, [str(store_id), prod["id"], str(sku_id)])

    def check_all(self, products):
        """Returns (hits, stores_checked, problem)."""
        hits, seen, problem = [], set(), ""

        def add(new_hits):
            for h in new_hits:
                if h.key not in seen:
                    seen.add(h.key)
                    hits.append(h)

        first = {}
        for prod in products:
            options = self.read(prod)
            if options is None:
                log("  NEX: could not read availability for %s" % prod["url"])
                continue
            save_debug("nex-options-%s.json" % prod["id"], options)
            first[prod["id"]] = options
            add(self._hits_from(prod, options))
        products = [p for p in products if p["id"] in first]

        if not products:
            return hits, 0, problem

        stores = self.stores()
        if not stores:
            return hits, 0, "NEX store list could not be loaded"
        anchor = products[0]
        anchor_sku = ((first[anchor["id"]].get("skus") or [{}])[0]).get("skuId", "")
        checked = failures = 0
        for store in stores:
            r = self.set_store(store["id"], anchor, anchor_sku)
            switched = bool(r.get("ok")) and '"error":"true"' not in (r.get("text") or "").replace(" ", "")
            for prod in products:
                options = self.read(prod) if switched else None
                if options is None:
                    switched = False
                    break
                found = self._hits_from(prod, options, store=store)
                scan_log("NEX | %s | %s (%s, %s) | offers pickup: %s | in stock here: %s" % (
                    prod["id"], store["name"], store.get("city", ""), store.get("state", ""),
                    truthy(options.get("storeHasBOPIS")), "YES" if found else "no"))
                add(found)
            if switched:
                checked += 1
                failures = 0
            else:
                failures += 1
                scan_log("NEX | %s (%s) | COULD NOT CHECK" % (store["name"], store.get("state", "")))
                if checked == 0 and failures >= 3:
                    problem = "NEX store switching is not working (%s)" % (r.get("why") or r.get("text") or r.get("status"))
                    save_debug("nex-store-switch.json", r)
                    break
        home = str(self.cfg.get("nex_home_store_id") or "").strip()
        if home and checked:
            self.set_store(home, anchor, anchor_sku)
        return hits, checked, problem

    def add_to_cart(self, hit):
        """Best effort: select the store, open the product page, press its Add to Cart button."""
        try:
            if hit.store_id:
                self.set_store(hit.store_id, {"id": hit.product_id}, hit.sku)
            self.page.goto(hit.url, wait_until="domcontentloaded", timeout=60000)
            self.page.wait_for_timeout(2500)
            if hit.store_id:
                radio = self.page.locator("#storepickupinputradiobopis")
                if radio.count():
                    radio.first.check()
            elif self.page.locator("#storepickupinputradiosth").count():
                self.page.locator("#storepickupinputradiosth").first.check()
            button = self.page.locator('div[id^="cartButtons"]').locator(
                "button, a, input[type=submit], input[type=button]").filter(
                has_text=re.compile(r"add to cart", re.I)).first
            if not button.count():
                button = self.page.get_by_role("button", name=re.compile(r"add to cart", re.I)).first
            button.click(timeout=15000)
            self.page.wait_for_timeout(4000)
            hit.cart_note = "clicked Add to Cart - please confirm in your cart"
        except Exception as e:  # noqa: BLE001
            hit.cart_note = "could not add to cart automatically"
            log("  NEX add to cart failed: %s" % str(e).splitlines()[0])


# --------------------------------------------------------------------------
# one full check of both sites
# --------------------------------------------------------------------------

def run_check(context, cfg, state, send_alerts=True):
    matcher = Matcher(cfg)
    all_hits = []
    scan_log("Store scan started %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"), reset=True)
    pages = context.pages
    page = pages[0] if pages else context.new_page()

    def tell(key, minutes, title, body, url="", urgent=False):
        if send_alerts:
            notify_throttled(cfg, state, key, minutes, title, body, url, urgent)
        else:
            log("(alert not sent) %s - %s" % (title, body))

    if "aafes" in cfg["sites"]:
        try:
            site = Aafes(page, cfg, matcher)
            site.open()
            prods = site.candidates()
            log("AAFES: signed in: %s, matching products: %d" % ("yes" if site.logged_in else "NO", len(prods)))
            for prod in prods:
                hits, stores = site.check(prod)
                log("  %s [%s] - %d stores checked, %d in stock" % (prod["name"][:60], prod["id"], stores, len(hits)))
                all_hits.extend(hits)
            if not site.logged_in:
                tell("aafes-login", cfg["login_reminder_minutes"], "Exchange watch: sign in to AAFES",
                     "shopmyexchange.com has signed you out. Online stock is still checked, but store-by-store "
                     "checks need you to run:  python exchange_watch.py --login")
            state.pop("aafes_errors", None)
        except Exception as e:  # noqa: BLE001
            log("AAFES check failed: %s" % e)
            state["aafes_errors"] = state.get("aafes_errors", 0) + 1
            if state["aafes_errors"] >= 3:
                tell("aafes-error", 360, "Exchange watch: AAFES checks are failing", str(e)[:300])

    if "nex" in cfg["sites"]:
        try:
            site = Nex(page, cfg, matcher, state)
            site.open()
            prods = site.candidates()
            log("NEX: signed in: %s, matching products: %d" % ("yes" if site.logged_in else "NO", len(prods)))
            hits, stores, problem = site.check_all(prods)
            if prods:
                log("  %d products, %d stores checked, %d in stock" % (len(prods), stores, len(hits)))
            all_hits.extend(hits)
            if problem:
                log("  " + problem)
                tell("nex-problem", 360, "Exchange watch: NEX store scan problem", problem)
            if not site.logged_in:
                tell("nex-login", cfg["login_reminder_minutes"], "Exchange watch: sign in to NEX",
                     "mynavyexchange.com has signed you out. Stock is still checked, but pickup details and "
                     "add-to-cart need you to run:  python exchange_watch.py --login")
            state.pop("nex_errors", None)
        except Exception as e:  # noqa: BLE001
            log("NEX check failed: %s" % e)
            state["nex_errors"] = state.get("nex_errors", 0) + 1
            if state["nex_errors"] >= 3:
                tell("nex-error", 360, "Exchange watch: NEX checks are failing", str(e)[:300])

    # Decide which hits are news.
    alerted = state.setdefault("alerted", {})
    now = time.time()
    fresh = [h for h in all_hits if now - alerted.get(h.key, 0) >= cfg["realert_minutes"] * 60]
    current = {h.key for h in all_hits}
    for key in [k for k in alerted if k not in current]:
        del alerted[key]  # gone out of stock: alert again right away if it comes back

    if fresh and cfg.get("add_to_cart") and send_alerts:
        done = set()
        for h in fresh:
            if (h.site, h.product_id) in done:
                continue
            done.add((h.site, h.product_id))
            log("Adding to cart: %s" % h.line())
            (Aafes(page, cfg, matcher) if h.site == "aafes" else Nex(page, cfg, matcher, state)).add_to_cart(h)

    if fresh:
        lines = [h.line() for h in fresh]
        body = "\n".join(lines[:12])
        if len(lines) > 12:
            body += "\n...and %d more" % (len(lines) - 12)
        for line in lines:
            log("IN STOCK: " + line)
        if send_alerts:
            notify(cfg, "RTX 5090 IN STOCK (%d found)" % len(fresh), body, fresh[0].url, urgent=True)
            for h in fresh:
                alerted[h.key] = now
    elif all_hits:
        log("%d in-stock result(s), already alerted." % len(all_hits))
    else:
        log("Nothing in stock.")
    state["last_run"] = now
    save_state(state)
    return all_hits


# --------------------------------------------------------------------------
# browser + command line
# --------------------------------------------------------------------------

def open_browser(pw, cfg, headless=None):
    kwargs = {
        "user_data_dir": str(PROFILE_DIR),
        "headless": cfg["headless"] if headless is None else headless,
        "viewport": {"width": 1360, "height": 900},
    }
    exe = os.environ.get("EXCHANGE_WATCH_BROWSER")
    if exe:
        kwargs["executable_path"] = exe
    elif cfg.get("browser_channel"):
        kwargs["channel"] = cfg["browser_channel"]
    try:
        return pw.chromium.launch_persistent_context(**kwargs)
    except Exception as e:  # noqa: BLE001
        if "channel" in kwargs:
            log("Could not start '%s' (%s); using Playwright's Chromium instead." % (kwargs["channel"], str(e).splitlines()[0]))
            kwargs.pop("channel")
            return pw.chromium.launch_persistent_context(**kwargs)
        raise


def acquire_lock():
    if LOCK_PATH.exists():
        try:
            age = time.time() - LOCK_PATH.stat().st_mtime
        except OSError:
            age = 0
        if age < 45 * 60:
            return False
    LOCK_PATH.write_text(str(os.getpid()))
    return True


def do_login(cfg):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        ctx = open_browser(pw, cfg, headless=False)
        p1 = ctx.pages[0] if ctx.pages else ctx.new_page()
        p1.goto(AAFES_WWW + "/", wait_until="domcontentloaded")
        p2 = ctx.new_page()
        p2.goto(NEX_WWW + "/account/signin.jsp", wait_until="domcontentloaded")
        print("\nA browser window is open with two tabs.")
        print("  1. Sign in to shopmyexchange.com (tick 'Remember me').")
        print("  2. Sign in to mynavyexchange.com.")
        input("When you are signed in to both, come back here and press Enter... ")
        matcher = Matcher(cfg)
        try:
            p1.goto(AAFES_WWW + "/", wait_until="domcontentloaded")
            p1.wait_for_timeout(2500)
            print("AAFES signed in:", "yes" if Aafes(p1, cfg, matcher).open() else "NO")
        except Exception as e:  # noqa: BLE001
            print("AAFES check failed:", e)
        try:
            p2.goto(NEX_WWW + "/", wait_until="domcontentloaded")
            p2.wait_for_timeout(2500)
            print("NEX signed in:", "yes" if Nex(p2, cfg, matcher, {}).open() else "NO")
        except Exception as e:  # noqa: BLE001
            print("NEX check failed:", e)
        ctx.close()


def main():
    ap = argparse.ArgumentParser(description="Watch AAFES and NEX for RTX 5090 stock.")
    ap.add_argument("--login", action="store_true", help="open the browser so you can sign in to both sites")
    ap.add_argument("--once", action="store_true", help="run one check and exit (for Task Scheduler / cron)")
    ap.add_argument("--test-notify", action="store_true", help="send a test alert and exit")
    ap.add_argument("--dry-run", action="store_true", help="check and print, but send no alerts and touch no cart")
    ap.add_argument("--verify", action="store_true",
                    help="one dry run with the laptop/desktop filters off, so there are products to scan "
                         "and you can see every store being checked in store-scan.log")
    ap.add_argument("--interval", type=float, help="minutes between checks (default: from config, 15)")
    args = ap.parse_args()

    cfg = load_config()
    if args.verify:
        cfg["exclude_regex"] = cfg["exclude_categories_regex"] = ""
        cfg["min_price"] = 0
        args.once = args.dry_run = True
        log("VERIFY RUN: filters off, no alerts, no cart. Any '5090' product (laptops too) is scanned.")
    if args.test_notify:
        sent = notify(cfg, "Exchange watch test", "If you can read this, alerts are working.", AAFES_WWW, urgent=True)
        print("Delivered on %d channel(s)." % sent)
        return 0 if sent else 1
    if args.login:
        do_login(cfg)
        return 0

    from playwright.sync_api import sync_playwright
    interval = (args.interval or cfg["interval_minutes"]) * 60
    if not acquire_lock():
        log("Another check is still running (run.lock is recent). Exiting.")
        return 0
    try:
        with sync_playwright() as pw:
            ctx = open_browser(pw, cfg)
            try:
                while True:
                    started = time.time()
                    LOCK_PATH.write_text(str(os.getpid()))
                    state = load_state()
                    try:
                        run_check(ctx, cfg, state, send_alerts=not args.dry_run)
                    except Exception:  # noqa: BLE001 - keep the loop alive
                        log("Check crashed:\n" + traceback.format_exc())
                        save_state(state)
                    took = time.time() - started
                    log("Check took %.0f seconds." % took)
                    if args.once:
                        break
                    wait = max(30, interval - took)
                    log("Next check in %.1f minutes. Leave this window open. Ctrl+C to stop." % (wait / 60))
                    time.sleep(wait)
            finally:
                ctx.close()
    except KeyboardInterrupt:
        log("Stopped.")
    finally:
        try:
            LOCK_PATH.unlink()
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
