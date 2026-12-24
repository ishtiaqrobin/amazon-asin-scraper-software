"""Headless test runner: run a scrape without the web UI.

Usage:
  venv/bin/python test_run.py "Sourdough Starter Kit" "Salsa Bowl Set" "Turkey Baster"
Writes test_result.json and (on success) amazon_products_data.csv next to this file.
Exit code 0 only if at least one ASIN was collected; 2 if Amazon blocked us;
1 on any other error. Never invents ASINs.

Relevance unit tests (no network — pure check_relevance() cases):
  venv/bin/python test_run.py --relevance-tests
Exit code 0 only if every case passes.
"""
import json
import os
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import auto_collect as ac  # noqa: E402
import post_data as pd  # noqa: E402
import drive_upload  # noqa: E402
from drive_upload import DriveError, DriveUploader  # noqa: E402
from scraper import (  # noqa: E402
    Scraper, build_csv, build_info_txt, build_products_json,
    build_youtube_draft, check_relevance, gate_decision,
    clean_info_sections, copy_text, find_duplicate_asins, pick_image_urls,
    pick_video_url, slugify, verdict_from_dp,
    is_blocked_or_checkpoint, is_checkpoint_url)

BASE = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------------------
# Relevance unit tests (no network). Each case is:
#   (keyword, title, check_relevance kwargs, expected_valid, label)
# Most kitchen cases use strict_relevance=False so the kitchen engine is
# the deciding factor; the synonym case uses strict_relevance=True on
# purpose, and the last two are old-engine regressions.
# ---------------------------------------------------------------------------
RELEVANCE_CASES = [
    ("cast iron skillet", "Lodge Cast Iron Skillet 12 Inch",
     {"strict_relevance": False}, True, "material match pass"),
    ("cast iron skillet", "Stainless Steel Frying Pan 12 Inch",
     {"strict_relevance": False}, False, "material mismatch reject"),
    ("cast iron skillet", "Lodge Skillet 12 Inch Pre-Seasoned",
     {"strict_relevance": False}, True, "no material in title pass"),
    ("chef knife set", "Knife Sharpener 3-Stage Professional",
     {"strict_relevance": False}, False, "knife set vs sharpener reject"),
    ("skillet", "Stainless Steel Frying Pan 12 Inch",
     {"strict_relevance": True}, True, "skillet vs frying pan synonym pass"),
    ("frying pan", "Cast Iron Skillet 12 Inch",
     {"strict_relevance": True}, True, "frying pan vs skillet synonym pass"),
    ("stock pot", "Glass Lid for Stock Pot",
     {"strict_relevance": False}, False, "pot vs lid reject"),
    ("glass pitcher", "Stainless Steel Pitcher 2 Quart",
     {"strict_relevance": False}, False, "pitcher material mismatch reject"),
    ("12 inch skillet", "10 Inch Skillet Set of 12 Pieces",
     {"strict_relevance": True}, False, "capacity mismatch reject"),
    ("cast iron skillet", "Lodge Cast Iron Skillet 10 Inch",
     {"strict_relevance": False}, True, "capacity absent pass"),
    ("dutch oven", "Replacement Lid Knob for Dutch Oven",
     {"strict_relevance": False}, False, "accessory (replacement part) reject"),
    ("cast iron skillet", "Stainless Steel Frying Pan 12 Inch",
     {"strict_relevance": False, "kitchen_relevance": False}, True,
     "kitchen flag OFF behaves like the old engine"),
    ("cast iron skillet", "Lodge Cast Iron Skillet with Silicone Handle",
     {"strict_relevance": False}, True,
     "secondary material after type word passes"),
    ("spice rack", "Spice Rack Organizer for Kitchen",
     {"strict_relevance": False}, True, "holder/organizer not excluded"),
    ("stainless steel thermos", "Glass Thermos Bottle",
     {"strict_relevance": False}, False, "material mismatch thermos reject"),
    ("4-pack silicone spatula", "Silicone Spatula 6-Pack",
     {"strict_relevance": False}, False, "pack count mismatch reject"),
    ("2 quart saucepan", "Stainless Steel Saucepan 2 Quart",
     {"strict_relevance": False}, True, "capacity match pass"),
    ("walking shoes for men", "Men's Walking Shoes",
     {}, True, "shoe regression pass"),
    ("walking shoes for men", "Women's Running Shoes",
     {}, False, "shoe regression gender reject"),
    # --- Dec 2026 relevance-fix regressions (real collection failures) ---
    ("Egg Bite Maker", "Dash Rapid Egg Cooker, Hard Boiled & Poached, Black",
     {}, False, "egg cooker is not an egg bite maker"),
    ("Egg Bite Maker", "Hamilton Beach Breakfast Sandwich Maker with Egg Cooker Ring",
     {}, False, "sandwich maker is not an egg bite maker"),
    ("Cake Pop Maker", "Dash Fresh Pop Popcorn Maker, Electric Hot Air Popper",
     {}, False, "popcorn does not satisfy pop"),
    ("Cake Pop Maker", "Babycakes Mini Cake Pop Maker Machine & Mold",
     {}, True, "real cake pop maker passes"),
    ("Cake Pop Maker", "2 Pack Cake Pop Stand with Sticks Kit",
     {}, False, "cake pop stand is an accessory"),
    ("Tagine", "Sadaf Ras El Hanout Seasoning - Moroccan Blend of Spices for Tagine",
     {}, False, "spice blend is not a tagine"),
    ("Tagine", "Mina Tagine Golden Ginger Saffron Cooking Sauce",
     {}, False, "sauce is not a tagine"),
    ("Tagine", "Kook Moroccan Tagine, Enameled Cast Iron Cooking Pot, 3.3 Qt",
     {}, True, "real tagine pot passes"),
    ("Kamado Grill", "Kamado Joe Pure Paraffin Wax Cube Fire Starters for Grill",
     {}, False, "fire starters are not a kamado grill"),
    ("Kamado Grill", "Char-Griller AKORN 20-Inch Kamado Charcoal Grill and Smoker",
     {}, True, "real kamado grill passes"),
    ("Sugar Bowl", "OXO Good Grips Sugar Dispenser",
     {}, False, "dispenser is not a sugar bowl"),
    ("Sugar Bowl", "Glass Sugar Bowl with Lid, 8 oz",
     {}, True, "real sugar bowl passes"),
    ("Churro Maker", "3Pcs Churro Piping Bags and Tips Set, Stainless Steel Icing Tips",
     {}, False, "piping bags are not a churro maker"),
    ("Creamer Pitcher", "Milk Frothing Pitcher, 600ml Stainless Steel",
     {}, True, "frothing pitcher satisfies creamer pitcher"),
    ("Broiler Pan", "GoodCook Nonstick Baking Sheet Set, 3-Piece",
     {}, False, "baking sheet is not a broiler pan"),
    ("Cake Turntable", "Kootek 158 Cake Decorating Kit Baking Supplies",
     {}, False, "decorating kit is not a turntable"),
    ("Turkey Fryer", "RAPICCA BBQ Grill Gloves for Men, Heat Resistant",
     {}, False, "gloves are not a turkey fryer"),
    ("Slushie Maker", "Ninja CREAMi 7-in-1 Ice Cream Maker",
     {}, False, "ice cream maker is not a slushie maker"),
    ("Pizzelle Maker", "Cuisinart Waffle Maker, 5-Setting Browning Control",
     {}, False, "waffle maker is not a pizzelle maker"),
    ("Tagine", "Titanium Pans for Cooking | 8 Pcs Titanium Hammered Pro frying Pans with Lid | Non-Toxic Tagine | PFAS Free Cookware",
     {}, False, "keyword buried in title tail reject"),
]


def run_relevance_tests():
    """Run RELEVANCE_CASES against check_relevance(). Returns exit code."""
    passed = 0
    for i, (keyword, title, kwargs, expected, label) in enumerate(
            RELEVANCE_CASES, 1):
        valid, reason = check_relevance(keyword, title, **kwargs)
        ok = valid == expected
        passed += ok
        status = "PASS" if ok else "FAIL"
        detail = "" if ok else (f" (got valid={valid}, reason={reason!r})")
        print(f"[{i:02d}] {status} {label}: {keyword!r} vs {title!r}{detail}")
    total = len(RELEVANCE_CASES)
    print(f"RELEVANCE TESTS: {passed}/{total} passed")
    return 0 if passed == total else 1


# ---------------------------------------------------------------------------
# Verify unit tests (no network): verdict_from_dp() fixtures + duplicate
# detection. Each verdict case is (label, kwargs, expected_status).
# ---------------------------------------------------------------------------
VERIFY_CASES = [
    ("ok with price",
     {"keyword": "yogurt maker",
      "dp_title": "Euro Cuisine YMX650 Automatic Digital Yogurt Maker",
      "body_text": "In Stock. Price $49.99. Add to Cart."},
     "ok"),
    ("mismatch earbuds in yogurt slot",
     {"keyword": "yogurt maker",
      "dp_title": "Premium Wireless Earbuds with Charging Case",
      "body_text": "In Stock. $29.99"},
     "mismatch"),
    ("unavailable",
     {"keyword": "cast iron skillet",
      "dp_title": "Lodge Cast Iron Skillet 12 Inch",
      "body_text": "Currently unavailable. We don't know when or if "
                   "this item will be back in stock."},
     "unavailable"),
    ("no featured offers",
     {"keyword": "cast iron skillet",
      "dp_title": "Lodge Cast Iron Skillet 12 Inch",
      "body_text": "No featured offers available"},
     "unavailable"),
    ("dead ASIN no title",
     {"keyword": "yogurt maker", "dp_title": "",
      "body_text": "Page not found"},
     "not_found"),
    ("block page",
     {"keyword": "yogurt maker",
      "dp_title": "Euro Cuisine YMX650 Yogurt Maker",
      "body_text": "Access restricted. Unauthorized AI agent access "
                   "violates the Conditions of Use."},
     "blocked"),
    # 2026-12-14 live bug: the "Check the box to continue" / "I am
    # human" checkpoint page has no #productTitle, so it was reported
    # as a dead ASIN (not_found) instead of blocked.
    ("human checkpoint page (text only)",
     {"keyword": "yogurt maker", "dp_title": "",
      "body_text": "Amazon\nCheck the box to continue.\nI am human\n"
                   "Continue shopping"},
     "blocked"),
    ("human checkpoint page (url only)",
     {"keyword": "yogurt maker", "dp_title": "",
      "body_text": "",
      "page_url": "https://www.amazon.com/checkpoint/continue?token=v1.abc"},
     "blocked"),
    # 2026-12-16 false positive: normal dp page, title + In Stock
    # extracted, footer mentions automated access -> ok, not blocked.
    ("footer automated access with title+stock",
     {"keyword": "roborock qrevo curv",
      "dp_title": "roborock Qrevo Curv Robot Vacuum and Mop",
      "body_text": "In Stock. Add to Cart. Conditions of Use: "
                   "automated access to Amazon data is prohibited.",
      "dp_availability": "In Stock"},
     "ok"),
    ("block page no title",
     {"keyword": "yogurt maker", "dp_title": "",
      "body_text": "Access restricted. Automated access."},
     "blocked"),
    ("checkpoint url with title",
     {"keyword": "yogurt maker",
      "dp_title": "Euro Cuisine YMX650 Yogurt Maker",
      "body_text": "In Stock",
      "page_url": "https://www.amazon.com/checkpoint/continue"},
     "blocked"),
    ("captcha url only",
     {"keyword": "yogurt maker", "dp_title": "",
      "body_text": "",
      "page_url": "https://www.amazon.com/errors/validateCaptcha"},
     "blocked"),
]


def run_verify_tests():
    passed = 0
    for i, (label, kwargs, expected) in enumerate(VERIFY_CASES, 1):
        verdict = verdict_from_dp(**kwargs)
        ok = verdict["status"] == expected
        passed += ok
        detail = "" if ok else f" (got {verdict!r})"
        print(f"[{i:02d}] {'PASS' if ok else 'FAIL'} {label}{detail}")
    # Price comes from DP_JS candidates, never from a whole-page $ hunt
    # (2026-12-03 live bug: $34.99 badge on a $276.21 machine).
    base = dict(VERIFY_CASES[0][1])
    n = len(VERIFY_CASES)
    v = verdict_from_dp(**base, dp_price_candidates=[
        {"text": "$49.99", "kind": "main"}])
    ok = v["price"] == "$49.99"
    passed += ok
    print(f"[{n+1:02d}] {'PASS' if ok else 'FAIL'} main price picked ({v['price']!r})")
    v = verdict_from_dp(**base, dp_price_candidates=[
        {"text": "$138.11", "kind": "unit"},
        {"text": "$349.99", "kind": "list"},
        {"text": "$276.21", "kind": "main"}])
    ok = v["price"] == "$276.21"
    passed += ok
    print(f"[{n+2:02d}] {'PASS' if ok else 'FAIL'} deal price beats list/unit ({v['price']!r})")
    v = verdict_from_dp(**base, dp_price_candidates=[
        {"text": "$349.99", "kind": "list"},
        {"text": "$138.11", "kind": "unit"}])
    ok = v["price"] == ""
    passed += ok
    print(f"[{n+3:02d}] {'PASS' if ok else 'FAIL'} no main price -> empty, no guess ({v['price']!r})")
    v = verdict_from_dp(**base, dp_price_candidates=[])
    ok = v["price"] == ""
    passed += ok
    print(f"[{n+4:02d}] {'PASS' if ok else 'FAIL'} body $ amounts ignored ({v['price']!r})")
    # Checkpoint detection helpers (2026-12-14).
    ok = is_checkpoint_url(
        "https://www.amazon.com/checkpoint/continue?token=v1.abc")
    passed += ok
    print(f"[{n+5:02d}] {'PASS' if ok else 'FAIL'} checkpoint URL detected")
    ok = not is_checkpoint_url("https://www.amazon.com/dp/B0GXF7ZQPY")
    passed += ok
    print(f"[{n+6:02d}] {'PASS' if ok else 'FAIL'} normal dp URL not a checkpoint")
    ok = is_blocked_or_checkpoint("Check the box to continue", "")
    passed += ok
    print(f"[{n+7:02d}] {'PASS' if ok else 'FAIL'} checkpoint text detected")
    ok = not is_blocked_or_checkpoint(
        "In Stock. Add to Cart.", "https://www.amazon.com/dp/B0GXF7ZQPY")
    passed += ok
    print(f"[{n+8:02d}] {'PASS' if ok else 'FAIL'} normal dp page not blocked")
    # Duplicate detection across keyword groups.
    fixture = [
        {"keyword": "juicer machine",
         "items": [{"asin": "B0BR8HZL9V"}, {"asin": "B00CIU92S6"}]},
        {"keyword": "citrus juicer",
         "items": [{"asin": "B0BR8HZL9V"}, {"asin": "B07S65293D"}]},
        {"keyword": "blender", "items": [{"asin": "B07S65293D"}]},
    ]
    dups = find_duplicate_asins(fixture)
    ok = dups == {"B0BR8HZL9V": ["citrus juicer", "juicer machine"],
                  "B07S65293D": ["blender", "citrus juicer"]}
    passed += ok
    print(f"[{n+9:02d}] {'PASS' if ok else 'FAIL'} duplicate ASINs found ({dups!r})")
    ok = find_duplicate_asins([]) == {}
    passed += ok
    print(f"[{n+10:02d}] {'PASS' if ok else 'FAIL'} no duplicates in empty results")
    total = len(VERIFY_CASES) + 10
    print(f"VERIFY TESTS: {passed}/{total} passed")
    return 0 if passed == total else 1



# ---------------------------------------------------------------------------
# Video Inputs tests: pure helpers + an end-to-end fixture run (local HTTP
# server serving Amazon-shaped dp pages and media; no Amazon network).
# ---------------------------------------------------------------------------
FIXTURE_DP_FULL = """<!DOCTYPE html><html><body>
<span id="productTitle">  150Pcs Air Fryer Liners Disposable 8 Inch Square  </span>
<div id="feature-bullets"><ul>
<li><span class="a-list-item">Healthy Materials: natural wood pulp, BPA-free, withstands 428F</span></li>
<li><span class="a-list-item">No Complex Cleaning: keeps the basket clean</span></li>
<li><span class="a-list-item">125 pieces in a see-thru package</span></li>
</ul></div>
<div id="imageBlock"><img data-a-dynamic-image='{"{base}/img1.jpg":[1500,1500]}'></div>
<div id="productDetails_feature_div">
<h3>Measurements</h3>
<table>
<tr><th>Sheet Count</th><td>150</td></tr>
<tr><th>Item Dimensions L x W</th><td>8"L x 8"W</td></tr>
</table>
<h3>Additional details</h3>
<table>
<tr><th>Material Type</th><td>Wood Pulp</td></tr>
<tr><th>Customer Reviews</th><td>4.6 out of 5 stars</td></tr>
<tr><th>Color</th><td>Natural</td></tr>
</table>
</div>
<script>
var data = {"colorImages":{"initial":[
 {"hiRes":"{base}/img1.jpg","large":"{base}/img1_large.jpg"},
 {"hiRes":"{base}/img2.jpg","large":"{base}/img2_large.jpg"},
 {"hiRes":"{base}/img3.jpg","large":"{base}/img3_large.jpg"}]},
 "videoURL":"{base}/clip.mp4"};
</script>
</body></html>"""

FIXTURE_DP_BULLETS = """<!DOCTYPE html><html><body>
<span id="productTitle">Round Liners 100 Count</span>
<div id="feature-bullets"><ul>
<li><span class="a-list-item">Round shape for Ninja AF101</span></li>
</ul></div>
<div id="detailBullets_feature_div"><ul>
<li><span>Brand</span><span>Acme</span></li>
<li><span>Material</span><span>Parchment</span></li>
</ul></div>
<script>var d = {"hiRes":"{base}/img9.jpg"};</script>
</body></html>"""


FIXTURE_DP_UNAVAILABLE = """<!DOCTYPE html><html><body>
<span id="productTitle">Fixture Liners Disposable 100 Count</span>
<div id="availability"><span>Currently unavailable. We don't know when or if this item will be back in stock.</span></div>
<div id="feature-bullets"><ul>
<li><span class="a-list-item">Disposable liners for easy cleanup</span></li>
</ul></div>
<script>var d = {"hiRes":"{base}/img9.jpg"};</script>
</body></html>"""


def _fixture_server():
    import http.server
    import socketserver

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            hits = getattr(self.server, "hits", None)
            if hits is not None:
                hits[self.path] = hits.get(self.path, 0) + 1
            base = f"http://127.0.0.1:{self.server.server_address[1]}"
            if self.path.startswith("/dp/B0TEST0001"):
                body = FIXTURE_DP_FULL.replace("{base}", base).encode()
                ctype = "text/html"
            elif self.path.startswith("/dp/B0TEST0003"):
                body = FIXTURE_DP_UNAVAILABLE.replace("{base}", base).encode()
                ctype = "text/html"
            elif self.path.startswith("/dp/B0TEST0002"):
                body = FIXTURE_DP_BULLETS.replace("{base}", base).encode()
                ctype = "text/html"
            elif self.path.endswith(".jpg"):
                body = b"\xff\xd8\xff" + b"x" * 4096
                ctype = "image/jpeg"
            elif self.path.endswith(".mp4"):
                body = b"\x00\x00\x00\x18ftypmp42" + b"v" * 8192
                ctype = "video/mp4"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    srv.hits = {}
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def run_inputs_tests():
    import shutil
    import zipfile

    passed = total = 0

    def check(label, ok, detail=""):
        nonlocal passed, total
        total += 1
        passed += bool(ok)
        print(f"[{total:02d}] {'PASS' if ok else 'FAIL'} {label}"
              f"{'' if ok else ' ' + detail}")

    check("slugify", slugify("Air Fryer Paper Liners") ==
          "air-fryer-paper-liners")
    check("slugify fallback", slugify("!!!") == "keyword")
    imgs = pick_image_urls([
        "https://a/61X._AC_SL1500_.jpg", "https://a/61X._SX679_.jpg",
        "https://a/62Y._SS40_.jpg", "https://a/63Z._AC_SL1500_.jpg"])
    check("images dedupe+thumb drop",
          imgs == ["https://a/61X._AC_SL1500_.jpg",
                   "https://a/63Z._AC_SL1500_.jpg"], repr(imgs))
    check("video mp4 res pick",
          pick_video_url(["https://v/a_480.mp4", "https://v/a_720.mp4"]) ==
          "https://v/a_720.mp4")
    check("video hls derive",
          pick_video_url(["https://v/x/default.jobtemplate.hls.m3u8"]) ==
          "https://v/x/default.jobtemplate.mp4.720.mp4")
    check("video none", pick_video_url([]) is None)
    secs = clean_info_sections([{"heading": "Measurements", "rows": [
        ["Sheet Count", "150"], ["Sheet Count", "150"],
        ["Customer Reviews", "4.6"], ["Empty", ""]]}])
    check("info clean", secs == [{"heading": "Measurements",
                                  "rows": [["Sheet Count", "150"]]}],
          repr(secs))
    txt = build_info_txt("Test Keyword", [{
        "asin": "B0TEST0001", "title": "T", "about": ["b1"],
        "info_sections": secs}])
    check("info.txt format",
          "Keyword: Test Keyword" in txt and "ASIN: B0TEST0001" in txt
          and "- b1" in txt and "Sheet Count\t150" in txt
          and "Price (optional, with date):\n" in txt, txt[:200])

    check("gate ok allows", gate_decision("ok") == (True, ""))
    check("gate unavailable blocks", gate_decision("unavailable")[0] is False)
    check("gate override allows",
          gate_decision("mismatch", override=True)[0] is True)
    pj = build_products_json("Test Keyword", [{
        "asin": "B0TEST0001", "title": "T", "about": ["b1"],
        "info_sections": secs, "images": ["B0TEST0001_img_0.jpg"],
        "video": True, "verify": {"status": "ok", "price": "$9.99"}}])
    check("products.json shape",
          pj["keyword"] == "Test Keyword"
          and pj["products"][0]["specs"] == {"Sheet Count": "150"}
          and pj["products"][0]["verify"]["status"] == "ok"
          and pj["products"][0]["images"] == ["B0TEST0001_img_0.jpg"],
          repr(pj))
    yd = build_youtube_draft("Test Keyword", [{"asin": "B0TEST0001", "title": "T"}])
    check("youtube-draft shape",
          yd["chapters"] is None and "test keyword" in yd["tags"]
          and yd["products"][0]["asin"] == "B0TEST0001", repr(yd))

    # End-to-end fixture run against the local server.
    srv = _fixture_server()
    port = srv.server_address[1]
    outputs = os.path.join(BASE, "outputs")
    slug_dir = os.path.join(outputs, "fixture-liners")
    zip_path = os.path.join(outputs, "fixture-liners.zip")
    for path in (slug_dir, zip_path):
        if os.path.isdir(path):
            shutil.rmtree(path)
        elif os.path.exists(path):
            os.remove(path)
    state = {"status": "", "error": None, "block_text": None,
             "block_url": None}
    scraper = Scraper(state, threading.Lock())
    scraper.download_inputs({
        "jobs": [{"keyword": "Fixture Liners",
                  "asins": ["B0TEST0001", "B0TEST0002"]}],
        "showBrowser": False, "usLocation": False, "verifyGate": False,
        "dp_url_template": f"http://127.0.0.1:{port}/dp/{{asin}}"})
    srv.shutdown()
    check("e2e finished", state.get("isDownloadingInputs") is False,
          repr(state.get("status")))
    check("e2e zip exists", os.path.isfile(zip_path), repr(state))
    names = []
    if os.path.isfile(zip_path):
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            info = zf.read("fixture-liners/info.txt").decode()
        check("e2e zip layout",
              "fixture-liners/B0TEST0001/B0TEST0001_img_0.jpg" in names
              and "fixture-liners/B0TEST0001/B0TEST0001_img_2.jpg" in names
              and "fixture-liners/B0TEST0001/B0TEST0001_video.mp4" in names
              and "fixture-liners/B0TEST0002/B0TEST0002_img_0.jpg" in names,
              repr(names))
        check("e2e info.txt content",
              "150Pcs Air Fryer Liners" in info
              and "Sheet Count\t150" in info
              and "Material Type\tWood Pulp" in info
              and "Customer Reviews" not in info
              and "Brand\tAcme" in info, info[:400])
        check("e2e notes for missing video",
              "fixture-liners/notes.txt" in names, repr(names))
    prog = {p["asin"]: p for p in state.get("inputsProgress") or []}
    check("e2e progress steps",
          prog.get("B0TEST0001", {}).get("steps", {}).get("video") is True
          and prog.get("B0TEST0001", {}).get("steps", {}).get("images") == 3
          and prog.get("B0TEST0002", {}).get("steps", {}).get("info") is True,
          repr(prog))
    # Verify-gate e2e: B0TEST0003 is unavailable -> excluded; override lets it in.
    srv = _fixture_server()
    port = srv.server_address[1]
    for path in (slug_dir, zip_path):
        if os.path.isdir(path):
            shutil.rmtree(path)
        elif os.path.exists(path):
            os.remove(path)
    scraper.download_inputs({
        "jobs": [{"keyword": "Fixture Liners",
                  "asins": ["B0TEST0003"]}],
        "showBrowser": False, "usLocation": False,
        "dp_url_template": f"http://127.0.0.1:{port}/dp/{{asin}}"})
    names = []
    if os.path.isfile(zip_path):
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
    prog = {p["asin"]: p for p in state.get("inputsProgress") or []}
    check("gate excludes unavailable ASIN",
          not any("B0TEST0003" in n for n in names)
          and prog.get("B0TEST0003", {}).get("status") == "skipped",
          repr(names))
    scraper.download_inputs({
        "jobs": [{"keyword": "Fixture Liners",
                  "asins": ["B0TEST0003"]}],
        "showBrowser": False, "usLocation": False,
        "verifyGateOverride": True,
        "dp_url_template": f"http://127.0.0.1:{port}/dp/{{asin}}"})
    srv.shutdown()
    names = []
    pj = {}
    if os.path.isfile(zip_path):
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            if "fixture-liners/products.json" in names:
                pj = json.loads(zf.read("fixture-liners/products.json"))
    check("gate override includes ASIN + products.json",
          any("B0TEST0003_img_0" in n for n in names)
          and pj.get("products", [{}])[0].get("verify", {}).get("status") == "unavailable",
          repr(names))

    # Stop responsiveness: chunked video download + cancel between images.
    class _FakeResp:
        def __init__(self, status, body):
            self.status, self._body = status, body
        def body(self):
            return self._body
    blob = b"v" * 10000
    class _FakeReq:
        def __init__(self, cancel_after=None):
            self.calls, self.cancel_after = 0, cancel_after
        def get(self, url, headers=None, timeout=None):
            self.calls += 1
            if self.cancel_after and self.calls > self.cancel_after:
                scraper.cancelled = True
            rng = (headers or {}).get("Range", "")
            start = int(rng.split("=")[1].split("-")[0]) if rng else 0
            end = int(rng.split("-")[1]) if rng else len(blob) - 1
            if start >= len(blob):
                return _FakeResp(416, b"")
            return _FakeResp(206, blob[start:end + 1])
    class _FakeCtx:
        def __init__(self, req):
            self.request = req
    dest = os.path.join(outputs, "chunk-test.mp4")
    scraper.cancelled = False
    ok = scraper._download_file_chunked(_FakeCtx(_FakeReq()), "http://x/v.mp4",
                                        dest, chunk_size=3000)
    check("chunked download assembles file",
          ok and os.path.getsize(dest) == len(blob))
    scraper.cancelled = False
    ok = scraper._download_file_chunked(
        _FakeCtx(_FakeReq(cancel_after=1)), "http://x/v.mp4", dest,
        chunk_size=3000)
    check("chunked download stops on cancel",
          ok is False and not os.path.exists(dest))
    scraper.cancelled = False

    # Cancel between images: partial product is kept, entry is stopped.
    srv = _fixture_server()
    port = srv.server_address[1]
    for path in (slug_dir, zip_path):
        if os.path.isdir(path):
            shutil.rmtree(path)
        elif os.path.exists(path):
            os.remove(path)
    orig_dl = scraper._download_file
    calls = {"n": 0}
    def _dl_then_cancel(context, url, dest, timeout_ms=60000):
        ok = orig_dl(context, url, dest, timeout_ms=timeout_ms)
        calls["n"] += 1
        if calls["n"] == 1:
            scraper.cancelled = True
        return ok
    scraper._download_file = _dl_then_cancel
    scraper.download_inputs({
        "jobs": [{"keyword": "Fixture Liners", "asins": ["B0TEST0001"]}],
        "showBrowser": False, "usLocation": False, "verifyGate": False,
        "dp_url_template": f"http://127.0.0.1:{port}/dp/{{asin}}"})
    scraper._download_file = orig_dl
    srv.shutdown()
    prog = {p["asin"]: p for p in state.get("inputsProgress") or []}
    names = []
    if os.path.isfile(zip_path):
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
    check("stop mid-images excludes partial product, no zip",
          prog.get("B0TEST0001", {}).get("status") == "stopped"
          and not os.path.isfile(zip_path),
          repr(names))

    # -- Audit-fix regressions (2026-12-05): atomic bundles, resume,
    # load-fail skip, outcome ranks, explicit zip contents. --
    check("slugify capped", len(slugify("a " * 80)) <= 60)
    pj2 = build_products_json("K", [{"asin": "B0TEST0001", "title": "T"}],
                              outcome="partial",
                              expected_asins=["B0TEST0001", "B0TEST0002"],
                              skipped=[{"asin": "B0TEST0002",
                                        "reason": "dp page could not be loaded"}])
    check("products.json outcome fields",
          pj2["complete"] is False and pj2["outcome"] == "partial"
          and pj2["expected_asins"] == ["B0TEST0001", "B0TEST0002"]
          and pj2["included_asins"] == ["B0TEST0001"]
          and pj2["skipped"][0]["asin"] == "B0TEST0002", repr(pj2))
    scraper.cancelled = False
    ok = scraper._download_file_chunked(
        _FakeCtx(_FakeReq()), "http://x/v.mp4", dest, chunk_size=3000)
    check("chunked re-download ok", ok and os.path.getsize(dest) == len(blob))
    class _FailReq:
        def get(self, url, headers=None, timeout=None):
            return _FakeResp(500, b"")
    scraper.cancelled = False
    ok = scraper._download_file_chunked(
        _FakeCtx(_FailReq()), "http://x/v.mp4", dest, chunk_size=3000)
    check("chunked failure removes partial file",
          ok is False and not os.path.exists(dest))

    ready = []
    state2 = {"status": "", "error": None, "block_text": None,
              "block_url": None, "inputsZips": []}
    scraper2 = Scraper(state2, threading.Lock(),
                       on_zip_ready=lambda n, p, c: ready.append((n, c)))
    srv = _fixture_server()
    port = srv.server_address[1]
    for path in (slug_dir, zip_path):
        if os.path.isdir(path):
            shutil.rmtree(path)
        elif os.path.exists(path):
            os.remove(path)
    cfg2 = {"showBrowser": False, "usLocation": False,
            "verifyGate": False,
            "dp_url_template": f"http://127.0.0.1:{port}/dp/{{asin}}"}
    # B0TEST9999 404s (empty body): skipped after retry, run continues.
    scraper2.download_inputs({**cfg2, "jobs": [{
        "keyword": "Fixture Liners",
        "asins": ["B0TEST0001", "B0TEST9999", "B0TEST0002"]}]})
    names, pj3 = [], {}
    if os.path.isfile(zip_path):
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            pj3 = json.loads(zf.read("fixture-liners/products.json"))
    prog = {p["asin"]: p for p in state2.get("inputsProgress") or []}
    check("dp load fail skips ASIN, run continues, partial zip",
          prog.get("B0TEST9999", {}).get("status") == "failed"
          and prog.get("B0TEST0002", {}).get("status") == "done"
          and pj3.get("outcome") == "partial"
          and pj3.get("complete") is False
          and not any("B0TEST9999" in n for n in names)
          and ready == [("fixture-liners.zip", False)],
          repr((prog, pj3.get("outcome"), ready)))
    hits_0001 = srv.hits.get("/dp/B0TEST0001", 0)
    # Resume: completed ASINs reused without new dp hits; dropping
    # the failed ASIN makes the bundle complete and drops stale files.
    ready.clear()
    scraper2.download_inputs({**cfg2, "jobs": [{
        "keyword": "Fixture Liners",
        "asins": ["B0TEST0001", "B0TEST0002"]}]})
    names, pj3 = [], {}
    if os.path.isfile(zip_path):
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            pj3 = json.loads(zf.read("fixture-liners/products.json"))
    prog = {p["asin"]: p for p in state2.get("inputsProgress") or []}
    check("resume reuses ASINs, stale files excluded, complete",
          srv.hits.get("/dp/B0TEST0001", 0) == hits_0001
          and "Reused" in (prog.get("B0TEST0001", {}).get("note") or "")
          and pj3.get("outcome") == "complete"
          and ready == [("fixture-liners.zip", True)],
          repr((srv.hits, prog, pj3.get("outcome"), ready)))
    # Rank protection: a stopped re-run must not replace the
    # complete zip (cancel lands during B0TEST0002's images; it is
    # reused here, so cancel on its first image download instead
    # by using a fresh ASIN set with a downloadable second ASIN).
    ready.clear()
    orig_dl2 = scraper2._download_file
    calls2 = {"n": 0}
    def _dl_cancel2(context, url, dest, timeout_ms=60000):
        ok = orig_dl2(context, url, dest, timeout_ms=timeout_ms)
        calls2["n"] += 1
        if calls2["n"] == 1:
            scraper2.cancelled = True
        return ok
    scraper2._download_file = _dl_cancel2
    scraper2.download_inputs({**cfg2, "jobs": [{
        "keyword": "Fixture Liners",
        "asins": ["B0TEST0001", "B0TEST0003"]}]})
    scraper2._download_file = orig_dl2
    srv.shutdown()
    names, pj3 = [], {}
    if os.path.isfile(zip_path):
        with zipfile.ZipFile(zip_path) as zf:
            names = zf.namelist()
            pj3 = json.loads(zf.read("fixture-liners/products.json"))
    check("stopped re-run keeps previous complete zip",
          pj3.get("outcome") == "complete"
          and pj3.get("included_asins") == ["B0TEST0001", "B0TEST0002"]
          and not any("B0TEST0003" in n for n in names)
          and ready == [],
          repr((pj3.get("outcome"), pj3.get("included_asins"), ready)))

    # Delete endpoints via the Flask test client.
    import app as app_module
    client = app_module.app.test_client()
    os.makedirs(os.path.join(outputs, "del-kw"), exist_ok=True)
    with open(os.path.join(outputs, "del-kw", "info.txt"), "w") as f:
        f.write("x")
    with open(os.path.join(outputs, "del-kw.zip"), "wb") as f:
        f.write(b"zip")
    with app_module.lock:
        app_module.state["inputsZips"] = [
            {"keyword": "Del Kw", "filename": "del-kw.zip", "products": 1}]
    r = client.post("/api/delete-input-zip",
                    json={"filename": "../del-kw.zip"})
    check("delete one zip+folder",
          r.status_code == 200
          and not os.path.exists(os.path.join(outputs, "del-kw.zip"))
          and not os.path.isdir(os.path.join(outputs, "del-kw"))
          and app_module.state["inputsZips"] == [], r.get_data(as_text=True))
    r = client.post("/api/delete-input-zip", json={"filename": "app.py"})
    check("delete rejects non-zip", r.status_code == 400)
    os.makedirs(os.path.join(outputs, "kw2"), exist_ok=True)
    with open(os.path.join(outputs, "kw2.zip"), "wb") as f:
        f.write(b"zip")
    # Settings persistence: gate toggles must round-trip through
    # POST /api/settings (regression: cfg() once omitted them).
    r = client.post("/api/settings",
                    json={"verifyGate": False, "verifyGateOverride": True,
                          "postDataReuse": False})
    saved = app_module.load_settings()
    check("gate settings persist",
          r.status_code == 200 and saved.get("verifyGate") is False
          and saved.get("verifyGateOverride") is True, repr(saved))
    check("postDataReuse setting persists",
          saved.get("postDataReuse") is False, repr(saved))
    client.post("/api/settings",
                json={"verifyGate": True, "verifyGateOverride": False,
                      "postDataReuse": True})
    # Selected Keywords persistence: inputJobs round-trip through
    # POST /api/settings so a reload/restart restores the selection.
    jobs = [{"keyword": "Pie Weights", "asins": [
                {"asin": "B00004S1BT", "checked": True},
                {"asin": "B083N9Q761", "checked": False}]},
            {"keyword": "Granite Cookware Set", "asins": [
                {"asin": "B0TEST0002", "checked": True}]}]
    r = client.post("/api/settings", json={"inputJobs": jobs})
    saved = app_module.load_settings()
    check("selected keywords persist",
          r.status_code == 200 and saved.get("inputJobs") == jobs,
          repr(saved.get("inputJobs")))
    r = client.post("/api/settings", json={"inputJobs": [
        {"keyword": "Pie Weights", "asins": [
            {"asin": "B00004S1BT", "checked": True},
            {"asin": "B00004S1BT", "checked": False},
            {"asin": "", "checked": True}]},
        {"keyword": "Pie Weights", "asins": [
            {"asin": "B0DUP00001", "checked": True}]},
        {"keyword": "", "asins": [{"asin": "B0BAD00001", "checked": True}]},
        "junk", {"keyword": "No ASINs", "asins": []}]})
    saved = app_module.load_settings()
    check("selected keywords sanitized",
          saved.get("inputJobs") == [{"keyword": "Pie Weights", "asins": [
              {"asin": "B00004S1BT", "checked": True}]}],
          repr(saved.get("inputJobs")))
    # The page renders the saved selection so load can restore it.
    page = client.get("/").get_data(as_text=True)
    check("saved selection rendered in page",
          "SAVED_INPUT_JOBS" in page and "Pie Weights" in page
          and "B00004S1BT" in page)
    # Drive progress: polling must cover in-flight uploads and the
    # zip row must show live percentage + MB.
    check("drive upload keeps polling + shows MB",
          "hasActiveDriveUpload(state)" in page
          and "ensurePolling();" in page
          and "formatMB(up.sent)" in page)
    client.post("/api/settings", json={"inputJobs": []})
    # Upload state carries the file total from the start, so the
    # UI can show MB sent/total before the first chunk lands.
    with open(os.path.join(outputs, "prog.zip"), "wb") as f:
        f.write(b"p" * 12345)
    seen = {}
    real_upload = app_module.uploader.upload_file

    def fake_upload(path, folder, primary_project=None,
                    should_cancel=None, record_name=None,
                    project_names=None, registry_key=None):
        seen.update(app_module.state["driveUploads"].get("prog.zip") or {})
        seen["record_name"] = record_name
        return {"project": "proj-a", "file_id": "x", "fallback": False}

    app_module.uploader.upload_file = fake_upload
    try:
        app_module.drive_upload_one("prog.zip")
    finally:
        app_module.uploader.upload_file = real_upload
    check("upload state carries total from start",
          seen.get("status") == "uploading" and seen.get("total") == 12345
          and seen.get("record_name") == "prog.zip"
          and app_module.state["driveUploads"]["prog.zip"]["status"]
          == "done", repr(seen))
    # Duplicate keyword jobs merge into one.
    merged_jobs = app_module._sanitize_jobs({"jobs": [
        {"keyword": "Pie Weights", "asins": ["B00004S1BT"]},
        {"keyword": "pie weights", "asins": ["B083N9Q761", "B00004S1BT"]}]})
    check("duplicate keyword jobs merged",
          merged_jobs == [{"keyword": "Pie Weights",
                           "asins": ["B00004S1BT", "B083N9Q761"]}],
          repr(merged_jobs))
    # Zip list restores from disk (restart truth).
    scan_dir = os.path.join(outputs, "scan-kw")
    os.makedirs(scan_dir, exist_ok=True)
    with open(os.path.join(scan_dir, "products.json"), "w") as f:
        json.dump({"keyword": "Scan Kw", "outcome": "partial",
                   "products": [{"asin": "B0SCAN0001"}]}, f)
    with zipfile.ZipFile(os.path.join(outputs, "scan-kw.zip"), "w") as zf:
        zf.writestr("scan-kw/info.txt", "x")
    scanned = {z["filename"]: z for z in app_module.scan_inputs_zips()}
    check("zip list restores from disk",
          scanned.get("scan-kw.zip", {}).get("outcome") == "partial"
          and scanned["scan-kw.zip"]["products"] == 1
          and scanned["scan-kw.zip"]["complete"] is False
          and scanned["scan-kw.zip"]["size"] > 0, repr(scanned))
    # Delete/clear refuse while that zip is uploading.
    with open(os.path.join(outputs, "guard.zip"), "wb") as f:
        f.write(b"zip")
    app_module._upload_queued.add("guard.zip")
    r = client.post("/api/delete-input-zip",
                    json={"filename": "guard.zip"})
    r2 = client.post("/api/clear-inputs-files")
    app_module._upload_queued.discard("guard.zip")
    check("delete/clear blocked during upload",
          r.status_code == 409 and r2.status_code == 409,
          repr((r.status_code, r2.status_code)))
    # Drive currency: registry size must match the file on disk.
    cur_path = os.path.join(outputs, "cur.zip")
    with open(cur_path, "wb") as f:
        f.write(b"c" * 100)
    st_cur = os.stat(cur_path)
    app_module.uploader._state["uploads"]["cur.zip"] = {
        "project": "proj-a", "file_id": "x", "size": 100,
        "mtime": st_cur.st_mtime}
    current_before = app_module._upload_is_current("cur.zip")
    with open(cur_path, "ab") as f:
        f.write(b"more")
    check("drive currency tracks zip version",
          current_before is True
          and app_module._upload_is_current("cur.zip") is False)
    del app_module.uploader._state["uploads"]["cur.zip"]
    # Upload queue: dedupe + cancel-queued.
    ran = []
    gate = threading.Event()
    real_run = app_module.drive_upload_one
    def fake_run(name, channel_id="smart-picks", replace=False):
        ran.append(name)
        gate.wait(5)
    app_module.drive_upload_one = fake_run
    try:
        first = app_module._enqueue_upload("q1.zip")
        dupe = app_module._enqueue_upload("q1.zip")
        app_module._enqueue_upload("q2.zip")
        cancelled = app_module._cancel_upload("q2.zip")
        gate.set()
        for _ in range(50):
            if not app_module._upload_busy():
                break
            threading.Event().wait(0.1)
    finally:
        app_module.drive_upload_one = real_run
        gate.set()
    check("upload queue dedupes + cancels queued",
          first is True and dupe is False and cancelled is True
          and ran == ["q1.zip"]
          and app_module.state["driveUploads"].get(
              "q2.zip", {}).get("status") == "cancelled",
          repr((first, dupe, cancelled, ran)))
    r = client.post("/api/clear-inputs-files")
    check("clear all files",
          r.status_code == 200 and os.listdir(outputs) == [],
          r.get_data(as_text=True))
    template = open(os.path.join(os.path.dirname(__file__),
                                 "templates", "index.html"),
                    encoding="utf-8").read()
    check("selected keywords clear-all button + handler",
          'id="inputsClearAllBtn"' in template
          and "Removed all ${removed} keywords." in template
          and "inputJobs = [];" in template)
    check("wake-time sync hint in Auto Collect card",
          "re-run it with a wake time 5 minutes earlier"
          in template)
    # A duplicate const in the page script kills every button
    # (seen 2026-12-06: clearAllBtn declared twice in the
    # DOMContentLoaded init block). Consts declared directly
    # in that block (brace depth 1) share one scope and must
    # be unique; consts inside nested handlers may repeat.
    import re as _re
    script = max(_re.findall(r"<script>(.*?)</script>",
                             template, _re.S), key=len)
    region = script[script.index(
        "document.addEventListener('DOMContentLoaded'"):]
    depth, top_consts = 0, []
    for line in region.splitlines():
        m = _re.match(r"\s*const (\w+) =", line)
        if m and depth == 1:
            top_consts.append(m.group(1))
        depth += line.count("{") - line.count("}")
        if depth == 0 and top_consts:
            break
    dupes = sorted({n for n in top_consts
                    if top_consts.count(n) > 1})
    check("no duplicate consts in init block",
          not dupes, f"duplicates: {dupes}")
    # Batch files need CRLF endings: cmd.exe mis-seeks goto
    # labels in LF files and executes line fragments
    # ("'M' is not recognized", seen 2026-12-06).
    base = os.path.dirname(__file__)
    crlf_ok = True
    installer = open(os.path.join(BASE, "install-autostart.bat"),
                     encoding="utf-8", errors="ignore").read()
    check("installer creates no logon task (once-a-day start)",
          "/SC ONLOGON" not in installer
          and '/Delete /TN "ASIN Scraper AutoStart"' in installer
          and "StartWhenAvailable = $false" in installer,
          "")
    for bat in ("run.bat", "install-autostart.bat",
                "uninstall-autostart.bat"):
        raw = open(os.path.join(base, bat), "rb").read()
        if raw.count(b"\n") != raw.count(b"\r\n"):
            crlf_ok = False
    check("batch files use CRLF line endings", crlf_ok)

    # Round-2 (2026-12-17 live): Auto Collect holds a sync
    # Playwright instance; download_inputs must NOT start a
    # second one when a reuse page/context is supplied, and
    # must return the real error/skip detail to the caller.
    import sys as _sys
    import types as _types
    _calls = []
    _fake_pw = _types.ModuleType("playwright.sync_api")
    def _boom_pw():
        _calls.append(1)
        raise RuntimeError("nested sync playwright")
    _fake_pw.sync_playwright = _boom_pw
    _saved_pw = _sys.modules.get("playwright.sync_api")
    _sys.modules["playwright.sync_api"] = _fake_pw
    try:
        _st = {"status": "", "error": None, "block_text": None,
               "block_url": None, "inputsProgress": []}
        _sc = Scraper(_st, threading.Lock())
        _sc._load_dp_page = lambda page, url: ("", "net down")
        _dl = _sc.download_inputs({
            "jobs": [{"keyword": "Reuse Kw Zzz",
                      "asins": ["B0TEST0001"]}],
            "showBrowser": False, "usLocation": False,
            "verifyGate": True, "progressAppend": True,
            "_reuse_page": object(), "_reuse_context": object(),
            "outputs_subdir": "test-chan",
            "zip_ready_channel": "test-chan",
            "channel_name": "Test Chan", "amazon_tag": "t-20"})
        check("reuse download starts no nested playwright",
              not _calls, repr(_calls))
        check("reuse download returns skip detail",
              isinstance(_dl, dict) and not _dl.get("error")
              and _dl["jobs"][0]["products"] == 0
              and _dl["jobs"][0]["skipped"][0]["reason"]
              == "dp page could not be loaded", repr(_dl))
        check("progress rows carry kind+channel",
              _st["inputsProgress"]
              and _st["inputsProgress"][0].get("kind") == "asin"
              and _st["inputsProgress"][0].get("channel")
              == "Test Chan", repr(_st["inputsProgress"]))
        def _raise_load(page, url):
            raise RuntimeError("kaboom-42")
        _sc._load_dp_page = _raise_load
        _dl2 = _sc.download_inputs({
            "jobs": [{"keyword": "Reuse Kw Zzz2",
                      "asins": ["B0TEST0001"]}],
            "showBrowser": False, "usLocation": False,
            "_reuse_page": object(), "_reuse_context": object(),
            "outputs_subdir": "test-chan",
            "zip_ready_channel": "test-chan",
            "channel_name": "Test Chan", "amazon_tag": "t-20"})
        check("download error returned to caller",
              isinstance(_dl2, dict)
              and "kaboom-42" in (_dl2.get("error") or ""),
              repr(_dl2))
    finally:
        if _saved_pw is not None:
            _sys.modules["playwright.sync_api"] = _saved_pw
        else:
            _sys.modules.pop("playwright.sync_api", None)
        shutil.rmtree(os.path.join(BASE, "outputs", "test-chan"),
                      ignore_errors=True)
    print(f"INPUTS TESTS: {passed}/{total} passed")
    return 0 if passed == total else 1



# ---------------------------------------------------------------------------
# Drive upload tests: mock Google endpoints (token, files, resumable
# upload) — rotation on quota, folder find/create, token refresh,
# loopback OAuth connect, state persistence. No Google network.
# ---------------------------------------------------------------------------
def run_drive_tests():
    import http.server
    import re as _re
    import socketserver
    import tempfile
    import time as _time
    import urllib.parse
    import urllib.request

    passed = total = 0

    def check(label, ok, detail=""):
        nonlocal passed, total
        total += 1
        passed += bool(ok)
        print(f"[{total:02d}] {'PASS' if ok else 'FAIL'} {label}"
              f"{'' if ok else ' ' + detail}")

    quota_projects = {"proj-a"}
    sessions, folders = {}, {}
    folder_counter, trashed_ids = {}, set()
    folders_by_name, queue_files, file_bytes = {}, {}, {}
    extra_folders = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj=None, headers=None, raw=None):
            body = raw if raw is not None else json.dumps(obj or {}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _quota(self):
            return self._send(403, {"error": {
                "message": "quota",
                "errors": [{"reason": "userRateLimitExceeded"}]}})

        def _proj(self):
            return self.headers.get("Authorization", "").replace(
                "Bearer tok-", "") or "?"

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            if path == "/token":
                form = urllib.parse.parse_qs(body.decode())
                cid = (form.get("client_id") or [""])[0]
                proj = "-".join(cid.split("-")[:2])
                return self._send(200, {
                    "access_token": f"tok-{proj}", "expires_in": 3600,
                    "refresh_token": "rt", "token_type": "Bearer"})
            if self._proj() in quota_projects:
                return self._quota()
            if path == "/drive/v3/files":
                proj = self._proj()
                folder_counter[proj] = folder_counter.get(proj, 0) + 1
                folders[proj] = f"folder-{proj}-{folder_counter[proj]}"
                try:
                    fname = json.loads(body or b"{}").get("name", "")
                except ValueError:
                    fname = ""
                folders_by_name.setdefault(proj, {})[fname] = \
                    folders[proj]
                return self._send(200, {"id": folders[proj]})
            if path == "/upload/drive/v3/files":
                sid = f"sess-{len(sessions)}"
                sessions[sid] = {"got": 0, "proj": self._proj()}
                return self._send(200, {}, headers={
                    "Location": f"http://127.0.0.1:"
                                f"{self.server.server_address[1]}"
                                f"/upload-session/{sid}"})
            return self._send(404, {})

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path == "/drive/v3/files":
                if self._proj() in quota_projects:
                    return self._quota()
                q = urllib.parse.parse_qs(
                    urllib.parse.urlparse(self.path).query
                ).get("q", [""])[0]
                if "in parents" in q:
                    fid = q.split("'")[1] if "'" in q else ""
                    return self._send(200, {
                        "files": queue_files.get(fid, [])})
                name = q.split("'")[1] if "name = '" in q else ""
                fid = folders_by_name.get(self._proj(), {}).get(name) \
                    or folders.get(self._proj())
                alive = fid and fid not in trashed_ids
                found = [{"id": fid}] if alive else []
                for extra in extra_folders.get(
                        (self._proj(), name), []):
                    if extra not in trashed_ids:
                        found.append({"id": extra})
                return self._send(200, {"files": found})
            if path.startswith("/drive/v3/files/"):
                if self._proj() in quota_projects:
                    return self._quota()
                fid = path.rsplit("/", 1)[-1]
                if fid in trashed_ids:
                    return self._send(200, {
                        "id": fid, "trashed": True,
                        "mimeType":
                            "application/vnd.google-apps.folder"})
                if "alt=media" in self.path and fid in file_bytes:
                    return self._send(200, raw=file_bytes[fid])
                all_fids = set(folders.values()) | {
                    v for per in folders_by_name.values()
                    for v in per.values()}
                if fid in all_fids:
                    return self._send(200, {
                        "id": fid, "name": "Video Inputs",
                        "trashed": False,
                        "mimeType":
                            "application/vnd.google-apps.folder"})
                return self._send(404, {"error": {"message": "nf"}})
            return self._send(404, {})

        def do_PATCH(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            fid = self.path.rsplit("/", 1)[-1].split("?")[0]
            try:
                payload = json.loads(body.decode() or "{}")
            except Exception:
                payload = {}
            if payload.get("trashed"):
                trashed_ids.add(fid)
            return self._send(200, {"id": fid,
                                    "trashed": bool(
                                        payload.get("trashed"))})

        def do_PUT(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            sess = sessions[self.path.rsplit("/", 1)[-1]]
            total_b = int(self.headers.get("Content-Range", "")
                          .rsplit("/", 1)[-1])
            sess["got"] += len(body)
            if sess["got"] < total_b:
                return self._send(308, raw=b"", headers={
                    "Range": f"bytes=0-{sess['got'] - 1}"})
            return self._send(200, {"id": f"file-{sess['proj']}"})

    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    tmp = tempfile.mkdtemp()
    cred = os.path.join(tmp, "drive-credentials")
    os.makedirs(cred)
    for name in ("proj-a", "proj-b"):
        json.dump({"installed": {"client_id": f"{name}-cid",
                                 "client_secret": "s"}},
                  open(os.path.join(cred, f"{name}.json"), "w"))
        json.dump({"access_token": f"tok-{name}", "refresh_token": "rt",
                   "expires_at": _time.time() + 3600},
                  open(os.path.join(cred, f"{name}.token.json"), "w"))
    progress = []
    up = DriveUploader(
        tmp, on_progress=lambda f, s_, t, p: progress.append((s_, t)),
        token_url=f"{base}/token", api_base=f"{base}/drive/v3",
        upload_base=f"{base}/upload/drive/v3")
    check("projects connected, proj-a primary",
          [p["name"] for p in up.projects_status()] == ["proj-a", "proj-b"]
          and all(p["connected"] for p in up.projects_status())
          and up.projects_status()[0]["primary"])
    zip_path = os.path.join(tmp, "kw.zip")
    with open(zip_path, "wb") as f:
        f.write(b"z" * (9 * 1024 * 1024))
    res = up.upload_file(zip_path, "Video Inputs")
    check("standby fallback past quota primary",
          res["project"] == "proj-b" and res["file_id"] == "file-proj-b"
          and res["fallback"] and res["primary"] == "proj-a",
          repr(res))
    check("resumable progress complete",
          progress and progress[-1][0] == progress[-1][1])
    check("progress steps smooth + monotonic",
          len(progress) >= 4
          and all(progress[i][0] <= progress[i + 1][0]
                  for i in range(len(progress) - 1)),
          repr(progress))
    # Cancel between chunks: UploadCancelled, nothing recorded.
    from drive_upload import UploadCancelled
    cancel_flag = {"on": False}
    def progress_cancel(filename, sent, total, project):
        cancel_flag["on"] = True
    up_cancel = DriveUploader(tmp, on_progress=progress_cancel,
                              token_url=f"{base}/token",
                              api_base=f"{base}/drive/v3",
                              upload_base=f"{base}/upload/drive/v3")
    cancelled_ok = False
    try:
        up_cancel.upload_file(
            zip_path, "Video Inputs", primary_project="proj-b",
            should_cancel=lambda: cancel_flag["on"],
            record_name="kw-cancel.zip")
    except UploadCancelled:
        cancelled_ok = True
    check("upload cancel between chunks",
          cancelled_ok
          and "kw-cancel.zip" not in up_cancel.uploads(),
          repr(up_cancel.uploads()))
    st = {p["name"]: p for p in up.projects_status()}
    check("quota project exhausted",
          st["proj-a"]["exhausted"] and not st["proj-b"]["exhausted"])
    check("upload recorded",
          up.uploads().get("kw.zip", {}).get("project") == "proj-b")
    # Queue scope: tokens granted before drive.readonly report
    # queue_scope_ok False (UI offers one Re-Connect); a token
    # carrying the readonly scope reports True.
    check("queue scope: old token needs re-connect",
          st["proj-a"]["queue_scope_ok"] is False
          and "drive.readonly" in drive_upload.SCOPE)
    proj_a = next(p for p in up._projects() if p.name == "proj-a")
    tok = proj_a.load_token() or {}
    tok["scope"] = drive_upload.SCOPE
    proj_a.save_token(tok)
    st2 = {p["name"]: p for p in up.projects_status()}
    check("queue scope: re-connected token ok",
          st2["proj-a"]["queue_scope_ok"] is True)
    # Primary-first: quota cleared -> consecutive uploads stay on the
    # primary project instead of alternating to the standby.
    quota_projects.discard("proj-a")
    up._state["exhausted"] = {}
    b_folder_before = folders.get("proj-b")
    res = up.upload_file(zip_path, "Video Inputs")
    res2 = up.upload_file(zip_path, "Video Inputs")
    check("primary-first: no alternation",
          res["project"] == "proj-a" and res2["project"] == "proj-a"
          and not res2["fallback"], repr((res, res2)))
    check("standby folder untouched",
          folders.get("proj-b") == b_folder_before)
    res = up.upload_file(zip_path, "Video Inputs",
                         primary_project="proj-b")
    check("configured primary honoured",
          res["project"] == "proj-b" and res["primary"] == "proj-b"
          and not res["fallback"], repr(res))
    # Stale folder cache: primary folder trashed in Drive (user
    # cleaned up a duplicate) -> verify, drop cache, recreate.
    old_a = folders["proj-a"]
    trashed_ids.add(old_a)
    res = up.upload_file(zip_path, "Video Inputs")
    check("trashed cached folder recreated",
          res["project"] == "proj-a" and folders["proj-a"] != old_a,
          repr(folders))
    quota_projects.add("proj-a")
    quota_projects.add("proj-b")
    up._state["exhausted"] = {}
    up._state["folders"] = {}
    try:
        up.upload_file(zip_path, "Video Inputs")
        check("all-quota raises", False, "no exception")
    except DriveError as e:
        check("all-quota raises", "quota" in str(e).lower(), str(e))
    quota_projects.discard("proj-b")
    up._state["exhausted"] = {}
    json.dump({"access_token": "tok-old", "refresh_token": "rt",
               "expires_at": _time.time() - 10},
              open(os.path.join(cred, "proj-b.token.json"), "w"))
    res = up.upload_file(zip_path, "Video Inputs")
    check("expired token refreshed", res["project"] == "proj-b")
    # Loopback OAuth connect
    os.remove(os.path.join(cred, "proj-b.token.json"))
    result = {}

    def do_connect():
        try:
            result["ok"] = up.connect("proj-b", open_browser=False,
                                      timeout=20)
        except Exception as e:  # noqa: BLE001
            result["err"] = str(e)

    t = threading.Thread(target=do_connect, daemon=True)
    t.start()
    _time.sleep(0.5)
    out = __import__("subprocess").run(
        ["ss", "-tlnp"], capture_output=True, text=True).stdout
    for port in sorted({int(m) for m in
                        _re.findall(r"127\.0\.0\.1:(\d+)", out)}):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/?code=x",
                                   timeout=2)
            break
        except Exception:
            continue
    t.join(timeout=10)
    check("oauth loopback connect",
          result.get("ok") is True
          and os.path.isfile(os.path.join(cred, "proj-b.token.json")),
          repr(result))
    # --- Auto Collect Drive routing ---
    quota_projects.discard("proj-a")
    up._state["exhausted"] = {}
    res = up.upload_file(zip_path, "Video Inputs - Neat Habitat",
                         project_names=["proj-b"],
                         registry_key="neat-habitat/kw.zip")
    check("channel project filter + registry key",
          res["project"] == "proj-b"
          and up.uploads().get("neat-habitat/kw.zip", {}).get(
              "folder") == "Video Inputs - Neat Habitat",
          repr(res))
    check("channel_connected respects project set",
          up.channel_connected(["proj-b"])
          and not up.channel_connected(["nope"]))
    # Queue folder listing + download through the channel primary.
    qfid = "folder-proj-b-queue"
    folders_by_name.setdefault("proj-b", {})["Collect Queue"] = qfid
    queue_files[qfid] = [{"id": "qfile1",
                          "name": "smart-picks-2026-12-06.json"}]
    file_bytes["qfile1"] = json.dumps(
        {"channel": "smart-picks",
         "keywords": [{"keyword": "Tea Tray"}]}).encode()
    listed = up.list_folder_files("Collect Queue",
                                  project_names=["proj-b"])
    dest = os.path.join(tmp, "queue-dl.json")
    up.download_file("qfile1", dest, project_names=["proj-b"])
    check("queue list + download",
          [f["name"] for f in listed]
          == ["smart-picks-2026-12-06.json"]
          and json.load(open(dest))["keywords"][0]["keyword"]
          == "Tea Tray", repr(listed))
    check("zip_name_exists guard",
          up.zip_name_exists("Collect Queue",
                             "smart-picks-2026-12-06.json",
                             project_names=["proj-b"])
          and not up.zip_name_exists("Collect Queue", "nope.zip",
                                     project_names=["proj-b"]))
    # Duplicate same-name folders (Muse's + app-owned fallback):
    # listing merges files from both.
    extra_folders[("proj-b", "Collect Queue")] = ["folder-proj-b-queue2"]
    queue_files["folder-proj-b-queue2"] = [
        {"id": "qfile2", "name": "smart-picks-2026-12-07.json"}]
    listed2 = up.list_folder_files("Collect Queue",
                                   project_names=["proj-b"])
    check("queue list merges duplicate folders",
          sorted(f["name"] for f in listed2) == [
              "smart-picks-2026-12-06.json",
              "smart-picks-2026-12-07.json"], repr(listed2))
    trashed_n = up.trash_same_name(
        "Collect Queue", "smart-picks-2026-12-06.json",
        project_names=["proj-b"])
    check("trash_same_name trashes matching files only",
          trashed_n == 1 and "qfile1" in trashed_ids
          and up.trash_same_name("Collect Queue", "nope.zip",
                                 project_names=["proj-b"]) == 0,
          repr((trashed_n, trashed_ids)))
    before = set(up.uploads())
    report_path = os.path.join(tmp, "collect-report-2026-12-06.json")
    with open(report_path, "w") as f:
        f.write("{}")
    fid = up.upload_small_file(report_path, "Collect Queue",
                               project_names=["proj-b"])
    check("small report upload skips registry",
          fid == "file-proj-b" and set(up.uploads()) == before,
          repr(fid))
    check("multi-folder cache keeps both folders",
          set(up._state["folders"].get("proj-b", {}))
          >= {"Video Inputs - Neat Habitat", "Collect Queue"},
          repr(up._state["folders"].get("proj-b")))
    srv.shutdown()
    print(f"DRIVE TESTS: {passed}/{total} passed")
    return 0 if passed == total else 1


def run_auto_collect_tests():
    """Auto Collect logic (no network): queue parsing, gate-fill
    replacement paths, registry rules, report shape, channel
    settings migration, channel routing of products.json."""
    import tempfile

    passed = total = 0

    def check(label, ok, detail=""):
        nonlocal passed, total
        total += 1
        passed += bool(ok)
        print(f"[{total:02d}] {'PASS' if ok else 'FAIL'} {label}"
              f"{'' if ok else ' ' + detail}")

    # --- channel settings migration ---
    chans = ac.sanitize_channels(None)
    check("channels default migration",
          [c["id"] for c in chans] == ["smart-picks", "neat-habitat"]
          and chans[0]["enabled"] is True
          and chans[1]["enabled"] is False
          and chans[1]["zip_folder_name"]
          == "Video Inputs - Neat Habitat", repr(chans))
    chans = ac.sanitize_channels([
        {"id": "neat-habitat", "enabled": True, "junk": 1},
        {"id": "neat-habitat", "enabled": False},
        "garbage",
        {"id": "Bad Id!!", "name": "X"}])
    check("channels sanitized + deduped",
          [c["id"] for c in chans][:2] == ["smart-picks", "neat-habitat"]
          and ac.channel_by_id(chans, "neat-habitat")["enabled"] is True
          and ac.channel_by_id(chans, "bad-id") is not None,
          repr(chans))

    # --- queue parsing ---
    entries, notes = ac.parse_queue_payload(
        {"channel": "smart-picks", "date": "2026-12-06",
         "keywords": [{"keyword": "Tea Tray", "type": "Generic"},
                      "Salt Cellar",
                      {"keyword": "Tea Tray"},
                      {"keyword": ""}, 42]},
        "smart-picks")
    check("queue parse dedupes + skips malformed",
          [e["keyword"] for e in entries] == ["Tea Tray", "Salt Cellar"]
          and entries[0]["type"] == "Generic" and notes,
          repr((entries, notes)))
    entries, notes = ac.parse_queue_payload(
        {"channel": "neat-habitat", "keywords": ["Closet Organizer"]},
        "smart-picks")
    check("queue wrong channel skipped",
          entries == [] and notes, repr((entries, notes)))
    entries, _ = ac.parse_queue_payload({"keywords": "nope"},
                                        "smart-picks")
    check("queue malformed payload skipped", entries == [])
    check("variant queries deterministic",
          ac.variant_queries("Biscuit Cutter Set")
          == ["Biscuit Cutter"]
          and ac.variant_queries("Tea Tray") == ["Tea Tray set"],
          repr(ac.variant_queries("Biscuit Cutter Set")))

    # --- gate-fill fakes ---
    def item(asin, title, sales=0):
        return {"asin": asin, "title": title, "sales": sales,
                "reviewCount": 0, "rating": 0}

    KW = "Cast Iron Skillet"
    _brands = ["Lodge", "Victoria", "Utopia", "Bruntmor", "Cuisinel",
               "Smith", "Overmont", "Kichly", "Jim Beam"]
    TITLES = {f"B0FILL000{i}": f"{_brands[i - 1]} Cast Iron Skillet "
              f"{8 + i} Inch" for i in range(1, 10)}

    def search_from(mapping):
        def search(query):
            return mapping.get(query, []), False
        return search

    def verify_from(statuses):
        def verify(asin, title):
            status = statuses.get(asin, "ok")
            return {"status": status,
                    "reason": "" if status == "ok" else f"{status}!"}
        return verify

    first_batch = [item(f"B0FILL000{i}", TITLES[f"B0FILL000{i}"],
                        sales=100 - i) for i in range(1, 8)]
    fill = ac.gate_fill(KW, "kitchen",
                        search_from({KW: first_batch}),
                        verify_from({}))
    check("gate-fill straight 5",
          fill["status"] == "filled"
          and fill["asins"] == [f"B0FILL000{i}" for i in range(1, 6)]
          and fill["replacements"] == [], repr(fill))

    fill = ac.gate_fill(
        KW, "kitchen", search_from({KW: first_batch}),
        verify_from({"B0FILL0002": "unavailable",
                     "B0FILL0004": "mismatch"}))
    check("gate-fill replacement from candidates",
          fill["status"] == "filled"
          and fill["asins"] == ["B0FILL0001", "B0FILL0003",
                                "B0FILL0005", "B0FILL0006",
                                "B0FILL0007"]
          and [(r["failed_asin"], r["replacement_asin"], r["source"])
               for r in fill["replacements"]]
          == [("B0FILL0002", "B0FILL0006", "candidate"),
              ("B0FILL0004", "B0FILL0007", "candidate")],
          repr(fill))

    fill = ac.gate_fill(
        KW, "kitchen",
        search_from({KW: first_batch[:5],
                     "Cast Iron Skillet set": [
                         item("B0FILL0008", TITLES["B0FILL0008"]),
                         item("B0FILL0009", TITLES["B0FILL0009"])]}),
        verify_from({"B0FILL0001": "not_found",
                     "B0FILL0003": "unavailable"}))
    check("gate-fill replacement from second search",
          fill["status"] == "filled"
          and [r["source"] for r in fill["replacements"]]
          == ["second-search", "second-search"]
          and fill["asins"][-2:] == ["B0FILL0008", "B0FILL0009"],
          repr(fill))

    fill = ac.gate_fill(
        KW, "kitchen", search_from({KW: first_batch[:4]}),
        verify_from({"B0FILL0002": "unavailable"}))
    check("gate-fill manual-needed under 5",
          fill["status"] == "manual-needed"
          and fill["asins"] == ["B0FILL0001", "B0FILL0003",
                                "B0FILL0004"], repr(fill))

    fill = ac.gate_fill(
        KW, "kitchen", search_from({KW: first_batch}),
        verify_from({"B0FILL0003": "blocked"}))
    check("gate-fill blocked stops",
          fill["status"] == "blocked"
          and fill["asins"] == ["B0FILL0001", "B0FILL0002"],
          repr(fill))

    weak = [item("B0WEAK0001", "Silicone Spatula Set, 6 Pieces"),
            item("B0FILL0001", TITLES["B0FILL0001"])]
    fill = ac.gate_fill(KW, "kitchen", search_from({KW: weak}),
                        verify_from({}))
    check("gate-fill weak relevance never examined",
          fill["asins"] == ["B0FILL0001"] and fill["examined"] == 1,
          repr(fill))

    many = [item(f"B0MANY{i:04d}", TITLES["B0FILL0001"])
            for i in range(20)]
    # Same title -> duplicate signatures collapse to one candidate.
    fill = ac.gate_fill(KW, "kitchen", search_from({KW: many}),
                        verify_from({}))
    check("gate-fill duplicate listings collapse",
          fill["examined"] == 1, repr(fill))

    # --- home-organization profile ---
    score, _ = ac.relevance_score_for_profile(
        "home-organization", "Closet Organizer",
        "Hanging Closet Organizer with Shelves")
    weak_score, _ = ac.relevance_score_for_profile(
        "home-organization", "Closet Organizer",
        "Replacement Liner for Closet Organizer")
    check("home-org profile scoring",
          score >= 2 and weak_score < 2, repr((score, weak_score)))

    def org(kw, title):
        return ac.relevance_score_for_profile(
            "home-organization", kw, title)[0]

    check("home-org synonym groups",
          org("Storage Bins", "4 Pack Storage Boxes with Lids") == 2
          and org("Shoe Rack", "3 Tier Shoe Shelf") == 2
          and org("Drawer Organizer", "Bamboo Drawer Divider") == 2)
    check("home-org consumable cap + keyword exemption",
          org("Storage Bags", "Trash Bags 13 Gallon") == 1
          and org("Soap Dispenser",
                  "Soap Dispenser for Bathroom") == 3
          and org("Storage Bins",
                  "Storage Bins with Trash Bags") == 3)
    check("home-org accessory rules",
          org("Shoe Rack", "Shoe Rack Cover with Zipper") == 1
          and org("Storage Box",
                  "Storage Box with Label Holder") == 3
          and org("Label Holder",
                  "Label Holder for Storage Bins") == 3
          and org("Closet Organizer",
                  "Replacement Shelves for Closet Organizer") == 1)
    check("home-org missing token still weak",
          org("Drawer Organizer", "Drawer Tray") == 1
          and org("Makeup Organizer",
                  "Acrylic Makeup Organizer with Drawers") == 3)

    # --- registry ---
    tmp = tempfile.mkdtemp()
    reg_path = os.path.join(tmp, "auto_collect_state.json")
    reg = ac.AutoCollectRegistry(reg_path)
    entries = [{"keyword": "Tea Tray"}, {"keyword": "Salt Cellar"}]
    check("registry pending initially",
          len(reg.pending_keywords("smart-picks", entries)) == 2)
    reg.record_result("smart-picks", "Tea Tray", "collected",
                      asins=["B0FILL0001"], zip_name="tea-tray.zip",
                      date="2026-12-06")
    reg.record_result("smart-picks", "Salt Cellar", "manual-needed")
    reg.save()
    reg2 = ac.AutoCollectRegistry(reg_path)
    check("registry collected guard + retry once",
          reg2.is_collected("smart-picks", "tea tray")
          and [e["keyword"] for e in reg2.pending_keywords(
              "smart-picks", entries)] == ["Salt Cellar"])
    reg2.record_result("smart-picks", "Salt Cellar", "manual-needed")
    check("registry retries exhausted stays flagged",
          reg2.keyword_terminal("smart-picks", "Salt Cellar")
          and reg2.pending_keywords("smart-picks", entries) == [])
    reg2.record_result("smart-picks", "Blocked Kw", "blocked")
    check("registry blocked records no attempt",
          reg2.attempts("smart-picks", "Blocked Kw") == 0
          and not reg2.keyword_terminal("smart-picks", "Blocked Kw"))
    reg2.set_queue_snapshot("smart-picks",
                            {"f1": ["Tea Tray", "New Kw"]})
    reg2.mark_queue_file("smart-picks", "f0")
    check("registry pending count from snapshot",
          reg2.pending_count("smart-picks") == 1
          and reg2.queue_file_processed("smart-picks", "f0"))
    reg2.mark_queue_file("smart-picks", "f1")
    check("registry processed file leaves pending",
          reg2.pending_count("smart-picks") == 0)

    # --- report shape ---
    channel = ac.channel_by_id(ac.DEFAULT_CHANNELS, "smart-picks")
    report = ac.build_report(channel, "2026-12-06", [
        {"keyword": "Tea Tray", "status": "collected",
         "asins": ["B0FILL0001"], "replacements": [], "failures": [],
         "notes": [], "zip_name": "tea-tray.zip"},
        {"keyword": "Salt Cellar",
         "status": "collected-with-replacements",
         "asins": ["B0FILL0002"],
         "replacements": [{"failed_asin": "B0FILL0009",
                           "gate_status": "unavailable",
                           "reason": "gone",
                           "replacement_asin": "B0FILL0002",
                           "source": "candidate"}],
         "failures": [], "notes": [], "zip_name": "salt-cellar.zip"},
        {"keyword": "Blocked Kw", "status": "blocked", "asins": [],
         "replacements": [], "failures": [], "notes": [],
         "zip_name": ""}])
    check("report shape + summary",
          report["channel"] == "smart-picks"
          and report["summary"]["total"] == 3
          and report["summary"]["collected"] == 1
          and report["keywords"][1]["replacements"][0]
          ["replacement_asin"] == "B0FILL0002"
          and ac.report_filename("2026-12-06")
          == "collect-report-2026-12-06.json"
          and "2/3 collected" in ac.report_summary_line(report),
          repr(report["summary"]))

    # --- products.json channel routing ---
    pj = build_products_json(
        "Closet Organizer",
        [{"asin": "B0FILL0001", "title": "T", "about": [],
          "info_sections": [], "images": [], "video": False,
          "verify": {"status": "ok", "price": ""}}],
        channel="Neat Habitat", amazon_tag="")
    pj_default = build_products_json("Tea Tray", [])
    check("products.json channel field",
          pj["channel"] == "Neat Habitat" and pj["amazon_tag"] == ""
          and pj_default["channel"] == "Smart Picks"
          and pj_default["amazon_tag"] == "smartpicks36-20",
          repr((pj["channel"], pj_default["channel"])))
    check("zip name for keyword",
          ac.zip_name_for_keyword("Tea Tray") == "tea-tray.zip")

    # --- app integration: settings + run endpoint + routing ---
    import app as app_module
    client = app_module.app.test_client()
    r = client.post("/api/settings", json={"channels": [
        {"id": "neat-habitat", "enabled": True}]})
    saved = app_module.load_settings()
    check("channels settings persist",
          r.status_code == 200
          and ac.channel_by_id(saved["channels"],
                               "neat-habitat")["enabled"] is True
          and ac.channel_by_id(saved["channels"],
                               "smart-picks")["enabled"] is True,
          repr(saved.get("channels")))
    client.post("/api/settings",
                json={"channels": ac.DEFAULT_CHANNELS})
    page = client.get("/").get_data(as_text=True)
    check("auto collect card rendered",
          "Auto Collect" in page and "autoCollectRunBtn" in page
          and "renderAutoCollect(state)" in page)

    # Full run with fakes: local queue file -> fake browser work ->
    # registry + report + channel-routed upload enqueue.
    state_backup = None
    if os.path.isfile(app_module.AUTO_STATE_FILE):
        state_backup = open(app_module.AUTO_STATE_FILE, "rb").read()
    queue_dir = os.path.join(app_module.LOCAL_QUEUE_DIR, "smart-picks")
    os.makedirs(queue_dir, exist_ok=True)
    queue_path = os.path.join(queue_dir, "test-queue.json")
    with open(queue_path, "w") as f:
        json.dump({"channel": "smart-picks", "date": "2026-12-06",
                   "keywords": [{"keyword": "Tea Tray",
                                 "type": "Generic"}]}, f)
    zip_dir = os.path.join(BASE, "outputs", "smart-picks")
    os.makedirs(zip_dir, exist_ok=True)
    zip_path = os.path.join(zip_dir, "tea-tray.zip")
    with open(zip_path, "wb") as f:
        f.write(b"z" * 2048)
    uploads_seen = {}
    real = {name: getattr(app_module.uploader, name) for name in
            ("channel_connected", "list_folder_files",
             "zip_name_exists", "upload_small_file", "upload_file")}
    real_auto = app_module.scraper.auto_collect
    app_module.uploader.channel_connected = lambda names=None: True
    app_module.uploader.list_folder_files = (
        lambda folder, primary_project=None, project_names=None: [])
    app_module.uploader.zip_name_exists = (
        lambda folder, name, primary_project=None,
        project_names=None: False)
    app_module.uploader.upload_small_file = (
        lambda path, folder, primary_project=None,
        project_names=None, record_name=None:
        uploads_seen.setdefault("report", (folder, record_name))
        or "report-id")

    def fake_upload_file(path, folder, primary_project=None,
                         should_cancel=None, record_name=None,
                         project_names=None, registry_key=None):
        uploads_seen["zip"] = (folder, record_name, registry_key,
                               project_names)
        return {"project": "proj-a", "file_id": "x",
                "fallback": False}

    app_module.uploader.upload_file = fake_upload_file

    def fake_auto_collect(work, config, callbacks):
        for item_ in work:
            channel = item_["channel"]
            results = []
            for entry in item_["keywords"]:
                result = {"keyword": entry["keyword"],
                          "status": "collected",
                          "asins": ["B0FILL0001"],
                          "replacements": [], "failures": [],
                          "notes": [], "zip_name": "tea-tray.zip"}
                callbacks["on_zip_complete"](
                    channel, "smart-picks/tea-tray.zip")
                callbacks["on_keyword"](channel, result)
                results.append(result)
            callbacks["on_channel_done"](channel, results, [])

    app_module.scraper.auto_collect = fake_auto_collect
    try:
        r = client.post("/api/auto-collect/run", json={})
        for _ in range(100):
            if not app_module.state["autoCollect"].get("running"):
                break
            threading.Event().wait(0.1)
        for _ in range(100):
            if not app_module._upload_busy():
                break
            threading.Event().wait(0.1)
        reg_now = ac.AutoCollectRegistry(app_module.AUTO_STATE_FILE)
        report_path = os.path.join(
            app_module.AUTO_REPORTS_DIR,
            f"smart-picks-collect-report-"
            f"{__import__('datetime').date.today().isoformat()}.json")
        report = json.load(open(report_path)) \
            if os.path.isfile(report_path) else {}
        check("auto-collect run end-to-end (fakes)",
              r.status_code == 200
              and reg_now.is_collected("smart-picks", "Tea Tray")
              and report.get("summary", {}).get("collected") == 1
              and uploads_seen.get("zip") == (
                  "Video Inputs", "tea-tray.zip",
                  "smart-picks/tea-tray.zip", None)
              and uploads_seen.get("report", (None,))[0]
              == "Collect Queue"
              and app_module.state["autoCollect"]["channels"][0]
              ["queuePending"] == 0,
              repr((r.status_code, uploads_seen, report.get(
                  "summary"))))
    finally:
        app_module.scraper.auto_collect = real_auto
        for name, fn in real.items():
            setattr(app_module.uploader, name, fn)
        for path in (queue_path, zip_path):
            try:
                os.remove(path)
            except OSError:
                pass
        if state_backup is None:
            try:
                os.remove(app_module.AUTO_STATE_FILE)
            except OSError:
                pass
        else:
            with open(app_module.AUTO_STATE_FILE, "wb") as f:
                f.write(state_backup)
        app_module.auto_registry = ac.AutoCollectRegistry(
            app_module.AUTO_STATE_FILE)
        app_module.refresh_auto_collect_state()

    # Channel toggle race (2026-12-06): the toggle handler used a
    # debounced save plus an immediate state fetch, so the 1s poll
    # re-rendered the checkbox from the stale server value and the
    # click looked reverted. The handler must save immediately and
    # renders must honour the local value while the save is in
    # flight.
    html = open(os.path.join(os.path.dirname(__file__),
                             "templates", "index.html"),
                encoding="utf-8").read()
    toggle_at = html.find(
        "box.querySelectorAll('.auto-channel-toggle')")
    handler = html[toggle_at:toggle_at + 900] if toggle_at >= 0 else ""
    check("channel toggle saves immediately (no debounce race)",
          "await saveSettingsNow()" in handler
          and "saveSettingsSoon()" not in handler)
    check("channel toggle render honours in-flight local value",
          "channelTogglePending" in html
          and "effEnabled" in html)

    # Toggle visibility (2026-12-06, second report): the card
    # renders from state.autoCollect.channels, which refreshed
    # only on scheduler ticks — a saved toggle stayed invisible
    # until the next tick or an app restart. A settings save
    # must refresh the state immediately.
    with app_module.app.test_client() as client:
        before = client.get("/api/state").get_json()
        rows_before = {c["id"]: c["enabled"] for c in
                       before["autoCollect"]["channels"]}
        flipped = [dict(c, enabled=not c["enabled"])
                   for c in app_module.load_settings()["channels"]]
        client.post("/api/settings", json={"channels": flipped})
        after = client.get("/api/state").get_json()
        rows_after = {c["id"]: c["enabled"] for c in
                      after["autoCollect"]["channels"]}
        # restore
        client.post("/api/settings", json={
            "channels": [dict(c, enabled=rows_before[c["id"]])
                         for c in flipped]})
    check("settings save refreshes channel state immediately",
          rows_after == {k: not v for k, v in rows_before.items()},
          repr((rows_before, rows_after)))

    # Recollect entries (2026-12-06): a dated queue file may ask
    # to redo a keyword whose existing zip is bad or missing.
    # It stays pending despite the collected mark until a
    # collect dated on/after the queue date satisfies it, with
    # its own retry budget.
    _reg = ac.AutoCollectRegistry(
        os.path.join(os.path.dirname(__file__),
                     ".test-recollect-registry.json"))
    try:
        _reg.record_result("smart-picks", "Molcajete", "collected",
                           zip_name="molcajete.zip",
                           date="2026-12-06")
        _entry = {"keyword": "Molcajete", "recollect": True,
                  "queue_date": "2026-12-07"}
        _plain = {"keyword": "Molcajete"}
        _ok1 = (_reg.entry_pending("smart-picks", _entry)
                and not _reg.entry_pending("smart-picks", _plain))
        _reg.note_recollect_attempt("smart-picks", "Molcajete",
                                    "2026-12-07")
        _reg.note_recollect_attempt("smart-picks", "Molcajete",
                                    "2026-12-07")
        _ok2 = not _reg.entry_pending("smart-picks", _entry)
        _reg.record_result("smart-picks", "Molcajete",
                           "collected",
                           zip_name="molcajete.zip",
                           date="2026-12-07")
        _ok3 = not _reg.entry_pending("smart-picks", _entry)
        _parsed, _notes = ac.parse_queue_payload(
            {"channel": "smart-picks", "date": "2026-12-07",
             "keywords": [{"keyword": "Molcajete",
                           "recollect": True}]},
            "smart-picks")
        _ok4 = (_parsed and _parsed[0].get("recollect") is True
                and _parsed[0].get("queue_date") == "2026-12-07")
        check("recollect entry pending until satisfied, "
              "budgeted, parsed",
              _ok1 and _ok2 and _ok3 and _ok4,
              repr((_ok1, _ok2, _ok3, _ok4)))
    finally:
        try:
            os.remove(_reg.path)
        except OSError:
            pass

    # --- 2026-12-17 auto-collect fix regressions ---
    kw = "Yoga Mat Storage Rack Organizer for Small Apartment"
    check("home relevance: qualifier tokens not required",
          ac.home_org_relevance_score(
              kw, "Yoga Mat Holder Wall Mount Storage Rack "
                  "Organizer for Home Gym")[0] >= 2
          and ac.home_org_relevance_score(
              kw, "Yoga Mat Storage Rack with Wheels, Organizer "
                  "for Foam Roller and Mats")[0] >= 2)
    check("home relevance: wrong product still rejected",
          ac.home_org_relevance_score(
              kw, "Yoga Mat Non Slip Exercise Mat 6mm Thick")[0] < 2)
    chans = ac.sanitize_channels([
        {"id": "neat-habitat", "niche_profile": "bogus-profile"}])
    check("unknown niche_profile pinned to channel default",
          ac.channel_by_id(chans, "neat-habitat")["niche_profile"]
          == "home-organization", repr(chans))
    _reg2 = ac.AutoCollectRegistry(
        os.path.join(tempfile.mkdtemp(), "reg.json"))
    _reg2.record_result("neat-habitat", "Kw", "manual-needed",
                        count_attempt=False)
    check("infra manual-needed does not burn attempt",
          _reg2.attempts("neat-habitat", "Kw") == 0)
    _reg2.record_result("neat-habitat", "Kw", "manual-needed")
    check("real manual-needed burns attempt",
          _reg2.attempts("neat-habitat", "Kw") == 1)
    import app as _app
    with _app.lock:
        _before = dict(_app.state["driveUploads"])
    _app._drive_progress("collect-report-2026-12-17.json", 10, 10,
                         "neat-habitat")
    with _app.lock:
        _after = dict(_app.state["driveUploads"])
    check("report upload progress creates no ghost upload row",
          _before == _after, repr(_after))
    with _app.lock:
        _app.state["isCollectingPostData"] = True
    _claimed = _app._claim_auto_collect_start("test")
    with _app.lock:
        _app.state["isCollectingPostData"] = False
        _app.state["autoCollect"]["running"] = False
    check("auto collect claim blocked by post-data busy",
          _claimed is False)
    _orig_inner = _app._run_auto_collect_inner
    _app._run_auto_collect_inner = lambda: (_ for _ in ()).throw(
        RuntimeError("boom"))
    try:
        with _app.lock:
            _app.state["autoCollect"]["running"] = True
        _app.run_auto_collect()
        with _app.lock:
            _running = _app.state["autoCollect"]["running"]
    finally:
        _app._run_auto_collect_inner = _orig_inner
    check("run wrapper clears running flag on failure",
          _running is False)
    _app.refresh_auto_collect_state()
    with _app.lock:
        _mk = _app.state["autoCollect"].get("maxKeywords")
    check("auto state carries server maxKeywords",
          isinstance(_mk, int) and 1 <= _mk <= 100, repr(_mk))
    _tpl = open(os.path.join(BASE, "templates", "index.html"),
                encoding="utf-8").read()
    check("cap field updates scope immediately",
          "capField.addEventListener('input', () => updateAutoScope())"
          in _tpl and "function updateAutoScope" in _tpl)
    check("queue badge refreshes on auto tab open",
          "refreshQueuesOnTabOpen" in _tpl
          and "which === 'autocollect'" in _tpl)
    check("inputs log groups by channel+keyword kind",
          "r.kind === 'keyword'" in _tpl
          and "gkey" in _tpl)
    _app_src = open(os.path.join(BASE, "app.py"),
                    encoding="utf-8").read()
    check("auto run claim clears stale manual log",
          'state["inputsProgress"] = []' in _app_src)

    # --- 2026-12-18 fix round 3 regressions ---
    _kw3 = ("Slow Cooker Storage Organizer "
            "for Kitchen Cabinet Shelf")
    check("shortened query drops for-context, variant uses it",
          ac.shortened_query(_kw3)
          == "Slow Cooker Storage Organizer"
          and ac.variant_queries(_kw3)[0]
          == "Slow Cooker Storage Organizer"
          and ac.shortened_query(
              "Electric Kettle Storage Organizer "
              "for Kitchen Counter Corner")
          == "Electric Kettle Storage Organizer")
    _search_calls, _relaxed_calls, _log_lines = [], [], []

    def _empty_search(query):
        _search_calls.append(query)
        return [], False

    def _relaxed_search(query):
        _relaxed_calls.append(query)
        items = [item("B0COVER001",
                      "Slow Cooker Storage Organizer Cover "
                      "for Kitchen Cabinet", sales=999)]
        items += [item(
            f"B0RELAX00{i}",
            f"{_brands[i - 1]} Slow Cooker Storage Organizer "
            f"Holder for Kitchen Cabinet", sales=100 - i)
            for i in range(1, 7)]
        return items, False

    fill = ac.gate_fill(
        _kw3, "home-organization", _empty_search,
        verify_from({}), relaxed_search_fn=_relaxed_search,
        log_fn=_log_lines.append)
    check("zero-candidate relaxed fallback fills via dp gate",
          fill["status"] == "filled"
          and _search_calls == [_kw3]
          and _relaxed_calls == ["Slow Cooker Storage Organizer"]
          and "B0COVER001" not in fill["asins"]
          and any("0 candidates examined, retrying "
                  "relaxed/broader" in n for n in fill["notes"])
          and any("relaxed search: 7 candidates, 6 sent to "
                  "gate verify" in n for n in fill["notes"])
          and _log_lines and "retrying relaxed/broader"
          in _log_lines[0],
          repr((fill, _search_calls, _relaxed_calls)))
    fill = ac.gate_fill(
        _kw3, "home-organization", _empty_search,
        verify_from({f"B0RELAX00{i}": "mismatch"
                     for i in range(1, 7)}),
        relaxed_search_fn=_relaxed_search)
    check("relaxed fallback keeps dp gate strict",
          fill["status"] == "manual-needed"
          and fill["examined"] == 6 and fill["asins"] == []
          and all(f["status"] == "mismatch"
                  for f in fill["failures"]), repr(fill))
    # Drive badge: legacy Windows backslash registry key must
    # match the forward-slash scan relpath (onDrive flag).
    _badge_dir = os.path.join(BASE, "outputs", "smart-picks")
    os.makedirs(_badge_dir, exist_ok=True)
    _badge_zip = os.path.join(_badge_dir, "fix3-badge-test.zip")
    with open(_badge_zip, "wb") as f:
        f.write(b"z" * 321)
    _bst = os.stat(_badge_zip)
    _app.uploader._state["uploads"][
        "smart-picks\\fix3-badge-test.zip"] = {
            "project": "proj-a", "file_id": "x", "size": 321,
            "mtime": _bst.st_mtime}
    try:
        _scanned = {z["filename"]: z
                    for z in _app.scan_inputs_zips()}
        _entry = _scanned.get("fix3-badge-test.zip") or {}
        check("scan onDrive matches legacy backslash registry",
              _entry.get("relpath")
              == "smart-picks/fix3-badge-test.zip"
              and _entry.get("onDrive") is True
              and _entry.get("driveProject") == "proj-a"
              and _app._upload_is_current(
                  "smart-picks\\fix3-badge-test.zip") is True
              and _app._norm_relpath(
                  "smart-picks\\fix3-badge-test.zip")
              == "smart-picks/fix3-badge-test.zip",
              repr(_entry))
    finally:
        _app.uploader.forget_upload(
            "smart-picks/fix3-badge-test.zip")
        try:
            os.remove(_badge_zip)
        except OSError:
            pass
    check("eta range + manual wording + badge flag in template",
          "function formatEtaRange" in _tpl
          and "formatEtaRange(willRun)" in _tpl
          and "Manual run in progress..." in _tpl
          and "sched.running_source === 'manual'" in _tpl
          and "if (z.onDrive) return 'done';" in _tpl
          and "auto.running && state.status" in _tpl)
    _info = ac.next_run_info(
        __import__("datetime").datetime(2026, 12, 17, 23, 50),
        {"enabled": False, "time": "23:30"}, {},
        running=True, running_source="manual")
    check("schedule info carries manual running source",
          _info["status"] == "running"
          and _info["running_source"] == "manual"
          and _info["enabled"] is False, repr(_info))

    print(f"AUTO-COLLECT TESTS: {passed}/{total} passed")
    return 0 if passed == total else 1


def run_scheduler_tests():
    """Auto Collect scheduler (Phase B): fake-clock decision
    paths (fire / busy-wait / catch-up / missed / disabled),
    registry persistence, settings round-trip, and app tick
    integration with a faked run starter."""
    import datetime as _dt
    import tempfile

    passed = total = 0

    def check(label, ok, detail=""):
        nonlocal passed, total
        total += 1
        passed += bool(ok)
        print(f"[{total:02d}] {'PASS' if ok else 'FAIL'} {label}"
              f"{'' if ok else ' ' + detail}")

    def at(day, hh, mm):
        return _dt.datetime(2026, 12, day, hh, mm)

    SCHED = {"enabled": True, "time": "21:30", "catch_up": True}
    STARTED_EVENING = at(6, 18, 0)  # app up before the window

    # --- sanitize ---
    check("schedule sanitize defaults + bad time fallback",
          ac.sanitize_schedule(None) == ac.DEFAULT_SCHEDULE
          and ac.sanitize_schedule({"time": "25:99"})["time"]
          == "21:30"
          and ac.sanitize_schedule({"time": "9:05"})["time"]
          == "09:05"
          and ac.sanitize_schedule(
              {"enabled": False})["enabled"] is False,
          repr(ac.sanitize_schedule({"time": "25:99"})))

    # --- decision paths ---
    d = ac.scheduler_decision(at(6, 21, 30), SCHED, {},
                              app_started_at=STARTED_EVENING)
    check("scheduler fires at time",
          d["action"] == "fire" and d["source"] == "scheduled"
          and d["due_date"] == "2026-12-06", repr(d))

    d = ac.scheduler_decision(at(6, 21, 45), SCHED,
                              {"last_run_date": "2026-12-06"},
                              app_started_at=STARTED_EVENING)
    check("scheduler never double-fires",
          d["action"] == "done", repr(d))

    info = ac.next_run_info(at(6, 10, 0), SCHED,
                            {"last_run_date": "2026-12-05"},
                            app_started_at=at(6, 9, 0))
    check("morning after a run: tonight still scheduled",
          info["status"] == "scheduled"
          and info["next_run"] == "2026-12-06T21:30"
          and info["last_run_date"] == "2026-12-05", repr(info))

    d = ac.scheduler_decision(at(6, 21, 30), SCHED, {}, busy=True,
                              app_started_at=STARTED_EVENING)
    d2 = ac.scheduler_decision(at(6, 21, 45), SCHED, {},
                               app_started_at=STARTED_EVENING)
    check("busy at run time waits, fires when idle in window",
          d["action"] == "busy-wait" and d2["action"] == "fire",
          repr((d, d2)))

    d = ac.scheduler_decision(at(6, 23, 31), SCHED, {}, busy=True,
                              app_started_at=STARTED_EVENING)
    info = ac.next_run_info(at(6, 23, 31), SCHED,
                            {"missed_date": "2026-12-06"},
                            app_started_at=STARTED_EVENING)
    check("busy past window marks missed",
          d["action"] == "missed"
          and info["status"] == "missed-today"
          and info["next_run"] == "2026-12-07T21:30",
          repr((d, info)))

    d = ac.scheduler_decision(at(6, 22, 0), SCHED,
                              {"missed_date": "2026-12-06"},
                              app_started_at=STARTED_EVENING)
    check("missed night never retries",
          d["action"] == "missed", repr(d))

    d = ac.scheduler_decision(at(6, 23, 46), SCHED, {},
                              app_started_at=at(6, 23, 45))
    check("no catch-up: app starting after window is missed",
          d["action"] == "missed",
          repr(d))

    d = ac.scheduler_decision(at(7, 9, 1), SCHED,
                              {"last_run_date": "2026-12-05"},
                              app_started_at=at(7, 9, 0))
    check("no catch-up next morning: last night stays missed",
          d["action"] == "missed"
          and d["due_date"] == "2026-12-06", repr(d))

    d = ac.scheduler_decision(
        at(6, 23, 46), {**SCHED, "catch_up": False}, {},
        app_started_at=at(6, 23, 45))
    check("catch-up off: late start is missed",
          d["action"] == "missed", repr(d))

    d = ac.scheduler_decision(at(7, 2, 0), SCHED, {}, busy=True,
                              app_started_at=at(6, 23, 45))
    check("busy past window is missed (no catch-up)",
          d["action"] == "missed", repr(d))

    d = ac.scheduler_decision(at(6, 21, 30),
                              {**SCHED, "enabled": False}, {},
                              app_started_at=STARTED_EVENING)
    info = ac.next_run_info(at(6, 21, 30),
                            {**SCHED, "enabled": False}, {},
                            app_started_at=STARTED_EVENING)
    check("disabled schedule never fires",
          d["action"] == "disabled" and info["status"] == "disabled"
          and info["next_run"] == "", repr((d, info)))

    info = ac.next_run_info(at(6, 21, 35), SCHED, {},
                            running=True,
                            app_started_at=STARTED_EVENING)
    check("running status wins in UI info",
          info["status"] == "running", repr(info))

    # --- registry persistence ---
    tmp = tempfile.mkdtemp()
    reg_path = os.path.join(tmp, "auto_collect_state.json")
    reg = ac.AutoCollectRegistry(reg_path)
    reg.mark_schedule_missed("2026-12-06")
    reg.mark_schedule_run("2026-12-06", "catch-up",
                          "2026-12-06T23:46:00")
    reg.save()
    reg2 = ac.AutoCollectRegistry(reg_path)
    check("schedule state persists across reload",
          reg2.schedule_state() == {
              "missed_date": "", "last_run_date": "2026-12-06",
              "last_run_source": "catch-up",
              "last_run_at": "2026-12-06T23:46:00"},
          repr(reg2.schedule_state()))

    # --- app integration: settings + tick ---
    import app as app_module
    client = app_module.app.test_client()
    settings_backup = open(app_module.SETTINGS_FILE, "rb").read() \
        if os.path.isfile(app_module.SETTINGS_FILE) else None
    state_backup = open(app_module.AUTO_STATE_FILE, "rb").read() \
        if os.path.isfile(app_module.AUTO_STATE_FILE) else None
    real_run = app_module.run_auto_collect
    real_started = app_module.APP_STARTED_AT
    calls = []

    def fake_run():
        calls.append(1)
        with app_module.lock:
            app_module.state["autoCollect"]["running"] = False

    def wait_idle():
        for _ in range(100):
            if not app_module.state["autoCollect"].get("running"):
                return
            threading.Event().wait(0.05)

    try:
        r = client.post("/api/settings", json={
            "autoCollectSchedule": {"enabled": False,
                                    "time": "22:15",
                                    "catch_up": False}})
        saved = app_module.load_settings()
        check("schedule settings persist",
              r.status_code == 200
              and saved["autoCollectSchedule"] == {
                  "enabled": False, "time": "22:15",
                  "catch_up": False},
              repr(saved.get("autoCollectSchedule")))
        page = client.get("/").get_data(as_text=True)
        check("schedule controls rendered",
              "autoCollectScheduleEnabled" in page
              and "autoCollectScheduleTime" in page
              and "renderAutoSchedule(auto, busy)" in page)

        client.post("/api/settings", json={
            "autoCollectSchedule": SCHED})
        app_module.auto_registry = ac.AutoCollectRegistry(
            os.path.join(tmp, "tick_state.json"))
        app_module.APP_STARTED_AT = STARTED_EVENING
        app_module.run_auto_collect = fake_run

        # Busy at 21:30 -> tonight's run queues + marks; when the
        # slot frees, dispatch runs it once; no retry after.
        app_module.job_queue.clear()
        with app_module.lock:
            app_module.state["isRunning"] = True
        d = app_module._scheduler_tick(at(6, 21, 30))
        busy_ok = (d["action"] == "busy-wait" and not calls
                   and len(app_module.job_queue) == 1
                   and app_module.job_queue[0]["type"] == "autocollect")
        with app_module.lock:
            app_module.state["isRunning"] = False
        app_module._dispatch_jobs()
        wait_idle()
        reg_now = app_module.auto_registry.schedule_state()
        d2 = app_module._scheduler_tick(at(6, 21, 50))
        wait_idle()
        check("tick: busy-wait queues, dispatch fires once, no retry",
              busy_ok and calls == [1]
              and reg_now.get("last_run_date") == "2026-12-06"
              and reg_now.get("last_run_source") == "scheduled"
              and d2["action"] == "done" and calls == [1]
              and not app_module.job_queue,
              repr((d, reg_now, calls)))

        # Missed marking: fresh registry, busy through window.
        app_module.auto_registry = ac.AutoCollectRegistry(
            os.path.join(tmp, "tick_state2.json"))
        with app_module.lock:
            app_module.state["isRunning"] = True
        d = app_module._scheduler_tick(at(6, 23, 31))
        with app_module.lock:
            app_module.state["isRunning"] = False
        d2 = app_module._scheduler_tick(at(6, 23, 35))
        check("tick: missed marked once, no late fire",
              d["action"] == "missed" and d2["action"] == "missed"
              and app_module.auto_registry.schedule_state().get(
                  "missed_date") == "2026-12-06"
              and calls == [1]
              and not app_module.job_queue,
              repr((d, d2, calls)))

        # No catch-up: app starting after the window marks the
        # night missed and does not fire (once-a-day rule).
        app_module.auto_registry = ac.AutoCollectRegistry(
            os.path.join(tmp, "tick_state3.json"))
        app_module.APP_STARTED_AT = at(6, 23, 45)
        d = app_module._scheduler_tick(at(6, 23, 46))
        wait_idle()
        check("tick: late start is missed, never catch-up",
              d["action"] == "missed"
              and calls == [1]
              and app_module.auto_registry.schedule_state().get(
                  "missed_date") == "2026-12-06",
              repr((d, calls)))
        sched_info = app_module.state["autoCollect"].get(
            "schedule") or {}
        check("state carries schedule block for UI",
              sched_info.get("time") == "21:30"
              and sched_info.get("enabled") is True,
              repr(sched_info))
    finally:
        app_module.run_auto_collect = real_run
        app_module.APP_STARTED_AT = real_started
        with app_module.lock:
            app_module.state["isRunning"] = False
            app_module.state["autoCollect"]["running"] = False
        if settings_backup is None:
            try:
                os.remove(app_module.SETTINGS_FILE)
            except OSError:
                pass
        else:
            with open(app_module.SETTINGS_FILE, "wb") as f:
                f.write(settings_backup)
        if state_backup is None:
            try:
                os.remove(app_module.AUTO_STATE_FILE)
            except OSError:
                pass
        else:
            with open(app_module.AUTO_STATE_FILE, "wb") as f:
                f.write(state_backup)
        app_module.auto_registry = ac.AutoCollectRegistry(
            app_module.AUTO_STATE_FILE)
        app_module.refresh_auto_collect_state()

    # Keep-awake hold (2026-12-06): Windows' idle sleep timer
    # counts from last user input, so a 30-minute sleep setting
    # would kill a 40-minute run mid-way. The hold must cover
    # busy work and the wake-timer gap before a pending run,
    # and release once the run is done or missed.
    _sched2 = {"enabled": True, "time": "02:00", "catch_up": True}
    def _w(h, m, state=None, busy=False, sched=_sched2):
        return ac.keep_awake_wanted(
            _dt.datetime(2026, 12, 7, h, m), sched,
            state or {}, busy=busy)
    check("keep-awake: busy work holds",
          _w(15, 0, busy=True) is True)
    check("keep-awake: lead window before pending run holds",
          _w(1, 52) is True and _w(1, 45) is False)
    check("keep-awake: schedule window holds, past it releases",
          _w(2, 30) is True and _w(3, 30) is True
          and _w(4, 30) is False)
    check("keep-awake: done/missed/disabled release",
          _w(2, 30, {"last_run_date": "2026-12-07"}) is False
          and _w(2, 30, {"missed_date": "2026-12-07"}) is False
          and _w(1, 52, sched={"enabled": False,
                               "time": "02:00",
                               "catch_up": True}) is False)
    check("keep-awake: execution-state call is a safe no-op "
          "off Windows",
          app_module._set_execution_state(True) is None
          and app_module._set_execution_state(False) is None)

    print(f"SCHEDULER TESTS: {passed}/{total} passed")
    return 0 if passed == total else 1




def run_jobqueue_tests():
    """Job queue: enqueue while busy, FIFO dispatch, cancel,
    Stop-pause + Resume, Auto Collect dedupe, validation drop,
    scheduler busy-wait enqueue, and endpoint behaviour."""
    import app as app_module

    passed = total = 0

    def check(label, ok, detail=""):
        nonlocal passed, total
        total += 1
        passed += bool(ok)
        print(f"[{total:02d}] {'PASS' if ok else 'FAIL'} {label}"
              f"{'' if ok else ' ' + detail}")

    started = []
    orig = {name: getattr(app_module, name) for name in
            ("_start_scrape", "_start_verify", "_start_download",
             "_claim_auto_collect_start")}

    def fake_scrape(data):
        started.append(("scrape", data.get("keyword")))
        app_module.state["isRunning"] = True
        return True, None

    def fake_verify(data):
        started.append(("verify", None))
        app_module.state["isVerifying"] = True
        return True, None

    def fake_download(payload):
        started.append(("download",
                        [j["keyword"] for j in payload["jobs"]]))
        app_module.state["isDownloadingInputs"] = True
        return True, None

    def fake_claim(text, respect_uploads=False):
        started.append(("autocollect", text))
        app_module.state["autoCollect"]["running"] = True
        return True

    def reset():
        app_module.job_queue.clear()
        started.clear()
        st = app_module.state
        st["isRunning"] = st["isVerifying"] = False
        st["isDownloadingInputs"] = False
        st["autoCollect"]["running"] = False
        st["queuePaused"] = False
        st["results"] = [{"keyword": "k", "items": [{"asin": "B000000001"}]}]

    app_module._start_scrape = fake_scrape
    app_module._start_verify = fake_verify
    app_module._start_download = fake_download
    app_module._claim_auto_collect_start = fake_claim
    try:
        client = app_module.app.test_client()

        # Idle start runs immediately (no queue).
        reset()
        r = client.post("/api/start", json={"keyword": "chef knife"})
        check("idle scrape starts immediately",
              r.status_code == 200 and not r.get_json().get("queued")
              and started == [("scrape", "chef knife")],
              str(r.get_json()))

        # Busy start queues; dispatch on finish, FIFO.
        r = client.post("/api/download-inputs", json={
            "jobs": [{"keyword": "Air Fryer", "asins": ["B000000002"]}]})
        check("busy download queues with position",
              r.get_json().get("queued") is True
              and r.get_json().get("position") == 1,
              str(r.get_json()))
        r = client.post("/api/verify", json={})
        check("second busy job queues behind the first",
              r.get_json().get("position") == 2, str(r.get_json()))
        app_module._dispatch_jobs()
        check("dispatch waits while busy", len(started) == 1)
        app_module.state["isRunning"] = False
        app_module._dispatch_jobs()
        check("dispatch starts first queued job (FIFO)",
              started[-1] == ("download", ["Air Fryer"])
              and len(app_module.job_queue) == 1, str(started))
        app_module.state["isDownloadingInputs"] = False
        app_module._dispatch_jobs()
        check("dispatch starts next job after finish",
              started[-1][0] == "verify"
              and not app_module.job_queue, str(started))

        # Validation still instant: empty keyword never queues.
        reset()
        app_module.state["isRunning"] = True
        r = client.post("/api/start", json={"keyword": "  "})
        check("empty keyword rejected, not queued",
              r.status_code == 400 and not app_module.job_queue)

        # Cancel removes a queued job.
        r = client.post("/api/start", json={"keyword": "tea pot"})
        job_id = r.get_json()["jobId"]
        r = client.post("/api/jobs/cancel", json={"id": job_id})
        check("cancel removes queued job",
              r.get_json().get("success") is True
              and not app_module.job_queue)

        # Stop pauses dispatch; Resume restarts it.
        client.post("/api/start", json={"keyword": "tea pot"})
        client.post("/api/stop")
        app_module.state["isRunning"] = False
        app_module._dispatch_jobs()
        check("Stop pauses queue dispatch",
              app_module.state["queuePaused"] is True
              and len(app_module.job_queue) == 1
              and ("scrape", "tea pot") not in started)
        client.post("/api/jobs/resume")
        check("Resume dispatches the queued job",
              started[-1] == ("scrape", "tea pot")
              and not app_module.job_queue, str(started))

        # Auto Collect dedupes while queued.
        reset()
        app_module.state["isRunning"] = True
        client.post("/api/auto-collect/run", json={})
        r = client.post("/api/auto-collect/run", json={})
        check("queued Auto Collect dedupes",
              len(app_module.job_queue) == 1
              and r.get_json().get("queued") is True)

        # Queued verify with results gone drops with a note.
        reset()
        app_module.state["isRunning"] = True
        client.post("/api/verify", json={})
        app_module.state["results"] = []
        app_module.state["isRunning"] = False
        app_module._start_verify = orig["_start_verify"]
        app_module._dispatch_jobs()
        check("stale queued verify drops with status note",
              not app_module.job_queue
              and "dropped" in app_module.state["status"],
              app_module.state["status"])
        app_module._start_verify = fake_verify

        # Scheduler busy-wait enqueues + marks the run.
        reset()
        app_module.state["isRunning"] = True
        import datetime as _dt
        now = _dt.datetime(2026, 12, 7, 23, 35)
        app_module.APP_STARTED_AT = _dt.datetime(2026, 12, 7, 18, 0)
        sched_state = {}
        app_module.auto_registry.schedule_state = lambda: sched_state
        marked = []
        app_module.auto_registry.mark_schedule_run = (
            lambda d, s, t: marked.append((d, s)))
        app_module.auto_registry.save = lambda: None
        orig_load = app_module.load_settings
        app_module.load_settings = lambda: {
            "autoCollectSchedule": {"enabled": True, "time": "23:30",
                                    "catch_up": True}}
        try:
            decision = app_module._scheduler_tick(now)
        finally:
            app_module.load_settings = orig_load
        check("scheduler busy-wait enqueues tonight's run",
              decision["action"] == "busy-wait"
              and len(app_module.job_queue) == 1
              and app_module.job_queue[0]["type"] == "autocollect"
              and marked == [("2026-12-07", "scheduled")],
              f"{decision} {marked}")

        # State snapshot exposes queue + current job.
        app_module._sync_queue_state()
        st = client.get("/api/state").get_json()
        check("state exposes jobQueue + currentJob",
              isinstance(st.get("jobQueue"), list)
              and st.get("currentJob") == "Scraper", str(st.get("currentJob")))

        # UI: queue strip + queue-mode buttons present.
        html = open("templates/index.html").read()
        check("UI has queue strip, cancel, resume, queue labels",
              all(x in html for x in (
                  'id="jobQueueBar"', 'job-cancel-btn',
                  'id="jobQueueResumeBtn"', "'Queue Scrape'",
                  "'Queue Download'", "'Queue Run'",
                  "renderJobQueue(state)")))
    finally:
        for name, fn in orig.items():
            setattr(app_module, name, fn)
        reset()

    print(f"JOBQUEUE TESTS: {passed}/{total} passed")
    return 0 if passed == total else 1



def run_channelcap_tests():
    """Per-channel Auto Collect cap (2026-12-07 bug: the shared
    25-keyword budget let Smart Picks starve Neat Habitat to
    zero, silently). Each channel gets its own cap; a channel
    left with keywords still gets a report naming the skip."""
    import app as app_module

    passed = total = 0

    def check(label, ok, detail=""):
        nonlocal passed, total
        total += 1
        passed += bool(ok)
        print(f"[{total:02d}] {'PASS' if ok else 'FAIL'} {label}"
              f"{'' if ok else ' ' + detail}")

    channels = [
        {"id": "smart-picks", "name": "Smart Picks",
         "enabled": True, "zip_folder_name": "Video Inputs",
         "queue_folder_name": "Collect Queue",
         "drive_projects": ["amazon-tube-pro"]},
        {"id": "neat-habitat", "name": "Neat Habitat",
         "enabled": True, "zip_folder_name": "Video Inputs - NH",
         "queue_folder_name": "Collect Queue",
         "drive_projects": ["neat-habitat"]},
    ]
    queues = {
        "smart-picks": [{"keyword": f"SP Kw {i}"} for i in range(4)],
        "neat-habitat": [{"keyword": f"NH Kw {i}"} for i in range(4)],
    }
    orig = {n: getattr(app_module, n) for n in
            ("load_settings", "_channel_connected",
             "_fetch_channel_queue", "_channel_primary_project",
             "_channel_project_names", "refresh_auto_collect_state")}
    orig_uploader = {n: getattr(app_module.uploader, n) for n in
                     ("zip_name_exists", "upload_small_file")}
    orig_auto = app_module.scraper.auto_collect
    orig_registry = app_module.auto_registry
    import tempfile
    tmp = tempfile.mkdtemp(prefix="cap-test-")
    app_module.auto_registry = ac.AutoCollectRegistry(
        os.path.join(tmp, "state.json"))
    app_module.load_settings = lambda: {
        "channels": channels, "autoCollectMaxKeywords": 3}
    app_module._channel_connected = lambda ch: True
    app_module._fetch_channel_queue = (
        lambda ch, settings: (list(queues[ch["id"]]), [], []))
    app_module._channel_primary_project = lambda ch, s: "proj"
    app_module._channel_project_names = lambda ch: None
    app_module.refresh_auto_collect_state = lambda: None
    app_module.uploader.zip_name_exists = (
        lambda *a, **k: False)
    reports = []
    app_module.uploader.upload_small_file = (
        lambda path, folder, **k: reports.append(path) or "rid")
    seen_work = {}

    def fake_auto_collect(work, config, callbacks):
        for item_ in work:
            seen_work[item_["channel"]["id"]] = [
                e["keyword"] for e in item_["keywords"]]
            results = [{"keyword": e["keyword"],
                        "status": "collected",
                        "asins": ["B0FILL0001"],
                        "replacements": [], "failures": [],
                        "notes": [], "zip_name": "x.zip"}
                       for e in item_["keywords"]]
            callbacks["on_channel_done"](item_["channel"],
                                         results, [])

    app_module.scraper.auto_collect = fake_auto_collect
    try:
        app_module.run_auto_collect()
        check("cap is per channel: second channel not starved",
              len(seen_work.get("smart-picks", [])) == 3
              and len(seen_work.get("neat-habitat", [])) == 3,
              repr(seen_work))
        nh_report = os.path.join(
            app_module.AUTO_REPORTS_DIR,
            f"neat-habitat-collect-report-"
            f"{__import__('datetime').date.today().isoformat()}"
            f".json")
        nh = json.load(open(nh_report)) if os.path.isfile(
            nh_report) else {}
        check("overflow note lands in the channel report",
              any("channel cap (3)" in n
                  for n in nh.get("run_notes", [])),
              repr(nh.get("run_notes")))

        # All-skipped run still reports instead of silent finish.
        seen_work.clear()
        app_module._channel_connected = (
            lambda ch: ch["id"] == "smart-picks")
        app_module.auto_registry = ac.AutoCollectRegistry(
            os.path.join(tmp, "state2.json"))
        app_module.load_settings = lambda: {
            "channels": channels, "autoCollectMaxKeywords": 0}
        app_module.run_auto_collect()
        status = app_module.state["autoCollect"]["status"]
        check("disconnected channel is named in final status",
              "Neat Habitat" in status, status)
    finally:
        app_module.scraper.auto_collect = orig_auto
        app_module.auto_registry = orig_registry
        for n, fn in orig.items():
            setattr(app_module, n, fn)
        for n, fn in orig_uploader.items():
            setattr(app_module.uploader, n, fn)

    print(f"CHANNELCAP TESTS: {passed}/{total} passed")
    return 0 if passed == total else 1


# ---------------------------------------------------------------------------
# Post Data unit tests (no network): Top highlights + comparison
# table fixture HTML, shaping, CSV columns, zip structure.
# ---------------------------------------------------------------------------
TOP_HIGHLIGHTS_FIXTURE = """
<div><h3>Top highlights</h3><ul>
<li>✓ Absorbs water fast, keeps counters bone dry</li>
<li>✓ Folds flat for easy storage in tight spaces</li>
<li>✓ Neutral gray blends seamlessly with any kitchen</li>
<li>Summarized from product information</li>
</ul></div><h3>Product information</h3><ul><li>not a highlight</li></ul>
"""

COMPARISON_FIXTURE = """
<table><tr><th></th>
<th><a href="/Some-Ladder/dp/B0AAAAAAAA">Ladder A</a></th>
<th><a href="/Other-Ladder/dp/B0BBBBBBBB">Ladder B</a></th></tr>
<tr><th>Customer Reviews</th><td>4.5 out of 5 stars 416</td>
<td>4.5 out of 5 stars 416</td></tr>
<tr><th>Price</th><td>$67.96</td><td>$54.38</td></tr>
<tr><th>Finish</th><td>Grain-pattern finish</td><td>White Finish</td></tr>
<tr><th>Material</th><td>Aluminum</td><td>Aluminum</td></tr>
<tr><th>Open Dimensions:</th><td>27.2"L x 17.5"W x 42.3"H</td>
<td>19.9"L x 17.5"W x 33.1"H</td></tr></table>
<table><tr><th>Brand</th><td>Acme</td></tr></table>
"""


def run_post_data_tests():
    import csv as _csv
    import io as _io
    import tempfile
    import zipfile as _zipfile
    cases = []

    def check(label, cond):
        cases.append((label, bool(cond)))

    highlights = pd.parse_top_highlights_html(TOP_HIGHLIGHTS_FIXTURE)
    check("top highlights parsed (3, footnote dropped)",
          highlights == ["Absorbs water fast, keeps counters bone dry",
                         "Folds flat for easy storage in tight spaces",
                         "Neutral gray blends seamlessly with any kitchen"])
    check("top highlights absent -> []",
          pd.parse_top_highlights_html("<p>nothing</p>") == [])

    comp = pd.parse_comparison_table_html(COMPARISON_FIXTURE)
    check("comparison table found with 2 ASIN columns",
          comp and [c["asin"] for c in comp["columns"]]
          == ["B0AAAAAAAA", "B0BBBBBBBB"])
    check("comparison rows keep Customer Reviews/Price/Finish",
          comp and [r["label"] for r in comp["rows"]][:3]
          == ["Customer Reviews", "Price", "Finish"])
    check("comparison cell lookup by ASIN",
          pd.comparison_value_for(comp, "B0BBBBBBBB", "Price")
          == "$54.38")
    check("spec-only table is not a comparison table",
          pd.parse_comparison_table_html(
              "<table><tr><th>Brand</th><td>Acme</td></tr></table>")
          is None)

    raw = {
        "title": "Roborock Q7 M5+ Robot Vacuum",
        "store": {"name": "Visit the roborock Store",
                  "url": "https://www.amazon.com/stores/roborock"},
        "availability": "In Stock", "coupon": "Apply 10% coupon",
        "sales_badge": "10K+ bought in past month",
        "rating_text": "4.2 out of 5 stars",
        "review_count_text": "453 ratings",
        "rating_distribution": {"5 star": "60%"},
        "review_themes": ["Positive aspect, mapping, 210 mentions",
                          "Mixed aspect, dock size, 64 mentions",
                          "Customer Reviews, including Product Star "
                          "Ratings help customers to learn more about "
                          "the product"],
        "review_ai_summary": "Customers say the mapping is accurate "
                             "and the dock empties reliably.",
        "top_reviews": [
            {"rating": "5.0 out of 5 stars", "title": "Great mapper",
             "body": "x" * 900, "helpful": "12 people found this helpful"},
            {"rating": "2.0 out of 5 stars", "title": "Dock is loud",
             "body": "Empties at night.", "helpful": ""},
            {"rating": "", "title": "", "body": "", "helpful": ""},
        ],
        "top_highlights": highlights,
        "about": ["LiDAR mapping", "Self-empty dock"],
        "description": "Desc", "aplus_text": "A+ text",
        "info_sections": [{"heading": "Product information", "rows": [
            ["Brand", "roborock"], ["Model Name", "Q7 M5+"],
            ["Included Components", "Robot, dock"],
            ["Warranty Description", "1 year"]]}],
        "variants": [{"dimension": "color", "label": "Black",
                      "asin": "B0GXF7ZQPY", "selected": True}],
        "comparison": comp,
        "gallery_images": ["https://img.example/1.jpg"],
        "description_images": ["https://img.example/d1.jpg"],
        "tabular": {"Sold by": "Roborock Official",
                    "Ships from": "Amazon.com"},
    }
    verdict = {"status": "ok", "reason": "", "title": raw["title"],
               "price": "$299.99"}
    prod = pd.shape_product(raw, "B0GXF7ZQPY",
                            "best budget robot vacuum",
                            verdict=verdict,
                            checked_date="2026-12-14")
    check("shape: brand/model/box/warranty from info table",
          prod["brand"] == "roborock" and prod["model"] == "Q7 M5+"
          and prod["whats_in_the_box"] == "Robot, dock"
          and prod["warranty"] == "1 year")
    check("shape: internal_only price/rating/sales labelled",
          prod["internal_only"]["price"] == "$299.99"
          and prod["internal_only"]["rating"] == 4.2
          and prod["internal_only"]["review_count"] == 453
          and "never publish" in prod["internal_only"]["note"])
    check("shape: dp_verified + comparison kept",
          prod["dp_verified"] and prod["comparison_table"] == comp)
    prod["images"]["downloaded"] = [
        {"filename": "01-hero.jpg", "kind": "gallery", "url": "x"}]

    csv_text = pd.build_products_csv("best budget robot vacuum",
                                     "roundup", [prod])
    rows = list(_csv.DictReader(_io.StringIO(csv_text)))
    check("csv: 25 template columns",
          list(rows[0].keys()) == pd.CSV_COLUMNS
          and len(pd.CSV_COLUMNS) == 25)
    check("csv: row values (asin/verified/hero/internal price)",
          rows[0]["asin"] == "B0GXF7ZQPY"
          and rows[0]["dp_verified"] == "yes"
          and rows[0]["hero_image_filename"] == "01-hero.jpg"
          and rows[0]["internal_price_usd"] == "$299.99")
    check("csv: data_completeness score + missing fields",
          rows[0]["data_completeness"].count("/") == 1
          and "comparison table" not in rows[0]["missing_fields"])
    # dock_bundle: configuration variant wins, spec row is the fallback.
    check("dock_bundle from configuration variant",
          pd.dock_bundle_value({"variants": [
              {"dimension": "color", "label": "Black"},
              {"dimension": "configuration", "label": "with dock"}]})
          == "with dock")
    check("dock_bundle from spec row fallback",
          pd.dock_bundle_value({"variants": [], "product_information": [
              {"heading": "Product information",
               "rows": [["Style", "Dock bundle"]]}]}) == "Dock bundle")
    check("dock_bundle empty when listing has none",
          pd.dock_bundle_value({"variants": [], "product_information": []})
          == "")
    # data_completeness reports genuinely absent fields, not a crash.
    comp = pd.data_completeness({"exact_title": "X", "brand": "Y"})
    check("data_completeness lists missing fields",
          "title" in comp["present"] and "brand" in comp["present"]
          and "A+ content" in comp["missing"]
          and comp["score"].endswith("/14"))
    # Images are downloaded after shape_product(), so completeness must
    # be recomputed or "images" would always read missing.
    check("data_completeness counts downloaded images",
          "images" in pd.data_completeness(
              {"images": {"downloaded": [{"filename": "01-hero.jpg"}]}}
          )["present"]
          and "images" in pd.data_completeness(
              {"images": {"downloaded": []}})["missing"])

    info = pd.build_info_txt("best budget robot vacuum", "sweeppick",
                             "roundup", prod)
    check("info.txt: internal label + highlights + comparison",
          "INTERNAL ONLY" in info and "Top highlights" in info
          and "Comparison table" in info
          and "Customer Reviews:" in info)

    with tempfile.TemporaryDirectory() as tmp:
        img = os.path.join(tmp, "01-hero.jpg")
        with open(img, "wb") as f:
            f.write(b"x" * 2048)
        dest = os.path.join(
            tmp, pd.zip_filename("sweeppick",
                                 "Best Budget Robot Vacuums",
                                 "2026-12-14"))
        pd.build_post_zip(dest, "sweeppick",
                          "best budget robot vacuum", "roundup",
                          [prod], ["note line"],
                          {"B0GXF7ZQPY": [("01-hero.jpg", img)]})
        names = _zipfile.ZipFile(dest).namelist()
        check("zip filename pattern",
              os.path.basename(dest) ==
              "post-data-sweeppick-best-budget-robot-vacuums-"
              "2026-12-14.zip")
        check("zip structure (post.json/csv/notes/ASIN files/image)",
              names == ["post.json", "products.csv", "notes.txt",
                        "B0GXF7ZQPY/product.json",
                        "B0GXF7ZQPY/info.txt",
                        "B0GXF7ZQPY/images/01-hero.jpg"])
        meta = json.loads(_zipfile.ZipFile(dest).read("post.json"))
        check("post.json site/order/verdicts",
              meta["site"] == "sweeppick"
              and meta["asin_order"] == ["B0GXF7ZQPY"]
              and meta["gate_verdicts"]["B0GXF7ZQPY"]["status"]
              == "ok")

    check("parse_asins dedupes + uppercases",
          pd.parse_asins("b0gxf7zqpy, B0GXF7ZQPY B0G5Y3LN8M")
          == ["B0GXF7ZQPY", "B0G5Y3LN8M"])
    check("drive folders per site, never Video Inputs",
          pd.SITES["sweeppick"]["drive_folder"]
          == "SweepPick Post Data"
          and pd.SITES["burrpick"]["drive_folder"]
          == "BurrPick Post Data")

    # --- Resume / pacing (2026-12-14) -------------------------------
    # Post Data used to re-fetch every ASIN on every run, which is
    # what pushed it into Amazon's human-verification checkpoint.
    prev = [
        {"asin": "B0GXF7ZQPY", "exact_title": "Roborock Q7",
         "dp_verdict": {"status": "ok"},
         "images": {"downloaded": [{"filename": "01-hero.jpg"}]}},
        {"asin": "B0DEAD0001", "exact_title": "",
         "dp_verdict": {"status": "not_found"},
         "images": {"downloaded": []}},
    ]
    check("reuse: complete ASIN is reused",
          pd.find_reusable_product("B0GXF7ZQPY", prev) is not None)
    check("reuse: ASIN case-insensitive",
          pd.find_reusable_product("b0gxf7zqpy", prev) is not None)
    check("reuse: failed ASIN is never reused",
          pd.find_reusable_product("B0DEAD0001", prev) is None)
    check("reuse: unknown ASIN returns None",
          pd.find_reusable_product("B0NEW00001", prev) is None)
    check("reuse: empty history returns None",
          pd.find_reusable_product("B0GXF7ZQPY", []) is None)

    # load_existing_products / copy_reused_images round-trip.
    with tempfile.TemporaryDirectory() as tmp:
        src_zip = os.path.join(tmp, "prev.zip")
        with _zipfile.ZipFile(src_zip, "w") as zf:
            zf.writestr("B0GXF7ZQPY/product.json",
                        json.dumps(prev[0]))
            zf.writestr("B0GXF7ZQPY/images/01-hero.jpg", b"x" * 2048)
        loaded = pd.load_existing_products(src_zip)
        check("reuse: products loaded from previous zip",
              len(loaded) == 1
              and loaded[0]["asin"] == "B0GXF7ZQPY")
        check("reuse: missing zip -> []",
              pd.load_existing_products(os.path.join(tmp, "nope.zip"))
              == [])
        dest_dir = os.path.join(tmp, "out")
        os.makedirs(dest_dir)
        copied = pd.copy_reused_images(loaded[0], src_zip, dest_dir)
        check("reuse: images extracted from previous zip",
              len(copied) == 1
              and os.path.isfile(os.path.join(dest_dir, "01-hero.jpg")))

    # Pacing: the gap must be jittered, never a fixed interval.
    gaps = {pd.asin_gap_seconds() for _ in range(40)}
    check("pacing: inter-ASIN gap is jittered",
          len(gaps) > 1
          and all(pd.ASIN_GAP_SECONDS[0] <= g <= pd.ASIN_GAP_SECONDS[1]
                  for g in gaps))
    # Anti-block (2026-12-16): verify gap longer + jittered,
    # Windows UA, warmup/dwell move the mouse without raising.
    vgaps = {pd.verify_gap_seconds() for _ in range(40)}
    check("antiblock: verify gap 6-12s jittered",
          len(vgaps) > 1 and all(6.0 <= g <= 12.0 for g in vgaps))
    from scraper import Scraper as _AS
    check("antiblock: Windows UA, no Linux/126 mismatch",
          "Windows NT 10.0" in _AS._UA and "Linux" not in _AS._UA)
    class _Mouse:
        def __init__(self): self.moves = 0; self.wheels = 0
        def move(self, *a, **k): self.moves += 1
        def wheel(self, *a, **k): self.wheels += 1
    class _Page:
        url = "https://www.amazon.com/"
        def __init__(self): self.mouse = _Mouse()
        def goto(self, *a, **k): pass
    _pg = _Page()
    pd.human_warmup(_pg, rng=__import__('random').Random(3))
    pd.human_dp_dwell(_pg, rng=__import__('random').Random(3))
    check("antiblock: warmup+dwell mouse activity",
          _pg.mouse.moves >= 4 and _pg.mouse.wheels >= 3)
    class _BadPage:
        url = ""
        @property
        def mouse(self): raise RuntimeError("no mouse")
        def goto(self, *a, **k): raise RuntimeError("blocked")
    pd.human_warmup(_BadPage())
    pd.human_dp_dwell(_BadPage())
    check("antiblock: warmup/dwell failures never raise", True)
    # Slow scroll plan: small jittered steps, capped time/steps.
    import random as _random
    plan = pd.scroll_step_plan(12000, 900, rng=_random.Random(7))
    check("scroll plan: many small steps, none a viewport jump",
          len(plan) >= 5
          and all(0 < d < 900 for d, _pause in plan))
    check("scroll plan: pauses jittered within bounds",
          len({pause for _d, pause in plan}) > 1
          and all(pd.SCROLL_PAUSE_SECONDS[0] <= pause
                  <= pd.SCROLL_PAUSE_SECONDS[1]
                  for _d, pause in plan))
    check("scroll plan: capped steps + total pause",
          len(plan) <= pd.SCROLL_MAX_STEPS
          and sum(pause for _d, pause in plan)
          <= pd.SCROLL_MAX_SECONDS + 0.001)
    check("scroll plan: short/unknown page -> no scroll",
          pd.scroll_step_plan(800, 900) == []
          and pd.scroll_step_plan(0, 0) == []
          and pd.scroll_step_plan(None, None) == [])
    tall = pd.scroll_step_plan(200000, 900, rng=_random.Random(3))
    check("scroll plan: very tall page still capped",
          len(tall) <= pd.SCROLL_MAX_STEPS
          and sum(pause for _d, pause in tall)
          <= pd.SCROLL_MAX_SECONDS + 0.001)

    # Review boilerplate filter (owner zip 2026-12-14 evidence).
    boiler = [
        "Customer Reviews, including Product Star Ratings help "
        "customers to learn more about the product and decide "
        "whether it is the right product for them.",
        "To calculate the overall star rating and percentage "
        "breakdown by star, we don't use a simple average. "
        "Instead, our system considers things like how recent a "
        "review is and if the reviewer bought the item on Amazon.",
    ]
    check("review boilerplate detected",
          all(pd.is_review_boilerplate(t) for t in boiler)
          and not pd.is_review_boilerplate("Durability (123 mentions)"))
    check("review themes cleaned (boilerplate/dupes dropped)",
          pd.clean_review_themes(boiler + ["Durability (123 mentions)",
                                           "Durability (123 mentions)"])
          == ["Durability (123 mentions)"])
    check("review summary boilerplate -> empty, real kept",
          pd.clean_review_summary(boiler[0]) == ""
          and pd.clean_review_summary("Customers say it works.")
          == "Customers say it works.")
    check("shape: review summary/themes/top reviews wired internal",
          prod["internal_only"]["review_ai_summary"].startswith(
              "Customers say")
          and prod["internal_only"]["review_themes"]
          == ["Positive aspect, mapping, 210 mentions",
              "Mixed aspect, dock size, 64 mentions"]
          and len(prod["internal_only"]["top_reviews"]) == 2
          and prod["internal_only"]["top_reviews"][0]["rating"] == 5.0
          and len(prod["internal_only"]["top_reviews"][0]["body"])
          == 600)
    check("info.txt: customers say + top reviews internal label",
          "Customers say" in info
          and "Top reviews (internal only" in info
          and "never publish" in info
          and "Great mapper" in info)
    check("completeness: review summary present",
          "review summary" in pd.data_completeness(prod)["present"])

    # Comparison CSS junk cleaning (exact owner-zip string).
    junk = ("4.6 out of 5 stars .aplus-v2 "
            ".aplus-review-right-padding { padding-right: 0.1rem; } "
            "4.6 out of 5 stars 3,150")
    check("comparison CSS junk stripped + stars deduped",
          pd.clean_comparison_value(junk)
          == "4.6 out of 5 stars 3,150")
    check("comparison plain value untouched",
          pd.clean_comparison_value("$54.38") == "$54.38"
          and pd.clean_comparison_value("Aluminum") == "Aluminum")
    dirty = pd.normalize_comparison({"columns": [
        {"asin": "B0AAAAAAAA", "title": "Widget"}],
        "rows": [{"label": "Customer Reviews", "values": [junk]}]})
    check("normalize_comparison cleans cells",
          dirty["rows"][0]["values"] == ["4.6 out of 5 stars 3,150"])
    styled = pd.parse_comparison_table_html(
        "<table><tr><th></th><th><a href='/dp/B0AAAAAAAA'>W</a></th>"
        "</tr><tr><th>Customer Reviews</th><td><style>.aplus-v2 "
        "{ padding: 0; }</style>4.6 out of 5 stars 3,150</td></tr>"
        "</table>")
    check("comparison HTML parser drops <style> content",
          styled and styled["rows"][0]["values"]
          == ["4.6 out of 5 stars 3,150"])

    # Aspect serialized-state parser + reviews scroll plan
    # (owner zip 2026-12-14: summary present, themes/top empty).
    snippets = [
        '{"aspectName":"Durability","positiveCount":38,'
        '"negativeCount":7,"mentionCount":45}',
        '{"name":"Ease of assembly","sentiment":"positive",'
        '"count":21}',
        '{"name":"Unrelated Product","price":1999}',
        'not json at all {{{',
    ]
    themes = pd.parse_aspect_state(snippets)
    check("aspect state: name+counts parsed, unrelated dropped",
          themes == ["Durability (45 mentions; 38 positive, "
                     "7 negative)",
                     "Ease of assembly (21 mentions)"])
    check("aspect state: empty/garbage -> []",
          pd.parse_aspect_state([]) == []
          and pd.parse_aspect_state([None, ""]) == [])
    import random as _r2
    rplan = pd.scroll_to_reviews_plan(6000, 900, rng=_r2.Random(5))
    check("reviews scroll: gradual capped steps toward anchor",
          0 < len(rplan) <= pd.REVIEWS_SCROLL_MAX_STEPS
          and all(0 < d < 900 for d, _p in rplan)
          and sum(p for _d, p in rplan)
          <= pd.REVIEWS_SCROLL_MAX_SECONDS + 0.001)
    check("reviews scroll: past anchor scrolls up gently",
          all(d < 0 for d, _p in pd.scroll_to_reviews_plan(
              -4000, 900, rng=_r2.Random(5))))
    check("reviews scroll: in view / unknown -> no scroll",
          pd.scroll_to_reviews_plan(100, 900) == []
          and pd.scroll_to_reviews_plan(None, None) == [])
    note = pd.review_section_note({"internal_only": {
        "review_ai_summary": "Customers say it works.",
        "review_themes": [], "top_reviews": [],
        "review_debug": {"reviews_section_present": True,
                         "review_cards": 0, "aspect_elements": 0}}})
    check("review note: themes-only diagnostic, top reviews "
          "opportunistic (never flagged)",
          "aspect themes" in note and "top reviews" not in note
          and pd.review_section_note({"internal_only": {
              "review_ai_summary": "Customers say it works.",
              "review_themes": ["Positive aspect, quality, "
                                "10 mentions"],
              "top_reviews": []}}) == "")
    check("review note: complete data -> no note",
          pd.review_section_note(prod) == "")

    check("reviews reach: keeps going while anchor far below",
          pd.reviews_scroll_should_continue(5000, 900, 3, 4.0)
          and pd.reviews_scroll_should_continue(
              5000, 900, pd.REVIEWS_SCROLL_MAX_STEPS - 1, 4.0))
    check("reviews reach: stops in view / bottom / caps",
          not pd.reviews_scroll_should_continue(100, 900, 3, 4.0)
          and not pd.reviews_scroll_should_continue(
              5000, 900, 3, 4.0, near_bottom=True)
          and not pd.reviews_scroll_should_continue(
              5000, 900, pd.REVIEWS_SCROLL_MAX_STEPS, 4.0)
          and not pd.reviews_scroll_should_continue(
              5000, 900, 3, pd.REVIEWS_SCROLL_MAX_SECONDS))
    check("reviews reach: anchor missing -> scroll until bottom",
          pd.reviews_scroll_should_continue(
              900, 900, 3, 4.0, anchor_found=False)
          and not pd.reviews_scroll_should_continue(
              900, 900, 3, 4.0, near_bottom=True,
              anchor_found=False))
    check("reviews reach: caps sufficient for tall pages",
          pd.REVIEWS_SCROLL_MAX_STEPS >= 24
          and pd.REVIEWS_SCROLL_MAX_SECONDS >= 30)

    # Theme junk filter (exact owner-zip variant lines).
    # Top reviews opportunistic: parser kept, no extra scroll.
    junk_themes = [
        "Color: WhiteSize: 2 PackVerified Purchase",
        "Color: BlackSize: 2 PackVerified Purchase",
        'Size: 21"D X 12-20"W (4 Pack)Color: WhiteVerified Purchase',
        "Condition: Used - Very GoodSize: 21\"D X 12-20\"W "
        "(4 Pack)Color: WhiteVerified Purchase",
        "Style: Modern", "Pattern Name: Striped",
    ]
    real_themes = [
        "Positive aspect, quality, 1524 mentions",
        "Mixed aspect, sturdiness, 836 mentions",
        "Durability (45 mentions; 38 positive, 7 negative)",
    ]
    check("theme junk: variant/verified lines dropped, real kept",
          pd.clean_review_themes(junk_themes + real_themes)
          == real_themes
          and all(pd.is_theme_junk(t) for t in junk_themes)
          and not any(pd.is_theme_junk(t) for t in real_themes))
    card_text = ("5.0 out of 5 stars\nWorks great in our cabinet\n"
                 "Reviewed in the United States on December 1, 2026\n"
                 "Color: WhiteSize: 2 PackVerified Purchase\n"
                 "Slides smoothly and holds heavy pans without "
                 "wobbling at all.\n"
                 "12 people found this helpful")
    parsed = pd.parse_review_card_text(card_text)
    check("review card text fallback parses rating/title/body",
          parsed and parsed["title"] == "Works great in our cabinet"
          and "Slides smoothly" in parsed["body"]
          and "Verified Purchase" not in parsed["body"]
          and parsed["helpful"].startswith("12 people"))
    check("review card text fallback rejects placeholder",
          pd.parse_review_card_text(
              "Sign in to see all reviews and write a review") is None
          and pd.parse_review_card_text("") is None
          and pd.parse_review_card_text("Top reviews from the "
                                      "United States") is None)
    shaped = pd.shape_top_reviews([
        {"rating": "", "title": "", "body": "", "text": card_text},
        {"rating": "", "title": "", "body": "", "text": card_text},
        {"rating": "4.0 out of 5 stars", "title": "Good",
         "body": "Solid.", "helpful": ""}])
    check("shape top reviews: text fallback + dedupe",
          len(shaped) == 2 and shaped[0]["rating"] == 5.0
          and shaped[1]["title"] == "Good")
    mashed1 = (
        "Fantastic to install very easyReviewed in the United "
        "States on November 23, 2026Brief content visible, double "
        "tap to read full content.Full content visible, double tap "
        "to read brief content.Fantastic to install very easy and "
        "as long as you measure properly these are perfect to "
        "organize !Read moreRead lessHelpfulSending feedback..."
        "Thank you for your feedback.Sorry, we failed to record "
        "your vote. Please try againReportSending feedback..."
        "Thanks, we'll investigate in the next few days.Sorry, We "
        "failed to report this review. Please try again")
    mashed2 = (
        "A+++ So far!Reviewed in the United States on December 8, "
        "2026Brief content visible, double tap to read full "
        "content.Full content visible, double tap to read brief "
        "content.I'm going to give this a five to start off "
        "because I have not stuck anything on them yet but they "
        "were pretty easy to install and you will have no issues."
        "Read moreRead lessHelpfulSending feedback...Thank you "
        "for your feedback.")
    p1 = pd.parse_mashed_review_text(mashed1)
    p2 = pd.parse_mashed_review_text(mashed2)
    check("mashed review parse: title/body/date split, junk cut",
          p1 and p1["title"] == "Fantastic to install very easy"
          and p1["body"].startswith("Fantastic to install very "
                                    "easy and as long as")
          and p1["body"].endswith("perfect to organize !")
          and "feedback" not in p1["body"]
          and p1["review_date"] == "November 23, 2026"
          and p2 and p2["title"] == "A+++ So far!"
          and p2["body"].endswith("you will have no issues.")
          and p2["review_date"] == "December 8, 2026")
    shaped_mashed = pd.shape_top_reviews([
        {"rating": 5.0, "title": mashed1, "body": "", "helpful": ""},
        {"rating": 5.0, "title": mashed1, "body": "", "helpful": ""},
        {"rating": "", "title": "Read moreRead lessHelpfulSending "
         "feedback...Thank you for your feedback.", "body": ""}])
    check("shape top reviews: mashed title re-parsed + dedupe",
          len(shaped_mashed) == 1
          and shaped_mashed[0]["title"]
          == "Fantastic to install very easy"
          and "perfect to organize" in shaped_mashed[0]["body"]
          and shaped_mashed[0]["review_date"]
          == "November 23, 2026")
    check("mashed parse rejects junk-only / clean text",
          pd.parse_mashed_review_text(
              "Read moreRead lessHelpfulSending feedback...") is None
          and pd.parse_mashed_review_text(
              "Works great. Slides smoothly.") is None
          and pd.parse_review_card_text(card_text)["title"]
          == "Works great in our cabinet")


    # Verify-only panel helpers (2026-12-15)
    vent = pd.parse_verify_input(
        "B0DWXBCQVP, B0GXFHY7Y2\n"
        "B0G5Y3LN8M | Dreame D10 Plus Gen 2\n"
        "junk line\nB0DWXBCQVP\nB0FK2HPNCB | eufy Omni C20, wash dock")
    check("verify input parse: comma/line/expected/dedupe",
          [e["asin"] for e in vent] == ["B0DWXBCQVP", "B0GXFHY7Y2",
                                        "B0G5Y3LN8M", "B0FK2HPNCB"]
          and vent[2]["expected"] == "Dreame D10 Plus Gen 2"
          and vent[3]["expected"] == "eufy Omni C20, wash dock"
          and vent[0]["expected"] == "")
    check("verify input parse: empty/garbage",
          pd.parse_verify_input("") == []
          and pd.parse_verify_input("hello world") == [])
    check("accessory warning: replacement/filter lead",
          bool(pd.accessory_warning(
              "Replacement Dust Bags for Roborock Q7, 6 Pack"))
          and bool(pd.accessory_warning(
              "HEPA Filter Compatible with eufy Omni C20"))
          and bool(pd.accessory_warning(
              "Side Brushes for Dreame D10 Plus")))
    check("accessory warning: real product with filter mention ok",
          pd.accessory_warning(
              "Roborock Q7 M5+ Robot Vacuum with Self-Empty Dock, "
              "HEPA Filter, 10000Pa Suction") == ""
          and pd.accessory_warning(
              "eufy Omni C20 Robot Vacuum and Mop with Wash Dock") == "")
    check("expected match: model tokens",
          pd.expected_match("Roborock Q7 M5+",
                            "roborock Q7 M5+ Robot Vacuum")[0]
          and not pd.expected_match(
              "Roborock Q7 M5+", "Roborock Q7 Max Robot Vacuum")[0]
          and pd.expected_match("", "anything")[0])
    dup_rows = [
        {"asin": "B0AAAAAAAA", "title": "REALINN Pull Out Cabinet "
         "Organizer 2 Pack White"},
        {"asin": "B0BBBBBBBB", "title": "REALINN Pull Out Cabinet "
         "Organizer Black"},
        {"asin": "B0CCCCCCCC", "title": "Totally Bamboo Banana "
         "Holder Stand for Kitchen Counter"}]
    dup_warn = pd.duplicate_verify_warnings(dup_rows)
    check("duplicate variant warning",
          "B0AAAAAAAA" in dup_warn and "B0BBBBBBBB" in dup_warn
          and "B0CCCCCCCC" not in dup_warn)
    ok_row = pd.shape_verify_row(
        {"asin": "B0G5Y3LN8M", "expected": "Dreame D10 Plus Gen 2"},
        {"status": "ok", "reason": "",
         "title": "Dreame D10 Plus Gen 2 Robot Vacuum",
         "price": "$199.99"}, availability="In Stock")
    check("shape verify row ok",
          ok_row["status"] == "ok" and ok_row["stock"] == "In Stock"
          and ok_row["price"] == "$199.99" and not ok_row["warnings"])
    mm_row = pd.shape_verify_row(
        {"asin": "B0AAAAAAAA", "expected": "Roborock Q7 M5+"},
        {"status": "ok", "reason": "",
         "title": "Roborock Q7 Max Robot Vacuum", "price": ""})
    check("shape verify row expected mismatch",
          mm_row["status"] == "mismatch" and mm_row["warnings"])
    acc_row = pd.shape_verify_row(
        {"asin": "B0BBBBBBBB", "expected": ""},
        {"status": "ok", "reason": "",
         "title": "Replacement Filter for Roborock Q7", "price": ""})
    check("shape verify row accessory mismatch",
          acc_row["status"] == "mismatch")
    un_row = pd.shape_verify_row(
        {"asin": "B0CCCCCCCC", "expected": ""},
        {"status": "unavailable", "reason": "no offer",
         "title": "Some Robot Vacuum", "price": ""})
    check("shape verify row unavailable stock",
          un_row["status"] == "unavailable"
          and un_row["stock"] == "Out of stock")

    # Paste-clean helpers (2026-12-16 shortcuts; JS mirrors these)
    messy = ("1. Roborock Q7 M5+ — B0DWX69JVG\n"
             "2. Dreame D10 Plus (B0G5Y3LN8M)\n"
             "https://www.amazon.com/dp/B0GD1XTMFN/ref=sr_1_1\n"
             "duplicate B0DWX69JVG, ordinary ROBOROCKQ7 SOMETHING1")
    check("paste-clean extract: list/URL/dedupe/no false positive",
          pd.extract_asins_clean(messy)
          == ["B0DWX69JVG", "B0G5Y3LN8M", "B0GD1XTMFN"])
    check("paste-clean extract: comma/space/lowercase/isbn",
          pd.extract_asins_clean("b0dwx69jvg, B0G5Y3LN8M 0306406152")
          == ["B0DWX69JVG", "B0G5Y3LN8M", "0306406152"])
    check("paste-clean extract: empty/words only",
          pd.extract_asins_clean("") == []
          and pd.extract_asins_clean("best robot vacuum deals") == [])
    check("verify clean: model-first forms -> ASIN | Model",
          pd.clean_verify_lines(
              "Roborock Q7 M5+ — B0DWX69JVG\n"
              "Dreame D10 Plus Gen 2: B0G5Y3LN8M\n"
              "1. eufy Omni C20 (B0FK2HPNCB)\n"
              "**Yeedi C14 Pro Plus** — "
              "https://www.amazon.com/gp/product/B0GY6LJXRP")
          == ["B0DWX69JVG | Roborock Q7 M5+",
              "B0G5Y3LN8M | Dreame D10 Plus Gen 2",
              "B0FK2HPNCB | eufy Omni C20",
              "B0GY6LJXRP | Yeedi C14 Pro Plus"])
    check("verify clean: plain + ASIN|model preserved, junk dropped",
          pd.clean_verify_lines(
              "B0GD1XTMFN | eufy C10\nB0DWFZ8Q7M\njunk line here\n"
              "B0GD1XTMFN | duplicate")
          == ["B0GD1XTMFN | eufy C10", "B0DWFZ8Q7M"])
    check("zip filename preview mirrors naming + slug cap",
          pd.zip_filename("sweeppick", "Best Budget Robot Vacuum!",
                          date="2026-12-16")
          == "post-data-sweeppick-best-budget-robot-vacuum-2026-12-16.zip"
          and pd.zip_filename("burrpick", "  ", date="2026-12-16")
          == "post-data-burrpick-keyword-2026-12-16.zip"
          and len(slugify("word " * 30)) <= 60)

    # Shortcuts backend: draft settings, clear-log, clear-downloads
    import app as app_module
    client = app_module.app.test_client()
    before = app_module.load_settings()
    draft_keys = ("postDataSite", "postDataType", "postDataKeyword",
                  "postDataAsins", "postVerifyAsins", "postDataTarget",
                  "postDataAutoUpload")
    r = client.post("/api/settings", json={
        "postDataSite": "burrpick", "postDataType": "comparison",
        "postDataKeyword": "best espresso machine",
        "postDataAsins": "B0DWX69JVG\nB0G5Y3LN8M",
        "postVerifyAsins": "B0DWX69JVG | Roborock Q7 M5+",
        "postDataTarget": 2, "postDataAutoUpload": True})
    saved = app_module.load_settings()
    check("post data draft settings persist",
          r.status_code == 200
          and saved.get("postDataSite") == "burrpick"
          and saved.get("postDataType") == "comparison"
          and saved.get("postDataKeyword") == "best espresso machine"
          and saved.get("postDataAsins") == "B0DWX69JVG\nB0G5Y3LN8M"
          and saved.get("postVerifyAsins")
          == "B0DWX69JVG | Roborock Q7 M5+"
          and saved.get("postDataTarget") == 2
          and saved.get("postDataAutoUpload") is True)
    bad = app_module.sanitize_settings({
        "postDataSite": "evil", "postDataType": "nope",
        "postDataTarget": 999, "postDataKeyword": "x" * 500,
        "postDataAutoUpload": "yes"})
    check("post data draft settings sanitized",
          bad.get("postDataSite") == "sweeppick"
          and bad.get("postDataType") == "roundup"
          and bad.get("postDataTarget") == 50
          and len(bad.get("postDataKeyword") or "") == 200
          and bad.get("postDataAutoUpload") is True)
    check("post data target unparseable dropped",
          "postDataTarget" not in app_module.sanitize_settings(
              {"postDataTarget": "abc"}))
    page = client.get("/").get_data(as_text=True)
    new_ids = ["postKeywordCopyBtn", "postKeywordClearBtn",
               "postZipPreview", "postDataAsinCount", "postAsinsCopyBtn",
               "postAsinsPasteBtn", "postAsinsCleanBtn",
               "postAsinsClearBtn", "postDataTarget",
               "postVerifyTheseBtn", "postClearFormBtn",
               "postDataAutoUpload", "postDataLogElapsed",
               "postLogCopyBtn", "postLogClearBtn",
               "postDataZipsSize", "postZipsClearBtn", "postZipsSearch",
               "postVerifyCount", "postVerifyCopyBtn",
               "postVerifyPasteBtn", "postVerifyCleanBtn",
               "postVerifyClearBtn", "postVerifySummary",
               "postVerifyCopyResultsBtn", "postVerifyCopyOkBtn",
               "postVerifyCopyFailedBtn", "postVerifyReverifyBtn",
               "postVerifyRemoveFailedBtn", "toast-action"]
    check("shortcuts UI ids render exactly once",
          all(page.count(f'id="{i}"') == 1 for i in new_ids))
    check("draft restored in rendered page",
          "best espresso machine" in page
          and "B0DWX69JVG | Roborock Q7 M5+" in page)
    client.post("/api/settings",
                json={k: before.get(k) for k in draft_keys})

    with app_module.lock:
        app_module.state["postDataProgress"] = [
            {"asin": "B0DWX69JVG", "status": "done", "note": ""}]
        app_module.state["isCollectingPostData"] = False
    r = client.post("/api/post-data/clear-log")
    check("clear log empties progress",
          r.status_code == 200
          and app_module.state["postDataProgress"] == [])
    with app_module.lock:
        app_module.state["postDataProgress"] = [
            {"asin": "B0DWX69JVG", "status": "running", "note": ""}]
        app_module.state["isCollectingPostData"] = True
    r = client.post("/api/post-data/clear-log")
    check("clear log refused while collecting",
          r.status_code == 409
          and len(app_module.state["postDataProgress"]) == 1)
    with app_module.lock:
        app_module.state["isCollectingPostData"] = False
        app_module.state["postDataProgress"] = []

    with tempfile.TemporaryDirectory() as tmp:
        real_outputs = pd.OUTPUTS_DIR
        pd.OUTPUTS_DIR = tmp
        try:
            for name in ("post-data-sweeppick-a-2026-12-16.zip",
                         "other.zip", "keep.txt"):
                with open(os.path.join(tmp, name), "wb") as f:
                    f.write(b"zip")
            os.makedirs(os.path.join(tmp, "sub"))
            with open(os.path.join(tmp, "sub", "inner.zip"), "wb") as f:
                f.write(b"zip")
            fd, outside = tempfile.mkstemp(suffix=".zip")
            with os.fdopen(fd, "wb") as f:
                f.write(b"zip")
            try:
                os.symlink(outside, os.path.join(tmp, "link.zip"))
                have_symlink = True
            except (OSError, NotImplementedError):
                have_symlink = False
            with app_module.lock:
                app_module.state["isCollectingPostData"] = True
            r = client.post("/api/post-data/clear-downloads")
            check("clear downloads refused while collecting",
                  r.status_code == 409
                  and os.path.isfile(os.path.join(
                      tmp, "post-data-sweeppick-a-2026-12-16.zip")))
            with app_module.lock:
                app_module.state["isCollectingPostData"] = False
                app_module.state["postDataUploads"] = {
                    "other.zip": {"status": "uploading"}}
            r = client.post("/api/post-data/clear-downloads")
            check("clear downloads refused while uploading",
                  r.status_code == 409
                  and os.path.isfile(os.path.join(tmp, "other.zip")))
            with app_module.lock:
                app_module.state["postDataUploads"] = {}
            r = client.post("/api/post-data/clear-downloads")
            body = r.get_json() or {}
            check("clear downloads removes only top-level zips",
                  r.status_code == 200 and body.get("removed") == 2
                  and not os.path.exists(os.path.join(
                      tmp, "post-data-sweeppick-a-2026-12-16.zip"))
                  and not os.path.exists(os.path.join(tmp, "other.zip"))
                  and os.path.isfile(os.path.join(tmp, "keep.txt"))
                  and os.path.isfile(os.path.join(
                      tmp, "sub", "inner.zip")))
            check("clear downloads keeps symlink target",
                  not have_symlink or os.path.isfile(outside))
            if os.path.isfile(outside):
                os.remove(outside)
        finally:
            pd.OUTPUTS_DIR = real_outputs
            with app_module.lock:
                app_module.state["postDataZips"] = pd.scan_post_data_zips()
                app_module.state["postDataUploads"] = {}
                app_module.state["isCollectingPostData"] = False


    passed = sum(1 for _label, ok in cases if ok)
    for label, ok in cases:
        print(f"{'PASS' if ok else 'FAIL'}  {label}")
    print(f"POST-DATA TESTS: {passed}/{len(cases)} passed")
    return 0 if passed == len(cases) else 1


def run_tabs_tests():
    """Tabs shortcuts (2026-12-16): Scraper/Video Inputs/Auto
    Collect small features. No network, no Amazon."""
    import subprocess
    import tempfile
    import time as _time
    cases = []

    def check(label, ok):
        cases.append((label, bool(ok)))

    import app as app_module
    client = app_module.app.test_client()

    # -- Verify scope (re-verify failed only) --
    def _item(asin, status=None):
        item = {"asin": asin, "title": f"Product {asin}",
                "link": f"https://www.amazon.com/dp/{asin}",
                "price": "$9.99", "rating": 4.5, "reviewCount": 10,
                "sales": 100, "salesString": "100+ bought"}
        if status:
            item["verify"] = {"status": status}
        return item
    results = [
        {"keyword": "knife set", "items": [
            _item("B0AAAAAAAA", "ok"),
            _item("B0BBBBBBBB", "mismatch"),
            _item("B0CCCCCCCC")]},
        {"keyword": "air fryer", "items": [
            _item("B0DDDDDDDD", "unavailable"),
            _item("B0BBBBBBBB", "mismatch")]}]
    check("verify scope onlyFailed derives failed set deduped",
          app_module._verify_scope({"onlyFailed": True}, results)
          == ["B0BBBBBBBB", "B0DDDDDDDD"])
    check("verify scope onlyAsins validated/deduped/capped form",
          app_module._verify_scope(
              {"onlyAsins": ["b0aaaaaaaa", "junk", "B0AAAAAAAA",
                             "B0EEEEEEEE"]}, results)
          == ["B0AAAAAAAA", "B0EEEEEEEE"])
    check("verify scope absent = verify all (None)",
          app_module._verify_scope({}, results) is None
          and app_module._verify_scope({"onlyAsins": "nope"},
                                       results) is None)
    check("verify scope onlyFailed with none failed = empty",
          app_module._verify_scope(
              {"onlyFailed": True},
              [{"keyword": "k", "items": [
                  {"asin": "B0AAAAAAAA",
                   "verify": {"status": "ok"}}]}]) == [])

    # -- Remove failed endpoint --
    with app_module.lock:
        saved_results = app_module.state.get("results")
        saved_status = app_module.state.get("status")
        app_module.state["results"] = json.loads(json.dumps(results))
        app_module.state["isVerifying"] = True
    r = client.post("/api/delete-failed-asins")
    check("remove failed refused while Amazon busy",
          r.status_code == 409
          and sum(len(g["items"])
                  for g in app_module.state["results"]) == 5)
    with app_module.lock:
        app_module.state["isVerifying"] = False
    r = client.post("/api/delete-failed-asins")
    body = r.get_json() or {}
    kept = [it["asin"] for g in app_module.state["results"]
            for it in g["items"]]
    check("remove failed keeps ok + unverified only",
          r.status_code == 200 and body.get("removed") == 3
          and body.get("total") == 2
          and kept == ["B0AAAAAAAA", "B0CCCCCCCC"])
    r = client.post("/api/delete-failed-asins")
    check("remove failed again is a no-op",
          r.status_code == 200
          and (r.get_json() or {}).get("removed") == 0)
    with app_module.lock:
        app_module.state["results"] = saved_results
        app_module.state["status"] = saved_status
        app_module.state["totalCollected"] = sum(
            len(g.get("items") or []) for g in saved_results or [])
        app_module.state["duplicateAsins"] = find_duplicate_asins(
            saved_results or [])
    app_module.save_results(saved_results or [])

    # -- Clear Video Inputs log --
    with app_module.lock:
        app_module.state["inputsProgress"] = [
            {"keyword": "k", "asin": "B0AAAAAAAA",
             "status": "done", "note": "", "steps": {}}]
        app_module.state["isDownloadingInputs"] = True
    r = client.post("/api/inputs/clear-log")
    check("inputs clear log refused while downloading",
          r.status_code == 409
          and len(app_module.state["inputsProgress"]) == 1)
    with app_module.lock:
        app_module.state["isDownloadingInputs"] = False
    r = client.post("/api/inputs/clear-log")
    check("inputs clear log empties progress",
          r.status_code == 200
          and app_module.state["inputsProgress"] == [])

    # -- Manual draft settings --
    before = app_module.load_settings()
    r = client.post("/api/settings", json={
        "manualKeyword": "Air Fryer Paper Liners",
        "manualAsins": "B0AAAAAAAA\nB0BBBBBBBB"})
    saved = app_module.load_settings()
    check("manual draft settings persist",
          r.status_code == 200
          and saved.get("manualKeyword") == "Air Fryer Paper Liners"
          and saved.get("manualAsins") == "B0AAAAAAAA\nB0BBBBBBBB")
    bad = app_module.sanitize_settings({
        "manualKeyword": "x" * 500, "manualAsins": "y" * 9000,
        "unknownKey": 1})
    check("manual draft settings sanitized/capped",
          len(bad.get("manualKeyword") or "") == 200
          and len(bad.get("manualAsins") or "") == 5000
          and "unknownKey" not in bad)
    page = client.get("/").get_data(as_text=True)
    check("manual draft restored in rendered page",
          "Air Fryer Paper Liners" in page)
    client.post("/api/settings", json={
        "manualKeyword": before.get("manualKeyword") or "",
        "manualAsins": before.get("manualAsins") or ""})

    # -- New UI ids exactly once --
    new_ids = ["tabDotScraper", "tabDotInputs", "tabDotPostData",
               "tabDotAutoCollect", "mobDotScraper", "mobDotInputs",
               "mobDotPostData", "mobDotAutoCollect", "cleanKwBtn",
               "verifyTools", "verifySummaryBadge",
               "reverifyFailedBtn", "removeFailedBtn",
               "resultsToolbar", "resultsSearch", "resultsSort",
               "inputsJobsDupWarn", "manualKeywordCopyBtn",
               "manualKeywordClearBtn", "manualAsinCount",
               "manualAsinsCopyBtn", "manualAsinsPasteBtn",
               "manualAsinsCleanBtn", "manualAsinsClearBtn",
               "inputsDownloadSummary", "inputsLogElapsed",
               "inputsLogCopyBtn", "inputsLogClearBtn",
               "inputsZipsSize", "inputsZipsSearch",
               "autoLastReport", "autoReportCopyBtn",
               "driveUploadSummary", "driveRetryFailedBtn",
               "driveCancelAllBtn"]
    check("tabs shortcuts UI ids render exactly once",
          all(page.count(f'id="{i}"') == 1 for i in new_ids))
    check("results sort uses shadcn custom select",
          'id="resultsSort" class="shadcn-select" data-shadcn="true"' in page)

    # -- Last report download endpoint safety --
    with tempfile.TemporaryDirectory() as tmp:
        real_dir = app_module.AUTO_REPORTS_DIR
        app_module.AUTO_REPORTS_DIR = tmp
        try:
            for name, payload in (
                    ("smart-picks-collect-report-2026-12-15.json",
                     {"date": "2026-12-15"}),
                    ("smart-picks-collect-report-2026-12-16.json",
                     {"date": "2026-12-16"}),
                    ("smart-picks-secret.json", {"secret": True}),
                    ("other-collect-report-2026-12-16.json",
                     {"date": "x"})):
                with open(os.path.join(tmp, name), "w",
                          encoding="utf-8") as f:
                    json.dump(payload, f)
            latest = app_module._latest_report_file("smart-picks")
            check("latest report picks newest whitelisted file",
                  latest is not None
                  and os.path.basename(latest)
                  == "smart-picks-collect-report-2026-12-16.json")
            check("latest report rejects unknown/traversal channel",
                  app_module._latest_report_file("other") is None
                  and app_module._latest_report_file(
                      "../smart-picks") is None
                  and app_module._latest_report_file("") is None)
            r = client.get("/api/auto-collect/report/smart-picks")
            check("report download serves latest JSON",
                  r.status_code == 200
                  and (r.get_json() or {}).get("date")
                  == "2026-12-16")
            r = client.get("/api/auto-collect/report/nope")
            check("report download unknown channel 404",
                  r.status_code == 404)
        finally:
            app_module.AUTO_REPORTS_DIR = real_dir

    # -- Test connection endpoint (mocked Drive layer) --
    uploader = app_module.uploader
    orig_connected = uploader.channel_connected
    orig_test = uploader.test_channel_folders
    try:
        uploader.channel_connected = lambda names=None: True
        uploader.test_channel_folders = (
            lambda q, z, primary_project=None, project_names=None: {
                "project": "amazon-tube-pro",
                "queueFolder": q, "queueFolderExists": True,
                "queueFiles": 3, "zipFolder": z,
                "zipFolderExists": True, "zipFiles": 7})
        r = client.post("/api/auto-collect/test-connection",
                        json={"channel": "smart-picks"})
        body = r.get_json() or {}
        check("test connection ok via mocked Drive",
              r.status_code == 200 and body.get("ok") is True
              and body.get("queueFiles") == 3
              and body.get("zipFiles") == 7
              and bool(body.get("checkedAt")))
        r = client.post("/api/auto-collect/test-connection",
                        json={"channel": "nope"})
        check("test connection unknown channel 400",
              r.status_code == 400)
        with app_module.lock:
            app_module.state["autoCollect"]["running"] = True
        r = client.post("/api/auto-collect/test-connection",
                        json={"channel": "smart-picks"})
        check("test connection refused while auto collect runs",
              r.status_code == 409)
        with app_module.lock:
            app_module.state["autoCollect"]["running"] = False
        uploader.channel_connected = lambda names=None: False
        r = client.post("/api/auto-collect/test-connection",
                        json={"channel": "smart-picks"})
        check("test connection not-connected reported",
              r.status_code == 200
              and (r.get_json() or {}).get("ok") is False)
        # Timeout bound: slow read-only probe must not wedge.
        uploader.channel_connected = lambda names=None: True

        def slow_probe(*a, **k):
            _time.sleep(0.3)
            return {"project": "x"}
        uploader.test_channel_folders = slow_probe
        settings = app_module.load_settings()
        channel = app_module._channel_settings("smart-picks",
                                               settings)
        result = app_module._test_channel_connection(
            channel, settings, timeout=0.01)
        check("test connection timeout bounded",
              result.get("ok") is False
              and "timed out" in (result.get("error") or ""))
    finally:
        uploader.channel_connected = orig_connected
        uploader.test_channel_folders = orig_test
        with app_module.lock:
            app_module.state["autoCollect"]["running"] = False

    # -- Drive test_channel_folders is GET-only --
    with tempfile.TemporaryDirectory() as tmp:
        du = DriveUploader(tmp)
        calls = []

        class _Proj:
            name = "amazon-tube-pro"
        du._channel_primary = (
            lambda primary_project=None, project_names=None: _Proj())

        def fake_api(proj, method, path, params=None,
                     json_body=None):
            calls.append((method, path))
            q = (params or {}).get("q") or ""
            if "mimeType = 'application/vnd.google-apps.folder'" in q:
                if "Collect Queue" in q:
                    return {"files": [{"id": "q1", "name": "Collect Queue"}]}
                return {"files": [{"id": "z1", "name": "Video Inputs"}]}
            if "'q1' in parents" in q:
                return {"files": [
                    {"id": "1", "name": "queue-2026-12-16.json"},
                    {"id": "2", "name": "collect-report-2026-12-15.json"},
                    {"id": "3", "name": "notes.txt"}]}
            if "'z1' in parents" in q:
                return {"files": [
                    {"id": "4", "name": "a.zip"},
                    {"id": "5", "name": "b.zip"},
                    {"id": "6", "name": "c.txt"}]}
            return {"files": []}
        du._api = fake_api
        result = du.test_channel_folders("Collect Queue",
                                         "Video Inputs")
        check("drive folder test counts queue/zips",
              result.get("queueFolderExists") is True
              and result.get("queueFiles") == 1
              and result.get("zipFolderExists") is True
              and result.get("zipFiles") == 2
              and result.get("project") == "amazon-tube-pro")
        check("drive folder test is GET-only (read-only)",
              bool(calls)
              and all(m == "GET" for m, _p in calls))

    # -- JS logic harness (keyword clean, results sort/filter,
    #    merge job) extracted from the real page script --
    try:
        import re as _re
        with open(os.path.join(BASE, "templates", "index.html"),
                  encoding="utf-8") as f:
            html = f.read()
        script = _re.findall(r"<script>(.*?)</script>", html,
                             _re.S)[-1]

        def extract(name):
            start = script.index(f"function {name}(")
            depth = 0
            for i in range(script.index("{", start), len(script)):
                if script[i] == "{":
                    depth += 1
                elif script[i] == "}":
                    depth -= 1
                    if depth == 0:
                        return script[start:i + 1]
            raise ValueError(name)

        js = "\n".join([
            "let resultsFilter = 'all';",
            "let inputJobs = [];",
            extract("cleanKeywordEntries"),
            extract("cleanKeywordsText"),
            extract("keywordPasteIsMessy"),
            extract("parseResultPrice"),
            extract("sortResultItems"),
            extract("resultItemVisible"),
            extract("mergeInputJob"),
            """
const assert = (label, cond) => {
  if (!cond) { console.log('FAIL ' + label); process.exitCode = 1; }
  else console.log('PASS ' + label);
};
assert('kw clean numbering/bullets/comma/tab/dedupe',
  JSON.stringify(cleanKeywordsText(
    '1. Chef Knife Set\\n2) air fryer, Chef Knife Set\\n- blender\\ttoaster'))
  === JSON.stringify(['Chef Knife Set', 'air fryer', 'blender', 'toaster']));
assert('kw messy detection',
  keywordPasteIsMessy('1. a\\nb') && keywordPasteIsMessy('a, b')
  && !keywordPasteIsMessy('chef knife set\\nair fryer'));
const items = [
  {asin:'B0AAAAAAAA', sales:10, rating:4.0, reviewCount:5, price:'$30.00'},
  {asin:'B0BBBBBBBB', sales:99, rating:4.9, reviewCount:50, price:'$9.99'},
  {asin:'B0CCCCCCCC', sales:50, rating:4.5, reviewCount:20, price:'N/A'}];
assert('sort sales desc',
  sortResultItems(items, 'sales')[0].asin === 'B0BBBBBBBB');
assert('sort price asc, missing last',
  sortResultItems(items, 'price-asc').map(i => i.asin).join(',')
  === 'B0BBBBBBBB,B0AAAAAAAA,B0CCCCCCCC');
assert('sort does not mutate input order',
  items[0].asin === 'B0AAAAAAAA');
const state = {duplicateAsins: {B0BBBBBBBB: ['k1', 'k2']}};
const grp = {keyword: 'knife set'};
resultsFilter = 'duplicate';
assert('filter duplicate only',
  resultItemVisible(grp, items[1], state, '')
  && !resultItemVisible(grp, items[0], state, ''));
resultsFilter = 'failed';
assert('filter failed excludes ok/unverified',
  resultItemVisible(grp, {asin:'B0DDDDDDDD', title:'x',
    verify:{status:'mismatch'}}, state, '')
  && !resultItemVisible(grp, {asin:'B0EEEEEEEE', title:'x',
    verify:{status:'ok'}}, state, '')
  && !resultItemVisible(grp, items[0], state, ''));
resultsFilter = 'all';
assert('search matches title/asin/keyword',
  resultItemVisible(grp, {asin:'B0FFFFFFFF', title:'Big Blender'}, state, 'blender')
  && resultItemVisible(grp, items[0], state, 'knife')
  && !resultItemVisible(grp, items[0], state, 'zzz'));
let r = mergeInputJob('Knife Set',
  ['B0AAAAAAAA','B0BBBBBBBB','B0CCCCCCCC','B0DDDDDDDD',
   'B0EEEEEEEE','B0FFFFFFFF']);
assert('merge new job first5 ticked',
  !r.merged && r.job.asins.filter(a => a.checked).length === 5);
r = mergeInputJob('knife set', ['B0AAAAAAAA', 'B0GGGGGGGG']);
assert('merge existing dedupes, new unticked past 5',
  r.merged && r.added === 1 && r.job.asins.length === 7
  && r.job.asins[6].checked === false
  && inputJobs.length === 1);
inputJobs[0].asins.forEach((a, i) => { a.checked = i < 3; });
r = mergeInputJob('KNIFE SET', ['B0HHHHHHHH', 'B0IIIIIIII',
  'B0JJJJJJJJ']);
assert('merge new ticked up to 5 total',
  r.added === 3
  && r.job.asins.filter(a => a.checked).length === 5);
"""])
        proc = subprocess.run(
            ["node", "-e", js], capture_output=True, text=True,
            timeout=30)
        for line in proc.stdout.splitlines():
            if line.startswith("PASS "):
                check("js: " + line[5:], True)
            elif line.startswith("FAIL "):
                check("js: " + line[5:], False)
        check("js harness ran clean",
              proc.returncode == 0 and "PASS" in proc.stdout)
        if proc.returncode != 0:
            print(proc.stdout)
            print(proc.stderr)
    except Exception as exc:  # noqa: BLE001 - reported as failure
        check(f"js harness ran clean ({exc})", False)

    passed = sum(1 for _label, ok in cases if ok)
    for label, ok in cases:
        print(f"{'PASS' if ok else 'FAIL'}  {label}")
    print(f"TABS TESTS: {passed}/{len(cases)} passed")
    return 0 if passed == len(cases) else 1


def main():
    args = sys.argv[1:]
    if args and args[0] == "--relevance-tests":
        return run_relevance_tests()
    if args and args[0] == "--verify-tests":
        return run_verify_tests()
    if args and args[0] == "--inputs-tests":
        return run_inputs_tests()
    if args and args[0] == "--drive-tests":
        return run_drive_tests()
    if args and args[0] == "--auto-collect-tests":
        return run_auto_collect_tests()
    if args and args[0] == "--scheduler-tests":
        return run_scheduler_tests()
    if args and args[0] == "--jobqueue-tests":
        return run_jobqueue_tests()
    if args and args[0] == "--channelcap-tests":
        return run_channelcap_tests()
    if args and args[0] == "--post-data-tests":
        return run_post_data_tests()
    if args and args[0] == "--tabs-tests":
        return run_tabs_tests()
    keywords = args or ["Sourdough Starter Kit", "Salsa Bowl Set", "Turkey Baster"]
    config = {"keywords": keywords, "count": 5, "minRating": 0, "minReviews": 0,
              "minSales": 0, "minPrice": 0, "maxPrice": 0, "strictRelevance": True,
              "strictGender": True, "excludeAccessories": True,
              "excludeSponsored": True, "kitchenRelevance": True,
              "negativeKeywords": []}
    state = {"isRunning": False, "results": [], "totalCollected": 0,
             "status": "", "error": None, "block_text": None, "block_url": None}
    scraper = Scraper(state, threading.Lock())
    scraper.run(config)
    result = {"keywords": keywords, "status": state.get("status"),
              "error": state.get("error"), "block_url": state.get("block_url"),
              "block_text": state.get("block_text"),
              "totalCollected": state.get("totalCollected", 0),
              "results": state.get("results") or []}
    with open(os.path.join(BASE, "test_result.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)
    csv_content = build_csv(result["results"])
    if csv_content:
        with open(os.path.join(BASE, "amazon_products_data.csv"), "w",
                  encoding="utf-8-sig", newline="") as f:
            # build_csv already includes the BOM; write raw
            f.write(csv_content)
    print(copy_text(result["results"]) or "(no ASINs collected)")
    print(f"STATUS: {state.get('status')}")
    if state.get("block_text"):
        print("BLOCKED BY AMAZON — see test_result.json for the exact page text")
        return 2
    return 0 if result["totalCollected"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
