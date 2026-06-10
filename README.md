# Multi-Agent LLM Pipeline for Thematic Film Analysis

A two-stage system that scores films along an **8-dimension thematic rubric** using LLMs
as structured annotators, then analyzes how those themes trend across a century of cinema.
Stage 1 covers the **IMDb Top 1000** with a local model; Stage 2 scales to the full
**~2,200-film MovieSum screenplay dataset** using a **rubric-driven, multi-agent Claude
pipeline** with automatic JSON validation, batching, and resumable checkpoints.

> **One line:** dataset enrichment (TMDB/Wikipedia) → per-film "packets" (screenplay +
> summary + metadata) → parallel LLM scoring against a 19-rule rubric → schema-validated
> JSON → pandas aggregation → trend visualization.

> ⚠️ **Status:** Stage 1 is complete (1,000 films scored, plots generated). Stage 2 is an
> active run — a validated 25-film pilot is done and the full 2,200-film scoring is in
> progress. This repo is shared as a **methodology + architecture showcase**; the Stage 2
> aggregate figures will land when the run finishes.

---

## Why this is interesting for ML / AI-engineering work

- **Real multi-agent orchestration.** Stage 2 fans out batches of films to parallel LLM
  subagents, each given a self-contained "packet" and a strict output schema, with a
  re-prompt-on-malformed-JSON fallback and a checkpointed work queue — the kind of robust
  batch-LLM pipeline that production annotation actually requires.
- **Rubric engineering as a first-class artifact.** The scoring instrument
  ([`rubric/RUBRIC.md`](rubric/RUBRIC.md)) is a 19-rule, v2.0 framework with explicit
  anti-patterns ("depict ≠ endorse"), score floors/caps, a "vindication test" for earned
  vs. asserted resolution, and epoch calibration. This is the hard part of LLM-as-judge,
  done carefully and documented.
- **Data engineering at dataset scale.** Pulls and enriches the MovieSum dataset (Saxena
  et al., EACL 2025), joins TMDB metadata, scrapes/validates Wikipedia plot summaries, and
  builds 2,200 reproducible scoring packets.
- **Validation before scale.** A 25-film pilot ([`rubric/pilot_report_v1.0.md`](rubric/pilot_report_v1.0.md))
  confirms the rubric behaves (secular films score low on transcendence; the depict≠endorse
  rule fires correctly) *before* committing to the full run.

---

## The 8 thematic dimensions

Each film is scored 0–10 (intensity) with a presence flag, across:

`GodTranscendence` · `MoralOrder` · `HumanDignity` · `DisorientedDesire` ·
`CovenantOrder` · `AuthorityJustice` · `RedemptionHope` · `StewardshipCreation`

These are **content-analysis axes** — they measure which themes a narrative foregrounds
(e.g. whether desire is shown as destructive, whether resolution is *earned*), not a
verdict on the film's quality or the viewer's beliefs.

---

## Stage 1 — IMDb Top 1000 (complete)

1,000 films scored via a local Ollama model over cached Wikipedia plot summaries, with
batching and checkpointed resume.

Sample of the decade trend (`results/decade_trends.csv`, weighted composite):

| Decade | Films | GodTranscendence (avg int) | DisorientedDesire (avg int) | Composite |
|--------|:-----:|:--------------------------:|:---------------------------:|:---------:|
| 1930s | 24 | 3.71 | 6.86 | 5.46 |
| 1970s | 69 | 3.14 | 7.51 | 4.53 |
| 2000s | 207 | 3.78 | 7.00 | 5.28 |
| 2020s | 76 | 4.47 | 6.83 | 5.80 |

![Decade × theme heatmap](assets/decade_heatmap.png)
![Theme trends by year](assets/theme_trends_by_year.png)
![Faith-theme arc over time](assets/faith_erosion_arc.png)

---

## Stage 2 — MovieSum (2,200 screenplays, in progress)

```
MovieSum dataset ──► download_moviesum.py ──► enrich w/ TMDB metadata
        │
        ▼  build_packets.py
   packets/<film>.md   (Wikipedia summary + full screenplay + metadata + quality flags)
        │
        ▼  multi-agent scoring (batches of 5 parallel Claude subagents)
   each subagent reads RUBRIC.md + packet ──► strict JSON verdict
        │  (re-prompt once on malformed JSON; checkpoint to scored/)
        ▼
   scored/<film>.json ──► scored.csv ──► build_aggregates.py ──► decade/year CSVs + plots
```

| File | Purpose |
|------|---------|
| `download_moviesum.py` | fetch + TMDB-enrich the MovieSum dataset |
| `build_packets.py` | assemble per-film scoring packets |
| `build_aggregates.py` | roll scored JSON into decade/year CSVs + figures |
| `MovieTrends.py` | Stage-1 IMDb scoring + plotting |
| `Movie_llm_utils.py` | Ollama call / JSON-extraction / retry helpers |
| `wiki_plot_downloader.py`, `check_synopsis.py` | summary fetching + quality checks |
| `checkpoint_pipeline.py` | resumable incremental scoring |
| `rubric/` | the scoring instrument, worldview context, and pilot validation report |
| `results/`, `assets/` | Stage-1 output CSVs and figures |

## Running it

```bash
pip install -r requirements.txt
cp .env.example .env          # add your TMDB API key (Stage 2 enrichment)

# Stage 1 (local LLM):
ollama pull qwen3:8b
python MovieTrends.py

# Stage 2 packet build:
python download_moviesum.py
python build_packets.py
# scoring is orchestrated by Claude Code subagents per rubric/RUBRIC.md
python build_aggregates.py
```

## Notes & limitations

- LLM scores are estimates against a hand-authored rubric; the rubric's rules
  (depict≠endorse, score caps, vindication test) exist specifically to reduce subjectivity
  and make scoring reproducible, but they encode a defined analytic lens.
- Screenplays and plot summaries are used for analysis and are **not redistributed** here;
  only the rubric, code, and derived scores are included.
- Stage 2 aggregate numbers are preliminary until the full run completes.

---

*Dataset: Saxena, Keller et al., "MovieSum" (EACL 2025). Metadata: TMDB. Summaries: Wikipedia.*
