#!/usr/bin/env python3
"""
Cheap-flight tracker for Ohio-area airports.

Each run:
  1. Pulls round-trip fares from your home airports to each watched destination,
     for every departure month in the travel window (Travelpayouts / Aviasales
     data API: free, built from real fare searches).
  2. Optionally pulls the cheapest fares from your airports to *anywhere*.
  3. Saves the cheapest fare per (destination, month) to data/history.json.
  4. Alerts on:
       • a 10%+ drop for a watched destination (relative to its recent price)
       • any fare 35%+ below that destination's normal price
  5. Double-checks each possible alert against the LIVE Google Flights price
     (via SerpApi, optional) and drops alerts whose real price isn't a deal.
  6. Sends one digest notification (ntfy push and/or email).

Usage:
  python tracker.py                 # normal run
  python tracker.py --dry-run       # print alerts, send nothing, save nothing
  python tracker.py --test-notify   # send a test notification and exit
"""
from __future__ import annotations

import argparse
import json
import os
import smtplib
import ssl
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, asdict
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
HISTORY_PATH = ROOT / "data" / "history.json"
API_URL = "https://api.travelpayouts.com/aviasales/v3/prices_for_dates"
SERPAPI_URL = "https://serpapi.com/search.json"
HISTORY_KEEP_DAYS = 120

# Airlines whose flights you can also book with United MileagePlus miles
# (and therefore with Chase points transferred 1:1 to United).
STAR_ALLIANCE = {
    "A3", "AC", "AI", "AV", "BR", "CA", "CM", "ET", "LH", "LO", "LX", "MS",
    "NH", "NZ", "OS", "OU", "OZ", "SA", "SN", "SQ", "TG", "TK", "TP", "UA", "ZH",
}
AIRLINE_NAMES = {
    "UA": "United", "AA": "American", "DL": "Delta", "WN": "Southwest",
    "AS": "Alaska", "B6": "JetBlue", "NK": "Spirit", "F9": "Frontier",
    "AC": "Air Canada", "LH": "Lufthansa", "LX": "Swiss", "OS": "Austrian",
    "SN": "Brussels", "TK": "Turkish", "FI": "Icelandair", "OG": "PLAY",
    "NH": "ANA", "JL": "JAL", "NZ": "Air New Zealand", "QF": "Qantas",
    "VA": "Virgin Australia", "CA": "Air China", "MU": "China Eastern",
    "CZ": "China Southern", "HU": "Hainan", "KE": "Korean Air", "OZ": "Asiana",
    "CX": "Cathay Pacific", "SQ": "Singapore", "BR": "EVA Air", "CI": "China Airlines",
    "AF": "Air France", "KL": "KLM", "BA": "British Airways", "IB": "Iberia",
    "EI": "Aer Lingus", "VS": "Virgin Atlantic", "EK": "Emirates", "QR": "Qatar",
    "EY": "Etihad", "TP": "TAP", "LO": "LOT", "SK": "SAS", "AY": "Finnair",
    "FJ": "Fiji Airways", "PR": "Philippine", "ZG": "Zipair", "HA": "Hawaiian",
    "WS": "WestJet", "AM": "Aeromexico", "CM": "Copa", "AV": "Avianca",
}


# ───────────────────────────── data model ─────────────────────────────
@dataclass
class Offer:
    origin: str
    dest: str          # airport code
    dest_city: str     # city code (TYO, BJS, ...)
    price: float
    airline: str
    depart: str        # YYYY-MM-DD
    ret: str           # YYYY-MM-DD
    stops_out: int | None
    stops_back: int | None
    link: str

    @property
    def nights(self) -> int:
        return (date.fromisoformat(self.ret) - date.fromisoformat(self.depart)).days

    @property
    def month(self) -> str:
        return self.depart[:7]


@dataclass
class LiveQuote:
    price: float | None          # cheapest live round-trip price, None if no flights found
    airlines: str = ""
    stops: int | None = None     # outbound stops of the cheapest option
    level: str | None = None     # Google's verdict: "low", "typical" or "high"
    typical: list | None = None  # Google's typical price range [low, high]
    url: str = ""                # Google Flights page for this search


@dataclass
class Alert:
    kind: str          # "drop", "deal", or "drop+deal"
    key: str
    label: str         # "🇯🇵 Japan" or "Lisbon (LIS)"
    offer: Offer
    reference: float   # price we compare against
    pct: float         # % below the reference
    ref_label: str     # "recent price" or "normal price"
    live: LiveQuote | None = None
    checked: bool = False  # True once the live price confirmed it


# ───────────────────────────── config / history ─────────────────────────────
def load_config(path: Path) -> dict:
    with open(path) as f:
        return yaml.safe_load(f)


def load_history() -> dict:
    if HISTORY_PATH.exists():
        hist = json.loads(HISTORY_PATH.read_text())
    else:
        hist = {}
    for k in ("series", "alerts", "live_rejected", "serpapi_used"):
        hist.setdefault(k, {})
    return hist


def save_history(hist: dict) -> None:
    cutoff = (now() - timedelta(days=HISTORY_KEEP_DAYS)).isoformat()
    for key in list(hist["series"]):
        hist["series"][key] = [p for p in hist["series"][key] if p[0] >= cutoff]
        if not hist["series"][key]:
            del hist["series"][key]
    old = (now() - timedelta(days=30)).isoformat()
    hist["live_rejected"] = {k: v for k, v in hist.get("live_rejected", {}).items() if v["ts"] >= old}
    hist["updated"] = now().isoformat()
    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    HISTORY_PATH.write_text(json.dumps(hist, indent=1, sort_keys=True))


def now() -> datetime:
    return datetime.now(timezone.utc)


def months_in_window(cfg: dict) -> list[str]:
    start = max(_as_date(cfg["travel_window"]["start"]), date.today())
    end = _as_date(cfg["travel_window"]["end"])
    out, y, m = [], start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append(f"{y:04d}-{m:02d}")
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _as_date(v) -> date:
    return v if isinstance(v, date) else date.fromisoformat(str(v))


# ───────────────────────────── fetching ─────────────────────────────
def fetch_raw(params: dict, token: str) -> list[dict]:
    """One call to the Travelpayouts prices_for_dates endpoint."""
    q = {"currency": "usd", "one_way": "false", "sorting": "price",
         "direct": "false", "limit": 1000, "page": 1, **params, "token": token}
    url = f"{API_URL}?{urllib.parse.urlencode(q)}"
    for attempt in range(4):
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                       "User-Agent": "flight-tracker/1.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = json.load(resp)
            if body.get("success") is False:
                raise RuntimeError(body.get("error") or "API returned success=false")
            return body.get("data") or []
        except urllib.error.HTTPError as e:
            if e.code == 401:
                sys.exit("Travelpayouts rejected the token (401). Check TRAVELPAYOUTS_TOKEN.")
            if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(5 * (attempt + 1))
                continue
            print(f"  ! HTTP {e.code} for {params}", file=sys.stderr)
            return []
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt < 3:
                time.sleep(3 * (attempt + 1))
                continue
            print(f"  ! network error for {params}: {e}", file=sys.stderr)
            return []
    return []


def to_offer(d: dict, fallback_origin: str) -> Offer | None:
    try:
        dep = (d.get("departure_at") or "")[:10]
        ret = (d.get("return_at") or "")[:10]
        if not dep or not ret:
            return None
        link = d.get("link") or ""
        return Offer(
            origin=d.get("origin_airport") or d.get("origin") or fallback_origin,
            dest=d.get("destination_airport") or d.get("destination"),
            dest_city=d.get("destination") or d.get("destination_airport"),
            price=float(d["price"]),
            airline=(d.get("airline") or "").upper(),
            depart=dep, ret=ret,
            stops_out=d.get("transfers"), stops_back=d.get("return_transfers"),
            link=f"https://www.aviasales.com{link}" if link.startswith("/") else link,
        )
    except (KeyError, TypeError, ValueError):
        return None


def valid(o: Offer, cfg: dict) -> bool:
    start, end = _as_date(cfg["travel_window"]["start"]), _as_date(cfg["travel_window"]["end"])
    d = date.fromisoformat(o.depart)
    if not (max(start, date.today()) <= d <= end):
        return False
    return cfg["trip_days"]["min"] <= o.nights <= cfg["trip_days"]["max"]


def scan(cfg: dict, token: str, fetch=fetch_raw) -> tuple[dict, dict]:
    """Returns (watched, anywhere): dicts of key -> cheapest Offer."""
    delay = cfg["scan"].get("request_delay_seconds", 0.2)
    months = months_in_window(cfg)
    watched: dict[str, Offer] = {}
    anywhere: dict[str, Offer] = {}

    def keep_cheapest(bucket, key, offer):
        if key not in bucket or offer.price < bucket[key].price:
            bucket[key] = offer

    calls = 0
    for group in cfg["destinations"]:
        for dest in group["airports"]:
            for origin in cfg["origins"]:
                for month in months:
                    rows = fetch({"origin": origin, "destination": dest, "departure_at": month}, token)
                    calls += 1
                    for r in rows:
                        o = to_offer(r, origin)
                        if o and valid(o, cfg):
                            keep_cheapest(watched, f"w|{group['name']}|{o.month}", o)
                    time.sleep(delay)
        print(f"  scanned {group['name']}")

    if cfg["scan"].get("anywhere_scan", True):
        watched_codes = {c for g in cfg["destinations"] for c in g["airports"]}
        for origin in cfg["origins"]:
            for month in months:
                rows = fetch({"origin": origin, "departure_at": month}, token)
                calls += 1
                for r in rows:
                    o = to_offer(r, origin)
                    if not o or not valid(o, cfg):
                        continue
                    if o.dest in watched_codes or o.dest_city in watched_codes:
                        continue  # already covered by the watched scan
                    if o.dest_city in cfg["origins"] or o.dest in cfg["origins"]:
                        continue
                    keep_cheapest(anywhere, f"a|{o.dest_city}|{o.month}", o)
                time.sleep(delay)
        print("  scanned anywhere")
    print(f"  {calls} API calls, {len(watched)} watched fares, {len(anywhere)} anywhere fares")
    return watched, anywhere


# ───────────────────────────── alert logic ─────────────────────────────
def _points_since(hist, key, days):
    cutoff = (now() - timedelta(days=days)).isoformat()
    return [p[1] for p in hist["series"].get(key, []) if p[0] >= cutoff]


def normal_price(hist, prefix, cfg) -> float | None:
    """Median of every stored price for this destination (all months) in the baseline window."""
    a = cfg["alerts"]
    cutoff = (now() - timedelta(days=a["baseline_days"])).isoformat()
    pts = [p[1] for k, series in hist["series"].items() if k.startswith(prefix)
           for p in series if p[0] >= cutoff]
    if len(pts) < a["min_baseline_samples"]:
        return None
    return statistics.median(pts)


def recently_alerted(hist, key, price, cfg) -> bool:
    last = hist["alerts"].get(key)
    if not last:
        return False
    age = now() - datetime.fromisoformat(last["ts"])
    return age < timedelta(days=cfg["alerts"]["realert_cooldown_days"]) and price >= last["price"] * 0.97


def evaluate(cfg, hist, watched, anywhere) -> list[Alert]:
    """Compare this run's fares against history. Call BEFORE record()."""
    a = cfg["alerts"]
    drop_t = a["watched_drop_pct"] / 100
    deal_t = a["below_normal_pct"] / 100
    groups = {g["name"]: g for g in cfg["destinations"]}
    alerts: list[Alert] = []

    for key, o in watched.items():
        _, gname, _ = key.split("|")
        g = groups[gname]
        label = f"{g.get('emoji', '')} {gname}".strip()
        series = hist["series"].get(key, [])
        prev = series[-1][1] if series else None
        recent = _points_since(hist, key, 14)
        typical = statistics.median(recent) if len(recent) >= 3 else None

        drop_prev = (prev - o.price) / prev if prev else 0
        drop_typ = (typical - o.price) / typical if typical else 0
        if typical:
            is_drop = drop_typ >= drop_t or (drop_prev >= drop_t and drop_typ >= drop_t / 2)
        else:
            is_drop = drop_prev >= drop_t

        normal = normal_price(hist, f"w|{gname}|", cfg)
        is_deal = bool(normal) and o.price <= normal * (1 - deal_t)

        if not (is_drop or is_deal) or recently_alerted(hist, key, o.price, cfg):
            continue
        if is_deal:
            ref, ref_label = normal, "normal price"
        elif drop_typ >= drop_prev:
            ref, ref_label = typical, "recent typical price"
        else:
            ref, ref_label = prev, "last check"
        kind = "drop+deal" if (is_drop and is_deal) else ("deal" if is_deal else "drop")
        alerts.append(Alert(kind, key, label, o, ref, (ref - o.price) / ref * 100, ref_label))

    for key, o in anywhere.items():
        _, city, _ = key.split("|")
        normal = normal_price(hist, f"a|{city}|", cfg)
        if not normal or normal < a["min_normal_price"]:
            continue
        if o.price <= normal * (1 - deal_t) and not recently_alerted(hist, key, o.price, cfg):
            label = f"✈️ {city}" + (f" ({o.dest})" if o.dest != city else "")
            alerts.append(Alert("deal", key, label, o, normal, (normal - o.price) / normal * 100, "normal price"))

    # Watched first, then biggest discount.
    alerts.sort(key=lambda x: (not x.key.startswith("w|"), -x.pct))
    return alerts


def record(hist, watched, anywhere, alerts) -> None:
    ts = now().isoformat()
    for key, o in {**watched, **anywhere}.items():
        hist["series"].setdefault(key, []).append([ts, o.price])
    for al in alerts:
        hist["alerts"][al.key] = {"price": al.offer.price, "ts": ts}


# ───────────────────────────── live price check ─────────────────────────────
def serpapi_live(o: Offer, key: str) -> LiveQuote:
    """Search Google Flights (through SerpApi) for this exact round trip."""
    q = {"engine": "google_flights", "departure_id": o.origin, "arrival_id": o.dest,
         "outbound_date": o.depart, "return_date": o.ret, "type": 1, "adults": 1,
         "currency": "USD", "hl": "en", "gl": "us", "api_key": key}
    req = urllib.request.Request(f"{SERPAPI_URL}?{urllib.parse.urlencode(q)}",
                                 headers={"User-Agent": "flight-tracker/1.0"})
    with urllib.request.urlopen(req, timeout=90) as resp:
        body = json.load(resp)
    return parse_serpapi(body)


def parse_serpapi(body: dict) -> LiveQuote:
    if body.get("error"):
        # SerpApi reports "no results" as an error; that just means no flights.
        if "hasn't returned any results" in body["error"]:
            return LiveQuote(price=None)
        raise RuntimeError(body["error"])
    options = (body.get("best_flights") or []) + (body.get("other_flights") or [])
    priced = [x for x in options if isinstance(x.get("price"), (int, float))]
    insights = body.get("price_insights") or {}
    url = (body.get("search_metadata") or {}).get("google_flights_url", "")
    if not priced:
        return LiveQuote(price=None, url=url)
    best = min(priced, key=lambda x: x["price"])
    legs = best.get("flights") or []
    airlines = ", ".join(dict.fromkeys(leg.get("airline", "?") for leg in legs))
    return LiveQuote(price=float(best["price"]), airlines=airlines,
                     stops=max(len(legs) - 1, 0) if legs else None,
                     level=insights.get("price_level"),
                     typical=insights.get("typical_price_range"), url=url)


def live_check(cfg, hist, alerts, key, live_fn=serpapi_live) -> list[Alert]:
    """Keep only alerts whose live Google Flights price is still a deal.

    An alert passes if the live price still clears its threshold against the
    reference price, or Google itself rates the live price "low" and it is no
    higher than the reference. Alerts already rejected recently aren't re-checked
    (saves searches). Without a key, or past the search budget, alerts go out
    unchecked and say so.
    """
    lc = cfg.get("live_check", {})
    if not key or not lc.get("enabled", True):
        return alerts
    a = cfg["alerts"]
    month = now().strftime("%Y-%m")
    used = hist["serpapi_used"].get(month, 0)
    per_run, per_month = lc.get("max_checks_per_run", 8), lc.get("max_checks_per_month", 230)
    recheck = timedelta(days=lc.get("recheck_after_days", 3))
    out, checks = [], 0
    for al in alerts:
        rej = hist["live_rejected"].get(al.key)
        if rej and now() - datetime.fromisoformat(rej["ts"]) < recheck \
                and al.offer.price >= rej["cached"] * 0.97:
            continue  # same stale fare we already found wasn't real
        if checks >= per_run or used >= per_month:
            if lc.get("send_unchecked_when_over_budget", True):
                out.append(al)
            continue
        try:
            q = live_fn(al.offer, key)
        except Exception as e:  # noqa: BLE001 - never lose an alert to a lookup error
            print(f"  ! live check failed for {al.label}: {e}", file=sys.stderr)
            out.append(al)
            continue
        checks += 1
        used += 1
        threshold = (a["watched_drop_pct"] if "drop" in al.kind else a["below_normal_pct"]) / 100
        ok = q.price is not None and (
            q.price <= al.reference * (1 - threshold)
            or (q.level == "low" and q.price <= al.reference))
        live_txt = f"${q.price:,.0f}" if q.price is not None else "no flights"
        if ok:
            al.live, al.checked = q, True
            al.pct = (al.reference - q.price) / al.reference * 100
            if al.pct < threshold * 100:
                al.kind = "google-low"
            out.append(al)
            print(f"  live check ✅ {al.label}: ${al.offer.price:,.0f} cached → {live_txt} live")
        else:
            hist["live_rejected"][al.key] = {"cached": al.offer.price, "live": q.price,
                                             "ts": now().isoformat()}
            print(f"  live check ❌ {al.label}: ${al.offer.price:,.0f} cached → {live_txt} live, not sent")
    hist["serpapi_used"][month] = used
    print(f"  live checks this run: {checks} (this month: {used}/{per_month})")
    return out


# ───────────────────────────── formatting ─────────────────────────────
def google_flights_url(o: Offer) -> str:
    q = f"Flights from {o.origin} to {o.dest} on {o.depart} through {o.ret}"
    return "https://www.google.com/travel/flights?q=" + urllib.parse.quote(q)


def united_url(o: Offer) -> str:
    q = {"f": o.origin, "t": o.dest, "d": o.depart, "r": o.ret, "px": 1, "taxng": 1, "tqp": "R"}
    return "https://www.united.com/en/us/fsr/choose-flights?" + urllib.parse.urlencode(q)


def fmt_stops(n) -> str:
    return "?" if n is None else ("nonstop" if n == 0 else f"{n} stop{'s' if n > 1 else ''}")


def format_alert(al: Alert, cfg: dict) -> str:
    o, live = al.offer, al.live
    price = live.price if live else o.price
    prefs = set(cfg["preferences"].get("preferred_airlines", []))
    cpp = cfg["preferences"].get("chase_cents_per_point", 1.0)
    airline = AIRLINE_NAMES.get(o.airline, o.airline or "?") + f" ({o.airline})"
    stops = f"out {fmt_stops(o.stops_out)}, back {fmt_stops(o.stops_back)}"
    if live:
        airline, stops = live.airlines or airline, f"{fmt_stops(live.stops)} each way (cheapest option)"
    tags = []
    if o.airline in prefs:
        tags.append("★ preferred airline")
    elif o.airline in STAR_ALLIANCE:
        tags.append("Star Alliance (United miles partner)")
    d1 = date.fromisoformat(o.depart).strftime("%b %-d")
    d2 = date.fromisoformat(o.ret).strftime("%b %-d, %Y")
    headline = {"drop": "PRICE DROP", "deal": "35%+ BELOW NORMAL", "drop+deal": "BIG DROP",
                "google-low": "GOOGLE RATES IT LOW"}[al.kind]
    status = "✅ live price" if al.checked else "⚠️ not live-checked, may be out of date"
    lines = [
        f"{al.label}: ${price:,.0f} round trip ({headline})",
        f"  {status}",
        f"  {al.pct:.0f}% below {al.ref_label} (${al.reference:,.0f})",
        f"  {o.origin} → {o.dest} · {d1} – {d2} ({o.nights} days)",
        f"  {airline} · {stops}" + (f" · {', '.join(tags)}" if tags else ""),
    ]
    if live and live.level:
        rng = live.typical
        typ = f" (typical ${rng[0]:,.0f}–${rng[1]:,.0f})" if rng and len(rng) == 2 else ""
        lines.append(f"  Google Flights rates this price {live.level.upper()}{typ}")
    lines += [
        f"  ≈ {price * 100 / cpp:,.0f} Chase points in the Chase travel portal at {cpp}¢ each",
        f"  Google Flights: {(live.url if live and live.url else '') or google_flights_url(o)}",
    ]
    if o.airline == "UA" or o.airline in STAR_ALLIANCE:
        lines.append(f"  United.com: {united_url(o)}")
    if o.link and not al.checked:
        lines.append(f"  Source fare: {o.link}")
    return "\n".join(lines)


def build_message(alerts: list[Alert], cfg: dict) -> tuple[str, str]:
    n = len(alerts)
    top = alerts[0]
    top_price = top.live.price if top.live else top.offer.price
    title = f"{n} flight deal{'s' if n > 1 else ''}: {top.label} ${top_price:,.0f}"
    body = "\n\n".join(format_alert(a, cfg) for a in alerts)
    if all(a.checked for a in alerts):
        body += "\n\nPrices were live on Google Flights when this was sent, but fares change fast."
    else:
        body += ("\n\nUnchecked fares come from recently cached searches and can change fast. "
                 "Confirm on Google Flights or United before booking.")
    return title, body


# ───────────────────────────── notifications ─────────────────────────────
def notify(title: str, body: str, click: str | None = None) -> None:
    sent = False
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
        # ntfy caps messages at 4096 bytes; split long digests.
        chunks, cur = [], ""
        for block in body.split("\n\n"):
            if len((cur + block).encode()) > 3800 and cur:
                chunks.append(cur)
                cur = ""
            cur += block + "\n\n"
        chunks.append(cur)
        for i, chunk in enumerate(chunks):
            t = title if len(chunks) == 1 else f"{title} ({i + 1}/{len(chunks)})"
            headers = {"Title": t.encode("utf-8"), "Priority": "high", "Tags": "airplane"}
            if click and i == 0:
                headers["Click"] = click
            req = urllib.request.Request(f"{server}/{topic}", data=chunk.strip().encode(),
                                         headers=headers, method="POST")
            urllib.request.urlopen(req, timeout=20).read()
        print(f"  sent ntfy push to topic ({len(chunks)} message(s))")
        sent = True

    if os.environ.get("SMTP_HOST") and os.environ.get("EMAIL_TO"):
        msg = EmailMessage()
        msg["Subject"] = title
        msg["From"] = os.environ.get("EMAIL_FROM") or os.environ["SMTP_USER"]
        msg["To"] = os.environ["EMAIL_TO"]
        msg.set_content(body)
        port = int(os.environ.get("SMTP_PORT", "465"))
        ctx = ssl.create_default_context()
        if port == 465:
            server = smtplib.SMTP_SSL(os.environ["SMTP_HOST"], port, context=ctx)
        else:
            server = smtplib.SMTP(os.environ["SMTP_HOST"], port)
            server.starttls(context=ctx)
        with server:
            server.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
            server.send_message(msg)
        print("  sent email")
        sent = True

    if not sent:
        print("  ! No notifier configured (set NTFY_TOPIC and/or SMTP_* + EMAIL_TO). Alert text:\n")
        print(title + "\n" + body)


# ───────────────────────────── main ─────────────────────────────
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(ROOT / "config.yaml"))
    ap.add_argument("--dry-run", action="store_true", help="print alerts; don't notify or save")
    ap.add_argument("--test-notify", action="store_true", help="send a test notification and exit")
    args = ap.parse_args(argv)
    cfg = load_config(Path(args.config))

    if args.test_notify:
        body = "If you can read this, notifications work. 🎉"
        key = os.environ.get("SERPAPI_KEY")
        if key:
            dep = date.today() + timedelta(days=60)
            sample = Offer("ORD", "KEF", "KEF", 0, "", dep.isoformat(),
                           (dep + timedelta(days=7)).isoformat(), None, None, "")
            try:
                q = serpapi_live(sample, key)
                got = f"${q.price:,.0f}" if q.price is not None else "no flights found"
                body += (f"\n\nLive price check works ✅\nChicago → Reykjavik, "
                         f"{sample.depart} to {sample.ret}: {got}")
            except Exception as e:  # noqa: BLE001
                body += f"\n\nLive price check FAILED ❌: {e}\nCheck the SERPAPI_KEY secret."
        else:
            body += "\n\nLive price check is off (no SERPAPI_KEY secret)."
        print(body)
        notify("✈️ Flight tracker test", body)
        return 0

    token = os.environ.get("TRAVELPAYOUTS_TOKEN")
    if not token:
        sys.exit("Set TRAVELPAYOUTS_TOKEN (free from travelpayouts.com → Profile → API token).")

    print(f"Scanning {', '.join(cfg['origins'])} for {len(months_in_window(cfg))} months…")
    hist = load_history()
    watched, anywhere = scan(cfg, token)
    alerts = evaluate(cfg, hist, watched, anywhere)

    # Summary of current cheapest fares per watched destination.
    for g in cfg["destinations"]:
        fares = [o for k, o in watched.items() if k.split("|")[1] == g["name"]]
        if fares:
            best = min(fares, key=lambda o: o.price)
            print(f"  {g['name']:<12} cheapest ${best.price:,.0f}  {best.origin}→{best.dest} "
                  f"{best.depart}–{best.ret} {best.airline}")
        else:
            print(f"  {g['name']:<12} no fares in the data this run")

    if alerts:
        alerts = live_check(cfg, hist, alerts, os.environ.get("SERPAPI_KEY"))
    if alerts:
        title, body = build_message(alerts, cfg)
        top = alerts[0]
        if args.dry_run:
            print("\n" + title + "\n" + body)
        else:
            notify(title, body, click=(top.live.url if top.live and top.live.url else "")
                   or google_flights_url(top.offer))
    else:
        print("  no alerts this run")

    if not args.dry_run:
        record(hist, watched, anywhere, alerts)
        save_history(hist)
    return 0


if __name__ == "__main__":
    sys.exit(main())
