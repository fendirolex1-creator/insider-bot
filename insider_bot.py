"""
Nordic insider bot (Sweden)
Reads Finansinspektionen's PDMR transactions register (Insynsregistret)
and sends Telegram alerts when executives/board members BUY (or sell big)
shares in their own company. Highlights "cluster buys" (several insiders
buying the same company within a few days).

Source: Finansinspektionen (FI), free to use with attribution.
"""

import csv
import gzip
import io
import json
import os
import sys
import time
import urllib.parse
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

# ---------------- SETTINGS (safe to change) ----------------
MIN_BUY_SEK = 250_000        # alert on buys worth at least this (in SEK)
ALERT_SELLS = True           # also alert on big sells
MIN_SELL_SEK = 5_000_000     # ...but only if worth at least this
SKIP_OPTION_PROGRAMMES = True  # ignore trades linked to share/option programmes
CLUSTER_DAYS = 14            # look back this many days for cluster buys
CLUSTER_MIN_PEOPLE = 2       # 2+ different insiders buying = cluster
NEWS_DAYS = 7                # add news headlines from the last N days
NEWS_MAX = 3                 # max headlines per alert
# rough FX rates to SEK (only used for the size filter)
FX_TO_SEK = {"SEK": 1, "EUR": 11.5, "USD": 10.5, "NOK": 1.0, "DKK": 1.55,
             "GBP": 13.5, "CHF": 12.0}
# -----------------------------------------------------------

TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TG_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
TEST_MODE = os.environ.get("TEST_MODE", "false").lower() == "true"
STATE_FILE = "state.json"

FI_URL = ("https://marknadssok.fi.se/Publiceringsklient/en-GB/Search/Search?"
          "SearchFunctionType=Insyn&Utgivare=&PersonILedandeSt%C3%A4llningNamn="
          "&Transaktionsdatum.From=&Transaktionsdatum.To="
          "&Publiceringsdatum.From={frm}&Publiceringsdatum.To={to}&button=export")

BUY_WORDS = ("acquisition", "förvärv", "subscription", "teckning", "purchase", "köp")
SELL_WORDS = ("disposal", "avyttring", "sale", "försäljning")
TOP_ROLES = ("ceo", "verkställande direktör", "vd", "chief executive",
             "cfo", "chief financial", "chair", "ordförande", "founder", "grundare")


# ---------------- helpers ----------------
def telegram(method, **params):
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def send(text):
    try:
        telegram("sendMessage", chat_id=TG_CHAT, text=text[:4000], parse_mode="HTML",
                 disable_web_page_preview="true")
    except urllib.error.HTTPError as e:
        reason = e.read().decode(errors="replace")
        print("Telegram said:", reason)
        if "chat not found" in reason.lower():
            raise SystemExit("Telegram: chat not found -> open your insider bot in Telegram, "
                             "press Start, and check TELEGRAM_CHAT_ID")
        if "unauthorized" in reason.lower() or e.code == 401:
            raise SystemExit("Telegram: wrong TELEGRAM_TOKEN secret")
        # formatting problem -> send as plain text instead
        plain = re.sub(r"<[^>]+>", "", text).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        telegram("sendMessage", chat_id=TG_CHAT, text=plain[:4000], disable_web_page_preview="true")


def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def num(v):
    try:
        return float((v or "").replace("\xa0", "").replace(" ", "").replace(",", "."))
    except ValueError:
        return None


def fmt_sek(v):
    if v >= 1_000_000:
        return f"{v/1_000_000:.1f}M SEK"
    return f"{v/1000:.0f}k SEK"


def load_state():
    try:
        with open(STATE_FILE) as f:
            s = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        s = {}
    s.setdefault("sent", {})
    s.setdefault("buys", [])      # recent buys, for cluster detection
    s.setdefault("clusters", {})  # company -> time of last cluster alert
    return s


def save_state(s):
    now = time.time()
    s["sent"] = {k: v for k, v in s["sent"].items() if v > now - 30 * 86400}
    s["buys"] = [b for b in s["buys"] if b["t"] > now - CLUSTER_DAYS * 86400]
    s["clusters"] = {k: v for k, v in s["clusters"].items() if v > now - CLUSTER_DAYS * 86400}
    with open(STATE_FILE, "w") as f:
        json.dump(s, f, indent=1, ensure_ascii=False)


# ---------------- download + parse ----------------
def download_rows():
    today = datetime.now(timezone.utc).date()
    url = FI_URL.format(frm=(today - timedelta(days=2)).isoformat(), to=today.isoformat())
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (insider-alert-bot)", "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read()
        if r.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    # FI exports UTF-16; fall back to UTF-8 just in case
    for enc in ("utf-16", "utf-16-le", "utf-8-sig", "latin-1"):
        try:
            text = raw.decode(enc)
            if ";" in text[:500]:
                break
        except UnicodeDecodeError:
            continue
    reader = csv.reader(io.StringIO(text), delimiter=";", quotechar='"')
    rows = list(reader)
    if not rows:
        return []
    header = [h.strip().lstrip("﻿") for h in rows[0]]
    return [dict(zip(header, r)) for r in rows[1:] if len(r) >= len(header) - 2]


def col(row, *names):
    for n in names:
        if n in row and row[n] is not None:
            return row[n].strip()
    return ""


def parse(row):
    nature = col(row, "Nature of transaction", "Karaktär").lower()
    qty = num(col(row, "Volume", "Volym"))
    price = num(col(row, "Price", "Pris"))
    cur = col(row, "Currency", "Valuta").upper() or "SEK"
    return {
        "published": col(row, "Publication date", "Publiceringsdatum"),
        "issuer": col(row, "Issuer", "Emittent"),
        "person": col(row, "Person discharging managerial responsibilities", "Person i ledande ställning"),
        "position": col(row, "Position", "Befattning"),
        "related": col(row, "Closely associated", "Närstående").lower() in ("yes", "ja", "true"),
        "amendment": col(row, "Amendment", "Korrigering").lower() in ("yes", "ja", "true"),
        "option": col(row, "Linked to share option programme", "Är kopplad till aktieprogram").lower() in ("yes", "ja", "true"),
        "nature": nature,
        "instrument": col(row, "Instrument name", "Instrumentnamn"),
        "itype": col(row, "Intrument type", "Instrument type", "Instrumenttyp"),
        "isin": col(row, "ISIN"),
        "date": col(row, "Transaction date", "Transaktionsdatum")[:10],
        "qty": qty, "price": price, "currency": cur,
        "venue": col(row, "Trading venue", "Handelsplats"),
        "status": col(row, "Status").lower(),
    }


def merge_trades(trades):
    """One person often reports many small fills - add them together."""
    merged = {}
    for t in trades:
        key = (t["issuer"], t["person"], t["date"], t["nature"], t["isin"], t["currency"])
        m = merged.get(key)
        if not m:
            merged[key] = dict(t, value=t["qty"] * t["price"], fills=1)
        else:
            m["qty"] += t["qty"]
            m["value"] += t["qty"] * t["price"]
            m["fills"] += 1
    for m in merged.values():
        m["price"] = m["value"] / m["qty"] if m["qty"] else m["price"]
        m["value_sek"] = m["value"] * FX_TO_SEK.get(m["currency"], 1)
    return list(merged.values())


# ---------------- news ----------------
_news_cache = {}


def clean_company(name):
    n = re.sub(r"\(publ\)", "", name, flags=re.I)
    n = re.sub(r"\b(AB|ASA|Oyj|A/S|AS|plc|Ltd|Holding|Group)\b\.?", "", n, flags=re.I)
    return re.sub(r"\s+", " ", n).strip(" ,.-") or name


def company_news(issuer):
    """Latest headlines about the company from Google News (Swedish + English sources)."""
    if issuer in _news_cache:
        return _news_cache[issuer]
    name = clean_company(issuer)
    query = f'"{name}"' + (" aktie" if len(name) < 4 else "") + f" when:{NEWS_DAYS}d"
    items, seen = [], set()
    for hl, gl, ceid in [("sv", "SE", "SE:sv"), ("en-US", "SE", "SE:en")]:
        url = ("https://news.google.com/rss/search?" +
               urllib.parse.urlencode({"q": query, "hl": hl, "gl": gl, "ceid": ceid}))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as r:
                root = ET.fromstring(r.read())
        except Exception:
            continue
        for it in root.iter("item"):
            title = (it.findtext("title") or "").strip()
            source = (it.findtext("source") or "").strip()
            if source and title.endswith(" - " + source):
                title = title[: -len(source) - 3]
            key = title.lower()[:60]
            if not title or key in seen:
                continue
            seen.add(key)
            try:
                when = parsedate_to_datetime(it.findtext("pubDate"))
            except Exception:
                when = None
            items.append({"title": title, "source": source, "link": it.findtext("link") or "",
                          "when": when})
        time.sleep(1)
    items.sort(key=lambda x: x["when"] or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    _news_cache[issuer] = items[:NEWS_MAX]
    return _news_cache[issuer]


def news_lines(issuer):
    news = company_news(issuer)
    if not news:
        return ["", f"📰 No news found about this company in the last {NEWS_DAYS} days"]
    lines = ["", f"📰 <b>Recent news ({NEWS_DAYS} days)</b>"]
    for n in news:
        day = n["when"].strftime("%d %b") if n["when"] else ""
        meta = " · ".join(x for x in [esc(n["source"]), day] if x)
        lines.append(f'• <a href="{esc(n["link"])}">{esc(n["title"])}</a>' + (f" ({meta})" if meta else ""))
    return lines


# ---------------- messages ----------------
def role_line(t):
    role = t["position"] or "Insider"
    star = " ⭐" if any(r in role.lower() for r in TOP_ROLES) else ""
    rel = " (closely related person)" if t["related"] else ""
    return f"👤 {esc(t['person'])}{rel}\n💼 {esc(role)}{star}"


def trade_message(t, kind):
    head = "🟢 <b>INSIDER BUY</b>" if kind == "buy" else "🔴 <b>BIG INSIDER SELL</b>"
    lines = [f"{head} – 🇸🇪 Sweden", "",
             f"🏢 <b>{esc(t['issuer'])}</b>",
             f"🎫 Stock: <b>{esc(t['instrument'])}</b>" + (f" on {esc(t['venue'])}" if t['venue'] else ""),
             f"🔢 ISIN: {esc(t['isin'])}", "",
             role_line(t), "",
             f"💰 {t['nature'].capitalize()}: <b>{t['qty']:,.0f} shares</b> @ {t['price']:,.2f} {t['currency']}",
             f"💵 Total: <b>{t['value']:,.0f} {t['currency']}</b>"
             + (f" (~{fmt_sek(t['value_sek'])})" if t['currency'] != "SEK" else ""),
             f"📅 Traded {t['date']} · published {t['published'][:16]}"]
    if t["fills"] > 1:
        lines.append(f"🧩 Combined from {t['fills']} reported trades")
    if t["amendment"]:
        lines.append("⚠️ This is a correction of an earlier report")
    lines += news_lines(t["issuer"])
    lines += ["", ("Why it matters: insiders buy with their own money – often a sign they think "
                   "the shares are undervalued." if kind == "buy" else
                   "Note: insiders sell for many reasons (taxes, a house, diversifying) – "
                   "sells are a weaker signal than buys."),
              "", "<i>Source: Finansinspektionen, PDMR transactions register</i>"]
    return "\n".join(lines)


def cluster_message(issuer, buys):
    people = {}
    for b in buys:
        p = people.setdefault(b["person"], {"value": 0, "role": b["position"]})
        p["value"] += b["value_sek"]
    total = sum(p["value"] for p in people.values())
    lines = ["🔥 <b>CLUSTER BUY</b> – 🇸🇪 Sweden", "",
             f"🏢 <b>{esc(issuer)}</b>",
             f"🎫 Stock: <b>{esc(buys[-1]['instrument'])}</b>", "",
             f"<b>{len(people)} different insiders</b> bought in the last {CLUSTER_DAYS} days:"]
    for name, p in sorted(people.items(), key=lambda x: -x[1]["value"]):
        lines.append(f"• {esc(name)} ({esc(p['role'] or 'insider')}) – ~{fmt_sek(p['value'])}")
    lines += [f"\n💵 Together: ~<b>{fmt_sek(total)}</b>"]
    lines += news_lines(issuer)
    lines += ["",
              "Why it matters: several insiders buying at the same time is one of the "
              "stronger insider signals.", "",
              "<i>Source: Finansinspektionen, PDMR transactions register</i>"]
    return "\n".join(lines)


# ---------------- main ----------------
def main():
    if not (TG_TOKEN and TG_CHAT):
        sys.exit("Missing TELEGRAM_TOKEN or TELEGRAM_CHAT_ID")
    s = load_state()
    first_run = not s["sent"]
    buys_sent = sells_sent = clusters_sent = 0
    error = None

    try:
        rows = download_rows()
        trades = []
        for r in rows:
            t = parse(r)
            if not t["issuer"] or not t["qty"] or not t["price"]:
                continue
            if t["status"] and t["status"] not in ("current", "aktuell"):
                continue
            if SKIP_OPTION_PROGRAMMES and t["option"]:
                continue
            if "share" not in t["itype"].lower() and "aktie" not in t["itype"].lower():
                continue  # only real shares, not options/bonds
            trades.append(t)

        for t in merge_trades(trades):
            key = f"{t['issuer']}|{t['person']}|{t['date']}|{t['nature']}|{round(t['qty'])}"
            if key in s["sent"]:
                continue
            s["sent"][key] = time.time()
            is_buy = any(w in t["nature"] for w in BUY_WORDS)
            is_sell = any(w in t["nature"] for w in SELL_WORDS)

            if is_buy:
                s["buys"].append({"issuer": t["issuer"], "person": t["person"],
                                  "position": t["position"], "instrument": t["instrument"],
                                  "value_sek": t["value_sek"], "t": time.time()})
            if first_run:
                continue
            if is_buy and t["value_sek"] >= MIN_BUY_SEK:
                send(trade_message(t, "buy"))
                buys_sent += 1
            elif is_sell and ALERT_SELLS and t["value_sek"] >= MIN_SELL_SEK:
                send(trade_message(t, "sell"))
                sells_sent += 1

        # cluster buys
        if not first_run:
            by_company = {}
            for b in s["buys"]:
                by_company.setdefault(b["issuer"], []).append(b)
            for issuer, buys in by_company.items():
                if len({b["person"] for b in buys}) >= CLUSTER_MIN_PEOPLE and issuer not in s["clusters"]:
                    if sum(b["value_sek"] for b in buys) >= MIN_BUY_SEK:
                        send(cluster_message(issuer, buys))
                        s["clusters"][issuer] = time.time()
                        clusters_sent += 1
        found = len(rows)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        print("FI problem:", error)
        found = 0

    save_state(s)
    if TEST_MODE:
        send(("✅ Insider bot test OK\n" if not error else "⚠️ Insider bot test – problem\n")
             + f"Rows read from FI (last 2 days): {found}\n"
             + f"First run (learning, no alerts): {'yes' if first_run else 'no'}\n"
             + f"Buy alerts: {buys_sent}\nSell alerts: {sells_sent}\nCluster alerts: {clusters_sent}\n"
             + (f"Error: {esc(error)[:500]}" if error else "FI register working."))
    print(f"rows={found} buys={buys_sent} sells={sells_sent} clusters={clusters_sent} error={error}")
    if error and not TEST_MODE:
        sys.exit(error)


if __name__ == "__main__":
    main()
