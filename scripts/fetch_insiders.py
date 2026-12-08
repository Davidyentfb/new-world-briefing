#!/usr/bin/env python3
"""New World Briefing — insider trades fetcher.

Pulls recent Form 4 filings from SEC EDGAR (public, free, no key) and writes
data/insiders.json for the static site: open-market purchases (transaction
code "P") by company insiders — CEOs, officers, directors — ranked by
transaction value. Standard library only.

Sources:
  - EDGAR full-text search: https://efts.sec.gov/LATEST/search-index
  - Ownership XML: https://www.sec.gov/Archives/edgar/data/<cik>/<adsh>/<file>
SEC asks for a declared User-Agent and max 10 requests/second; we stay
well under that with a 0.2s pause between filing fetches.
"""

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
UA = {"User-Agent": "NewWorldBriefing/1.0 (contact: services@djbey.com)"}

EFTS = "https://efts.sec.gov/LATEST/search-index"
DAYS_BACK = 7
MAX_FILINGS = 300  # EFTS returns 100 per page; paginate to cover the week
KEEP = 12
TICKER_RE = re.compile(r"\(([A-Z]{1,5})\)")


def fetch(url, timeout=25, retries=1):
    """GET with one retry on transient 5xx (SEC occasionally 502s)."""
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code not in (502, 503, 504) or attempt == retries:
                raise
            time.sleep(1)
        except Exception as e:
            last = e
            if attempt == retries:
                raise
            time.sleep(1)
    raise last


def search_form4(start, end):
    """Recent Form 4 filings from EDGAR full-text search, paginated."""
    hits = []
    for offset in range(0, MAX_FILINGS, 100):
        params = {
            "q": '"4"',
            "dateRange": "custom",
            "startdt": start.strftime("%Y-%m-%d"),
            "enddt": end.strftime("%Y-%m-%d"),
            "forms": "4",
            "from": str(offset),
            "size": "100",
        }
        url = EFTS + "?" + urllib.parse.urlencode(params)
        data = json.loads(fetch(url))
        page = data.get("hits", {}).get("hits", [])
        if not page:
            break
        for h in page:
            src = h.get("_source", {})
            adsh = src.get("adsh", "")
            _id = h.get("_id", "")
            filename = _id.split(":", 1)[1] if ":" in _id else ""
            if not adsh or not filename.lower().endswith(".xml"):
                continue
            hits.append({
                "adsh": adsh,
                "filename": filename,
                "file_date": src.get("file_date", ""),
                "ciks": src.get("ciks", []),
                "display_names": src.get("display_names", []),
            })
        if len(page) < 100:
            break
    return hits


def proper(name):
    """EDGAR stores names in ALL CAPS; render them in title case, keeping
    LP/LLC suffixes capitalized. Mixed-case names pass through untouched."""
    name = (name or "").strip()
    if name and name == name.upper():
        name = name.title()
        for suffix, fixed in ((" Lp", " LP"), (" Llc", " LLC")):
            if name.endswith(suffix):
                name = name[: -len(suffix)] + fixed
    return name


def issuer_cik(hit):
    """CIK of the issuing company: the entry whose display name carries a
    ticker, else the last CIK. (The accession prefix is often the filing
    agent's CIK, not the issuer's, so it cannot be used for the path.)"""
    names = hit.get("display_names", []) or []
    ciks = hit.get("ciks", []) or []
    for i, dn in enumerate(names):
        if i < len(ciks) and TICKER_RE.search(dn or ""):
            return str(int(ciks[i]))
    if ciks:
        return str(int(ciks[-1]))
    return str(int(hit["adsh"].split("-")[0]))


def parse_filing(hit):
    """Fetch one Form 4 ownership XML; return purchase rows (code P)."""
    adsh = hit["adsh"]
    cik = issuer_cik(hit)
    adsh_nodash = adsh.replace("-", "")
    xml_url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh_nodash}/{hit['filename']}"
    index_url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{adsh_nodash}/{adsh}-index.html"
    try:
        root = ET.fromstring(fetch(xml_url))
    except Exception as e:
        print(f"  skip {adsh}: {e}", file=sys.stderr)
        return []
    ns = lambda t: root.find(t)  # Form 4 XML has no namespace

    issuer = ns("issuer")
    issuer_name = ""
    ticker = ""
    if issuer is not None:
        name_el = issuer.find("issuerName")
        sym_el = issuer.find("issuerTradingSymbol")
        issuer_name = (name_el.text or "").strip() if name_el is not None else ""
        ticker = (sym_el.text or "").strip() if sym_el is not None else ""
    if not ticker:
        for dn in hit["display_names"]:
            m = TICKER_RE.search(dn or "")
            if m:
                ticker = m.group(1)
                break
    if not issuer_name:
        for dn in hit["display_names"]:
            if "(" in (dn or ""):
                issuer_name = dn.split("(")[0].strip().title()
                break
    issuer_name = proper(issuer_name)

    owner = ns("reportingOwner")
    owner_name = ""
    role = "Insider"
    if owner is not None:
        oid = owner.find("reportingOwnerId")
        if oid is not None and oid.find("rptOwnerName") is not None:
            owner_name = (oid.find("rptOwnerName").text or "").strip()
        rel = owner.find("reportingOwnerRelationship")
        if rel is not None:
            def flag(tag):
                el = rel.find(tag)
                return el is not None and (el.text or "").strip().lower() in ("1", "true")
            title_el = rel.find("officerTitle")
            title = (title_el.text or "").strip() if title_el is not None else ""
            if flag("isOfficer") and title:
                role = title
            elif flag("isOfficer"):
                role = "Officer"
            elif flag("isDirector"):
                role = "Director"
            elif flag("isTenPercentOwner"):
                role = "10% Owner"

    rows = []
    table = ns("nonDerivativeTable")
    if table is None:
        return []
    for txn in table.findall("nonDerivativeTransaction"):
        # Form 4 values sit in <value> children, amounts under <transactionAmounts>
        def val(el):
            if el is None:
                return ""
            v = el.find("value")
            if v is not None and v.text:
                return v.text.strip()
            return (el.text or "").strip()
        def txt(path):
            el = txn.find(path)
            return val(el)
        code = txt("transactionCoding/transactionCode")
        if code != "P":  # open-market purchase only
            continue
        try:
            shares = float(txt("transactionAmounts/transactionShares").replace(",", ""))
            price = float(txt("transactionAmounts/transactionPricePerShare").replace(",", ""))
        except ValueError:
            continue
        if shares <= 0 or price <= 0:
            continue
        rows.append({
            "insider": proper(owner_name),
            "role": role,
            "company": issuer_name,
            "ticker": ticker,
            "shares": int(shares) if shares == int(shares) else shares,
            "price": round(price, 2),
            "value": round(shares * price, 2),
            "date": txt("transactionDate"),
            "filed": hit["file_date"],
            "link": index_url,
        })
    return rows


def main():
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=DAYS_BACK)
    print(f"searching Form 4 filings {start.date()} .. {end.date()}")
    hits = search_form4(start, end)
    print(f"found {len(hits)} filings")
    all_rows, seen = [], set()
    for i, hit in enumerate(hits):
        try:
            rows = parse_filing(hit)
        except Exception as e:
            print(f"  skip {hit['adsh']}: {e}", file=sys.stderr)
            rows = []
        for r in rows:
            key = (r["insider"], r["ticker"], r["date"], r["shares"])
            if key in seen:
                continue
            seen.add(key)
            all_rows.append(r)
        if i < len(hits) - 1:
            time.sleep(0.2)
        if (i + 1) % 20 == 0:
            print(f"  parsed {i + 1}/{len(hits)} — {len(all_rows)} buys so far")
    all_rows.sort(key=lambda r: r["value"], reverse=True)
    # Keep only trades inside the window with a listed ticker: late filings
    # can surface months-old transactions, and unlisted issuers have no
    # symbol to show.
    window_start = start.strftime("%Y-%m-%d")
    all_rows = [r for r in all_rows if r["date"] >= window_start and r["ticker"]]
    # Aggregate repeat buys by the same insider in the same company so one
    # person's week of purchases reads as one line, ranked by total value.
    grouped = {}
    for r in all_rows:
        key = (r["insider"], r["ticker"])
        g = grouped.setdefault(key, {
            "insider": r["insider"], "role": r["role"], "company": r["company"],
            "ticker": r["ticker"], "shares": 0, "value": 0.0,
            "date": r["date"], "filed": r["filed"], "link": r["link"], "buys": 0,
        })
        g["shares"] += r["shares"]
        g["value"] += r["value"]
        g["buys"] += 1
        if r["date"] > g["date"]:
            g["date"] = r["date"]
            g["link"] = r["link"]
    items = []
    for g in sorted(grouped.values(), key=lambda x: x["value"], reverse=True)[:KEEP]:
        avg = g["value"] / g["shares"] if g["shares"] else 0
        items.append({
            "insider": g["insider"], "role": g["role"], "company": g["company"],
            "ticker": g["ticker"], "shares": g["shares"],
            "price": round(avg, 2), "value": round(g["value"], 2),
            "date": g["date"], "filed": g["filed"], "link": g["link"],
            "buys": g["buys"],
        })
    print(f"kept top {len(items)} insider buys by total value")
    for it in items:
        print(f"  {it['insider']} ({it['role']}) — {it['ticker']} "
              f"{it['shares']:,} sh @ ${it['price']:,} = ${it['value']:,.0f} on {it['date']} ({it['buys']} buys)")
    os.makedirs(DATA, exist_ok=True)
    with open(os.path.join(DATA, "insiders.json"), "w") as f:
        json.dump({
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": "SEC EDGAR Form 4 filings (open-market purchases, last 7 days)",
            "items": items,
        }, f, indent=1)
    print("wrote data/insiders.json")


if __name__ == "__main__":
    main()
