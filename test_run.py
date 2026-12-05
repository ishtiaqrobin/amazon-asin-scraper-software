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
from drive_upload import DriveError, DriveUploader  # noqa: E402
from scraper import (  # noqa: E402
    Scraper, build_csv, build_info_txt, build_products_json,
    build_youtube_draft, check_relevance, gate_decision,
    clean_info_sections, copy_text, find_duplicate_asins, pick_image_urls,
    pick_video_url, slugify, verdict_from_dp)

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
    v = verdict_from_dp(**base, dp_price_candidates=[
        {"text": "$49.99", "kind": "main"}])
    ok = v["price"] == "$49.99"
    passed += ok
    print(f"[07] {'PASS' if ok else 'FAIL'} main price picked ({v['price']!r})")
    v = verdict_from_dp(**base, dp_price_candidates=[
        {"text": "$138.11", "kind": "unit"},
        {"text": "$349.99", "kind": "list"},
        {"text": "$276.21", "kind": "main"}])
    ok = v["price"] == "$276.21"
    passed += ok
    print(f"[08] {'PASS' if ok else 'FAIL'} deal price beats list/unit ({v['price']!r})")
    v = verdict_from_dp(**base, dp_price_candidates=[
        {"text": "$349.99", "kind": "list"},
        {"text": "$138.11", "kind": "unit"}])
    ok = v["price"] == ""
    passed += ok
    print(f"[09] {'PASS' if ok else 'FAIL'} no main price -> empty, no guess ({v['price']!r})")
    v = verdict_from_dp(**base, dp_price_candidates=[])
    ok = v["price"] == ""
    passed += ok
    print(f"[10] {'PASS' if ok else 'FAIL'} body $ amounts ignored ({v['price']!r})")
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
    print(f"[11] {'PASS' if ok else 'FAIL'} duplicate ASINs found ({dups!r})")
    ok = find_duplicate_asins([]) == {}
    passed += ok
    print(f"[12] {'PASS' if ok else 'FAIL'} no duplicates in empty results")
    total = len(VERIFY_CASES) + 6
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
                    json={"verifyGate": False, "verifyGateOverride": True})
    saved = app_module.load_settings()
    check("gate settings persist",
          r.status_code == 200 and saved.get("verifyGate") is False
          and saved.get("verifyGateOverride") is True, repr(saved))
    client.post("/api/settings",
                json={"verifyGate": True, "verifyGateOverride": False})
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
                    should_cancel=None, record_name=None):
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
    def fake_run(name):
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
                fid = folders.get(self._proj())
                alive = fid and fid not in trashed_ids
                return self._send(200, {"files": [{"id": fid}] if alive
                                        else []})
            if path.startswith("/drive/v3/files/"):
                if self._proj() in quota_projects:
                    return self._quota()
                fid = path.rsplit("/", 1)[-1]
                if fid in trashed_ids:
                    return self._send(200, {
                        "id": fid, "trashed": True,
                        "mimeType":
                            "application/vnd.google-apps.folder"})
                if fid in folders.values():
                    return self._send(200, {
                        "id": fid, "name": "Video Inputs",
                        "trashed": False,
                        "mimeType":
                            "application/vnd.google-apps.folder"})
                return self._send(404, {"error": {"message": "nf"}})
            return self._send(404, {})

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
    srv.shutdown()
    print(f"DRIVE TESTS: {passed}/{total} passed")
    return 0 if passed == total else 1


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
