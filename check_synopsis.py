"""
check_synopsis.py
=================
Standalone Wikipedia/synopsis quality checker. NO LLM. NO Ollama.

Usage:
    python check_synopsis.py                                     # 20 random movies
    python check_synopsis.py --n 30 --years 1985 1995 2005 2015
    python check_synopsis.py --title "News of the World" --year 2020
"""

import os, sys, random, textwrap, argparse, logging, requests, time
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "")  # set in a local .env file (see .env.example)
TMDB_BASE    = "https://api.themoviedb.org/3"
TMDB_DELAY   = 0.26
_session     = requests.Session()

def tmdb_get(endpoint, params=None):
    p = dict(params or {}); p["api_key"] = TMDB_API_KEY
    try:
        r = _session.get(f"{TMDB_BASE}{endpoint}", params=p, timeout=15)
        time.sleep(TMDB_DELAY)
        if r.status_code == 200: return r.json()
    except Exception as e:
        log.warning("TMDb %s: %s", endpoint, e)
    return None

def tmdb_search(title, year):
    data = tmdb_get("/search/movie", {"query": title, "year": year, "language": "en-US"})
    results = (data or {}).get("results", [])
    return results[0] if results else None

def tmdb_discover(year, page=1):
    data = tmdb_get("/discover/movie", {
        "sort_by": "revenue.desc", "primary_release_year": year,
        "with_original_language": "en", "vote_count.gte": 200, "page": page,
    })
    return (data or {}).get("results", [])

def tmdb_details(tmdb_id):
    return tmdb_get(f"/movie/{tmdb_id}", {"append_to_response": "external_ids"})

def get_ids(tmdb_id):
    details = tmdb_details(tmdb_id)
    if not details: return "", ""
    ext     = details.get("external_ids", {})
    imdb_id = ext.get("imdb_id", "") or details.get("imdb_id", "")
    wd_id   = ext.get("wikidata_id", "")
    return imdb_id, wd_id

def check_one(title, year, imdb_id="", wikidata_id="", tmdb_overview=""):
    from synopsis_fetcher import get_best_synopsis, MIN_SYNOPSIS_LEN, MAX_SYNOPSIS_LEN

    result       = get_best_synopsis(
        title=title, year=year,
        imdb_id=imdb_id, wikidata_id=wikidata_id,
        tmdb_overview=tmdb_overview,
        use_imsdb=False,
    )
    full_text    = result.get("synopsis_full", result["synopsis"])
    trimmed      = result["synopsis"]
    source       = result["source"]
    ok           = result["synopsis_ok"]
    wp_title     = result.get("wp_title", "")
    full_len     = len(full_text)
    trim_len     = len(trimmed)

    status = "OK  " if ok else "THIN"
    bar    = "#" * min(40, full_len // 40)
    wp_status = f"Wikipedia: {wp_title!r}" if wp_title else "Wikipedia: NOT FOUND"

    print(f"\n{chr(9472)*90}")
    print(f"  [{status}]  {title!r} ({year})")
    print(f"  Source : {source:<20}  Full: {full_len:>6} chars  Trimmed: {trim_len:>5} chars  {bar}")
    print(f"  {wp_status}")
    if imdb_id: print(f"  IMDb   : {imdb_id}")
    preview = textwrap.fill(trimmed[:500], width=88, subsequent_indent="    ")
    print(f"\n  Synopsis (trimmed, first 500 chars):")
    print(f"    {preview}")
    return ok

def run_random(n_movies, years):
    from synopsis_fetcher import MIN_SYNOPSIS_LEN, MAX_SYNOPSIS_LEN
    print(f"\n{'='*90}")
    print(f"  SYNOPSIS CHECK — {n_movies} random movies | years: {years}")
    print(f"  Min length: {MIN_SYNOPSIS_LEN} chars  |  LLM cap: {MAX_SYNOPSIS_LEN} chars")
    print(f"  Sources: Wikipedia > IMDb plotsummary > MPST > TMDb overview")
    print(f"  IMSDB disabled (speed). Delete cache/synopsis/ to force re-fetch.")
    print(f"{'='*90}")

    pool = []
    for year in years:
        for pg in [1, 2]:
            for m in tmdb_discover(year, pg):
                pool.append((m["title"], year, m["id"], m.get("overview", "")))
    if not pool:
        print("ERROR: No movies from TMDb."); return

    sample = random.sample(pool, min(n_movies, len(pool)))
    ok_count = thin_count = 0
    for title, year, tmdb_id, overview in sample:
        imdb_id, wd_id = get_ids(tmdb_id)
        ok = check_one(title, year, imdb_id=imdb_id, wikidata_id=wd_id, tmdb_overview=overview)
        if ok: ok_count += 1
        else:  thin_count += 1

    total = ok_count + thin_count
    print(f"\n{'='*90}")
    print(f"  RESULT: {ok_count}/{total} OK  |  {thin_count}/{total} too thin (<{MIN_SYNOPSIS_LEN} chars)")
    print(f"{'='*90}\n")

def run_single(title, year):
    print(f"\n{'='*90}")
    print(f"  SINGLE CHECK: {title!r} ({year})")
    print(f"{'='*90}")
    raw = tmdb_search(title, year)
    if not raw: print(f"  Not found on TMDb: {title!r}"); return
    imdb_id, wd_id = get_ids(raw["id"])
    check_one(title, year, imdb_id=imdb_id, wikidata_id=wd_id, tmdb_overview=raw.get("overview",""))

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Synopsis quality checker (no LLM)")
    parser.add_argument("--n",     type=int, default=20)
    parser.add_argument("--years", type=int, nargs="+",
                        default=[1980,1985,1990,1995,2000,2005,2010,2015,2020,2023])
    parser.add_argument("--title", type=str, default=None)
    parser.add_argument("--year",  type=int, default=None)
    args = parser.parse_args()
    if args.title:
        run_single(args.title, args.year or 2000)
    else:
        run_random(args.n, args.years)
