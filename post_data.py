"""Post Data (blog) collection — SweepPick / BurrPick.

Separate from the Video Inputs flow: scrapes the full dp-page
dataset a blog post needs (identity, offer, rating/review summary,
Top highlights, bullets, description/A+, product information,
variants, comparison table, gallery + description images) and
packs it as post-data-<site>-<keyword>-<date>.zip under
outputs-post-data/. Price/rating/review data is INTERNAL ONLY
(Associates rule without Creator API) and is labelled as such in
every output file. Amazon images are reference material for AI
representative images — never hosted on the sites.

The pure helpers (parsers/shapers/zip builder) are unit-tested in
test_run.py --post-data-tests without a network. The runner reuses
the Scraper browser profile / US location / dp verdict machinery.
"""

import csv
import datetime
import html as _html
import io
import json
import os
import random
import re
import shutil
import time
import zipfile

from scraper import (Scraper, clean_info_sections, is_checkpoint_url,
                     is_checkpoint_url, pick_dp_price, pick_image_urls,
                     slugify, verdict_from_dp)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUTS_DIR = os.path.join(BASE_DIR, "outputs-post-data")

SITES = {
    "sweeppick": {"label": "SweepPick", "drive_folder": "SweepPick Post Data"},
    "burrpick": {"label": "BurrPick", "drive_folder": "BurrPick Post Data"},
}
POST_TYPES = ("roundup", "review", "comparison", "guide")

CSV_COLUMNS = [
    "keyword", "post_type", "rank", "asin", "dp_verified",
    "dp_checked_date", "exact_title", "brand", "model",
    "dock_bundle", "in_stock", "bullet_points",
    "product_information", "whats_in_the_box", "warranty",
    "image_folder", "image_count", "hero_image_filename",
    "internal_price_usd", "internal_rating",
    "internal_review_count", "internal_bought_past_month",
    "data_completeness", "missing_fields", "notes",
]

_ASIN_RE = re.compile(r"\b([A-Z0-9]{10})\b")


def parse_asins(text):
    """Manual ASIN paste -> ordered unique ASIN list."""
    out, seen = [], set()
    for m in _ASIN_RE.finditer(str(text or "").upper()):
        asin = m.group(1)
        if asin not in seen:
            seen.add(asin)
            out.append(asin)
    return out

# ---------------------------------------------------------------------------
# Verify-only panel (2026-12-15): dp-check ASINs WITHOUT collecting.
# Pure helpers below are unit-tested; the runner is
# PostDataCollector.verify_only (top of dp page only, no scroll).
# ---------------------------------------------------------------------------

def parse_verify_input(text, limit=50):
    """Verify-panel paste -> [{asin, expected}] ordered, deduped.

    Accepted: one ASIN per line, comma/space separated ASINs, or
    "ASIN | expected model" per line (expected may contain commas).
    Lines without a valid 10-char ASIN are ignored."""
    out, seen = [], set()
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if "|" in line:
            left, expected = line.split("|", 1)
            expected = expected.strip()[:200]
            asins = parse_asins(left)
            # Expected text belongs to the first ASIN on the line.
            for i, asin in enumerate(asins):
                if asin not in seen:
                    seen.add(asin)
                    out.append({"asin": asin,
                                "expected": expected if i == 0 else ""})
        else:
            for asin in parse_asins(line):
                if asin not in seen:
                    seen.add(asin)
                    out.append({"asin": asin, "expected": ""})
        if len(out) >= limit:
            break
    return out[:limit]


# ---------------------------------------------------------------------------
# Paste-clean helpers (2026-12-16 shortcuts). The UI (index.html:
# pdExtractAsins / pdCleanCollectText / pdCleanVerifyText) runs the
# identical algorithm client-side; these Python mirrors exist so the
# logic is unit-tested headlessly. KEEP THE TWO IN SYNC.
# ---------------------------------------------------------------------------

_ASIN_URL_RE = re.compile(
    r"/(?:dp|gp/product|gp/aw/d)/([A-Z0-9]{10})(?![A-Z0-9])",
    re.IGNORECASE)
_ASIN_TOKEN_RE = re.compile(r"(?<![A-Z0-9])([A-Z0-9]{10})(?![A-Z0-9])")


def _is_asin_token(token):
    """Standalone 10-char token that is plausibly an ASIN: starts
    with B and contains a digit (B0…, B00…), all digits, or an
    ISBN-style 9 digits + digit/X. Ordinary 10-letter words and
    model tokens like ROBOROCKQ7 are rejected."""
    if not re.fullmatch(r"[A-Z0-9]{10}", token or ""):
        return False
    if token.isdigit() or re.fullmatch(r"\d{9}[\dX]", token):
        return True
    return token.startswith("B") and any(c.isdigit() for c in token)


def extract_asins_clean(text):
    """Messy paste (Gemini lists, Amazon dp URLs, comma/space
    separated) -> ordered unique ASINs. URL ASINs and standalone
    ASIN tokens merge in text order."""
    upper = str(text or "").upper()
    found = []
    for m in _ASIN_URL_RE.finditer(upper):
        found.append((m.start(1), m.group(1)))
    for m in _ASIN_TOKEN_RE.finditer(upper):
        if _is_asin_token(m.group(1)):
            found.append((m.start(1), m.group(1)))
    out, seen = [], set()
    for _pos, asin in sorted(found):
        if asin not in seen:
            seen.add(asin)
            out.append(asin)
    return out


def _clean_model_text(line, asins):
    """A verify line minus its ASIN/URL/numbering -> model text."""
    text = re.sub(r"https?://\S+", " ", line or "")
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    for asin in asins:
        text = re.sub(re.escape(asin), " ", text, flags=re.IGNORECASE)
    text = text.replace("*", " ").replace("#", " ")
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"^(?:\d+\s*[.)]\s*|[-•·]\s*)", "", text)
    text = text.strip(" \t-—–:;,()[]{}\"'`|")
    if text.lower() in ("asin", "amazon", "link", "url", "dp"):
        return ""
    return text[:200]


def clean_verify_lines(text):
    """Verify-box paste-clean -> list of "ASIN" / "ASIN | Model"
    lines. "Model — ASIN", "Model: ASIN" and "1. Model (ASIN)"
    become "ASIN | Model"; plain ASIN lines stay plain; existing
    "ASIN | model" lines are preserved; deduped, order kept."""
    out, seen = [], set()
    for raw in str(text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if "|" in line:
            left, expected = line.split("|", 1)
            expected = expected.strip()[:200]
            for i, asin in enumerate(extract_asins_clean(left)):
                if asin not in seen:
                    seen.add(asin)
                    out.append(f"{asin} | {expected}"
                               if i == 0 and expected else asin)
            continue
        asins = extract_asins_clean(line)
        if not asins:
            continue
        model = _clean_model_text(line, asins)
        for i, asin in enumerate(asins):
            if asin not in seen:
                seen.add(asin)
                out.append(f"{asin} | {model}"
                           if i == 0 and model else asin)
    return out


_ACCESSORY_TITLE_PATTERNS = (
    r"\breplacement\b", r"\bfilters?\b", r"\bdust bags?\b",
    r"\bparts?\b", r"\baccessor(?:y|ies)\b", r"\bcompatible with\b",
    r"\bfor use with\b", r"\bbrush rolls?\b", r"\bside brushes\b",
    r"\bmop pads?\b", r"\bbatter(?:y|ies)\b(?!\s*(?:life|runtime))",
    r"\bcharger\b", r"\bdocking station only\b", r"\bbase only\b",
    r"\brefills?\b", r"\bcartridges?\b", r"\bliners?\b",
)


def accessory_warning(title):
    """Accessory/parts listing? Returns warning text or "".

    Deliberately conservative: a real product title that merely
    mentions an included filter/bag ("...with HEPA filter") is not
    flagged — the accessory word must lead or dominate the title,
    or carry a replacement/compatible marker."""
    t = re.sub(r"\s+", " ", str(title or "")).strip().lower()
    if not t:
        return ""
    strong = (r"\breplacement\b", r"\bcompatible with\b",
              r"\bfor use with\b", r"\bdocking station only\b",
              r"\bbase only\b", r"\brefills?\b")
    for pat in strong:
        if re.search(pat, t):
            return "Looks like an accessory/parts listing"
    head = " ".join(t.split()[:8])
    for pat in _ACCESSORY_TITLE_PATTERNS:
        if re.search(pat, head):
            return "Looks like an accessory/parts listing"
    return ""


def _norm_tokens(text):
    return re.findall(r"[a-z0-9]+", str(text or "").lower())


def expected_match(expected, title):
    """Expected model text vs live title -> (matched, missing_tokens).

    Every significant expected token must appear in the title
    (token-wise, so "Q7 M5+" needs q7 + m5; "+" is ignored).
    Empty expected -> (True, [])."""
    exp = [t for t in _norm_tokens(expected) if len(t) > 1
           or t.isdigit()]
    if not exp:
        return True, []
    title_tokens = set(_norm_tokens(title))
    # Joined forms: "M5+" -> m5, "Q7M5" style titles.
    joined = "".join(_norm_tokens(title))
    missing = [t for t in exp
               if t not in title_tokens and t not in joined]
    return not missing, missing


_VARIANT_WORDS = {
    "black", "white", "gray", "grey", "silver", "blue", "red",
    "green", "pink", "gold", "pack", "count", "set", "pcs",
    "piece", "pieces", "size", "color", "colour", "style",
    "pattern", "configuration", "renewed", "refurbished",
}


def _core_title_tokens(title):
    return {t for t in _norm_tokens(title)
            if t not in _VARIANT_WORDS and not t.isdigit()}


def duplicate_verify_warnings(rows):
    """{asin: warning} for rows whose live titles are near-identical
    (same model, colour/size variant). Token-set Jaccard >= 0.75
    on variant-stripped titles, both titles non-trivial."""
    warnings = {}
    usable = [r for r in rows or []
              if len(_core_title_tokens(r.get("title"))) >= 4]
    for i, a in enumerate(usable):
        ta = _core_title_tokens(a.get("title"))
        for b in usable[i + 1:]:
            if a.get("asin") == b.get("asin"):
                continue
            tb = _core_title_tokens(b.get("title"))
            union = ta | tb
            if not union:
                continue
            if len(ta & tb) / len(union) >= 0.75:
                warnings[a["asin"]] = (
                    f"Possible variant duplicate of {b['asin']}")
                warnings[b["asin"]] = (
                    f"Possible variant duplicate of {a['asin']}")
    return warnings


def shape_verify_row(entry, verdict, availability=""):
    """One verify result row for the UI table. Pure."""
    status = (verdict or {}).get("status") or "not_found"
    title = (verdict or {}).get("title") or ""
    reason = (verdict or {}).get("reason") or ""
    warnings = []
    acc = accessory_warning(title)
    if acc and status == "ok":
        status = "mismatch"
        reason = acc
    elif acc:
        warnings.append(acc)
    expected = (entry or {}).get("expected") or ""
    if expected and title and status in ("ok", "unavailable"):
        matched, missing = expected_match(expected, title)
        if not matched:
            warnings.append(
                "Expected model not in title (missing: "
                + ", ".join(missing) + ")")
            if status == "ok":
                status = "mismatch"
                reason = warnings[-1]
    avail = re.sub(r"\s+", " ", str(availability or "")).strip()
    if status == "unavailable":
        stock = "Out of stock"
    elif status == "ok":
        stock = avail[:60] if avail else "In stock"
    elif status == "not_found":
        stock = "—"
    else:
        stock = avail[:60] or "—"
    return {"asin": (entry or {}).get("asin") or "",
            "expected": expected, "title": title,
            "stock": stock, "price": (verdict or {}).get("price") or "",
            "status": status, "reason": reason,
            "warnings": warnings}


def zip_filename(site, keyword, date=None):
    date = date or datetime.date.today().isoformat()
    return f"post-data-{site}-{slugify(keyword)}-{date}.zip"


# ---------------------------------------------------------------------------
# Pure HTML parsers (fixture-tested; also used as shaping reference
# for what POST_DETAILS_JS returns from the live DOM)
# ---------------------------------------------------------------------------

def _strip_tags(fragment):
    fragment = re.sub(r"<(style|script)[^>]*>.*?</\1>", " ",
                      fragment or "", flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", fragment)
    return re.sub(r"\s+", " ", _html.unescape(text)).strip()


def parse_top_highlights_html(html_text):
    """Amazon 'Top highlights' block -> list of highlight strings.

    The block is a heading followed by a checkmarked list, with a
    'Summarized from product information' footnote that is not a
    highlight. Returns [] when the block is absent."""
    if not html_text:
        return []
    m = re.search(r"Top highlights", html_text, re.I)
    if not m:
        return []
    tail = html_text[m.end():m.end() + 6000]
    # Stop at the next heading so a later list is never absorbed.
    nxt = re.search(r"<h[1-4][\s>]", tail, re.I)
    if nxt:
        tail = tail[:nxt.start()]
    out = []
    for li in re.findall(r"<li[^>]*>(.*?)</li>", tail, re.S | re.I):
        text = _strip_tags(li).lstrip("✓✔ ").strip()
        if not text or text.lower().startswith("summarized from"):
            continue
        if text not in out:
            out.append(text)
    return out


def parse_comparison_table_html(html_text):
    """Amazon dp comparison table -> structured dict or None.

    Shape: {"columns": [{"asin", "title"}...],
            "rows": [{"label", "values": [...]}, ...]}
    Only tables carrying a 'Customer Reviews' row qualify (that is
    the dp comparison table; spec tables do not have it)."""
    if not html_text:
        return None
    for table in re.findall(r"<table[^>]*>(.*?)</table>",
                            html_text, re.S | re.I):
        rows = []
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", table, re.S | re.I):
            cells = re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", tr,
                               re.S | re.I)
            if cells:
                rows.append(cells)
        labels = [_strip_tags(r[0]).lower() for r in rows if r]
        if not any("customer reviews" in lb for lb in labels):
            continue
        columns = []
        header = rows[0] if rows else []
        for cell in header[1:]:
            asin_m = re.search(r"/dp/([A-Z0-9]{10})", cell)
            columns.append({
                "asin": asin_m.group(1) if asin_m else "",
                "title": _strip_tags(cell)})
        out_rows = []
        for cells in rows:
            label = _strip_tags(cells[0])
            if not label:
                continue
            values = [clean_comparison_value(_strip_tags(c))
                      for c in cells[1:]]
            # Header row (product names) is columns, not a data row.
            if cells is header and any(c["title"] for c in columns):
                continue
            out_rows.append({"label": label, "values": values})
        if out_rows:
            return {"columns": columns, "rows": out_rows}
    return None


def normalize_comparison(raw):
    """Shape the JS-extracted comparison table (or pass through a
    parsed one). Returns None when empty."""
    if not isinstance(raw, dict):
        return None
    rows = []
    for row in raw.get("rows") or []:
        if not isinstance(row, dict):
            continue
        label = clean_comparison_value(row.get("label"))
        values = [clean_comparison_value(v)
                  for v in row.get("values") or []]
        if label and any(values):
            rows.append({"label": label, "values": values})
    if not rows:
        return None
    columns = []
    for col in raw.get("columns") or []:
        if isinstance(col, dict):
            columns.append({"asin": str(col.get("asin") or "").upper(),
                            "title": clean_comparison_value(
                                col.get("title"))})
    return {"columns": columns, "rows": rows}


def comparison_value_for(comparison, asin, label):
    """One cell from the comparison table for this ASIN (column
    matched by ASIN), e.g. its Customer Reviews / Price cell."""
    if not comparison:
        return ""
    idx = None
    for i, col in enumerate(comparison.get("columns") or []):
        if col.get("asin") == (asin or "").upper():
            idx = i
            break
    if idx is None:
        return ""
    for row in comparison.get("rows") or []:
        if row["label"].strip().lower() == label.strip().lower():
            values = row.get("values") or []
            return values[idx] if idx < len(values) else ""
    return ""


# ---------------------------------------------------------------------------
# Review / comparison cleaning (pure, fixture-tested)
#
# Owner test zip 2026-12-14: review_themes contained only Amazon's
# rating-explainer boilerplate and comparison Customer Reviews cells
# contained raw CSS rules from embedded <style> blocks. Both are
# filtered in the JS and again here (defense in depth), so a markup
# change on one side cannot silently re-pollute the zip.
# ---------------------------------------------------------------------------

REVIEW_BOILERPLATE_MARKERS = (
    "customer reviews, including product star ratings help",
    "to calculate the overall star rating",
    "how recent a review is",
    "if the reviewer bought the item on amazon",
    "analyzed reviews to verify trustworthiness",
    "percentage breakdown by star",
)


def is_review_boilerplate(text):
    """True for Amazon's rating-explainer boilerplate, never a theme."""
    low = re.sub(r"\s+", " ", str(text or "")).strip().lower()
    return any(marker in low for marker in REVIEW_BOILERPLATE_MARKERS)


_THEME_JUNK_PREFIX_RE = re.compile(
    r"^(color|colour|size|condition|style|pattern name|material|"
    r"configuration|flavor|flavour|scent|count|pack|model|brand)\s*:",
    re.I)
_THEME_EVIDENCE_RE = re.compile(
    r"\baspect\b|\bmentions?\b|\bpositive\b|\bnegative\b|"
    r"\bmixed\b|\(\d[\d,]*\s+mentions", re.I)


def is_theme_junk(text):
    """True for variant/review-meta lines polluting themes.

    Owner zip 2026-12-14: first theme entries were lines like
    'Color: WhiteSize: 2 PackVerified Purchase' picked up by the
    mentions scan. Real themes carry aspect/sentiment/mention
    evidence ('Positive aspect, quality, 1524 mentions',
    'Durability (45 mentions; ...)')."""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(t) <= 2 or is_review_boilerplate(t):
        return True
    if "verified purchase" in t.lower():
        return True
    if _THEME_JUNK_PREFIX_RE.match(t):
        return True
    return not _THEME_EVIDENCE_RE.search(t)


def clean_review_themes(themes):
    """Aspect/theme strings, boilerplate/junk/dupes removed."""
    out = []
    for theme in themes or []:
        text = re.sub(r"\s+", " ", str(theme or "")).strip()
        if is_theme_junk(text):
            continue
        if text not in out:
            out.append(text)
    return out[:20]


def clean_review_summary(text):
    """'Customers say' AI summary, or '' when only boilerplate."""
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    if not text or is_review_boilerplate(text):
        return ""
    return text


# Serialized-state aspect fallback (2026-12-14): owner zip had the
# Customers-say summary but no aspect chips / top reviews — the
# chips are often only in embedded JSON state, not rendered DOM.
# JS returns bounded script snippets around aspect mentions; this
# parser extracts name + sentiment/mention counts defensively.
_ASPECT_NAME_RE = re.compile(
    r'"(?:aspectName|attributeName|aspect|attribute|name|title)"'
    r'\s*:\s*"([^"\\]{2,48})"', re.I)
_ASPECT_COUNT_RES = (
    ("positive", re.compile(
        r'"(?:positiveCount|positiveMentions|positive)"\s*:\s*"?'
        r'(\d{1,3}(?:,\d{3})+|\d+)', re.I)),
    ("negative", re.compile(
        r'"(?:negativeCount|negativeMentions|negative)"\s*:\s*"?'
        r'(\d{1,3}(?:,\d{3})+|\d+)', re.I)),
    ("mentions", re.compile(
        r'"(?:mentionCount|mentions|totalCount|count)"\s*:\s*"?'
        r'(\d{1,3}(?:,\d{3})+|\d+)', re.I)),
)
_ASPECT_SENTIMENT_RE = re.compile(
    r'"sentiment"\s*:\s*"?(positive|negative|mixed|neutral)',
    re.I)
_ASPECT_STOP = {"positive", "negative", "mixed", "neutral",
                "customers say", "customer reviews"}


def parse_aspect_state(snippets):
    """Embedded-JSON snippets -> aspect theme strings.

    Requires an aspect-ish name near sentiment/count data in the
    same snippet window, so unrelated JSON names are not absorbed.
    Returns [] on anything unparseable (never raises)."""
    out, seen = [], set()
    for snippet in snippets or []:
        text = str(snippet or "")[:8000]
        for m in _ASPECT_NAME_RE.finditer(text):
            name = re.sub(r"\s+", " ", m.group(1)).strip(" -_")
            low = name.lower()
            if (len(name) < 3 or low in _ASPECT_STOP
                    or not re.search(r"[A-Za-z]", name)
                    or is_review_boilerplate(name)):
                continue
            window = text[max(0, m.start() - 200):m.end() + 400]
            counts = {}
            for label, rx in _ASPECT_COUNT_RES:
                cm = rx.search(window)
                if cm:
                    counts[label] = cm.group(1)
            sentiment = _ASPECT_SENTIMENT_RE.search(window)
            # A bare "name" key needs sentiment/count evidence;
            # explicit aspect keys are evidence on their own.
            explicit = not m.group(0).lower().startswith(
                ('"name"', '"title"'))
            if not explicit and not counts and not sentiment:
                continue
            parts = []
            if counts.get("mentions"):
                parts.append(f"{counts['mentions']} mentions")
            if counts.get("positive") or counts.get("negative"):
                parts.append(
                    f"{counts.get('positive', '0')} positive, "
                    f"{counts.get('negative', '0')} negative")
            if sentiment and not counts:
                parts.append(sentiment.group(1).lower())
            theme = name + (f" ({'; '.join(parts)})" if parts else "")
            if low not in seen:
                seen.add(low)
                out.append(theme)
            if len(out) >= 20:
                return out
    return out


def review_section_note(product):
    """Diagnostic note when summary loaded but aspect themes did
    not, or '' when nothing to report. Top reviews are
    opportunistic and their absence is never flagged."""
    internal = (product or {}).get("internal_only") or {}
    if not internal.get("review_ai_summary"):
        return ""
    # Top reviews are opportunistic only (owner decision
    # 2026-12-14): empty top_reviews is never flagged. Only
    # missing aspect themes are worth a diagnostic note.
    if internal.get("review_themes"):
        return ""
    debug = internal.get("review_debug") or {}
    return ("Customers-say summary present but aspect themes "
            + "empty (reviews section present: "
            + str(bool(debug.get("reviews_section_present")))
            + f", aspect elements seen: "
            + f"{debug.get('aspect_elements', 0)}).")


_CSS_RULE_RE = re.compile(r"\.[A-Za-z][\w-]*(?:\s+[^{}]*)?\{[^{}]*\}")
_STAR_RE = re.compile(r"(\d+(?:\.\d+)?)\s+out of\s+5\s+stars", re.I)


def clean_comparison_value(value):
    """One comparison cell with CSS junk stripped and the duplicated
    star-rating phrase collapsed to a single clean form.

    Live example: '4.6 out of 5 stars .aplus-v2
    .aplus-review-right-padding { padding-right: 0.1rem; } 4.6 out
    of 5 stars 3,150' -> '4.6 out of 5 stars 3,150'."""
    text = re.sub(r"<(style|script)[^>]*>.*?</\1>", " ",
                  str(value or ""), flags=re.S | re.I)
    text = _CSS_RULE_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    stars = list(_STAR_RE.finditer(text))
    if len(stars) >= 2:
        rating = stars[0].group(1)
        tail = text[stars[-1].end():].strip()
        count = re.search(r"[\d,]+", tail)
        text = f"{rating} out of 5 stars"
        if count:
            text += f" {count.group(0)}"
    return text


_REVIEW_PLACEHOLDER_MARKERS = (
    "sign in", "see all reviews", "write a review",
    "there was a problem filtering reviews",
    "no customer reviews", "top reviews from")


_REVIEWED_IN_RE = re.compile(
    r"Reviewed in (?:the )?(.+?) on "
    r"([A-Z][a-z]+ \d{1,2}, \d{4})")
_BODY_START_MARKERS = (
    "Full content visible, double tap to read brief content.",
    "Brief content visible, double tap to read full content.")
_BODY_END_MARKERS = ("Read more", "Read less", "Helpful",
                     "Sending feedback", "Thank you for your feedback",
                     "Sorry, we failed", "Report")


def parse_mashed_review_text(text):
    """Mashed one-line review card text -> parsed dict or None.

    Live shape (2026-12-14, no spaces between segments):
    '<title>Reviewed in the United States on November 23, 2026'
    'Brief content visible, double tap to read full content.'
    'Full content visible, double tap to read brief content.'
    '<body>Read moreRead lessHelpfulSending feedback...<junk>'
    Title is before 'Reviewed in', body after the content-visible
    marker, cut at the first footer marker."""
    raw = re.sub(r"\s+", " ", str(text or "")).strip()
    m = _REVIEWED_IN_RE.search(raw)
    if not m or not any(mk in raw for mk in _BODY_START_MARKERS):
        return None
    title = raw[:m.start()].strip()
    title = re.sub(r"^\d+(\.\d+)? out of 5 stars\s*", "", title,
                   flags=re.I).strip()
    # A leading reviewer name/star line may precede the title on
    # some layouts; the title is the last segment before the date
    # line when a star rating is embedded.
    star = _STAR_RE.search(title)
    rating = star.group(0) if star else ""
    if star:
        title = title[star.end():].strip(" -")
    rest = raw[m.end():]
    body = ""
    for marker in _BODY_START_MARKERS:
        idx = rest.rfind(marker)
        if idx >= 0:
            body = rest[idx + len(marker):]
            break
    # When both markers exist, rfind on the first (Full...) is
    # correct; if only Brief... exists it is used above. But if
    # Full marker appears before Brief in text, prefer the later
    # of the two so no marker text leaks into the body.
    starts = [(rest.rfind(mk) + len(mk)) for mk in _BODY_START_MARKERS
              if mk in rest]
    if starts:
        body = rest[max(starts):]
    cut = len(body)
    for marker in _BODY_END_MARKERS:
        idx = body.find(marker)
        if 0 <= idx < cut:
            cut = idx
    body = body[:cut].strip()
    helpful_m = re.search(r"([\d,]+ (?:people|person) found this "
                          r"helpful)", raw, re.I)
    if not title and not body:
        return None
    if len(title) + len(body) < 10:
        return None
    return {"rating": rating, "title": title, "body": (body[:600].rsplit(" ",1)[0] if len(body)>600 else body),
            "helpful": helpful_m.group(1) if helpful_m else "",
            "review_date": m.group(2), "review_country": m.group(1)}


def parse_review_card_text(text):
    """Review card innerText -> {rating,title,body,helpful} or None.

    Fallback when title/body data-hooks are empty but the card
    carries meaningful text (markup variant). Placeholder /
    sign-in text is rejected. Pure/testable."""
    raw = str(text or "")
    mashed = parse_mashed_review_text(raw)
    if mashed:
        return mashed
    low = raw.lower()
    if len(raw.strip()) < 40:
        return None
    if any(m in low for m in _REVIEW_PLACEHOLDER_MARKERS) \
            and "verified purchase" not in low:
        return None
    lines = [re.sub(r"\s+", " ", ln).strip()
             for ln in raw.splitlines()]
    lines = [ln for ln in lines if ln]
    rating, title, body_lines, helpful = "", "", [], ""
    skip_prefixes = ("reviewed in", "verified purchase",
                     "color:", "colour:", "size:", "style:",
                     "condition:", "pattern name:")
    for ln in lines:
        m = _STAR_RE.search(ln)
        if m and not rating:
            rating = m.group(0)
            rest = _STAR_RE.sub("", ln).strip(" -")
            if rest and not title:
                title = rest
            continue
        if "people found this helpful" in ln.lower() or \
                "person found this helpful" in ln.lower():
            helpful = ln
            continue
        if ln.lower().startswith(skip_prefixes):
            continue
        if ln.lower() in ("helpful", "report", "read more"):
            continue
        if not title and len(ln) <= 120:
            title = ln
        else:
            body_lines.append(ln)
    body = " ".join(body_lines).strip()
    if not title and not body:
        return None
    if len(title) + len(body) < 25:
        return None
    return {"rating": rating, "title": title,
            "body": (body[:600].rsplit(" ",1)[0] if len(body)>600 else body), "helpful": helpful}


def shape_top_reviews(raw_reviews):
    """Up to 5 top reviews, internal only (never publish verbatim).

    Each: {rating, title, body (<=600 chars), helpful}. Rating is a
    float when parseable, else the raw text/None."""
    out, seen = [], set()
    for rev in raw_reviews or []:
        if not isinstance(rev, dict):
            continue
        title = re.sub(r"\s+", " ", str(rev.get("title") or "")).strip()
        body = re.sub(r"\s+", " ", str(rev.get("body") or "")).strip()
        # Mashed card text can land in title (live 2026-12-14):
        # title holds title+date+markers+body+footer junk, body
        # empty. Re-parse whenever the pattern is present.
        mashed = parse_mashed_review_text(title) or \
            parse_mashed_review_text(rev.get("text"))
        if mashed:
            title, body = mashed["title"], mashed["body"] or body
            rev = {**rev, **{k: v for k, v in mashed.items()
                             if k not in ("title", "body") and v
                             and not rev.get(k)}}
        if title and not body and (
                title.startswith(("Read more", "Read less",
                                  "Sending feedback"))
                or "double tap to read" in title):
            continue  # footer junk only, no real review text
        if not title and not body:
            parsed = parse_review_card_text(rev.get("text"))
            if not parsed:
                continue
            rev = {**parsed, **{k: v for k, v in rev.items()
                                 if k not in ("title", "body", "text")
                                 and v}}
            title, body = parsed["title"], parsed["body"]
        key = (title.lower(), body[:120].lower())
        if key in seen:
            continue
        seen.add(key)
        rating = _parse_rating(rev.get("rating"))
        if rating is None:
            try:
                rating = float(rev.get("rating"))
            except (TypeError, ValueError):
                rating = None
        entry = {
            "rating": rating,
            "title": title,
            "body": (body[:600].rsplit(" ",1)[0] if len(body)>600 else body),
            "helpful": re.sub(r"\s+", " ",
                              str(rev.get("helpful") or "")).strip(),
        }
        if rev.get("review_date"):
            entry["review_date"] = str(rev["review_date"]).strip()
        if rev.get("review_country"):
            entry["review_country"] = \
                str(rev["review_country"]).strip()
        out.append(entry)
        if len(out) >= 5:
            break
    return out


# ---------------------------------------------------------------------------
# dp extraction JS (runs in the live dp page)
# ---------------------------------------------------------------------------

POST_DETAILS_JS = r"""
() => {
  const txt = el => el ? (el.textContent || '')
    .replace(/\.[A-Za-z][\w-]*(?:\s+[^{}]*)?\{[^{}]*\}/g, ' ')
    .replace(/\s+/g, ' ').trim() : '';
  const BOILERPLATE = ['customer reviews, including product star ratings help',
    'to calculate the overall star rating', 'how recent a review is',
    'if the reviewer bought the item on amazon',
    'analyzed reviews to verify trustworthiness',
    'percentage breakdown by star'];
  const isBoilerplate = t => BOILERPLATE.some(m => (t || '').toLowerCase().includes(m));
  const abs = u => { try { return new URL(u, location.href).href; } catch (e) { return u || ''; } };
  const title = txt(document.querySelector('#productTitle'));
  const byline = document.querySelector('#bylineInfo');
  const store = byline ? {name: txt(byline), url: abs(byline.getAttribute('href') || '')}
                       : {name: '', url: ''};
  // Offer
  const avail = txt(document.querySelector('#availability span, #availability'));
  const couponEl = document.querySelector(
    '#couponText, .couponLabelText, #promoPriceBlockMessage, .promoPriceBlockMessage');
  const merchant = txt(document.querySelector('#merchant-info'));
  const tabular = {};
  document.querySelectorAll('#tabular-buybox .tabular-buybox-text, #buybox .tabular-buybox-text')
    .forEach(el => {
      const label = el.getAttribute('tabular-attribute-name') || '';
      if (label) tabular[label] = txt(el);
    });
  const salesEl = [...document.querySelectorAll(
    '#social-proofing-faceout-title-tk_bought, .social-proofing-faceout-title, ' +
    '#zeitgeistBadge_feature_div, #zeitgeistBadge_feature_div span')]
    .map(txt).find(t => /bought in past month/i.test(t)) || '';
  const delivery = txt(document.querySelector(
    '#deliveryBlockMessage, #mir-layout-DELIVERY_BLOCK, #delivery-message'));
  // Rating / reviews (internal only)
  const ratingText = txt(document.querySelector(
    '#acrPopover .a-icon-alt, #averageCustomerReviews .a-icon-alt'));
  const reviewCount = txt(document.querySelector('#acrCustomerReviewText'));
  const distribution = {};
  document.querySelectorAll('#histogramTable tr, table#histogramTable tr').forEach(tr => {
    const cells = tr.querySelectorAll('td, th');
    if (cells.length >= 2) {
      const k = txt(cells[0]); const v = txt(cells[cells.length - 1]);
      if (/star/i.test(k) && v) distribution[k] = v;
    }
  });
  // Aspect mentions/themes (internal): summarization attributes and
  // lighthouse terms carry counts/sentiment in text or aria-labels.
  // NOT '#reviewsMedley .a-expander-content p' — that is Amazon's
  // rating-explainer boilerplate, which polluted earlier zips.
  const reviewThemes = [];
  const isThemeJunk = t => {
    const low = (t || '').toLowerCase();
    if (!t || t.length <= 2 || isBoilerplate(t)) return true;
    if (low.includes('verified purchase')) return true;
    if (/^(color|colour|size|condition|style|pattern name|material|configuration|flavor|flavour|scent|count|pack|model|brand)\s*:/i.test(t)) return true;
    return !/\baspect\b|\bmentions?\b|\bpositive\b|\bnegative\b|\bmixed\b/i.test(t);
  };
  const addTheme = t => {
    t = (t || '').replace(/\s+/g, ' ').trim();
    if (t && t.length < 200 && !isThemeJunk(t) &&
        !reviewThemes.includes(t)) reviewThemes.push(t);
  };
  const aspectEls = document.querySelectorAll(
    '#cr-summarization-attributes-list li, ' +
    '#cr-summarization-attributes-list button, ' +
    '#cr-summarization-attributes-list a, ' +
    '[data-hook*="summarization-attribute"], ' +
    '[data-hook*="aspect"], .cr-summarization-attribute, ' +
    '.cr-lighthouse-terms span, .cr-lighthouse-terms button, ' +
    '.cr-lighthouse-term, [data-hook="cr-lighthouse-term"], ' +
    '#reviewsMedley [data-hook*="attribute"]');
  aspectEls.forEach(el => {
    addTheme(el.getAttribute('aria-label') || txt(el));
  });
  // Mentions scan: chips/buttons near the reviews medley whose
  // label carries mention/sentiment counts (markup varies).
  document.querySelectorAll(
    '#reviewsMedley button, #reviewsMedley a, ' +
    '#reviewsMedley li, #customerReviews button, ' +
    '#cr-summarization-attributes-list *').forEach(el => {
    const t = (el.getAttribute('aria-label') || txt(el) || '')
      .replace(/\s+/g, ' ').trim();
    if (t.length >= 3 && t.length < 160 &&
        /\bmentions?\b|\bpositive\b|\bnegative\b/i.test(t) &&
        /\d/.test(t)) addTheme(t);
  });
  // Serialized-state snippets for the Python aspect parser:
  // bounded script text around aspect/summarization mentions.
  const aspectSnippets = [];
  try {
    document.querySelectorAll('script').forEach(sc => {
      if (aspectSnippets.length >= 20) return;
      const text = sc.textContent || '';
      if (text.length < 20 || text.length > 2000000) return;
      const low = text.toLowerCase();
      let idx = 0;
      while (aspectSnippets.length < 20) {
        const hit = Math.min(
          ...['aspect', 'summarization']
            .map(k => { const i = low.indexOf(k, idx);
                        return i < 0 ? Infinity : i; }));
        if (!isFinite(hit)) break;
        aspectSnippets.push(
          text.slice(Math.max(0, hit - 300), hit + 700));
        idx = hit + 6;
      }
    });
  } catch (e) {}
  // 'Customers say' AI summary (internal): broad selectors, then a
  // heading-based fallback. Boilerplate is never accepted.
  let aiSummary = '';
  const summarySelectors = [
    '[data-hook="cr-summarization-text"]', '#cr-summarization-text',
    '.cr-summarization-text', '#product-summary p',
    '#reviewsMedley [data-hook="cr-summarization-text"]',
    '#cr-summarization-attributes-list p'];
  for (const sel of summarySelectors) {
    const t = txt(document.querySelector(sel));
    if (t && t.length > 20 && !isBoilerplate(t)) { aiSummary = t; break; }
  }
  if (!aiSummary) {
    const head = [...document.querySelectorAll('h1,h2,h3,h4,span,div')]
      .find(el => /^customers say$/i.test(txt(el)) &&
                  el.children.length === 0);
    let root = head ? head.closest('div') : null;
    for (let i = 0; i < 5 && root && !aiSummary; i++) {
      const paras = [...root.querySelectorAll('p, span')]
        .map(txt)
        .filter(t => t.length > 40 && !isBoilerplate(t) &&
                     !/^customers say$/i.test(t));
      if (paras.length) aiSummary = paras[0];
      root = root.parentElement;
    }
  }
  // Top reviews (internal only — never publish verbatim).
  // Broader containers; guest sessions may render no cards at
  // all on some listings — empty is fine, never a crash.
  const topReviews = [];
  const reviewCards = document.querySelectorAll(
    '#cm-cr-dp-review-list [data-hook="review"], ' +
    '#cm-cr-global-review-list [data-hook="review"], ' +
    '[data-hook="review"]');
  const seenCards = new Set();
  let cardsWithText = 0;
  reviewCards.forEach(el => {
    if (topReviews.length >= 5 || seenCards.has(el)) return;
    seenCards.add(el);
    const rating = txt(el.querySelector(
      '[data-hook="review-star-rating"] .a-icon-alt, ' +
      '[data-hook="review-rating"] .a-icon-alt, ' +
      '[data-hook="cmps-review-star-rating"] .a-icon-alt, ' +
      '.review-rating .a-icon-alt, i.a-icon-star .a-icon-alt'));
    let title = txt(el.querySelector(
      '[data-hook="review-title"], .review-title'));
    title = title.replace(/^\d+(\.\d+)? out of 5 stars\s*/i, '');
    const body = txt(el.querySelector(
      '[data-hook="review-body"] span, [data-hook="review-body"], ' +
      '.review-text-content span, .review-text'));
    const helpful = txt(el.querySelector(
      '[data-hook="helpful-vote-statement"], .cr-vote-text'));
    const cardText = (el.innerText || el.textContent || '')
      .trim().slice(0, 2000);
    const meaningful = cardText.length >= 40 &&
      !/sign in|see all reviews|write a review/i.test(cardText);
    if (title || body) {
      cardsWithText++;
      topReviews.push({rating, title, body: body.slice(0, 600), helpful});
    } else if (meaningful) {
      // Hooks empty but card has text: Python parses it
      // defensively (parse_review_card_text).
      cardsWithText++;
      topReviews.push({rating, title: '', body: '', helpful,
                       text: cardText});
    }
  });
  const reviewDebug = {
    reviews_section_present: !!document.querySelector(
      '#reviewsMedley, #customerReviews, ' +
      '[data-hook="cr-summarization-text"]'),
    review_cards: seenCards.size,
    cards_with_text: cardsWithText,
    review_list_present: !!document.querySelector(
      '#cm-cr-dp-review-list, #cm-cr-global-review-list'),
    aspect_elements: aspectEls.length,
    aspect_snippets: aspectSnippets.length,
  };
  // Top highlights
  const topHighlights = [];
  const headings = [...document.querySelectorAll('h1,h2,h3,h4,span,div')];
  const thHead = headings.find(el => /^top highlights$/i.test(txt(el)) && el.children.length === 0);
  if (thHead) {
    let root = thHead.closest('div');
    for (let i = 0; i < 4 && root; i++) {
      const items = root.querySelectorAll('li');
      if (items.length) {
        items.forEach(li => {
          const t = txt(li).replace(/^[✓✔]\s*/, '');
          if (t && !/^summarized from/i.test(t) && !topHighlights.includes(t)) topHighlights.push(t);
        });
        break;
      }
      root = root.parentElement;
    }
  }
  // About bullets
  const about = [];
  document.querySelectorAll('#feature-bullets li').forEach(li => {
    const t = txt(li);
    if (t && !about.includes(t)) about.push(t);
  });
  // Description + A+
  const description = txt(document.querySelector('#productDescription'));
  const aplusParts = [];
  // 2026-12-14: A+ Premium modules live in #aplus3p_feature_div and
  // #aplus_feature_div; reading only the latter lost Premium content.
  document.querySelectorAll(
    '#aplus_feature_div .aplus-module-wrapper, #aplus .aplus-module-wrapper, ' +
    '#aplus3p_feature_div .aplus-module-wrapper, #aplus3p_feature_div .aplus-module, ' +
    '#aplus_feature_div .aplus-module, #aplus .aplus-module')
    .forEach(m => { const t = txt(m); if (t && !aplusParts.includes(t)) aplusParts.push(t); });
  // 2026-12-14: important information has several containers.
  const important = txt(document.querySelector(
    '#importantInformation, #importantInformation_feature_div, ' +
    '#important-information, #important-information_feature_div'));
  // Product information tables (all)
  const sections = [];
  const addSection = (heading, rows) => {
    rows = rows.filter(r => r[0] && r[1] && r[0] !== r[1]);
    if (rows.length) sections.push({heading: heading || 'Product information', rows});
  };
  const rowsFromTable = (tbl) => {
    const rows = [];
    tbl.querySelectorAll('tr').forEach(tr => {
      const cells = tr.querySelectorAll('th, td');
      if (cells.length >= 2) rows.push([txt(cells[0]), txt(cells[cells.length - 1])]);
    });
    return rows;
  };
  // 2026-12-14: modern dp pages moved specs out of #productDetails.
  // #productOverview_feature_div (Brand/Model/Color/Style) and
  // #productFactsDesktop_feature_div (the "Product information"
  // accordion) are now the primary spec sources on many listings;
  // reading only #productDetails lost every spec row on those pages.
  const overviewRoot = document.querySelector('#productOverview_feature_div');
  if (overviewRoot) {
    const rows = [];
    overviewRoot.querySelectorAll('tr').forEach(tr => {
      const cells = tr.querySelectorAll('td, th');
      if (cells.length >= 2) rows.push([txt(cells[0]), txt(cells[cells.length - 1])]);
    });
    if (!rows.length) {
      // Some layouts use a definition-list style grid, not a table.
      overviewRoot.querySelectorAll('.a-row').forEach(row => {
        const spans = row.querySelectorAll('span');
        if (spans.length >= 2) {
          const k = txt(spans[0]).replace(/[:\u200e\u200f\s]+$/, '');
          const v = txt(spans[spans.length - 1]);
          if (k && v && k !== v) rows.push([k, v]);
        }
      });
    }
    addSection('Product overview', rows);
  }
  const factsRoot = document.querySelector(
    '#productFactsDesktop_feature_div, #productFactsDesktopExpander, ' +
    '#productFactsDesktop_feature_div .a-fixed-left-grid');
  if (factsRoot) {
    const rows = [];
    factsRoot.querySelectorAll('.a-fixed-left-grid, .a-row').forEach(row => {
      const cols = row.querySelectorAll('.a-fixed-left-grid-col, .a-column');
      if (cols.length >= 2) {
        const k = txt(cols[0]).replace(/[:\u200e\u200f\s]+$/, '');
        const v = txt(cols[cols.length - 1]);
        if (k && v && k !== v) rows.push([k, v]);
      }
    });
    if (!rows.length) {
      factsRoot.querySelectorAll('tr').forEach(tr => {
        const cells = tr.querySelectorAll('th, td');
        if (cells.length >= 2) rows.push([txt(cells[0]), txt(cells[cells.length - 1])]);
      });
    }
    addSection('Product information', rows);
  }
  const pdRoot = document.querySelector('#productDetails_feature_div')
    || document.querySelector('#productDetails')
    || document.querySelector('#prodDetails');
  if (pdRoot) {
    let heading = '';
    pdRoot.querySelectorAll('h3, h4, table').forEach(n => {
      if (n.tagName === 'H3' || n.tagName === 'H4') { heading = txt(n); return; }
      addSection(heading, rowsFromTable(n));
    });
  }
  if (!sections.length) {
    const rows = [];
    document.querySelectorAll(
      '#detailBullets_feature_div li, #detailBulletsWrapper_feature_div li'
    ).forEach(li => {
      const spans = li.querySelectorAll('span');
      if (spans.length >= 2) {
        const k = txt(spans[0]).replace(/[:\u200e\u200f\s]+$/, '');
        const v = txt(spans[spans.length - 1]);
        if (k && v && k !== v) rows.push([k, v]);
      }
    });
    addSection('Additional details', rows);
  }
  // Tech specs table sometimes lives outside productDetails
  document.querySelectorAll(
    '#productDetails_techSpec_section_1, #productDetails_techSpec_section_2, ' +
    '#productDetails_detailBullets_sections1')
    .forEach(tbl => {
      addSection('Technical details', rowsFromTable(tbl));
    });
  // Variants (size/colour/bundle) with ASINs
  const variants = [];
  document.querySelectorAll(
    '#twister li[data-defaultasin], #twister .swatchSelect, #twister .swatchAvailable, ' +
    '#variation_color_name li, #variation_size_name li, #variation_style_name li, ' +
    '#variation_configuration li, #inline-twister-row li[data-asin]')
    .forEach(li => {
      const asin = (li.getAttribute('data-defaultasin') || li.getAttribute('data-asin') || '').toUpperCase();
      const label = txt(li.querySelector('.swatch-title-text-display, .a-size-base')) || txt(li);
      const dim = (li.closest('[id^="variation_"]') || {}).id || '';
      if (asin || label) variants.push({dimension: dim.replace('variation_', '').replace('_name', ''),
                                       label, asin,
                                       selected: li.classList.contains('swatchSelect') ||
                                                 li.getAttribute('aria-checked') === 'true'});
    });
  // Comparison table (Customer Reviews / Price / attribute rows)
  let comparison = null;
  document.querySelectorAll('table').forEach(tbl => {
    if (comparison) return;
    const trs = [...tbl.querySelectorAll('tr')];
    const labels = trs.map(tr => txt(tr.querySelector('th, td')).toLowerCase());
    if (!labels.some(l => l.includes('customer reviews'))) return;
    const columns = [];
    const headerCells = trs.length ? [...trs[0].querySelectorAll('th, td')] : [];
    headerCells.slice(1).forEach(cell => {
      const a = cell.querySelector('a[href*="/dp/"]');
      const m = a ? (a.getAttribute('href') || '').match(/\/dp\/([A-Z0-9]{10})/) : null;
      columns.push({asin: m ? m[1] : '', title: txt(cell)});
    });
    const rows = [];
    trs.forEach((tr, i) => {
      const cells = [...tr.querySelectorAll('th, td')];
      if (!cells.length) return;
      const label = txt(cells[0]);
      const values = cells.slice(1).map(c => {
        const star = c.querySelector('.a-icon-alt');
        const t = txt(c);
        return star && /out of 5/i.test(txt(star)) ? (txt(star) + ' ' + t).trim() : t;
      });
      if (i === 0 && columns.some(c => c.title)) return;
      if (label) rows.push({label, values});
    });
    if (rows.length) comparison = {columns, rows};
  });
  // Images: gallery largest + description/A+ large
  const gallery = []; const descImages = [];
  const pushU = (list, u) => { if (u && !list.includes(u)) list.push(u); };
  const html = document.documentElement.innerHTML;
  const unesc = u => u.replace(/\\\//g, '/');
  [...html.matchAll(/"hiRes"\s*:\s*"(https?:[^"]+)"/g)].forEach(m => pushU(gallery, unesc(m[1])));
  [...html.matchAll(/"large"\s*:\s*"(https?:[^"]+)"/g)].forEach(m => pushU(gallery, unesc(m[1])));
  document.querySelectorAll('#imageBlock img, #imgTagWrapperId img').forEach(img => {
    try {
      const j = JSON.parse(img.getAttribute('data-a-dynamic-image') || '{}');
      Object.keys(j).forEach(u => pushU(gallery, u));
    } catch (e) {}
    if (img.src) pushU(gallery, img.src);
  });
  document.querySelectorAll(
    '#aplus_feature_div img, #aplus img, #productDescription img')
    .forEach(img => {
      const src = img.getAttribute('data-src') || img.src || '';
      if (src && !/transparent-pixel|grey-pixel|sprite/i.test(src)) pushU(descImages, abs(src));
    });
  return {title, store, availability: avail, coupon: txt(couponEl),
          merchant_info: merchant, tabular, sales_badge: salesEl,
          delivery, rating_text: ratingText, review_count_text: reviewCount,
          rating_distribution: distribution, review_themes: reviewThemes.slice(0, 20),
          review_ai_summary: aiSummary, top_reviews: topReviews,
          aspect_state_snippets: aspectSnippets,
          review_debug: reviewDebug,
          top_highlights: topHighlights,
          about, description, aplus_text: aplusParts.join('\n\n'),
          important_information: important, info_sections: sections,
          variants, comparison, gallery_images: gallery,
          description_images: descImages};
}
"""


# ---------------------------------------------------------------------------
# Shaping raw extraction -> product dict
# ---------------------------------------------------------------------------

def _info_value(sections, *names):
    wanted = [n.lower() for n in names]
    for section in sections or []:
        for key, value in section.get("rows") or []:
            if str(key).strip().lower().rstrip(":") in wanted:
                return str(value).strip()
    return ""


def _parse_rating(text):
    m = re.search(r"([\d.]+)\s+out of\s+5", str(text or ""))
    return float(m.group(1)) if m else None


def _parse_count(text):
    m = re.search(r"([\d,]+)", str(text or ""))
    return int(m.group(1).replace(",", "")) if m else None


# Fields a blog post needs. Each entry: (product key, label, getter).
# Used by data_completeness() so a missing field is reported per ASIN
# instead of silently producing an empty cell in products.csv.
_COMPLETENESS_FIELDS = (
    ("exact_title", "title", lambda p: p.get("exact_title")),
    ("brand", "brand", lambda p: p.get("brand")),
    ("model", "model", lambda p: p.get("model")),
    ("about_bullets", "About bullets", lambda p: p.get("about_bullets")),
    ("top_highlights", "Top highlights", lambda p: p.get("top_highlights")),
    ("product_information", "Product information",
     lambda p: p.get("product_information")),
    ("description", "description", lambda p: p.get("description")),
    ("aplus_text", "A+ content", lambda p: p.get("aplus_text")),
    ("whats_in_the_box", "what's in the box",
     lambda p: p.get("whats_in_the_box")),
    ("warranty", "warranty", lambda p: p.get("warranty")),
    ("variants", "variants", lambda p: p.get("variants")),
    ("comparison_table", "comparison table",
     lambda p: p.get("comparison_table")),
    ("images", "images", lambda p: (p.get("images") or {}).get("downloaded")),
    ("review_summary", "review summary",
     lambda p: (p.get("internal_only") or {}).get("review_ai_summary")
     or (p.get("internal_only") or {}).get("review_themes")
     or (p.get("internal_only") or {}).get("top_reviews")),
)


def data_completeness(prod):
    """Which blog-post fields are present / missing for one product.

    Amazon listings differ: not every product has Top highlights, a
    comparison table, variants or A+ content. This reports the gaps
    per ASIN so the zip says what is genuinely absent instead of
    leaving the reader to guess whether a blank cell is a bug.
    Returns {"present": [...], "missing": [...], "score": "n/m"}.
    """
    present, missing = [], []
    for _key, label, getter in _COMPLETENESS_FIELDS:
        try:
            value = getter(prod)
        except Exception:
            value = None
        if value:
            present.append(label)
        else:
            missing.append(label)
    total = len(_COMPLETENESS_FIELDS)
    return {"present": present, "missing": missing,
            "score": f"{len(present)}/{total}"}


def dock_bundle_value(prod):
    """'dock_bundle' column: the dock/bundle variant of this product.

    The column exists because a robot-vacuum roundup must not mix a
    dock bundle with a dockless unit. Amazon exposes it either as a
    variant label (dimension 'configuration'/'style') or as a spec
    row. Returns "" when the listing has no such information.
    """
    for variant in prod.get("variants") or []:
        dim = str(variant.get("dimension") or "").lower()
        if dim in ("configuration", "style", "pattern", "edition"):
            label = str(variant.get("label") or "").strip()
            if label:
                return label
    for section in prod.get("product_information") or []:
        for key, value in section.get("rows") or []:
            if str(key).strip().lower().rstrip(":") in (
                    "configuration", "style", "bundle", "edition"):
                return str(value).strip()
    return ""


def shape_product(raw, asin, keyword, verdict=None, checked_date=None):
    """Raw POST_DETAILS_JS output -> structured product dict."""
    raw = raw or {}
    asin = (asin or "").upper()
    sections = clean_info_sections(raw.get("info_sections") or [])
    tabular = raw.get("tabular") or {}
    store = raw.get("store") or {}
    brand = (_info_value(sections, "brand", "manufacturer")
             or re.sub(r"^(visit the|brand:)\s*", "",
                       str(store.get("name") or ""), flags=re.I)
             .replace(" Store", "").strip())
    model = _info_value(sections, "model name", "model number",
                        "item model number", "model")
    whats_in_box = _info_value(
        sections, "what's in the box", "whats in the box",
        "included components", "package contents")
    warranty = _info_value(sections, "warranty description",
                           "warranty", "manufacturer warranty")
    comparison = normalize_comparison(raw.get("comparison"))
    price = (verdict or {}).get("price") or ""
    availability = str(raw.get("availability") or "").strip()
    in_stock = bool(availability) and not any(
        m in availability.lower() for m in
        ("currently unavailable", "no featured offers",
         "not available"))
    if (verdict or {}).get("status") == "ok":
        in_stock = True
    product = {
        "asin": asin,
        "dp_url": f"https://www.amazon.com/dp/{asin}",
        "exact_title": str(raw.get("title") or "").strip(),
        "brand": brand,
        "model": model,
        "store": {"name": str(store.get("name") or "").strip(),
                  "url": str(store.get("url") or "").strip()},
        "top_highlights": [str(h).strip() for h in
                           raw.get("top_highlights") or []
                           if str(h).strip()],
        "about_bullets": [str(b).strip() for b in raw.get("about") or []
                          if str(b).strip()],
        "description": str(raw.get("description") or "").strip(),
        "aplus_text": str(raw.get("aplus_text") or "").strip(),
        "important_information":
            str(raw.get("important_information") or "").strip(),
        "product_information": sections,
        "whats_in_the_box": whats_in_box,
        "warranty": warranty,
        "variants": raw.get("variants") or [],
        "comparison_table": comparison,
        "images": {"gallery_urls": raw.get("gallery_images") or [],
                   "description_urls":
                       raw.get("description_images") or [],
                   "downloaded": []},
        "internal_only": {
            "note": "Internal research only — never publish price/"
                    "rating/review data (no Creator API).",
            "price": price,
            "list_price": str(raw.get("list_price") or ""),
            "coupon": str(raw.get("coupon") or "").strip(),
            "availability": availability,
            "in_stock": in_stock,
            "sold_by": tabular.get("Sold by", ""),
            "ships_from": tabular.get("Ships from", ""),
            "merchant_info": str(raw.get("merchant_info") or "").strip(),
            "delivery": str(raw.get("delivery") or "").strip(),
            "bought_past_month": str(raw.get("sales_badge") or "").strip(),
            "rating": _parse_rating(raw.get("rating_text")),
            "review_count": _parse_count(raw.get("review_count_text")),
            "rating_distribution": raw.get("rating_distribution") or {},
            "review_themes": clean_review_themes(
                list(raw.get("review_themes") or [])
                + parse_aspect_state(
                    raw.get("aspect_state_snippets"))),
            "review_debug": raw.get("review_debug") or {},
            "review_ai_summary": clean_review_summary(
                raw.get("review_ai_summary")),
            "top_reviews": shape_top_reviews(raw.get("top_reviews")),
        },
        "dp_verified": (verdict or {}).get("status") == "ok",
        "dp_verdict": verdict or {},
        "dp_checked_date": checked_date or
        datetime.date.today().isoformat(),
        "scraped_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    product["data_completeness"] = data_completeness(product)
    return product


def duplicate_variant_warnings(products):
    """Same brand+model appearing twice in one set (colour/size
    variants collected as separate picks) — warning strings."""
    seen, warnings = {}, []
    for prod in products or []:
        key = (str(prod.get("brand") or "").lower(),
               str(prod.get("model") or "").lower())
        if not key[1]:
            continue
        if key in seen and seen[key] != prod.get("asin"):
            warnings.append(
                f"Possible variant duplicate: {prod.get('asin')} and "
                f"{seen[key]} share brand/model "
                f"{prod.get('brand')} {prod.get('model')}.")
        else:
            seen[key] = prod.get("asin")
    return warnings


# ---------------------------------------------------------------------------
# Output builders: products.csv / info.txt / zip
# ---------------------------------------------------------------------------

def build_products_csv(keyword, post_type, products):
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=CSV_COLUMNS,
                            lineterminator="\n")
    writer.writeheader()
    for i, prod in enumerate(products or [], 1):
        internal = prod.get("internal_only") or {}
        downloaded = (prod.get("images") or {}).get("downloaded") or []
        hero = next((d["filename"] for d in downloaded
                     if d.get("kind") == "gallery"), "")
        info_flat = "; ".join(
            f"{k}: {v}" for section in
            prod.get("product_information") or []
            for k, v in section.get("rows") or [])
        completeness = prod.get("data_completeness") or data_completeness(prod)
        writer.writerow({
            "keyword": keyword, "post_type": post_type, "rank": i,
            "asin": prod.get("asin", ""),
            "dp_verified": "yes" if prod.get("dp_verified") else "no",
            "dp_checked_date": prod.get("dp_checked_date", ""),
            "exact_title": prod.get("exact_title", ""),
            "brand": prod.get("brand", ""),
            "model": prod.get("model", ""),
            "dock_bundle": dock_bundle_value(prod),
            "in_stock": "yes" if internal.get("in_stock") else "no",
            "bullet_points": " | ".join(prod.get("about_bullets") or []),
            "product_information": info_flat,
            "whats_in_the_box": prod.get("whats_in_the_box", ""),
            "warranty": prod.get("warranty", ""),
            "image_folder": f"{prod.get('asin', '')}/images",
            "image_count": len(downloaded),
            "hero_image_filename": hero,
            "internal_price_usd": internal.get("price", ""),
            "internal_rating": internal.get("rating") or "",
            "internal_review_count": internal.get("review_count") or "",
            "internal_bought_past_month":
                internal.get("bought_past_month", ""),
            "data_completeness": completeness.get("score", ""),
            "missing_fields": ", ".join(completeness.get("missing") or []),
            "notes": (prod.get("dp_verdict") or {}).get("reason", ""),
        })
    return buf.getvalue()


def build_info_txt(keyword, site, post_type, prod):
    internal = prod.get("internal_only") or {}
    lines = [
        f"Keyword: {keyword}",
        f"Site: {SITES.get(site, {}).get('label', site)}",
        f"Post type: {post_type}",
        f"ASIN: {prod.get('asin', '')}",
        f"DP URL: {prod.get('dp_url', '')}",
        f"Title: {prod.get('exact_title', '')}",
        f"Brand: {prod.get('brand', '')}",
        f"Model: {prod.get('model', '')}",
        f"Store: {(prod.get('store') or {}).get('name', '')} "
        f"{(prod.get('store') or {}).get('url', '')}".rstrip(),
        f"DP verified: {'yes' if prod.get('dp_verified') else 'no'} "
        f"({prod.get('dp_checked_date', '')})",
        "",
        "== INTERNAL ONLY (never publish) ==",
        f"Price: {internal.get('price', '')}",
        f"List price: {internal.get('list_price', '')}",
        f"Coupon: {internal.get('coupon', '')}",
        f"Availability: {internal.get('availability', '')}",
        f"Sold by: {internal.get('sold_by', '')}",
        f"Ships from: {internal.get('ships_from', '')}",
        f"Bought past month: {internal.get('bought_past_month', '')}",
        f"Rating: {internal.get('rating') or ''}",
        f"Review count: {internal.get('review_count') or ''}",
    ]
    if internal.get("rating_distribution"):
        lines.append("Rating distribution: " + ", ".join(
            f"{k} {v}" for k, v in
            internal["rating_distribution"].items()))
    if internal.get("review_ai_summary"):
        lines += ["", "Customers say — review AI summary (internal):",
                  internal["review_ai_summary"]]
    if internal.get("review_themes"):
        lines += ["", "Review themes/aspects (internal):"] + \
            [f"- {t}" for t in internal["review_themes"]]
    if internal.get("top_reviews"):
        lines += ["", "Top reviews (internal only — never publish "
                      "verbatim):"]
        for rev in internal["top_reviews"]:
            head = " · ".join(str(x) for x in (
                f"{rev['rating']} stars" if rev.get("rating") else "",
                rev.get("title", ""),
                rev.get("review_date", "")) if x)
            lines.append(f"- {head}" if head else "-")
            if rev.get("body"):
                lines.append(f"  {rev['body']}")
            if rev.get("helpful"):
                lines.append(f"  ({rev['helpful']})")
    _note = review_section_note(prod)
    if _note:
        lines += ["", f"Review data note: {_note}"]
    if prod.get("top_highlights"):
        lines += ["", "== Top highlights =="] + \
            [f"- {h}" for h in prod["top_highlights"]]
    if prod.get("about_bullets"):
        lines += ["", "== About this item =="] + \
            [f"- {b}" for b in prod["about_bullets"]]
    for section in prod.get("product_information") or []:
        lines += ["", f"== {section.get('heading', 'Product information')} =="]
        lines += [f"{k}: {v}" for k, v in section.get("rows") or []]
    if prod.get("whats_in_the_box"):
        lines += ["", f"What's in the box: {prod['whats_in_the_box']}"]
    if prod.get("warranty"):
        lines += [f"Warranty: {prod['warranty']}"]
    if prod.get("variants"):
        lines += ["", "== Variants =="] + [
            f"- {v.get('dimension', '')}: {v.get('label', '')} "
            f"({v.get('asin', '')})" for v in prod["variants"]]
    comparison = prod.get("comparison_table")
    if comparison:
        lines += ["", "== Comparison table =="]
        cols = comparison.get("columns") or []
        if cols:
            lines.append("Columns: " + " | ".join(
                f"{c.get('asin', '')} {c.get('title', '')}".strip()
                for c in cols))
        for row in comparison.get("rows") or []:
            lines.append(f"{row['label']}: " +
                         " | ".join(row.get("values") or []))
    if prod.get("description"):
        lines += ["", "== Product description ==", prod["description"]]
    if prod.get("aplus_text"):
        lines += ["", "== A+ content ==", prod["aplus_text"]]
    downloaded = (prod.get("images") or {}).get("downloaded") or []
    if downloaded:
        lines += ["", "== Images (reference only — do not host) =="] + \
            [f"- images/{d['filename']}" for d in downloaded]
    completeness = prod.get("data_completeness") or data_completeness(prod)
    lines += ["", f"== Data completeness: {completeness.get('score', '')} =="]
    if completeness.get("missing"):
        lines.append("Not present on this listing: " +
                     ", ".join(completeness["missing"]))
    else:
        lines.append("All expected fields present.")
    return "\n".join(lines) + "\n"


def build_post_zip(dest_zip, site, keyword, post_type, products,
                   notes, image_files=None):
    """Write the post-data zip. image_files: {asin: [(arcname,
    local_path), ...]}. Returns dest_zip."""
    image_files = image_files or {}
    post_meta = {
        "site": site, "site_label": SITES.get(site, {}).get("label", site),
        "keyword": keyword, "post_type": post_type,
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "asin_order": [p.get("asin") for p in products],
        "gate_verdicts": {p.get("asin"): p.get("dp_verdict") or {}
                          for p in products},
        "data_completeness": {p.get("asin"): p.get("data_completeness") or {}
                              for p in products},
        "warnings": duplicate_variant_warnings(products),
        "internal_only_note": "Price/rating/review fields are "
                              "internal research only — never "
                              "publish (no Creator API). Amazon "
                              "images are AI reference only — "
                              "never host.",
    }
    os.makedirs(os.path.dirname(os.path.abspath(dest_zip)), exist_ok=True)
    tmp = dest_zip + ".tmp"
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("post.json", json.dumps(post_meta, indent=2,
                                            ensure_ascii=False))
        zf.writestr("products.csv",
                    build_products_csv(keyword, post_type, products))
        zf.writestr("notes.txt", "\n".join(notes or []) + "\n")
        for prod in products:
            asin = prod.get("asin") or "UNKNOWN"
            zf.writestr(f"{asin}/product.json",
                        json.dumps(prod, indent=2, ensure_ascii=False))
            zf.writestr(f"{asin}/info.txt",
                        build_info_txt(keyword, site, post_type, prod))
            for arcname, local_path in image_files.get(asin) or []:
                if os.path.isfile(local_path):
                    zf.write(local_path, f"{asin}/images/{arcname}")
    os.replace(tmp, dest_zip)
    return dest_zip


def scan_post_data_zips(outputs_dir=None):
    """Zip list for the Post Data tab, newest first."""
    outputs_dir = outputs_dir or OUTPUTS_DIR
    out = []
    if os.path.isdir(outputs_dir):
        for name in sorted(os.listdir(outputs_dir), reverse=True):
            if not name.endswith(".zip"):
                continue
            path = os.path.join(outputs_dir, name)
            site = ""
            for key in SITES:
                if name.startswith(f"post-data-{key}-"):
                    site = key
            out.append({"filename": name, "site": site,
                        "size": os.path.getsize(path),
                        "mtime": os.path.getmtime(path),
                        "drive_folder":
                            SITES.get(site, {}).get("drive_folder", "")})
    return out


# ---------------------------------------------------------------------------
# Runner (browser; reuses Scraper profile/US-location/download)
# ---------------------------------------------------------------------------

# Pacing (2026-12-14). Post Data hit Amazon's human-verification
# checkpoint on every run while Scraper / Video Inputs rarely did.
# Root cause was request volume: Post Data re-fetched every ASIN on
# every run (no resume), scrolled the page (extra lazy-load XHRs),
# never waited for the product page to be ready, and downloaded up to
# 24 images per ASIN. These constants pace the run like a human
# reader instead of a burst.
ASIN_GAP_SECONDS = (2.0, 4.0)   # collect pause between ASINs
# Verify-only gap (2026-12-16 anti-block): verify hits dp pages
# back-to-back with no scroll/download dwell, so 2-4s read as a
# burst and drew direct blocks. Collect keeps its own pacing.
VERIFY_GAP_SECONDS = (6.0, 12.0)
# Slow human-like scroll (2026-12-14): the old 3 instant scrollTo
# jumps (33/66/100% of page height) still read as a bot burst and
# drew a human-verification checkpoint once per run. Now: many
# small wheel steps (a jittered fraction of the viewport each)
# with jittered reading pauses, capped in steps and total time.
SCROLL_STEP_VIEWPORT_FRACTION = (0.45, 0.75)
SCROLL_PAUSE_SECONDS = (0.8, 1.6)
SCROLL_MAX_STEPS = 14
SCROLL_MAX_SECONDS = 20.0
PAGE_READY_TIMEOUT_MS = 8000    # wait for #productTitle before scraping


def scroll_step_plan(page_height, viewport_height, rng=None):
    """Gradual scroll plan: [(delta_px, pause_seconds), ...].

    Pure/testable. Each step moves less than one viewport (never an
    instant jump), pauses are jittered, and the plan is capped at
    SCROLL_MAX_STEPS steps / SCROLL_MAX_SECONDS total pause so a
    very tall dp page cannot stall the run. Returns [] when the
    page already fits the viewport (or metrics are unknown)."""
    rng = rng or random
    try:
        page_height = float(page_height or 0)
        viewport_height = float(viewport_height or 0)
    except (TypeError, ValueError):
        return []
    if viewport_height <= 0 or page_height <= viewport_height:
        return []
    plan, travelled, paused = [], 0.0, 0.0
    # Stop a little short of the very bottom; lazy sections load
    # well before the footer.
    target = page_height - viewport_height
    while (travelled < target and len(plan) < SCROLL_MAX_STEPS
           and paused < SCROLL_MAX_SECONDS):
        delta = viewport_height * rng.uniform(
            *SCROLL_STEP_VIEWPORT_FRACTION)
        pause = rng.uniform(*SCROLL_PAUSE_SECONDS)
        if paused + pause > SCROLL_MAX_SECONDS:
            pause = max(0.0, SCROLL_MAX_SECONDS - paused)
        plan.append((round(delta), round(pause, 3)))
        travelled += delta
        paused += pause
    return plan


# Targeted reviews phase (2026-12-14): the capped main scroll can
# stop above the reviews section (below A+/comparison), so aspect
# chips / top-review cards never lazy-load — owner zip had the
# Customers-say summary but empty themes/top_reviews on all 5.
# After the main scroll, gently wheel toward the reviews anchor
# and wait bounded time for cards/aspects to appear.
REVIEWS_SCROLL_MAX_STEPS = 28
REVIEWS_SCROLL_MAX_SECONDS = 36.0
REVIEWS_WAIT_TIMEOUT_MS = 6000
# Top reviews are opportunistic only (owner decision 2026-12-14):
# guest sessions show at most one featured review, anecdotal next
# to the Customers-say summary + aspect themes that carry the
# pros/cons. Scrolling ends at the reviews anchor; review cards
# already in the DOM at extraction time are parsed as a free
# bonus, but no extra scroll/wait hunts for them.


def scroll_to_reviews_plan(distance_px, viewport_height, rng=None):
    """Signed gradual plan toward the reviews anchor.

    distance_px > 0: anchor below viewport; < 0: already scrolled
    past it. Steps are jittered sub-viewport wheel deltas with
    jittered pauses, capped steps/total pause. [] when the anchor
    is already roughly in view or metrics are unknown."""
    rng = rng or random
    try:
        distance = float(distance_px or 0)
        viewport = float(viewport_height or 0)
    except (TypeError, ValueError):
        return []
    if viewport <= 0 or abs(distance) < viewport * 0.25:
        return []
    sign = 1 if distance > 0 else -1
    remaining = abs(distance)
    plan, paused = [], 0.0
    while (remaining > viewport * 0.25
           and len(plan) < REVIEWS_SCROLL_MAX_STEPS
           and paused < REVIEWS_SCROLL_MAX_SECONDS):
        delta = min(remaining, viewport * rng.uniform(
            *SCROLL_STEP_VIEWPORT_FRACTION))
        pause = rng.uniform(*SCROLL_PAUSE_SECONDS)
        if paused + pause > REVIEWS_SCROLL_MAX_SECONDS:
            pause = max(0.0, REVIEWS_SCROLL_MAX_SECONDS - paused)
        plan.append((sign * round(delta), round(pause, 3)))
        remaining -= delta
        paused += pause
    return plan


def reviews_scroll_should_continue(distance_px, viewport_height,
                                   steps_done, paused_seconds,
                                   near_bottom=False,
                                   anchor_found=True):
    """Whether the targeted reviews phase should take another
    gentle step. Owner live observation 2026-12-14: scrolling
    stopped before the reviews section on tall dp pages, so this
    phase re-measures the anchor after every step and keeps
    going until the anchor is near the viewport, the page bottom
    is reached, or the step/time caps hit. When the anchor is not
    in the DOM yet (lazy placeholder), keep scrolling down until
    it appears or the bottom/caps stop us."""
    if steps_done >= REVIEWS_SCROLL_MAX_STEPS:
        return False
    if paused_seconds >= REVIEWS_SCROLL_MAX_SECONDS:
        return False
    try:
        viewport = float(viewport_height or 0)
        distance = float(distance_px or 0)
    except (TypeError, ValueError):
        return False
    if viewport <= 0:
        return False
    if not anchor_found:
        return not near_bottom
    if abs(distance) < viewport * 0.25:
        return False
    if near_bottom and distance > 0:
        return False
    return True




def asin_gap_seconds():
    """Random inter-ASIN pause. A fixed interval is itself a bot
    signature; a jittered one is not."""
    return random.uniform(*ASIN_GAP_SECONDS)


def verify_gap_seconds():
    """Longer jittered pause between verify dp checks."""
    return random.uniform(*VERIFY_GAP_SECONDS)


def human_warmup(page, rng=random):
    """Homepage dwell + mouse movement before the first dp page.

    Landing cold on /dp/ URLs with zero prior browsing is a bot
    pattern; a short homepage stay with mouse movement is not.
    Best-effort: any failure is ignored, verify proceeds."""
    try:
        if "amazon.com" not in (page.url or ""):
            page.goto("https://www.amazon.com/", timeout=15000,
                      wait_until="domcontentloaded")
    except Exception:
        return
    try:
        for _ in range(rng.randint(3, 5)):
            page.mouse.move(rng.randint(150, 1100),
                            rng.randint(120, 650),
                            steps=rng.randint(8, 20))
            time.sleep(rng.uniform(0.6, 1.4))
        page.mouse.wheel(0, rng.randint(250, 550))
        time.sleep(rng.uniform(1.5, 3.0))
        page.mouse.wheel(0, -rng.randint(150, 400))
        time.sleep(rng.uniform(0.8, 1.8))
    except Exception:
        pass


def human_dp_dwell(page, rng=random):
    """Small random mouse/scroll on a dp page before extracting,
    so the visit is not goto -> instant JS read -> next ASIN."""
    try:
        page.mouse.move(rng.randint(200, 1000), rng.randint(150, 550),
                        steps=rng.randint(6, 16))
        time.sleep(rng.uniform(0.5, 1.2))
        page.mouse.wheel(0, rng.randint(120, 350))
        time.sleep(rng.uniform(0.7, 1.5))
    except Exception:
        pass


def find_reusable_product(asin, existing_products):
    """Previously collected product dict for `asin`, or None.

    Resume support (2026-12-14): a re-run of the same keyword + ASIN
    set used to re-fetch every dp page, which is what pushed Post Data
    into Amazon's checkpoint. Video Inputs already reuses completed
    ASINs; Post Data now does the same. A product is reusable only
    when it was collected successfully and its images are still on
    disk, so a partial or blocked run never poisons the next one.
    """
    asin = (asin or "").upper()
    for prod in existing_products or []:
        if (prod.get("asin") or "").upper() != asin:
            continue
        if (prod.get("dp_verdict") or {}).get("status") not in ("ok", ""):
            continue
        if not prod.get("exact_title"):
            continue
        return prod
    return None


def load_existing_products(zip_path):
    """Products from a previous post-data zip for the same keyword.

    Reads every <ASIN>/product.json inside the zip. Returns [] when
    the zip is missing or unreadable — a corrupt previous zip must
    never stop a fresh run.
    """
    if not zip_path or not os.path.isfile(zip_path):
        return []
    out = []
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for name in zf.namelist():
                if not name.endswith("/product.json"):
                    continue
                try:
                    out.append(json.loads(zf.read(name).decode("utf-8")))
                except Exception:
                    continue
    except Exception:
        return []
    return out


def copy_reused_images(prod, src_zip, dest_dir):
    """Extract a reused product's images from the old zip into
    dest_dir. Returns [(filename, local_path)] for the files that
    were actually written."""
    written = []
    if not src_zip or not os.path.isfile(src_zip):
        return written
    asin = prod.get("asin") or ""
    try:
        with zipfile.ZipFile(src_zip) as zf:
            for item in (prod.get("images") or {}).get("downloaded") or []:
                filename = item.get("filename") or ""
                if not filename:
                    continue
                arc = f"{asin}/images/{filename}"
                try:
                    data = zf.read(arc)
                except KeyError:
                    continue
                dest = os.path.join(dest_dir, filename)
                with open(dest, "wb") as f:
                    f.write(data)
                written.append((filename, dest))
    except Exception:
        return written
    return written


class PostDataCollector:
    """One keyword + ASIN set -> one post-data zip.

    state keys: isCollectingPostData, postDataProgress,
    postDataZips, postDataStatus. A block page stops the run
    (never bypassed); a failed dp page skips that ASIN with a note.
    """

    def __init__(self, state, lock):
        self.state = state
        self.lock = lock
        self.cancelled = False
        self._scraper = Scraper(state, lock)

    def stop(self):
        self.cancelled = True
        self._scraper.cancelled = True

    def _set(self, **kw):
        with self.lock:
            self.state.update(kw)


    def verify_only(self, config):
        """dp-check ASINs without collecting/downloading anything.

        Top of the dp page only (title/availability/price via
        DP_JS, no scroll) so it is fast and low-risk. Rows land in
        state["postDataVerifyResults"] as they complete; a block
        page stops the run (never bypassed)."""
        from playwright.sync_api import sync_playwright
        from scraper import DP_JS

        entries = config.get("entries") or []
        if not entries:
            self._set(isVerifyingPostData=False,
                      postDataVerifyStatus="Enter at least one ASIN "
                                           "to verify.")
            return
        url_template = config.get("dp_url_template",
                                  "https://www.amazon.com/dp/{asin}")
        rows = []
        self.cancelled = False
        self._scraper.cancelled = False
        self._set(isVerifyingPostData=True, postDataVerifyResults=rows,
                  error=None, block_text=None, block_url=None,
                  postDataVerifyStatus=f"Verifying {len(entries)} "
                                       f"ASINs (no download)...")
        stopped = None
        try:
            with sync_playwright() as pw:
                context, page = self._scraper._open_browser(pw, config)
                if config.get("usLocation", True):
                    self._set(postDataVerifyStatus=
                              "Checking US location (New York 10001)...")
                    self._scraper._ensure_us_location(page)
                human_warmup(page)
                try:
                    for i, entry in enumerate(entries, 1):
                        if self.cancelled:
                            stopped = "cancelled"
                            break
                        asin = entry["asin"]
                        self._set(postDataVerifyStatus=
                                  f"[{i}/{len(entries)}] Verifying "
                                  f"{asin}...")
                        url = url_template.format(asin=asin)
                        load_error = None
                        try:
                            page.goto(url, timeout=12000,
                                      wait_until="domcontentloaded")
                        except Exception as exc:
                            load_error = str(exc)[:300]
                        try:
                            page.wait_for_selector(
                                "#corePriceDisplay_desktop_feature_div "
                                ".a-offscreen, #corePrice_feature_div "
                                ".a-offscreen, #productTitle",
                                timeout=5000)
                        except Exception:
                            pass
                        time.sleep(1.5)
                        human_dp_dwell(page)
                        body_text = ""
                        try:
                            body_text = page.evaluate(
                                "() => document.body ? "
                                "document.body.innerText : ''")
                        except Exception:
                            pass
                        page_url = url
                        try:
                            page_url = page.url or url
                        except Exception:
                            pass
                        if load_error and not body_text.strip():
                            rows.append(shape_verify_row(entry, {
                                "status": "blocked",
                                "reason": "dp page could not be "
                                          f"loaded: {load_error}",
                                "title": "", "price": ""}))
                            stopped = "load_error"
                        else:
                            dp = {}
                            try:
                                dp = page.evaluate(DP_JS) or {}
                            except Exception:
                                dp = {}
                            # No keyword relevance gate here: the
                            # expected-model + accessory checks in
                            # shape_verify_row judge the title.
                            # Passing the title as its own keyword
                            # keeps verdict_from_dp to blocked /
                            # not_found / unavailable / ok.
                            verdict = verdict_from_dp(
                                dp.get("title") or asin,
                                dp.get("title"), body_text,
                                config={**config,
                                        "strictRelevance": False,
                                        "kitchenRelevance": False,
                                        "excludeAccessories": False},
                                dp_price_candidates=dp.get(
                                    "price_candidates"),
                                dp_availability=dp.get("availability"),
                                page_url=page_url)
                            rows.append(shape_verify_row(
                                entry, verdict,
                                availability=dp.get("availability")))
                            if verdict.get("status") == "blocked":
                                self._set(block_text=body_text[:2000],
                                          block_url=page_url)
                                stopped = "blocked"
                        dup = duplicate_verify_warnings(rows)
                        for row in rows:
                            row["warnings"] = [
                                w for w in row.get("warnings") or []
                                if not w.startswith(
                                    "Possible variant duplicate")]
                            if row["asin"] in dup:
                                row["warnings"].append(dup[row["asin"]])
                        self._set(postDataVerifyResults=list(rows))
                        if stopped:
                            break
                        if i < len(entries) and not self.cancelled:
                            time.sleep(verify_gap_seconds())
                finally:
                    context.close()
        except Exception as exc:  # noqa: BLE001 - surfaced to UI
            self._set(isVerifyingPostData=False, error=str(exc),
                      postDataVerifyStatus=f"Verify error: {exc}")
            return
        ok = sum(1 for r in rows if r.get("status") == "ok")
        summary = f"{ok} ok of {len(rows)} checked"
        if stopped == "blocked":
            status = (f"STOPPED: Amazon block page during verify "
                      f"({summary}).")
        elif stopped == "load_error":
            status = (f"STOPPED: a dp page could not be loaded "
                      f"({summary}).")
        elif stopped == "cancelled" or self.cancelled:
            status = f"Verify cancelled ({summary})."
        else:
            status = f"Verify complete: {summary}."
        self._set(isVerifyingPostData=False,
                  postDataVerifyResults=list(rows),
                  postDataVerifyStatus=status, status=status)

    def collect(self, config):
        from playwright.sync_api import sync_playwright

        site = str(config.get("site") or "sweeppick").lower()
        if site not in SITES:
            site = "sweeppick"
        post_type = str(config.get("post_type") or "roundup").lower()
        if post_type not in POST_TYPES:
            post_type = "roundup"
        keyword = str(config.get("keyword") or "").strip()
        asins = parse_asins(" ".join(config.get("asins") or []))
        if not keyword or not asins:
            self._set(isCollectingPostData=False,
                      postDataStatus="Enter a keyword and at least "
                                     "one ASIN for Post Data.")
            return
        os.makedirs(OUTPUTS_DIR, exist_ok=True)
        url_template = config.get("dp_url_template",
                                  "https://www.amazon.com/dp/{asin}")
        progress, products, notes = [], [], []
        image_files = {}
        # Resume: a previous zip for this keyword+site supplies the
        # ASINs that are already complete, so a re-run only fetches
        # what is missing (2026-12-14 — this is what keeps Post Data
        # out of Amazon's checkpoint on repeat runs).
        prev_zip = os.path.join(OUTPUTS_DIR, zip_filename(site, keyword))
        existing_products = load_existing_products(prev_zip)
        reuse_enabled = bool(config.get("reuseExisting", True))
        tmp_root = os.path.join(
            OUTPUTS_DIR,
            f".tmp-post-{slugify(keyword)}-{int(time.time())}")
        self.cancelled = False
        self._scraper.cancelled = False
        self._set(isCollectingPostData=True, postDataProgress=progress,
                  error=None, block_text=None, block_url=None,
                  postDataStatus=f"Collecting post data for "
                                 f"{len(asins)} ASINs ({keyword})...")
        stopped = None
        try:
            with sync_playwright() as pw:
                context, page = self._scraper._open_browser(pw, config)
                if config.get("usLocation", True):
                    self._set(postDataStatus="Checking US location "
                                             "(New York 10001)...")
                    if not self._scraper._ensure_us_location(page):
                        notes.append("US location (New York 10001) "
                                     "could not be confirmed — "
                                     "availability may differ.")
                try:
                    for i, asin in enumerate(asins, 1):
                        if self.cancelled:
                            stopped = "cancelled"
                            break
                        entry = {"asin": asin, "status": "running",
                                 "note": ""}
                        progress.append(entry)
                        self._set(
                            postDataProgress=list(progress),
                            postDataStatus=f"[{i}/{len(asins)}] "
                                           f"Post data {asin}...")
                        # Resume: reuse a complete ASIN from the
                        # previous zip — no dp request at all.
                        if reuse_enabled:
                            reused = find_reusable_product(
                                asin, existing_products)
                            if reused is not None:
                                asin_tmp = os.path.join(tmp_root, asin)
                                os.makedirs(asin_tmp, exist_ok=True)
                                copied = copy_reused_images(
                                    reused, prev_zip, asin_tmp)
                                if copied:
                                    image_files[asin] = copied
                                    reused["images"]["downloaded"] = [
                                        {"filename": fn, "kind": "gallery",
                                         "url": ""}
                                        for fn, _p in copied]
                                    reused["data_completeness"] = \
                                        data_completeness(reused)
                                    products.append(reused)
                                    entry.update(
                                        status="reused",
                                        note=f"{reused.get('exact_title', '')[:60]}"
                                             f" · {len(copied)} images · "
                                             f"reused from previous zip")
                                    self._set(
                                        postDataProgress=list(progress),
                                        postDataStatus=f"[{i}/{len(asins)}] "
                                                       f"{asin} reused")
                                    continue
                        url = url_template.format(asin=asin)
                        load_error = None
                        try:
                            page.goto(url, timeout=15000,
                                      wait_until="domcontentloaded")
                        except Exception as exc:
                            load_error = str(exc)[:300]
                        # Wait for the product page to actually be
                        # ready instead of scraping a half-rendered
                        # page (Video Inputs already does this).
                        try:
                            page.wait_for_selector(
                                "#productTitle",
                                timeout=PAGE_READY_TIMEOUT_MS)
                        except Exception:
                            pass
                        time.sleep(1.5)
                        # Slow human-like scroll so lazy
                        # A+/comparison/review blocks load: small
                        # jittered wheel steps with reading pauses
                        # (scroll_step_plan), stopping near the
                        # bottom. Instant scrollTo jumps drew a
                        # human-verification checkpoint once per
                        # run; a gradual read does not fire every
                        # lazy XHR at once.
                        try:
                            metrics = page.evaluate(
                                "() => ({height: Math.max("
                                "document.body ? "
                                "document.body.scrollHeight : 0, "
                                "document.documentElement ? "
                                "document.documentElement"
                                ".scrollHeight : 0), "
                                "viewport: window.innerHeight || 0})"
                            ) or {}
                            for delta, pause in scroll_step_plan(
                                    metrics.get("height"),
                                    metrics.get("viewport")):
                                if self.cancelled:
                                    break
                                try:
                                    page.mouse.wheel(0, delta)
                                except Exception:
                                    page.evaluate(
                                        "(d) => window.scrollBy(0, d)",
                                        delta)
                                time.sleep(pause)
                                near_bottom = page.evaluate(
                                    "() => (window.scrollY + "
                                    "window.innerHeight) >= "
                                    "(Math.max(document.body ? "
                                    "document.body.scrollHeight : 0, "
                                    "document.documentElement ? "
                                    "document.documentElement"
                                    ".scrollHeight : 0) - 80)")
                                if near_bottom:
                                    break
                        except Exception:
                            pass
                        # Targeted reviews phase: re-measure the
                        # reviews anchor after every gentle step
                        # and keep scrolling until it is near the
                        # viewport, the page bottom is reached, or
                        # caps hit (28 steps / 36s pause). Owner
                        # observed the capped main scroll stopping
                        # above the reviews section on tall pages.
                        # If the anchor is not in the DOM yet,
                        # keep scrolling down until it appears.
                        try:
                            steps_done, paused_total = 0, 0.0
                            while not self.cancelled:
                                info = page.evaluate(
                                    "() => { const el = "
                                    "document.querySelector("
                                    "'#reviewsMedley, "
                                    "#customerReviews, "
                                    "[data-hook=\"cr-summarization-"
                                    "text\"]'); const vh = "
                                    "window.innerHeight || 0; "
                                    "const bottom = (window.scrollY "
                                    "+ vh) >= (Math.max("
                                    "document.body ? "
                                    "document.body.scrollHeight : 0, "
                                    "document.documentElement ? "
                                    "document.documentElement"
                                    ".scrollHeight : 0) - 80); "
                                    "if (!el) return {found: false, "
                                    "distance: vh, viewport: vh, "
                                    "near_bottom: bottom}; "
                                    "const r = "
                                    "el.getBoundingClientRect(); "
                                    "return {found: true, distance: "
                                    "r.top - vh * 0.3, viewport: vh, "
                                    "near_bottom: bottom}; }") or {}
                                if not reviews_scroll_should_continue(
                                        info.get("distance"),
                                        info.get("viewport"),
                                        steps_done, paused_total,
                                        near_bottom=bool(
                                            info.get("near_bottom")),
                                        anchor_found=bool(
                                            info.get("found"))):
                                    break
                                plan = scroll_to_reviews_plan(
                                    info.get("distance")
                                    if info.get("found")
                                    else (info.get("viewport") or 900),
                                    info.get("viewport"))
                                if not plan:
                                    # Anchor far but plan empty
                                    # (metrics edge): one gentle
                                    # step down and re-measure.
                                    delta, pause = 400, 1.0
                                else:
                                    delta, pause = plan[0]
                                try:
                                    page.mouse.wheel(0, delta)
                                except Exception:
                                    page.evaluate(
                                        "(d) => window.scrollBy"
                                        "(0, d)", delta)
                                time.sleep(pause)
                                steps_done += 1
                                paused_total += pause
                            try:
                                page.wait_for_selector(
                                    '[data-hook*="summarization-'
                                    'attribute"], '
                                    '.cr-lighthouse-term',
                                    timeout=REVIEWS_WAIT_TIMEOUT_MS)
                            except Exception:
                                pass
                        except Exception:
                            pass
                        body_text = ""
                        try:
                            body_text = page.evaluate(
                                "() => document.body ? "
                                "document.body.innerText : ''")
                        except Exception:
                            pass
                        # The live URL after redirects: a dp request can
                        # land on /checkpoint/... (human verification),
                        # which the requested `url` would not reveal.
                        page_url = url
                        try:
                            page_url = page.url or url
                        except Exception:
                            pass
                        if load_error and not body_text.strip():
                            entry.update(status="failed",
                                         note=f"dp load failed: "
                                              f"{load_error}")
                            notes.append(f"{asin}: dp page could not "
                                         f"be loaded ({load_error})")
                            self._set(postDataProgress=list(progress))
                            continue
                        if is_checkpoint_url(page_url):  # text judged by verdict_from_dp with title
                            entry.update(
                                status="blocked",
                                note=("Amazon human-verification page"
                                      if is_checkpoint_url(page_url)
                                      else "Amazon block page"))
                            self._set(block_text=body_text[:2000],
                                      block_url=page_url,
                                      postDataProgress=list(progress))
                            stopped = "blocked"
                            break
                        raw = {}
                        try:
                            raw = page.evaluate(POST_DETAILS_JS) or {}
                        except Exception:
                            raw = {}
                        # List price from price candidates via DP_JS
                        # shape: reuse verdict price as main price.
                        from scraper import DP_JS
                        dp = {}
                        try:
                            dp = page.evaluate(DP_JS) or {}
                        except Exception:
                            dp = {}
                        verdict = verdict_from_dp(
                            keyword, raw.get("title") or dp.get("title"),
                            body_text, config=config,
                            dp_price_candidates=dp.get("price_candidates"),
                            dp_availability=dp.get("availability"),
                            page_url=page_url)
                        if verdict.get("status") == "blocked":
                            entry.update(status="blocked",
                                         note="Amazon block page")
                            stopped = "blocked"
                            break
                        for cand in dp.get("price_candidates") or []:
                            if isinstance(cand, dict) and \
                                    cand.get("kind") == "list":
                                raw["list_price"] = cand.get("text", "")
                                break
                        prod = shape_product(raw, asin, keyword,
                                             verdict=verdict)
                        _rnote = review_section_note(prod)
                        if _rnote:
                            notes.append(f"{asin}: {_rnote}")
                        # Images: gallery only, up to 8 (2026-12-14).
                        # Description/A+ large images are no longer
                        # downloaded: the 8 gallery images are enough
                        # reference material for AI representative
                        # images, and this matches the Video Inputs
                        # flow exactly (pick_image_urls default limit).
                        asin_tmp = os.path.join(tmp_root, asin)
                        os.makedirs(asin_tmp, exist_ok=True)
                        downloaded = []
                        gallery = pick_image_urls(
                            prod["images"]["gallery_urls"], limit=8)
                        for n, img_url in enumerate(gallery, 1):
                            if self.cancelled:
                                break
                            ext = ".png" if ".png" in img_url.lower() \
                                else ".jpg"
                            if n == 1:
                                filename = f"01-hero{ext}"
                            else:
                                filename = f"gallery-{n:02d}{ext}"
                            dest = os.path.join(asin_tmp, filename)
                            if self._scraper._download_file(
                                    context, img_url, dest):
                                downloaded.append(
                                    {"filename": filename,
                                     "kind": "gallery", "url": img_url})
                                image_files.setdefault(asin, []).append(
                                    (filename, dest))
                        prod["images"]["downloaded"] = downloaded
                        # Recompute: completeness was scored inside
                        # shape_product before the images existed, so
                        # the "images" field would always read missing.
                        prod["data_completeness"] = data_completeness(prod)
                        products.append(prod)
                        entry.update(
                            status="done",
                            note=f"{prod['exact_title'][:60]} · "
                                 f"{len(downloaded)} images · "
                                 f"gate {verdict.get('status')}")
                        if verdict.get("status") != "ok":
                            notes.append(
                                f"{asin}: gate {verdict.get('status')}"
                                f" — {verdict.get('reason', '')}")
                        self._set(postDataProgress=list(progress))
                        # Jittered pause before the next ASIN so the
                        # run does not look like a burst.
                        if i < len(asins) and not self.cancelled:
                            time.sleep(asin_gap_seconds())
                finally:
                    context.close()
        except Exception as exc:  # noqa: BLE001 - surfaced to UI
            self._set(isCollectingPostData=False, error=str(exc),
                      postDataStatus=f"Post Data error: {exc}")
            shutil.rmtree(tmp_root, ignore_errors=True)
            return

        zip_path = ""
        if products:
            notes.extend(duplicate_variant_warnings(products))
            filename = zip_filename(site, keyword)
            zip_path = os.path.join(OUTPUTS_DIR, filename)
            build_post_zip(zip_path, site, keyword, post_type,
                           products, notes, image_files)
        shutil.rmtree(tmp_root, ignore_errors=True)
        zips = scan_post_data_zips()
        reused_count = sum(1 for p in progress
                           if p.get("status") == "reused")
        reused_note = (f", {reused_count} reused" if reused_count else "")
        if stopped == "blocked":
            status = (f"STOPPED: Amazon block page during Post Data "
                      f"({len(products)}/{len(asins)} collected"
                      f"{reused_note}"
                      + (f", zip saved)." if zip_path else ")."))
        elif stopped == "cancelled" or self.cancelled:
            status = (f"Post Data cancelled ({len(products)}/"
                      f"{len(asins)} collected{reused_note}"
                      + (", zip saved)." if zip_path else ")."))
        else:
            status = (f"Post Data complete: {len(products)}/"
                      f"{len(asins)} ASINs{reused_note} → "
                      f"{os.path.basename(zip_path)}")
        self._set(isCollectingPostData=False, postDataZips=zips,
                  postDataStatus=status, status=status)
