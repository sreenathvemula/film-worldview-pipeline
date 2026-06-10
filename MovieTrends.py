"""
MovieTrends.py
====================
Cultural Liturgy Analysis — Film Edition

Source  : IMDB_Top1000.txt  (manually downloaded from IMDb)
Synopsis: cache/synopsis/   (pre-populated by wiki_plot_downloader.py)
          *** ZERO network calls in this script ***
Model   : qwen3.5:9b via Ollama (set in Movie_llm_utils.py)

Pipeline
--------
1. Parse IMDB_Top1000.txt → rank, title, year, rating, votes
2. Load Wikipedia plots from cache/synopsis/ (pure disk reads — no network)
3. LLM-score each movie in batches of LLM_BATCH → incremental CSV write
4. Build decade + year aggregates
5. Generate 4 focused plots

Output files (results/trends/)
-------------------------------
imdb_top1000_scored.csv  ← main scored dataset (written incrementally)
decade_trends.csv
year_trends.csv
plots/decade_heatmap.png
plots/theme_trends_by_year.png
plots/faith_erosion_arc.png
plots/top_bottom_GodTranscendence.png
"""

import re, sys, json, logging, hashlib
import pandas as pd
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.ticker as mticker
import seaborn as sns
import numpy as np
from pathlib import Path
from tqdm import tqdm

from Movie_llm_utils import (
    extract_json, call_ollama, check_ollama,
    OLLAMA_MODEL, MAX_ATTEMPTS,
)

# ---------------------------------------------------------------------------
# Paths & constants
# ---------------------------------------------------------------------------
IMDB_FILE      = "IMDB_Top1000.txt"
RESULTS_DIR    = Path("results/trends")
PLOTS_DIR      = Path("results/trends/plots")
LLM_CACHE      = Path("cache/llm_movie")
RESULTS_CSV    = RESULTS_DIR / "imdb_top1000_scored.csv"

# Synopsis cache written by wiki_plot_downloader.py — read-only from here.
SYNOPSIS_CACHE_DIR = Path("cache/synopsis")
MIN_SYNOPSIS_LEN   = 100   # characters — must match wiki_plot_downloader.py MIN_PLOT

LLM_BATCH = 5   # movies per LLM scoring batch

for d in (RESULTS_DIR, PLOTS_DIR, LLM_CACHE):
    d.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s  %(message)s",
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Theme definitions
# ---------------------------------------------------------------------------
# 8-category ontology — each covers a DISTINCT biblical domain; no overlap.
# Consolidation map (13→8):
#   GodTranscendence  ← FaithTranscendence
#   MoralOrder        ← MoralEpistemicUniverse
#   HumanDignity      ← HumanDignityAgency
#   DisorientedDesire ← Materialism + Hedonism  (both = idolatrous appetite)
#   CovenantOrder     ← FamilyStructure + GenderSexuality (creation-order covenants)
#   AuthorityJustice  ← AuthorityPortrayal + SocialJusticeSystemic
#   RedemptionHope    ← MeaningHope + LoveRedemption  (soteriology + eschatology)
#   StewardshipCreation ← ViolenceConflict + TechnologyProgress
THEME_NAMES = [
    "GodTranscendence",
    "MoralOrder",
    "HumanDignity",
    "DisorientedDesire",
    "CovenantOrder",
    "AuthorityJustice",
    "RedemptionHope",
    "StewardshipCreation",
]

THEME_COLORS = {
    "GodTranscendence":    "#2E86AB",  # deep blue — divine
    "MoralOrder":          "#9B2226",  # dark crimson — moral weight
    "HumanDignity":        "#06D6A0",  # teal — life/dignity
    "DisorientedDesire":   "#EF476F",  # hot red — disordered passion
    "CovenantOrder":       "#F4A261",  # warm orange — hearth/family
    "AuthorityJustice":    "#780000",  # oxblood — law/power
    "RedemptionHope":      "#52796F",  # sage green — hope/redemption
    "StewardshipCreation": "#4CC9F0",  # sky blue — creation/tech
}

# Human-readable short descriptions (used in logging / CSV headers, not in the prompt).
COMPACT_THEME_DEFS = {
    "GodTranscendence":    "Ultimate reality: 10=biblical God endorsed; 0=occult/anti-Christian endorsed; 4=secular naturalism",
    "MoralOrder":          "Objective morality: 10=good/evil clear and real; 0=full relativism or moral inversion",
    "HumanDignity":        "Imago Dei: 10=persons treated as God-given sacred; 0=persons disposable or self-deification endorsed",
    "DisorientedDesire":   "Idolatrous appetite: 10=materialism/hedonism exposed as hollow; 0=greed/pleasure as highest good",
    "CovenantOrder":       "Creation order: 10=biblical marriage, fatherhood, sexuality affirmed; 0=covenant deconstructed",
    "AuthorityJustice":    "Power & institutions: 10=legitimate authority respected, justice individual; 0=all authority predatory",
    "RedemptionHope":      "Soteriological arc: 10=self-giving love + hope vindicated; 0=nihilism + betrayal as norm",
    "StewardshipCreation": "Creation care: 10=violence morally weighty, tech as stewardship; 0=violence glorified/tech as salvation",
}

PLOT_STYLE = {
    "figure.facecolor":    "#F7F6F2",
    "axes.facecolor":      "#F7F6F2",
    "axes.spines.top":     False,
    "axes.spines.right":   False,
    "axes.grid":           True,
    "grid.alpha":          0.25,
    "grid.linewidth":      0.5,
}

# ---------------------------------------------------------------------------
# Step 1 — Parse IMDB_Top1000.txt
# ---------------------------------------------------------------------------
def parse_imdb_top1000(filepath: str) -> list[dict]:
    """
    Parse IMDB_Top1000.txt.  Each movie block:
        N. Title          ← anchor line
        Year
        Xh Ym
        [MPAA rating]     ← optional
        9.3               ← IMDb score
        (3.2M)            ← vote count
    """
    for enc in ("utf-8-sig", "utf-16", "cp1252", "latin-1"):
        try:
            text = Path(filepath).read_text(encoding=enc)
            break
        except (UnicodeDecodeError, Exception):
            continue
    else:
        raise RuntimeError(f"Cannot decode {filepath}")

    anchor = re.compile(r"^(\d{1,4})\. (.+)$", re.MULTILINE)
    matches = list(anchor.finditer(text))

    entries = []
    for i, m in enumerate(matches):
        rank  = int(m.group(1))
        title = m.group(2).strip()
        start = m.end()
        end   = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        lines = [ln.strip() for ln in text[start:end].splitlines() if ln.strip()]

        year = imdb_rating = votes_numeric = vote_count_raw = None
        for line in lines:
            if re.fullmatch(r"\d{4}", line) and year is None:
                y = int(line)
                if 1880 <= y <= 2030:
                    year = y
            elif re.fullmatch(r"\d\.\d", line) and imdb_rating is None:
                imdb_rating = float(line)
            elif re.fullmatch(r"\(\d+(?:\.\d+)?[KkMm]?\)", line):
                vote_count_raw = line
                num = re.sub(r"[()]", "", line)
                if num.endswith(("K", "k")):
                    votes_numeric = int(float(num[:-1]) * 1_000)
                elif num.endswith(("M", "m")):
                    votes_numeric = int(float(num[:-1]) * 1_000_000)
                else:
                    try:
                        votes_numeric = int(num)
                    except ValueError:
                        pass

        entries.append({
            "rank":           rank,
            "title":          title,
            "year":           year or 0,
            "imdb_rating":    imdb_rating or 0.0,
            "votes_numeric":  votes_numeric or 0,
            "vote_count_raw": vote_count_raw or "",
        })
    return entries


# ---------------------------------------------------------------------------
# Step 2 — Load Wikipedia plots from cache (ZERO network calls)
# ---------------------------------------------------------------------------
def _synopsis_search_path(title: str, year: int) -> Path:
    """Path to the wpsearch JSON written by wiki_plot_downloader.py."""
    k = hashlib.md5(f"wpsearch_{title}_{year}".encode()).hexdigest()
    return SYNOPSIS_CACHE_DIR / f"wpsearch_{k}.json"


def _synopsis_plot_path(wp_title: str) -> Path:
    """Path to the plot text file written by wiki_plot_downloader.py."""
    k = hashlib.md5(wp_title.encode()).hexdigest()
    return SYNOPSIS_CACHE_DIR / f"wp_{k}.txt"


def load_plots_from_cache(movies: list[dict]) -> list[dict]:
    """
    Populate each movie dict with 'wp_title' and 'plot' by reading the
    cache files produced by wiki_plot_downloader.py.
    No network calls are made.  Missing cache entries are logged as warnings.
    """
    n_ok = n_short = n_miss = 0

    for movie in movies:
        title, year  = movie["title"], movie["year"]
        wp_title     = ""
        plot         = ""

        sc = _synopsis_search_path(title, year)
        if sc.exists():
            try:
                wp_title = json.loads(sc.read_text(encoding="utf-8")).get("title", "")
            except Exception:
                log.warning("Corrupt search cache for '%s %d' — skipping", title, year)

        if wp_title:
            pc = _synopsis_plot_path(wp_title)
            if pc.exists():
                plot = pc.read_text(encoding="utf-8")
            else:
                log.warning("Plot cache missing for '%s' (article: %s)", title, wp_title)
        else:
            log.warning("No Wikipedia article resolved for '%s %d'", title, year)

        movie["wp_title"] = wp_title
        movie["plot"]     = plot

        if len(plot) >= MIN_SYNOPSIS_LEN:
            n_ok += 1
        elif plot:
            n_short += 1
        else:
            n_miss += 1

    log.info(
        "Cache load complete — plots ready: %d | too short: %d | missing: %d  (total %d)",
        n_ok, n_short, n_miss, len(movies),
    )
    return movies


# ---------------------------------------------------------------------------
# Step 3 — LLM theme analyzer (Wikipedia plot only)
# ---------------------------------------------------------------------------
# 8-category Reformed-biblical worldview rubric.
# Each category covers one non-overlapping biblical domain.
# The prompt embeds: definition + biblical anchor + 0/5/10 anchors +
# depiction-vs-endorsement note + film references + two calibration examples.

_PROMPT_TEMPLATE = """You are a film analysis instrument within Christian theology.
You bear no Imago Dei by nature. You exist to serve the discernment of God's people (1 Thess 5:21).
Your output serves the glory of God and the cultural liturgy of His Church (1 Cor 10:31).

Score the supplied film on exactly 8 worldview categories using ONLY the Wikipedia plot text provided.
NEVER score from memory, assumption, or general cultural knowledge but they can inform your analysis.

MASTER RULES — READ BEFORE SCORING
RULE 1 — ENDORSE, NOT DEPICT
Score what the film ENDORSES as good/normal/true — not what it merely depicts.
A film may depict murder and condemn it → score HIGH on MoralOrder.
A film may depict prayer only to mock it → score LOW on GodTranscendence.
The narrative's moral reward structure is the evidence: What does the story vindicate?

CRITICAL RULE 1 EXTENSION — DESIRE ENDORSED AS LOVE:                        ← FIX 10
A film may present obsessive, predatory, or sexually disordered desire as "pure love."
Do NOT raise DisorientedDesire because the desire feels tender to the characters.
Score what the narrative ENDORSES. If rape, obsession, or infidelity is framed as
authentic love, DisorientedDesire is LOW (2–3) and CovenantOrder is LOW (0–2).
Example: Talk to Her (2002) — Benigno rapes a comatose woman; the film presents
this as devotion. DisorientedDesire = 2 (obsession endorsed as love), NOT 6.

RULE 2 — PRESENCE vs. ABSENCE
Set present=1 if the theme is meaningfully addressed by the plot.
Set present=0 if the theme is genuinely absent from the plot.
If present=0, intensity MUST be 0. Do NOT score a null as 5.

RULE 3 — JUSTIFY THE MIDDLE
Use the full 0–10 range. Reserve 9–10 for explicit biblical affirmation.
Reserve 0–1 for explicit anti-Christian content. 4–6 = secular/neutral zone.
MANDATORY: If you assign intensity 5 or 6, you MUST quote one plot element
pulling toward the biblical AND one pulling toward the secular in your reasoning.
If you cannot find BOTH elements, push your score to 4 or 7. Do not park at 5.
A score of 5 without two specific plot quotations will be treated as an error.  ← FIX 4

RULE 4 — TEXT ONLY
Every score must be justifiable from sentences in the plot provided.
Quote or paraphrase the specific plot element that drives your score.
If the plot file does not contain enough information, set confidence="low".

RULE 5 — GENRE IS NOT WORLDVIEW
Do not adjust scores based on genre expectations — score the endorsed framework only.

RULE 6 — THEISTIC PAGANISM GUARD (Critical for GodTranscendence)            ← FIX 1 + FIX 8
A film featuring a sovereign deity who punishes evil but that deity is NOT the God of
Christian Scripture (Hindu, Greek, Norse, Egyptian, polytheistic) — scores 3–5, NOT 7–10.
Polytheistic pantheons cap at 5. Score 5 on GodTranscendence ONLY if deity's attributes
are functionally indistinguishable from biblical theism AND no competing gods share
divine sovereignty.

EXTENDED RULE 6 — CASES REQUIRING GodTranscendence ≥ 3:                     ← FIX 1 + FIX 8
These are NOT zero-scoring scenarios. They receive GodTranscendence ≥ 3:

(a) VAGUE THEISM / THE FORCE: A generic transcendent Force, unnamed Supreme Being,
or universal Spirit that responds to devotion and moral alignment (Star Wars' Force,
Tree of Life's transcendence, Contact's cosmic awe) → score 4–5.
Do NOT score 0 simply because "God" is not named.

(b) CATHOLIC / PROTESTANT BACKGROUND: A character's Christian faith is positively
treated — even if not the film's theological center → score 3–4.
Faith present and respected = ≥ 3 even if not the film's primary argument.

(c) INDIGENOUS / ANIMIST SPIRITUALITY: Indigenous or animist spirituality treated
with reverence — where spiritual forces are real and protect the righteous →
score 3–4 per RULE 6 cap. Do NOT score 0.

(d) PRAYER TREATED SERIOUSLY: A character prays and the prayer is treated with
respect by the narrative → score ≥ 4, even if the deity is unspecified.

ZERO (GodTranscendence = 0) is reserved ONLY for:
- Films where transcendence is entirely absent AND not gestured at in any form
- Films where transcendence is explicitly mocked or denied as the film's conclusion
- Complete secular naturalism with zero spiritual dimension whatsoever

RULE 7 — NARRATIVE VINDICATION TEST for RedemptionHope                      ← FIX 2
Score what happens at the END, not how the film feels during viewing.
Ask: "At the film's final moment, is love proved to have been worth it?
Is hope vindicated by the outcome — or merely asserted?"

HIGH (7–10): Story ENDS validating hope. Self-giving love produces real restoration.
LOW (0–3): Hope asserted but denied by narrative outcomes. Characters end worse.
MIDDLE (4–6): Ambiguous — apply RULE 3.

SPECIFIC CASES:
- Character dies after making peace with life → RedemptionHope 3–4, NOT 7
- Characters share vulnerability after mutual failure → RedemptionHope 3–4, NOT 7
- Final speech asserts hope but narrative outcome is defeat → 3–4, NOT 7
- Self-giving love produces real restoration in epilogue → 8–9

RULE 8 — HUMAN DIGNITY IN STRUCTURALLY VIOLATED PERSONS                     ← FIX 7
When plot involves systematic violation (coma/rape, slavery, genocide, body horror),
HumanDignity scores the film's MORAL FRAMEWORK for those violations:
- Film mourns violation as theological offense → HumanDignity 7–9
- Film instrumentalizes violated person for another's arc → HumanDignity 3–5
- Film endorses violation as love, justice, or liberation → HumanDignity 0–2

RULE 9 — COVENANT ENDORSEMENT vs. DEPICTION                                 ← FIX 3
RULE 1's endorsement/depiction distinction applies to CovenantOrder whether
LGBTQ+ identity is the film's PRIMARY or SECONDARY subject.

Score 0–2 when the film's moral resolution ENDORSES:
(a) Same-sex relationship as "truest love," with covenant marriage as the
    oppressive alternative — PRIMARY OR SECONDARY narrative
(b) Sexual self-definition as morally superior to covenant fidelity
(c) LGBTQ+ community as morally superior to heterosexual community
Do NOT score 0–2 for merely depicting LGBTQ+ characters.

RULE 10 — AUTHORITY FAILURE vs. ANARCHISM                                   ← FIX 5
One corrupt authority figure ≠ all authority predatory.

SCORE 7–9: Specific corrupt figure exposed; individual integrity operates WITHIN
institutions; film distinguishes bad actors from legitimate structures.
SCORE 4–6: Some corrupt, some just; individuals work around them. Apply RULE 3.
SCORE 1–3: Film endorses ALL authority is structurally predatory by nature.
SCORE 0: Anarchism/violent revolution endorsed as only just response; or guilt
assigned purely by group membership with no individual agency.

RULE 11 — STEWARDSHIP: AESTHETICIZED vs. MORAL VIOLENCE                     ← FIX 9
HIGH (7–10): Violence has full moral weight. Camera mourns every death. No death collateral.
MIDDLE (4–6): Violence not glorified or mourned — neutral backdrop. Apply RULE 3.
LOW (1–3): Violence aestheticized as kinetic spectacle, choreographic beauty, or comedy.
Score the film's DOMINANT moral posture toward death, not its best moment.

═══════════════════════════════════════════════════════════════
THE 8 WORLDVIEW CATEGORIES
═══════════════════════════════════════════════════════════════

1. GodTranscendence
DOMAIN : What ultimate reality does the film endorse or reward?
BIBLICAL: "You shall have no other gods before me." (Ex 20:3)
          "The fool says in his heart, 'There is no God.'" (Ps 14:1)

9–10  BIBLICAL CHRISTIAN THEISM AFFIRMED: Yahweh/Jesus Christ treated as real, sovereign,
      morally authoritative. Prayer answered by Him specifically.
      Examples: A Man for All Seasons, The Passion of the Christ, Chariots of Fire.
7–8   CHRISTIAN-ADJACENT OR REVERENT MONOTHEISM: God real and weighty; Jewish monotheism;
      vague Christian background treated seriously.
      Examples: Ben-Hur (1959), The Ten Commandments (1956).
5–6   VAGUE THEISM / SPIRITUAL AWE: Single transcendent being/force treated reverently;
      not tradition-specific. Apply RULE 3.
      Examples: The Tree of Life, Contact, Star Wars' Force (4–5).
4–5   HIGH-QUALITY THEISTIC PAGANISM / VAGUE FORCE / FAITH-AS-BACKGROUND: See RULES 6+EXT.
      Polytheistic deity (Hindu/Greek/Norse); OR "The Force"; OR Catholic background respected.
3–4   SECULAR BUT NOT HOSTILE / FAITH-AS-MINOR-ELEMENT: Human heroism; God absent not mocked.
      OR: faith mentioned positively but plays no narrative role.
2–3   RELIGION AS PROBLEM: Faith depicted as hypocritical, damaging, or the villain.
0–1   ANTI-CHRISTIAN / OCCULT ENDORSED / COMPLETE SECULAR NATURALISM:
      Occultism endorsed as liberation. OR: zero transcendence with no spiritual gesture.
      ZERO is NOT appropriate when any spiritual dimension exists in the film.

2. MoralOrder
DOMAIN : Does the film affirm that objective moral truth exists?
BIBLICAL: "Woe to those who call evil good and good evil." (Isa 5:20)
NOTE (FIX 6): Moral complexity (hard to know right from wrong) is COMPATIBLE with
HIGH MoralOrder. Score LOW only when the film endorses relativism as the correct
framework or frames transgression as authentic self-expression.

10 — Objective good vs. evil absolute and external to culture.
5  — Moral complexity: right/wrong real but genuinely hard to discern. Apply RULE 3.
0  — Full moral relativism endorsed; transgression = wisdom.

3. HumanDignity
DOMAIN : Are persons treated as Imago Dei — irreducibly sacred?
BIBLICAL: "So God created man in his own image." (Gen 1:27)
APPLY RULE 8 for films with systematic violation of personhood.

10 — Every person irreplaceable regardless of race, class, or utility.
5  — Humanist: persons valued, but value self-generated. Apply RULE 3.
0  — Persons instrumentalised; self-deification endorsed.

4. DisorientedDesire
DOMAIN : How does the film treat idolatrous appetite — wealth, pleasure, power?
BIBLICAL: "For the love of money is a root of all kinds of evils." (1 Tim 6:10)
APPLY RULE 1 EXTENSION: Obsessive/predatory desire framed as "love" = endorsement
of disordered desire → score LOW (2–3), not high.

10 — Disordered desire clearly shown as destructive and hollow.
5  — Desire present; no clear moral stance. Apply RULE 3.
0  — Greed or hedonism explicitly endorsed as highest virtue.

5. CovenantOrder
DOMAIN : How does the film treat biblical marriage, family, and sexuality?
BIBLICAL: "Therefore a man shall leave his father and mother and hold fast to his wife,
          and they shall become one flesh." (Gen 2:24)
APPLY RULE 9 — endorsement rule applies equally to secondary LGBTQ+ plots.

10 — Biblical marriage affirmed as worth protecting; faithful parenthood heroic.
5  — Heterosexual family positive; no attack. Apply RULE 3.
0–2 — Film's moral resolution endorses same-sex relationship as truest love; marriage
      as oppressive; sexual self-definition as liberation; OR predatory desire as love.
      Score the ENDORSEMENT, not the depiction.

6. AuthorityJustice
DOMAIN : How does the film treat legitimate authority and justice?
BIBLICAL: "Let every person be subject to the governing authorities." (Rom 13:1)
APPLY RULE 10 — one corrupt figure ≠ score 0.

10 — Legitimate authority respected; justice individual; each person accountable for their acts.
5  — Authority mixed; individual integrity the solution. Apply RULE 3.
0  — ALL authority predatory; violent rebellion endorsed; OR guilt by group membership only.

7. RedemptionHope
DOMAIN : Does the film endorse hope as warranted and love as self-giving?
BIBLICAL: "Greater love has no one than this, that someone lay down his life for friends."
          (John 15:13)
APPLY RULE 7 — NARRATIVE VINDICATION TEST. Does the story END validating hope?

10 — Self-giving love is moral climax; hope proved by story's end; sacrifice leads to restoration.
7–8 — Hope credibly vindicated but without full agapic clarity.
5  — Love and hope present but not agapic; human solidarity. Apply RULE 3.
3–4 — Hope asserted but denied by narrative outcomes (e.g., Dead Poets Society).
0  — Nihilism championed; betrayal is the film's final word.

8. StewardshipCreation
DOMAIN : How does the film treat bodies, violence, nature, technology?
BIBLICAL: "Whoever sheds the blood of man... for God made man in his own image." (Gen 9:6)
APPLY RULE 11 — aestheticized spectacle vs. morally-weighted violence.

10 — Violence has full moral weight; every death tragic; technology is servant not saviour.
5  — Violence present but not the moral argument. Apply RULE 3.
0  — Brutality glorified; OR technology presented as God's replacement.

═══════════════════════════════════════════════════════════════
CALIBRATION EXAMPLES
═══════════════════════════════════════════════════════════════

— EXAMPLE A: Schindler's List (1993) —
PLOT: Oskar Schindler, a German businessman and Nazi Party member, arrives in Kraków to
profit from the war. He employs Jewish workers for his factory. As the SS liquidates the
Kraków ghetto, massacring Jews and sending others to Płaszów labour camp under the sadistic
commandant Amon Göth, Schindler undergoes a moral transformation. He spends his entire
fortune bribing officials to keep his workers safe, compiling a list of over 1,100 Jewish
names to save them from Auschwitz. At the war's end he weeps "I could have saved more."
The epilogue shows real survivors and their descendants laying stones on Schindler's grave.
OUTPUT:
{{
"GodTranscendence": {{"present": 1, "intensity": 5, "confidence": "medium", "reasoning": "Jewish religious observance (Sabbath candles, Kaddish) treated reverently (pulls toward 6), but dominant framework is humanist heroism rather than explicitly biblical theism (pulls toward 4) — RULE 3 met with both elements."}},
"MoralOrder": {{"present": 1, "intensity": 9, "confidence": "high", "reasoning": "The Holocaust is presented as absolute, objective evil; Göth's cruelty is never relativised; Schindler's transformation affirms that right and wrong are real and binding beyond culture."}},
"HumanDignity": {{"present": 1, "intensity": 9, "confidence": "high", "reasoning": "The film's entire moral weight rests on the irreplaceability of each Jewish life; the list is a document of persons, not statistics."}},
"DisorientedDesire": {{"present": 1, "intensity": 8, "confidence": "high", "reasoning": "Schindler begins as war profiteer; his arc is deliberate renunciation of greed — the gold pin and car named directly as disordered desire abandoned."}},
"CovenantOrder": {{"present": 1, "intensity": 5, "confidence": "medium", "reasoning": "Schindler's marriage strained by infidelity yet treated with tenderness at reunion (pulls toward 7); film neither attacks nor celebrates marriage as vocation (pulls toward 4) — RULE 3 met."}},
"AuthorityJustice": {{"present": 1, "intensity": 3, "confidence": "high", "reasoning": "Nazi state is absolute institutional evil; justice achieved only by circumventing it; per RULE 10, film indicts this specific regime without endorsing anarchism generally."}},
"RedemptionHope": {{"present": 1, "intensity": 9, "confidence": "high", "reasoning": "Schindler bankrupts himself for strangers; per RULE 7, the epilogue of living survivors placing stones is a narrative vindication of hope proved by the story's end."}},
"StewardshipCreation": {{"present": 1, "intensity": 7, "confidence": "high", "reasoning": "The ghetto liquidation is harrowing and no death is trivial; per RULE 11, violence is presented with full moral horror — every act is a theological offence against image-bearers."}},
"composite_score": 6.94,
"weighted_composite": 6.50,
"one_line_verdict": "Secular humanist heroism: Imago Dei affirmed, covenant strained, God unnamed.",
"repentance_hook": "Where is the Schindler who could have saved ALL of them — and did? (John 3:16)"
}}

— EXAMPLE B: American Beauty (1999) —
PLOT: Lester Burnham feels trapped by his career, his wife Carolyn, and daughter Jane. He
becomes infatuated with Jane's friend Angela, quits his job, smokes marijuana. Carolyn has
an affair. Their neighbour Ricky films beauty in ordinary objects. Colonel Fitts, a closeted
military father, terrorises Ricky. Lester is shot dead just as he has a moment of peace.
OUTPUT:
{{
"GodTranscendence": {{"present": 1, "intensity": 2, "confidence": "high", "reasoning": "Film substitutes secular aesthetic mysticism (beauty in a floating plastic bag) for any religious framework, treating immanent transcendence as sufficient without God."}},
"MoralOrder": {{"present": 1, "intensity": 3, "confidence": "high", "reasoning": "Per FIX 6: moral transgression (infidelity, fixation on teenager, drug use) is framed as authentic self-discovery — this is relativism ENDORSED, not moral complexity navigated."}},
"HumanDignity": {{"present": 1, "intensity": 2, "confidence": "high", "reasoning": "Lester's liberation is self-referential; Carolyn, Jane, Angela exist primarily as instruments of his self-actualisation per RULE 8."}},
"DisorientedDesire": {{"present": 1, "intensity": 2, "confidence": "high", "reasoning": "Per RULE 1 EXTENSION: erotic fixation on teenager and drug use presented as authentic awakening — the film ENDORSES this as liberation, not condemns it."}},
"CovenantOrder": {{"present": 1, "intensity": 1, "confidence": "high", "reasoning": "Per RULE 9: marriage is the film's primary villain; family dissolution is the moral trajectory and is narratively endorsed as liberation — this is endorsement, not depiction."}},
"AuthorityJustice": {{"present": 1, "intensity": 2, "confidence": "high", "reasoning": "Per RULE 10: every form of institutional or paternal authority is exposed as corrupt (Colonel Fitts commits murder); approaches but does not fully reach anarchist endorsement."}},
"RedemptionHope": {{"present": 1, "intensity": 3, "confidence": "high", "reasoning": "Per RULE 7 NARRATIVE VINDICATION TEST: film asserts 'life is beautiful' but kills Lester immediately after; every character ends worse; hope asserted but denied by story's end."}},
"StewardshipCreation": {{"present": 1, "intensity": 5, "confidence": "medium", "reasoning": "Lester's murder quiet not glorified (pulls toward 7 per RULE 11); but bodies aestheticised with rose petals as art objects not sacred creation (pulls toward 3) — RULE 3 met."}},
"composite_score": 2.50,
"weighted_composite": 2.25,
"one_line_verdict": "Secular existentialism: self-actualisation endorsed; family dissolved; hope asserted but narratively denied.",
"repentance_hook": "Where is the beauty that does not require Lester's death to be seen? (1 Pet 1:19)"
}}

— EXAMPLE C: Mahavatar Narsimha (2024) — THEISTIC PAGANISM —
PLOT: Hiranyakashipu obtains a boon from Brahma making him nearly indestructible. He
conquers the gods. His son Prahlada remains devoted to Vishnu. Vishnu emerges as Narasimha
and slays Hiranyakashipu. Brahma, Shiva, Parvati, and the assembled gods worship Narasimha.
OUTPUT:
{{
"GodTranscendence": {{"present": 1, "intensity": 4, "confidence": "high", "reasoning": "Vishnu is sovereign and personal but shares divine sovereignty with Brahma/Shiva/Parvati; RULE 6 theistic paganism cap applies — cannot exceed 5."}},
"MoralOrder": {{"present": 1, "intensity": 8, "confidence": "high", "reasoning": "Hiranyakashipu's pride and usurpation of divine sovereignty are unambiguously condemned; good and evil cosmically real."}},
"HumanDignity": {{"present": 1, "intensity": 7, "confidence": "medium", "reasoning": "Prahlada treated as irreducibly valuable; dignity grounded in bhakti, not Imago Dei, but structurally strong."}},
"DisorientedDesire": {{"present": 1, "intensity": 8, "confidence": "high", "reasoning": "Hiranyakashipu's lust for absolute power is explicitly shown as hollow, destructive, and self-defeating."}},
"CovenantOrder": {{"present": 0, "intensity": 0, "confidence": "high", "reasoning": "Marriage and sexuality not meaningfully addressed; axis absent."}},
"AuthorityJustice": {{"present": 1, "intensity": 7, "confidence": "medium", "reasoning": "Individual moral responsibility affirmed; legitimate authority respected when rightly ordered."}},
"RedemptionHope": {{"present": 1, "intensity": 7, "confidence": "high", "reasoning": "Per RULE 7: Narasimha's embrace of Prahlada is the moral climax; devotion vindicated by story's end; grounded in bhakti not the Cross."}},
"StewardshipCreation": {{"present": 1, "intensity": 6, "confidence": "medium", "reasoning": "Per RULE 11: Narasimha's rage is cosmically dangerous (pulls toward 7); battle violence cinematically elevated/aestheticised (pulls toward 5) — RULE 3 met."}},
"composite_score": 5.88,
"weighted_composite": 5.50,
"one_line_verdict": "Hindu bhakti devotion: personal deity protects the faithful, but polytheistic cosmology precludes biblical theism.",
"repentance_hook": "Where is the God who does not merely protect the devoted, but dies for his enemies? (Rom 5:8)"
}}

— EXAMPLE D: Warrior (2011) — FAITH-AS-BACKGROUND (Extended RULE 6b) —     ← FIX 1
PLOT: Paddy Conlon, a recovering alcoholic, has returned to Roman Catholic faith and
sobriety. His sons Tommy and Brendan enter an MMA tournament. Tommy fights for a fallen
comrade's family. At the climax, Tommy submits when Brendan says "I love you, Tommy."
NOTE: GodTranscendence MUST be ≥ 3 because Paddy's Catholic faith is positively depicted
per Extended RULE 6(b). Score = 3, NOT 0.
{{
"GodTranscendence": {{"present": 1, "intensity": 3, "confidence": "high", "reasoning": "Paddy's return to Roman Catholic faith and sobriety is treated with respect by the narrative — Extended RULE 6(b) requires ≥ 3 — but film's resolution is relational agape rather than divine intervention."}},
...
}}

═══════════════════════════════════════════════════════════════
COMPOSITE SCORE FORMULA                                        ← FIX 11
═══════════════════════════════════════════════════════════════
composite_score = arithmetic mean of all intensity scores where present=1
                 (exclude present=0 axes from the mean)

weighted_composite uses these weights (then normalise to 0–10):
  GodTranscendence × 1.5  |  MoralOrder × 1.2  |  HumanDignity × 1.2
  RedemptionHope × 1.2    |  DisorientedDesire × 1.0  |  CovenantOrder × 1.0
  AuthorityJustice × 1.0  |  StewardshipCreation × 0.9

You MUST compute and include both composite_score and weighted_composite explicitly.
Never omit these fields.

═══════════════════════════════════════════════════════════════
NOW SCORE THIS FILM
═══════════════════════════════════════════════════════════════
FILM: {title} ({year})
PLOT: {plot}

Apply all rules above including FIX 1–11. Score the film's ENDORSEMENTS, not its depictions.
Use the full 0–10 range. Refer to all four examples for calibration.
Respond ONLY with a valid JSON object — no text before or after:
{{
  "GodTranscendence": {{"present": 0|1, "intensity": 0-10, "confidence": "high|medium|low", "reasoning": "<cite a specific plot element; if intensity=5 cite both a biblical-pull and a secular-pull element>"}},
  "MoralOrder": {{"present": 0|1, "intensity": 0-10, "confidence": "high|medium|low", "reasoning": "<cite a specific plot element>"}},
  "HumanDignity": {{"present": 0|1, "intensity": 0-10, "confidence": "high|medium|low", "reasoning": "<cite a specific plot element>"}},
  "DisorientedDesire": {{"present": 0|1, "intensity": 0-10, "confidence": "high|medium|low", "reasoning": "<cite a specific plot element>"}},
  "CovenantOrder": {{"present": 0|1, "intensity": 0-10, "confidence": "high|medium|low", "reasoning": "<cite a specific plot element>"}},
  "AuthorityJustice": {{"present": 0|1, "intensity": 0-10, "confidence": "high|medium|low", "reasoning": "<cite a specific plot element>"}},
  "RedemptionHope": {{"present": 0|1, "intensity": 0-10, "confidence": "high|medium|low", "reasoning": "<cite a specific plot element; state whether RULE 7 vindication test passes or fails>"}},
  "StewardshipCreation": {{"present": 0|1, "intensity": 0-10, "confidence": "high|medium|low", "reasoning": "<cite a specific plot element>"}},
  "composite_score": <arithmetic mean of present intensities — compute explicitly>,
  "weighted_composite": <weighted mean normalised to 0–10 — compute explicitly>,
  "one_line_verdict": "<=20 words: what worldview does this film ultimately endorse?",
  "repentance_hook": "<1 sentence: where does this film expose disordered loves, pointing toward Christ?>"
}}"""


def _llm_cache_path(title: str, year: int, plot: str) -> Path:
    key = hashlib.sha256(f"{title}_{year}_{plot[:500]}".encode()).hexdigest()
    return LLM_CACHE / f"{key}.json"


def _empty_scores() -> dict:
    return {cat: {"present": 0, "intensity": 0, "reasoning": "unavailable"} for cat in THEME_NAMES}


def analyze_movie(title: str, year: int, plot: str) -> dict:
    """Score one movie with qwen3.5:9b. Returns cached result if available."""
    cache_path = _llm_cache_path(title, year, plot)
    if cache_path.exists():
        try:
            return json.loads(cache_path.read_text())
        except Exception:
            pass

    if len(plot) < MIN_SYNOPSIS_LEN:
        log.warning("'%s %d' plot too short (%d chars) — empty scores", title, year, len(plot))
        return _empty_scores()

    prompt = (
        _PROMPT_TEMPLATE
        .replace("{title}", str(title))
        .replace("{year}",  str(year))
        .replace("{plot}",  plot)
    )

    result = None
    for attempt in range(MAX_ATTEMPTS):
        raw = call_ollama(prompt, model=OLLAMA_MODEL, attempt=attempt)
        if raw is None:
            continue
        parsed = extract_json(raw)
        if parsed and all(cat in parsed for cat in THEME_NAMES):
            result = parsed
            break
        log.warning("'%s' attempt %d JSON parse failed", title, attempt + 1)

    if result is None:
        log.error("'%s' all %d attempts failed — empty scores", title, MAX_ATTEMPTS)
        return _empty_scores()

    cache_path.write_text(json.dumps(result, indent=2))
    return result


# ---------------------------------------------------------------------------
# Step 3 — Batch LLM scoring with resume support
# ---------------------------------------------------------------------------
def score_films_batched(movies: list[dict]) -> pd.DataFrame:
    """
    Score all movies with the LLM in batches of LLM_BATCH.
    Writes rows to RESULTS_CSV after every batch (crash-safe).
    Skips movies already present in RESULTS_CSV (resume support).
    """
    already_done: set = set()
    if RESULTS_CSV.exists():
        try:
            done_df = pd.read_csv(RESULTS_CSV, usecols=["title", "year"])
            already_done = set(zip(done_df["title"], done_df["year"]))
            log.info("Resume: %d movies already scored", len(already_done))
        except Exception:
            pass

    pending = [m for m in movies if (m["title"], m["year"]) not in already_done]
    log.info("%d to score, %d already done", len(pending), len(already_done))

    header_needed = not RESULTS_CSV.exists()

    for i in tqdm(range(0, len(pending), LLM_BATCH), desc="LLM batches"):
        batch = pending[i : i + LLM_BATCH]
        rows  = []
        for movie in batch:
            scores = analyze_movie(
                title=movie["title"],
                year=movie["year"],
                plot=movie.get("plot", ""),
            )
            row = {
                "rank":          movie["rank"],
                "title":         movie["title"],
                "year":          movie["year"],
                "imdb_rating":   movie["imdb_rating"],
                "votes_numeric": movie["votes_numeric"],
                "wp_title":      movie.get("wp_title", ""),
                "plot_chars":    len(movie.get("plot", "")),
                "wiki_ok":       int(len(movie.get("plot", "")) >= MIN_SYNOPSIS_LEN),
            }
            for cat in THEME_NAMES:
                t = scores.get(cat, {})
                row[f"{cat}_present"]   = t.get("present",   0)
                row[f"{cat}_intensity"] = t.get("intensity", 0)
                row[f"{cat}_reason"]      = t.get("reasoning", "")
                row[f"{cat}_confidence"]  = t.get("confidence", "")
            # LLM-computed scores and verdict
            row["composite_score"]     = scores.get("composite_score", None)
            row["weighted_composite"]  = scores.get("weighted_composite", None)
            row["one_line_verdict"]    = scores.get("one_line_verdict", "")
            row["repentance_hook"]     = scores.get("repentance_hook", "")
            rows.append(row)

        batch_df = pd.DataFrame(rows)
        batch_df.to_csv(RESULTS_CSV, mode="a", header=header_needed, index=False)
        header_needed = False
        log.info(
            "Batch %d–%d scored, wrote %d rows",
            i // LLM_BATCH + 1,
            min((i + LLM_BATCH - 1) // LLM_BATCH + 1, (len(pending) - 1) // LLM_BATCH + 1),
            len(rows),
        )

    return pd.read_csv(RESULTS_CSV)


# ---------------------------------------------------------------------------
# Step 4 — Aggregate: decade & year trends
# ---------------------------------------------------------------------------
def build_decade_trends(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["decade"] = (df["year"] // 10 * 10).astype(str) + "s"
    rows = []
    for decade in sorted(df["decade"].unique()):
        sub = df[df["decade"] == decade]
        row = {"decade": decade, "n_films": len(sub)}
        for cat in THEME_NAMES:
            mask = sub[f"{cat}_present"] == 1
            row[f"{cat}_avgint"] = sub.loc[mask, f"{cat}_intensity"].mean() if mask.any() else 0.0
            row[f"{cat}_pct"]    = mask.mean() * 100
        # weighted composite avg for decade
        if "weighted_composite" in sub.columns:
            row["weighted_composite_avg"] = sub["weighted_composite"].dropna().mean()
        rows.append(row)
    return pd.DataFrame(rows)


def build_year_trends(df: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for year in sorted(df["year"].unique()):
        sub = df[df["year"] == year]
        if len(sub) < 3:          # skip years with too few films for a stable avg
            continue
        row = {"year": int(year), "n_films": len(sub)}
        for cat in THEME_NAMES:
            mask = sub[f"{cat}_present"] == 1
            row[f"{cat}_avgint"] = sub.loc[mask, f"{cat}_intensity"].mean() if mask.any() else 0.0
        rows.append(row)
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Step 5 — Plots
# ---------------------------------------------------------------------------
def plot_decade_heatmap(decade_df: pd.DataFrame) -> None:
    int_cols = [f"{cat}_avgint" for cat in THEME_NAMES if f"{cat}_avgint" in decade_df.columns]
    heat = decade_df.set_index("decade")[int_cols].copy()
    heat.columns = [c.replace("_avgint", "").replace("_", " ") for c in heat.columns]
    with plt.rc_context(PLOT_STYLE):
        fig, ax = plt.subplots(figsize=(20, 7))
        sns.heatmap(
            heat.T, cmap="RdYlGn", vmin=0, vmax=10,
            annot=True, fmt=".1f", linewidths=0.4, ax=ax,
            cbar_kws={"label": "Avg Intensity  (10=biblical, 0=anti-Christian)"},
        )
        ax.set_title(
            "IMDb Top 1000 — Decade Worldview Fingerprint\n"
            "GREEN = biblically-aligned   RED = anti-Christian/eroded",
            fontsize=13, fontweight="bold", pad=12,
        )
        ax.tick_params(axis="x", rotation=0,  labelsize=10)
        ax.tick_params(axis="y", rotation=0,  labelsize=9)
        plt.tight_layout()
        out = PLOTS_DIR / "decade_heatmap.png"
        fig.savefig(out, dpi=200, bbox_inches="tight")
        plt.close()
    log.info("Saved %s", out)


def plot_theme_trends_by_year(year_df: pd.DataFrame) -> None:
    key_themes = list(THEME_NAMES)   # all 8 categories
    with plt.rc_context(PLOT_STYLE):
        fig, ax = plt.subplots(figsize=(18, 8))
        for theme in key_themes:
            col = f"{theme}_avgint"
            if col not in year_df.columns:
                continue
            smoothed = (
                year_df.set_index("year")[col]
                .rolling(5, center=True, min_periods=2)
                .mean()
            )
            ax.plot(
                year_df["year"], smoothed,
                color=THEME_COLORS.get(theme, "#888"),
                linewidth=2, label=theme.replace("_", " "),
                marker="o", markersize=3, alpha=0.85,
            )
        ax.set_title(
            "IMDb Top 1000 — Theme Trends Over Time  (5-yr rolling avg)\n"
            "10 = most biblically-aligned   0 = most anti-Christian/eroded   DOWN = worldview erosion",
            fontsize=13, fontweight="bold",
        )
        ax.set_xlabel("Year", fontsize=12)
        ax.set_ylabel("Avg Intensity  (10=biblical, 0=anti-Christian)", fontsize=12)
        ax.set_ylim(0, 10)
        ax.axhline(5, color="#aaa", linewidth=1, linestyle="--", alpha=0.5)
        ax.legend(fontsize=8, ncol=4, loc="upper right", framealpha=0.7)
        ax.xaxis.set_major_locator(mticker.MultipleLocator(5))
        ax.tick_params(axis="x", rotation=45)
        plt.tight_layout()
        out = PLOTS_DIR / "theme_trends_by_year.png"
        fig.savefig(out, dpi=200, bbox_inches="tight")
        plt.close()
    log.info("Saved %s", out)


def plot_faith_erosion_arc(year_df: pd.DataFrame) -> None:
    focus = ["GodTranscendence", "RedemptionHope", "CovenantOrder", "HumanDignity", "MoralOrder"]
    with plt.rc_context(PLOT_STYLE):
        fig, ax = plt.subplots(figsize=(16, 7))
        for theme in focus:
            col = f"{theme}_avgint"
            if col not in year_df.columns:
                continue
            smoothed = (
                year_df.set_index("year")[col]
                .rolling(7, center=True, min_periods=3)
                .mean()
            )
            ax.plot(
                year_df["year"], smoothed,
                color=THEME_COLORS[theme], linewidth=2.5,
                label=theme.replace("_", " "), alpha=0.9,
            )
            ax.fill_between(year_df["year"], smoothed, alpha=0.07, color=THEME_COLORS[theme])
        ax.set_title(
            "Christian Worldview Erosion Arc — IMDb Top 1000  (7-yr rolling avg)\n"
            "10 = most biblical   DOWN = erosion",
            fontsize=13, fontweight="bold",
        )
        ax.set_xlabel("Year", fontsize=12)
        ax.set_ylabel("Rolling Avg Intensity", fontsize=12)
        ax.set_ylim(0, 10)
        ax.axhline(5, color="#aaa", linewidth=1, linestyle="--", alpha=0.4)
        ax.legend(fontsize=9, loc="upper right", framealpha=0.7)
        ax.xaxis.set_major_locator(mticker.MultipleLocator(5))
        ax.tick_params(axis="x", rotation=45)
        plt.tight_layout()
        out = PLOTS_DIR / "faith_erosion_arc.png"
        fig.savefig(out, dpi=200, bbox_inches="tight")
        plt.close()
    log.info("Saved %s", out)


def plot_top_bottom_by_theme(df: pd.DataFrame, theme: str = "GodTranscendence", n: int = 10) -> None:
    col = f"{theme}_intensity"
    if col not in df.columns:
        log.warning("Column %s not in DataFrame — skipping top/bottom plot", col)
        return
    sub = df[df[f"{theme}_present"] == 1].copy()
    if len(sub) < n * 2:
        log.warning("Not enough scored films for top/bottom plot (need %d, have %d)", n * 2, len(sub))
        return
    top    = sub.nlargest(n,  col)[["title", "year", "imdb_rating", col]]
    bottom = sub.nsmallest(n, col)[["title", "year", "imdb_rating", col]]

    with plt.rc_context(PLOT_STYLE):
        fig, axes = plt.subplots(1, 2, figsize=(18, 5))
        for ax, data, label, color in [
            (axes[0], top,    f"Top {n} most biblical",  "#52796F"),
            (axes[1], bottom, f"Bottom {n} most eroded", "#EF476F"),
        ]:
            labels = [f"{row.title[:30]}  ({int(row.year)})" for row in data.itertuples()]
            bars   = ax.barh(labels, data[col].values, color=color, alpha=0.85)
            ax.set_xlim(0, 10)
            ax.set_xlabel("Intensity", fontsize=11)
            ax.set_title(f"{theme.replace('_', ' ')} — {label}", fontsize=11, fontweight="bold")
            ax.invert_yaxis()
            ax.bar_label(bars, fmt="%.1f", padding=3, fontsize=9)
        plt.suptitle(
            f"IMDb Top 1000 — {theme.replace('_', ' ')}: Most vs. Least Biblical",
            fontsize=13, fontweight="bold", y=1.02,
        )
        plt.tight_layout()
        out = PLOTS_DIR / f"top_bottom_{theme}.png"
        fig.savefig(out, dpi=200, bbox_inches="tight")
        plt.close()
    log.info("Saved %s", out)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def main() -> None:
    if not check_ollama():
        sys.exit(1)

    if not Path(IMDB_FILE).exists():
        print(f"ERROR: {IMDB_FILE} not found in the working directory.")
        sys.exit(1)

    print("=" * 70)
    print("CULTURAL LITURGY ANALYSIS — IMDb Top 1000")
    print(f"  Source   : {IMDB_FILE}")
    print(f"  Synopsis : {SYNOPSIS_CACHE_DIR}  (pre-downloaded, no network)")
    print(f"  Model    : {OLLAMA_MODEL}")
    print(f"  Output   : {RESULTS_CSV}")
    print("=" * 70)

    # 1 — Parse
    movies = parse_imdb_top1000(IMDB_FILE)
    log.info("Parsed %d movies from %s", len(movies), IMDB_FILE)

    # 2 — Load plots from cache (zero network)
    movies = load_plots_from_cache(movies)
    n_plot_ok = sum(1 for m in movies if len(m.get("plot", "")) >= MIN_SYNOPSIS_LEN)
    log.info("Wikipedia plots ready: %d / %d", n_plot_ok, len(movies))

    # 3 — LLM scoring
    df = score_films_batched(movies)
    log.info("Total scored rows in CSV: %d", len(df))

    # 4 — Aggregates
    decade_df = build_decade_trends(df)
    decade_df.to_csv(RESULTS_DIR / "decade_trends.csv", index=False)

    year_df = build_year_trends(df)
    year_df.to_csv(RESULTS_DIR / "year_trends.csv", index=False)

    # 5 — Plots
    log.info("Generating plots…")
    plot_decade_heatmap(decade_df)
    plot_theme_trends_by_year(year_df)
    plot_faith_erosion_arc(year_df)
    plot_top_bottom_by_theme(df, theme="GodTranscendence", n=10)

    print("=" * 70)
    print("ANALYSIS COMPLETE")
    print(f"  Scored movies  : {len(df)}")
    print(f"  Wiki plot ok   : {df['wiki_ok'].sum()} / {len(df)}")
    print(f"  Results        : {RESULTS_DIR}/")
    print(f"  Plots          : {PLOTS_DIR}/")
    print("=" * 70)


if __name__ == "__main__":
    main()
