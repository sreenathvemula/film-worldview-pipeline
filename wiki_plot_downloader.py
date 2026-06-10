#!/usr/bin/env python3
"""
wiki_plot_downloader.py
=======================
Standalone Wikipedia plot downloader for IMDb Top 1000.

Reads  : IMDB_Top1000.txt
Writes : cache/synopsis/   (same layout as Movie_synopsis_fetcher.py)
Log    : wiki_download.log

API strategy : 2 calls per uncached movie
    1. action=query&list=search  → resolve Wikipedia article title
    2. action=query&prop=extracts&explaintext=1 → full plain text → extract Plot section

Rate policy  :
    - ≥ 1.3 s between every request  (Wikipedia public API guideline: ≤ 1 req/s)
    - 15 s pause every 25 requests   (burst guard)
    - Exponential back-off on 429/503 that honours the Retry-After header
    - Up to 5 retries per request before giving up

Resumability : fully restartable — movies already in cache are skipped with zero
               network calls.  Re-run after a 429 ban to continue from where it stopped.

Estimated wall time (cold cache, 1 000 movies):
    2 calls × 1 000 = 2 000 requests
    2 000 × 1.3 s   = ~43 min API wait
    80 batch pauses × 15 s = ~20 min
    ───────────────────────────────
    Total ≈ 60–75 min for a completely fresh run.
    Partial runs (e.g. 340 already cached) finish proportionally faster.
"""

import hashlib
import json
import logging
import random
import re
import sys
import time
from pathlib import Path

import requests
from tqdm import tqdm
import unicodedata


# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler("wiki_download.log", encoding="utf-8"),
    ],
)
log = logging.getLogger(__name__)

# ── Config — tweak here only ─────────────────────────────────────────────────
IMDB_FILE   = "IMDB_Top1000.txt"
CACHE_DIR   = Path("cache/synopsis")

WP_DELAY    = 1.3    # seconds between every Wikipedia API call
BATCH_SIZE  = 25     # number of requests between long pauses
BATCH_PAUSE = 15.0   # seconds for each batch pause
MAX_RETRIES = 5      # retries per request on 429 / 503 / network error
MIN_PLOT    = 100    # characters — shorter plots are treated as "not found"

WP_BASE = "https://en.wikipedia.org/w/api.php"

# ── HTTP session ─────────────────────────────────────────────────────────────
SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": (
        "wiki-plot-downloader/1.0 imdb-top1000-research; "
        "python-requests; contact@research-local"
    ),
    "Accept": "application/json",
})

# ── Rate-limit state (module-level) ──────────────────────────────────────────
_req_count = 0
_last_req_t = 0.0


def _normalize(s: str) -> str:
    """Strip punctuation, normalize dashes/interpuncts, lowercase."""
    s = unicodedata.normalize("NFKD", s.lower())
    # Collapse interpunct, en-dash, em-dash → hyphen, then strip non-alphanumeric
    s = re.sub(r"[·–—]", "-", s)
    s = re.sub(r"[^\w\s-]", "", s)   # remove . : ! ? etc.
    return s.strip()

_BAD_TYPES = frozenset([
    "soundtrack", "video game", "franchise", "tv series", "television series",
    "beyond the", "trilogy", "novel", "book", "tv special", "radio",
    "stage musical", "video album", "episodes",
])

def _score_candidate(wp_title: str, movie_title: str, year: int) -> int:
    t = wp_title.lower()
    score = 0
    # Strong positive signals
    if f"({year} film)" in t:
        score += 15
    elif "(film)" in t:
        score += 10
    elif str(year) in t:
        score += 5
    # Hard negative signals
    for bad in _BAD_TYPES:
        if bad in t:
            score -= 20
            break
    return score

def _best_candidate(hits: list[dict], movie_title: str, year: int) -> str:
    norm_words = _normalize(movie_title).split()[:3]
    scored = []
    for hit in hits:
        t = hit.get("title", "")
        t_norm = _normalize(t)
        if any(w in t_norm for w in norm_words):
            scored.append((_score_candidate(t, movie_title, year), t))
    if not scored:
        return ""
    scored.sort(key=lambda x: -x[0])
    return scored[0][1]
def _get(params: dict) -> dict | None:
    """
    GET Wikipedia API.  Enforces:
      • WP_DELAY floor between every call
      • BATCH_PAUSE every BATCH_SIZE calls
      • Exponential back-off + Retry-After on 429 / 503
    Returns parsed JSON dict or None after all retries fail.
    """
    global _req_count, _last_req_t

    for attempt in range(MAX_RETRIES):
        # ── Enforce inter-request floor ──────────────────────────────────────
        gap = WP_DELAY - (time.monotonic() - _last_req_t)
        if gap > 0:
            time.sleep(gap)

        # ── Batch pause ───────────────────────────────────────────────────────
        _req_count += 1
        if _req_count % BATCH_SIZE == 0:
            log.info(
                "Batch pause %.0f s after %d total requests…",
                BATCH_PAUSE, _req_count,
            )
            time.sleep(BATCH_PAUSE)

        try:
            r = SESSION.get(WP_BASE, params=params, timeout=20)
            _last_req_t = time.monotonic()

            if r.status_code == 200:
                return r.json()

            if r.status_code in (429, 503):
                retry_after = float(r.headers.get("Retry-After", 0))
                backoff = max(retry_after, 2 ** attempt) + random.uniform(2, 5)
                log.warning(
                    "HTTP %d — sleeping %.1f s (attempt %d/%d)",
                    r.status_code, backoff, attempt + 1, MAX_RETRIES,
                )
                time.sleep(backoff)
                continue

            # Other non-retryable error (404, 500…)
            log.warning(
                "HTTP %d (non-retryable) for params %s",
                r.status_code, {k: v for k, v in params.items() if k != "format"},
            )
            return None

        except requests.RequestException as exc:
            backoff = 2 ** attempt + random.uniform(0, 2)
            log.warning(
                "Network error (attempt %d/%d): %s — retry in %.1f s",
                attempt + 1, MAX_RETRIES, exc, backoff,
            )
            time.sleep(backoff)

    log.error(
        "All %d retries exhausted for params: %s",
        MAX_RETRIES,
        {k: v for k, v in params.items() if k != "format"},
    )
    return None


# ── Cache paths — identical hashing to Movie_synopsis_fetcher.py ─────────────
def _search_cache(title: str, year: int) -> Path:
    k = hashlib.md5(f"wpsearch_{title}_{year}".encode()).hexdigest()
    return CACHE_DIR / f"wpsearch_{k}.json"


def _plot_cache(wp_title: str) -> Path:
    k = hashlib.md5(wp_title.encode()).hexdigest()
    return CACHE_DIR / f"wp_{k}.txt"


# ── Plot section extractor (works on MediaWiki plain-text extracts) ───────────
_PLOT_HEADERS = r"(?:Plot|Synopsis|Story|Narrative|Plot\s+[Ss]ummary)"
_PLOT_RE = re.compile(
    r"(?:^|\n)==\s*" + _PLOT_HEADERS + r"\s*==\s*\n+"
    r"(.*?)"
    r"(?=\n+==\s|\Z)",
    re.DOTALL,
)


def _extract_plot(text: str) -> str:
    """Pull the Plot (or Synopsis/Story/Narrative) section from a Wikipedia
    plain-text extract.  Strips sub-section headers (===…===) and trims
    excess whitespace."""
    m = _PLOT_RE.search(text)
    if not m:
        return ""
    plot = m.group(1)
    plot = re.sub(r"^={3}[^=\n]+={3}\s*\n?", "", plot, flags=re.MULTILINE)
    plot = re.sub(r"\n{3,}", "\n\n", plot)
    return plot.strip()


# ── Per-movie Wikipedia pipeline ─────────────────────────────────────────────
def fetch_movie(title: str, year: int) -> dict:
    """
    Returns dict:
      {wp_title: str, plot: str, status: 'cached'|'ok'|'no_plot'|'not_found'}

    Uses at most 2 API calls for uncached movies; 0 calls when fully cached.
    """
    sc = _search_cache(title, year)

    # ── Step 1: resolve Wikipedia article title ───────────────────────────────
    wp_title: str | None = None

    if sc.exists():
        try:
            wp_title = json.loads(sc.read_text(encoding="utf-8")).get("title", "")
        except Exception:
            sc.unlink(missing_ok=True)   # corrupted cache — will re-fetch below

    if wp_title is None:
        # Not yet searched — hit the API
        wp_title = ""
        for query in [f"{title} {year} film", f"{title} film"]:
            data = _get({
                    "action": "query", "list": "search",
                    "srsearch": query, "srlimit": 5,
                    "format": "json",
                })
            if not data:
                continue
            hits = data.get("query", {}).get("search", [])
            wp_title = _best_candidate(hits, title, year)
            if wp_title:
                break
        sc.write_text(json.dumps({"title": wp_title}), encoding="utf-8")

    if not wp_title:
        return {"wp_title": "", "plot": "", "status": "not_found"}

    # ── Step 2: fetch / read plot ─────────────────────────────────────────────
    pc = _plot_cache(wp_title)

    if pc.exists():
        plot = pc.read_text(encoding="utf-8")
        status = "cached" if len(plot) >= MIN_PLOT else "no_plot"
        return {"wp_title": wp_title, "plot": plot, "status": status}

    # API call: full article as plain text, section headers preserved
    data = _get({
        "action": "query",
        "titles": wp_title,
        "prop": "extracts",
        "explaintext": "1",
        "exsectionformat": "wiki",   # keep == Section == markers in plain text
        "format": "json",
    })

    plot = ""
    if data:
        for page in data.get("query", {}).get("pages", {}).values():
            extract = page.get("extract", "")
            if extract:
                plot = _extract_plot(extract)
                break

    pc.write_text(plot, encoding="utf-8")
    status = "ok" if len(plot) >= MIN_PLOT else "no_plot"
    return {"wp_title": wp_title, "plot": plot, "status": status}


# ── IMDb Top 1000 parser (same logic as MovieTrends.py) ──────────────────────
def parse_imdb_top1000(filepath: str) -> list[dict]:
    text = ""
    for enc in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            text = Path(filepath).read_text(encoding=enc)
            break
        except Exception:
            continue
    if not text:
        raise RuntimeError(f"Cannot read or decode {filepath}")

    anchor = re.compile(r"^(\d{1,4})\. (.+)$", re.MULTILINE)
    matches = list(anchor.finditer(text))
    entries = []
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        lines = [ln.strip() for ln in text[start:end].splitlines() if ln.strip()]
        year = 0
        for line in lines:
            if re.fullmatch(r"\d{4}", line):
                y = int(line)
                if 1880 <= y <= 2030:
                    year = y
                    break
        entries.append({
            "rank": int(m.group(1)),
            "title": m.group(2).strip(),
            "year": year,
        })
    return entries


# ── Entry point ───────────────────────────────────────────────────────────────
def main() -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    log.info("=" * 65)
    log.info("Wikipedia Plot Downloader — IMDb Top 1000")
    log.info("  Source    : %s", IMDB_FILE)
    log.info("  Cache     : %s", CACHE_DIR.resolve())
    log.info("  Rate      : %.1f s/req | %.0f s pause every %d requests",
             WP_DELAY, BATCH_PAUSE, BATCH_SIZE)
    log.info("  Strategy  : search + extracts  (≤ 2 API calls / uncached movie)")
    log.info("=" * 65)

    movies = parse_imdb_top1000(IMDB_FILE)
    log.info("Parsed %d movies from %s", len(movies), IMDB_FILE)

    # Count how many are already fully cached before starting
    pre_cached = sum(
        1 for mv in movies
        if (sc := _search_cache(mv["title"], mv["year"])).exists()
        and (wt := json.loads(sc.read_text("utf-8")).get("title", ""))
        and _plot_cache(wt).exists()
        and len(_plot_cache(wt).read_text("utf-8")) >= MIN_PLOT
    )
    log.info("Pre-cached (no network needed): %d / %d", pre_cached, len(movies))

    stats = {"cached": 0, "ok": 0, "no_plot": 0, "not_found": 0}

    with tqdm(movies, desc="Fetching plots", unit="film", ncols=95) as bar:
        for movie in bar:
            result = fetch_movie(movie["title"], movie["year"])
            s = result["status"]
            stats[s] = stats.get(s, 0) + 1
            bar.set_postfix(
                hit=f"{stats['cached'] + stats['ok']}",
                miss=f"{stats['no_plot'] + stats['not_found']}",
                refresh=False,
            )

    total_ok = stats["cached"] + stats["ok"]
    log.info("=" * 65)
    log.info("DOWNLOAD COMPLETE")
    log.info("  From cache      : %d", stats["cached"])
    log.info("  Fetched fresh   : %d", stats["ok"])
    log.info("  No plot section : %d", stats["no_plot"])
    log.info("  Not on Wikipedia: %d", stats["not_found"])
    log.info("  ─────────────────────────────────────────")
    log.info("  Plots ready     : %d / %d  (%.0f%%)",
             total_ok, len(movies), 100 * total_ok / max(len(movies), 1))
    log.info("  Cache dir       : %s", CACHE_DIR.resolve())
    log.info("=" * 65)

    if stats["not_found"] or stats["no_plot"]:
        log.info(
            "TIP: %d movies have no Wikipedia plot.  "
            "Their search result is cached — re-running will NOT retry them.  "
            "Delete the relevant wpsearch_*.json file to force a re-search.",
            stats["not_found"] + stats["no_plot"],
        )


if __name__ == "__main__":
    main()
