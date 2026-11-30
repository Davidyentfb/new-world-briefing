# New World Briefing

The official site of **New World Briefing** — the Clubhouse briefing house that
reads the world early and says it plainly. Live rooms run 10:00 p.m.–2:00 a.m. ET.

## How the live news works

GitHub Pages serves static files, so the news is refreshed server-side:

1. A GitHub Actions workflow (`.github/workflows/update-news.yml`) runs every
   30 minutes.
2. `scripts/fetch_news.py` pulls headlines from top-company feeds — BBC World,
   NPR, the Wall Street Journal, CNBC, MarketWatch, WIRED, The Verge, and MIT
   Technology Review — and market quotes (Dow, S&P 500, Nasdaq, NVIDIA, Apple,
   Microsoft, Tesla, Bitcoin, gold, oil) from Yahoo Finance.
3. The script writes `data/news.json` and `data/markets.json`, commits them,
   and the page reads those files. No API keys are exposed in the browser.

## Optional API upgrade

Add a `FINNHUB_API_KEY` repository secret (Settings → Secrets and variables →
Actions) and the fetcher will also pull Finnhub wire and company news into the
Markets & Money board. No code change needed.

## House standard

Every claim in the room is labelled **VERIFIED**, **REPORTED**, or
**CLAIM–ALLEGATION**. Headlines on this page are wire reports from the named
sources and link to the original story.
