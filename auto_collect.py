"""Auto Collect: queue parsing, gate-fill with ASIN replacement,
channel config, the collected-keyword registry and run reports.

Pure logic lives here (no Playwright, no network) so the whole
auto-collect decision path is fixture-testable: the Scraper feeds
it search candidates and dp verdicts through callables, and the
app feeds it Drive queue files. The browser/Drive wiring stays in
scraper.py / app.py / drive_upload.py.

Gate-fill rule (user decision 2026-12-06): a keyword is never
skipped for a failed ASIN — the run keeps examining ranked
candidates (up to 12), then a second search with variant queries,
until 5 gate-ok ASINs are collected. Every replacement is flagged
in the report so the user can see from the Sheet what changed.
Only when 5 suitable products truly do not exist does the keyword
end as "manual-needed" (no zip upload; retried once next run).
"""

import datetime
import json
import os
import re
import time

from scraper import kitchen_relevance_score, slugify, title_signature

TARGET_ASINS = 5
MAX_EXAMINE = 12
MAX_ATTEMPTS = 2  # manual-needed keywords retry once, then stay flagged

DEFAULT_CHANNELS = [
    {
        "id": "smart-picks",
        "name": "Smart Picks",
        "drive_account_label": "Smart Picks Google account",
        "queue_folder_name": "Collect Queue",
        "zip_folder_name": "Video Inputs",
        "niche_profile": "kitchen",
        "enabled": True,
        # Empty = every connected Drive project (today's
        # primary/standby behaviour under the one account).
        "drive_projects": [],
        "amazon_tag": "smartpicks36-20",
    },
    {
        "id": "neat-habitat",
        "name": "Neat Habitat",
        "drive_account_label": "Neat Habitat Google account",
        "queue_folder_name": "Collect Queue",
        "zip_folder_name": "Video Inputs - Neat Habitat",
        "niche_profile": "home-organization",
        "enabled": False,
        # Phase D adds this account's project + Connect; until a
        # project with this name is connected the channel shows
        # "not connected" and never runs.
        "drive_projects": ["neat-habitat"],
        "amazon_tag": "",
    },
]

_CHANNEL_ID_RE = re.compile(r"[^a-z0-9-]+")


def _clean_channel_id(value, fallback):
    cid = _CHANNEL_ID_RE.sub("-", str(value or "").strip().lower())
    cid = cid.strip("-")[:40]
    return cid or fallback


def sanitize_channels(value):
    """Channel list from settings, defensively rebuilt.

    Malformed entries are dropped, ids are slugified + deduped,
    missing fields fall back to the defaults, and smart-picks is
    always present (it is the channel every existing install
    already runs). An absent/empty value yields the defaults, so
    a pre-auto-collect settings.json migrates cleanly."""
    by_id = {}
    order = []
    if isinstance(value, list):
        for item in value[:8]:
            if not isinstance(item, dict):
                continue
            cid = _clean_channel_id(item.get("id"), "")
            if not cid or cid in by_id:
                continue
            default = next((c for c in DEFAULT_CHANNELS
                            if c["id"] == cid), None)
            base = dict(default) if default else {
                "id": cid, "name": cid,
                "drive_account_label": "",
                "queue_folder_name": "Collect Queue",
                "zip_folder_name": "Video Inputs",
                "niche_profile": "kitchen",
                "enabled": False, "drive_projects": [],
                "amazon_tag": ""}
            for key in ("name", "drive_account_label",
                        "queue_folder_name", "zip_folder_name",
                        "niche_profile", "amazon_tag"):
                if item.get(key) is not None:
                    base[key] = str(item[key]).strip()[:120] \
                        or base[key]
            # Unknown profile silently fell back to the kitchen
            # scorer and rejected every home keyword; pin it to a
            # known value (the channel default) instead.
            if base["niche_profile"] not in (
                    "kitchen", "home-organization"):
                base["niche_profile"] = (
                    default["niche_profile"] if default
                    else "kitchen")
            if item.get("enabled") is not None:
                base["enabled"] = bool(item["enabled"])
            projects = item.get("drive_projects")
            if isinstance(projects, list):
                base["drive_projects"] = [
                    str(p).strip()[:80] for p in projects[:8]
                    if str(p).strip()]
            base["id"] = cid
            by_id[cid] = base
            order.append(cid)
    out = []
    for default in DEFAULT_CHANNELS:
        cid = default["id"]
        out.append(by_id.pop(cid, dict(default)))
    for cid in order:
        if cid in by_id:
            out.append(by_id[cid])
    return out


def channel_by_id(channels, channel_id):
    for channel in channels or []:
        if channel.get("id") == channel_id:
            return channel
    return None


# ---------------------------------------------------------------------------
# Niche relevance profiles
# ---------------------------------------------------------------------------
# "kitchen" is the existing engine. "home-organization" is a generic
# distinctive-token scorer with organization head signals, synonym
# groups, and consumable/accessory caps (Phase D refinement,
# user-approved 2026-12-06). Both return (score, reason) with
# score >= 2 meaning a strong match.
_ORG_HEAD_SIGNALS = {
    "organizer", "organiser", "storage", "rack", "shelf", "shelving",
    "box", "basket", "bin", "holder", "closet", "drawer", "container",
    "cabinet", "stand", "tray", "caddy", "divider", "hook", "hanger",
    "bag", "case", "tote", "crate", "mount", "cube", "dispenser",
    "carousel", "turntable", "riser", "hamper", "cart", "trolley",
    "wardrobe", "pocket",
}
_ORG_ACCESSORY_CAP = {
    "refill", "replacement", "liner", "label", "sticker", "cover",
    "sleeve",
}
_ORG_CONSUMABLE_CAP = {
    "wipe", "cleaner", "spray", "detergent", "soap", "scented",
    "candle", "bulb", "battery", "trash", "garbage", "powder",
}
# Synonym groups: a keyword token counts as present when any group
# mate appears in the title ("Storage Bins" accepts "Storage
# Boxes"). Groups are unioned where they overlap.
_ORG_SYNONYM_GROUPS = [
    {"bin", "box", "container", "tote", "crate", "basket", "hamper"},
    {"shelf", "shelving", "rack", "stand", "riser"},
    {"bag", "pouch", "case"},
    {"jar", "canister", "container"},
    {"closet", "wardrobe"},
    {"tray", "caddy", "holder"},
    {"organizer", "organiser", "divider"},
    {"cart", "trolley"},
]


def _org_synonyms(token):
    out = {token}
    for group in _ORG_SYNONYM_GROUPS:
        if token in group:
            out |= group
    return out
_STOP = {"the", "and", "for", "with", "of", "a", "an", "to", "in",
         "on", "set", "pack", "pcs", "piece", "pieces"}


def _tokens(text):
    return [w for w in re.findall(r"[a-z0-9]+", (text or "").lower())
            if len(w) > 2 and w not in _STOP]


def _singular(word):
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("es") and len(word) > 4:
        return word[:-2]
    if word.endswith("s") and len(word) > 3:
        return word[:-1]
    return word


# Context/qualifier tokens in long-tail home keywords ("...for
# Small Apartment", "...for Bedroom") describe where/how, not what
# the product is. Requiring them in the title rejected almost
# every real listing (2026-12-17: Neat Habitat 26/26 keywords
# manual-needed), so they never count as missing.
_ORG_QUALIFIER_TOKENS = {
    "small", "large", "mini", "apartment", "home", "house", "room",
    "space", "saving", "compact", "portable", "modern", "cute",
    "aesthetic", "bedroom", "bathroom", "kitchen", "closet",
    "garage", "office", "dorm", "rv", "travel", "wall", "door",
    "corner", "under", "over", "behind", "beside",
}


def home_org_relevance_score(keyword, title):
    """Generic organization scorer: 3 = keyword phrase in title,
    2 = distinctive keyword tokens (or synonyms) + a head signal
    present, 1 = weak (consumable/accessory cap or a missing
    distinctive token). Qualifier/context tokens (small,
    apartment, bedroom...) are not required, and one missing
    non-head token is tolerated when coverage is high — long-tail
    keywords otherwise match almost no real title. Cap tokens
    that are part of the keyword itself never cap ("Label
    Holder", "Soap Dispenser")."""
    kw = [_singular(w) for w in _tokens(keyword)]
    if not kw:
        return 0, "Empty keyword"
    raw_tokens = re.findall(r"[a-z0-9]+", (title or "").lower())
    sing_raw = [_singular(t) for t in raw_tokens]
    title_tokens = {_singular(w) for w in _tokens(title)}
    title_text = " ".join(_singular(w) for w in _tokens(title))
    # Head = last core token; trailing qualifiers ("...for Small
    # Apartment") are context, not the product type.
    _core_kw = [t for t in kw
                if t not in _ORG_QUALIFIER_TOKENS] or kw
    head = _core_kw[-1]
    head_pos = next((i for i, t in enumerate(sing_raw)
                     if t in _org_synonyms(head)), None)
    phrase = " ".join(kw) in title_text

    def _capped(cap_set, after_head_window=False):
        for pos, tok in enumerate(sing_raw):
            if tok not in cap_set or tok in kw:
                continue
            if head_pos is None or pos < head_pos:
                return True
            if "for" in sing_raw[:head_pos + 1]:
                return True
            if pos == len(sing_raw) - 1:
                return True
            if after_head_window and pos <= head_pos + 2 \
                    and "with" not in sing_raw[head_pos:pos]:
                return True
        return False

    # Consumable cap: "Trash Bags" is not a storage product.
    # An exact phrase match with the consumable named only
    # after it ("Storage Bins with Trash Bags") stays a match.
    consumable = _capped(_ORG_CONSUMABLE_CAP)
    if consumable and phrase:
        consumable = any(
            tok in _ORG_CONSUMABLE_CAP and tok not in kw
            and (head_pos is None or pos < head_pos)
            for pos, tok in enumerate(sing_raw))
    if consumable:
        return 1, "Consumable, not an organization product"
    # Accessory cap: "Replacement Liner for Closet Organizer"
    # and "Shoe Rack Cover" are accessories, not the product.
    # "Storage Box with Label Holder" keeps its score: the
    # label holder is a feature named after "with".
    accessory = _capped(_ORG_ACCESSORY_CAP, after_head_window=True)
    if phrase and not accessory:
        return 3, ""
    core = [t for t in kw if t not in _ORG_QUALIFIER_TOKENS] or kw
    missing = [t for t in core
               if not (_org_synonyms(t) & title_tokens)]
    signals = _ORG_HEAD_SIGNALS | {head}
    has_signal = bool(title_tokens & signals)
    head_present = bool(_org_synonyms(head) & title_tokens)
    coverage = (len(core) - len(missing)) / len(core) if core else 0
    # Strong: all core tokens, or all-but-one non-head token with
    # high coverage (long-tail keywords name features titles omit).
    strong = has_signal and head_present and (
        not missing
        or (len(missing) == 1 and missing[0] != head
            and coverage >= 0.7))
    if strong:
        if accessory:
            return 1, "Accessory for the keyword, not the product itself"
        return 2, ""
    if missing:
        return 1, f'Keyword token missing: "{missing[0]}"'
    return 1, f"Missing product type: {head}"


def relevance_score_for_profile(profile, keyword, title):
    if profile == "home-organization":
        return home_org_relevance_score(keyword, title)
    return kitchen_relevance_score(keyword, title)


def rank_candidates(profile, keyword, items, min_score=2):
    """Strong-relevance candidates in collect order.

    Drops weak matches (score < min_score), duplicate ASINs and
    duplicate listings (same title signature), then sorts by
    relevance, sales, reviews, rating — the same order the
    Scraper tab uses."""
    ranked, seen_asins, seen_sigs = [], set(), set()
    for item in items or []:
        asin = str(item.get("asin") or "").strip().upper()
        title = item.get("title") or ""
        if not asin or asin in seen_asins:
            continue
        score, _reason = relevance_score_for_profile(
            profile, keyword, title)
        if score < min_score:
            continue
        sig = title_signature(title)
        if sig and sig in seen_sigs:
            continue
        seen_asins.add(asin)
        if sig:
            seen_sigs.add(sig)
        ranked.append({**item, "asin": asin, "relevanceScore": score})
    ranked.sort(key=lambda b: (-b.get("relevanceScore", 2),
                               -b.get("sales", 0),
                               -b.get("reviewCount", 0),
                               -b.get("rating", 0)))
    return ranked


def fallback_candidates(profile, keyword, items):
    """Candidates for the zero-candidate relaxed retry.

    Search-card titles can be truncated or name the location
    differently, so a score-1 card may still pass on its full dp
    title. Those cards go to the (unchanged, strict) dp gate.
    Consumable/accessory caps stay out — the dp gate would only
    reject them — as do score-0 cards."""
    ranked, seen_asins, seen_sigs = [], set(), set()
    for item in items or []:
        asin = str(item.get("asin") or "").strip().upper()
        title = item.get("title") or ""
        if not asin or asin in seen_asins:
            continue
        score, reason = relevance_score_for_profile(
            profile, keyword, title)
        if score < 1:
            continue
        if score < 2 and reason.startswith(
                ("Consumable", "Accessory")):
            continue
        if profile == "home-organization" and score < 2:
            # The scorer's cap can be masked by a missing-token
            # reason ("Organizer Cover ..." -> missing "shelf");
            # a cap token named before any "with ..." feature
            # still marks an accessory/consumable, not the
            # product. Keyword's own cap tokens are exempt.
            kw_tokens = {_singular(w) for w in _tokens(keyword)}
            raw = [_singular(t) for t in
                   re.findall(r"[a-z0-9]+", title.lower())]
            cap_at = [i for i, t in enumerate(raw)
                      if t in (_ORG_ACCESSORY_CAP
                               | _ORG_CONSUMABLE_CAP)
                      and t not in kw_tokens]
            if cap_at and not ("with" in raw
                               and raw.index("with") < cap_at[0]):
                continue
        sig = title_signature(title)
        if sig and sig in seen_sigs:
            continue
        seen_asins.add(asin)
        if sig:
            seen_sigs.add(sig)
        ranked.append({**item, "asin": asin, "relevanceScore": score})
    ranked.sort(key=lambda b: (-b.get("relevanceScore", 2),
                               -b.get("sales", 0),
                               -b.get("reviewCount", 0),
                               -b.get("rating", 0)))
    return ranked


def shortened_query(keyword):
    """Broader search query: drop the trailing "for ..." context
    ("Electric Kettle Storage Organizer for Kitchen Counter
    Corner" -> "Electric Kettle Storage Organizer"). The exact
    long-tail query often surfaces the appliance itself instead
    of organizer products. "" when nothing can be dropped."""
    kw = " ".join(str(keyword or "").split())
    m = re.search(r"\s+for\s+", kw, flags=re.IGNORECASE)
    if not m:
        return ""
    head = kw[:m.start()].strip()
    if len(head.split()) < 2 or head.lower() == kw.lower():
        return ""
    return head


# ---------------------------------------------------------------------------
# Queue files
# ---------------------------------------------------------------------------
def parse_queue_payload(data, channel_id):
    """One queue JSON -> ([{keyword, type}], notes).

    Defensive: a wrong-channel file, malformed entries and
    duplicate keywords are skipped with a note, never a crash.
    Queue format: {"channel": "smart-picks", "date": "2026-12-06",
    "keywords": [{"keyword": "...", "type": "Generic"}]} — plain
    strings in the keywords list are accepted too."""
    notes = []
    if not isinstance(data, dict):
        return [], ["queue file is not a JSON object — skipped"]
    file_channel = str(data.get("channel") or "").strip()
    if file_channel and file_channel != channel_id:
        return [], [f"queue file is for channel '{file_channel}', "
                    f"not '{channel_id}' — skipped"]
    raw = data.get("keywords")
    if not isinstance(raw, list):
        return [], ["queue file has no keywords list — skipped"]
    queue_date = str(data.get("date") or "").strip()[:10]
    entries, seen = [], set()
    for item in raw[:200]:
        recollect = False
        if isinstance(item, dict):
            keyword = str(item.get("keyword") or "").strip()[:200]
            ktype = str(item.get("type") or "").strip()[:40]
            recollect = bool(item.get("recollect"))
        elif isinstance(item, str):
            keyword = item.strip()[:200]
            ktype = ""
        else:
            notes.append("non-text keyword entry skipped")
            continue
        if not keyword:
            notes.append("empty keyword entry skipped")
            continue
        key = keyword.lower()
        if key in seen:
            notes.append(f"duplicate keyword skipped: {keyword}")
            continue
        seen.add(key)
        entries.append({"keyword": keyword, "type": ktype,
                        "recollect": recollect,
                        "queue_date": queue_date})
    return entries, notes


def variant_queries(keyword):
    """Deterministic second-search queries for gate-fill: the
    shortened (context-free) query first for long-tail keywords,
    then drop a trailing qualifier, or add "set" when the
    keyword has none. At most two variants, never the keyword
    itself. (Before 2026-12-18 the only variant for "... for
    Kitchen Cabinet Shelf" was the even longer "... set", which
    rescued nothing.)"""
    kw = " ".join(str(keyword or "").split())
    if not kw:
        return []
    lower = kw.lower()
    variants = []
    short = shortened_query(kw)
    if short:
        variants.append(short)
    for suffix in (" set", " kit", " pack", " bundle"):
        if lower.endswith(suffix) and len(kw) > len(suffix) + 3:
            variants.append(kw[: -len(suffix)].strip())
            break
    if not any(lower.endswith(s) for s in (" set", " kit", " pack")):
        variants.append(f"{kw} set")
    out, seen = [], set()
    for v in variants:
        if v and v.lower() != lower and v.lower() not in seen:
            seen.add(v.lower())
            out.append(v)
    return out[:2]


# ---------------------------------------------------------------------------
# Gate-fill
# ---------------------------------------------------------------------------
def gate_fill(keyword, profile, search_fn, verify_fn,
              target=TARGET_ASINS, max_examine=MAX_EXAMINE,
              cancelled_fn=None, relaxed_search_fn=None,
              log_fn=None):
    """Collect `target` gate-ok ASINs for one keyword.

    search_fn(query) -> (items, blocked): raw search items plus a
    block flag. verify_fn(asin, title) -> verdict dict with
    status/reason (ok | mismatch | unavailable | not_found |
    blocked | load_error). Candidates are relevance-ranked and
    examined in order; a failed ASIN among the first `target`
    examined is paired with the next accepted ASIN as its
    replacement. When the first search runs dry, variant queries
    feed a second search. When it examines ZERO candidates (the
    search-stage relevance filter rejected every card, seen
    2026-12-17 on long-tail organizer keywords), one relaxed
    retry runs instead: shortened query, no search-stage
    relevance filter, score-1 cards allowed through to the dp
    gate — which stays the strict judge, unchanged. At most one
    extra search page-set, only on zero examined. A blocked
    verdict (or blocked search) stops everything — never
    bypassed."""
    accepted, replacements, failures = [], [], []
    pending_failures = []
    seen_asins = set()
    examined = 0
    blocked = False
    notes = []

    def examine(batch, source):
        nonlocal examined, blocked
        for cand in batch:
            if blocked or len(accepted) >= target:
                return
            if cancelled_fn and cancelled_fn():
                return
            if examined >= max_examine:
                return
            asin = cand["asin"]
            if asin in seen_asins:
                continue
            seen_asins.add(asin)
            index = examined
            examined += 1
            verdict = verify_fn(asin, cand.get("title") or "") or {}
            status = verdict.get("status") or "load_error"
            if status == "blocked":
                blocked = True
                failures.append({"asin": asin, "status": status,
                                 "reason": verdict.get("reason", ""),
                                 "source": source})
                return
            if status == "ok":
                accepted.append(asin)
                if index >= target and pending_failures:
                    failed = pending_failures.pop(0)
                    replacements.append({
                        "failed_asin": failed["asin"],
                        "gate_status": failed["status"],
                        "reason": failed["reason"],
                        "replacement_asin": asin,
                        "source": source})
            else:
                entry = {"asin": asin, "status": status,
                         "reason": verdict.get("reason", ""),
                         "source": source}
                failures.append(entry)
                if index < target:
                    pending_failures.append(entry)

    items, search_blocked = search_fn(keyword)
    if search_blocked:
        blocked = True
    else:
        ranked = rank_candidates(profile, keyword, items)
        notes.append(
            f"search: {len(items or [])} candidates, "
            f"{len(ranked)} passed relevance")
        examine(ranked, "candidate")

    fallback_used = False
    if not blocked and len(accepted) < target and examined == 0 \
            and relaxed_search_fn is not None \
            and not (cancelled_fn and cancelled_fn()):
        fallback_used = True
        query = shortened_query(keyword) or keyword
        msg = (f"search: 0 candidates examined, retrying "
               f"relaxed/broader: \"{query}\"")
        notes.append(msg)
        if log_fn:
            log_fn(msg)
        items, search_blocked = relaxed_search_fn(query)
        if search_blocked:
            blocked = True
        else:
            fresh = [i for i in (items or [])
                     if str(i.get("asin") or "").strip().upper()
                     not in seen_asins]
            ranked = fallback_candidates(profile, keyword, fresh)
            notes.append(
                f"relaxed search: {len(items or [])} candidates, "
                f"{len(ranked)} sent to gate verify")
            examine(ranked, "relaxed-search")

    if not blocked and not fallback_used \
            and len(accepted) < target \
            and not (cancelled_fn and cancelled_fn()):
        for variant in variant_queries(keyword):
            if len(accepted) >= target or examined >= max_examine:
                break
            items, search_blocked = search_fn(variant)
            if search_blocked:
                blocked = True
                break
            fresh = [i for i in (items or [])
                     if str(i.get("asin") or "").strip().upper()
                     not in seen_asins]
            ranked = rank_candidates(profile, keyword, fresh)
            notes.append(
                f"second search \"{variant}\": "
                f"{len(items or [])} candidates, "
                f"{len(ranked)} passed relevance")
            examine(ranked, "second-search")

    if blocked:
        status = "blocked"
    elif len(accepted) >= target:
        status = "filled"
    else:
        status = "manual-needed"
        notes.append(
            f"only {len(accepted)}/{target} gate-ok ASINs found "
            f"after examining {examined} candidates")
    return {"status": status, "asins": accepted,
            "replacements": replacements, "failures": failures,
            "examined": examined, "notes": notes}


# ---------------------------------------------------------------------------
# Registry (auto_collect_state.json)
# ---------------------------------------------------------------------------
class AutoCollectRegistry:
    """Durable auto-collect bookkeeping: which queue files were
    processed, which keywords are collected per channel, attempt
    counts for manual-needed retries, and the last queue snapshot
    (for the UI pending counts). Saved atomically."""

    def __init__(self, path):
        self.path = path
        self.data = self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for key in ("processed_queue_files", "collected",
                            "attempts", "queue_snapshot",
                            "last_reports", "schedule"):
                    if not isinstance(data.get(key), dict):
                        data[key] = {}
                return data
        except (OSError, ValueError):
            pass
        return {"processed_queue_files": {}, "collected": {},
                "attempts": {}, "queue_snapshot": {},
                "last_reports": {}, "schedule": {}}

    def save(self):
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=1)
            os.replace(tmp, self.path)
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass

    # -- queue files -------------------------------------------------
    def queue_file_processed(self, channel_id, file_id):
        return file_id in (self.data["processed_queue_files"]
                           .get(channel_id) or [])

    def mark_queue_file(self, channel_id, file_id):
        files = self.data["processed_queue_files"].setdefault(
            channel_id, [])
        if file_id not in files:
            files.append(file_id)
            del files[:-100]

    def set_queue_snapshot(self, channel_id, snapshot):
        """snapshot: {file_id: [keyword, ...]} from the last queue
        listing, so the UI can show pending counts without a
        Drive call on every poll."""
        self.data["queue_snapshot"][channel_id] = snapshot

    # -- keywords ----------------------------------------------------
    def collected_entry(self, channel_id, keyword):
        return (self.data["collected"].get(channel_id) or {}).get(
            (keyword or "").strip().lower())

    def is_collected(self, channel_id, keyword):
        return self.collected_entry(channel_id, keyword) is not None

    def attempts(self, channel_id, keyword):
        return int((self.data["attempts"].get(channel_id) or {})
                   .get((keyword or "").strip().lower(), 0))

    def keyword_terminal(self, channel_id, keyword):
        """Collected, or manual-needed with retries exhausted."""
        if self.is_collected(channel_id, keyword):
            return True
        return self.attempts(channel_id, keyword) >= MAX_ATTEMPTS

    def recollect_attempts(self, channel_id, keyword, queue_date):
        rec = (self.data.get("recollect_attempts", {})
               .get(channel_id) or {}).get(
                   (keyword or "").strip().lower()) or {}
        if rec.get("queue_date") != queue_date:
            return 0
        return int(rec.get("count", 0))

    def note_recollect_attempt(self, channel_id, keyword,
                               queue_date):
        per = self.data.setdefault(
            "recollect_attempts", {}).setdefault(channel_id, {})
        key = (keyword or "").strip().lower()
        count = self.recollect_attempts(channel_id, keyword,
                                        queue_date)
        per[key] = {"queue_date": queue_date, "count": count + 1}

    def entry_pending(self, channel_id, entry):
        """One queue entry still to attempt. A "recollect" entry
        (a dated queue file asking to redo a keyword whose old
        zip is bad or missing) is pending even when the keyword
        is already collected — until a collect dated on/after
        the queue file's date satisfies it, with its own retry
        budget so a failing recollect cannot loop forever."""
        keyword = (entry or {}).get("keyword")
        if (entry or {}).get("recollect"):
            queue_date = (entry or {}).get("queue_date") or ""
            coll = self.collected_entry(channel_id, keyword)
            if coll is not None and queue_date \
                    and (coll.get("date") or "") >= queue_date:
                return False
            if not queue_date:
                return not self.keyword_terminal(channel_id,
                                                 keyword)
            return self.recollect_attempts(
                channel_id, keyword, queue_date) < MAX_ATTEMPTS
        return not self.keyword_terminal(channel_id, keyword)

    def pending_keywords(self, channel_id, entries):
        """Queue entries still to attempt: not collected and with
        retries left. Blocked/not-attempted keywords carry no
        attempt, so they stay pending for the next run."""
        return [e for e in entries or []
                if self.entry_pending(channel_id, e)]

    def pending_count(self, channel_id):
        snapshot = self.data["queue_snapshot"].get(channel_id) or {}
        entries = []
        for file_id, kws in snapshot.items():
            if self.queue_file_processed(channel_id, file_id):
                continue
            for k in kws or []:
                entries.append(k if isinstance(k, dict)
                               else {"keyword": k})
        seen, pending = set(), 0
        for entry in entries:
            key = (entry.get("keyword") or "").strip().lower()
            if not key or key in seen:
                continue
            seen.add(key)
            if self.entry_pending(channel_id, entry):
                pending += 1
        return pending

    def record_result(self, channel_id, keyword, status, asins=None,
                      zip_name="", date="", count_attempt=True):
        """Record one keyword outcome. collected* statuses mark the
        keyword collected (duplicate guard); manual-needed counts
        an attempt unless count_attempt is False (infrastructure
        errors — browser/search/Drive hiccups — must not burn the
        keyword's 2-attempt budget); blocked / not-attempted
        record nothing, so the keyword retries cleanly next run."""
        key = (keyword or "").strip().lower()
        if not key:
            return
        if status in ("collected", "collected-with-replacements"):
            self.data["collected"].setdefault(channel_id, {})[key] = {
                "keyword": keyword, "asins": list(asins or []),
                "zip_name": zip_name, "date": date, "status": status}
        elif status == "manual-needed" and count_attempt:
            per = self.data["attempts"].setdefault(channel_id, {})
            per[key] = int(per.get(key, 0)) + 1

    def set_last_report(self, channel_id, summary):
        self.data["last_reports"][channel_id] = summary

    def last_report(self, channel_id):
        return self.data["last_reports"].get(channel_id) or {}

    # -- scheduler (Phase B) -----------------------------------------
    def schedule_state(self):
        """{last_run_date, last_run_at, last_run_source,
        missed_date} — the scheduler's durable memory, so a
        restart never double-fires or forgets a missed night."""
        return dict(self.data.get("schedule") or {})

    def mark_schedule_run(self, due_date, source, at=""):
        """Record that the scheduled run for due_date started.
        Marked at start (not at finish) so a blocked or crashed
        run never auto-retries that night; pending keywords stay
        pending for the next night or a manual run."""
        sched = self.data.setdefault("schedule", {})
        sched["last_run_date"] = due_date
        sched["last_run_source"] = source
        sched["last_run_at"] = at
        if sched.get("missed_date") == due_date:
            sched["missed_date"] = ""

    def mark_schedule_missed(self, due_date):
        sched = self.data.setdefault("schedule", {})
        sched["missed_date"] = due_date


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------
def report_filename(date):
    return f"collect-report-{date}.json"


def build_report(channel, date, results, run_notes=None):
    """Run report for one channel. results: per-keyword dicts with
    keyword/status/asins/replacements/notes/zip_name. The same
    JSON lands in the channel's Drive queue folder and locally;
    Muse turns it into the Sheet flags + morning summary."""
    counts = {"collected": 0, "collected-with-replacements": 0,
              "manual-needed": 0, "blocked": 0, "not-attempted": 0}
    for result in results or []:
        status = result.get("status") or "manual-needed"
        counts[status] = counts.get(status, 0) + 1
    return {
        "channel": channel.get("id", ""),
        "channel_name": channel.get("name", ""),
        "date": date,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "summary": {"total": len(results or []), **counts},
        "run_notes": list(run_notes or []),
        "keywords": [{
            "keyword": r.get("keyword", ""),
            "status": r.get("status", ""),
            "asins": list(r.get("asins") or []),
            "replacements": list(r.get("replacements") or []),
            "failures": list(r.get("failures") or []),
            "notes": list(r.get("notes") or []),
            "zip_name": r.get("zip_name", ""),
        } for r in results or []],
    }


def report_summary_line(report):
    summary = (report or {}).get("summary") or {}
    done = summary.get("collected", 0) \
        + summary.get("collected-with-replacements", 0)
    parts = [f"{done}/{summary.get('total', 0)} collected"]
    if summary.get("collected-with-replacements"):
        parts.append(
            f"{summary['collected-with-replacements']} with "
            f"replacements")
    if summary.get("manual-needed"):
        parts.append(f"{summary['manual-needed']} manual-needed")
    if summary.get("blocked"):
        parts.append(f"{summary['blocked']} blocked")
    if summary.get("not-attempted"):
        parts.append(f"{summary['not-attempted']} not attempted")
    return ", ".join(parts)


def zip_name_for_keyword(keyword):
    return f"{slugify(keyword)}.zip"


# ---------------------------------------------------------------------------
# Scheduler (Phase B)
# ---------------------------------------------------------------------------
# One scheduled run per night at a PC-local time (default 21:30,
# 30 minutes after the keyword cron). The decision is a pure
# function of (now, schedule, persisted state, busy, app start)
# so every path — fire, busy-wait, catch-up, missed — is
# fake-clock testable. The app ticks it once a minute.
#
# Rules:
# - The "due date" is today once the scheduled time has passed,
#   else yesterday (so a PC that was off all night still owes
#   last night's run).
# - Fire window: [scheduled time, +2h). Busy (scrape / verify /
#   download / upload / auto-collect running) waits, retrying
#   each tick until the window ends.
# - Past the window: if the app itself only started after the
#   window (PC/app was off), catch-up fires once within 2h of
#   app start. Otherwise the night is
#   marked missed — honestly, in the UI — and never retried.
# - A fired run is marked at start, so a blocked (CAPTCHA) or
#   crashed run does not auto-retry that night.
DEFAULT_SCHEDULE = {"enabled": True, "time": "21:30",
                    "catch_up": True}
SCHEDULE_WINDOW = datetime.timedelta(hours=2)
CATCH_UP_GRACE = datetime.timedelta(hours=2)

_SCHEDULE_TIME_RE = re.compile(r"\s*(\d{1,2}):(\d{2})\s*")


def parse_schedule_time(value):
    """'21:30' -> (21, 30); anything malformed -> None."""
    match = _SCHEDULE_TIME_RE.fullmatch(str(value or ""))
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    return hour, minute


def sanitize_schedule(value):
    """Schedule settings from settings.json / the UI, defensively
    rebuilt: a bad time falls back to 21:30, missing keys to the
    defaults (enabled, catch-up on)."""
    out = dict(DEFAULT_SCHEDULE)
    if isinstance(value, dict):
        if value.get("enabled") is not None:
            out["enabled"] = bool(value["enabled"])
        if value.get("catch_up") is not None:
            out["catch_up"] = bool(value["catch_up"])
        parsed = parse_schedule_time(value.get("time"))
        if parsed:
            out["time"] = f"{parsed[0]:02d}:{parsed[1]:02d}"
    return out


def _parse_date(value):
    try:
        return datetime.date.fromisoformat(str(value or ""))
    except ValueError:
        return None


def scheduler_decision(now, schedule, sched_state, busy=False,
                       app_started_at=None):
    """What the scheduler should do at `now` (naive local time).

    Returns {action, due_date, source, next_run, window_end}:
    action is disabled | wait | fire | busy-wait | done | missed.
    "fire" carries source "scheduled" or "catch-up". The caller
    persists mark_schedule_run on a successful fire claim and
    mark_schedule_missed on a missed decision."""
    sched = sanitize_schedule(schedule)
    hour, minute = parse_schedule_time(sched["time"])
    today = now.date()
    sched_today = datetime.datetime.combine(
        today, datetime.time(hour, minute))
    due = today if now >= sched_today else today - datetime.timedelta(days=1)
    due_start = datetime.datetime.combine(
        due, datetime.time(hour, minute))
    window_end = due_start + SCHEDULE_WINDOW
    next_run = sched_today if now < sched_today \
        else sched_today + datetime.timedelta(days=1)
    base = {"due_date": due.isoformat(), "source": "",
            "next_run": next_run.isoformat(timespec="minutes"),
            "window_end": window_end.isoformat(timespec="minutes")}
    if not sched["enabled"]:
        return {**base, "action": "disabled", "next_run": ""}
    state = sched_state or {}
    last_run = _parse_date(state.get("last_run_date"))
    if last_run is not None and last_run >= due:
        return {**base, "action": "done"}
    if _parse_date(state.get("missed_date")) == due:
        return {**base, "action": "missed"}
    if now < due_start:
        return {**base, "action": "wait"}
    if now < window_end:
        return {**base,
                "action": "busy-wait" if busy else "fire",
                "source": "scheduled"}
    # Past the window: the night is missed, full stop. The
    # scheduled run fires once a day at its set time; a PC or
    # app that comes up later does NOT catch up on its own —
    # leftover queue is the user's manual "Run Auto Collect
    # Now" (user decision 2026-12-08). The catch_up setting is
    # kept in sanitize_schedule for settings compatibility but
    # no longer fires anything.
    return {**base, "action": "missed"}


KEEP_AWAKE_LEAD = datetime.timedelta(minutes=10)


def keep_awake_wanted(now, schedule, sched_state, busy=False):
    """Should the PC be held awake at `now`?

    True while any work is in flight (busy: scrape / verify /
    download / auto-collect / upload), and around a scheduled
    run that has not happened yet — from KEEP_AWAKE_LEAD before
    its start until the schedule window ends. The lead covers
    the wake-timer gap (PC wakes 5 minutes before the run; an
    unattended wake can re-sleep within ~2 minutes) and the
    window covers a run that starts late because the PC was
    busy. Windows' idle sleep timer counts from the last user
    input, not from app activity, so without this hold a
    30-minute sleep setting kills a 40-minute run mid-way.
    Once the run is done or missed, the hold releases and the
    PC sleeps on its normal timer."""
    if busy:
        return True
    sched = sanitize_schedule(schedule)
    if not sched["enabled"]:
        return False
    hour, minute = parse_schedule_time(sched["time"])
    state = sched_state or {}
    last_run = _parse_date(state.get("last_run_date"))
    missed = _parse_date(state.get("missed_date"))
    for day in (now.date() - datetime.timedelta(days=1),
                now.date()):
        start = datetime.datetime.combine(
            day, datetime.time(hour, minute))
        if not (start - KEEP_AWAKE_LEAD <= now
                <= start + SCHEDULE_WINDOW):
            continue
        if last_run is not None and last_run >= day:
            continue
        if missed == day:
            continue
        return True
    return False


def next_run_info(now, schedule, sched_state, busy=False,
                  running=False, app_started_at=None,
                  running_source=""):
    """Schedule block for the Auto Collect card: honest status
    (disabled | running | scheduled | waiting | catch-up |
    missed-today | done) plus next/last run facts."""
    sched = sanitize_schedule(schedule)
    decision = scheduler_decision(now, sched, sched_state,
                                  busy=busy,
                                  app_started_at=app_started_at)
    state = sched_state or {}
    # "done"/"missed" for yesterday's due date at, say, 10:00
    # means tonight's run is simply still ahead — only a due
    # date of today earns the done/missed-today labels.
    due_is_today = decision["due_date"] == now.date().isoformat()
    if running:
        status = "running"
    elif decision["action"] == "disabled":
        status = "disabled"
    elif decision["action"] == "missed" and due_is_today:
        status = "missed-today"
    elif decision["action"] == "done" and due_is_today:
        status = "done"
    elif decision["action"] == "busy-wait":
        status = "waiting"
    elif decision["action"] == "fire" \
            and decision["source"] == "catch-up":
        status = "catch-up"
    else:
        status = "scheduled"
    return {
        "enabled": sched["enabled"], "time": sched["time"],
        "catch_up": sched["catch_up"], "status": status,
        "next_run": decision["next_run"],
        "window_end": decision["window_end"],
        "due_date": decision["due_date"],
        "last_run_date": state.get("last_run_date") or "",
        "last_run_at": state.get("last_run_at") or "",
        "last_run_source": state.get("last_run_source") or "",
        "missed_date": state.get("missed_date") or "",
        # Who started the in-flight run (manual | scheduled |
        # catch-up), so a manual run never reads "Scheduled run
        # in progress" while the schedule is off (2026-12-17).
        "running_source": running_source if running else "",
    }
