#!/usr/bin/env python3
"""New World Briefing — live news fetcher.

Runs server-side (GitHub Actions, every 30 minutes). Pulls headlines from
top-company RSS feeds and market quotes from Yahoo Finance's chart endpoint,
then writes data/news.json and data/markets.json for the static site.
Standard library only. No API keys required for the base pipeline.

Optional upgrade: set FINNHUB_API_KEY (repo secret) to also pull Finnhub
general + company news into the Markets & Money board.
"""

import json
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
UA = {"User-Agent": "Mozilla/5.0 (compatible; NewWorldBriefing/1.0)"}

FEEDS = [
    # (source name, category, url)
    ("BBC World", "Top News", "https://feeds.bbci.co.uk/news/world/rss.xml"),
    ("NPR", "Top News", "https://feeds.npr.org/1001/rss.xml"),
    ("Wall Street Journal", "Top News", "https://feeds.a.dj.com/rss/RSSWorldNews.xml"),
    ("CNBC", "Markets & Money", "https://www.cnbc.com/id/100003114/device/rss/rss.html"),
    ("MarketWatch", "Markets & Money", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
    ("WIRED", "AI & Tech", "https://www.wired.com/feed/rss"),
    ("The Verge", "AI & Tech", "https://www.theverge.com/rss/index.xml"),
    ("MIT Technology Review", "AI & Tech", "https://www.technologyreview.com/feed/"),
]

SYMBOLS = [
    ("^DJI", "Dow Jones"),
    ("^GSPC", "S&P 500"),
    ("^IXIC", "Nasdaq"),
    ("NVDA", "NVIDIA"),
    ("AAPL", "Apple"),
    ("MSFT", "Microsoft"),
    ("TSLA", "Tesla"),
    ("BTC-USD", "Bitcoin"),
    ("GC=F", "Gold"),
    ("CL=F", "Crude Oil"),
]

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")
IMG_RE = re.compile(r'<img[^>]+src=["\']([^"\']+)["\']', re.I)
MRSS = {"m": "http://search.yahoo.com/mrss/", "a": "http://www.w3.org/2005/Atom"}


def upgrade_image_url(url):
    """Feed thumbs are often tiny (BBC RSS = 240px wide) and blur when the
    lead slot stretches them. Bump known CDN size segments to hi-res."""
    if not url:
        return url
    url = re.sub(
        r"(ichef\.bbci\.co\.uk/ace/(?:standard|ws)/)(\d+)(/)",
        lambda m: m.group(1) + ("976" if int(m.group(2)) < 976 else m.group(2)) + m.group(3),
        url,
    )
    url = re.sub(
        r"([?&](?:width|w)=)(\d+)",
        lambda m: m.group(1) + ("976" if int(m.group(2)) < 976 else m.group(2)),
        url,
    )
    return url


def find_image(node):
    """Best-effort image URL for a feed item; '' when none. Never raises."""
    try:
        for tag in ("m:content", "m:thumbnail"):
            for el in node.findall(tag, MRSS):
                url = (el.get("url") or "").strip()
                medium = (el.get("medium") or "").lower()
                etype = (el.get("type") or "").lower()
                if url and (medium in ("", "image") or etype.startswith("image")):
                    return upgrade_image_url(url)
        for el in node.findall("enclosure"):
            if (el.get("type") or "").lower().startswith("image") and el.get("url"):
                return upgrade_image_url(el.get("url").strip())
        for el in node.findall("a:link", MRSS):
            if el.get("rel") == "enclosure" and (el.get("type") or "").lower().startswith("image") and el.get("href"):
                return upgrade_image_url(el.get("href").strip())
        for tag in ("description", "summary", "content", "a:summary", "a:content"):
            el = node.find(tag, MRSS)
            if el is not None and el.text:
                m = IMG_RE.search(el.text)
                if m:
                    return upgrade_image_url(m.group(1).strip())
    except Exception:
        pass
    return ""


def clean(text, limit=280):
    if not text:
        return ""
    text = TAG_RE.sub(" ", text)
    text = WS_RE.sub(" ", text).strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0] + "…"
    return text


def fetch(url, timeout=25):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def parse_feed(xml_bytes, source, category, per_feed=8):
    items = []
    root = ET.fromstring(xml_bytes)
    # RSS 2.0: channel/item ; Atom: entry
    nodes = root.findall(".//item")
    if not nodes:
        ns = {"a": "http://www.w3.org/2005/Atom"}
        nodes = root.findall(".//a:entry", ns)
    for node in nodes[:per_feed]:
        def find(*tags):
            ns = {"a": "http://www.w3.org/2005/Atom"}
            for t in tags:
                for cand in (t, "a:" + t):
                    el = node.find(cand, ns)
                    if el is not None and el.text:
                        return el.text.strip()
            return ""
        title = clean(find("title"), 200)
        link = find("link")
        if not link:  # Atom link href
            el = node.find("a:link", {"a": "http://www.w3.org/2005/Atom"})
            if el is not None:
                link = el.get("href", "")
        summary = clean(find("description", "summary", "content"))
        raw_date = find("pubDate", "published", "updated", "date")
        ts = None
        if raw_date:
            try:
                ts = parsedate_to_datetime(raw_date)
            except Exception:
                try:
                    ts = datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
                except Exception:
                    ts = None
        if ts is not None and ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        if title and link:
            items.append({
                "title": title,
                "link": link,
                "summary": summary,
                "image": find_image(node),
                "source": source,
                "category": category,
                "published": ts.isoformat() if ts else None,
                "ts": ts.timestamp() if ts else 0,
            })
    return items


def fetch_news():
    all_items, errors = [], []
    for source, category, url in FEEDS:
        try:
            got = parse_feed(fetch(url), source, category)
            all_items.extend(got)
            print(f"ok  {source}: {len(got)} items")
        except Exception as e:
            errors.append(f"{source}: {e}")
            print(f"ERR {source}: {e}", file=sys.stderr)
    # Optional Finnhub upgrade (needs FINNHUB_API_KEY secret)
    key = os.environ.get("FINNHUB_API_KEY", "").strip()
    if key:
        try:
            url = "https://finnhub.io/api/v1/news?category=general&token=" + urllib.parse.quote(key)
            rows = json.loads(fetch(url))
            for row in rows[:10]:
                ts = row.get("datetime")
                all_items.append({
                    "title": clean(row.get("headline", ""), 200),
                    "link": row.get("url", ""),
                    "summary": clean(row.get("summary", "")),
                    "image": upgrade_image_url((row.get("image") or "").strip()),
                    "source": "Finnhub · " + (row.get("source") or "Wire"),
                    "category": "Markets & Money",
                    "published": datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts else None,
                    "ts": ts or 0,
                })
            print(f"ok  Finnhub: {min(len(rows), 10)} items")
        except Exception as e:
            errors.append(f"Finnhub: {e}")
            print(f"ERR Finnhub: {e}", file=sys.stderr)
    # Dedupe by link, newest first, cap per category
    seen, deduped = set(), []
    for it in sorted(all_items, key=lambda x: x["ts"], reverse=True):
        if it["link"] in seen:
            continue
        seen.add(it["link"])
        deduped.append(it)
    boards = {}
    for it in deduped:
        boards.setdefault(it["category"], [])
        if len(boards[it["category"]]) < 12:
            it2 = {k: v for k, v in it.items() if k != "ts"}
            boards[it["category"]].append(it2)
    return boards, errors


def fetch_markets():
    quotes = []
    for symbol, name in SYMBOLS:
        try:
            q = urllib.parse.quote(symbol, safe="")
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{q}?range=1d&interval=15m"
            data = json.loads(fetch(url))
            meta = data["chart"]["result"][0]["meta"]
            price = meta.get("regularMarketPrice")
            prev = meta.get("chartPreviousClose") or meta.get("previousClose")
            change = (price - prev) if (price is not None and prev) else None
            pct = (change / prev * 100) if (change is not None and prev) else None
            quotes.append({
                "symbol": symbol,
                "name": name,
                "price": price,
                "change": round(change, 2) if change is not None else None,
                "change_pct": round(pct, 2) if pct is not None else None,
                "currency": meta.get("currency", "USD"),
            })
            print(f"ok  {symbol}: {price} ({pct:+.2f}%)" if pct is not None else f"ok  {symbol}: {price}")
        except Exception as e:
            print(f"ERR {symbol}: {e}", file=sys.stderr)
    return quotes


def main():
    os.makedirs(DATA, exist_ok=True)
    now = datetime.now(timezone.utc).isoformat()
    boards, errors = fetch_news()
    if boards:
        with open(os.path.join(DATA, "news.json"), "w") as f:
            json.dump({"generated_at": now, "boards": boards, "errors": errors}, f, indent=1)
        print("wrote data/news.json")
    else:
        print("no news fetched; keeping previous data/news.json", file=sys.stderr)
    quotes = fetch_markets()
    if quotes:
        with open(os.path.join(DATA, "markets.json"), "w") as f:
            json.dump({"generated_at": now, "quotes": quotes}, f, indent=1)
        print("wrote data/markets.json")
    else:
        print("no quotes fetched; keeping previous data/markets.json", file=sys.stderr)


if __name__ == "__main__":
    main()
