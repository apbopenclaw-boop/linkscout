"""
Backlink engine — core functions for crawling, storing, enriching.
Adapted from cc_backlinks.py for server use.
"""

import csv
import io
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request
import urllib.error
import zipfile
from datetime import datetime, timezone

import duckdb

DEFAULT_RELEASE = "cc-main-2026-jan-feb-mar"
BASE_URL = "https://data.commoncrawl.org/projects/hyperlinkgraph/{release}/domain"
CACHE_DIR = os.path.join(os.path.expanduser("~"), ".cache", "cc-backlinks")
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "backlinks.db")

DOMAIN_RE = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9\-]*[a-zA-Z0-9])?(\.[a-zA-Z0-9]([a-zA-Z0-9\-]*[a-zA-Z0-9])?)*$")
RELEASE_RE = re.compile(r"^cc-main-\d{4}-[a-z\-]+$")

PAGERANK_API_URL = "https://openpagerank.com/api/v1.0/getPageRank"
PAGERANK_BATCH_SIZE = 100
PAGERANK_BATCH_DELAY = 5

MAJESTIC_URL = "https://downloads.majestic.com/majestic_million.csv"
TRANCO_URL = "https://tranco-list.eu/top-1m.csv.zip"


def validate_domain(domain: str) -> str:
    domain = domain.strip().lower().rstrip(".")
    if not DOMAIN_RE.match(domain) or len(domain) > 253:
        raise ValueError(f"Invalid domain: {domain!r}")
    return domain


def validate_release(release: str) -> str:
    if not RELEASE_RE.match(release):
        raise ValueError(f"Invalid release format: {release!r}")
    return release


def reverse_domain(domain: str) -> str:
    return ".".join(reversed(domain.split(".")))


# ── SQLite ──────────────────────────────────────────────────────────

def init_db(db_path: str = DB_PATH) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    con = sqlite3.connect(db_path)
    con.execute("PRAGMA journal_mode=WAL")
    for stmt in [
        """CREATE TABLE IF NOT EXISTS crawls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            target TEXT NOT NULL, release TEXT NOT NULL,
            crawled_at TEXT NOT NULL, result_count INTEGER NOT NULL,
            UNIQUE(target, release))""",
        """CREATE TABLE IF NOT EXISTS backlinks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            crawl_id INTEGER NOT NULL REFERENCES crawls(id),
            linking_domain TEXT NOT NULL, num_hosts INTEGER NOT NULL,
            page_rank REAL, UNIQUE(crawl_id, linking_domain))""",
        """CREATE TABLE IF NOT EXISTS pagerank_cache (
            domain TEXT PRIMARY KEY, page_rank REAL, fetched_at TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS majestic_cache (
            domain TEXT PRIMARY KEY, global_rank INTEGER, tld_rank INTEGER,
            ref_subnets INTEGER, ref_ips INTEGER, fetched_at TEXT NOT NULL)""",
        """CREATE TABLE IF NOT EXISTS tranco_cache (
            domain TEXT PRIMARY KEY, tranco_rank INTEGER, fetched_at TEXT NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS idx_bl_domain ON backlinks(linking_domain)",
        "CREATE INDEX IF NOT EXISTS idx_bl_crawl ON backlinks(crawl_id)",
    ]:
        con.execute(stmt)
    con.commit()
    return con


def store_results(target: str, release: str, results: list[dict],
                  db_path: str = DB_PATH) -> int:
    con = init_db(db_path)
    now = datetime.now(timezone.utc).isoformat()
    con.execute("DELETE FROM backlinks WHERE crawl_id IN "
                "(SELECT id FROM crawls WHERE target=? AND release=?)", (target, release))
    con.execute("DELETE FROM crawls WHERE target=? AND release=?", (target, release))
    cur = con.execute("INSERT INTO crawls (target, release, crawled_at, result_count) VALUES (?,?,?,?)",
                      (target, release, now, len(results)))
    crawl_id = cur.lastrowid
    con.executemany("INSERT INTO backlinks (crawl_id, linking_domain, num_hosts) VALUES (?,?,?)",
                    [(crawl_id, r["domain"], r["num_hosts"]) for r in results])
    con.commit()
    con.close()
    return crawl_id


def get_stored(target: str, release: str = None,
               db_path: str = DB_PATH) -> list[dict] | None:
    if not os.path.exists(db_path):
        return None
    con = init_db(db_path)
    if release:
        row = con.execute("SELECT id FROM crawls WHERE target=? AND release=? ORDER BY crawled_at DESC LIMIT 1",
                          (target, release)).fetchone()
    else:
        row = con.execute("SELECT id FROM crawls WHERE target=? ORDER BY crawled_at DESC LIMIT 1",
                          (target,)).fetchone()
    if not row:
        con.close()
        return None
    results = con.execute("""
        SELECT b.linking_domain, b.num_hosts, b.page_rank,
               m.global_rank, m.ref_subnets, m.ref_ips, t.tranco_rank
        FROM backlinks b
        LEFT JOIN majestic_cache m ON m.domain = b.linking_domain
        LEFT JOIN tranco_cache t ON t.domain = b.linking_domain
        WHERE b.crawl_id = ? ORDER BY b.num_hosts DESC, b.linking_domain
    """, (row[0],)).fetchall()
    con.close()
    return [{"domain": r[0], "num_hosts": r[1], "page_rank": r[2],
             "majestic_rank": r[3], "ref_subnets": r[4], "ref_ips": r[5],
             "tranco_rank": r[6]} for r in results]


def list_crawls(db_path: str = DB_PATH) -> list[dict]:
    if not os.path.exists(db_path):
        return []
    con = init_db(db_path)
    rows = con.execute("SELECT id, target, release, crawled_at, result_count FROM crawls ORDER BY crawled_at DESC").fetchall()
    con.close()
    return [{"id": r[0], "target": r[1], "release": r[2], "crawled_at": r[3], "count": r[4]} for r in rows]


def gap_analysis(target: str, competitor: str, release: str = None,
                 db_path: str = DB_PATH) -> list[dict]:
    own = get_stored(target, release, db_path)
    comp = get_stored(competitor, release, db_path)
    if own is None or comp is None:
        missing = []
        if own is None: missing.append(target)
        if comp is None: missing.append(competitor)
        raise ValueError(f"No stored data for: {', '.join(missing)}. Run crawl first.")
    own_domains = {r["domain"] for r in own}
    gaps = [r for r in comp if r["domain"] not in own_domains]
    return sorted(gaps, key=lambda r: r["num_hosts"], reverse=True)


# ── CC Query ────────────────────────────────────────────────────────

def download(url: str, dest: str) -> None:
    if os.path.exists(dest):
        return
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    print(f">> downloading {os.path.basename(dest)} ...", file=sys.stderr)
    urllib.request.urlretrieve(url, dest)


def query_backlinks(domain: str, release: str = DEFAULT_RELEASE) -> list[dict]:
    domain = validate_domain(domain)
    release = validate_release(release)
    rev_domain = reverse_domain(domain)

    cache = os.path.join(CACHE_DIR, release)
    vertices = os.path.join(cache, f"{release}-domain-vertices.txt.gz")
    edges = os.path.join(cache, f"{release}-domain-edges.txt.gz")

    base = BASE_URL.format(release=release)
    download(f"{base}/{release}-domain-vertices.txt.gz", vertices)
    download(f"{base}/{release}-domain-edges.txt.gz", edges)

    con = duckdb.connect(":memory:")
    results = con.execute("""
        WITH vertices AS (
            SELECT * FROM read_csv($1, delim='\t', header=false,
                columns={'id':'BIGINT','rev_domain':'VARCHAR','num_hosts':'BIGINT'})
        ),
        target AS (SELECT id FROM vertices WHERE rev_domain = $3),
        inbound AS (
            SELECT from_id FROM read_csv($2, delim='\t', header=false,
                columns={'from_id':'BIGINT','to_id':'BIGINT'})
            WHERE to_id = (SELECT id FROM target)
        )
        SELECT array_to_string(list_reverse(string_split(v.rev_domain, '.')), '.') AS linking_domain,
               v.num_hosts
        FROM inbound i JOIN vertices v ON v.id = i.from_id
        ORDER BY v.num_hosts DESC, linking_domain
    """, [vertices, edges, rev_domain]).fetchall()
    con.close()
    return [{"domain": row[0], "num_hosts": row[1]} for row in results]


def crawl_and_store(domain: str, release: str = DEFAULT_RELEASE,
                    db_path: str = DB_PATH) -> tuple[list[dict], int]:
    results = query_backlinks(domain, release)
    crawl_id = store_results(domain, release, results, db_path)
    return results, crawl_id


# ── Enrichment ──────────────────────────────────────────────────────

def enrich_pagerank(api_key: str, db_path: str = DB_PATH, batch_delay: float = PAGERANK_BATCH_DELAY) -> int:
    con = init_db(db_path)
    rows = con.execute("SELECT DISTINCT linking_domain FROM backlinks WHERE linking_domain NOT IN (SELECT domain FROM pagerank_cache)").fetchall()
    domains = [r[0] for r in rows]
    if not domains:
        con.close()
        return 0

    scores = {}
    batches = [domains[i:i + PAGERANK_BATCH_SIZE] for i in range(0, len(domains), PAGERANK_BATCH_SIZE)]
    for batch_num, batch in enumerate(batches, 1):
        params = "&".join(f"domains[]={d}" for d in batch)
        req = urllib.request.Request(f"{PAGERANK_API_URL}?{params}")
        req.add_header("API-OPR", api_key)
        try:
            with urllib.request.urlopen(req) as resp:
                data = json.loads(resp.read())
            for item in data.get("response", []):
                pr = item.get("page_rank_decimal")
                if pr is not None:
                    scores[item["domain"]] = float(pr)
        except urllib.error.HTTPError:
            continue
        if batch_num < len(batches):
            time.sleep(batch_delay)

    now = datetime.now(timezone.utc).isoformat()
    con.executemany("INSERT OR REPLACE INTO pagerank_cache (domain, page_rank, fetched_at) VALUES (?,?,?)",
                    [(d, s, now) for d, s in scores.items()])
    con.execute("UPDATE backlinks SET page_rank = (SELECT page_rank FROM pagerank_cache WHERE pagerank_cache.domain = backlinks.linking_domain) WHERE linking_domain IN (SELECT domain FROM pagerank_cache)")
    con.commit()
    con.close()
    return len(scores)


def enrich_majestic(db_path: str = DB_PATH) -> int:
    con = init_db(db_path)
    rows = con.execute("SELECT DISTINCT linking_domain FROM backlinks").fetchall()
    backlink_domains = {r[0] for r in rows}
    if not backlink_domains:
        con.close()
        return 0

    req = urllib.request.Request(MAJESTIC_URL)
    req.add_header("User-Agent", "cc-backlinks/1.0")
    with urllib.request.urlopen(req) as resp:
        text = resp.read().decode("utf-8", errors="replace")

    header = text.split("\n", 1)[0].strip()
    if not {"GlobalRank", "Domain", "RefSubNets", "RefIPs"}.issubset(set(header.split(","))):
        raise ValueError(f"Majestic CSV header mismatch: {header[:200]}")

    reader = csv.DictReader(io.StringIO(text))
    now = datetime.now(timezone.utc).isoformat()
    batch = []
    for row in reader:
        domain = row.get("Domain", "").strip().lower()
        if domain in backlink_domains:
            batch.append((domain, int(row.get("GlobalRank", 0)), int(row.get("TldRank", 0)),
                          int(row.get("RefSubNets", 0)), int(row.get("RefIPs", 0)), now))

    con.executemany("INSERT OR REPLACE INTO majestic_cache (domain, global_rank, tld_rank, ref_subnets, ref_ips, fetched_at) VALUES (?,?,?,?,?,?)", batch)
    con.commit()
    con.close()
    return len(batch)


def enrich_tranco(db_path: str = DB_PATH) -> int:
    con = init_db(db_path)
    rows = con.execute("SELECT DISTINCT linking_domain FROM backlinks").fetchall()
    backlink_domains = {r[0] for r in rows}
    if not backlink_domains:
        con.close()
        return 0

    req = urllib.request.Request(TRANCO_URL)
    req.add_header("User-Agent", "cc-backlinks/1.0")
    with urllib.request.urlopen(req) as resp:
        zip_data = resp.read()

    if len(zip_data) < 1000:
        raise ValueError(f"Tranco download too small ({len(zip_data)} bytes)")
    zf = zipfile.ZipFile(io.BytesIO(zip_data))
    csv_names = [n for n in zf.namelist() if n.endswith(".csv")]
    if not csv_names:
        raise ValueError("No CSV in Tranco zip")
    text = zf.read(csv_names[0]).decode("utf-8", errors="replace")
    zf.close()

    now = datetime.now(timezone.utc).isoformat()
    batch = []
    for line in text.strip().split("\n"):
        parts = line.strip().split(",", 1)
        if len(parts) != 2:
            continue
        try:
            rank = int(parts[0])
        except ValueError:
            continue
        domain = parts[1].strip().lower()
        if domain in backlink_domains:
            batch.append((domain, rank, now))

    con.executemany("INSERT OR REPLACE INTO tranco_cache (domain, tranco_rank, fetched_at) VALUES (?,?,?)", batch)
    con.commit()
    con.close()
    return len(batch)
