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
import math
import re
import threading
import time
from urllib.parse import quote

# ---------------------------------------------------------------------------
# Block-page detection (exact markers seen on Amazon's refusal pages)
# ---------------------------------------------------------------------------
BLOCK_MARKERS = [
    "access restricted",
    "unauthorized ai agent",
    "enter the characters you see",
    "click the button below to continue shopping",
    "sorry, we just need to make sure you're not a robot",
    "to continue, please enter the characters",
    "automated access",
]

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
    const priceEl = el.querySelector('.a-price .a-offscreen');
    if (priceEl) price = priceEl.innerText.trim();
    else {
      const whole = el.querySelector('.a-price-whole');
      const frac = el.querySelector('.a-price-fraction');
      if (whole) price = `$${whole.innerText.trim().replace(/\n/g, "")}.${frac ? frac.innerText.trim() : '00'}`;
    }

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


def _word_in(text, token):
    return re.search(r"\b" + re.escape(token) + r"\b", text, re.I) is not None


def check_relevance(keyword, title, strict_relevance=True, strict_gender=True,
                    exclude_accessories=True, negative_keywords=None):
    """Mirror of background.js checkRelevance(). Returns (valid, reason)."""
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

    # 4. Strict keyword relevance
    if strict_relevance:
        has_accessory_in_kw = any(w in lower_kw for w in _ACCESSORY_WORDS)
        raw_tokens = [t for t in re.sub(r"[^a-z0-9\s]", " ", lower_kw).split()
                      if len(t) > 1 and t not in _STOP_WORDS and t not in _GENDER_WORDS]
        for token in raw_tokens:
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
            if not re.search(r"\b" + re.escape(stem), lower_title, re.I):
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
               "Rating", "Customer Review Count", "Last Month Order/Sales", "Price"]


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
            rows.append([f'"{group["keyword"]}"', p["asin"],
                         '"' + (p.get("title") or "").replace('"', '""') + '"',
                         p["link"], str(p.get("rating", 0)), str(p.get("reviewCount", 0)),
                         f'"{sales_str}"', f'"{p.get("price", "")}"'])
    if not rows:
        return None
    out = io.StringIO()
    out.write("\ufeff" + ",".join(CSV_HEADERS) + "\n")
    out.write("\n".join(",".join(r) for r in rows))
    out.write("\n,,,,,,,\n")
    out.write("\n".join(c + ",,,,,,," for c in combos))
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


class Scraper:
    """Runs in a background thread. state is a plain dict the UI polls."""

    def __init__(self, state, lock):
        self.state = state
        self.lock = lock
        self.cancelled = False

    def _set(self, **kw):
        with self.lock:
            self.state.update(kw)

    def stop(self):
        self.cancelled = True

    def run(self, config):
        from playwright.sync_api import sync_playwright

        keywords = config["keywords"]
        count = config.get("count", 5)
        self.cancelled = False
        self._set(isRunning=True, isCancelled=False, results=[], totalCollected=0,
                  error=None, block_text=None, block_url=None,
                  status="Starting background search...")
        all_results = []
        total = 0
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True)
                page = browser.new_page(
                    user_agent=("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"))
                try:
                    for k_idx, keyword in enumerate(keywords):
                        if self.cancelled:
                            break
                        seen, candidates, skipped = set(), [], 0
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
                            if is_blocked_page(body_text):
                                blocked = True
                                self._set(block_text=body_text[:2000], block_url=url)
                                break
                            try:
                                page_data = page.evaluate(COLLECT_JS)
                            except Exception:
                                time.sleep(2)
                                try:
                                    page_data = page.evaluate(COLLECT_JS)
                                except Exception:
                                    page_data = None
                            if page_data:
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
                                        negative_keywords=config.get("negativeKeywords", []))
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
                            candidates.sort(key=lambda b: (-b.get("sales", 0),
                                                         -b.get("reviewCount", 0),
                                                         -b.get("rating", 0)))
                            top = candidates[:count]
                            total += len(top)
                            all_results.append({"keyword": keyword, "items": top,
                                                "skippedCount": skipped})
                            self._set(results=list(all_results), totalCollected=total)
                finally:
                    browser.close()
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
