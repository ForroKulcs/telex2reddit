import argparse
import csv
import fcntl
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent
FILES = Path(os.environ.get("TELEX_DATA_DIR", BASE / "data"))
MAIN_TABLE = FILES / "telex.hu.csv"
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
def annotate(level: str, message: str) -> None:
	if os.environ.get("GITHUB_ACTIONS") == "true":
		escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
		print(f"::{level}::{escaped}", flush=True)

def step_summary(lines: list[str]) -> None:
	path = os.environ.get("GITHUB_STEP_SUMMARY")
	if path:
		with open(path, "a", encoding="utf-8") as fh:
			fh.write("\n".join(lines) + "\n")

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
	return re.match(r"/*english\b", url) is not None

def normalize_reddit_url(raw: str, subreddit: str) -> str:
	value = (raw or "").strip()
	pattern = rf"^(?:(?:https?:)?//)?(?:(?:[a-z0-9-]+\.)*reddit\.com/)?(?:/?{re.escape(subreddit)}/)?"
	return re.sub(pattern, "", value, flags=re.I).lstrip("/")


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

def feed_url(rovat: str | None, per_page: int | None) -> str:
	if rovat:
		filters = json.dumps(
			{"superTagSlugs": [rovat], "parentId": ["null"]},
			separators=(",", ":"),
		)
		query = {"filters": filters}
		url = "https://telex.hu/rss/archivum"
	else:
		query = {}
		url = "https://telex.hu/rss"
	if per_page is not None:
		query["perPage"] = per_page
	return f"{url}?{urllib.parse.urlencode(query)}" if query else url

def fetch_feed(url: str, per_page: int | None) -> bytes:
	req = urllib.request.Request(
		url,
		headers={
			"User-Agent": "TelexCollector/1.0",
			"Accept": "application/rss+xml, application/xml, text/xml",
		},
	)
	try:
		with urllib.request.urlopen(req, timeout=30) as resp:
			return resp.read()
	except urllib.error.HTTPError as exc:
		body = exc.read().decode("utf-8", errors="ignore")
		match = re.search(r"<title>(.*?)</title>", body, flags=re.I | re.S)
		title = " ".join(match.group(1).split()) if match else exc.reason
		if exc.code == 403:
			hint = "; this is a WAF/bot check"
		elif exc.code == 503 and per_page is not None:
			hint = "; perPage may be too large, try a smaller --perPage"
		else:
			hint = ""
		raise ValueError(f"HTTP {exc.code} {title} for {url}{hint}") from exc

def normalize_title(raw: str) -> str:
	title = " ".join((raw or "").split())
	prefix = "Telex RSS:"
	return title[len(prefix):].strip() if title.startswith(prefix) else title

def parse_items(xml_bytes: bytes, per_page: int | None, expected_title: str | None = None):
	try:
		root = ET.fromstring(xml_bytes)
	except ET.ParseError as exc:
		text = xml_bytes[:2000].decode("utf-8", errors="ignore")
		match = re.search(r"<title>(.*?)</title>", text, flags=re.I | re.S)
		snippet = " ".join(match.group(1).split()) if match else " ".join(text[:200].split())
		hint = "; perPage may be too large, try a smaller --perPage" if per_page is not None else ""
		raise ValueError(f"response is not RSS XML: {snippet!r}{hint}") from exc
	if expected_title is not None:
		channel = root.find("channel")
		actual = normalize_title(channel.findtext("title", default="") if channel is not None else "")
		if actual != normalize_title(expected_title):
			raise ValueError(
				f"unexpected feed title {actual!r}, expected {normalize_title(expected_title)!r}; "
				"the rovat slug may be unknown and Telex returned another feed"
			)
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
		writer = csv.DictWriter(fh, fieldnames=fields, lineterminator="\n")
		writer.writeheader()
		writer.writerows(rows)
	os.replace(tmp, path)

def load_tables():
	main = {}
	subs = {name: {} for name in SUB_TABLES}
	if MAIN_TABLE.exists():
		for row in read_csv(MAIN_TABLE):
			url = canonical_url(row.get("telex_url", ""))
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
	return main, subs

def save_tables(main, subs):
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
	published = parse_iso(row.get("published_at", ""))
	if published is None:
		return "missing or unparseable published_at"
	if published < MIN_PUBLISHED_AT:
		return "published_at before 2020"
	return None

def prune_old_articles(main, subs, now: datetime):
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
	ap.add_argument("--rovat", help="Collect only this rovat (superTagSlug) from the archivum feed")
	ap.add_argument("--expected-title", help="Expected channel title, with or without the 'Telex RSS: ' prefix")
	ap.add_argument("--perPage", type=int, dest="per_page", help="perPage query parameter; omitted from the URL if not given")
	args = ap.parse_args()
	if args.per_page is not None and args.per_page < 1:
		ap.error("--perPage must be a positive integer")

	LOCK.parent.mkdir(parents=True, exist_ok=True)
	lock_fh = LOCK.open("w")
	try:
		fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
	except BlockingIOError:
		print(json.dumps({"skipped": "another collector run is in progress"}))
		return 0

	stamp = now_iso()
	collected = []
	errors = []
	warnings = []
	feed = feed_url(args.rovat, args.per_page)
	try:
		xml_bytes = Path(args.input).read_bytes() if args.input else fetch_feed(feed, args.per_page)
		collected = parse_items(xml_bytes, args.per_page, args.expected_title)
		if not collected:
			warnings.append("feed contained no items with title+link")
	except Exception as exc:
		errors.append({"rovat": args.rovat, "perPage": args.per_page, "url": feed,
					   "error": f"{type(exc).__name__}: {exc}"})
	if errors and not collected:
		LOG.parent.mkdir(parents=True, exist_ok=True)
		with LOG.open("a", encoding="utf-8") as fh:
			for err in errors:
				fh.write(f"{stamp} ERROR rovat={err['rovat']} perPage={err['perPage']} {err['error']}\n")
		for err in errors:
			annotate("error", f"rovat={err['rovat']} perPage={err['perPage']} {err['error']} ({err['url']})")
		step_summary(["### Telex collector", "", *[f"- ❌ rovat={e['rovat']} perPage={e['perPage']}: {e['error']}" for e in errors]])
		print(json.dumps({"errors": errors}, ensure_ascii=False))
		return 1

	main_rows, subs = load_tables()
	new_count = 0
	updated_titles = []
	for item in collected:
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
		for name in subs:
			queued = subs[name].get(entry["telex_url"])
			if queued and not queued.get("reddit_url", "").strip():
				del subs[name][entry["telex_url"]]
	pruned = prune_old_articles(main_rows, subs, datetime.now(TZ))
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
		"rovat": args.rovat,
		"perPage": args.per_page,
		"expected_title": args.expected_title,
		"feed_url": feed,
		"feed_items": len(collected),
		"errors": errors,
		"warnings": warnings,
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
		for warning in warnings:
			fh.write(f"{stamp} WARNING {warning} rovat={args.rovat} perPage={args.per_page} url={feed}\n")
		for entry in invalid:
			fh.write(f"{stamp} WARNING invalid_published_at "
					 f"url={entry['telex_url']} "
					 f"published_at={entry['published_at']!r} "
					 f"reason={entry['reason']}; kept out of posting queues, "
					 f"manual review needed\n")
	for warning in warnings:
		annotate("warning", f"{warning} (rovat={args.rovat}, perPage={args.per_page})")
	for entry in invalid:
		annotate("warning", f"invalid_published_at {entry['telex_url']} published_at={entry['published_at']!r} {entry['reason']}; manual review needed")
	step_summary([
		"### Telex collector", "",
		f"- rovat: {args.rovat or 'main feed'}, perPage: {args.per_page}, feed items: {len(collected)}",
		f"- new: {new_count}, pruned: {len(pruned)}, title updates: {len(updated_titles)}, total: {len(ordered)}",
		f"- pending: r/telex {pending['r/telex']}, r/hungariannews {pending['r/hungariannews']}",
		*[f"- ⚠️ {w}" for w in warnings],
		*[f"- ⚠️ invalid_published_at {e['telex_url']}: {e['reason']}" for e in invalid],
	])
	print(json.dumps(summary, ensure_ascii=False))
	return 0

if __name__ == "__main__":
	sys.exit(main())
