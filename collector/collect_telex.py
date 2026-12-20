#!/usr/bin/env python3
"""Collect Telex RSS items into three CSV tables.

Tables (in data/):
  telex.hu.csv        one row per article, sorted by published_at.
  r_telex.csv         posting queue/state for r/telex (all articles).
  r_hungariannews.csv posting queue/state for r/hungariannews (English only).

Subreddit table columns: telex_url, inserted_at, reddit_url, posted_at,
post_error_count, last_error.

Deduplication key is the canonical article URL. If an article title changes
in the feed, the stored title is updated so the freshest title is used when
posting. Posting state (reddit_url etc.) is preserved across runs.

Retention: articles published more than RETENTION_DAYS ago are removed
from all tables, whether or not they were posted to Reddit. Articles
with a missing/unparseable published_at, or one before 2020 (Telex
launched in autumn 2020, so such a date must be wrong), are kept in the
main table for manual review, logged as invalid_published_at, and kept
out of the subreddit posting queues so they cannot be posted.
"""
import argparse
import csv
import fcntl
import json
import os
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

FEEDS = [
    {
        "name": "rss",
        # Main feed contains everything (Hungarian, English, kozlemenyek);
        # English articles are recognised by their english/ URL prefix.
        # Plain feed returns the latest 50 articles, plenty for hourly runs.
        "url": "https://telex.hu/rss",
    },
]
BASE = Path(__file__).resolve().parent
FILES = Path(os.environ.get("TELEX_DATA_DIR", BASE / "data"))
MAIN_TABLE = FILES / "telex.hu.csv"
LEGACY_TABLE = FILES / "telex-cikkek.csv"
SUB_TABLES = {
    "r/telex": FILES / "r_telex.csv",
    "r/hungariannews": FILES / "r_hungariannews.csv",
}
LOG = Path(os.environ.get("TELEX_LOG", BASE / "collector.log"))
LOCK = Path(os.environ.get("TELEX_LOCK", BASE / ".collector.lock"))
TZ = ZoneInfo("Europe/Budapest")
RETENTION_DAYS = 365
MIN_PUBLISHED_AT = datetime(2020, 1, 1, tzinfo=TZ)
MAIN_FIELDS = [
    "published_at",
    "telex_url",
    "title",
    "first_seen_at",
    "title_updated_at",
]
SUB_FIELDS = [
    "telex_url",
    "inserted_at",
    "reddit_url",
    "posted_at",
    "post_error_count",
    "last_error",
]


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def canonical_url(raw: str) -> str:
    raw = (raw or "").strip()
    parts = urllib.parse.urlsplit(raw)
    query = [
        (k, v)
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in {"fbclid", "gclid"}
    ]
    path = (parts.path or raw).rstrip("/").lstrip("/")
    qs = urllib.parse.urlencode(query)
    return f"{path}?{qs}" if qs else path


def is_english(url: str) -> bool:
    """English articles live under the english/ path prefix."""
    return url.split("?", 1)[0].split("/", 1)[0] == "english"


def normalize_reddit_url(raw: str, subreddit: str) -> str:
    """Store reddit_url relative to the subreddit, e.g. comments/1xdh2rk/."""
    value = (raw or "").strip()
    for prefix in (
        f"https://www.reddit.com/{subreddit}/",
        f"https://old.reddit.com/{subreddit}/",
        f"https://reddit.com/{subreddit}/",
        f"www.reddit.com/{subreddit}/",
        f"/{subreddit}/",
        f"{subreddit}/",
    ):
        if value.startswith(prefix):
            return value[len(prefix):]
    return value.lstrip("/")


def parse_pubdate(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
        return dt.astimezone(TZ).isoformat(timespec="seconds")
    except Exception:
        return raw


def fetch_feed(url: str) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Szaniszlo-TelexCollector/1.0 (+Reddit link collection for moderator)",
            "Accept": "application/rss+xml, application/xml, text/xml",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read()


def parse_items(xml_bytes: bytes):
    root = ET.fromstring(xml_bytes)
    items = []
    for item in root.iter("item"):
        title = (item.findtext("title", default="") or "").strip()
        link = (item.findtext("link", default="") or "").strip()
        if not title or not link:
            continue
        items.append(
            {
                "telex_url": canonical_url(link),
                "title": " ".join(title.split()),
                "published_at": parse_pubdate(item.findtext("pubDate", default="")),
            }
        )
    return items


def read_csv(path):
    if not path.exists():
        return []
    with path.open(newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def write_csv(path, fields, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, path)


def load_tables():
    """Return (main_rows dict, sub_rows dict-of-dicts), migrating legacy table."""
    main = {}
    subs = {name: {} for name in SUB_TABLES}
    if MAIN_TABLE.exists():
        for row in read_csv(MAIN_TABLE):
            url = canonical_url(row.get("telex_url") or row.get("url", ""))
            if url:
                clean = {f: row.get(f, "") or "" for f in MAIN_FIELDS}
                clean["telex_url"] = url
                main[url] = clean
        for name, path in SUB_TABLES.items():
            for row in read_csv(path):
                url = canonical_url(row.get("telex_url", ""))
                if url:
                    clean = {f: row.get(f, "") or "" for f in SUB_FIELDS}
                    clean["telex_url"] = url
                    clean["reddit_url"] = normalize_reddit_url(clean["reddit_url"], name)
                    if not clean["post_error_count"]:
                        clean["post_error_count"] = "0"
                    subs[name][url] = clean
    elif LEGACY_TABLE.exists():
        for row in read_csv(LEGACY_TABLE):
            url = canonical_url(row.get("url", ""))
            if not url:
                continue
            main[url] = {
                "telex_url": url,
                "title": row.get("title", ""),
                "published_at": row.get("published_at", ""),
                "first_seen_at": row.get("first_seen_at", ""),
                "title_updated_at": row.get("title_updated_at", ""),
            }
            inserted = row.get("first_seen_at", "")
            subs["r/telex"][url] = {
                "telex_url": url,
                "inserted_at": inserted,
                "reddit_url": normalize_reddit_url(row.get("r/telex", "") or "", "r/telex"),
                "posted_at": "",
                "post_error_count": "0",
                "last_error": "",
            }
            if is_english(url):
                subs["r/hungariannews"][url] = {
                    "telex_url": url,
                    "inserted_at": inserted,
                    "reddit_url": normalize_reddit_url(row.get("r/hungariannews", "") or "", "r/hungariannews"),
                    "posted_at": "",
                    "post_error_count": "0",
                    "last_error": "",
                }
    return main, subs


def save_tables(main, subs):
    # telex.hu.csv is always sorted by published_at ascending (ties broken
    # by URL for a stable order), so new articles land at the bottom. Rows
    # with an invalid published_at go first, where they are easy to spot.
    # The subreddit tables follow the same URL order.
    def sort_key(row):
        published = parse_iso(row.get("published_at", ""))
        return (published is not None, published or datetime.min.replace(tzinfo=TZ),
                row.get("telex_url", ""))

    ordered_main = sorted(main.values(), key=sort_key)
    write_csv(MAIN_TABLE, MAIN_FIELDS, ordered_main)
    for name, path in SUB_TABLES.items():
        ordered = [subs[name][r["telex_url"]] for r in ordered_main if r["telex_url"] in subs[name]]
        ordered += [r for url, r in sorted(subs[name].items()) if url not in main]
        write_csv(path, SUB_FIELDS, ordered)
    return ordered_main


def parse_iso(raw: str):
    """Parse an ISO timestamp from the tables; None if missing/unparseable."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ)
    return dt


def invalid_published_at(row):
    """Return a reason string if published_at needs manual review, else None.

    Missing/unparseable dates and dates before 2020 are invalid: Telex
    launched in autumn 2020, so an earlier date cannot be a real article.
    """
    published = parse_iso(row.get("published_at", ""))
    if published is None:
        return "missing or unparseable published_at"
    if published < MIN_PUBLISHED_AT:
        return "published_at before 2020"
    return None


def prune_old_articles(main, subs, now: datetime):
    """Drop articles older than RETENTION_DAYS from all tables.

    Applies whether or not the article was posted to Reddit. Articles
    with an invalid published_at (see invalid_published_at) are exempt:
    they stay in the main table for manual review. Returns removed URLs.
    """
    cutoff = now - timedelta(days=RETENTION_DAYS)
    removed = []
    for url, row in list(main.items()):
        if invalid_published_at(row):
            continue
        if parse_iso(row.get("published_at", "")) < cutoff:
            removed.append(url)
    for url in removed:
        del main[url]
        for name in subs:
            subs[name].pop(url, None)
    return removed

def ensure_sub_row(subs, subreddit, url, stamp):
    if url not in subs[subreddit]:
        subs[subreddit][url] = {
            "telex_url": url,
            "inserted_at": stamp,
            "reddit_url": "",
            "posted_at": "",
            "post_error_count": "0",
            "last_error": "",
        }
        return True
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", help="Read RSS XML from a local file instead of fetching (for tests/imports)")
    ap.add_argument("--feed", choices=[f["name"] for f in FEEDS],
                    help="Only collect this feed (with --input, which feed the file represents)")
    args = ap.parse_args()

    LOCK.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = LOCK.open("w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(json.dumps({"skipped": "another collector run is in progress"}))
        return 0

    stamp = now_iso()
    feeds = [f for f in FEEDS if not args.feed or f["name"] == args.feed]
    collected = []
    errors = []
    for feed in feeds:
        try:
            xml_bytes = Path(args.input).read_bytes() if args.input else fetch_feed(feed["url"])
            items = parse_items(xml_bytes)
            if not items:
                raise ValueError("feed contained no items with title+link")
            collected.extend((feed, item) for item in items)
        except Exception as exc:
            errors.append({"feed": feed["name"], "error": f"{type(exc).__name__}: {exc}"})
    if errors and not collected:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            for err in errors:
                fh.write(f"{stamp} ERROR feed={err['feed']} {err['error']}\n")
        print(json.dumps({"errors": errors}, ensure_ascii=False))
        return 1

    main_rows, subs = load_tables()
    new_count = 0
    updated_titles = []
    for feed, item in collected:
        url = item["telex_url"]
        if url not in main_rows:
            main_rows[url] = {
                "telex_url": url,
                "title": item["title"],
                "published_at": item["published_at"],
                "first_seen_at": stamp,
                "title_updated_at": "",
            }
            new_count += 1
        else:
            row = main_rows[url]
            if item["published_at"] and not row.get("published_at"):
                row["published_at"] = item["published_at"]
            if item["title"] and item["title"] != row.get("title"):
                updated_titles.append(
                    {"telex_url": url, "old_title": row.get("title", ""), "new_title": item["title"]}
                )
                row["title"] = item["title"]
                row["title_updated_at"] = stamp
        if not invalid_published_at(main_rows[url]):
            ensure_sub_row(subs, "r/telex", url, stamp)
            if is_english(url):
                ensure_sub_row(subs, "r/hungariannews", url, stamp)

    invalid = [
        {"telex_url": url, "published_at": row.get("published_at", ""),
         "reason": invalid_published_at(row)}
        for url, row in sorted(main_rows.items())
        if invalid_published_at(row)
    ]
    for entry in invalid:
        # Quarantine: keep the article for manual review, but remove any
        # pending queue rows so it cannot reach Reddit. Already-posted
        # rows stay, so the posting record is not lost.
        for name in subs:
            queued = subs[name].get(entry["telex_url"])
            if queued and not queued.get("reddit_url", "").strip():
                del subs[name][entry["telex_url"]]
    pruned = prune_old_articles(main_rows, subs, datetime.now(TZ))
    # Reconcile queues: every remaining postable article gets its queue
    # rows. This also re-queues an article whose published_at was fixed
    # by hand after being quarantined.
    requeued = 0
    for url, row in main_rows.items():
        if invalid_published_at(row):
            continue
        if ensure_sub_row(subs, "r/telex", url, stamp):
            requeued += 1
        if is_english(url) and ensure_sub_row(
                subs, "r/hungariannews", url, stamp):
            requeued += 1
    ordered = save_tables(main_rows, subs)
    pending = {
        name: sum(1 for r in subs[name].values() if not r.get("reddit_url"))
        for name in SUB_TABLES
    }
    summary = {
        "checked_at": stamp,
        "feed_items": len(collected),
        "errors": errors,
        "new": new_count,
        "pruned": len(pruned),
        "pruned_urls": pruned,
        "invalid_published_at": invalid,
        "requeued": requeued,
        "title_updates": len(updated_titles),
        "updated_titles": updated_titles,
        "total_articles": len(ordered),
        "pending": pending,
        "tables": {"telex.hu": str(MAIN_TABLE),
                   **{name: str(path) for name, path in SUB_TABLES.items()}},
    }
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp} OK feed_items={len(collected)} new={new_count} "
                 f"pruned={len(pruned)} invalid_published_at={len(invalid)} "
                 f"title_updates={len(updated_titles)} "
                 f"total={len(ordered)} pending={pending}\n")
        for entry in invalid:
            fh.write(f"{stamp} WARNING invalid_published_at "
                     f"url={entry['telex_url']} "
                     f"published_at={entry['published_at']!r} "
                     f"reason={entry['reason']}; kept out of posting queues, "
                     f"manual review needed\n")
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
