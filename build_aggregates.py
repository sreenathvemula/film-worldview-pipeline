"""
build_aggregates.py
===================
After all per-movie scoring is complete, build:
  - decade_trends.csv   (mean intensity per axis × decade)
  - year_trends.csv     (mean intensity per axis × year, years with ≥ 3 films)
  - plots/decade_heatmap.png
  - plots/theme_trends_by_year.png
  - plots/faith_erosion_arc.png
  - plots/top_bottom_GodTranscendence.png

Reads:
  scored.csv          (aggregated by the scoring session)
  ../moviesum_output/moviesum_enriched.json   (for release_year fallback)

Run:  python build_aggregates.py
"""

from __future__ import annotations
import json, sys
from pathlib import Path

import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import seaborn as sns

HERE       = Path(__file__).resolve().parent
SCORED_CSV = HERE / "scored.csv"
ENRICHED   = HERE.parent / "moviesum_output" / "moviesum_enriched.json"
PLOTS_DIR  = HERE / "plots"
PLOTS_DIR.mkdir(exist_ok=True)

THEME_NAMES = [
    "GodTranscendence","MoralOrder","HumanDignity","DisorientedDesire",
    "CovenantOrder","AuthorityJustice","RedemptionHope","StewardshipCreation",
]
THEME_COLORS = {
    "GodTranscendence":    "#2E86AB",
    "MoralOrder":          "#9B2226",
    "HumanDignity":        "#06D6A0",
    "DisorientedDesire":   "#EF476F",
    "CovenantOrder":       "#F4A261",
    "AuthorityJustice":    "#780000",
    "RedemptionHope":      "#52796F",
    "StewardshipCreation": "#4CC9F0",
}
PLOT_STYLE = {
    "figure.facecolor": "#F7F6F2",
    "axes.facecolor":   "#F7F6F2",
    "axes.spines.top":  False,
    "axes.spines.right": False,
    "axes.grid":        True,
    "grid.alpha":       0.25,
    "grid.linewidth":   0.5,
}


def load() -> pd.DataFrame:
    if not SCORED_CSV.exists():
        print(f"ERROR: {SCORED_CSV} not found — run scoring first", file=sys.stderr)
        sys.exit(1)
    df = pd.read_csv(SCORED_CSV)
    # Backfill missing year from enriched JSON via imdb_id, if necessary
    if "year" not in df.columns or df["year"].isna().any():
        enr = json.loads(ENRICHED.read_text(encoding="utf-8"))
        ymap = {r["imdb_id"]: int(r.get("release_year") or r.get("year_from_name") or 0)
                for r in enr if r.get("imdb_id")}
        df["year"] = df["imdb_id"].map(ymap).fillna(0).astype(int)
    return df


def decade_trends(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["decade"] = (df["year"].astype(int) // 10 * 10).astype(str) + "s"
    rows = []
    for d in sorted(df["decade"].unique()):
        sub = df[df["decade"] == d]
        row = {"decade": d, "n_films": len(sub)}
        for cat in THEME_NAMES:
            mp = sub[f"{cat}_present"] == 1
            row[f"{cat}_avgint"] = sub.loc[mp, f"{cat}_intensity"].mean() if mp.any() else 0.0
            row[f"{cat}_pct"]    = mp.mean() * 100
        row["weighted_composite_avg"] = sub["weighted_composite"].dropna().mean()
        rows.append(row)
    return pd.DataFrame(rows)


def year_trends(df: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for y in sorted(df["year"].dropna().astype(int).unique()):
        sub = df[df["year"] == y]
        if len(sub) < 3:  # too few films for stable mean
            continue
        row = {"year": int(y), "n_films": len(sub)}
        for cat in THEME_NAMES:
            mp = sub[f"{cat}_present"] == 1
            row[f"{cat}_avgint"] = sub.loc[mp, f"{cat}_intensity"].mean() if mp.any() else 0.0
        rows.append(row)
    return pd.DataFrame(rows)


def plot_decade_heatmap(d: pd.DataFrame) -> None:
    int_cols = [f"{c}_avgint" for c in THEME_NAMES if f"{c}_avgint" in d.columns]
    heat = d.set_index("decade")[int_cols].copy()
    heat.columns = [c.replace("_avgint", "") for c in heat.columns]
    with plt.rc_context(PLOT_STYLE):
        fig, ax = plt.subplots(figsize=(20, 7))
        sns.heatmap(heat.T, cmap="RdYlGn", vmin=0, vmax=10, annot=True, fmt=".1f",
                    linewidths=0.4, ax=ax,
                    cbar_kws={"label": "Avg Intensity  (10=biblical, 0=anti-Christian)"})
        ax.set_title("MovieSum — Decade Worldview Fingerprint\nGREEN = biblically-aligned   RED = eroded",
                     fontsize=13, fontweight="bold", pad=12)
        ax.tick_params(axis="x", rotation=0)
        plt.tight_layout()
        fig.savefig(PLOTS_DIR / "decade_heatmap.png", dpi=200, bbox_inches="tight")
        plt.close()


def plot_theme_trends_by_year(y: pd.DataFrame) -> None:
    with plt.rc_context(PLOT_STYLE):
        fig, ax = plt.subplots(figsize=(18, 8))
        for t in THEME_NAMES:
            col = f"{t}_avgint"
            if col not in y.columns: continue
            sm = y.set_index("year")[col].rolling(5, center=True, min_periods=2).mean()
            ax.plot(y["year"], sm, color=THEME_COLORS[t], linewidth=2,
                    label=t, marker="o", markersize=3, alpha=0.85)
        ax.set_ylim(0, 10); ax.axhline(5, color="#aaa", linestyle="--", alpha=0.5)
        ax.set_title("MovieSum — Theme Trends Over Time  (5-yr rolling avg)",
                     fontsize=13, fontweight="bold")
        ax.set_xlabel("Year"); ax.set_ylabel("Avg Intensity")
        ax.legend(fontsize=8, ncol=4, loc="upper right", framealpha=0.7)
        ax.xaxis.set_major_locator(mticker.MultipleLocator(5))
        ax.tick_params(axis="x", rotation=45)
        plt.tight_layout()
        fig.savefig(PLOTS_DIR / "theme_trends_by_year.png", dpi=200, bbox_inches="tight")
        plt.close()


def plot_faith_erosion_arc(y: pd.DataFrame) -> None:
    focus = ["GodTranscendence","RedemptionHope","CovenantOrder","HumanDignity","MoralOrder"]
    with plt.rc_context(PLOT_STYLE):
        fig, ax = plt.subplots(figsize=(16, 7))
        for t in focus:
            col = f"{t}_avgint"
            if col not in y.columns: continue
            sm = y.set_index("year")[col].rolling(7, center=True, min_periods=3).mean()
            ax.plot(y["year"], sm, color=THEME_COLORS[t], linewidth=2.5, label=t, alpha=0.9)
            ax.fill_between(y["year"], sm, alpha=0.07, color=THEME_COLORS[t])
        ax.set_ylim(0, 10); ax.axhline(5, color="#aaa", linestyle="--", alpha=0.4)
        ax.set_title("Christian Worldview Erosion Arc — MovieSum  (7-yr rolling avg)",
                     fontsize=13, fontweight="bold")
        ax.set_xlabel("Year"); ax.set_ylabel("Rolling Avg Intensity")
        ax.legend(fontsize=9, loc="upper right", framealpha=0.7)
        ax.xaxis.set_major_locator(mticker.MultipleLocator(5))
        ax.tick_params(axis="x", rotation=45)
        plt.tight_layout()
        fig.savefig(PLOTS_DIR / "faith_erosion_arc.png", dpi=200, bbox_inches="tight")
        plt.close()


def plot_top_bottom(df: pd.DataFrame, theme: str = "GodTranscendence", n: int = 10) -> None:
    col = f"{theme}_intensity"
    if col not in df.columns: return
    sub = df[df[f"{theme}_present"] == 1].copy()
    if len(sub) < n * 2: return
    top    = sub.nlargest(n, col)[["title","year","weighted_composite",col]]
    bottom = sub.nsmallest(n, col)[["title","year","weighted_composite",col]]
    with plt.rc_context(PLOT_STYLE):
        fig, axes = plt.subplots(1, 2, figsize=(18, 5))
        for ax, data, label, color in [
            (axes[0], top,    f"Top {n} most biblical",  "#52796F"),
            (axes[1], bottom, f"Bottom {n} most eroded", "#EF476F"),
        ]:
            labels = [f"{str(r.title)[:30]} ({int(r.year)})" for r in data.itertuples()]
            bars   = ax.barh(labels, data[col].values, color=color, alpha=0.85)
            ax.set_xlim(0, 10); ax.set_xlabel("Intensity")
            ax.set_title(f"{theme} — {label}", fontsize=11, fontweight="bold")
            ax.invert_yaxis()
            ax.bar_label(bars, fmt="%.1f", padding=3, fontsize=9)
        plt.suptitle(f"MovieSum — {theme}: Most vs. Least Biblical", fontsize=13, fontweight="bold", y=1.02)
        plt.tight_layout()
        fig.savefig(PLOTS_DIR / f"top_bottom_{theme}.png", dpi=200, bbox_inches="tight")
        plt.close()


def main() -> int:
    df = load()
    print(f"Loaded {len(df)} scored films")
    d = decade_trends(df); d.to_csv(HERE / "decade_trends.csv", index=False)
    y = year_trends(df);   y.to_csv(HERE / "year_trends.csv",   index=False)
    print(f"Wrote decade_trends.csv ({len(d)} decades), year_trends.csv ({len(y)} years)")
    plot_decade_heatmap(d);          print("  ✓ decade_heatmap.png")
    plot_theme_trends_by_year(y);    print("  ✓ theme_trends_by_year.png")
    plot_faith_erosion_arc(y);       print("  ✓ faith_erosion_arc.png")
    plot_top_bottom(df, "GodTranscendence", 10); print("  ✓ top_bottom_GodTranscendence.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
