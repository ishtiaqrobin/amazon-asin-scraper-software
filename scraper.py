"""ASIN Scraper core — Python port of amazon-asin-scraper-v1.3.

Ports, faithfully:
  * content.js  -> COLLECT_JS (page.evaluate): parses Amazon search-result DOM
  * background.js checkRelevance() -> check_relevance()
  * background.js startScraping()  -> scrape_keywords(): paging, filters,
    dedup, ranking (sales, then reviews, then rating), early stop
  * background.js buildCsvFromResults() -> build_csv()

Hard rules:
  * No Amazon login, no purchases, no captcha bypass, no stealth/evasion
    plugins, no proxies/rotation. On a block page the run STOPS and the
    exact page text is recorded in state["block_text"].
  * ASINs are only ever taken from a live Amazon search page.
"""

import csv
import io
import json
import math
import os
import re
import shutil
import threading
import time
from urllib.parse import quote


def applog(message):
    """Timestamped terminal log line (user request 2026-12-17:
    the terminal must show what happens, when). Flushed so lines
    appear immediately in the run.bat window. Never log secrets."""
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)

# ---------------------------------------------------------------------------
# Block-page detection (exact markers seen on Amazon's refusal pages)
#
# 2026-12-14: the "Check the box to continue" / "I am human" checkpoint
# page (amazon.com/checkpoint/continue?token=...) was NOT detected, so
# POST_DETAILS_JS ran on it, found no #productTitle, and the ASIN was
# reported as gate "not_found" (a dead ASIN) instead of "blocked". The
# checkpoint markers below fix that misreport. Detection only — the
# checkbox is never clicked (no captcha/bot-check bypass).
# ---------------------------------------------------------------------------
BLOCK_MARKERS = [
    "access restricted",
    "unauthorized ai agent",
    "enter the characters you see",
    "click the button below to continue shopping",
    "sorry, we just need to make sure you're not a robot",
    "to continue, please enter the characters",
    "automated access",
    # Human-verification / checkpoint page (2026-12-14)
    "check the box to continue",
    "i am human",
    "verify you are human",
    "type the characters you see",
    "enter the characters below",
    "robot check",
]

# URL fragments that identify a checkpoint / captcha interstitial even
# when the page text is localized or still rendering. Checked in
# addition to BLOCK_MARKERS because the URL is language-independent.
CHECKPOINT_URL_MARKERS = (
    "/checkpoint/",
    "/errors/validatecaptcha",
    "validatecaptcha",
    "/gp/aw/d.html",
)

# ---------------------------------------------------------------------------
# content.js port: JS run inside the Amazon page via page.evaluate().
# Mirrors collectAsins() + extractPastMonthSales() selector-for-selector.
# ---------------------------------------------------------------------------
COLLECT_JS = r"""
() => {
  const products = [];
  const results = document.querySelectorAll('div[data-component-type="s-search-result"]');
  const salesPattern = /(?:over\s*)?(\d+(?:[.,]\d+)?)\s*([kKmM])?\s*\+?\s*(?:bought|ordered)\s*(?:in\s*(?:the\s*)?past\s*month)?/i;

  function extractSales(el) {
    let pastMonthSales = 0, salesString = "";
    const cands = el.querySelectorAll('span.a-size-base, span.a-color-secondary, div.a-row span');
    for (const elem of cands) {
      if (elem.children.length > 2) continue;
      const text = (elem.innerText || "").trim();
      if (/(?:bought|ordered)\s*(?:in\s*(?:the\s*)?past\s*month)?/i.test(text)) {
        const m = text.match(salesPattern);
        if (m) {
          salesString = m[0].trim();
          let num = parseFloat(m[1].replace(/,/g, ""));
          const u = (m[2] || "").toUpperCase();
          pastMonthSales = u === 'K' ? Math.round(num * 1000) : u === 'M' ? Math.round(num * 1000000) : Math.round(num);
          break;
        }
      }
    }
    if (!salesString) {
      const fullText = el.innerText || "";
      const m = fullText.match(salesPattern);
      if (m) {
        salesString = m[0].trim();
        let num = parseFloat(m[1].replace(/,/g, ""));
        const u = (m[2] || "").toUpperCase();
        pastMonthSales = u === 'K' ? Math.round(num * 1000) : u === 'M' ? Math.round(num * 1000000) : Math.round(num);
      }
    }
    return { pastMonthSales, salesString };
  }

  results.forEach(el => {
    const asin = el.getAttribute('data-asin');
    if (!asin || asin.trim() === '') return;

    const isSponsored = Boolean(
      el.classList.contains('AdHolder') ||
      el.hasAttribute('data-ad-id') ||
      el.querySelector('.puis-label-popover-default, .s-sponsored-label-info-icon, .puis-sponsored-label-text, [data-component-type="sp-sponsored-result"]') ||
      el.querySelector('span[aria-label="Sponsored"]') ||
      Array.from(el.querySelectorAll('.puis-sponsored-label-text, .s-label-popover, .s-label-popover-hover, span.a-color-secondary, span.a-size-mini'))
        .some(s => /^\s*sponsored\b/i.test(s.innerText.trim()))
    );

    let title = "N/A";
    const titleEl = el.querySelector('h2 a span, [data-cy="title-recipe"] h2 span, [data-cy="title-recipe"] a span, h2 span, .a-size-medium.a-color-base.a-text-normal, .a-size-base-plus.a-color-base.a-text-normal');
    if (titleEl) title = titleEl.innerText.trim();
    else { const h2 = el.querySelector('h2'); if (h2) title = h2.innerText.trim(); }

    let price = "N/A";
    // Price extraction (fixed 2026-12-03 after live runs showed $ N/A):
    // .a-offscreen is visually clipped, so innerText can come back empty
    // in headless Chromium — textContent always carries the price text.
    // Some card layouts put the price in the .a-price aria-label instead.
    const priceScope = el.querySelector('[data-cy="price-recipe"]') || el;
    const priceEl = priceScope.querySelector('.a-price .a-offscreen');
    if (priceEl) price = (priceEl.textContent || "").trim();
    if (!price || price === "N/A") {
      const priceSpan = priceScope.querySelector('.a-price[aria-label]');
      const aria = priceSpan ? (priceSpan.getAttribute('aria-label') || "") : "";
      const ariaMatch = aria.match(/\$\s?[\d,]+\.\d{2}/);
      if (ariaMatch) price = ariaMatch[0].replace(/\s/g, "");
    }
    if (!price || price === "N/A") {
      const whole = priceScope.querySelector('.a-price-whole');
      const frac = priceScope.querySelector('.a-price-fraction');
      if (whole) price = `$${(whole.textContent || "").trim().replace(/[^0-9,]/g, "")}.${frac ? (frac.textContent || "").trim().replace(/[^0-9]/g, "") || '00' : '00'}`;
    }
    if (!price || price === "N/A") {
      const scopeMatch = (priceScope.textContent || "").match(/\$\s?[\d,]+\.\d{2}/);
      if (scopeMatch) price = scopeMatch[0].replace(/\s/g, "");
    }
    if (!price) price = "N/A";

    const ratingEl = el.querySelector('i[class*="a-icon-star"] span.a-icon-alt, span[aria-label*="out of 5 stars"]');
    const ratingText = ratingEl ? (ratingEl.innerText || ratingEl.getAttribute('aria-label')) : "0";
    const rating = parseFloat(ratingText.split(" ")[0]) || 0;

    let reviewCount = 0;
    const reviewEl = el.querySelector('a.a-link-normal .s-underline-text, .a-size-base.s-underline-text, [aria-label*="ratings"]');
    if (reviewEl) {
      let text = (reviewEl.getAttribute('aria-label') || reviewEl.innerText || "").toUpperCase().trim();
      if (text.includes('K')) reviewCount = Math.round(parseFloat(text.replace(/[^0-9.]/g, "")) * 1000);
      else if (text.includes('M')) reviewCount = Math.round(parseFloat(text.replace(/[^0-9.]/g, "")) * 1000000);
      else reviewCount = parseInt(text.replace(/,/g, "").replace(/[^0-9]/g, "")) || 0;
    }

    const salesInfo = extractSales(el);
    products.push({
      asin, title, price, rating, reviewCount,
      sales: salesInfo.pastMonthSales,
      salesString: salesInfo.salesString || (salesInfo.pastMonthSales > 0 ? salesInfo.pastMonthSales.toLocaleString() + '+ bought in past month' : "N/A"),
      isSponsored,
      link: `https://www.amazon.com/dp/${asin}`
    });
  });
  return products.slice(0, 100);
}
"""

# ---------------------------------------------------------------------------
# background.js checkRelevance() port
# ---------------------------------------------------------------------------
_ACCESSORY_PATTERNS = [
    (r"\b(shoe\s*laces?|boot\s*laces?|replacement\s*laces?|elastic\s*laces?|no[- ]tie\s*laces?|shoelaces?)\b", "lace", None),
    (r"\b(shoe\s*insoles?|shoe\s*inserts?|orthotic\s*insoles?|orthotic\s*inserts?|arch\s*support\s*inserts?|footbeds?)\b", "insole", None),
    (r"\binsoles?\b", "insole", lambda t: (not re.search(r"\b(with|removable|cushioned|memory[- ]foam)\s+\w*\s*insole", t, re.I)) or bool(re.search(r"\b(for\s+shoes|in\s+shoes|replacement|pairs?\s+of)\b", t, re.I))),
    (r"\binserts?\b", "insert", lambda t: bool(re.search(r"\b(shoe\s*inserts?|arch\s*support|heel\s*inserts?|orthotic)\b", t, re.I))),
    (r"\b(socks?|athletic\s*socks?|compression\s*socks?|ankle\s*socks?)\b", "sock", None),
    (r"\b(shoe\s*horn|crease\s*protector(s)?|crease\s*guard(s)?|shoe\s*trees?|shoe\s*stretcher|heel\s*cups?|heel\s*pads?)\b", "shoe accessories", None),
    (r"\b(shoe\s*cleaner|shoe\s*polish|cleaning\s*kit|brush\s*kit|deodorizer)\b", "cleaner", None),
    (r"\b(shoe\s*rack|shoe\s*bag|shoe\s*box|shoe\s*organizer|shoe\s*storage|shoe\s*dryer)\b", "shoe storage", None),
    (r"\b(screen\s*protector(s)?|tempered\s*glass|camera\s*lens\s*protector(s)?)\b", "screen protector", None),
    (r"\b(charging\s*cable|charger|power\s*adapter|usb[- ]c\s*cable|lightning\s*cable)\b", "charger", None),
    (r"\b(carrying\s*strap|carrying\s*case|protective\s*sleeve)\b", "strap", None),
    (r"\b(replacement\s*part(s)?|replacement\s*only|cover\s*only|case\s*only|bag\s*only|strap\s*only)\b", "general accessory", None),
]

_MALE_TOKENS = ["men", "mens", "men's", "man", "male", "boy", "boys", "gentlemen"]
_FEMALE_TOKENS = ["women", "womens", "women's", "woman", "female", "lady", "ladies", "girl", "girls"]
_STOP_WORDS = {"for", "the", "in", "and", "with", "of", "to", "a", "an", "by", "on",
              "at", "from", "best", "top", "new", "all", "pair"}
_GENDER_WORDS = {"men", "mens", "man", "male", "women", "womens", "woman", "female",
                 "boy", "boys", "girl", "girls", "gentlemen"}
_ACCESSORY_WORDS = ["insole", "insoles", "insert", "inserts", "lace", "laces",
                    "shoelace", "shoelaces", "horn", "cleaner", "polish", "sock",
                    "socks", "tree", "rack", "bag", "box", "crease", "shield"]


# ---------------------------------------------------------------------------
# Kitchen Relevance Engine (standalone addition, Dec 2026)
# Title-based only: it reads the product title, never the detail page.
# Every rule only fires when the KEYWORD actually specifies the attribute
# (material / type / size) — a product is never rejected for an attribute
# the keyword does not mention. Rules are deliberately narrow so good
# matches survive (see the comments on each rule).
# ---------------------------------------------------------------------------

# Material groups: (canonical name, patterns that detect it in a title/keyword)
_MATERIALS = [
    ("stainless steel", [r"\bstainless(?:\s+steel)?\b"]),
    ("cast iron", [r"\bcast\s+iron\b"]),
    ("ceramic", [r"\bceramic\b"]),
    ("silicone", [r"\bsilicone\b"]),
    ("glass", [r"\bglass\b"]),
    ("copper", [r"\bcopper\b"]),
    ("aluminum", [r"\balumini?um\b"]),
    ("nonstick", [r"\bnon[- ]?stick\b"]),
    ("wood", [r"\bwood(?:en)?\b"]),
    ("bamboo", [r"\bbamboo\b"]),
    ("marble", [r"\bmarble\b"]),
    ("plastic", [r"\bplastic\b"]),
]

# Words that mark a keyword as kitchen-related. The kitchen rules only run
# for such keywords, so shoe / electronics / other keywords keep the exact
# old behaviour. (Material words above also count as kitchen-related.)
_KITCHEN_WORDS = {
    "kitchen", "skillet", "saucepan", "stockpot", "wok", "griddle", "kettle",
    "teapot", "knife", "knives", "pitcher", "mug", "bowl", "plate", "dish",
    "tray", "spatula", "ladle", "tongs", "peeler", "grater", "colander",
    "strainer", "baking", "cookie", "muffin", "loaf", "cake", "container",
    "bottle", "thermos", "flask", "bento", "canister", "jar", "spice",
    "apron", "mitt", "trivet", "coaster", "placemat", "napkin", "cookware",
    "bakeware", "chef", "culinary", "dining", "tableware", "flatware",
    "silverware", "utensil", "gadget", "thermometer", "slicer", "chopper",
    "dicer", "mandoline", "juicer", "mortar", "pestle", "whisk", "sieve",
    "funnel", "opener", "corkscrew", "corer", "zester", "pastry", "dough",
    "bread", "pizza", "pasta", "cooker", "fryer", "oven", "toaster", "grill",
    "blender", "mixer", "espresso", "coffee", "tea", "wine", "cocktail",
    "freezer", "fridge", "pantry", "cabinet", "sink", "faucet", "trash",
    "compost", "soup", "salad", "serving", "platter", "gravy", "butter",
    "salt", "pepper", "vinegar", "honey", "sugar", "food", "dinner",
    "breakfast", "snack", "pan", "pot", "cup", "glass", "board", "storage",
    "organizer", "holder", "rack", "maker", "machine", "cutting", "chopping",
    "frying", "roasting", "steamer", "brewer", "grinder", "press", "scale",
    "timer", "scoop", "carafe", "decanter", "tumbler", "goblet", "cutlery",
    "crockery", "meal", "prep", "waffle", "crepe", "tortilla", "omelet",
    "egg", "pancake", "tagine", "kamado", "churro", "slushie", "pizzelle",
    "creamer", "broiler", "turntable", "dispenser", "shaker", "fondue",
    "raclette", "wok", "steamer", "poacher", "mold", "mould",
}

# Product-type words, used to find where the main product is named in a
# title (for the material position rule below).
_KITCHEN_TYPE_WORDS = [
    "skillet", "frying pan", "fry pan", "saucepan", "sauce pan", "stockpot",
    "stock pot", "dutch oven", "wok", "griddle", "kettle", "teapot", "knife",
    "cutting board", "chopping board", "pitcher", "mug", "cup", "bowl",
    "plate", "dish", "tray", "pot", "pan", "board", "thermos", "bottle",
    "blender", "mixer", "cooker", "fryer", "oven", "toaster", "grill",
    "container", "jar", "canister", "spatula", "ladle", "colander",
    "strainer", "grater", "peeler", "slicer", "chopper", "whisk", "scale",
    "timer", "thermometer", "juicer", "mortar", "pestle", "funnel", "sieve",
    "grinder", "press",
]

# Type conflicts: (keyword patterns, conflicting title patterns, label).
# A conflict only rejects when the keyword's own type is NOT in the title,
# so "Skillet and Saucepan Set" still passes for a "skillet" keyword.
# The knife rule is special: its guard is the phrase "knife set" (a
# "Chef Knife Sharpener" must still be rejected even though it contains
# the words "chef knife").
_KITCHEN_TYPE_RULES = [
    ([r"\bskillet\b", r"\bfrying\s+pan\b"], [r"\bsauce\s*pan\b"],
     "saucepan, not a skillet/frying pan", None),
    ([r"\bsauce\s*pan\b"], [r"\bskillet\b", r"\bfrying\s+pan\b"],
     "skillet/frying pan, not a saucepan", None),
    ([r"\bknife\s+set\b", r"\bchef\s+knife\b", r"\bknife\b"],
     [r"\bsharpener\b", r"\bhoning\s+steel\b", r"\bknife\s+block\b"],
     "sharpener / honing steel / knife block, not a knife set",
     r"\bknife\s+set\b"),
    ([r"\bpitcher\b"], [r"\bmug\b", r"\bcup\b"],
     "mug/cup, not a pitcher", None),
    ([r"\bmug\b"], [r"\bpitcher\b"], "pitcher, not a mug", None),
    ([r"\bcutting\s+board\b", r"\bchopping\s+board\b"], [r"\bknife\b"],
     "knife, not a cutting board", None),
    ([r"\bbowl\b"], [r"\bplate\b"], "plate, not a bowl", None),
    ([r"\bplate\b"], [r"\bbowl\b"], "bowl, not a plate", None),
]

# Kitchen accessory / part patterns: (pattern, label, keyword guard word).
# A pattern is skipped when its guard word is in the keyword itself
# (e.g. "filter" is fine when the keyword is "coffee filter").
# Deliberately NOT in this list: "holder" and "organizer" — those are
# legitimate standalone products in this pipeline. Bare "seal" is also
# excluded: "airtight seal" describes a feature, not a part — only
# seal-as-a-part ("replacement seal", "seal ring") is rejected.
_KITCHEN_ACCESSORY_PATTERNS = [
    (r"\breplacement\b", "replacement part", "replacement"),
    (r"\bspare\b", "spare part", "spare"),
    (r"\bparts?\s+(?:only|for)\b", "parts", "part"),
    (r"\blid\s+(?:for|only)\b", "lid (for/only)", "lid"),
    (r"\bhandle\s+(?:for|only)\b", "handle (for/only)", "handle"),
    (r"\bknob\b", "knob", "knob"),
    (r"\bgasket\b", "gasket", "gasket"),
    (r"\b(?:replacement\s+seal|seal\s+ring|sealing\s+ring|o[-\s]?ring)\b",
     "seal/gasket part", "seal"),
    (r"\bfilter\b", "filter", "filter"),
    (r"\bbrush(?:es)?\b", "brush", "brush"),
    (r"\bscrubber\b", "scrubber", "scrubber"),
    (r"\bcleaning\s+kit\b", "cleaning kit", "cleaning"),
]

# Capacity / size units: (canonical unit, value pattern). Compared only
# when BOTH keyword and title state a value for the SAME unit.
_SIZE_UNITS = [
    ("quart", r"(\d+(?:\.\d+)?)\s*(?:-|\s)?(?:quart|quarts|qt)\b"),
    ("oz", r"(\d+(?:\.\d+)?)\s*(?:-|\s)?(?:fl\s*oz|oz|ounces?)\b"),
    ("inch", r"(\d+(?:\.\d+)?)\s*(?:-|\s)?(?:inch|inches|in)\b"),
    ("cup", r"(\d+(?:\.\d+)?)\s*(?:-|\s)?(?:cups?)\b"),
    ("liter", r"(\d+(?:\.\d+)?)\s*(?:-|\s)?(?:liters?|litres?|l)\b"),
    ("gallon", r"(\d+(?:\.\d+)?)\s*(?:-|\s)?(?:gallons?|gal)\b"),
    ("piece", r"(\d+)\s*(?:-|\s)?(?:pieces?|pcs?)\b"),
    ("pack", r"(\d+)\s*(?:-|\s)?pack\b"),
    ("set", r"\bset\s+of\s+(\d+)\b"),
]

# Synonym groups for the strict token check: (keyword tokens, title phrases
# that satisfy them). Lets "skillet" accept a "frying pan" title and
# vice versa, instead of rejecting a good match for a missing token.
_TYPE_SYNONYMS = [
    (["skillet"], ["frying pan", "fry pan"]),
    (["frying", "pan"], ["skillet"]),
    (["saucepan"], ["sauce pan"]),
    (["sauce", "pan"], ["saucepan"]),
]


# ---------------------------------------------------------------------------
# Kitchen relevance scoring (Dec 2026 fix, driven by real collection
# failures: egg cookers collected for "Egg Bite Maker", a popcorn maker
# for "Cake Pop Maker", a spice blend for "Tagine").
#
# The old strict check matched keyword tokens by loose stem PREFIX, so
# "pop" matched "popcorn" and any title mentioning the category word
# passed. The scoring below instead requires:
#   * every DISTINCTIVE keyword token (all but the head noun) present as
#     a whole stemmed word — "bite" must appear for "Egg Bite Maker";
#   * a category signal for the head noun ("maker" -> maker/machine/
#     press/cooker...; "bowl" -> bowl only, so sugar dispensers fail);
#   * no consumable borrowing the keyword (seasoning/sauce/fire
#     starters are never the product);
#   * no accessory-only title (bags/tips/stand without a real maker
#     signal).
# Score: 3 = exact keyword phrase, 2 = strong, 1 = weak, 0 = mismatch.
# Kitchen keywords accept score >= 2 only.
# ---------------------------------------------------------------------------
_KITCHEN_HEAD_SIGNALS = {
    "maker": {"maker", "machine", "press", "cooker", "gun", "kit"},
    "bowl": {"bowl"},
    "pan": {"pan", "skillet"},
    "grill": {"grill", "griddle"},
    "mill": {"mill", "grinder"},
    "pitcher": {"pitcher", "jug"},
    "turntable": {"turntable", "stand"},
    "fryer": {"fryer"},
    "tagine": {"pot", "cooker", "cookware", "dutch", "cast", "enameled", "clay"},
    "set": {"set", "kit", "pack"},
    "skillet": {"skillet", "pan"},
    "saucepan": {"saucepan", "pan"},
}
# Material words are judged by the material rule in _kitchen_check (a
# title naming no material passes), so they are never distinctive-token
# requirements: "cast iron skillet" must still accept "Lodge Skillet".
_MATERIAL_TOKENS = {"stainless", "steel", "cast", "iron", "ceramic",
                    "silicone", "glass", "copper", "aluminum", "aluminium",
                    "nonstick", "wood", "wooden", "bamboo", "marble",
                    "plastic"}
_KITCHEN_CONSUMABLES = {"seasoning", "sauce", "spice", "blend", "cubes",
                        "starters", "paraffin", "wax", "powder", "rub",
                        "marinade", "mix"}
_KITCHEN_ACCESSORY_CAP = {"bags", "tips", "stand", "holder", "replacement",
                          "refill", "liners", "sheets", "covers", "case",
                          "rack", "organizer"}
# Distinctive-token synonyms: keyword token -> title tokens that satisfy it.
_KITCHEN_DISTINCTIVE_SYNONYMS = {
    "creamer": {"creamer", "frothing"},
    "frying": {"frying", "skillet"},
}


def _stem_token(word):
    w = word.lower()
    if len(w) > 3 and w.endswith("s"):
        w = w[:-1]
    if len(w) > 4 and w.endswith("e"):
        w = w[:-1]
    return w


def _stemmed_tokens(text):
    words = re.findall(r"[a-z0-9]+", (text or "").lower())
    return [_stem_token(w) for w in words if w not in _STOP_WORDS and len(w) > 2]


def kitchen_relevance_score(keyword, title):
    """Score a kitchen title against a keyword. Returns (score, reason).

    score >= 2 is a real match. Reasons name the exact failure so the
    UI / Verify badges can show why a product was filtered out.
    """
    kw_pairs = [(w, _stem_token(w)) for w in re.findall(r"[a-z0-9]+", (keyword or "").lower())
                if w not in _STOP_WORDS and len(w) > 2]
    kw_tokens = [s for _, s in kw_pairs]
    kw_raw = {s: w for w, s in kw_pairs}
    t_tokens = set(_stemmed_tokens(title))
    t_text = " ".join(_stemmed_tokens(title))
    if not kw_tokens:
        return 0, "Empty keyword"
    head = kw_tokens[-1]
    if len(kw_tokens) > 1:
        distinctive = [t for t in kw_tokens[:-1]
                       if t not in {_stem_token(m) for m in _MATERIAL_TOKENS}]
    else:
        distinctive = kw_tokens
    signals = {_stem_token(s) for s in _KITCHEN_HEAD_SIGNALS.get(head, {head})}
    strong_signals = signals - {"kit"}
    # Consumables borrowing the keyword are never the product itself.
    consumable_hit = t_tokens & {_stem_token(c) for c in _KITCHEN_CONSUMABLES}
    if consumable_hit and not (set(kw_tokens) & consumable_hit):
        hit = sorted(consumable_hit)[0]
        raw_hit = next((w for w in re.findall(r"[a-z0-9]+", (title or "").lower())
                        if _stem_token(w) == hit), hit)
        return 1, f"Consumable, not the product: {raw_hit}"
    has_signal = bool(t_tokens & signals)
    has_strong_signal = bool(t_tokens & strong_signals)
    has_accessory = bool(t_tokens & {_stem_token(a) for a in _KITCHEN_ACCESSORY_CAP})

    def distinctive_ok(token):
        if token in t_tokens:
            return True
        synonyms = _KITCHEN_DISTINCTIVE_SYNONYMS.get(token, set())
        return bool(t_tokens & {_stem_token(s) for s in synonyms})

    # Single-token keywords ("Tagine") must name the product early in
    # the title — a pan set whose 200-character title tail mentions
    # "tagine" once is not a tagine.
    if len(kw_tokens) == 1:
        ordered = _stemmed_tokens(title)
        if kw_tokens[0] in ordered and ordered.index(kw_tokens[0]) > 9:
            return 1, "Keyword buried in title tail, not the main product"
    phrase = " ".join(kw_tokens)
    if phrase in t_text and not (has_accessory and not has_strong_signal):
        if len(kw_tokens) == 1 and not has_signal:
            return 1, "Keyword mentioned but no category signal"
        return 3, ""
    missing = [t for t in distinctive if not distinctive_ok(t)]
    if len(kw_tokens) == 1 and has_signal:
        missing = []  # single-token keyword: the category signal satisfies it
    if not missing and has_signal:
        if has_accessory and not has_strong_signal:
            return 1, "Accessory for the keyword, not the product itself"
        return 2, ""
    if missing:
        return 1, f'Keyword token missing: "{kw_raw.get(missing[0], missing[0])}"'
    return 1, f"Missing product type: {kw_raw.get(head, head)}"


def title_signature(title):
    """First five stemmed title tokens — duplicate listings of the same
    product (colour/size variants under different ASINs) share one."""
    return " ".join(_stemmed_tokens(title)[:5])


def _find_materials(text):
    """Set of canonical material names found in text (lowercase)."""
    found = set()
    for name, patterns in _MATERIALS:
        if any(re.search(p, text, re.I) for p in patterns):
            found.add(name)
    return found


def _is_kitchen_keyword(lower_kw):
    if _find_materials(lower_kw):
        return True
    words = set(re.sub(r"[^a-z0-9\s]", " ", lower_kw).split())
    return bool(words & _KITCHEN_WORDS)


def _first_type_pos(lower_title):
    """Character offset of the first kitchen product-type word in the
    title, or None when the title names no known type."""
    best = None
    for word in _KITCHEN_TYPE_WORDS:
        m = re.search(r"\b" + re.escape(word) + r"\b", lower_title, re.I)
        if m and (best is None or m.start() < best):
            best = m.start()
    return best


def _find_size(lower_text):
    """{unit: value} for the first occurrence of each size unit."""
    sizes = {}
    for unit, pattern in _SIZE_UNITS:
        m = re.search(pattern, lower_text, re.I)
        if m:
            try:
                sizes[unit] = float(m.group(1))
            except ValueError:
                pass
    return sizes


def _kitchen_check(keyword, lower_title):
    """Kitchen-only checks. keyword is the raw keyword, lower_title the
    lowercased product title. Returns (valid, reason)."""
    lower_kw = keyword.lower().strip()

    # 1. Material match — only when the keyword names a material.
    # A conflicting material counts only if it appears BEFORE the product
    # type word in the title ("Stainless Steel Frying Pan" = the pan is
    # steel; "Cast Iron Skillet with Silicone Handle" = the skillet is
    # cast iron, silicone is just the handle). If the title names no
    # material at all, or no type word, the check is skipped / any
    # conflicting material counts.
    kw_materials = _find_materials(lower_kw)
    if kw_materials:
        title_materials = _find_materials(lower_title)
        conflicts = title_materials - kw_materials
        if conflicts:
            type_pos = _first_type_pos(lower_title)
            for name, patterns in _MATERIALS:
                if name not in conflicts:
                    continue
                for pattern in patterns:
                    m = re.search(pattern, lower_title, re.I)
                    if m and (type_pos is None or m.start() < type_pos):
                        return False, (f"Material mismatch: keyword wants "
                                       f"{sorted(kw_materials)[0]}, title is "
                                       f"{name}")

    # 2. Product-type conflicts (wrong type of product, not just wrong word).
    # Capacity words ("8 cup") are stripped first so "cup" as a size does
    # not look like a mug/cup product.
    title_no_size = re.sub(r"\b\d+(?:\.\d+)?\s*(?:cup|cups|oz|quart|quarts|qt)\b",
                           " ", lower_title, flags=re.I)
    for kw_patterns, bad_patterns, label, guard in _KITCHEN_TYPE_RULES:
        if not any(re.search(p, lower_kw, re.I) for p in kw_patterns):
            continue
        guard_re = guard or "|".join(f"(?:{p})" for p in kw_patterns)
        if re.search(guard_re, title_no_size, re.I):
            continue  # keyword's own type is in the title (a set/combo)
        if any(re.search(p, title_no_size, re.I) for p in bad_patterns):
            return False, f"Wrong product type: {label}"

    # 3. Kitchen accessory / part exclusion (same flag as Exclude Accessories).
    # Only when the keyword is a main product — the guard word check below
    # lets keywords that ARE the accessory through ("coffee filter").
    for pattern, name, guard_word in _KITCHEN_ACCESSORY_PATTERNS:
        if guard_word in lower_kw:
            continue
        if re.search(pattern, lower_title, re.I):
            return False, f"Kitchen accessory/part detected: {name}"

    # 4. Capacity / size — same unit on both sides, different values.
    kw_sizes = _find_size(lower_kw)
    if kw_sizes:
        title_sizes = _find_size(lower_title)
        for unit, kw_val in kw_sizes.items():
            if unit in title_sizes and abs(title_sizes[unit] - kw_val) > 0.001:
                return False, (f"Size mismatch: keyword wants {kw_val:g} "
                               f"{unit}, title is {title_sizes[unit]:g} {unit}")

    return True, ""


def _word_in(text, token):
    return re.search(r"\b" + re.escape(token) + r"\b", text, re.I) is not None


def check_relevance(keyword, title, strict_relevance=True, strict_gender=True,
                    exclude_accessories=True, negative_keywords=None,
                    kitchen_relevance=True):
    """Mirror of background.js checkRelevance(), plus the standalone
    Kitchen Relevance Engine. Returns (valid, reason)."""
    if not title or title == "N/A":
        return False, "No title available"
    lower_title = title.lower()
    lower_kw = keyword.lower().strip()
    negative_keywords = negative_keywords or []

    # 1. Custom negative keywords
    for neg in negative_keywords:
        t = neg.strip().lower()
        if t and t in lower_title and t not in lower_kw:
            return False, f'Matches negative keyword: "{t}"'

    # 2. Accessory / part auto-filter
    if exclude_accessories:
        for pattern, name, condition in _ACCESSORY_PATTERNS:
            if name not in lower_kw and re.search(pattern, lower_title, re.I):
                if condition is None or condition(lower_title):
                    return False, f"Accessory/Part detected: {name}"

    # 2b. Kitchen Relevance Engine — only for kitchen keywords, and only
    # when the toggle is on. Non-kitchen keywords skip it entirely, so
    # the old shoe/generic behaviour is untouched for them.
    if kitchen_relevance and _is_kitchen_keyword(lower_kw):
        valid, reason = _kitchen_check(keyword, lower_title)
        if not valid:
            return False, reason
        score, reason = kitchen_relevance_score(keyword, title)
        if score < 2:
            return False, reason

    # 3. Strict gender match
    if strict_gender:
        kw_male = any(_word_in(lower_kw, t) for t in _MALE_TOKENS)
        kw_female = any(_word_in(lower_kw, t) for t in _FEMALE_TOKENS)
        title_female = any(_word_in(lower_title, t) for t in _FEMALE_TOKENS)
        title_male = any(_word_in(lower_title, t) for t in _MALE_TOKENS)
        female_primary = bool(re.search(
            r"\bwomen(?:'s|s)?\s+(?:walking|running|tennis|hiking|casual|athletic)?\s*(?:shoes?|sneakers?|boots?|loafers?)\b",
            lower_title, re.I))
        male_primary = bool(re.search(
            r"\bmen(?:'s|s)?\s+(?:walking|running|tennis|hiking|casual|athletic)?\s*(?:shoes?|sneakers?|boots?|loafers?)\b",
            lower_title, re.I))
        if kw_male and not kw_female:
            if female_primary and not male_primary:
                return False, "Gender mismatch: Targeted at Women"
            if title_female and not title_male:
                return False, "Gender mismatch: Female only product"
        elif kw_female and not kw_male:
            if male_primary and not female_primary:
                return False, "Gender mismatch: Targeted at Men"
            if title_male and not title_female:
                return False, "Gender mismatch: Male only product"

    # 4. Strict keyword relevance. Kitchen keywords are judged by
    # kitchen_relevance_score above (distinctive tokens + category
    # signal); the generic token loop below would only re-add the
    # loose stem-prefix matching that let "popcorn" pass for "pop".
    if strict_relevance and not (kitchen_relevance and _is_kitchen_keyword(lower_kw)):
        has_accessory_in_kw = any(w in lower_kw for w in _ACCESSORY_WORDS)
        raw_tokens = [t for t in re.sub(r"[^a-z0-9\s]", " ", lower_kw).split()
                      if len(t) > 1 and t not in _STOP_WORDS and t not in _GENDER_WORDS]
        # Kitchen synonyms: a keyword token is satisfied when the title
        # names the equivalent product type ("skillet" <-> "frying pan",
        # "saucepan" <-> "sauce pan"), so a good match is not rejected
        # for a missing token.
        satisfied = set()
        if kitchen_relevance and _is_kitchen_keyword(lower_kw):
            for group_tokens, synonyms in _TYPE_SYNONYMS:
                if all(t in raw_tokens for t in group_tokens) and any(
                        s in lower_title for s in synonyms):
                    satisfied.update(group_tokens)
        for token in raw_tokens:
            if token in satisfied:
                continue
            if token.endswith("ing"):
                stem = token[:-3]
            elif token.endswith("ers"):
                stem = token[:-3]
            elif token.endswith("es"):
                stem = token[:-2]
            elif token.endswith("s"):
                stem = token[:-1]
            else:
                stem = token

            if token in ("shoes", "shoe"):
                if has_accessory_in_kw:
                    continue
                if not re.search(r"\b(shoe|shoes|sneaker|sneakers|footwear|loafer|loafers|boot|boots|clog|clogs)\b", lower_title, re.I):
                    return False, "Missing product type: shoe/sneaker"
                continue
            if token == "walking":
                if not re.search(r"\bwalk(ing|er|ers|s)?\b", lower_title, re.I):
                    return False, "Missing required activity: walking"
                continue
            if token == "running":
                if not re.search(r"\brun(ning|ner|ners|s)?\b", lower_title, re.I):
                    return False, "Missing required activity: running"
                continue
            if token == "hiking":
                if not re.search(r"\bhik(ing|e|er|ers|es)?\b", lower_title, re.I):
                    return False, "Missing required activity: hiking"
                continue
            if token == "trekking":
                if not re.search(r"\btrek(king|s)?\b", lower_title, re.I):
                    return False, "Missing required activity: trekking"
                continue
            if not re.search(r"\b" + re.escape(stem) +
                             r"(?:s|es|ing|ed|er|ers|ly)?\b", lower_title, re.I):
                return False, f'Keyword token missing: "{token}"'

    return True, ""


def _price_value(price):
    try:
        return float(re.sub(r"[^0-9.]", "", price or "")) or 0.0
    except ValueError:
        return 0.0


# ---------------------------------------------------------------------------
# background.js buildCsvFromResults() port
# ---------------------------------------------------------------------------
CSV_HEADERS = ["Keyword + ASINs", "Individual ASIN", "Product Title", "Product Link",
               "Rating", "Customer Review Count", "Last Month Order/Sales", "Price",
               "dp Verify"]


def build_csv(results):
    """results: [{keyword, items:[{asin,title,link,rating,reviewCount,sales,salesString,price}]}]
    Returns str with UTF-8 BOM, or None when empty. Mirrors the extension exactly."""
    if not results:
        return None
    rows, combos = [], []
    for group in results:
        items = group.get("items") or []
        if not items:
            continue
        asins = ", ".join(d["asin"] for d in items)
        combos.append(f'"{group["keyword"]}, {asins}"')
        for p in items:
            sales_str = p.get("salesString") or (
                f"{p['sales']:,}+ bought in past month" if p.get("sales", 0) > 0 else "N/A")
            verify = p.get("verify") or {}
            verify_str = verify.get("status", "")
            if verify.get("price"):
                verify_str = f"{verify_str} {verify['price']}".strip()
            rows.append([f'"{group["keyword"]}"', p["asin"],
                         '"' + (p.get("title") or "").replace('"', '""') + '"',
                         p["link"], str(p.get("rating", 0)), str(p.get("reviewCount", 0)),
                         f'"{sales_str}"', f'"{p.get("price", "")}"',
                         f'"{verify_str}"'])
    if not rows:
        return None
    out = io.StringIO()
    out.write("\ufeff" + ",".join(CSV_HEADERS) + "\n")
    out.write("\n".join(",".join(r) for r in rows))
    out.write("\n,,,,,,,,\n")
    out.write("\n".join(c + ",,,,,,,," for c in combos))
    return out.getvalue()


def copy_text(results):
    lines = []
    for group in results:
        asins = ", ".join(d["asin"] for d in group.get("items") or [])
        lines.append(f"{group['keyword']}, {asins}" if asins else group["keyword"])
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Scraper runner (background.js startScraping() port)
# ---------------------------------------------------------------------------
def is_blocked_page(page_text):
    low = (page_text or "").lower()
    return any(m in low for m in BLOCK_MARKERS)


def is_checkpoint_url(url):
    """True when a URL is an Amazon checkpoint / captcha interstitial.

    Language-independent companion to is_blocked_page(): the checkpoint
    page text is localized, but the URL path is not. Used so a
    human-verification page is reported as `blocked` (with the URL)
    instead of being misread as a dead ASIN (`not_found`).
    """
    low = (url or "").lower()
    return any(m in low for m in CHECKPOINT_URL_MARKERS)


def is_blocked_or_checkpoint(page_text, url=""):
    """Blocked when the page text carries a block marker OR the URL is
    a checkpoint/captcha interstitial. Single call site for every
    runner so the two signals can never drift apart."""
    return is_blocked_page(page_text) or is_checkpoint_url(url)


# Strong markers: a real interstitial, not footer/conditions text.
# Weak markers (e.g. "automated access" in the Conditions-of-Use
# footer of a normal dp page, 2026-12-16 false positive: title +
# In Stock extracted yet verdict was blocked) must not override a
# successfully extracted product page.
STRONG_BLOCK_MARKERS = [
    "access restricted",
    "unauthorized ai agent",
    "enter the characters you see",
    "click the button below to continue shopping",
    "sorry, we just need to make sure you're not a robot",
    "to continue, please enter the characters",
    "check the box to continue",
    "verify you are human",
    "type the characters you see",
    "enter the characters below",
    "robot check",
]

def dp_page_blocked(page_text, url="", title="", buyable=False):
    """Block verdict for a dp page (2026-12-16 false-positive fix).

    Checkpoint URL always blocked. Text markers only count when no
    product title was extracted, or a strong interstitial marker is
    present with no buyable signals. A normal dp page whose footer
    mentions automated access, with title/stock extracted, is fine.
    """
    if is_checkpoint_url(url):
        return True
    low = (page_text or "").lower()
    if not (title or "").strip():
        return is_blocked_page(page_text)
    if buyable:
        return False
    return any(m in low for m in STRONG_BLOCK_MARKERS)


# ---------------------------------------------------------------------------
# ASIN verification (dp check) + duplicate-ASIN alert
#
# Added 2026-12-01: the user's delivery standard since 15 Nov 2026 is that
# every ASIN is dp-checked one by one before use. The search scrape alone
# cannot prove a dp page still shows the same product, in stock. Verify
# opens each collected ASIN's dp page (on the user's own machine, where
# Amazon is reachable), reads the live product title and availability, and
# flags each ASIN: ok / mismatch / unavailable / not_found / blocked.
# Same hard rules as the scrape: no login, no captcha bypass — a block
# page stops the verification run and is reported, never worked around.
# ---------------------------------------------------------------------------
DP_JS = r"""
() => {
  const titleEl = document.querySelector('#productTitle');
  const availEl = document.querySelector('#availability span, #availability');
  // Price candidates, most-trusted first (fixed 2026-12-03: a bare
  // '.a-price .a-offscreen' query grabbed variant / per-unit prices —
  // e.g. $34.99 shown for a $276.21 machine). Each candidate is tagged:
  // main = the buy price, list = strikethrough list price,
  // unit = per-count/per-ounce price. Python picks the first valid main.
  const candidates = [];
  const seen = new Set();
  const push = (el, kind) => {
    if (!el) return;
    const text = (el.textContent || '').trim();
    if (!text || seen.has(text + '|' + kind)) return;
    seen.add(text + '|' + kind);
    candidates.push({text, kind});
  };
  const classify = (el) => {
    if (el.closest('.a-text-price')) return 'list';
    const holder = el.closest('.a-price') || el.parentElement;
    const ctx = holder ? (holder.textContent || '') : '';
    if (/\/\s*(count|ounce|oz|fl oz|lb|each|pack)/i.test(ctx)) return 'unit';
    return 'main';
  };
  const scopes = ['#corePriceDisplay_desktop_feature_div',
                  '#corePrice_feature_div', '#apex_desktop',
                  '#buybox', '#desktop_buybox'];
  for (const scopeSel of scopes) {
    const scope = document.querySelector(scopeSel);
    if (!scope) continue;
    push(scope.querySelector('.priceToPay .a-offscreen, .apexPriceToPay .a-offscreen'), 'main');
    scope.querySelectorAll('.a-price .a-offscreen').forEach(el => push(el, classify(el)));
  }
  push(document.querySelector('#price_inside_buybox'), 'main');
  return {
    title: titleEl ? (titleEl.innerText || '').trim() : '',
    price_candidates: candidates,
    availability: availEl ? (availEl.innerText || '').trim() : '',
  };
}
"""

_UNAVAILABLE_MARKERS = (
    "currently unavailable",
    "no featured offers available",
    "we don't know when or if this item will be back in stock",
    "this item is not available",
)


def find_duplicate_asins(results):
    """ASINs collected more than once in a run: {asin: [keywords]}.

    The same ASIN under two keywords is allowed in the user's batch
    rules, but inside one video's Top 5 it is a defect (the Juicer
    slot-6 duplicate), so the UI warns instead of silently keeping it.
    """
    seen = {}
    for group in results or []:
        keyword = group.get("keyword") or ""
        for item in group.get("items") or []:
            asin = (item.get("asin") or "").strip().upper()
            if asin:
                seen.setdefault(asin, []).append(keyword)
    return {asin: sorted(set(kws)) for asin, kws in seen.items()
            if len(kws) > 1}


_PRICE_RE = re.compile(r"^\$[\d,]+\.\d{2}$")


def pick_dp_price(candidates):
    """Choose the buy price from DP_JS candidates [{text, kind}].

    First valid "main" price wins; list (strikethrough) and unit
    (per-count) prices are never chosen. Returns "" when no main
    price is present — a missing price beats a wrong one (the old
    whole-page regex fallback grabbed the first $ amount anywhere
    on the page, e.g. a variant or accessory price).
    """
    for want in ("main", "other"):
        for cand in candidates or []:
            if isinstance(cand, str):
                cand = {"text": cand, "kind": "main"}
            kind = (cand.get("kind") or "main").strip().lower()
            if want == "main" and kind != "main":
                continue
            if want == "other" and kind in ("list", "unit"):
                continue
            text = (cand.get("text") or "").strip().replace(" ", "")
            if _PRICE_RE.match(text):
                return text
    return ""


def verdict_from_dp(keyword, dp_title, body_text, config=None,
                    dp_price="", dp_availability="",
                    dp_price_candidates=None, page_url=""):
    """Judge one dp page. Returns {status, reason, title, price}.

    status: ok | mismatch | unavailable | not_found | blocked.
    Pure function (no network) so it is unit-testable with fixtures.

    page_url (2026-12-14): when the page is a checkpoint/captcha
    interstitial the verdict is `blocked`, never `not_found`. The
    checkpoint page has no #productTitle, so without this check a
    human-verification page was reported as a dead ASIN.
    """
    config = config or {}
    body = body_text or ""
    title = (dp_title or "").strip()
    _buyable = bool(
        pick_dp_price(dp_price_candidates)
        or re.search(r"in stock|add to cart|buy now",
                     (body + " " + (dp_availability or "")).lower()))
    if dp_page_blocked(body, page_url, title=title, buyable=_buyable):
        return {"status": "blocked",
                "reason": ("Amazon showed a human-verification "
                           "(checkpoint) page on the dp check"
                           if is_checkpoint_url(page_url)
                           else "Amazon showed a block page on the dp check"),
                "title": title, "price": dp_price or ""}
    if not title:
        return {"status": "not_found",
                "reason": "No product title on the dp page — ASIN may be dead",
                "title": "", "price": dp_price or ""}
    if config.get("relevanceProfile") == "home-organization":
        # Same scorer that ranked the candidate: the generic
        # all-token check rejected synonyms/qualifiers the home
        # profile accepts, failing every Neat Habitat dp check.
        import auto_collect as _ac
        score, reason = _ac.home_org_relevance_score(keyword, title)
        valid = score >= 2
    else:
        valid, reason = check_relevance(
            keyword, title,
            strict_relevance=config.get("strictRelevance", True),
            strict_gender=config.get("strictGender", True),
            exclude_accessories=config.get("excludeAccessories", True),
            negative_keywords=config.get("negativeKeywords", []),
            kitchen_relevance=config.get("kitchenRelevance", True))
    if not valid:
        return {"status": "mismatch", "reason": reason,
                "title": title, "price": dp_price or ""}
    low = (body + " " + (dp_availability or "")).lower()
    if any(m in low for m in _UNAVAILABLE_MARKERS):
        return {"status": "unavailable",
                "reason": "dp page shows no buyable offer (unavailable)",
                "title": title, "price": dp_price or ""}
    if dp_price_candidates is not None:
        price = pick_dp_price(dp_price_candidates)
    else:
        price = pick_dp_price([dp_price] if dp_price else [])
    return {"status": "ok", "reason": "", "title": title, "price": price}



# ---------------------------------------------------------------------------
# Video Inputs: dp-page detail extraction (title, About bullets, Product
# information tables, hiRes images, product video) for the
# video-input-template zip. DETAILS_JS runs in the dp page; the pure
# helpers below shape its output and are unit-tested without a network.
# ---------------------------------------------------------------------------
DETAILS_JS = r"""
() => {
  const txt = el => el ? (el.textContent || '').replace(/\s+/g, ' ').trim() : '';
  const title = txt(document.querySelector('#productTitle'));
  const about = [];
  document.querySelectorAll('#feature-bullets li').forEach(li => {
    const t = txt(li);
    if (t && !about.includes(t)) about.push(t);
  });
  const sections = [];
  const addSection = (heading, rows) => {
    rows = rows.filter(r => r[0] && r[1] && r[0] !== r[1]);
    if (rows.length) sections.push({heading: heading || 'Product information', rows});
  };
  const pdRoot = document.querySelector('#productDetails_feature_div')
    || document.querySelector('#productDetails')
    || document.querySelector('#prodDetails');
  if (pdRoot) {
    let heading = '';
    pdRoot.querySelectorAll('h3, h4, table').forEach(n => {
      if (n.tagName === 'H3' || n.tagName === 'H4') { heading = txt(n); return; }
      const rows = [];
      n.querySelectorAll('tr').forEach(tr => {
        const cells = tr.querySelectorAll('th, td');
        if (cells.length >= 2) rows.push([txt(cells[0]), txt(cells[cells.length - 1])]);
      });
      addSection(heading, rows);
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
  const images = [];
  const pushImg = u => { if (u && !images.includes(u)) images.push(u); };
  const html = document.documentElement.innerHTML;
  const unesc = u => u.replace(/\\\//g, '/');
  [...html.matchAll(/"hiRes"\s*:\s*"(https?:[^"]+)"/g)].forEach(m => pushImg(unesc(m[1])));
  [...html.matchAll(/"large"\s*:\s*"(https?:[^"]+)"/g)].forEach(m => pushImg(unesc(m[1])));
  document.querySelectorAll('#imageBlock img, #imgTagWrapperId img').forEach(img => {
    try {
      const j = JSON.parse(img.getAttribute('data-a-dynamic-image') || '{}');
      Object.keys(j).forEach(pushImg);
    } catch (e) {}
    if (img.src) pushImg(img.src);
  });
  const videos = [];
  [...html.matchAll(/"videoURL"\s*:\s*"(https?:[^"]+)"/g)].forEach(m => {
    const u = unesc(m[1]); if (!videos.includes(u)) videos.push(u);
  });
  [...html.matchAll(/"(https:[^"]+\.mp4[^"]*)"/g)].forEach(m => {
    const u = unesc(m[1]); if (!videos.includes(u)) videos.push(u);
  });
  [...html.matchAll(/"(https:[^"]+\.m3u8[^"]*)"/g)].forEach(m => {
    const u = unesc(m[1]); if (!videos.includes(u)) videos.push(u);
  });
  return {title, about, info_sections: sections, images, videos};
}
"""


def slugify(keyword):
    """Keyword -> zip/folder slug ('Air Fryer Paper Liners' ->
    'air-fryer-paper-liners'). Capped at 60 chars so nested
    outputs/<slug>/<ASIN>/... paths stay well inside Windows
    path limits."""
    slug = re.sub(r"[^a-z0-9]+", "-", (keyword or "").lower()).strip("-")
    return slug[:60].strip("-") or "keyword"


def outcome_rank(outcome):
    """How good a finished job outcome is; a re-run only replaces
    the previous zip when its outcome ranks at least as high, so a
    stopped re-run can never destroy a complete zip."""
    return {"complete": 3, "partial": 2, "stopped": 1,
            "blocked": 1}.get(outcome or "", 2)


def _image_core(url):
    """Image identity without the size suffix (…/61AbC._AC_SL1500_.jpg
    and …/61AbC._SX679_.jpg are the same image)."""
    core = re.sub(r"\._[^.]*_\.(jpg|jpeg|png|webp)$", r".\1", url, flags=re.I)
    return re.sub(r"(_large|_thumb|_small)(\.(jpg|jpeg|png|webp))$",
                  r"\2", core, flags=re.I)


def pick_image_urls(urls, limit=8):
    """Largest-first image picks: input order is hiRes-then-large from
    DETAILS_JS; dedupe by image core, drop thumbnail-size variants."""
    picked, cores = [], set()
    for url in urls or []:
        if not url or not url.startswith("http"):
            continue
        if re.search(r"\._(SS|SX38|SY38|SX50|SY50)", url):
            continue
        core = _image_core(url)
        if core in cores:
            continue
        cores.add(core)
        picked.append(url)
        if len(picked) >= limit:
            break
    return picked


def pick_video_url(candidates):
    """Best product-video URL: direct mp4 first (highest resolution
    marker wins), then an mp4 derived from an HLS playlist URL
    (Amazon's transcoding artifacts follow fixed patterns)."""
    cands = [c for c in (candidates or []) if c and c.startswith("http")]
    if not cands:
        return None

    def res_score(u):
        m = re.search(r"(1080|720|480|360)", u)
        return int(m.group(1)) if m else 0

    mp4s = [c for c in cands if ".mp4" in c]
    if mp4s:
        return max(mp4s, key=res_score)
    for c in cands:
        if ".m3u8" not in c:
            continue
        for old, new in (("default.jobtemplate.hls.m3u8",
                          "default.jobtemplate.mp4.720.mp4"),
                         ("default.vertical.jobtemplate.hls.m3u8",
                          "default.vertical.jobtemplate.mp4.720.mp4"),
                         (".hls.m3u8", ".mp4.720.mp4"),
                         (".m3u8", "_720p.mp4")):
            if old in c:
                return c.replace(old, new)
    return None


def clean_info_sections(sections):
    """Tidy Product-information sections: strip, drop empty/duplicate
    rows and the messy Customer Reviews row."""
    cleaned, seen = [], set()
    for sec in sections or []:
        rows = []
        for row in sec.get("rows") or []:
            if not row or len(row) < 2:
                continue
            key = re.sub(r"\s+", " ", str(row[0])).strip().rstrip(":")
            val = re.sub(r"\s+", " ", str(row[1])).strip()
            if not key or not val or key == val:
                continue
            if key.lower() in ("customer reviews", "best sellers rank"):
                continue
            sig = (key.lower(), val.lower())
            if sig in seen:
                continue
            seen.add(sig)
            rows.append([key, val])
        if rows:
            cleaned.append({"heading": (sec.get("heading") or
                                        "Product information").strip(),
                            "rows": rows})
    return cleaned


def build_info_txt(keyword, products, channel_name="Smart Picks",
                   amazon_tag="smartpicks36-20"):
    """info.txt in the video-input-template format. Price/rating stay
    empty by the user's rule (never stated in videos)."""
    lines = [
        f"Keyword: {keyword}",
        f"Video type: {'Single product' if len(products) == 1 else 'Top 5'}",
        f"Channel: {channel_name}",
        f"Amazon tag: {amazon_tag}",
        "Special instructions (optional — e.g. which product should be #1, "
        "tone, anything to avoid):",
        "",
    ]
    for i, prod in enumerate(products, 1):
        lines.append("=" * 60)
        lines.append(f"=== Product {i} ===")
        lines.append(f"ASIN: {prod.get('asin', '')}")
        lines.append(f"Amazon title : {prod.get('title', '')}")
        lines.append("Price (optional, with date):")
        lines.append("Rating / number of ratings (optional):")
        lines.append("")
        lines.append("About this item:")
        for bullet in prod.get("about") or []:
            lines.append(f"- {bullet}")
        lines.append("")
        lines.append("Product information (paste the full table — "
                     "Features & Specs, Measurements, Additional details):")
        for sec in prod.get("info_sections") or []:
            lines.append(sec["heading"])
            for key, val in sec["rows"]:
                lines.append(f"{key}\t{val}")
        lines.append("")
    return "\n".join(lines)


def gate_decision(verdict_status, override=False):
    """dp-Verify gate for Video Inputs downloads. Returns (allow, note).

    ok -> allow. mismatch / unavailable / not_found -> exclude the ASIN
    from the zip unless the user ticked the override. blocked is handled
    by the caller (stops the run, never bypassed).
    """
    if verdict_status == "ok":
        return True, ""
    if override:
        return True, f"Verify gate overridden ({verdict_status})"
    return False, f"Verify gate: {verdict_status}"


def build_products_json(keyword, products, outcome="complete",
                        expected_asins=None, skipped=None,
                        channel="Smart Picks",
                        amazon_tag="smartpicks36-20"):
    """products.json: machine-readable twin of info.txt, so downstream
    tools never depend on parsing the text template.

    Carries the job outcome (complete / partial / stopped / blocked)
    plus expected vs included ASINs, so an incomplete zip can never
    be mistaken for a finished one. Each product keeps its raw
    info_sections alongside the flattened specs, so a later resume
    run can rebuild info.txt exactly."""
    out_products = []
    for prod in products:
        specs = {}
        for sec in prod.get("info_sections") or []:
            for key, val in sec.get("rows") or []:
                specs[key] = val
        verify = prod.get("verify") or {}
        out_products.append({
            "asin": prod.get("asin", ""),
            "title": prod.get("title", ""),
            "about": prod.get("about") or [],
            "specs": specs,
            "info_sections": prod.get("info_sections") or [],
            "images": prod.get("images") or [],
            "video": bool(prod.get("video")),
            "verify": {"status": verify.get("status", ""),
                       "price": verify.get("price", "")},
        })
    included = [p["asin"] for p in out_products]
    return {"keyword": keyword, "channel": channel,
            "amazon_tag": amazon_tag,
            "complete": outcome == "complete",
            "outcome": outcome,
            "expected_asins": list(expected_asins or included),
            "included_asins": included,
            "skipped": list(skipped or []),
            "products": out_products}


def build_youtube_draft(keyword, products):
    """youtube-draft.json: metadata skeleton written at collection time.
    Chapters and final ranking are added after the video is rendered."""
    kw = keyword.strip()
    n = len(products)
    return {
        "keyword": kw,
        "title_suggestions": [
            f"Top {n} {kw} on Amazon (2026)",
            f"Best {kw} 2026 — Top {n} Picks",
        ],
        "tags": [kw.lower(), f"best {kw.lower()}", f"{kw.lower()} review",
                 "kitchen gadgets", "amazon finds"],
        "products": [{"asin": p.get("asin", ""), "title": p.get("title", "")}
                     for p in products],
        "chapters": None,
        "note": "Draft from ASIN Scraper; chapters, ranking and final "
                "title are set after render.",
    }



class Scraper:
    """Runs in a background thread. state is a plain dict the UI polls."""

    def __init__(self, state, lock, on_results_changed=None,
                 on_zip_ready=None):
        self.state = state
        self.lock = lock
        self.cancelled = False
        # Called with the current results list whenever it changes, so the
        # app can persist it to disk (results.json) promptly — after each
        # finished keyword group, not only at the end of the whole run.
        self.on_results_changed = on_results_changed
        # Called with (filename, zip_path, complete) after each
        # Video Inputs zip is swapped into place — the app uses it
        # for Drive auto-upload (complete zips only).
        self.on_zip_ready = on_zip_ready

    def _set(self, **kw):
        with self.lock:
            self.state.update(kw)

    def _save_results(self, results):
        if self.on_results_changed:
            try:
                self.on_results_changed(list(results))
            except Exception:
                pass

    def stop(self):
        self.cancelled = True

    def verify(self, config):
        """dp-check every collected ASIN in state["results"], in place.

        Each item gains a "verify" dict ({status, reason, title, price});
        results are persisted after every ASIN, so a stopped or blocked
        run keeps the verdicts already earned. A block page stops the
        whole verification (never bypassed); remaining ASINs stay
        unverified and the status line says so.
        """
        from playwright.sync_api import sync_playwright

        self.cancelled = False
        with self.lock:
            results = self.state.get("results") or []
        # Re-verify-failed scope (2026-12-16): when the UI asks
        # for failed ASINs only, dp-check exactly that set and
        # leave every other verdict untouched — fewer Amazon
        # requests, never more. Absent/empty = verify all.
        only = {str(a or "").strip().upper()
                for a in (config.get("verifyOnlyAsins") or [])
                if str(a or "").strip()}
        total = sum(
            1 for g in results for it in g.get("items") or []
            if not only
            or (it.get("asin") or "").strip().upper() in only)
        if not total:
            self._set(isVerifying=False,
                      status="Nothing to verify — collect ASINs first.")
            return
        self._set(isVerifying=True, error=None, block_text=None,
                  block_url=None,
                  status=f"Verifying {total} ASINs on their dp pages...")
        done = 0
        counts = {"ok": 0, "mismatch": 0, "unavailable": 0,
                  "not_found": 0, "blocked": 0}
        stopped = None
        try:
            with sync_playwright() as pw:
                context, page = self._open_browser(pw, config)
                if config.get("usLocation", True):
                    self._set(status="Checking US location (New York 10001)...")
                    self._ensure_us_location(page)
                try:
                    for group in results:
                        if stopped or self.cancelled:
                            break
                        keyword = group.get("keyword") or ""
                        for item in group.get("items") or []:
                            if self.cancelled:
                                stopped = "cancelled"
                                break
                            asin = (item.get("asin") or "").strip().upper()
                            if not asin:
                                continue
                            if only and asin not in only:
                                continue
                            done += 1
                            url = f"https://www.amazon.com/dp/{asin}"
                            self._set(status=(f"[{done}/{total}] Verifying "
                                              f"{asin} (\"{keyword}\")..."))
                            load_error = None
                            try:
                                page.goto(url, timeout=12000,
                                          wait_until="domcontentloaded")
                            except Exception as exc:
                                load_error = str(exc)[:300]
                            time.sleep(2.5)
                            try:
                                page.wait_for_selector(
                                    "#corePriceDisplay_desktop_feature_div "
                                    ".a-offscreen, #corePrice_feature_div "
                                    ".a-offscreen, #productTitle",
                                    timeout=5000)
                            except Exception:
                                pass
                            body_text = ""
                            try:
                                body_text = page.evaluate(
                                    "() => document.body ? document.body.innerText : ''")
                            except Exception:
                                pass
                            # Live URL after redirects: a dp request can
                            # land on /checkpoint/... (human verification).
                            page_url = url
                            try:
                                page_url = page.url or url
                            except Exception:
                                pass
                            if load_error and not body_text.strip():
                                item["verify"] = {
                                    "status": "blocked",
                                    "reason": f"dp page could not be loaded: {load_error}",
                                    "title": "", "price": ""}
                                counts["blocked"] += 1
                                self._set(block_url=url)
                                stopped = "load_error"
                            else:
                                dp = {}
                                try:
                                    dp = page.evaluate(DP_JS) or {}
                                except Exception:
                                    dp = {}
                                verdict = verdict_from_dp(
                                    keyword, dp.get("title"), body_text,
                                    config=config,
                                    dp_price_candidates=dp.get(
                                        "price_candidates"),
                                    dp_availability=dp.get("availability"),
                                    page_url=page_url)
                                item["verify"] = verdict
                                # Scrape missed the price ($ N/A) but the
                                # dp page has it: fill the price slot with
                                # the verified live price.
                                if verdict.get("price") and \
                                        (item.get("price") or "N/A") in ("", "N/A"):
                                    item["price"] = verdict["price"]
                                counts[verdict["status"]] = \
                                    counts.get(verdict["status"], 0) + 1
                                if verdict["status"] == "blocked":
                                    self._set(block_text=body_text[:2000],
                                              block_url=url)
                                    stopped = "blocked"
                            with self.lock:
                                self.state["results"] = results
                                self.state["duplicateAsins"] = \
                                    find_duplicate_asins(results)
                            self._save_results(results)
                            if stopped:
                                break
                finally:
                    context.close()
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            self._set(isVerifying=False, error=str(exc),
                      status=f"Verify error: {exc}")
            return

        summary = (f"{counts['ok']} ok, {counts['mismatch']} mismatch, "
                   f"{counts['unavailable']} unavailable, "
                   f"{counts['not_found']} not found")
        if stopped == "blocked":
            self._set(isVerifying=False, error="Amazon block page",
                      status=(f"STOPPED: Amazon block page during verify "
                              f"({done}/{total} checked — {summary})."))
        elif stopped == "load_error":
            self._set(isVerifying=False,
                      status=(f"STOPPED: a dp page could not be loaded "
                              f"({done}/{total} checked — {summary})."))
        elif stopped == "cancelled" or self.cancelled:
            self._set(isVerifying=False,
                      status=f"Verify cancelled ({done}/{total} checked — {summary}).")
        else:
            self._set(isVerifying=False,
                      status=f"Verify complete: {summary} of {total} ASINs.")

    # ------------------------------------------------------------------
    # Video Inputs: download everything the video-input-template needs
    # per keyword+ASINs (title, About, Product information, images,
    # video), write info.txt, and zip it as <keyword>.zip in outputs/.
    # ------------------------------------------------------------------
    def _download_file(self, context, url, dest, timeout_ms=60000):
        """Download url to dest via the browser context (same session).
        Returns True only on a 200 with a non-trivial body. Writes to
        a .part file first and renames on success, so a failed write
        never leaves a corrupt file at the real path."""
        part = dest + ".part"
        try:
            resp = context.request.get(url, timeout=timeout_ms)
            if not resp.ok:
                return False
            body = resp.body()
            if not body or len(body) < 1024:
                return False
            with open(part, "wb") as f:
                f.write(body)
            os.replace(part, dest)
            return True
        except Exception:
            try:
                os.remove(part)
            except OSError:
                pass
            return False

    def _download_file_chunked(self, context, url, dest,
                               chunk_size=4 * 1024 * 1024,
                               timeout_ms=60000):
        """Download url to dest in Range chunks, checking the Stop flag
        between chunks so a large video download stops within seconds
        instead of running to completion. Falls back to a single full
        download when the server ignores Range (200). A cancelled
        download removes the partial file and returns False."""
        offset = 0
        ok = False
        try:
            with open(dest, "wb") as f:
                while True:
                    if self.cancelled:
                        break
                    resp = context.request.get(
                        url,
                        headers={"Range": f"bytes={offset}-{offset + chunk_size - 1}"},
                        timeout=timeout_ms)
                    if resp.status == 200:
                        body = resp.body()
                        f.seek(0)
                        f.truncate()
                        f.write(body)
                        ok = len(body) >= 1024
                        break
                    if resp.status == 416 and offset > 0:
                        ok = True  # range past EOF: already complete
                        break
                    if resp.status != 206:
                        break
                    body = resp.body()
                    if not body:
                        break
                    f.write(body)
                    offset += len(body)
                    if len(body) < chunk_size:
                        ok = offset >= 1024
                        break
        except Exception:
            ok = False
        if not ok:
            # Cancelled or failed mid-download: never leave a
            # partial file behind for the zip to pick up.
            try:
                os.remove(dest)
            except OSError:
                pass
        return ok

    # -- Video Inputs helpers -------------------------------------------

    def _read_existing_job(self, final_dir):
        """Previous bundle for this slug, from its products.json.

        Returns {keyword, outcome, rank, by_asin} or None. Legacy
        bundles (written before outcome tracking) rank as partial:
        a new complete run replaces them, a stopped one does not."""
        path = os.path.join(final_dir, "products.json")
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        by_asin = {}
        for prod in data.get("products") or []:
            if isinstance(prod, dict) and prod.get("asin"):
                by_asin[str(prod["asin"]).upper()] = prod
        if not by_asin:
            return None
        outcome = data.get("outcome") or "legacy"
        return {"keyword": data.get("keyword") or "",
                "outcome": outcome,
                "rank": outcome_rank(outcome),
                "by_asin": by_asin}

    @staticmethod
    def _product_files_ok(prod, final_dir, asin):
        """True when a recorded product's media is provably on disk
        (title present, every listed image present, video present
        when recorded) — the resume/reuse precondition."""
        if not prod or not (prod.get("title") or "").strip():
            return False
        images = [str(i) for i in (prod.get("images") or []) if i]
        if not images:
            return False
        src_dir = os.path.join(final_dir, asin)
        for name in images:
            path = os.path.join(src_dir, name)
            if not (os.path.isfile(path) and os.path.getsize(path) >= 1024):
                return False
        if prod.get("video") and not os.path.isfile(
                os.path.join(src_dir, f"{asin}_video.mp4")):
            return False
        return True

    def _reusable_product(self, existing, asin, final_dir, tmp_dir):
        """Copy a previously downloaded ASIN into the temp bundle
        when it is complete on disk. Returns the product dict for
        info.txt/products.json, or None to download it fresh."""
        if not existing:
            return None
        prod = existing["by_asin"].get(asin)
        if not self._product_files_ok(prod, final_dir, asin):
            return None
        images = [str(i) for i in (prod.get("images") or []) if i]
        video = bool(prod.get("video"))
        src_dir = os.path.join(final_dir, asin)
        dst_dir = os.path.join(tmp_dir, asin)
        os.makedirs(dst_dir, exist_ok=True)
        for name in images:
            shutil.copyfile(os.path.join(src_dir, name),
                            os.path.join(dst_dir, name))
        if video:
            shutil.copyfile(os.path.join(src_dir, f"{asin}_video.mp4"),
                            os.path.join(dst_dir, f"{asin}_video.mp4"))
        sections = prod.get("info_sections") or []
        if not sections and prod.get("specs"):
            sections = [{"heading": "Product information",
                         "rows": [[k, v] for k, v in
                                  prod["specs"].items()]}]
        return {"asin": asin, "title": prod.get("title", ""),
                "about": prod.get("about") or [],
                "info_sections": sections, "images": images,
                "video": video, "verify": prod.get("verify") or None}

    def _allocate_slug(self, keyword, outputs_dir, used_slugs):
        """Zip/folder slug for a keyword, suffixed (-2, -3, ...)
        when a different keyword already owns the base slug in
        this run or on disk, so two keywords can never overwrite
        each other's bundle."""
        base = slugify(keyword)
        slug = base
        n = 2
        while True:
            owner = used_slugs.get(slug)
            if owner is None:
                existing = self._read_existing_job(
                    os.path.join(outputs_dir, slug))
                if existing:
                    owner = existing["keyword"]
            if owner is None or owner.strip().lower() == \
                    keyword.strip().lower():
                used_slugs[slug] = keyword
                return slug
            slug = f"{base}-{n}"[:60].strip("-")
            n += 1

    @staticmethod
    def _upsert_zip_entry(zips, entry):
        def _key(z):
            return str(z.get("relpath")
                       or z["filename"]).replace("\\", "/")
        key = _key(entry)
        for i, z in enumerate(zips):
            if _key(z) == key:
                zips[i] = entry
                return
        zips.append(entry)

    @staticmethod
    def _zip_entry(keyword, slug, zip_path, products, outcome,
                   relpath=None, channel=None):
        try:
            size = os.path.getsize(zip_path)
        except OSError:
            size = 0
        entry = {"keyword": keyword, "filename": f"{slug}.zip",
                 "products": products,
                 "complete": outcome == "complete",
                 "outcome": outcome, "size": size}
        if relpath:
            # Forward slashes always: on Windows os.path.relpath
            # yields "smart-picks\foo.zip" while the disk scan
            # yields "smart-picks/foo.zip", and the Drive badge
            # lookup missed on that mismatch (2026-12-17).
            entry["relpath"] = str(relpath).replace("\\", "/")
        if channel:
            entry["channel"] = channel
        return entry

    def _load_dp_page(self, page, url):
        """Open a dp page with one retry. Returns (body_text,
        error); body_text is empty only when both attempts fail
        to produce a page body."""
        body_text = ""
        load_error = ""
        for attempt in range(2):
            try:
                page.goto(url, timeout=15000,
                          wait_until="domcontentloaded")
            except Exception as exc:
                load_error = str(exc)[:300]
            time.sleep(2.5)
            try:
                page.wait_for_selector("#productTitle", timeout=5000)
            except Exception:
                pass
            try:
                body_text = page.evaluate(
                    "() => document.body ? "
                    "document.body.innerText : ''") or ""
            except Exception:
                body_text = ""
            if body_text.strip():
                return body_text, ""
            if self.cancelled:
                break
            if attempt == 0:
                time.sleep(1.0)
        return body_text, load_error or "empty page"

    @staticmethod
    def _swap_bundle(tmp_dir, tmp_zip, final_dir, final_zip,
                     outputs_dir, slug, run_id):
        """Move a finished temp bundle into place. The zip swap is
        an atomic rename; the folder swap parks the old folder
        aside first, so the final paths never hold half a bundle."""
        old_tmp = os.path.join(outputs_dir, f".old-{slug}-{run_id}")
        shutil.rmtree(old_tmp, ignore_errors=True)
        if os.path.isdir(final_dir):
            os.replace(final_dir, old_tmp)
        os.replace(tmp_dir, final_dir)
        os.replace(tmp_zip, final_zip)
        shutil.rmtree(old_tmp, ignore_errors=True)

    def download_inputs(self, config):
        """config: {"jobs": [{"keyword", "asins": [...]}...],
        "showBrowser", "usLocation", optional "dp_url_template"
        (test seam; default Amazon dp URL)}.

        Data-safety rules (2026-12-05 audit fixes):
        * Each keyword downloads into a temp folder; the zip is
          built to a temp file and swapped in atomically, so a
          failed re-run never destroys the previous good zip.
        * A re-run replaces the old zip only when its outcome
          (complete > partial > stopped/blocked) ranks at least
          as high.
        * Already-complete ASINs are reused (resume); a keyword
          whose ASIN set is unchanged and complete is skipped.
        * One dp page failing to load skips that ASIN (after one
          retry) and the run continues; only an Amazon block
          page stops the run.
        * The zip is built from an explicit file list, never a
          folder walk, so stale files cannot leak in.
        * on_zip_ready(filename, zip_path, complete) fires only
          for a swapped-in zip; auto-upload keys off `complete`.
        """
        import zipfile

        from playwright.sync_api import sync_playwright

        # Merge duplicate keywords defensively (the API sanitizer
        # already merges; direct callers may not).
        merged, order = {}, []
        for j in (config.get("jobs") or []):
            kw = str(j.get("keyword") or "").strip()
            if not kw:
                continue
            key = kw.lower()
            if key not in merged:
                merged[key] = {"keyword": kw, "asins": []}
                order.append(key)
            seen = set(merged[key]["asins"])
            for a in j.get("asins") or []:
                a = str(a or "").strip().upper()
                if a and a not in seen:
                    seen.add(a)
                    merged[key]["asins"].append(a)
        jobs = [merged[k] for k in order if merged[k]["asins"]]
        total = sum(len(j["asins"]) for j in jobs)
        if not total:
            self._set(isDownloadingInputs=False,
                      status="No keyword/ASINs selected for Video Inputs.")
            return {"error": "no keyword/ASINs selected", "jobs": []}
        base_dir = os.path.dirname(os.path.abspath(__file__))
        outputs_root = os.path.join(base_dir, "outputs")
        # Auto Collect writes each channel's bundles under
        # outputs/<channel-id>/; the manual flow keeps the flat
        # outputs/ layout it has always used.
        subdir_raw = str(config.get("outputs_subdir") or "").strip()
        subdir = slugify(subdir_raw) if subdir_raw else ""
        outputs_dir = os.path.join(outputs_root, subdir) \
            if subdir else outputs_root
        os.makedirs(outputs_dir, exist_ok=True)
        channel_id = str(config.get("zip_ready_channel") or "")
        channel_name = str(config.get("channel_name") or "Smart Picks")
        # Auto Collect channel with no tag configured must not
        # silently inherit the Smart Picks tag in zip metadata.
        amazon_tag = str(config.get("amazon_tag") or (
            "" if channel_id else "smartpicks36-20"))
        url_template = config.get("dp_url_template",
                                  "https://www.amazon.com/dp/{asin}")
        run_id = (time.strftime("%Y%m%d%H%M%S")
                  + f"-{int(time.time() * 1000) % 100000:05d}")
        with self.lock:
            zips = list(self.state.get("inputsZips") or [])
            # Auto Collect appends per keyword so the Video
            # Inputs log shows the whole run, not just the last
            # keyword (manual flow still starts fresh).
            progress = list(self.state.get("inputsProgress") or []) \
                if config.get("progressAppend") else []
        if not config.get("preserveCancelled"):
            self.cancelled = False
        self._set(isDownloadingInputs=True, inputsProgress=progress,
                  inputsZips=zips, error=None, block_text=None,
                  block_url=None,
                  status=f"Downloading video inputs for {total} ASINs...")
        done = 0
        stopped = None
        us_ok = True
        run_zips = []
        job_results = []
        reuse_page = config.get("_reuse_page")
        reuse_context = config.get("_reuse_context")
        # Auto Collect already holds a sync Playwright instance in
        # this thread; starting a second one raises immediately
        # (live 2026-12-17: every keyword gate-filled, then
        # download died before any zip). Reuse = no new instance.
        if reuse_page is not None and reuse_context is not None:
            import contextlib
            pw_ctx = contextlib.nullcontext(None)
        else:
            pw_ctx = sync_playwright()
        try:
            with pw_ctx as pw:
                if reuse_page is not None and reuse_context is not None:
                    # Auto Collect already verified US location on
                    # this context; reopening per keyword was slow
                    # and profile-lock prone.
                    context, page = reuse_context, reuse_page
                else:
                    context, page = self._open_browser(pw, config)
                    if config.get("usLocation", True):
                        self._set(status="Checking US location (New York 10001)...")
                        us_ok = self._ensure_us_location(page)
                try:
                    used_slugs = {}
                    for job in jobs:
                        if stopped or self.cancelled:
                            break
                        keyword = job["keyword"]
                        job_asins = job["asins"]
                        slug = self._allocate_slug(keyword, outputs_dir,
                                                   used_slugs)
                        final_dir = os.path.join(outputs_dir, slug)
                        final_zip = os.path.join(outputs_dir, f"{slug}.zip")
                        existing = self._read_existing_job(final_dir)
                        # Fast path: unchanged ASIN set + complete
                        # bundle on disk -> nothing to download.
                        if (existing and existing["outcome"] == "complete"
                                and set(existing["by_asin"]) == set(job_asins)
                                and all(self._product_files_ok(
                                    existing["by_asin"][a], final_dir, a)
                                    for a in job_asins)):
                            for asin in job_asins:
                                done += 1
                                prod = existing["by_asin"][asin]
                                progress.append({
                                    "keyword": keyword, "asin": asin,
                                    "kind": "asin",
                                    "channel": channel_name if channel_id else "",
                                    "status": "done",
                                    "note": "Already complete — reused",
                                    "steps": {
                                        "title": True,
                                        "about": bool(prod.get("about")),
                                        "info": bool(prod.get("info_sections")
                                                     or prod.get("specs")),
                                        "images": len(prod.get("images") or []),
                                        "video": bool(prod.get("video"))}})
                            self._upsert_zip_entry(zips, self._zip_entry(
                                keyword, slug, final_zip,
                                len(job_asins), "complete",
                                relpath=os.path.relpath(
                                    final_zip, outputs_root),
                                channel=channel_id or None))
                            self._set(
                                inputsProgress=list(progress),
                                inputsZips=list(zips),
                                status=(f'"{keyword}" already complete — '
                                        f"reused existing zip."))
                            job_results.append({
                                "keyword": keyword,
                                "outcome": "complete",
                                "products": len(job_asins),
                                "expected": len(job_asins),
                                "skipped": [],
                                "zip_name": f"{slug}.zip"})
                            continue
                        tmp_dir = os.path.join(
                            outputs_dir, f".tmp-{slug}-{run_id}")
                        tmp_zip = os.path.join(
                            outputs_dir, f".tmp-{slug}-{run_id}.zip")
                        shutil.rmtree(tmp_dir, ignore_errors=True)
                        os.makedirs(tmp_dir, exist_ok=True)
                        products, notes, skipped = [], [], []
                        job_failed = False
                        if not us_ok:
                            notes.append(
                                "US location (New York 10001) could not "
                                "be confirmed for this run — "
                                "availability may differ.")
                        try:
                            for asin in job_asins:
                                if self.cancelled:
                                    stopped = "cancelled"
                                    break
                                done += 1
                                entry = {"keyword": keyword, "asin": asin,
                                         "kind": "asin",
                                         "channel": channel_name if channel_id else "",
                                         "status": "running", "note": "",
                                         "steps": {"title": False,
                                                   "about": False,
                                                   "info": False,
                                                   "images": 0,
                                                   "video": False}}
                                progress.append(entry)
                                reused = self._reusable_product(
                                    existing, asin, final_dir, tmp_dir)
                                if reused is not None:
                                    products.append(reused)
                                    entry["status"] = "done"
                                    entry["note"] = ("Reused from previous "
                                                     "download")
                                    entry["steps"] = {
                                        "title": True,
                                        "about": bool(reused["about"]),
                                        "info": bool(reused["info_sections"]),
                                        "images": len(reused["images"]),
                                        "video": reused["video"]}
                                    self._set(
                                        inputsProgress=list(progress),
                                        status=(f"[{done}/{total}] {asin} "
                                                f"(\"{keyword}\"): reused "
                                                f"previous download"))
                                    continue
                                url = url_template.format(asin=asin)
                                self._set(
                                    inputsProgress=list(progress),
                                    status=(f"[{done}/{total}] {asin} "
                                            f"(\"{keyword}\"): opening dp page..."))
                                body_text, load_error = self._load_dp_page(
                                    page, url)
                                if self.cancelled:
                                    entry["status"] = "stopped"
                                    entry["note"] = "Stopped by user"
                                    stopped = "cancelled"
                                    self._set(inputsProgress=list(progress))
                                    break
                                if not body_text.strip():
                                    entry["status"] = "failed"
                                    entry["note"] = (
                                        f"dp page could not be loaded: "
                                        f"{load_error}")
                                    notes.append(
                                        f"{asin}: dp page could not be "
                                        f"loaded ({load_error}) — skipped")
                                    skipped.append({
                                        "asin": asin,
                                        "reason": "dp page could not be loaded"})
                                    job_failed = True
                                    self._set(
                                        block_url=url,
                                        inputsProgress=list(progress),
                                        status=(f"[{done}/{total}] {asin} "
                                                f"dp page failed — skipped, "
                                                f"continuing"))
                                    continue
                                # Live URL after redirects (checkpoint).
                                page_url = url
                                try:
                                    page_url = page.url or url
                                except Exception:
                                    pass
                                if is_checkpoint_url(page_url):
                                    entry["status"] = "failed"
                                    entry["note"] = ("Amazon human-verification "
                                                     "page"
                                                     if is_checkpoint_url(page_url)
                                                     else "Amazon block page")
                                    notes.append(
                                        f"{asin}: Amazon block page — run stopped")
                                    self._set(block_text=body_text[:2000],
                                              block_url=page_url,
                                              inputsProgress=list(progress))
                                    stopped = "blocked"
                                    break
                                details = {}
                                for _attempt in range(2):
                                    try:
                                        details = page.evaluate(
                                            DETAILS_JS) or {}
                                    except Exception:
                                        details = {}
                                    if (details.get("title") or "").strip():
                                        break
                                    time.sleep(1.0)
                                title = (details.get("title") or "").strip()
                                about = details.get("about") or []
                                sections = clean_info_sections(
                                    details.get("info_sections"))
                                entry["steps"]["title"] = bool(title)
                                entry["steps"]["about"] = bool(about)
                                entry["steps"]["info"] = bool(sections)
                                verdict = None
                                if config.get("verifyGate", True):
                                    dp = {}
                                    try:
                                        dp = page.evaluate(DP_JS) or {}
                                    except Exception:
                                        dp = {}
                                    verdict = verdict_from_dp(
                                        keyword, title, body_text,
                                        config=config,
                                        dp_price_candidates=dp.get(
                                            "price_candidates"),
                                        dp_availability=dp.get(
                                            "availability"),
                                        page_url=page_url)
                                    if verdict["status"] == "blocked":
                                        entry["status"] = "failed"
                                        entry["note"] = "Amazon block page"
                                        notes.append(
                                            f"{asin}: Amazon block page — run stopped")
                                        self._set(
                                            block_text=body_text[:2000],
                                            block_url=url,
                                            inputsProgress=list(progress))
                                        stopped = "blocked"
                                        break
                                    allow, gate_note = gate_decision(
                                        verdict["status"],
                                        override=bool(config.get(
                                            "verifyGateOverride", False)))
                                    if not allow:
                                        entry["status"] = "skipped"
                                        entry["note"] = (
                                            f"{gate_note} — {verdict['reason']}")
                                        notes.append(
                                            f"{asin}: excluded by Verify gate "
                                            f"({verdict['status']}: "
                                            f"{verdict['reason']})")
                                        skipped.append({
                                            "asin": asin,
                                            "reason": (f"Verify gate: "
                                                       f"{verdict['status']}")})
                                        # A gate-skipped ASIN means
                                        # the zip is short of the
                                        # expected set — never
                                        # label/upload it complete.
                                        job_failed = True
                                        self._set(
                                            inputsProgress=list(progress),
                                            status=(f"[{done}/{total}] {asin} "
                                                    f"skipped by Verify gate "
                                                    f"({verdict['status']})"))
                                        time.sleep(1.0)
                                        continue
                                    if gate_note:
                                        notes.append(f"{asin}: {gate_note}")
                                if self.cancelled:
                                    entry["status"] = "stopped"
                                    entry["note"] = "Stopped by user"
                                    stopped = "cancelled"
                                    self._set(inputsProgress=list(progress))
                                    break
                                if not title:
                                    entry["status"] = "failed"
                                    entry["note"] = "no title found"
                                    notes.append(
                                        f"{asin}: no title found — skipped")
                                    skipped.append({
                                        "asin": asin,
                                        "reason": "no title found"})
                                    job_failed = True
                                    self._set(inputsProgress=list(progress))
                                    continue
                                asin_dir = os.path.join(tmp_dir, asin)
                                os.makedirs(asin_dir, exist_ok=True)
                                images_ok = 0
                                image_files = []
                                cancelled_mid = False
                                for n, img_url in enumerate(
                                        pick_image_urls(details.get("images"))):
                                    if self.cancelled:
                                        cancelled_mid = True
                                        break
                                    dest = os.path.join(
                                        asin_dir, f"{asin}_img_{n}.jpg")
                                    if self._download_file(context, img_url, dest):
                                        images_ok += 1
                                        image_files.append(f"{asin}_img_{n}.jpg")
                                entry["steps"]["images"] = images_ok
                                video_url = pick_video_url(details.get("videos"))
                                video_ok = False
                                if video_url and not cancelled_mid \
                                        and not self.cancelled:
                                    video_ok = self._download_file_chunked(
                                        context, video_url,
                                        os.path.join(asin_dir,
                                                     f"{asin}_video.mp4"))
                                if self.cancelled:
                                    cancelled_mid = True
                                entry["steps"]["video"] = video_ok
                                if cancelled_mid:
                                    entry["status"] = "stopped"
                                    entry["note"] = "stopped during download"
                                    notes.append(
                                        f"{asin}: stopped during download "
                                        f"— excluded from zip")
                                    skipped.append({
                                        "asin": asin,
                                        "reason": "stopped during download"})
                                    stopped = "cancelled"
                                    self._set(inputsProgress=list(progress))
                                    break
                                if not images_ok:
                                    entry["status"] = "failed"
                                    entry["note"] = "no images downloaded"
                                    notes.append(
                                        f"{asin}: no images downloaded "
                                        f"— skipped")
                                    skipped.append({
                                        "asin": asin,
                                        "reason": "no images downloaded"})
                                    job_failed = True
                                    self._set(inputsProgress=list(progress))
                                    continue
                                problems = []
                                if not about:
                                    problems.append("no About bullets")
                                if not sections:
                                    problems.append("no Product information")
                                if not video_ok:
                                    problems.append("no video")
                                entry["status"] = "done"
                                entry["note"] = "; ".join(problems)
                                if problems:
                                    notes.append(
                                        f"{asin}: " + "; ".join(problems))
                                products.append({
                                    "asin": asin, "title": title,
                                    "about": about,
                                    "info_sections": sections,
                                    "images": image_files,
                                    "video": video_ok,
                                    "verify": verdict})
                                self._set(
                                    inputsProgress=list(progress),
                                    status=(f"[{done}/{total}] {asin} done "
                                            f"({images_ok} images"
                                            f"{', video' if video_ok else ''})"))
                                time.sleep(1.0)
                            outcome = (stopped if stopped in
                                       ("cancelled", "blocked")
                                       else ("partial" if job_failed
                                             or len(products)
                                             < len(job_asins)
                                             else "complete"))
                            if outcome == "cancelled":
                                outcome = "stopped"
                            if products:
                                with open(os.path.join(tmp_dir, "info.txt"),
                                          "w", encoding="utf-8") as f:
                                    f.write(build_info_txt(keyword, products,
                                               channel_name,
                                               amazon_tag))
                                with open(os.path.join(tmp_dir, "products.json"),
                                          "w", encoding="utf-8") as f:
                                    json.dump(build_products_json(
                                        keyword, products, outcome=outcome,
                                        expected_asins=job_asins,
                                        skipped=skipped,
                                        channel=channel_name,
                                        amazon_tag=amazon_tag), f, indent=1)
                                with open(os.path.join(tmp_dir, "youtube-draft.json"),
                                          "w", encoding="utf-8") as f:
                                    json.dump(build_youtube_draft(
                                        keyword, products), f, indent=1)
                                files = ["info.txt", "products.json",
                                         "youtube-draft.json"]
                                if notes:
                                    with open(os.path.join(tmp_dir, "notes.txt"),
                                              "w", encoding="utf-8") as f:
                                        f.write("\n".join(notes) + "\n")
                                    files.append("notes.txt")
                                for prod in products:
                                    for img in prod["images"]:
                                        files.append(f"{prod['asin']}/{img}")
                                    if prod["video"]:
                                        files.append(
                                            f"{prod['asin']}/{prod['asin']}_video.mp4")
                                with zipfile.ZipFile(
                                        tmp_zip, "w",
                                        zipfile.ZIP_DEFLATED) as zf:
                                    for rel in files:
                                        zf.write(os.path.join(tmp_dir, rel),
                                                 f"{slug}/{rel}")
                                old_rank = existing["rank"] if existing else 0
                                if outcome_rank(outcome) >= old_rank:
                                    self._swap_bundle(
                                        tmp_dir, tmp_zip, final_dir,
                                        final_zip, outputs_dir, slug,
                                        run_id)
                                    zip_name = f"{slug}.zip"
                                    self._upsert_zip_entry(
                                        zips, self._zip_entry(
                                            keyword, slug, final_zip,
                                            len(products), outcome,
                                            relpath=os.path.relpath(
                                                final_zip, outputs_root),
                                            channel=channel_id or None))
                                    run_zips.append((zip_name, outcome))
                                    self._set(
                                        inputsZips=list(zips),
                                        status=(f"Zip ready: {zip_name} "
                                                f"({outcome})"))
                                    if self.on_zip_ready:
                                        try:
                                            self.on_zip_ready(
                                                zip_name, final_zip,
                                                outcome == "complete",
                                                channel_id)
                                        except TypeError:
                                            # Older 3-arg callbacks.
                                            try:
                                                self.on_zip_ready(
                                                    zip_name, final_zip,
                                                    outcome == "complete")
                                            except Exception:
                                                pass
                                        except Exception:
                                            pass
                                else:
                                    self._upsert_zip_entry(
                                        zips, self._zip_entry(
                                            keyword, slug, final_zip,
                                            len(existing["by_asin"]),
                                            existing["outcome"],
                                            relpath=os.path.relpath(
                                                final_zip, outputs_root),
                                            channel=channel_id or None))
                                    self._set(
                                        inputsZips=list(zips),
                                        status=(
                                            f'Kept previous '
                                            f'{existing["outcome"]} zip for '
                                            f'"{keyword}" (new run '
                                            f"{outcome})"))
                            else:
                                kept = (" — previous zip kept"
                                        if existing else "")
                                self._set(
                                    status=(f'No usable products for '
                                            f'"{keyword}"{kept}'))
                            job_results.append({
                                "keyword": keyword,
                                "outcome": outcome,
                                "products": len(products),
                                "expected": len(job_asins),
                                "skipped": list(skipped),
                                "notes": list(notes),
                                "zip_name": (f"{slug}.zip"
                                             if products else "")})
                        finally:
                            shutil.rmtree(tmp_dir, ignore_errors=True)
                            try:
                                os.remove(tmp_zip)
                            except OSError:
                                pass
                finally:
                    if reuse_page is None:
                        context.close()
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            applog(f"Video Inputs error: {type(exc).__name__}: {exc}")
            self._set(isDownloadingInputs=False, error=str(exc),
                      status=f"Video Inputs error: {exc}")
            return {"error": f"{type(exc).__name__}: {exc}",
                    "jobs": job_results}

        zip_note = (f" {len(run_zips)} zip(s) ready in outputs/."
                    if run_zips else "")
        incomplete = [n for n, o in run_zips if o != "complete"]
        if incomplete:
            zip_note += (f" Incomplete (not auto-uploaded): "
                         f"{', '.join(incomplete)}.")
        if stopped == "blocked":
            self._set(isDownloadingInputs=False, error="Amazon block page",
                      status=(f"STOPPED: Amazon block page "
                              f"({done}/{total} ASINs).{zip_note}"))
        elif stopped == "cancelled" or self.cancelled:
            self._set(isDownloadingInputs=False,
                      status=(f"Video Inputs cancelled "
                              f"({done}/{total} ASINs).{zip_note}"))
        else:
            self._set(isDownloadingInputs=False,
                      status=(f"Video Inputs complete: {done}/{total} "
                              f"ASINs.{zip_note}"))
        return {"error": "", "jobs": job_results,
                "stopped": stopped or ""}


    # ------------------------------------------------------------------
    # Browser session: persistent profile + US location (2026-12-03).
    # A fresh throwaway browser has no Amazon session, so Amazon
    # geolocates the (Bangladesh) IP and shows BD delivery, prices
    # and availability. The user's own Chrome shows New York because
    # of its saved Amazon delivery location. Fix: keep a persistent
    # Chromium profile next to the app (cookies/session survive runs)
    # and set the Amazon delivery ZIP to 10001 (New York) once, with
    # en-US locale, America/New_York timezone and NYC geolocation.
    # ------------------------------------------------------------------
    # Windows UA (2026-12-16 anti-block): the old Linux Chrome/126 UA
    # on a Windows PC was a platform/version mismatch Amazon flags.
    _UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
           "AppleWebKit/537.36 (KHTML, like Gecko) "
           "Chrome/140.0.0.0 Safari/537.36")

    def _open_browser(self, pw, config):
        """Open the (persistent) Chromium context + first page.

        Returns (context, page). Falls back to a throwaway context
        with the same locale settings if the profile cannot be
        opened (e.g. locked by a crashed run).
        """
        headless = not config.get("showBrowser", False)
        ctx_kwargs = dict(
            headless=headless, user_agent=self._UA,
            locale="en-US", timezone_id="America/New_York",
            geolocation={"latitude": 40.7128, "longitude": -74.0060},
            permissions=["geolocation"],
            viewport={"width": 1366, "height": 900})
        profile_dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "browser-profile")
        try:
            context = pw.chromium.launch_persistent_context(
                profile_dir, **ctx_kwargs)
        except Exception as exc:
            # Silent fallback lost US-location cookies and could
            # collect against the wrong storefront; say so loudly.
            applog(f"Browser profile could not open "
                   f"({type(exc).__name__}: {exc}) — using a "
                   f"temporary profile; US location will be "
                   f"re-checked. Close other Chromium windows "
                   f"using this profile if this repeats.")
            browser = pw.chromium.launch(headless=headless)
            context = browser.new_context(
                user_agent=self._UA, locale="en-US",
                timezone_id="America/New_York",
                geolocation={"latitude": 40.7128, "longitude": -74.0060},
                permissions=["geolocation"],
                viewport={"width": 1366, "height": 900})
        page = context.pages[0] if context.pages else context.new_page()
        return context, page

    def _ensure_us_location(self, page, url="https://www.amazon.com/"):
        """Set Amazon delivery location to New York 10001 if needed.

        Best-effort: checks the "Deliver to" line, and only drives
        the location popover when it is not already New York. With
        the persistent profile this is a one-time setup; later runs
        just verify the line and move on. Returns True when the
        page shows a New York delivery location afterwards.
        """
        try:
            page.goto(url, timeout=15000, wait_until="domcontentloaded")
        except Exception:
            return False
        time.sleep(1.5)

        def deliver_to():
            try:
                return page.evaluate(
                    "() => { const el = document.querySelector("
                    "'#glow-ingress-line2');"
                    " return el ? el.innerText.trim() : ''; }") or ""
            except Exception:
                return ""

        if "10001" in deliver_to() or "New York" in deliver_to():
            return True
        try:
            page.click("#nav-global-location-popover-link", timeout=5000)
            page.wait_for_selector("#GLUXZipUpdateInput", timeout=5000)
            page.fill("#GLUXZipUpdateInput", "10001")
            page.click("#GLUXZipUpdate input[type='submit'], "
                       "#GLUXZipUpdate-announce", timeout=5000)
            time.sleep(2)
            # Close the popover (Done/Continue button varies).
            for sel in ("#GLUXConfirmClose", ".a-popover-footer button",
                        "#nav-global-location-popover-link"):
                try:
                    page.click(sel, timeout=2000)
                    break
                except Exception:
                    continue
            time.sleep(1)
        except Exception:
            return False
        return "10001" in deliver_to() or "New York" in deliver_to()

    def _extract_page(self, page):
        """Wait for result cards, then run COLLECT_JS. Returns list|None.

        The wait matters most on the first keyword: a cold browser +
        Amazon's first response can leave the DOM without result cards
        at domcontentloaded+3.5s, and an empty extraction used to skip
        the keyword silently (live bug, 2026-12-03).
        """
        try:
            page.wait_for_selector(
                '[data-component-type="s-search-result"]', timeout=8000)
        except Exception:
            pass
        try:
            return page.evaluate(COLLECT_JS)
        except Exception:
            time.sleep(2)
            try:
                return page.evaluate(COLLECT_JS)
            except Exception:
                return None

    # ------------------------------------------------------------------
    # Auto Collect: queue keywords -> search -> gate-fill (with ASIN
    # replacement) -> Download Video Inputs -> channel zip upload.
    # Decision logic lives in auto_collect.py; this class only
    # drives the browser and the existing download path.
    # ------------------------------------------------------------------
    def _search_candidates(self, page, keyword, config, limit=25,
                           relaxed=False):
        """Search one query and return (items, blocked).

        Mirrors run()'s page loop: block page or a page that never
        loads stops (blocked=True); relevance/metric filtering uses
        the same config as the Scraper tab. relaxed=True (the
        zero-candidate gate-fill retry only) skips the search-stage
        relevance filter — sponsored cards stay excluded and the
        dp gate still judges every candidate strictly."""
        from urllib.parse import quote as _quote
        items, seen = [], set()
        # Gate-fill examines at most MAX_EXAMINE candidates, so
        # paging to 25 items over 6 pages was pure delay (the
        # "very slow" complaint): 3 pages / 15 candidates is
        # plenty, and paging stops once a page adds nothing new.
        max_pages = int(config.get("searchMaxPages") or 3)
        page_no = 1
        while page_no <= max_pages and not self.cancelled:
            url = (f"https://www.amazon.com/s?k={_quote(keyword)}"
                   f"&page={page_no}")
            load_error = None
            try:
                page.goto(url, timeout=12000,
                          wait_until="domcontentloaded")
            except Exception as exc:
                load_error = str(exc)[:300]
            time.sleep(1.5)
            if self.cancelled:
                break
            body_text = ""
            try:
                body_text = page.evaluate(
                    "() => document.body ? document.body.innerText : ''")
            except Exception:
                pass
            if load_error and not body_text.strip():
                self._set(block_url=url)
                return items, True
            page_data = self._extract_page(page)
            if is_blocked_or_checkpoint(body_text, url) \
                    and not page_data:
                # Weak footer markers ("automated access") on a
                # normal results page must not stop the run —
                # same false-positive class fixed for dp pages.
                # Real checkpoint pages have no result cards.
                applog(f"Amazon block/checkpoint page on search "
                       f"for \"{keyword}\" — stopping run.")
                self._set(block_text=body_text[:2000], block_url=url)
                return items, True
            if not page_data:
                try:
                    page.goto(url, timeout=12000,
                              wait_until="domcontentloaded")
                except Exception:
                    pass
                time.sleep(1.5)
                page_data = self._extract_page(page)
            if not page_data:
                break
            before = len(items)
            for item in page_data:
                asin = (item.get("asin") or "").strip().upper()
                if not asin or asin in seen:
                    continue
                if config.get("excludeSponsored", True) \
                        and item.get("isSponsored"):
                    continue
                if relaxed:
                    valid = True
                elif config.get("relevanceProfile") == \
                        "home-organization":
                    # Profile scorer, not the generic all-token
                    # check (see verdict_from_dp): one judge for
                    # search, ranking and dp verdict.
                    import auto_collect as _ac
                    valid = _ac.home_org_relevance_score(
                        keyword, item.get("title") or "")[0] >= 2
                else:
                    valid, _reason = check_relevance(
                        keyword, item.get("title") or "",
                        strict_relevance=config.get(
                            "strictRelevance", True),
                        strict_gender=config.get("strictGender", True),
                        exclude_accessories=config.get(
                            "excludeAccessories", True),
                        negative_keywords=config.get(
                            "negativeKeywords", []),
                        kitchen_relevance=config.get(
                            "kitchenRelevance", True))
                if not valid:
                    continue
                pval = _price_value(item.get("price"))
                if item.get("rating", 0) < config.get("minRating", 0):
                    continue
                if item.get("reviewCount", 0) \
                        < config.get("minReviews", 0):
                    continue
                if item.get("sales", 0) < config.get("minSales", 0):
                    continue
                if config.get("minPrice", 0) > 0 \
                        and pval < config["minPrice"]:
                    continue
                if config.get("maxPrice", 0) > 0 \
                        and pval > config["maxPrice"]:
                    continue
                seen.add(asin)
                items.append({**item, "asin": asin})
            if len(items) >= limit:
                break
            if len(items) == before and items:
                break  # page added nothing relevant; stop paging
            page_no += 1
        return items, False

    def _verify_one(self, page, keyword, asin, config):
        """dp verdict for one ASIN (gate-fill). A page that fails to
        load after the retry is a load_error (the ASIN is skipped
        and replaced), never a silent pass; a block page returns
        the blocked verdict so the run stops."""
        url = f"https://www.amazon.com/dp/{asin}"
        body_text, load_error = self._load_dp_page(page, url)
        if not body_text.strip():
            return {"status": "load_error",
                    "reason": f"dp page could not be loaded: "
                              f"{load_error}",
                    "title": "", "price": ""}
        # Live URL after redirects: a dp request can land on
        # /checkpoint/... (human verification), which `url` hides.
        page_url = url
        try:
            page_url = page.url or url
        except Exception:
            pass
        dp = {}
        try:
            dp = page.evaluate(DP_JS) or {}
        except Exception:
            dp = {}
        verdict = verdict_from_dp(
            keyword, dp.get("title"), body_text, config=config,
            dp_price_candidates=dp.get("price_candidates"),
            dp_availability=dp.get("availability"),
            page_url=page_url)
        if verdict.get("status") == "blocked":
            self._set(block_text=body_text[:2000], block_url=page_url)
        return verdict

    def _zip_outcome_on_disk(self, channel_id, keyword,
                             expected_asins=None):
        """(outcome, relpath, zip_name) for a keyword's bundle in
        outputs/<channel-id>/, read from products.json. outcome is
        '' when no bundle exists. When expected_asins is given, a
        bundle whose product ASIN set differs is a stale zip from
        an earlier run and does not count."""
        base_dir = os.path.dirname(os.path.abspath(__file__))
        outputs_root = os.path.join(base_dir, "outputs")
        chan_dir = os.path.join(outputs_root, channel_id) \
            if channel_id else outputs_root
        if not os.path.isdir(chan_dir):
            return "", "", ""
        for name in sorted(os.listdir(chan_dir)):
            if not name.endswith(".zip") or name.startswith("."):
                continue
            slug = name[:-4]
            try:
                with open(os.path.join(chan_dir, slug,
                                       "products.json"),
                          encoding="utf-8") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                continue
            if expected_asins is not None:
                have = {str(p.get("asin") or "").strip().upper()
                        for p in data.get("products") or []}
                if have != {str(a).strip().upper()
                            for a in expected_asins}:
                    continue
            if (data.get("keyword") or "").strip().lower() \
                    == keyword.strip().lower():
                relpath = os.path.relpath(
                    os.path.join(chan_dir, name),
                    outputs_root).replace("\\", "/")
                return data.get("outcome") or "", relpath, name
        return "", "", ""

    def _auto_progress_note(self, keyword, status, note):
        """Update the keyword's live log row (the placeholder row
        added before gate-fill) with its final outcome."""
        with self.lock:
            rows = list(self.state.get("inputsProgress") or [])
        for row in reversed(rows):
            if row.get("keyword") == keyword \
                    and row.get("kind") == "keyword":
                row["status"] = status
                row["note"] = note
                break
        self._set(inputsProgress=rows)

    def auto_collect(self, work, config, callbacks):
        """Run Auto Collect for prepared work.

        work: [{channel: {...}, keywords: [{keyword, type}]}...]
        callbacks: on_keyword(channel, result), on_channel_done(
        channel, results, run_notes), on_zip_complete(channel,
        relpath). US Location is verified first; failure aborts
        the whole run with a report flag (never collect against
        the wrong storefront). A block page stops the run; the
        remaining keywords are reported not-attempted."""
        from playwright.sync_api import sync_playwright

        import auto_collect as ac

        # Do NOT reset cancelled here: a Stop pressed during the
        # queue-fetch phase must survive into the run.
        total_kw = sum(len(i["keywords"]) for i in work)
        applog(f"Auto Collect: {total_kw} keyword(s) across "
               f"{len(work)} channel(s); checking US location...")
        self._set(error=None, block_text=None, block_url=None,
                  inputsProgress=[],
                  status="Auto Collect: checking US location...")
        us_ok = True
        pw_ctx = sync_playwright()
        pw = pw_ctx.__enter__()
        context = page = None
        try:
            context, page = self._open_browser(pw, config)
            if config.get("usLocation", True):
                us_ok = self._ensure_us_location(page)
        except Exception as exc:  # noqa: BLE001 - surfaced to UI
            applog(f"Auto Collect browser/US-location error: "
                   f"{type(exc).__name__}: {exc}")
            self._set(error=str(exc),
                      status=f"Auto Collect error: {exc}")
            us_ok = False
        if not us_ok:
            for item in work:
                channel = item["channel"]
                results = [{
                    "keyword": e["keyword"], "status": "not-attempted",
                    "asins": [], "replacements": [], "failures": [],
                    "notes": ["US location (New York 10001) could "
                              "not be confirmed — run aborted"],
                    "zip_name": ""} for e in item["keywords"]]
                for result in results:
                    callbacks["on_keyword"](channel, result)
                callbacks["on_channel_done"](
                    channel, results,
                    ["US location check failed — no keywords "
                     "attempted"])
            self._set(status="Auto Collect aborted: US location "
                             "could not be confirmed.")
            applog("Auto Collect aborted: US location could not "
                   "be confirmed.")
            try:
                if context is not None:
                    context.close()
            except Exception:
                pass
            pw_ctx.__exit__(None, None, None)
            return

        stopped = None  # "blocked" | "cancelled"
        for item in work:
            channel = item["channel"]
            profile = channel.get("niche_profile") or "kitchen"
            chan_config = dict(config)
            chan_config["relevanceProfile"] = profile
            if profile != "kitchen":
                chan_config["kitchenRelevance"] = False
            applog(f"Auto Collect [{channel['name']}]: "
                   f"{len(item['keywords'])} keyword(s), "
                   f"profile={profile}")
            results = []
            run_notes = []
            for entry in item["keywords"]:
                keyword = entry["keyword"]
                if stopped or self.cancelled:
                    result = {
                        "keyword": keyword,
                        "status": "not-attempted", "asins": [],
                        "replacements": [], "failures": [],
                        "notes": [f"not attempted — "
                                  f"{stopped or 'cancelled'}"],
                        "zip_name": ""}
                    results.append(result)
                    callbacks["on_keyword"](channel, result)
                    continue
                self._set(status=f"Auto Collect [{channel['name']}]: "
                                 f"searching \"{keyword}\"...")
                applog(f"Auto Collect [{channel['name']}] "
                       f"\"{keyword}\": searching + gate verify...")
                # Live Video Inputs log row for every keyword,
                # including manual-needed ones (previously the
                # log card stayed hidden for a whole run).
                with self.lock:
                    rows = list(self.state.get("inputsProgress")
                                or [])
                rows.append({
                    "keyword": keyword, "asin": "—",
                    "kind": "keyword",
                    "channel": channel["name"],
                    "status": "running",
                    "note": "searching + gate verify",
                    "steps": {"title": False, "about": False,
                              "info": False, "images": 0,
                              "video": False}})
                self._set(inputsProgress=rows)
                fill = None
                try:
                    fill = ac.gate_fill(
                        keyword, profile,
                        search_fn=lambda q: (
                            self._search_candidates(
                                page, q, chan_config, limit=15)),
                        verify_fn=lambda a, t: (
                            self._verify_one(
                                page, keyword, a, chan_config)),
                        target=int(config.get(
                            "autoTarget", ac.TARGET_ASINS)),
                        max_examine=int(config.get(
                            "autoMaxExamine", ac.MAX_EXAMINE)),
                        cancelled_fn=lambda: self.cancelled,
                        relaxed_search_fn=lambda q: (
                            self._search_candidates(
                                page, q, chan_config, limit=15,
                                relaxed=True)),
                        log_fn=lambda msg, _ch=channel,
                        _kw=keyword: (
                            callbacks.get("on_log") or applog)(
                                f"Auto Collect [{_ch['name']}]: "
                                f"\"{_kw}\" — {msg}"))
                except Exception as exc:  # noqa: BLE001
                    applog(f"Auto Collect [{channel['name']}] "
                           f"\"{keyword}\": search/verify error "
                           f"{type(exc).__name__}: {exc}")
                    fill = {"status": "manual-needed", "asins": [],
                            "replacements": [], "failures": [],
                            "examined": 0, "infra_error": True,
                            "notes": [f"search/verify error: "
                                      f"{type(exc).__name__}: {exc}"]}
                if self.cancelled:
                    stopped = "cancelled"
                    result = {
                        "keyword": keyword,
                        "status": "not-attempted",
                        "asins": fill["asins"],
                        "replacements": fill["replacements"],
                        "failures": fill["failures"],
                        "notes": fill["notes"]
                        + ["stopped by user before download"],
                        "zip_name": ""}
                    results.append(result)
                    callbacks["on_keyword"](channel, result)
                    continue
                if fill["status"] == "blocked":
                    stopped = "blocked"
                    result = {
                        "keyword": keyword, "status": "blocked",
                        "asins": fill["asins"],
                        "replacements": fill["replacements"],
                        "failures": fill["failures"],
                        "notes": fill["notes"]
                        + ["Amazon block page — run stopped"],
                        "zip_name": ""}
                    results.append(result)
                    callbacks["on_keyword"](channel, result)
                    continue
                if fill["status"] != "filled":
                    result = {
                        "keyword": keyword,
                        "status": "manual-needed",
                        "asins": fill["asins"],
                        "replacements": fill["replacements"],
                        "failures": fill["failures"],
                        "infra_error": bool(fill.get("infra_error")),
                        "notes": fill["notes"], "zip_name": ""}
                    reason = fill["notes"][-1] if fill["notes"] else ""
                    applog(f"Auto Collect [{channel['name']}] "
                           f"\"{keyword}\": manual-needed — {reason}")
                    self._auto_progress_note(
                        keyword, "failed",
                        f"manual-needed — {reason}")
                    results.append(result)
                    callbacks["on_keyword"](channel, result)
                    continue
                # 5 gate-ok ASINs: download through the existing
                # Video Inputs path (gate on, override off), into
                # the channel's outputs folder.
                self._set(status=f"Auto Collect [{channel['name']}]: "
                                 f"downloading \"{keyword}\"...")
                dl = self.download_inputs({
                    "jobs": [{"keyword": keyword,
                              "asins": fill["asins"]}],
                    "showBrowser": bool(config.get("showBrowser")),
                    "usLocation": bool(config.get("usLocation", True)),
                    "verifyGate": True, "verifyGateOverride": False,
                    "strictRelevance": chan_config.get(
                        "strictRelevance", True),
                    "strictGender": chan_config.get(
                        "strictGender", True),
                    "excludeAccessories": chan_config.get(
                        "excludeAccessories", True),
                    "kitchenRelevance": chan_config.get(
                        "kitchenRelevance", True),
                    "negativeKeywords": chan_config.get(
                        "negativeKeywords", []),
                    "relevanceProfile": profile,
                    "progressAppend": True,
                    "preserveCancelled": True,
                    "_reuse_page": page,
                    "_reuse_context": context,
                    "outputs_subdir": channel["id"],
                    "zip_ready_channel": channel["id"],
                    "channel_name": channel.get("name") or "",
                    "amazon_tag": channel.get("amazon_tag") or "",
                })
                if self.cancelled:
                    stopped = "cancelled"
                outcome, relpath, zip_name = \
                    self._zip_outcome_on_disk(
                        channel["id"], keyword,
                        expected_asins=fill["asins"])
                if outcome == "complete":
                    status = "collected-with-replacements" \
                        if fill["replacements"] else "collected"
                    applog(f"Auto Collect [{channel['name']}] "
                           f"\"{keyword}\": {status} -> {zip_name}")
                    self._auto_progress_note(
                        keyword, "done", f"{status} -> {zip_name}")
                    callbacks["on_zip_complete"](channel, relpath)
                    result = {
                        "keyword": keyword, "status": status,
                        "asins": fill["asins"],
                        "replacements": fill["replacements"],
                        "failures": fill["failures"],
                        "notes": fill["notes"], "zip_name": zip_name}
                elif outcome == "blocked":
                    stopped = "blocked"
                    self._auto_progress_note(
                        keyword, "failed",
                        "blocked — Amazon block page during "
                        "download, run stopped")
                    result = {
                        "keyword": keyword, "status": "blocked",
                        "asins": fill["asins"],
                        "replacements": fill["replacements"],
                        "failures": fill["failures"],
                        "notes": fill["notes"]
                        + ["Amazon block page during download — "
                           "run stopped"],
                        "zip_name": ""}
                else:
                    # Surface the REAL download reason (error /
                    # gate-skip detail), not just "no zip".
                    detail = ""
                    if isinstance(dl, dict) and dl.get("error"):
                        detail = f"download error: {dl['error']}"
                    elif isinstance(dl, dict) and dl.get("jobs"):
                        jr = dl["jobs"][-1]
                        sk = "; ".join(
                            f"{x.get('asin')} ({x.get('reason')})"
                            for x in jr.get("skipped") or [])
                        detail = (
                            f"download incomplete: "
                            f"{jr.get('products', 0)}/"
                            f"{jr.get('expected', len(fill['asins']))} "
                            f"products"
                            + (f"; skipped: {sk}" if sk else ""))
                    note = (f"download outcome: "
                            f"{outcome or 'no zip produced'}"
                            + (f" — {detail}" if detail else "")
                            + " — incomplete zip not uploaded")
                    applog(f"Auto Collect [{channel['name']}] "
                           f"\"{keyword}\": manual-needed — {note}")
                    self._auto_progress_note(
                        keyword, "failed",
                        f"manual-needed — {note}")
                    result = {
                        "keyword": keyword,
                        "status": "manual-needed",
                        "infra_error": True,
                        "asins": fill["asins"],
                        "replacements": fill["replacements"],
                        "failures": fill["failures"],
                        "notes": fill["notes"] + [note],
                        "zip_name": ""}
                results.append(result)
                callbacks["on_keyword"](channel, result)
            if stopped == "blocked":
                run_notes.append(
                    "Amazon block page stopped the run — remaining "
                    "keywords were not attempted")
            callbacks["on_channel_done"](channel, results, run_notes)
            # No break: remaining channels still get their
            # not-attempted results + report instead of silence.
        try:
            if context is not None:
                context.close()
        except Exception:
            pass
        pw_ctx.__exit__(None, None, None)
        applog("Auto Collect finished." if not stopped else
               f"Auto Collect stopped ({stopped}).")
        self._set(status="Auto Collect finished."
                  if not stopped else
                  f"Auto Collect stopped ({stopped}).")

    def run(self, config):
        from playwright.sync_api import sync_playwright

        keywords = config["keywords"]
        count = config.get("count", 5)
        self.cancelled = False
        self._set(isRunning=True, isCancelled=False, results=[], totalCollected=0,
                  error=None, block_text=None, block_url=None,
                  duplicateAsins={},
                  status="Starting background search...")
        self._save_results([])  # a new run replaces the previous results
        all_results = []
        total = 0
        try:
            with sync_playwright() as pw:
                context, page = self._open_browser(pw, config)
                # Warm-up + US location: establish the Amazon session
                # (and New York delivery location) before the first
                # keyword so its search page renders like the later
                # ones, with US prices/availability.
                if config.get("usLocation", True):
                    self._set(status="Setting US location (New York 10001)...")
                    self._ensure_us_location(page)
                else:
                    try:
                        page.goto("https://www.amazon.com/", timeout=10000,
                                  wait_until="domcontentloaded")
                        time.sleep(1.5)
                    except Exception:
                        pass
                try:
                    for k_idx, keyword in enumerate(keywords):
                        if self.cancelled:
                            break
                        seen, candidates, skipped, raw_found = set(), [], 0, 0
                        kitchen_relevance_on = bool(
                            config.get("kitchenRelevance", True)) and _is_kitchen_keyword(
                            keyword.lower().strip())
                        max_pages = min(15, max(3, math.ceil(count / 3)))
                        page_no = 1
                        self._set(currentKeyword=keyword, page=page_no,
                                  status=f"[{k_idx+1}/{len(keywords)}] Searching: \"{keyword}\" (Page {page_no})...")
                        blocked = False
                        while page_no <= max_pages and not self.cancelled:
                            url = (f"https://www.amazon.com/s?k={quote(keyword)}"
                                   f"&page={page_no}")
                            self._set(page=page_no,
                                      status=f"[{k_idx+1}/{len(keywords)}] \"{keyword}\" - Page {page_no} (Candidates: {len(candidates)}/{count})...")
                            load_error = None
                            try:
                                page.goto(url, timeout=12000, wait_until="domcontentloaded")
                            except Exception as exc:  # 12s timeout protection, as in the extension
                                load_error = str(exc)[:300]
                            time.sleep(3.5)  # dynamic content settle
                            if self.cancelled:
                                break
                            body_text = ""
                            try:
                                body_text = page.evaluate("() => document.body ? document.body.innerText : ''")
                            except Exception:
                                pass
                            if load_error and not body_text.strip():
                                # Page never loaded at all (network/proxy failure, not
                                # an Amazon block page): report it honestly instead of
                                # "no products matched".
                                self._set(isRunning=False, error=load_error,
                                          block_url=url,
                                          status=f"STOPPED: Amazon search page could not be loaded: {load_error}")
                                blocked = True
                                break
                            if is_blocked_or_checkpoint(body_text, url):
                                blocked = True
                                self._set(block_text=body_text[:2000], block_url=url)
                                break
                            page_data = self._extract_page(page)
                            if not page_data:
                                # One retry with a fresh load: an empty
                                # extraction usually means the cards had
                                # not rendered yet, not "no results".
                                try:
                                    page.goto(url, timeout=12000,
                                              wait_until="domcontentloaded")
                                except Exception:
                                    pass
                                time.sleep(3.5)
                                page_data = self._extract_page(page)
                            if page_data:
                                raw_found += len(page_data)
                                for item in page_data:
                                    asin = item.get("asin") or ""
                                    if not asin or asin in seen:
                                        continue
                                    if config.get("excludeSponsored", True) and item.get("isSponsored"):
                                        skipped += 1
                                        continue
                                    valid, _reason = check_relevance(
                                        keyword, item.get("title") or "",
                                        strict_relevance=config.get("strictRelevance", True),
                                        strict_gender=config.get("strictGender", True),
                                        exclude_accessories=config.get("excludeAccessories", True),
                                        negative_keywords=config.get("negativeKeywords", []),
                                        kitchen_relevance=config.get("kitchenRelevance", True))
                                    if not valid:
                                        skipped += 1
                                        continue
                                    pval = _price_value(item.get("price"))
                                    if item.get("rating", 0) < config.get("minRating", 0):
                                        continue
                                    if item.get("reviewCount", 0) < config.get("minReviews", 0):
                                        continue
                                    if item.get("sales", 0) < config.get("minSales", 0):
                                        continue
                                    if config.get("minPrice", 0) > 0 and pval < config["minPrice"]:
                                        continue
                                    if config.get("maxPrice", 0) > 0 and pval > config["maxPrice"]:
                                        continue
                                    if kitchen_relevance_on:
                                        item["relevanceScore"], _ = kitchen_relevance_score(
                                            keyword, item.get("title") or "")
                                    seen.add(asin)
                                    candidates.append(item)
                                if len(candidates) >= max(count * 3, 25):
                                    break
                                page_no += 1
                            else:
                                break
                        if blocked:
                            with self.lock:
                                already = self.state.get("error")
                            if not already:
                                self._set(isRunning=False, error="Amazon block page",
                                          status="STOPPED: Amazon showed a block page (see details below).")
                            else:
                                self._set(isRunning=False)
                            break
                        if candidates:
                            # Drop duplicate listings of the same product
                            # (same title signature, different ASIN) so a
                            # Top-5 never carries the same pot twice.
                            deduped, sig_seen = [], set()
                            for cand in candidates:
                                sig = title_signature(cand.get("title") or "")
                                if sig and sig in sig_seen:
                                    skipped += 1
                                    continue
                                sig_seen.add(sig)
                                deduped.append(cand)
                            candidates = deduped
                            candidates.sort(key=lambda b: (-b.get("relevanceScore", 2),
                                                         -b.get("sales", 0),
                                                         -b.get("reviewCount", 0),
                                                         -b.get("rating", 0)))
                            top = candidates[:count]
                            total += len(top)
                            all_results.append({"keyword": keyword, "items": top,
                                                "skippedCount": skipped})
                        else:
                            # Never drop a keyword silently: record it
                            # with the reason so the UI can show it.
                            if raw_found == 0:
                                note = ("No result cards found on the "
                                        "search page — it may not have "
                                        "rendered. Try again, or turn on "
                                        "\"Show Amazon Browser Window\" "
                                        "to watch what happens.")
                            else:
                                note = (f"All {raw_found} results were "
                                        f"filtered out by the relevance / "
                                        f"filter settings ({skipped} "
                                        f"skipped).")
                            all_results.append({"keyword": keyword,
                                                "items": [],
                                                "skippedCount": skipped,
                                                "note": note})
                        self._set(results=list(all_results), totalCollected=total,
                                  duplicateAsins=find_duplicate_asins(all_results))
                        self._save_results(all_results)
                finally:
                    context.close()
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI, as in the extension
            self._set(isRunning=False, error=str(exc), status=f"Error: {exc}")
            return

        csv_content = build_csv(all_results)
        if csv_content:
            self._set(isRunning=False, lastCsvContent=csv_content,
                      lastCsvFilename="amazon_products_data.csv",
                      status=f"Success! Collected {total} accurate ASINs.")
        elif self.state.get("error"):
            # A load/block error was already recorded — keep its status.
            self._set(isRunning=False)
        else:
            self._set(isRunning=False,
                      status=("Scraping cancelled by user." if self.cancelled
                              else "No products matched your accuracy and filter settings."))
