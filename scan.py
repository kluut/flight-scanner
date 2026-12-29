#!/usr/bin/env python3
"""Flight scanner: finds the cheapest round trips in a wide date window and keeps their history.

How it stays inside a small search budget
  1. Calendar search: one request prices every departure date for one trip length, so a
     4-8 day window costs 5 searches per airport instead of one per date pair.
  2. The day's allowance is (searches left) / (days until the plan renews). The airport that is
     most overdue goes first; "main" airports come round twice as often as the others.
  3. The calendar knows stops but not travel time. Its price is therefore the lowest a trip can
     cost, so trips are checked in detail from cheapest up, and checking stops as soon as no
     unchecked trip could beat the best confirmed one.

Only the Python standard library is used. Run `python scan.py --plan` to see what the next
scan would do without spending any searches.
"""
import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
API = "https://serpapi.com"
CHECK_FRESH_DAYS = 6      # a detailed check is reused this long if the fare hasn't moved
CHECK_COST = 3            # outbound + return + sellers
MAX_RANGE_DAYS = 200      # SerpApi's limit for one calendar request
RESERVE = 5               # searches always left over for manual runs


class ApiError(Exception):
    pass


# ---------- SerpApi ----------

class SerpApi:
    def __init__(self, key, currency, country):
        self.key, self.common = key, {"currency": currency, "gl": country, "hl": "en"}
        self.used = 0

    def _get(self, path, params):
        url = f"{API}/{path}?" + urllib.parse.urlencode({**params, "api_key": self.key})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(url, timeout=90) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                try:
                    message = json.load(e).get("error", "")
                except Exception:
                    message = ""
                if e.code < 500 or attempt == 2:
                    raise ApiError(f"HTTP {e.code} {message}".strip()) from None
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
                if attempt == 2:
                    # Never print the URL: it contains the key.
                    raise ApiError(f"no usable answer ({type(e).__name__})") from None
            time.sleep(2 * (attempt + 1))

    def search(self, engine, **params):
        data = self._get("search.json", {"engine": engine, **self.common, **params})
        error = data.get("error")
        if error and "any results" not in error:
            raise ApiError(error)
        if not error:
            self.used += 1    # empty and failed searches are not billed
        return data

    def account(self):
        a = self._get("account.json", {})
        left = a.get("total_searches_left")
        if left is None:
            left = a.get("plan_searches_left") or 0
        return {"left": left, "renews": a.get("plan_renewal_date"),
                "per_hour": a.get("account_rate_limit_per_hour") or 50}


# ---------- Planning ----------

def daily_allowance(left, renews, today):
    """Searches we can spend today and still have some every day until the plan renews."""
    try:
        days = (date.fromisoformat(renews) - today).days
    except (TypeError, ValueError):
        days = 30
    return max(0, left - RESERVE) // max(1, days)


def nights(search):
    return range(search["days_min"], search["days_max"] + 1)


def window(search, today):
    """First and last useful departure date, or None once the window has passed."""
    first = max(date.fromisoformat(search["depart_from"]), today + timedelta(days=1))
    last = date.fromisoformat(search["return_by"]) - timedelta(days=search["days_min"])
    last = min(last, first + timedelta(days=MAX_RANGE_DAYS - 1))
    return (first, last) if first <= last else None


def pick_routes(searches, stores, allowance, today, now):
    """Choose routes to scan: never-scanned ones first, then the most overdue."""
    due = []
    for s in searches:
        if not window(s, today):
            continue
        for airport in s["to"]:
            route = stores[s["id"]]["routes"].get(airport)
            weight = 2 if airport in s.get("main", []) else 1
            age = (now - route["checked"]) / 86400 * weight if route else float("inf")
            due.append((age, weight, s, airport, route is None))
    due.sort(key=lambda d: (-d[0], -d[1]))
    chosen, spend = [], 0
    for age, weight, s, airport, is_new in due:
        cost = len(nights(s))
        # Always do at least one route once two days' allowance covers it, so a tight budget
        # still moves. New routes are the baseline, so they may run ahead of the allowance.
        fits = spend + cost <= allowance or (not chosen and cost <= allowance * 2)
        if is_new or (fits and age >= 0.8):
            chosen.append((s, airport))
            spend += cost
    return chosen, spend


# ---------- History ----------
# Each fare series is [time, price, time, price, ...] and only grows when the price changes.
# None means the date stopped having a fare.

def new_store(search):
    return {"id": search["id"], "routes": {}, "checks": {}, "alerts": [], "log": []}


def record(series, now, price):
    if not series:
        if price is None:
            return False
    elif series[-1] == price:
        return False
    series += [now, price]
    return True


def current_fares(store, search, today):
    """Latest price of every trip that is still possible, cheapest first."""
    span = window(search, today)
    if not span:
        return []
    first, return_by = span[0].isoformat(), search["return_by"]
    out = []
    for airport, route in store["routes"].items():
        if airport not in search["to"]:
            continue
        for n, by_date in route["fares"].items():
            if int(n) not in nights(search):
                continue
            for out_date, series in by_date.items():
                back = (date.fromisoformat(out_date) + timedelta(days=int(n))).isoformat()
                if series[-1] is not None and out_date >= first and back <= return_by:
                    out.append((series[-1], airport, int(n), out_date, back))
    return sorted(out)


def trip_key(airport, n, out_date):
    return f"{airport}_{n}_{out_date}"


# ---------- Scanning ----------

def scan_route(api, search, airport, today):
    """One calendar request per trip length, in parallel. Returns {days: {date: price}}."""
    first, last = window(search, today)

    def one(n):
        end = min(last, date.fromisoformat(search["return_by"]) - timedelta(days=n))
        if end < first:
            return n, {}
        data = api.search("google_flights_calendar", departure_id=search["from"],
                          arrival_id=airport, type=1, round_trip_days=n,
                          date_range_start=first, date_range_end=end,
                          stops=stops_code(search))
        return n, {p["outbound_date"]: p["price"] for p in data.get("prices", [])
                   if isinstance(p.get("price"), (int, float)) and p.get("outbound_date")}

    with ThreadPoolExecutor(5) as pool:
        futures = [pool.submit(one, n) for n in nights(search)]
        result, errors = {}, []
        for f in futures:
            try:
                n, prices = f.result()
                result[n] = prices
            except ApiError as e:
                errors.append(str(e))
    return result, errors


def stops_code(search):
    return {0: 1, 1: 2, 2: 3}.get(search.get("max_stops"), 0)


def merge(store, airport, grid, now, today):
    """Write a scan into the history. Returns how many prices changed."""
    route = store["routes"].setdefault(airport, {"checked": now, "fares": {}})
    changed = 0
    for n, prices in grid.items():
        fares = route["fares"].setdefault(str(n), {})
        # An entirely empty strip is far more likely a hiccup than every fare vanishing.
        if not prices:
            continue
        for d in set(prices) | set(fares):
            if d > today.isoformat():
                changed += record(fares.setdefault(d, []), now, prices.get(d))
        for d in [d for d, series in fares.items() if not series]:
            del fares[d]
    route["checked"] = now
    return changed


# ---------- Detailed checks ----------

def leg(option):
    hops = option["flights"]
    return {"depart": hops[0]["departure_airport"].get("time"),
            "arrive": hops[-1]["arrival_airport"].get("time"),
            "minutes": option.get("total_duration"),
            "airlines": list(dict.fromkeys(h.get("airline", "") for h in hops)),
            "flights": [h.get("flight_number", "") for h in hops],
            "via": [{"id": x.get("id"), "minutes": x.get("duration")}
                    for x in option.get("layovers") or []]}


def fits_rules(option, search):
    minutes = option.get("total_duration")
    if not option.get("flights") or minutes is None or option.get("price") is None:
        return False
    if search.get("max_hours") and minutes > search["max_hours"] * 60:
        return False
    stops = search.get("max_stops")
    return stops is None or len(option["flights"]) - 1 <= stops


def cheapest_option(data, search):
    options = (data.get("best_flights") or []) + (data.get("other_flights") or [])
    return min((o for o in options if fits_rules(o, search)),
               key=lambda o: (o["price"], o["total_duration"]), default=None)


def sellers_from(data):
    best = {}
    for option in data.get("booking_options") or []:
        parts = [option.get("together")] if option.get("together") else \
                [option.get("departing"), option.get("returning")]
        if not all(p and p.get("price") for p in parts):
            continue
        name = " + ".join(dict.fromkeys(p.get("book_with", "Unknown") for p in parts))
        price = sum(p["price"] for p in parts)
        if name not in best or price < best[name]:
            best[name] = price
    return [{"name": n, "price": p} for n, p in sorted(best.items(), key=lambda x: x[1])][:8]


def check_trip(api, search, fare, now, beat=None, budget=CHECK_COST):
    """Look up the real flights for one trip. Stops early if it can't beat `beat`."""
    price, airport, n, out_date, back = fare
    query = {"departure_id": search["from"], "arrival_id": airport, "type": 1,
             "outbound_date": out_date, "return_date": back,
             "stops": stops_code(search), "sort_by": 2}
    if search.get("max_hours"):
        query["max_duration"] = search["max_hours"] * 60
    check = {"at": now, "calendar": price, "price": None, "out": None, "back": None,
             "sellers": [], "typical": None}

    data = api.search("google_flights", **query)
    insights = data.get("price_insights") or {}
    if len(insights.get("typical_price_range") or []) == 2:
        check["typical"] = insights["typical_price_range"]
    outbound = cheapest_option(data, search)
    if not outbound:
        return check                              # nothing within the rules on these dates
    check.update(price=outbound["price"], out=leg(outbound))
    if budget < 2 or (beat is not None and outbound["price"] > beat) \
            or not outbound.get("departure_token"):
        return check

    data = api.search("google_flights", **query, departure_token=outbound["departure_token"])
    inbound = cheapest_option(data, search)
    if not inbound:
        check["price"] = None
        return check
    check.update(price=inbound["price"], back=leg(inbound))
    if budget < 3 or not inbound.get("booking_token"):
        return check

    data = api.search("google_flights", **{k: v for k, v in query.items()
                                           if k not in ("stops", "sort_by", "max_duration")},
                      booking_token=inbound["booking_token"])
    check["sellers"] = sellers_from(data)
    return check


def is_fresh(check, price, now):
    return bool(check) and now - check["at"] < CHECK_FRESH_DAYS * 86400 \
        and check["calendar"] == price


def is_confirmed(check):
    return bool(check) and check["price"] is not None and check["back"] is not None


def check_cheapest(api, search, store, budget, now, today):
    """Check trips from cheapest up until nothing unchecked can beat the best confirmed one."""
    best, errors = None, []
    for fare in current_fares(store, search, today):
        if best is not None and fare[0] >= best:
            break
        key = trip_key(fare[1], fare[2], fare[3])
        check = store["checks"].get(key)
        fresh = is_fresh(check, fare[0], now)
        # A half-finished check only settles things while its price can't beat the best trip.
        unfinished = fresh and check["price"] is not None and not check["back"] \
            and (best is None or check["price"] < best)
        if not fresh or unfinished:
            if budget < (2 if unfinished else 1):
                break
            before = api.used
            try:
                check = check_trip(api, search, fare, now, best, budget)
            except ApiError as e:
                errors.append(str(e))
                break
            budget -= max(1, api.used - before)   # count empty answers too, so this always ends
            store["checks"][key] = check
        if is_confirmed(check):
            best = check["price"] if best is None else min(best, check["price"])
    return budget, errors


# ---------- Alerts ----------

def best_trip(store, search, today, now):
    """Cheapest trip to act on: a confirmed one if we have it, otherwise the calendar's lowest."""
    fares = current_fares(store, search, today)
    confirmed = []
    for f in fares:
        c = store["checks"].get(trip_key(f[1], f[2], f[3]))
        if is_fresh(c, f[0], now) and is_confirmed(c):
            confirmed.append((c["price"], *f[1:]))
    if confirmed:
        return min(confirmed), True
    return (fares[0], False) if fares else (None, False)


def find_alert(store, search, drop_percent, now, today):
    """An alert when the best price is a new low, or falls to the target. Never repeats itself."""
    trip, confirmed = best_trip(store, search, today, now)
    if not trip:
        return None
    price, low = trip[0], store.get("low")
    # Compare like with like: calendar prices ignore travel time and are often lower.
    same_kind = low and low["confirmed"] == confirmed
    if not low or (confirmed and not low["confirmed"]) or (same_kind and price < low["price"]):
        store["low"] = {"price": price, "confirmed": confirmed, "at": now}

    told = [a["price"] for a in store["alerts"]]
    if told and price > min(told) * 0.97:
        return None
    target, reason = search.get("target_price"), None
    if target and price <= target:
        reason = "target"
    elif same_kind and price <= low["price"] * (1 - drop_percent / 100):
        reason = "drop"
    if not reason:
        return None
    alert = {"at": now, "reason": reason, "price": price, "was": low["price"] if low else None,
             "airport": trip[1], "days": trip[2], "out": trip[3], "back": trip[4],
             "confirmed": confirmed}
    store["alerts"].append(alert)
    return alert


def google_link(origin, airport, out_date, back, currency, max_stops=None):
    """Google packs a trip into one binary parameter. Same bytes as googleLink in index.html."""
    def leg(day, a, b):
        place = lambda code: b"\x08\x01\x12\x03" + code.encode()
        stops = b"" if max_stops is None else b"\x28" + bytes([max_stops])
        body = b"\x12\x0a" + day.encode() + stops + b"\x6a\x07" + place(a) + b"\x72\x07" + place(b)
        return b"\x1a" + bytes([len(body)]) + body
    raw = (b"\x08\x1c\x10\x02" + leg(out_date, origin, airport) + leg(back, airport, origin)
           + b"\x40\x01\x48\x01\x70\x01\x82\x01\x0b\x08" + b"\xff" * 9 + b"\x01\x98\x01\x01")
    tfs = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return f"https://www.google.com/travel/flights/search?tfs={tfs}&hl=en&curr={currency}"


def alert_text(alert, search, currency):
    title = f"{currency} {alert['price']:.0f}: {search['from']} to {alert['airport']}, " \
            f"{alert['out']} to {alert['back']}"
    why = "At or below your target price." if alert["reason"] == "target" else \
          f"New low. The previous lowest was {currency} {alert['was']:.0f}."
    note = "Flights checked against your rules." if alert["confirmed"] else \
           "Travel time not checked yet, so look at the flights before you book."
    link = google_link(search["from"], alert["airport"], alert["out"], alert["back"], currency,
                       search.get("max_stops"))
    return title, f"{alert['days']} days. {why} {note}", link


def post(url, body, headers):
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=20):
        pass


def notify(title, text, link, env=os.environ):
    """Opens an issue in your own repository (GitHub emails you), plus an optional ntfy push."""
    repo, token, topic = env.get("GITHUB_REPOSITORY"), env.get("GITHUB_TOKEN"), env.get("NTFY_TOPIC")
    jobs = []
    if repo and token:
        owner = repo.split("/")[0]
        body = {"title": title, "body": f"{text}\n\n[Open in Google Flights]({link})\n\n@{owner}"}
        jobs.append(("GitHub", f"https://api.github.com/repos/{repo}/issues",
                     json.dumps(body).encode(),
                     {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}))
    if topic:
        body = {"topic": topic, "title": title, "message": text, "click": link}
        jobs.append(("ntfy", "https://ntfy.sh/", json.dumps(body).encode(), {}))
    for name, url, data, headers in jobs:
        try:
            post(url, data, headers)
        except Exception as e:
            print(f"  Could not send the {name} alert ({type(e).__name__}).")


# ---------- Files ----------

def load_config(path):
    cfg = json.loads(path.read_text(encoding="utf-8"))
    for s in cfg["searches"]:
        if not re.fullmatch(r"[a-z0-9-]+", s["id"]):
            raise SystemExit(f"config.json: id '{s['id']}' may only use a-z, 0-9 and -")
        for code in [s["from"], *s["to"]]:
            if not re.fullmatch(r"[A-Z]{3}", code):
                raise SystemExit(f"config.json: '{code}' is not a 3-letter airport code")
        if not 1 <= s["days_min"] <= s["days_max"]:
            raise SystemExit("config.json: days_min must be at least 1 and no more than days_max")
        date.fromisoformat(s["depart_from"]), date.fromisoformat(s["return_by"])
    return cfg


def load_store(folder, search):
    path = folder / f"{search['id']}.json"
    signature = [search["from"], search.get("max_stops")]
    store = json.loads(path.read_text(encoding="utf-8")) if path.exists() else new_store(search)
    if store.get("signature", signature) != signature:
        store = new_store(search)     # different route or stops: old prices don't compare
    store["signature"] = signature
    return store


def save_store(folder, store, today, now):
    store["checks"] = {k: c for k, c in store["checks"].items()
                       if k.rsplit("_", 1)[1] > today.isoformat() and now - c["at"] < 30 * 86400}
    store["alerts"], store["log"] = store["alerts"][-50:], store["log"][-400:]
    folder.mkdir(exist_ok=True)
    path = folder / f"{store['id']}.json"
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(store, separators=(",", ":")), encoding="utf-8")
    temp.replace(path)                # never leaves a half-written file behind


# ---------- Main ----------

def run(cfg, api, folder, today, now, send=notify, plan_only=False):
    account, start = api.account(), api.used
    allowance = daily_allowance(account["left"], account["renews"], today)
    stores = {s["id"]: load_store(folder, s) for s in cfg["searches"]}
    routes, cost = pick_routes(cfg["searches"], stores, allowance, today, now)
    print(f"{account['left']} searches left, about {allowance} a day until "
          f"{account['renews'] or 'renewal'}.")

    # On a tight budget scanning would eat every day's allowance. If that leaves nothing for
    # detailed checks and the last one is over 2 days old, today is for checks instead.
    checked = max((c["at"] for st in stores.values() for c in st["checks"].values()), default=0)
    if all(st["routes"] for st in stores.values()) and allowance - cost < CHECK_COST \
            and allowance >= 1 and now - checked > 2.5 * 86400:
        routes, cost = [], 0

    # Never start more than the plan can actually pay for, whatever the allowance says.
    ceiling = min(account["left"], account["per_hour"] - 2)
    while routes and cost > ceiling:
        s, _ = routes.pop()
        cost -= len(nights(s))
    print("Scanning: " + (", ".join(f"{s['from']}-{a}" for s, a in routes) or "nothing due today")
          + f" ({cost} searches)")
    if plan_only:
        return 0

    first_run = any(not st["routes"] for st in stores.values())
    failures, scanned = [], 0
    for s, airport in routes:
        grid, errors = scan_route(api, s, airport, today)
        failures += errors
        store = stores[s["id"]]
        if any(grid.values()):
            changed = merge(store, airport, grid, now, today)
            store["log"].append({"at": now, "airport": airport, "changed": changed,
                                 "fares": sum(map(len, grid.values()))})
            scanned += 1
            print(f"  {airport}: {sum(map(len, grid.values()))} fares, {changed} changed")
        else:
            print(f"  {airport}: no fares returned")

    # Spend what is left of today on detailed checks. The first run gets a few extra.
    live = [s for s in cfg["searches"] if window(s, today)]
    spare = allowance - (api.used - start)
    if first_run:
        spare = max(spare, 3 * CHECK_COST * len(live))
    spare = min(spare, ceiling - (api.used - start))
    for i, s in enumerate(live):
        share = max(0, spare) // (len(live) - i)
        left, errors = check_cheapest(api, s, stores[s["id"]], share, now, today)
        spare -= share - left
        failures += errors

    for s in cfg["searches"]:
        store = stores[s["id"]]
        alert = find_alert(store, s, cfg.get("alerts", {}).get("drop_percent", 5), now, today)
        if alert:
            title, text, link = alert_text(alert, s, cfg["currency"])
            print("  Alert:", title)
            send(title, text, link)
        store["budget"] = {"left": account["left"] - (api.used - start), "renews": account["renews"],
                           "used": api.used - start, "at": now}
        save_store(folder, store, today, now)

    for message in dict.fromkeys(failures):
        print("  Problem:", message)
    print(f"Done, {api.used - start} searches used.")
    return 1 if failures and not scanned and routes else 0


def main():
    parser = argparse.ArgumentParser(description="Scan for the cheapest flights in a date window.")
    parser.add_argument("--plan", action="store_true", help="show the plan, spend no searches")
    args = parser.parse_args()
    key = os.environ.get("SERPAPI_KEY", "").strip()
    if not key:
        sys.exit("SERPAPI_KEY is missing. Add it as a secret in your GitHub repository.")
    cfg = load_config(ROOT / "config.json")
    now = datetime.now(timezone.utc)
    try:
        code = run(cfg, SerpApi(key, cfg["currency"], cfg["country"]), ROOT / "data",
                   now.date(), int(now.timestamp()), plan_only=args.plan)
    except ApiError as e:
        sys.exit(f"SerpApi refused the request: {e}")
    sys.exit(code)


if __name__ == "__main__":
    main()
