"""
build_packets.py
================
One-shot driver. Reads the four MovieSum data files and writes
one self-contained Markdown packet per movie into ./packets/.

Inputs  (../moviesum_output/)
  moviesum_enriched.csv          (all metadata, one row per movie)
  moviesum_enriched.json         (same + full Wikipedia summary)
  moviesum_script_texts.jsonl    (full dialogue/description/stage-direction text)
  pipeline.log                   (TMDB fetch warnings — folded into packet provenance)

Output  (./packets/<safe_name>.md)
  Markdown packet, ~120K chars median, with EVERY field per movie.
  No truncation. No summarisation. Sonnet reads the entire packet
  for each scoring pass — full context, full evidence.

Run    :  python build_packets.py
Idempotent — overwrites existing packets each run.
"""

from __future__ import annotations
import csv, json, re, sys
from pathlib import Path
from collections import defaultdict

HERE     = Path(__file__).resolve().parent
DATA_DIR = HERE.parent / "moviesum_output"
PACKETS  = HERE / "packets"
INDEX    = HERE / "index.csv"
PACKETS.mkdir(parents=True, exist_ok=True)

CSV_PATH    = DATA_DIR / "moviesum_enriched.csv"
JSON_PATH   = DATA_DIR / "moviesum_enriched.json"
JSONL_PATH  = DATA_DIR / "moviesum_script_texts.jsonl"
LOG_PATH    = DATA_DIR / "pipeline.log"
PDF_REL     = "../2025 - Saxena - MovieSum - An Abstractive Summarization Dataset for Movie Screenplays.pdf"


def safe_name(name: str, imdb_id: str = "") -> str:
    """Filesystem-safe filename — keep readable, strip Windows-illegal chars.
    Append imdb_id suffix to disambiguate movies whose movie_name collides
    after character normalisation (e.g. '(500) Days of Summer')."""
    s = re.sub(r"[^\w.\-]+", "_", name).strip("._")
    s = s[:110] if len(s) > 110 else s
    if imdb_id:
        s = f"{s}__{imdb_id}"
    return s


def load_log_hits() -> dict[str, list[str]]:
    """Map imdb_id / tmdb_id → list of pipeline.log lines mentioning it."""
    hits: dict[str, list[str]] = defaultdict(list)
    if not LOG_PATH.exists():
        return hits
    pat = re.compile(r"(tt\d{6,}|/movie/\d+|/find/tt\d+)")
    for line in LOG_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
        for m in pat.findall(line):
            key = m.replace("/movie/", "tmdb:").replace("/find/", "")
            hits[key].append(line.strip())
    return hits


def load_jsonl_index() -> dict[str, dict]:
    """movie_name → {dialogue_text, description_text, stage_direction_text}."""
    idx: dict[str, dict] = {}
    with JSONL_PATH.open("r", encoding="utf-8") as f:
        for line in f:
            o = json.loads(line)
            idx[o["movie_name"]] = o
    return idx


def fmt_listish(raw) -> str:
    """Render list/dict-ish strings (which the CSV stores as Python-repr) as readable lines."""
    if raw is None or raw == "" or (isinstance(raw, float) and raw != raw):
        return "—"
    if isinstance(raw, (list, tuple)):
        return ", ".join(str(x) for x in raw) or "—"
    s = str(raw).strip()
    if not s or s in ("[]", "{}", "nan", "None"):
        return "—"
    # CSV stores Python-repr; try literal_eval then JSON
    try:
        import ast
        v = ast.literal_eval(s)
        if isinstance(v, list):
            return ", ".join(str(x) for x in v) if v else "—"
        if isinstance(v, dict):
            return json.dumps(v, ensure_ascii=False)
        return str(v)
    except Exception:
        return s


def fmt_cast(raw) -> str:
    """top_cast is stored as a JSON-ish list of {name, character, order}."""
    if not raw:
        return "—"
    try:
        import ast
        items = ast.literal_eval(str(raw)) if isinstance(raw, str) else raw
        if not items:
            return "—"
        return "; ".join(
            f"{c.get('name','?')} as {c.get('character','?')}"
            for c in items[:10]
        )
    except Exception:
        return str(raw)[:500]


def _is_empty(v) -> bool:
    """True if a metadata value is effectively missing (None/NaN/'[]'/empty)."""
    if v is None: return True
    if isinstance(v, float) and v != v: return True  # NaN
    if isinstance(v, (list, dict, tuple)): return len(v) == 0
    s = str(v).strip()
    return s in ("", "[]", "{}", "nan", "None", "—")


# Empirical medians across the 2,200-movie dataset (from _coverage_check.py).
# These let us flag movies that are unusually thin on a given evidence channel.
_MED_SUMMARY_CHARS    = 4_000
_MED_DIALOGUE_CHARS   = 47_000
_MED_DESCRIPTION_CHARS = 65_000
_MED_STAGE_CHARS      = 4_000
# Typical script density is ~150–200 words/minute of runtime.
_TYPICAL_WPM_LOW      = 80
_TYPICAL_WPM_HIGH     = 350


def compute_quality_block(row: dict, jsonl_row: dict | None, log_hits: list[str]) -> str:
    """Build a top-of-packet 'Data quality' block:
    - Always shows concrete coverage metrics so the model knows what evidence it has.
    - Surfaces warnings ONLY when something is actually wrong (no 'none/none/none').
    - Gives explicit confidence-adjustment guidance when flags fire.
    """
    summary_chars  = len(row.get("summary") or "")
    summary_words  = int(row.get("summary_word_count") or 0)
    dialogue_chars = len((jsonl_row or {}).get("dialogue_text", "") or "")
    descr_chars    = len((jsonl_row or {}).get("description_text", "") or "")
    stage_chars    = len((jsonl_row or {}).get("stage_direction_text", "") or "")
    script_words   = int(row.get("script_word_count") or 0)
    runtime_min    = row.get("runtime_minutes")
    try:    runtime_min = float(runtime_min) if runtime_min is not None else None
    except (TypeError, ValueError): runtime_min = None
    wpm = (script_words / runtime_min) if (runtime_min and runtime_min > 0) else None

    # Derived flags
    flags: list[str] = []
    def tick(present: bool, thin: bool = False) -> str:
        if not present: return "MISSING"
        if thin:        return "thin"
        return "ok"

    summary_state    = tick(summary_chars > 0, summary_chars < _MED_SUMMARY_CHARS // 4)
    dialogue_state   = tick(dialogue_chars > 0, dialogue_chars < _MED_DIALOGUE_CHARS // 4)
    descr_state      = tick(descr_chars > 0,    descr_chars    < _MED_DESCRIPTION_CHARS // 4)
    stage_state      = tick(stage_chars > 0,    stage_chars    < _MED_STAGE_CHARS // 4)

    if summary_state == "MISSING":
        flags.append("Wikipedia summary missing - score from screenplay only; lower confidence on plot-resolution axes (RedemptionHope, MoralOrder ending judgements).")
    elif summary_state == "thin":
        flags.append(f"Wikipedia summary is unusually short ({summary_words} words) - the plot resolution may be incomplete; raise reliance on screenplay text.")

    if dialogue_state == "MISSING":
        flags.append("Screenplay dialogue missing - parser likely failed for this XML; score from Wikipedia summary primarily; lower confidence one band.")
    elif dialogue_state == "thin":
        flags.append(f"Screenplay dialogue is unusually thin ({dialogue_chars:,} chars); summary takes priority.")

    if descr_state == "MISSING":
        flags.append("Screenplay scene descriptions missing - the visual/staging evidence is unavailable; lean on dialogue + summary.")
    elif descr_state == "thin":
        flags.append(f"Screenplay scene descriptions thin ({descr_chars:,} chars).")

    if stage_state == "MISSING":
        flags.append("Stage directions missing (low signal channel — usually fine).")

    if wpm is not None and (wpm < _TYPICAL_WPM_LOW or wpm > _TYPICAL_WPM_HIGH):
        flags.append(f"Script density unusual: {wpm:.0f} words/min runtime (typical 150-200). Screenplay may be partial.")

    # TMDB completeness
    tmdb_err     = row.get("tmdb_fetch_error") or ""
    missing_tmdb = []
    for fld in ("director","genres","top_cast","keywords","overview_tmdb"):
        if _is_empty(row.get(fld)):
            missing_tmdb.append(fld)
    if tmdb_err:
        flags.append(f"TMDB metadata incomplete (tmdb_fetch_error: `{tmdb_err}`) - missing fields: {', '.join(missing_tmdb) or 'multiple'}. Director/cast/keywords context unavailable; rely on screenplay + summary only.")
    elif missing_tmdb:
        flags.append(f"Some TMDB fields empty even though fetch succeeded: {', '.join(missing_tmdb)}.")

    # Pipeline log hits (only surface if they fire AND are non-retry)
    real_hits = [h for h in (log_hits or []) if "WARNING" in h and "502" not in h]
    if real_hits:
        flags.append(f"Pipeline log captured {len(real_hits)} non-transient warning(s) for this movie - see appendix.")

    # ---- Render ----
    lines: list[str] = []
    lines.append("## 0. Data quality (READ FIRST - adjust confidence accordingly)\n")
    lines.append("Coverage of each evidence channel:\n")
    lines.append("| Channel | Size | Status |\n|---|---:|---|\n")
    lines.append(f"| Wikipedia plot summary    | {summary_words} words / {summary_chars:,} chars | {summary_state} |\n")
    lines.append(f"| Screenplay dialogue       | {dialogue_chars:,} chars | {dialogue_state} |\n")
    lines.append(f"| Screenplay descriptions   | {descr_chars:,} chars | {descr_state} |\n")
    lines.append(f"| Screenplay stage dirs     | {stage_chars:,} chars | {stage_state} |\n")
    lines.append(f"| Script density            | {wpm:.0f} words/min runtime | {'ok' if (wpm is None or (_TYPICAL_WPM_LOW <= wpm <= _TYPICAL_WPM_HIGH)) else 'unusual'} |\n" if wpm is not None else "| Script density            | (runtime unknown) | n/a |\n")
    lines.append(f"| TMDB metadata             | {'fetch error: ' + tmdb_err if tmdb_err else ('missing fields: ' + ', '.join(missing_tmdb) if missing_tmdb else 'complete')} | {'INCOMPLETE' if (tmdb_err or missing_tmdb) else 'ok'} |\n")
    if flags:
        lines.append("\n**ACTIVE FLAGS - act on these:**\n")
        for f in flags:
            lines.append(f"- {f}\n")
    else:
        lines.append("\n_All evidence channels complete - no quality flags._\n")

    if real_hits:
        lines.append("\n_Pipeline log lines for this movie:_\n")
        for h in real_hits[:10]:
            lines.append(f"- `{h}`\n")
    return "".join(lines) + "\n"


def build_packet(row: dict, jsonl_row: dict | None, log_hits: list[str]) -> str:
    """Compose the full Markdown packet for one movie. No truncation."""
    title       = row.get("title") or row.get("title_clean") or row.get("movie_name") or ""
    year        = row.get("release_year") or row.get("year_from_name") or ""
    movie_name  = row.get("movie_name", "")
    imdb_id     = row.get("imdb_id", "")
    tmdb_id     = row.get("tmdb_id", "")
    summary     = row.get("summary") or ""

    dialogue          = (jsonl_row or {}).get("dialogue_text", "")
    description       = (jsonl_row or {}).get("description_text", "")
    stage_directions  = (jsonl_row or {}).get("stage_direction_text", "")

    parts: list[str] = []
    parts.append(f"# {title} ({year})\n")
    parts.append(
        f"**movie_name:** `{movie_name}`  •  "
        f"**imdb_id:** `{imdb_id}`  •  "
        f"**tmdb_id:** `{tmdb_id}`  •  "
        f"**split:** `{row.get('split','')}`\n\n"
    )

    # ─── Block 0 — Data quality (TOP of packet so model sees flags first) ──
    parts.append(compute_quality_block(row, jsonl_row, log_hits))

    # ─── Block 1 — TMDB & production metadata ────────────────────────────
    parts.append("## 1. Production metadata (TMDB)\n")
    parts.append(
        "| Field | Value |\n|---|---|\n"
        f"| Release date | {row.get('release_date','—')} |\n"
        f"| Runtime (min) | {row.get('runtime_minutes','—')} |\n"
        f"| Status | {row.get('status','—')} |\n"
        f"| Director(s) | {fmt_listish(row.get('directors') or row.get('director'))} |\n"
        f"| Writer(s) | {fmt_listish(row.get('writers') or row.get('writer'))} |\n"
        f"| Composer | {row.get('composer','—') or '—'} |\n"
        f"| Genres | {fmt_listish(row.get('genres'))} |\n"
        f"| MPAA rating | {row.get('mpaa_rating','—') or '—'} |\n"
        f"| Adult | {row.get('adult','')} |\n"
        f"| Original language | {row.get('original_language','—')} |\n"
        f"| Spoken languages | {fmt_listish(row.get('spoken_languages'))} |\n"
        f"| Origin countries | {fmt_listish(row.get('origin_countries'))} |\n"
        f"| Production countries | {fmt_listish(row.get('production_countries'))} |\n"
        f"| Production companies | {fmt_listish(row.get('production_companies'))} |\n"
        f"| Budget (USD) | {row.get('budget_usd','—')} |\n"
        f"| Revenue (USD) | {row.get('revenue_usd','—')} |\n"
        f"| TMDB vote avg | {row.get('tmdb_vote_average','—')} ({row.get('tmdb_vote_count','—')} votes) |\n"
        f"| Popularity score | {row.get('popularity_score','—')} |\n"
        f"| Belongs to collection | {row.get('belongs_to_collection','—') or '—'} |\n"
        f"| Homepage | {row.get('homepage','—') or '—'} |\n"
    )
    parts.append(f"\n**Tagline:** {row.get('tagline','—') or '—'}\n")
    parts.append(f"\n**Top cast:** {fmt_cast(row.get('top_cast'))}\n")
    parts.append(f"\n**TMDB keywords:** {fmt_listish(row.get('keywords'))}\n")
    parts.append(f"\n**TMDB overview:**\n\n> {row.get('overview_tmdb','—') or '—'}\n")

    # ─── Block 2 — Wikipedia plot summary (FULL) ─────────────────────────
    parts.append("\n## 2. Wikipedia plot summary (full)\n")
    parts.append(
        f"_Word count: {row.get('summary_word_count','?')}  •  "
        f"Char count: {row.get('summary_char_count','?')}_\n\n"
    )
    parts.append(summary.strip() if summary else "_(no Wikipedia summary available)_")
    parts.append("\n")

    # ─── Block 3 — Screenplay statistics ─────────────────────────────────
    parts.append("\n## 3. Screenplay structure\n")
    parts.append(
        f"- Scenes: **{row.get('scene_count','?')}**\n"
        f"- Dialogue blocks: **{row.get('dialogue_count','?')}**\n"
        f"- Stage directions: **{row.get('stage_direction_count','?')}**\n"
        f"- Character cues: **{row.get('character_count','?')}**\n"
        f"- Script word count: **{row.get('script_word_count','?')}**\n"
        f"- Unique speaking entities: {fmt_listish(row.get('unique_characters'))}\n"
    )

    # ─── Block 4 — Screenplay — stage directions (FULL) ──────────────────
    parts.append("\n## 4. Screenplay — stage directions (full)\n")
    parts.append("```\n")
    parts.append(stage_directions.strip() if stage_directions else "(empty)")
    parts.append("\n```\n")

    # ─── Block 5 — Screenplay — scene descriptions (FULL) ────────────────
    parts.append("\n## 5. Screenplay — scene descriptions (full)\n")
    parts.append("```\n")
    parts.append(description.strip() if description else "(empty)")
    parts.append("\n```\n")

    # ─── Block 6 — Screenplay — dialogue (FULL) ──────────────────────────
    parts.append("\n## 6. Screenplay — dialogue (full)\n")
    parts.append("```\n")
    parts.append(dialogue.strip() if dialogue else "(empty)")
    parts.append("\n```\n")

    # (Provenance/data-quality is now in Block 0 at top — derived from byte
    # counts and TMDB completeness, not from the always-empty parse_error
    # field. Dataset-level background (Saxena 2025) lives in CLAUDE.md, not
    # in every packet.)
    return "".join(parts)


def main() -> int:
    if not CSV_PATH.exists():
        print(f"ERROR: {CSV_PATH} not found", file=sys.stderr); return 1
    if not JSON_PATH.exists():
        print(f"ERROR: {JSON_PATH} not found", file=sys.stderr); return 1
    if not JSONL_PATH.exists():
        print(f"ERROR: {JSONL_PATH} not found", file=sys.stderr); return 1

    print(f"Indexing screenplays from {JSONL_PATH.name} ...")
    jsonl_idx = load_jsonl_index()
    print(f"  -> {len(jsonl_idx)} screenplay rows indexed")

    print(f"Indexing pipeline.log ...")
    log_hits = load_log_hits()
    print(f"  -> {sum(len(v) for v in log_hits.values())} log lines indexed across {len(log_hits)} keys")

    # Use the JSON file (richer than CSV - it preserves the full summary)
    print(f"Loading {JSON_PATH.name} ...")
    rows = json.loads(JSON_PATH.read_text(encoding="utf-8"))
    print(f"  -> {len(rows)} movies")

    written = skipped = 0
    index_rows = []   # for index.csv
    used_stems: dict[str, int] = {}
    for row in rows:
        movie_name = row.get("movie_name", "")
        if not movie_name:
            skipped += 1; continue
        jsonl_row = jsonl_idx.get(movie_name)
        # Gather log hits keyed by imdb_id (tmdb path keys also included)
        hits = []
        if row.get("imdb_id"):
            hits.extend(log_hits.get(row["imdb_id"], []))
            hits.extend(log_hits.get(row["imdb_id"].replace("tt", "tt:"), []))
        tmdb = row.get("tmdb_id")
        try:
            if tmdb is not None and tmdb == tmdb:  # NaN-safe
                hits.extend(log_hits.get(f"tmdb:{int(float(tmdb))}", []))
        except (TypeError, ValueError):
            pass

        base_stem = safe_name(movie_name, row.get("imdb_id", ""))
        # Disambiguate if the same (movie_name, imdb_id) pair appears twice in the source
        n = used_stems.get(base_stem, 0)
        stem = base_stem if n == 0 else f"{base_stem}_dup{n}"
        used_stems[base_stem] = n + 1

        packet = build_packet(row, jsonl_row, hits)
        out    = PACKETS / f"{stem}.md"
        out.write_text(packet, encoding="utf-8")
        written += 1

        index_rows.append({
            "stem":        stem,
            "packet_path": f"packets/{stem}.md",
            "movie_name":  movie_name,
            "imdb_id":     row.get("imdb_id", ""),
            "title":       row.get("title") or row.get("title_clean") or movie_name,
            "year":        row.get("release_year") or row.get("year_from_name") or "",
            "split":       row.get("split", ""),
            "packet_size": out.stat().st_size,
        })

        if written % 200 == 0:
            print(f"  ... {written} packets written")

    # Master index — pilot/full mode both pull from this.
    import csv as _csv
    with INDEX.open("w", encoding="utf-8", newline="") as f:
        w = _csv.DictWriter(f, fieldnames=list(index_rows[0].keys()))
        w.writeheader(); w.writerows(index_rows)
    print(f"\nWrote {INDEX.name} ({len(index_rows)} rows)")
    print(f"Done. Wrote {written} packets to {PACKETS}/  (skipped {skipped})")
    # Sanity: char-size summary
    sizes = [p.stat().st_size for p in PACKETS.glob("*.md")]
    if sizes:
        sizes.sort()
        n = len(sizes)
        print(f"Packet size (bytes)  min={sizes[0]:,}  p50={sizes[n//2]:,}  p99={sizes[int(n*0.99)]:,}  max={sizes[-1]:,}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
