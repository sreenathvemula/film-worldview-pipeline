"""
MovieSum Pipeline
=================
Step 1: Download rohitsaxena/MovieSum from HuggingFace
Step 2: Extract all IMDB IDs + movie names + Wikipedia summaries
Step 3: Fetch rich metadata from TMDB API using IMDB ID
Step 4: Parse XML scripts to extract scene/dialogue/stage_direction counts
Step 5: Save combined dataset as CSV + JSON

Requirements (all already in your env):
    pip install datasets transformers requests tqdm lxml
    
TMDB API Key: Free — register at https://www.themoviedb.org/settings/api
Set env variable: export TMDB_API_KEY="your_key_here"
Or hardcode below.
"""

import os
import re
import json
import time
import logging
import requests
import pandas as pd
from pathlib import Path
from tqdm import tqdm
from lxml import etree
from datasets import load_dataset

# ─── CONFIG ──────────────────────────────────────────────────────────────────

TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "")  # set in a local .env file (see .env.example)
OUTPUT_DIR   = Path("./moviesum_output")
OUTPUT_DIR.mkdir(exist_ok=True)

TMDB_BASE    = "https://api.themoviedb.org/3"
RATE_LIMIT   = 0.25   # seconds between requests (TMDB allows 40 req/10s)
MAX_RETRIES  = 3

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(OUTPUT_DIR / "pipeline.log"),
        logging.StreamHandler()
    ]
)
log = logging.getLogger(__name__)

# ─── STEP 1: DOWNLOAD MOVIESUM ────────────────────────────────────────────────

def download_moviesum():
    """
    Loads rohitsaxena/MovieSum from HuggingFace.
    Returns a combined DataFrame of train + validation + test splits.
    
    Columns in raw dataset:
        movie_name  : str  e.g. "8MM_1999"
        imdb_id     : str  e.g. "tt0134273"
        script      : str  Full screenplay XML
        summary     : str  Wikipedia Plot section text
    """
    log.info("Downloading rohitsaxena/MovieSum from HuggingFace...")
    ds = load_dataset("rohitsaxena/MovieSum")
    
    splits = []
    for split_name, split_data in ds.items():
        df = split_data.to_pandas()
        df["split"] = split_name
        splits.append(df)
        log.info(f"  Split '{split_name}': {len(df)} movies")
    
    full_df = pd.concat(splits, ignore_index=True)
    log.info(f"Total movies loaded: {len(full_df)}")
    return full_df


# ─── STEP 2: PARSE XML SCRIPTS ───────────────────────────────────────────────

def parse_script_xml(xml_str: str) -> dict:
    """
    Parses the Celtx-formatted XML screenplay.
    Extracts counts and samples of:
        - stage_directions  (slug lines: INT/EXT location TIME)
        - scene_descriptions (action/narrative)
        - dialogues          (what characters say)
        - characters         (who speaks)
        
    Returns a dict with counts + first 3 samples of each type.
    Also returns full concatenated text for each type (for AI analysis).
    """
    result = {
        "scene_count": 0,
        "dialogue_count": 0,
        "stage_direction_count": 0,
        "character_count": 0,
        "unique_characters": [],
        "script_word_count": 0,
        "dialogue_text": "",       # all dialogue concatenated
        "description_text": "",    # all scene descriptions concatenated
        "stage_direction_text": "", # all slug lines
        "parse_error": None
    }
    
    if not xml_str or len(xml_str.strip()) < 10:
        result["parse_error"] = "empty"
        return result
    
    try:
        # Some scripts have encoding declarations — strip if needed
        xml_bytes = xml_str.encode("utf-8") if isinstance(xml_str, str) else xml_str
        root = etree.fromstring(xml_bytes)
        
        scenes          = root.findall(".//scene")
        stage_dirs      = root.findall(".//stage_direction")
        descriptions    = root.findall(".//scene_description")
        dialogues       = root.findall(".//dialogue")
        characters      = root.findall(".//character")
        
        result["scene_count"]           = len(scenes)
        result["stage_direction_count"] = len(stage_dirs)
        result["dialogue_count"]        = len(dialogues)
        result["character_count"]       = len(characters)
        
        chars_set = set()
        for c in characters:
            t = (c.text or "").strip()
            if t:
                chars_set.add(t)
        result["unique_characters"] = sorted(list(chars_set))[:50]  # top 50
        
        # Concatenate full texts for AI analysis
        result["dialogue_text"]       = " ".join(
            (d.text or "").strip() for d in dialogues if d.text
        )
        result["description_text"]    = " ".join(
            (d.text or "").strip() for d in descriptions if d.text
        )
        result["stage_direction_text"]= " ".join(
            (d.text or "").strip() for d in stage_dirs if d.text
        )
        
        full_text = result["dialogue_text"] + " " + result["description_text"]
        result["script_word_count"] = len(full_text.split())
        
    except etree.XMLSyntaxError as e:
        # Fallback: plain text extraction via regex if XML is malformed
        result["parse_error"] = str(e)[:200]
        result["script_word_count"] = len(xml_str.split())
        # Extract dialogue via common screenplay pattern
        dialogue_matches = re.findall(
            r'<dialogue>(.*?)</dialogue>', xml_str, re.DOTALL | re.IGNORECASE
        )
        result["dialogue_text"] = " ".join(
            re.sub(r'\s+', ' ', m).strip() for m in dialogue_matches
        )
        result["dialogue_count"] = len(dialogue_matches)
        
    return result


# ─── STEP 3: FETCH TMDB METADATA ─────────────────────────────────────────────

def tmdb_get(endpoint: str, params: dict = None) -> dict | None:
    """
    Generic TMDB API GET with retry logic.
    Rate: 40 req/10s → we use 0.25s sleep between calls (safe).
    """
    if TMDB_API_KEY == "YOUR_TMDB_API_KEY_HERE":
        return None  # Skip if no key configured
    
    url = f"{TMDB_BASE}{endpoint}"
    base_params = {"api_key": TMDB_API_KEY}
    if params:
        base_params.update(params)
    
    for attempt in range(MAX_RETRIES):
        try:
            r = requests.get(url, params=base_params, timeout=10)
            if r.status_code == 200:
                return r.json()
            elif r.status_code == 429:
                wait = int(r.headers.get("Retry-After", 10))
                log.warning(f"Rate limited. Waiting {wait}s...")
                time.sleep(wait)
            elif r.status_code == 404:
                return None  # Movie not found in TMDB
            else:
                log.warning(f"TMDB {r.status_code} for {endpoint}")
                time.sleep(2 ** attempt)
        except requests.RequestException as e:
            log.warning(f"Request error (attempt {attempt+1}): {e}")
            time.sleep(2 ** attempt)
    
    return None


def fetch_tmdb_by_imdb_id(imdb_id: str) -> dict:
    """
    Two-step TMDB lookup:
    1. /find/{imdb_id}?external_source=imdb_id  → get TMDB movie_id
    2. /movie/{tmdb_id}?append_to_response=credits,keywords,release_dates
       → get full metadata including cast, crew, keywords, certifications
    
    Returns a flat dict of all metadata fields.
    """
    meta = {
        # Identifiers
        "tmdb_id": None,
        "imdb_id": imdb_id,
        # Basic info
        "title": None,
        "original_title": None,
        "release_date": None,
        "release_year": None,
        "runtime_minutes": None,
        "status": None,           # Released / Post Production / etc.
        "tagline": None,
        "overview_tmdb": None,    # TMDB short synopsis (1-3 sentences)
        "original_language": None,
        "origin_countries": None, # list → JSON string
        # Ratings & Popularity
        "tmdb_vote_average": None,
        "tmdb_vote_count": None,
        "popularity_score": None,
        # Financials
        "budget_usd": None,
        "revenue_usd": None,
        # Classification
        "genres": None,           # list → JSON string
        "mpaa_rating": None,      # US certification (G/PG/PG-13/R/NC-17)
        "adult": None,
        # People
        "director": None,         # first director
        "directors": None,        # all directors → JSON string
        "writer": None,           # first writer
        "writers": None,          # all writers
        "top_cast": None,         # top 5 cast → JSON string
        "composer": None,
        # Production
        "production_companies": None,
        "production_countries": None,
        # Content
        "keywords": None,         # TMDB plot keywords → JSON string
        "spoken_languages": None,
        "belongs_to_collection": None,
        "homepage": None,
        "tmdb_fetch_error": None
    }
    
    if not imdb_id or not imdb_id.startswith("tt"):
        meta["tmdb_fetch_error"] = "invalid_imdb_id"
        return meta
    
    # Step 1: Find TMDB ID from IMDB ID
    find_data = tmdb_get(f"/find/{imdb_id}", {"external_source": "imdb_id"})
    time.sleep(RATE_LIMIT)
    
    if not find_data or not find_data.get("movie_results"):
        meta["tmdb_fetch_error"] = "not_found_in_tmdb"
        return meta
    
    movie_stub = find_data["movie_results"][0]
    tmdb_id = movie_stub["id"]
    meta["tmdb_id"] = tmdb_id
    
    # Step 2: Full movie details
    detail = tmdb_get(
        f"/movie/{tmdb_id}",
        {"append_to_response": "credits,keywords,release_dates"}
    )
    time.sleep(RATE_LIMIT)
    
    if not detail:
        meta["tmdb_fetch_error"] = "detail_fetch_failed"
        return meta
    
    # Basic info
    meta["title"]             = detail.get("title")
    meta["original_title"]    = detail.get("original_title")
    meta["release_date"]      = detail.get("release_date")
    meta["release_year"]      = (detail.get("release_date") or "")[:4] or None
    meta["runtime_minutes"]   = detail.get("runtime")
    meta["status"]            = detail.get("status")
    meta["tagline"]           = detail.get("tagline")
    meta["overview_tmdb"]     = detail.get("overview")
    meta["original_language"] = detail.get("original_language")
    meta["adult"]             = detail.get("adult")
    meta["homepage"]          = detail.get("homepage")
    meta["popularity_score"]  = detail.get("popularity")
    
    # Financials
    meta["budget_usd"]  = detail.get("budget") or None
    meta["revenue_usd"] = detail.get("revenue") or None
    
    # Rating & votes
    meta["tmdb_vote_average"] = detail.get("vote_average")
    meta["tmdb_vote_count"]   = detail.get("vote_count")
    
    # Lists → JSON strings for CSV compatibility
    genres = [g["name"] for g in detail.get("genres", [])]
    meta["genres"] = json.dumps(genres) if genres else None
    
    countries = [c["name"] for c in detail.get("production_countries", [])]
    meta["production_countries"] = json.dumps(countries) if countries else None
    
    origin_countries = detail.get("origin_country", [])
    meta["origin_countries"] = json.dumps(origin_countries) if origin_countries else None
    
    spoken_langs = [l["english_name"] for l in detail.get("spoken_languages", [])]
    meta["spoken_languages"] = json.dumps(spoken_langs) if spoken_langs else None
    
    companies = [c["name"] for c in detail.get("production_companies", [])]
    meta["production_companies"] = json.dumps(companies) if companies else None
    
    collection = detail.get("belongs_to_collection")
    meta["belongs_to_collection"] = collection.get("name") if collection else None
    
    # Keywords
    kw_data = detail.get("keywords", {}).get("keywords", [])
    keywords = [k["name"] for k in kw_data]
    meta["keywords"] = json.dumps(keywords) if keywords else None
    
    # Credits
    credits = detail.get("credits", {})
    
    crew = credits.get("crew", [])
    directors = [p["name"] for p in crew if p.get("job") == "Director"]
    writers   = [
        p["name"] for p in crew
        if p.get("department") == "Writing" or p.get("job") in (
            "Screenplay", "Writer", "Story", "Author", "Novel"
        )
    ]
    composers = [p["name"] for p in crew if p.get("job") == "Original Music Composer"]
    
    meta["director"]   = directors[0] if directors else None
    meta["directors"]  = json.dumps(directors) if directors else None
    meta["writer"]     = writers[0] if writers else None
    meta["writers"]    = json.dumps(list(set(writers))) if writers else None
    meta["composer"]   = composers[0] if composers else None
    
    cast = credits.get("cast", [])
    top_cast = [
        {"name": a["name"], "character": a.get("character"), "order": a.get("order")}
        for a in sorted(cast, key=lambda x: x.get("order", 999))[:5]
    ]
    meta["top_cast"] = json.dumps(top_cast) if top_cast else None
    
    # US MPAA Certification
    release_dates = detail.get("release_dates", {}).get("results", [])
    for country_entry in release_dates:
        if country_entry.get("iso_3166_1") == "US":
            for rd in country_entry.get("release_dates", []):
                cert = rd.get("certification")
                if cert:
                    meta["mpaa_rating"] = cert
                    break
            break
    
    return meta


# ─── STEP 4: HELPER — EXTRACT YEAR FROM MOVIE_NAME ───────────────────────────

def extract_year_from_name(movie_name: str) -> str | None:
    """
    MovieSum uses format: 'Title_YEAR' e.g. 'The_Godfather_1972'
    Extract year from the end of the string.
    """
    match = re.search(r'_(\d{4})$', movie_name or "")
    return match.group(1) if match else None


def clean_title(movie_name: str) -> str:
    """Convert 'The_Dark_Knight_2008' → 'The Dark Knight'"""
    name = re.sub(r'_(\d{4})$', '', movie_name or "")
    return name.replace("_", " ").strip()


# ─── MAIN PIPELINE ───────────────────────────────────────────────────────────

def run_pipeline():
    # 1. Download dataset
    df = download_moviesum()
    
    # 2. Parse basic info from movie_name
    df["title_clean"]  = df["movie_name"].apply(clean_title)
    df["year_from_name"] = df["movie_name"].apply(extract_year_from_name)
    df["summary_word_count"] = df["summary"].apply(
        lambda x: len((x or "").split())
    )
    df["summary_char_count"] = df["summary"].apply(lambda x: len(x or ""))
    
    log.info("Parsing XML scripts (this takes a few minutes)...")
    script_stats = []
    for _, row in tqdm(df.iterrows(), total=len(df), desc="Parsing scripts"):
        stats = parse_script_xml(row.get("script", ""))
        script_stats.append(stats)
    
    script_df = pd.DataFrame(script_stats)
    
    # Keep only the metadata columns from script parsing (not full text blobs)
    # Full text blobs are kept in script_df but saved separately
    meta_cols = [
        "scene_count", "dialogue_count", "stage_direction_count",
        "character_count", "unique_characters", "script_word_count", "parse_error"
    ]
    text_cols = ["dialogue_text", "description_text", "stage_direction_text"]
    
    df = pd.concat([df, script_df[meta_cols]], axis=1)
    
    # Save script text blobs separately (they are huge)
    script_text_df = pd.DataFrame({
        "imdb_id":            df["imdb_id"],
        "movie_name":         df["movie_name"],
        "dialogue_text":      script_df["dialogue_text"],
        "description_text":   script_df["description_text"],
        "stage_direction_text": script_df["stage_direction_text"],
    })
    script_text_df.to_json(
        OUTPUT_DIR / "moviesum_script_texts.jsonl",
        orient="records", lines=True
    )
    log.info(f"Script texts saved → {OUTPUT_DIR}/moviesum_script_texts.jsonl")
    
    # Remove the raw 'script' column to keep main CSV manageable
    df_light = df.drop(columns=["script"])
    
    # 3. Fetch TMDB metadata per IMDB ID
    if TMDB_API_KEY != "YOUR_TMDB_API_KEY_HERE":
        log.info(f"Fetching TMDB metadata for {len(df)} movies...")
        log.info("Estimated time: ~{:.0f} minutes".format(len(df) * RATE_LIMIT * 2 / 60))
        
        tmdb_records = []
        for _, row in tqdm(df.iterrows(), total=len(df), desc="TMDB metadata"):
            tmdb_data = fetch_tmdb_by_imdb_id(row["imdb_id"])
            tmdb_records.append(tmdb_data)
        
        tmdb_df = pd.DataFrame(tmdb_records)
        
        # Merge: drop duplicate id columns from tmdb_df before merging
        tmdb_df = tmdb_df.drop(columns=["imdb_id"], errors="ignore")
        df_final = pd.concat([df_light.reset_index(drop=True),
                               tmdb_df.reset_index(drop=True)], axis=1)
    else:
        log.warning("No TMDB API key set. Skipping metadata fetch.")
        log.warning("Set TMDB_API_KEY env variable to enable enrichment.")
        df_final = df_light
    
    # 4. Save CSV (without raw script text)
    csv_path = OUTPUT_DIR / "moviesum_enriched.csv"
    df_final.drop(columns=["summary"], errors="ignore").to_csv(
        csv_path, index=False, encoding="utf-8"
    )
    log.info(f"CSV saved → {csv_path} ({len(df_final)} rows)")
    
    # 5. Save full JSON (with Wikipedia summaries, without raw XML scripts)
    json_records = df_final.to_dict(orient="records")
    # Add summary back into JSON records
    for i, rec in enumerate(json_records):
        rec["summary"] = df.iloc[i]["summary"]
        # Parse JSON string fields back to lists for JSON output
        for field in ["genres", "keywords", "top_cast", "directors",
                      "writers", "origin_countries", "spoken_languages",
                      "production_companies", "production_countries",
                      "unique_characters"]:
            if field in rec and isinstance(rec[field], str):
                try:
                    rec[field] = json.loads(rec[field])
                except (json.JSONDecodeError, TypeError):
                    pass
    
    json_path = OUTPUT_DIR / "moviesum_enriched.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(json_records, f, ensure_ascii=False, indent=2, default=str)
    log.info(f"JSON saved → {json_path}")
    
    # 6. Print dataset summary
    print("\n" + "="*60)
    print("MOVIESUM DATASET SUMMARY")
    print("="*60)
    print(f"Total movies:           {len(df_final)}")
    print(f"Training split:         {len(df_final[df_final['split']=='train'])}")
    print(f"Validation split:       {len(df_final[df_final['split']=='validation'])}")
    print(f"Test split:             {len(df_final[df_final['split']=='test'])}")
    print(f"\nScript word count:")
    print(f"  Mean:  {df_final['script_word_count'].mean():.0f} words")
    print(f"  Min:   {df_final['script_word_count'].min()}")
    print(f"  Max:   {df_final['script_word_count'].max()}")
    print(f"\nWikipedia summary:")
    print(f"  Mean:  {df_final['summary_word_count'].mean():.0f} words")
    print(f"  Scenes per movie (mean): {df_final['scene_count'].mean():.0f}")
    print(f"  Dialogues per movie (mean): {df_final['dialogue_count'].mean():.0f}")
    
    if "release_year" in df_final.columns:
        year_valid = df_final["release_year"].dropna()
        print(f"\nYear range (from movie_name): "
              f"{year_valid.min()} – {year_valid.max()}")
    
    if "genres" in df_final.columns:
        from collections import Counter
        all_genres = []
        for g in df_final["genres"].dropna():
            try:
                all_genres.extend(json.loads(g) if isinstance(g, str) else g)
            except:
                pass
        top_genres = Counter(all_genres).most_common(15)
        print(f"\nTop genres (from TMDB):")
        for genre, count in top_genres:
            print(f"  {genre:<20} {count}")
    
    print(f"\nOutput files:")
    print(f"  {csv_path}")
    print(f"  {json_path}")
    print(f"  {OUTPUT_DIR}/moviesum_script_texts.jsonl")
    print("="*60)
    
    return df_final


if __name__ == "__main__":
    df = run_pipeline()
