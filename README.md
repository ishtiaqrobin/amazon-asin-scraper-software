# Amazon ASIN Scraper — Standalone Software

A standalone port of the **Amazon ASIN Scraper v1.3 Chrome extension**
([amazon-asin-scraper-v1.3](https://github.com/ishtiaqrobin/amazon-asin-scraper-v1.3))
into a local Python application. No extension, no Chrome Web Store, no
browser toolbar — it runs its own Playwright Chromium and serves a local
web UI on your own computer.

Give it keywords and quality thresholds; it opens Amazon search pages,
parses the results, filters them with the extension's relevance engine,
ranks them, and exports a CSV — exactly like the extension.

- **Stack:** Python 3.10+, Flask, Playwright Chromium
- **UI:** http://127.0.0.1:7504 (default port; override with the
  `ASIN_SCRAPER_PORT` environment variable)
- **No account, no API key, no server.** Everything runs locally.

## What it does

- **Bulk keywords** — paste keywords separated by commas or new lines,
  with a live keyword counter and Copy / Paste support in the box.
- **ASINs per keyword** — default 5, adjustable from 1 to 100.
- **Accuracy & Relevance Controls, all ON by default:**
  Strict Keyword Relevance, Strict Gender Match, Exclude Accessories,
  Exclude Sponsored Ads, **Kitchen Relevance** — plus Custom Negative Words.
- **Minimum Metrics Filters** — Min Rating (0–5), Min Reviews,
  Min Sales (per month), Min Price, Max Price (0 = any).
- **Ranking** — by past-month sales first, then review count, then
  rating, with ASIN de-duplication across pages.
- **Up to 15 search pages per keyword** — the page limit scales with
  the target count (`min(15, max(3, ceil(count / 3)))`).
- **Live progress and status**, Stop / cancel, per-item and
  per-keyword delete, Clear All.
- **Export** — Download CSV (UTF-8 with BOM,
  `amazon_products_data.csv`) or Copy ASINs in
  `keyword, ASIN, ASIN, ...` format, one keyword per line, ready to
  paste into video metadata.
- **Saved settings** — your keywords and filters are stored in
  `settings.json` next to the app and restored on the next run.
  Every change is saved as you type it (no need to press Start).
- **Saved results** — collected ASINs are stored in `results.json`
  next to the app as each keyword finishes, and restored on the next
  run, so a reload or restart no longer loses them. A new run replaces
  the previous results; deleting an ASIN/keyword or Clear All updates
  the saved file too.
- **Verify ASINs (dp check)** — the **Verify ASINs** button opens every
  collected ASIN's Amazon product page (`/dp/<ASIN>`) one by one, reads
  the live product title and stock, and badges each ASIN:
  **✓ dp OK** (title still matches its keyword, buyable, live price
  shown), **✕ dp mismatch** (the dp page is a different product — the
  relevance engine's reason is in the badge tooltip),
  **⚠ unavailable** (no buyable offer), **✕ not found** (no product
  title — likely a dead ASIN), **✕ blocked** (Amazon block page or a
  human-verification checkpoint page; the run stops there and is
  never bypassed). Verdicts are saved with the
  results and exported in the CSV's `dp Verify` column. Run it after
  collecting, before the ASINs go into a video.
- **Duplicate ASIN alert** — if the same ASIN is collected more than
  once (under two keywords, or twice in one group), an amber banner
  names the ASIN and its keywords. Overlap across keywords is fine in
  a batch, but a duplicate inside one video's Top 5 is a defect —
  remove the extra copy before publishing.

### Video Inputs (video-input-template bundles)

The **Video Inputs** tab turns keyword + ASINs into a ready-to-use
video production bundle. Pick a keyword from your scraped results
(its ASINs come with it, first 5 ticked) or add a keyword + ASINs
manually, then press **Download Video Inputs**. For every ASIN the
software opens the Amazon dp page and collects:

- the exact Amazon title and all **About this item** bullets,
- the full **Product information** tables (Features & Specs,
  Measurements, Additional details — whatever the listing has),
- up to 8 largest-size product images,
- the product video, when the listing has one.

Everything is arranged in the video-input-template layout —
`info.txt` plus one folder per ASIN (`<ASIN>_img_0.jpg` …,
`<ASIN>_video.mp4`) — and zipped as `<keyword>.zip` in the
`outputs/` folder, downloadable from the tab. Price and rating are
left empty in `info.txt` (they are never stated in the videos).
ASINs that fail or have no video are listed in `notes.txt` inside
the zip; the rest of the bundle still completes. Multiple keywords
can be queued — each gets its own zip. Each zip row has a delete button (removes the zip and its folder), and **Clear All Files** empties the whole `outputs/` folder.

The **Selected Keywords** list is saved automatically (in
`settings.json`): adding or removing a keyword and ticking or
unticking ASINs all persist immediately, so a page reload — or
restarting the software — restores the exact selection.

**Download safety (Dec 2026):** each keyword downloads into a
temp folder and its zip is swapped in atomically, so re-running a
keyword can never corrupt or delete the previous good zip — a
stopped or failed re-run keeps the earlier zip whenever it was
more complete. ASINs already downloaded completely are reused
(resume), and a keyword whose ASIN set is unchanged and complete
is skipped entirely. If one ASIN's dp page fails to load, that
ASIN is skipped (after one retry) and the run continues; only an
Amazon block page stops the run. Every zip records its outcome
in `products.json` (`complete` / `partial` / `stopped` /
`blocked`); incomplete zips show an **Incomplete** badge and are
never auto-uploaded. The Zip Files list always reflects the
`outputs/` folder, including after a restart.

**Verify gate (Dec 2026, ON by default):** before downloading an
ASIN's media, its dp page is judged live (title match + stock, the
same verdict as the Verify ASINs badges). Mismatched, unavailable
or dead ASINs are excluded from the zip and reported in the log
and `notes.txt`; the "Include ASINs that fail the gate" tick lets
them through with the verdict recorded. Each zip also carries
`products.json` (machine-readable twin of `info.txt`, including
the gate verdict per ASIN) and `youtube-draft.json` (title/tag
skeleton finalized after render), so downstream video tools never
depend on parsing the text template.

### Google Drive upload (optional)

Finished zips can upload straight to Google Drive through the
Drive API — no Drive for Desktop needed. Multiple Google Cloud
projects can be connected; the primary project uploads first and
the others stay on standby, taking over only if the primary hits
its quota or its sign-in fails — so normal uploads all land in one
folder.

One-time setup per project (Google Cloud Console):

1. Enable the **Google Drive API** in the project.
2. OAuth consent screen: External, add the scopes
   `.../auth/drive.file` and `.../auth/drive.readonly` (the
   read-only scope lets Auto Collect read the queue files Muse
   writes into your Drive; uploads still only touch files the
   software created), and add your own email as a test user.
   Projects connected before the read-only scope existed keep
   uploading normally — press **Re-Connect for Auto Collect**
   once in the Drive card so queue reading works too.
3. Credentials → Create OAuth client ID → **Desktop app** →
   download the JSON.
4. Put the JSON in the `drive-credentials/` folder next to the
   software (one file per project; the file name becomes the
   project name shown in the UI).
5. In the Video Inputs tab's **Google Drive Upload** card, press
   **Connect** for the project and finish the Google sign-in once.

Then: set the Drive folder name (default "Video Inputs"), pick
the primary project, upload
per zip with its upload icon or all at once with **Upload All to
Drive**, or tick **Auto-upload new zips** to send every new
complete zip automatically (incomplete zips are never
auto-uploaded). Uploads run one at a time from a queue — each
zip uploads from a snapshot copy, so re-downloading a keyword
mid-upload cannot corrupt the upload, and the same zip can never
upload twice at once. While a zip uploads, its row shows the live
percentage and MB sent/total, updated every second — no reload
needed — with a ✕ button to cancel. Uploaded zips get a
✓ Drive badge (a re-downloaded zip shows "Drive: older version"
until its new version uploads); a project that
hits its quota shows "Quota full today" and is skipped until the
next day. The software only ever writes files it created itself
(`drive.file` scope); `drive.readonly` is used solely to read
Auto Collect queue files. Credential JSONs and tokens stay in
`drive-credentials/` on your computer and are never committed.

### CSV format

Columns:

```
Keyword + ASINs, Individual ASIN, Product Title, Product Link,
Rating, Customer Review Count, Last Month Order/Sales, Price, dp Verify
```

Each product is one row. Below the product rows, a blank separator row
is followed by one **combo row per keyword**:

```
"Sourdough Starter Kit, B0XXXXXXX1, B0XXXXXXX2, B0XXXXXXX3, B0XXXXXXX4, B0XXXXXXX5"
```

### How the relevance engine works

The extension's `checkRelevance()` logic, ported to Python
(`scraper.py`):

1. **Custom negative keywords** — any user-supplied word found in a
   title (unless it is also in the keyword itself) rejects the product.
2. **Accessory / part auto-exclusion** — titles matching laces,
   insoles / inserts, socks, shoe horns, crease protectors, shoe
   trees, cleaners, shoe racks / bags / boxes, screen protectors,
   chargers / cables, carrying cases, or "replacement / cover / case /
   strap only" patterns are rejected, unless the keyword itself asks
   for that accessory.
3. **Strict gender match** — if the keyword is male ("men", "mens",
   "male", "boy"…) and the title is female-only (or vice versa), the
   product is rejected.
4. **Strict keyword relevance** — every meaningful token of the keyword
   (stop words such as "for", "the", "best", "top" removed) must appear
   in the title, with light stemming (`walking` → `walk`,
   `runners` → `runner`, `shoes` → `shoe`). Activity words get
   special handling: `walking`, `running`, `hiking` and `trekking`
   must match their verb family, and `shoe(s)` accepts shoe / sneaker /
   footwear / loafer / boot / clog.

Note: the accessory, gender and activity rules were written for
footwear keywords, where they matter most. For other categories
(home, electronics…), those rules are mostly inactive and the
generic token match does the work — except kitchen keywords, which
get their own engine (below).

### Kitchen Relevance (toggle: "Kitchen Relevance", ON by default)

Runs only for kitchen keywords (a keyword naming a kitchen product
or material). Non-kitchen keywords skip it entirely, so the old
behaviour is untouched for them. Every rule fires only when the
keyword actually specifies the attribute — a product is never
rejected for an attribute the keyword does not mention:

1. **Material match** — stainless steel, cast iron, ceramic,
   silicone, glass, copper, aluminium/aluminum, nonstick, wood,
   bamboo, marble, plastic. If the keyword names a material and the
   title names a _different_ one, the product is rejected. If the
   title names no material, it passes. A conflicting material only
   counts when it appears _before_ the product-type word in the
   title — so "Cast Iron Skillet with Silicone Handle" passes
   (the skillet is cast iron; silicone is just the handle), while
   "Stainless Steel Frying Pan" is rejected for a "cast iron
   skillet" keyword.
2. **Product-type match** — skillet ↔ frying pan and saucepan ↔
   sauce pan are treated as synonyms (both ways), so a good match
   is not rejected for a missing token. Conflicting types are
   rejected when the keyword's own type is absent from the title:
   skillet vs saucepan, knife set vs sharpener / honing steel /
   knife block, pitcher vs mug/cup, cutting board vs knife,
   bowl vs plate.
3. **Kitchen accessory exclusion** (same flag as Exclude
   Accessories) — replacement / spare parts, lid-only, handle-only,
   knob, gasket, seal-as-a-part, filter, brush, scrubber and
   cleaning kit are rejected when the keyword is a main product.
   "Holder" and "organizer" are deliberately **not** excluded —
   they are legitimate standalone products.
4. **Capacity / size** — quart, oz, inch, cup, liter, gallon,
   piece, pack and "set of N". Compared only when both keyword
   and title state a value for the _same_ unit and the values
   differ (e.g. "12 inch skillet" vs a "10 Inch" title). No value
   on either side means no rejection.
5. **Distinctive-token scoring** (Dec 2026) — a kitchen title must
   contain every distinctive keyword token (all but the head noun)
   as a whole word, plus a category signal for the head noun:
   "Egg Bite Maker" requires "bite" (egg cookers are rejected),
   "Sugar Bowl" requires "bowl" (dispensers are rejected), and
   "pop" no longer matches "popcorn". Consumables borrowing the
   keyword (spice blends, sauces, fire starters) and accessory-only
   titles (piping bags, cake-pop stands) are rejected; a
   single-token keyword ("Tagine") must name the product early in
   the title, not in a long title's tail. Material words are exempt
   from the distinctive requirement (rule 1 judges them). Results
   rank strong matches (exact phrase) above weaker ones, and
   duplicate listings of the same product (same title, different
   ASIN) are collected only once.

Honest limit: this is **title-based matching, not a guarantee**.
It catches the common wrong-material / wrong-type / wrong-size
titles, but it cannot see the detail page, the real specs, or
whether the item is in stock. Verify ASINs before publishing,
as always. Unit tests: `venv/bin/python test_run.py
--relevance-tests` (39 cases, material / type / size / accessory /
distinctive-token / consumable / flag-off / shoe regressions).

## Requirements

- **Python 3.10 or newer** — check with `python --version`
  (Windows) or `python3 --version` (Linux / Mac).
  During Python setup on Windows, tick **"Add python.exe to PATH"**.
- **Git** — only if you are cloning the repo (not needed for the zip).
- **Internet access** — the first run downloads Python packages
  (Flask, Playwright) and Playwright's Chromium (~150 MB).

## Install & run — Windows

In **Command Prompt (cmd)** — not PowerShell — run these commands
one at a time:

```bat
git clone https://github.com/ishtiaqrobin/amazon-asin-scraper-software.git
cd amazon-asin-scraper-software
run.bat
```

Or, if you downloaded the zip instead of cloning:

```bat
cd amazon-asin-scraper-software
run.bat
```

`run.bat` does the rest on first run: it creates a virtual environment
(`venv`), installs the requirements, downloads Playwright Chromium,
then starts the app. The app itself opens the app tab in your browser
automatically about a second after starting — Chrome first (it tries
the usual Chrome install paths), then your default browser — the same
way Amazon Tube Pro does it. Set `ASIN_SCRAPER_NO_BROWSER=1` to stop
the app opening the tab. Later runs reuse all of that and start fast:
if Flask and Playwright already import from the venv, the `pip
install` step is skipped, and Chromium is only downloaded when its
folder is missing under `%LOCALAPPDATA%\ms-playwright`. To force a
full reinstall: `run.bat --setup`.

If the tab does not open by itself, open it manually:

```
http://127.0.0.1:7504
```

Keep the black command window open while you use the app.
Press **Ctrl+C** in that window (or close it) to stop the app.

## Install & run — Linux / Mac

In a terminal, run these commands one at a time:

```bash
git clone https://github.com/ishtiaqrobin/amazon-asin-scraper-software.git
cd amazon-asin-scraper-software
./run.sh
```

Or, from the downloaded zip:

```bash
cd amazon-asin-scraper-software
./run.sh
```

`run.sh` does the same first-run setup as `run.bat`: virtual
environment, requirements, Playwright Chromium, then starts the app.
The app itself opens the app tab in your browser automatically
(Chrome first, then the default browser; set
`ASIN_SCRAPER_NO_BROWSER=1` to disable). Later runs start fast
(installed dependencies are skipped; `./run.sh --setup` forces a
full reinstall).

If the tab does not open by itself, open it manually:

```
http://127.0.0.1:7504
```

On a fresh Linux box, Playwright may also need system libraries:
`venv/bin/playwright install-deps chromium` (requires sudo).
If the app will not start, run that command and try again.

To change the port: `ASIN_SCRAPER_PORT=8000 ./run.sh`
(Windows: `set ASIN_SCRAPER_PORT=8000` before `run.bat`).

## How to use

1. Paste keywords into **Search Keywords** — one per line or
   comma-separated. The counter shows how many were entered.
2. Set **ASINs to gather per keyword** and the Accuracy / Metrics
   filters. The defaults (5 ASINs, all relevance toggles on, no
   minimums) are a good starting point.
3. Click **Start Collecting**. Progress shows the current keyword,
   page and candidate count. The run happens in a background thread;
   you can keep the page open and use **Stop** to cancel.
4. When it finishes, review the results in the page. Delete any
   ASIN or keyword group you do not want.
5. Click **Download CSV** or **Copy ASINs**.

Tips:

- Start with one keyword and the default settings to confirm the
  output looks right before running a long batch.
- If a keyword returns nothing, loosen the filters first (especially
  Min Sales / Min Reviews) — strict relevance plus high minimums can
  legitimately leave zero matches.
- Collected results are saved to `results.json` as each keyword
  finishes, so they survive a reload or restart — no need to rush
  the CSV download.

### Headless test (no UI)

```bash
# Linux / Mac
venv/bin/python test_run.py "Sourdough Starter Kit" "Salsa Bowl Set" "Turkey Baster"

# Windows
venv\Scripts\python.exe test_run.py "Sourdough Starter Kit" "Salsa Bowl Set" "Turkey Baster"
```

This writes `test_result.json` (and `amazon_products_data.csv` on
success) next to the app. Exit code 0 only if at least one ASIN was
collected.

## Post Data (blog) tab

A separate tab for blog-post data (SweepPick / BurrPick) — it never
touches the Video Inputs flow or folders.

1. Open the **Post Data** tab, pick the **site** (SweepPick or
   BurrPick) and **post type** (roundup / review / comparison /
   guide), enter the **keyword** and paste **ASINs** (or click
   **Use Scraper Results** to fill from the first Scraper group).
2. Click **Collect Post Data**. Each ASIN's dp page is scraped for:
   exact title, brand, model, store name/URL, **Top highlights**,
   About bullets, description + A+ text (including A+ Premium
   modules), all Product information tables (Product overview,
   Product facts accordion, tech specs, detail bullets), what's in
   the box, warranty, variants with ASINs, the dp **comparison
   table** (Customer Reviews / Price / attribute rows, structured
   per column ASIN), the **"Customers say" review AI summary**,
   review aspect mentions (DOM chips, mentions scan, and embedded
   JSON state), and up to 5 top reviews only if review cards are
   already in the page when extraction runs (opportunistic,
   internal only — never publish verbatim; scrolling ends at the
   "Customers say" reviews section, with no extra scroll hunting
   top-review cards, since guest sessions show at most one
   anecdotal featured review; variant/Verified-Purchase lines are
   filtered out of the aspect themes), and up to
   **8 gallery images**
   (largest size).
   No product video, and no description/A+ images — the 8 gallery
   images are the AI reference set, exactly as in Video Inputs.
3. Output zip: `outputs-post-data/post-data-<site>-<keyword>-<date>.zip`
   containing `post.json`, `products.csv` (25 columns), `notes.txt`,
   and per ASIN `<ASIN>/product.json`, `<ASIN>/info.txt`,
   `<ASIN>/images/` (`01-hero.jpg`, `gallery-02.jpg` …).
   Re-running the same keyword reuses ASINs already complete in the
   previous zip (see **Reuse already-collected ASINs** below).
4. **Drive upload** (per zip) goes to the site's own folder —
   **SweepPick Post Data** or **BurrPick Post Data** — never the
   Video Inputs folder.


**Verify ASINs (no download).** The panel at the bottom of the
Post Data tab dp-checks ASINs without collecting anything: paste
ASINs (one per line or comma-separated), optionally with an
expected model per line (`B0XXXXXXXX | Roborock Q7 M5+`), and
click **Verify ASINs**. It reads only the top of each dp page
(live title, stock, internal price — no scroll, no download) and
shows a results table with verdicts (ok / mismatch / unavailable /
not found), accessory-listing warnings, variant-duplicate
warnings, and expected-model title checks. **Use verified ASINs**
copies the OK ASINs into the Collect box. It queues behind other
Amazon jobs like every other job, and Stop cancels it.

**Post Data shortcuts (2026-12-16).** Both ASIN boxes have
Copy / Paste / Clean / Clear buttons and a live count badge
(duplicate/invalid warnings included). Paste and Clean extract
ASINs from messy lists and Amazon dp URLs, dedupe and put one per
line; in the Verify box, `Model — ASIN` lines become
`ASIN | Model`. Messy manual pastes and dropped `.txt`/`.csv`
files are cleaned the same way. The Collect card shows the exact
zip filename before collecting (with an "already exists" warning),
an optional target ASIN count preset by post type (roundup 9 /
review 1 / comparison 2 / guide off, never blocking), a
**Verify these ASINs** shortcut, and **Clear All** with Undo. The
whole form (site, post type, keyword, both ASIN boxes, target,
toggles) auto-saves and restores across reload/restart.
**Ctrl+Enter** starts Collect from the collect fields and Verify
from the verify box. The Collect Log shows `done/total`, elapsed
time and the current ASIN, with Copy Log / Clear Log. The zip
list shows total size, per-zip copy-filename and Drive
uploaded/not-uploaded badges, search + Drive filter, and
**Clear All Downloads** (two-step confirm; deletes only local
zips in `outputs-post-data/`, Drive copies stay). Verify results
get a summary badge, All/OK/Failed filters, Copy results (TSV) /
Copy OK / Copy failed, dp links on each ASIN, **Re-verify failed
only** and **Remove failed from box**. **Auto-upload to Drive
after collect** (off by default) uploads the finished zip
automatically, but skips with a warning when a zip with the same
filename is already on Drive.

Price, rating and review data are collected for **internal research
only** and are labelled `internal_only` in the JSON / info.txt —
they must never be published on the sites (no Amazon Creator API).
Amazon images in the zip are AI-reference material only and must
not be hosted. A block page stops the run; a failed dp page skips
that ASIN with a note in `notes.txt`. Gate verdicts (title match +
stock) are recorded per ASIN in `post.json` / `products.csv`.

**Data completeness.** Not every listing has every field (Top
highlights, comparison table, variants and A+ content are often
absent). Each product records `data_completeness` — a `present` /
`missing` list plus an `n/14` score — in `product.json`, in
`post.json` under `data_completeness`, in `info.txt` as a
`== Data completeness ==` section, and in `products.csv` as the
`data_completeness` and `missing_fields` columns. A blank cell is
therefore a documented absence, not a silent bug.

**Human-verification (checkpoint) pages.** Amazon sometimes answers
a dp request with `amazon.com/checkpoint/continue?token=…` ("Check
the box to continue" / "I am human"). That page has no
`#productTitle`, so it used to be misreported as a dead ASIN
(`gate not_found`). It is now detected by page text **and** by URL
(`/checkpoint/`, `/errors/validateCaptcha`) and reported as
`blocked`, with the page text and URL shown in the UI. The checkbox
is **never** clicked — that would be captcha bypass. Turn on
**Show Browser**, solve the check yourself, then re-run.

**Why Post Data hit the checkpoint and Scraper / Video Inputs did
not.** Post Data used to make roughly 4–5× the requests of Video
Inputs for the same ASIN set:

| | dp loads | scroll XHRs | images | ≈ total |
|---|---|---|---|---|
| Video Inputs | 1 | 0 | 8 | ~9 |
| Post Data (before) | 1 | ~10–20 | 24 | ~35–45 |

Four causes, all fixed:

1. **No resume.** Video Inputs reuses ASINs already complete on
   disk; Post Data re-fetched every dp page on every run. Post Data
   now reuses ASINs from the previous zip for the same keyword
   (toggle: **Reuse already-collected ASINs**, on by default). A
   repeat run with an unchanged ASIN set makes **zero** dp requests.
2. **Page scroll.** Only Post Data scrolled, and it jumped straight
   to the bottom, firing every lazy-load XHR at once. It now reads
   down the page slowly: small jittered wheel steps (under one
   viewport each) with 0.8-1.6 s reading pauses, capped at 14 steps
   / 20 s per ASIN, stopping near the bottom.
3. **No readiness wait.** Post Data scraped after a fixed
   `sleep(2.5)` without checking the page was a product page. It now
   waits for `#productTitle` (8 s) like Video Inputs does.
4. **3× the images.** Post Data downloaded up to 24 images per ASIN
   (gallery + description/A+). It now downloads the same 8 gallery
   images as Video Inputs.

Plus a **jittered 2–4 s pause between ASINs** — a fixed interval is
itself a bot signature.

If the checkpoint still appears, the profile/IP is already flagged:
delete the `browser-profile/` folder once (it is recreated on the
next run) and let the run cool down for a few hours.

Tests: `venv\Scripts\python.exe test_run.py --post-data-tests`
(Windows) — parser/zip/CSV/reuse unit tests, no network.

## Tab shortcuts (Scraper / Video Inputs / Auto Collect, 2026-12-16)

Small quality-of-life tools on the other three tabs, matching the
Post Data shortcuts. None of them adds Amazon requests (two of
them remove some).

- **Scraper:** **Clean** beside Copy/Paste/Clear strips
  numbering/bullets, splits comma/semicolon/tab lists into lines
  and dedupes keywords (the count badge warns about duplicates
  before you clean; messy pastes auto-clean; Clear has Undo).
  Results get a search box (title/ASIN/keyword), All / Verify OK /
  Failed / Unverified / Duplicate filter chips and a sort select
  (sales / rating / reviews / price) — all client-side, group
  headers show visible/total while filtering. Each keyword group
  has **→ Video Inputs** (adds the job, first 5 ticked) and
  **→ Post Data** (fills the Collect box with all group ASINs;
  a non-empty Post Data draft needs a second "Replace draft?"
  click). Under the action buttons, a verify summary badge
  (OK / failed / unverified) sits beside **Re-verify failed only**
  (dp-checks just the non-OK ASINs) and **Remove failed**
  (two-step confirm; OK and unverified ASINs stay).
- **Video Inputs:** the Manual box gets the Post Data treatment —
  Copy/Paste/Clean/Clear, live count badge, paste-clean for messy
  lists and Amazon URLs, drag-drop `.txt`/`.csv`, **Ctrl+Enter**
  to Add, and a draft that auto-saves across reload/restart.
  Selected Keywords jobs show an `X/Y selected` badge with
  First 5 / All / None buttons; adding a keyword that is already
  selected **merges** its new ASINs into the existing job
  (existing ticks preserved, new ASINs ticked only up to 5
  selected in total) instead of duplicating the job, and a
  warning banner lists ASINs ticked in more than one keyword.
  A summary line above Download shows
  `N keywords · M ASINs selected · gate ON/OFF` with an amber
  warning for jobs under 5 selected (never blocks). The Download
  Log gets Copy Log / Clear Log, All / Failed / Incomplete
  filters, an elapsed timer, a highlighted current ASIN and a
  completion toast. The zip list gets search (filename / keyword
  / channel), All / On Drive / Not on Drive / Incomplete filters,
  a total-size badge and per-zip copy-filename.
- **Auto Collect & Drive:** the schedule line adds a human
  countdown to the next run (`in 6h 12m`). A **Last Run Report**
  card shows each channel's recorded summary counts (collected /
  replacements / manual-needed / blocked / not attempted / total)
  with **Copy report** and a **Download JSON** link for the
  newest local `auto-reports/` report. Each channel row has a
  **Test connection** button: a read-only Drive check (queue +
  zip folder listing, GET only — no Amazon, no writes, no folder
  creation), refused while a run is in flight, with the result
  shown inline (`✓ Tested HH:MM …`). The Drive card shows an
  upload-queue summary (uploading / queued / failed) with
  **Retry all failed** and **Cancel all**.
- **Every tab:** a small green dot on the tab button (desktop and
  mobile) shows which tab has a job running — scraping/verifying,
  downloading, Post Data collect/verify, or Auto Collect / Drive
  uploads. The dot slot is always reserved, so the tab bar never
  shifts.

Tests: `venv\Scripts\python.exe test_run.py --tabs-tests`
(Windows) — verify-scope, remove-failed, clear-log, manual draft,
report-download safety, mocked read-only Drive test and JS logic
harness, no network.

## Privacy — what it does NOT do

- **No Amazon login, no purchases.** The scraper never signs in to
  Amazon and never touches cart or checkout.
- **No captcha bypass.** It does not solve captchas, does not use
  stealth / evasion plugins, proxies or rotation. If Amazon shows a
  block page **or a human-verification checkpoint page** ("Check the
  box to continue" / "I am human"), the run **stops** and records the
  exact page text and URL. The checkbox is never clicked.
- **No data leaves your computer.** Keywords, settings and results
  stay local (settings in `settings.json`, collected results in
  `results.json`). Nothing is sent to any server.

## Limitations — read this first

- **Amazon may block automated access.** Amazon repeatedly refuses
  automated / AI-agent access from some networks ("Access restricted",
  403, captchas, or no response at all). This is the biggest
  limitation of the software, and it is not something the software
  can fix — it is Amazon's side refusing the connection.
  - **Honest test result (1 December 2026):** on the Linux VM where
    this software was built, a live test with _Sourdough Starter
    Kit_, _Salsa Bowl Set_ and _Turkey Baster_ (5 ASINs each,
    defaults) collected **0 ASINs**. Playwright Chromium could not
    reach Amazon at all: `net::ERR_TUNNEL_CONNECTION_FAILED`, and
    `curl` to amazon.com returned **503** through that VM's egress
    proxy while google.com returned **200**. The software never
    received an Amazon page, block page or captcha to react to.
  - On a normal home Windows PC — where Amazon sees an ordinary
    household network — the same software has a much better chance.
    That is how the companion Tube Pro tool is used. Try it there
    before concluding it does not work.
- **Amazon DOM dependency.** Parsing reads Amazon's search-results
  markup (`div[data-component-type="s-search-result"]` and related
  selectors). If Amazon changes its page layout, parsing can break
  or return fewer fields until the selectors are updated.
- **Relevance rules are footwear-first, kitchen-second.** See "How
  the relevance engine works" above — accessory and gender rules
  are tuned for shoes, kitchen rules for kitchen keywords; other
  categories rely mainly on token matching. All relevance rules are
  title-based, not a guarantee — verify ASINs before publishing.
- **Search pages only.** The scraper works from Amazon search result
  pages (`amazon.com` only). It does not scrape product detail pages,
  bestseller lists, or other marketplaces.


## Job queue

Only one Amazon job (Scraper / Verify ASINs / Video Inputs
download / Auto Collect) runs at a time — they share one browser
profile. Starting a job while another runs no longer fails: the
job is queued and starts by itself when the current job finishes.
The strip under the header shows the running job and the queue on
every tab; each queued job can be removed with its ✕ button.
**Stop** also pauses the queue (queued jobs wait for **Resume
queue** instead of firing into a possible Amazon block). The
nightly Auto Collect run queues the same way when the PC is busy
at 23:30. The queue is kept in memory — restarting the app
clears it (the nightly schedule itself is unaffected).

## Auto Collect (Phase A)

The Video Inputs tab's **Auto Collect** card runs the whole
collect step hands-off per channel:

1. Each channel reads its keyword queue from its own Drive
   "Collect Queue" folder (JSON: `{"channel", "date",
   "keywords": [{"keyword", "type"}]}`; a local
   `collect-queue/<channel-id>/` drop folder works too).
2. Per keyword it searches, relevance-ranks candidates and
   gate-fills 5 dp-verified ASINs — a failed ASIN is replaced
   automatically from further candidates or a second search,
   and every replacement is flagged in the report.
3. The Video Inputs zip is built into `outputs/<channel-id>/`
   and uploaded to that channel's Drive zip folder.
4. A `collect-report-<date>.json` lands back in the queue folder
   (local copy in `auto-reports/`).

Channels live in settings (`channels`): Smart Picks (kitchen,
existing Drive projects) is enabled by default; Neat Habitat
(home-organization) ships disabled and unconnected until its
own Google account project is Connected (Phase D). A keyword
that cannot reach 5 gate-ok ASINs ends "manual-needed" (no
upload, retried once next run); an Amazon block page stops the
run. **Run Auto Collect Now** runs the same flow by hand at any
time; the nightly scheduler below runs it for you.

**Terminal + UI log (2026-12-17):** every stage prints a
timestamped `[HH:MM:SS]` line in the run.bat terminal (app
start, channel ON/OFF scope, queue fetch counts, duplicate-guard
skips, per-keyword search/result with the manual-needed reason,
zip ready, Drive upload queued/done/failed, run end). The same
Auto Collect lines appear in the **Auto Collect Log** box in the
Auto Collect & Drive tab, and per-keyword progress rows show in
the Video Inputs Download Log during a run. "Max keywords per
run" is **per channel** (~2–4 min per keyword — cap 100 on two
channels can take most of a day); the card shows the run scope
and rough ETA before you press Run — the scope line updates
immediately when you edit the cap, and the queued badges
refresh from Drive when you open the tab. Only ON channels
run, manually or nightly. If a keyword ends manual-needed
after download, the log/report note carries the real download
error or the skipped ASINs with reasons (not just "no zip").
The scope ETA is a range in the right unit (6 keywords ≈
~12–24 min), and the schedule line names who started a live
run ("Manual run in progress..." vs scheduled).

**Zero-candidate retry (2026-12-18):** when a keyword's search
examines 0 candidates (the search-stage relevance filter
rejected every card — long-tail organizer keywords), gate-fill
retries once with a shortened query (the trailing "for ..."
context dropped) and no search-stage relevance filter.
Score-1 cards may then reach the dp gate, which stays the
strict judge; accessory/consumable cards stay out. The log and
report notes show the retry and candidate counts. Uploaded
zips carry an on-Drive flag from the upload registry (size +
mtime match), so the ✓ Drive badge and On Drive filter agree
after upload, rescan, or restart.

## Auto Collect scheduler (Phase B)

The Auto Collect card's schedule controls start one run every
night by themselves:

- **Run automatically every night** (on by default) + **Nightly
  run time** (default 21:30). The time is the **PC's local
  time** — the scheduler follows the Windows clock, so keep
  the PC timezone correct.
- The run fires inside a 2-hour window (21:30–23:30 by
  default). If a scrape, verify, download or Drive upload is
  busy at run time, the scheduler waits and retries every
  minute until the window ends. Still busy at window end → the
  night is marked **missed** in the card (no late-night retry).
- **Catch up on start** (on by default): if the PC or app was
  off at run time, one catch-up run fires shortly after the
  app next starts — even the next morning, it still owes last
  night's queue. A run that hits an Amazon block page does
  **not** auto-retry that night; the report flags it.
- **Stop** cancels a scheduled run exactly like a manual one.
- The card always shows the honest state: next run, waiting,
  catch-up, missed, or done, plus the last scheduled run.

### Start with Windows + wake from sleep

The scheduler only runs while the app is open. Two Task
Scheduler tasks keep it that way. They are **optional helpers,
not a requirement**: without them, keep the app open at the
run time, or the catch-up run collects the queue the next
time the app starts (nothing is lost — the queue file waits
in Drive).

1. Double-click **`install-autostart.bat`** once. Creating the
   tasks needs administrator permission on most PCs, so the
   installer asks Windows for it — click **Yes** on the
   permission prompt (without it, `schtasks` fails with
   "Access is denied"). It creates **ASIN Scraper Wake**
   (daily 21:25, five minutes before the run, with "Wake the
   computer to run this task") and removes the old logon
   autostart task if present: the scraper starts by itself
   once a day only — never at logon, and a missed wake does
   not fire when the laptop is switched on later. A missed
   night stays missed; collect leftover queue with a manual
   **Run Auto Collect Now**. If your run time is not 21:30,
   pass the wake time: `install-autostart.bat 22:55` for a
   23:00 run. Re-running the installer safely replaces the
   task. If the installer still cannot create it, it prints
   the manual Task Scheduler steps.
2. Allow wake timers in Windows power settings:
   **Settings → System → Power & battery → Additional power
   settings → Change plan settings → Change advanced power
   settings → Sleep → Allow wake timers → Enable** (on
   Windows 10 the same dialog lives under Control Panel →
   Power Options).
3. Verify: set the card's run time a few minutes ahead, put
   the PC to **sleep** (not shutdown), and wait — the PC
   should wake, the app should be running minimized, and the
   run should fire at the set time. `powercfg /lastwake` in a
   terminal shows what woke the PC last.

Wake timers wake a **sleeping** PC; a fully shut-down PC stays
off (some BIOSes offer an RTC power-on option). To remove the
tasks, run **`uninstall-autostart.bat`** — the nightly
schedule keeps working whenever the app is open.

While work is in flight — a scrape, a download, an upload, or
an Auto Collect run — the app asks Windows to stay awake, so
an idle sleep timer (which counts from your last mouse or
keyboard input, not from app activity) cannot put the PC to
sleep in the middle of a long run. The hold starts 10 minutes
before a scheduled run (covering the gap between the wake
task and the run) and releases as soon as the work ends; the
PC then sleeps on its normal timer. Your sleep settings need
no change.

## Project structure

```
amazon-asin-scraper-software/
├── app.py             # Flask UI + API (start/stop/state/csv/copy/delete/clear)
├── scraper.py         # Core: Playwright driver, relevance engine, ranking, CSV
├── auto_collect.py    # Auto Collect logic: queues, gate-fill, registry, reports
├── post_data.py       # Post Data (blog) dp extraction + zip builder
├── drive_upload.py    # Google Drive API upload (primary/standby, per-channel)
├── test_run.py        # Headless CLI test runner (writes test_result.json)
├── templates/
│   └── index.html     # Web UI (dark theme, mirrors the extension popup)
├── static/
│   └── favicon.png    # Browser tab icon (magnifier on orange)
├── requirements.txt   # flask, playwright
├── run.bat            # Windows launcher: venv + deps + Chromium + start
├── install-autostart.bat    # Windows: logon autostart + 21:25 wake tasks
├── uninstall-autostart.bat  # Windows: remove those two tasks
├── run.sh             # Linux/Mac launcher: venv + deps + Chromium + start
├── .gitignore         # venv/, __pycache__/, settings.json, test outputs
└── README.md
```

Total: ~2,000 lines of Python plus the single-page UI. No other
dependencies, no build step — edit a file, restart the app, and the
change is live.

## Version history

- **v1.3** — Standalone port of the Chrome extension v1.4:
  background-thread scraping, relevance engine with gender /
  accessory / negative-keyword rules, sponsored filtering, sales-based
  ranking, CSV + combo-row export, dark UI, saved settings.
- **Kitchen Relevance (1 Dec 2026)** — new "Kitchen Relevance"
  toggle (ON by default): material / product-type / size matching
  for kitchen keywords, skillet ↔ frying pan synonyms, kitchen
  accessory exclusion, 19 unit tests
  (`test_run.py --relevance-tests`).
- **Persistence (1 Dec 2026)** — settings auto-save on change
  (`settings.json`); collected results saved to `results.json` after
  each keyword and restored on reload/restart.
- **Favicon, fast start, thin scrollbar (1 Dec 2026)** — magnifier
  favicon (`static/favicon.png`); launchers auto-open the app tab and
  skip already-installed dependencies (`--setup` forces reinstall);
  the page scrollbar is the same thin 4px style as the collected
  ASIN list.
- **dp Verify + duplicate alert (1 Dec 2026)** — **Verify ASINs**
  button dp-checks every collected ASIN (live title vs keyword,
  stock, price) with ✓/✕/⚠ badges, a `dp Verify` CSV column, and a
  duplicate-ASIN warning banner; 9 unit tests
  (`test_run.py --verify-tests`).
- **Auto Collect Phase A (6 Dec 2026)** — per-channel keyword
  queues from Drive, gate-fill with automatic ASIN replacement
  (flagged in the report), channel-routed zip upload, run
  reports; 26 tests (`test_run.py --auto-collect-tests`).
- **Auto Collect scheduler Phase B (6 Dec 2026)** — nightly
  21:30 PC-local run with a 2-hour busy window, catch-up on
  start, honest missed marking, Windows autostart + wake
  tasks (`install-autostart.bat`); 20 tests
  (`test_run.py --scheduler-tests`).

---

_Built for affiliate research — collect ASINs, verify them before
publishing, and let the content pipeline do the rest._

## Anti-block update (2026-12-16)
Verify runs headed by default (`verifyShowBrowser` setting, default
true), with a homepage warmup (dwell + mouse movement) before the
first dp page, a small mouse/scroll dwell on each dp page, and a
6-12s jittered gap between verify ASINs (collect pacing unchanged).
Browser UA is now Windows Chrome (was Linux Chrome/126, a platform
mismatch on Windows). If Amazon still blocks at the first ASIN, the
saved profile is likely flagged: stop the app, rename
`browser-profile` to `browser-profile-old`, restart, and let the
first run re-set the New York 10001 location on the fresh profile.
