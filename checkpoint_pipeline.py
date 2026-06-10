"""
Checkpoint-enabled version of the MovieSum pipeline.
Saves progress every 100 movies so you can resume if the run fails.

Usage:
    python checkpoint_pipeline.py
    
    # To resume from checkpoint:
    python checkpoint_pipeline.py --resume
"""

import os
import sys
import json
import time
import logging
import argparse
import requests
import pandas as pd
from pathlib import Path
from tqdm import tqdm
from datasets import load_dataset

# Re-use all functions from main script
sys.path.insert(0, str(Path(__file__).parent))
from download_moviesum import (
    download_moviesum, parse_script_xml,
    fetch_tmdb_by_imdb_id, clean_title, extract_year_from_name,
    TMDB_API_KEY, OUTPUT_DIR
)

CHECKPOINT_FILE = OUTPUT_DIR / "tmdb_checkpoint.json"
CHECKPOINT_EVERY = 100  # Save every N movies

log = logging.getLogger(__name__)

def load_checkpoint():
    if CHECKPOINT_FILE.exists():
        with open(CHECKPOINT_FILE) as f:
            data = json.load(f)
        log.info(f"Loaded checkpoint: {len(data)} movies already fetched")
        return data
    return {}

def save_checkpoint(results: dict):
    with open(CHECKPOINT_FILE, "w") as f:
        json.dump(results, f)

def run_with_checkpoint(df: pd.DataFrame) -> pd.DataFrame:
    """Fetch TMDB metadata with checkpoint support."""
    checkpoint = load_checkpoint()
    
    tmdb_records = {}
    tmdb_records.update(checkpoint)
    
    movies_to_fetch = [
        (i, row) for i, row in df.iterrows()
        if row["imdb_id"] not in tmdb_records
    ]
    
    log.info(f"Already fetched: {len(tmdb_records)}")
    log.info(f"Remaining: {len(movies_to_fetch)}")
    
    for count, (i, row) in enumerate(tqdm(movies_to_fetch, desc="TMDB fetch")):
        imdb_id = row["imdb_id"]
        tmdb_data = fetch_tmdb_by_imdb_id(imdb_id)
        tmdb_records[imdb_id] = tmdb_data
        
        if (count + 1) % CHECKPOINT_EVERY == 0:
            save_checkpoint(tmdb_records)
            log.info(f"Checkpoint saved at {count+1} movies")
    
    # Final save
    save_checkpoint(tmdb_records)
    
    # Build ordered DataFrame
    tmdb_list = [tmdb_records.get(row["imdb_id"], {}) for _, row in df.iterrows()]
    return pd.DataFrame(tmdb_list)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--resume", action="store_true",
                        help="Resume from checkpoint")
    args = parser.parse_args()
    
    if not args.resume and CHECKPOINT_FILE.exists():
        print(f"Checkpoint found at {CHECKPOINT_FILE}")
        resp = input("Resume from checkpoint? [y/N]: ")
        if resp.lower() == "y":
            args.resume = True
    
    df = download_moviesum()
    df["title_clean"]    = df["movie_name"].apply(clean_title)
    df["year_from_name"] = df["movie_name"].apply(extract_year_from_name)
    df["summary_word_count"] = df["summary"].apply(lambda x: len((x or "").split()))
    
    print("Parsing XML scripts...")
    from download_moviesum import parse_script_xml
    script_stats = [parse_script_xml(row.get("script","")) for _, row in tqdm(df.iterrows(), total=len(df))]
    script_df = pd.DataFrame(script_stats)
    meta_cols = ["scene_count","dialogue_count","stage_direction_count",
                 "character_count","unique_characters","script_word_count","parse_error"]
    df = pd.concat([df, script_df[meta_cols]], axis=1)
    
    # Save script texts
    script_text_df = pd.DataFrame({
        "imdb_id": df["imdb_id"],
        "movie_name": df["movie_name"],
        "dialogue_text": script_df["dialogue_text"],
        "description_text": script_df["description_text"],
        "stage_direction_text": script_df["stage_direction_text"],
    })
    script_text_df.to_json(OUTPUT_DIR / "moviesum_script_texts.jsonl",
                           orient="records", lines=True)
    
    df_light = df.drop(columns=["script"])
    
    if TMDB_API_KEY != "YOUR_TMDB_API_KEY_HERE":
        tmdb_df = run_with_checkpoint(df)
        tmdb_df = tmdb_df.drop(columns=["imdb_id"], errors="ignore")
        df_final = pd.concat([df_light.reset_index(drop=True),
                               tmdb_df.reset_index(drop=True)], axis=1)
    else:
        print("WARNING: No TMDB_API_KEY set. Saving without metadata enrichment.")
        df_final = df_light
    
    # Save outputs
    df_final.drop(columns=["summary"], errors="ignore").to_csv(
        OUTPUT_DIR / "moviesum_enriched.csv", index=False, encoding="utf-8"
    )
    
    records = df_final.to_dict(orient="records")
    for i, rec in enumerate(records):
        rec["summary"] = df.iloc[i]["summary"]
        for field in ["genres","keywords","top_cast","directors","writers",
                      "origin_countries","spoken_languages","production_companies",
                      "production_countries","unique_characters"]:
            if field in rec and isinstance(rec[field], str):
                try: rec[field] = json.loads(rec[field])
                except: pass
    
    with open(OUTPUT_DIR / "moviesum_enriched.json", "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=2, default=str)
    
    print(f"\nDone! Files saved to {OUTPUT_DIR}/")
    print(f"  moviesum_enriched.csv  ({len(df_final)} rows)")
    print(f"  moviesum_enriched.json")
    print(f"  moviesum_script_texts.jsonl")
