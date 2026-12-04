"""Seller records — the V8 conversation-memory store.

Implements the WRITE and READ paths from
v8-seller-record-memory-spec-2026-11-09.md:

  WRITE — after every call, a structured record lands in durable
          storage: seller + property + what happened + the open
          thread. Form leads write the initial record at intake.
  READ  — at the start of the next conversation with that seller,
          the record's prior_call_summary is loaded into the agent's
          context (outbound: dynamic variables at call placement;
          inbound: /lookup by caller phone / address).

Storage: one JSON file per seller+property under
<DATA_DIR>/records/. DATA_DIR comes from the LEAD_DATA_DIR env var
and defaults to this file's directory; on Render it points at the
persistent-disk mount so records survive redeploys (the spec's
option 2). Stdlib only, same as server.py.

AGREEMENT INTEGRITY (spec, added 2026-11-20): Retell's post-call
extraction fields are a CLAIM, not a fact. A record may carry
status="agreed" / agreed_price / agreed_structure only when the
server validates all three:
  1. figures_presented shows the agent actually presented that exact
     figure inside that structure on this call (i.e. a figure
     compute_offer approved — extraction must list what was quoted);
  2. seller_accepted is explicitly true for that figure;
  3. agreed_structure is a real structure (never "none");
  4. (V9, section F1) the call TRANSCRIPT proves acceptance: the
     agent presented that figure, the seller explicitly accepted
     after the presentation, and no seller turn after the last
     affirmative defers ("talk to my wife", "get back with you"...).
     A payload with no transcript can never validate an agreement.
Any failure: the claimed values are stored as the seller's position
(seller_floor / stated price), the record keeps its true status, and
extraction_mismatch is set so the discrepancy shows in review.
"""

import json
import os
import re
from datetime import datetime, timezone

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("LEAD_DATA_DIR") or BASE_DIR
RECORDS_DIR = os.path.join(DATA_DIR, "records")

_SUFFIX = {"avenue": "ave", "street": "st", "drive": "dr", "road": "rd",
           "lane": "ln", "court": "ct", "boulevard": "blvd",
           "parkway": "pkwy", "place": "pl", "trail": "trl",
           "circle": "cir", "terrace": "ter", "highway": "hwy"}
_CITIES = ("detroit", "memphis", "cleveland")

# Structures compute_offer can approve. "none" is NOT one — the
# 2026-11-20 phantom agreement carried agreed_structure "none".
REAL_STRUCTURES = {"cash", "cash_offer", "cash_offer_wholesale",
                   "cash_offer_rental_hold", "rental_hold",
                   "seller_finance", "terms", "payments",
                   "subject_to", "creative", "assign", "assignment"}

# Structures that count as the cash family for F4 opening derivation.
CASH_FAMILY = {"cash", "cash_offer", "cash_offer_wholesale",
               "cash_offer_rental_hold", "rental_hold"}

# F5: our own Retell numbers (mirror of server.py's table) — the
# extraction must never harvest one of these as the seller's callback.
OUR_NUMBERS = {"3132515320", "9014378022", "2162388346", "5632055400"}

# F2: repair-tier scale for the "moves by more than one step" flag.
TIER_ORDER = ["none", "cosmetic", "light", "medium", "heavy",
              "major", "gut"]

# F1: explicit seller acceptance language (spec's list + close kin).
_AFFIRM = re.compile(
    r"\b(yes|yeah|yep|i agree|we agree|we'll do it|let's do it|"
    r"sounds good|that works|works for me|deal|go ahead|send it)\b")

# F1: deferral language — any of it after the last affirmative (or in
# the same turn) voids the acceptance.
_DEFER = re.compile(
    r"(talk to my (wife|husband|spouse|partner)|talk it over|"
    r"discuss it with|get back (with|to) you|think about it|"
    r"think it over|need to think|let me check|call you back|"
    r"i'll let you know|let you know|not today|sleep on it)")


def _num_words(n):
    """Integer to spoken words (0..999999), e.g. 50000 -> 'fifty
    thousand'. Used to match figures spoken aloud in a transcript."""
    ones = ["zero", "one", "two", "three", "four", "five", "six",
            "seven", "eight", "nine", "ten", "eleven", "twelve",
            "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
            "eighteen", "nineteen"]
    tens = ["", "", "twenty", "thirty", "forty", "fifty", "sixty",
            "seventy", "eighty", "ninety"]

    def under1000(x):
        parts = []
        if x >= 100:
            parts.append(ones[x // 100] + " hundred")
            x %= 100
        if x >= 20:
            parts.append(tens[x // 10] + ("-" + ones[x % 10]
                                          if x % 10 else ""))
        elif x > 0:
            parts.append(ones[x])
        return " ".join(parts)

    if n == 0:
        return "zero"
    if n >= 1000:
        hi, lo = divmod(n, 1000)
        out = under1000(hi) + " thousand"
        if lo:
            out += " " + under1000(lo)
        return out
    return under1000(n)


def _turns(transcript):
    """Parse a Retell transcript string into (speaker, text) turns.
    Retell's API transcript uses 'Agent:' / 'User:' line prefixes."""
    turns = []
    for line in str(transcript or "").splitlines():
        m = re.match(r"\s*(Agent|User)\s*:\s*(.*)", line)
        if m:
            turns.append((m.group(1).lower(), m.group(2).strip()))
        elif turns and line.strip():
            who, text = turns[-1]
            turns[-1] = (who, text + " " + line.strip())
    return turns


def transcript_check(transcript, price):
    """F1(b): prove acceptance from the transcript itself. Returns
    (ok, deferral_phrase). ok is True only when the agent presented
    the claimed figure before the seller's last affirmative, a seller
    turn after that presentation carries explicit affirmative
    language, and no seller turn from that affirmative onward defers."""
    turns = _turns(transcript)
    if not turns or price is None:
        return False, None
    ip = int(float(price))
    digit_form = str(ip)
    word_form = _num_words(ip).replace("-", " ")

    def presents(text):
        norm = text.lower().replace("$", "").replace(",", "")
        return digit_form in norm or word_form in norm.replace("-", " ")

    presented_at = next((i for i, (who, text) in enumerate(turns)
                         if who == "agent" and presents(text)), None)
    if presented_at is None:
        # The claimed figure was never even presented — the claim
        # fails outright; still surface any seller deferral found
        # anywhere in the call for review.
        for who, text in turns:
            if who == "user":
                m = _DEFER.search(text.lower())
                if m:
                    return False, m.group(0)
        return False, None
    aff = [i for i, (who, text) in enumerate(turns)
           if who == "user" and i > presented_at
           and _AFFIRM.search(text.lower())]
    if not aff:
        # No acceptance at all — still surface a deferral for review
        # when the seller deferred after the figure was presented.
        for who, text in turns[presented_at:]:
            if who == "user":
                m = _DEFER.search(text.lower())
                if m:
                    return False, m.group(0)
        return False, None
    last = aff[-1]
    for who, text in turns[last:]:
        if who == "user":
            m = _DEFER.search(text.lower())
            if m:
                return False, m.group(0)
    return True, None


_DIRECTIONALS = {"west", "east", "north", "south"}


def _addr_key(address):
    """Loose match key: (house number, first street token, zip).
    Directionals (West/East/...) are never the street token: the
    spelled-out form "2330 West Buena Vista Street" must key to the
    same street as "2330 W Buena Vista St" — before this fix it keyed
    to "west" and the ARV lookup missed (2026-12-02 drill)."""
    s = re.sub(r"[^a-z0-9 ]", " ", str(address or "").lower())
    toks = [_SUFFIX.get(t, t) for t in s.split()]
    nums = [t for t in toks if t.isdigit()]
    zip5 = next((t for t in toks if len(t) == 5 and t.isdigit()), "")
    house = nums[0] if nums else ""
    street = next((t for t in toks if not t.isdigit() and len(t) > 1
                   and t not in _CITIES and t != zip5
                   and t not in _DIRECTIONALS), "")
    return (house, street, zip5)


def _phone_digits(raw):
    digits = re.sub(r"\D", "", str(raw or ""))
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits if len(digits) == 10 else ""


def _record_id(address, phone):
    house, street, zip5 = _addr_key(address)
    if house and street:
        return "-".join(p for p in (house, street, zip5) if p)
    digits = _phone_digits(phone)
    return ("phone-" + digits) if digits else None


def _path(rid):
    return os.path.join(RECORDS_DIR, rid + ".json")


def _now():
    return datetime.now(timezone.utc).isoformat()


def load_record(rid):
    if not rid:
        return None
    try:
        with open(_path(rid)) as f:
            return json.load(f)
    except Exception:
        return None


def save_record(rec):
    os.makedirs(RECORDS_DIR, exist_ok=True)
    path = _path(rec["record_id"])
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(rec, f, indent=1)
    os.replace(tmp, path)
    return rec


def _all_records():
    out = []
    try:
        names = os.listdir(RECORDS_DIR)
    except Exception:
        return out
    for name in names:
        if name.endswith(".json"):
            rec = load_record(name[:-5])
            if rec:
                out.append(rec)
    return out


def find_record(address=None, phone=None):
    """Match by normalized property address first, seller phone second
    (the spec's match key). Returns the record dict or None."""
    rid = _record_id(address, phone)
    if rid and not rid.startswith("phone-"):
        rec = load_record(rid)
        if rec:
            return rec
        # Loose fallback: same house number + street, any zip.
        house, street, _ = _addr_key(address)
        hits = [r for r in _all_records()
                if _addr_key(r.get("property_address"))[:2] == (house, street)
                and house]
        if len(hits) == 1:
            return hits[0]
    digits = _phone_digits(phone)
    if digits:
        hits = [r for r in _all_records()
                if _phone_digits(r.get("seller_phone")) == digits
                or _phone_digits(r.get("seller_callback_number")) == digits]
        if len(hits) == 1:
            return hits[0]
        if hits:
            return hits[0]
    if rid and rid.startswith("phone-"):
        return load_record(rid)
    return None


def upsert_intake(name="", phone="", address="", market="",
                  lead_source="", condition_notes="", timeline=""):
    """WRITE path, intake half: the form lead creates the record
    (status: new) so even the first outbound call starts with one."""
    rec = find_record(address=address, phone=phone)
    if rec is None:
        rid = _record_id(address, phone)
        if rid is None:
            return None
        rec = {"record_id": rid, "created_at": _now(),
               "seller_name": "", "seller_phone": "",
               "seller_callback_number": "",
               "property_address": "", "market": "",
               "lead_source": "", "status": "new",
               "follow_up_window": "", "prior_call_summary": "",
               "extraction_mismatch": False, "calls": []}
    if name:
        rec["seller_name"] = name
    digits = _phone_digits(phone)
    if digits:
        rec["seller_phone"] = "+1" + digits
    if address:
        rec["property_address"] = address
    if market:
        rec["market"] = market
    if lead_source:
        rec["lead_source"] = lead_source
    rec["updated_at"] = _now()
    return save_record(rec)


def _as_float(v):
    try:
        if v is None or v == "":
            return None
        return float(str(v).replace("$", "").replace(",", ""))
    except Exception:
        return None


def _presented_pairs(figures):
    """Normalize figures_presented into {(structure, price)} pairs.
    Accepts a list of dicts/numbers, or the string form the Retell
    extraction produces: "cash_offer_rental_hold:8000, seller_finance:16185"."""
    pairs = set()
    if isinstance(figures, str):
        for m in re.finditer(r"([a-z_ ]+?)\s*:\s*\$?([\d,]+(?:\.\d+)?)",
                             figures.lower()):
            pairs.add((m.group(1).strip().replace(" ", "_"),
                       float(m.group(2).replace(",", ""))))
        return pairs
    if isinstance(figures, list):
        for item in figures:
            if isinstance(item, dict):
                price = _as_float(item.get("price"))
                struct = str(item.get("structure") or "").strip().lower()
                if price is not None and struct:
                    pairs.add((struct, price))
            elif isinstance(item, (int, float)):
                pairs.add(("", float(item)))
    return pairs


def _figure_is_total_only(transcript, price):
    """F6: True when every agent presentation of the figure in the
    transcript frames it as a TOTAL ("$108,072 total", "the total
    you'd receive is $108,072") and never as a price standing on its
    own. A seller-finance agreement recorded at a total is a
    mislabeled price (drill #3, 2026-12-03: agreed_price stored as
    108072, the total_received, instead of the 75259 price)."""
    turns = _turns(transcript)
    if not turns or price is None:
        return False
    ip = int(float(price))
    digit_form = str(ip)
    word_form = _num_words(ip).replace("-", " ")

    def contexts(text):
        norm = text.lower().replace("$", "").replace(",", "")
        found = []
        for form in (digit_form, word_form):
            start = 0
            while True:
                i = norm.find(form, start)
                if i < 0:
                    break
                found.append(norm[max(0, i - 45): i + len(form) + 45])
                start = i + len(form)
        return found

    wins = []
    for who, text in turns:
        if who == "agent":
            wins.extend(contexts(text))
    if not wins:
        return False
    return all("total" in w for w in wins)


def validate_agreement(ext, transcript=None):
    """The spec's checks — the three extraction checks plus the V9 F1
    transcript check. Returns (agreed_price, agreed_structure,
    mismatch, deferral_phrase) — the values are (None, None, True,
    ...) when an agreement was claimed but does not validate.
    seller_accepted and figures_presented are CLAIMS throughout: they
    can support a validation, never carry one."""
    price = _as_float(ext.get("agreed_price"))
    struct = str(ext.get("agreed_structure") or "").strip().lower()
    claimed = price is not None or bool(struct)
    if not claimed:
        return None, None, False, None
    presented = _presented_pairs(ext.get("figures_presented"))
    check1 = any(p == price and (s == struct or s in REAL_STRUCTURES)
                 for (s, p) in presented)
    check2 = ext.get("seller_accepted") is True
    check3 = struct in REAL_STRUCTURES

    # Check 5 (F6): a seller-finance "price" the transcript only ever
    # presents as a total is a total, not a price — refuse it, however
    # clean the rest of the claim looks.
    if struct == "seller_finance" and transcript and price is not None \
            and _figure_is_total_only(transcript, price):
        return None, None, True, None
    # Check 4 (F1): the transcript must prove acceptance. No
    # transcript -> an agreement claim can never validate.
    if not transcript:
        return None, None, True, None
    t_ok, deferral = transcript_check(transcript, price)
    if check1 and check2 and check3 and t_ok:
        return price, struct, False, None
    return None, None, True, deferral


def _compose_summary(rec, call):
    """Fallback summary when the extraction supplies none: plain facts
    from the structured fields, in the shape the agent speaks from."""
    bits = []
    figs = call.get("figures_quoted") or {}
    if call.get("rent") is not None:
        bits.append(f"rent ${call['rent']:,.0f}/mo")
    if call.get("annual_tax") is not None:
        bits.append(f"taxes about ${call['annual_tax']:,.0f}/yr")
    if call.get("repair_tier"):
        bits.append(f"repairs {call['repair_tier']} tier")
    if figs.get("opening") is not None:
        bits.append(f"cash landed at ${figs['opening']:,.0f}")
    terms = figs.get("terms_test") or {}
    if terms.get("max_price") is not None:
        bits.append(f"payments max ${terms['max_price']:,.0f}")
    if call.get("seller_floor") is not None:
        bits.append(f"seller held at ${call['seller_floor']:,.0f}")
    if not bits:
        return rec.get("prior_call_summary", "")
    return ("Earlier conversation on this property: " + "; ".join(bits)
            + f". Outcome: {call.get('outcome') or rec.get('status')}.")


def apply_call_record(payload):
    """WRITE path, post-call half. Accepts the Retell call_analyzed
    webhook shape ({call: {call_id, direction, from_number, to_number,
    call_analysis: {custom_analysis_data: {...}}}}) or a flat shape
    ({call_id, direction, extraction: {...}}) for direct posts/tests.
    Returns the updated record."""
    call = payload.get("call") or {}
    ext = {}
    analysis = call.get("call_analysis") or {}
    if isinstance(analysis.get("custom_analysis_data"), dict):
        ext = analysis["custom_analysis_data"]
    if not ext and isinstance(payload.get("extraction"), dict):
        ext = payload["extraction"]
    if not ext and isinstance(payload.get("custom_analysis_data"), dict):
        ext = payload["custom_analysis_data"]

    direction = (payload.get("direction") or call.get("direction") or "")
    # Retell: outbound calls go from our number to the seller; inbound
    # calls come from the seller to our number.
    if direction == "inbound":
        seller_phone = call.get("from_number") or payload.get("seller_phone")
    else:
        seller_phone = (call.get("to_number") or payload.get("seller_phone")
                        or ext.get("seller_phone"))
    address = (ext.get("property_address") or payload.get("property_address")
               or call.get("property_address") or "")
    if not address and seller_phone:
        existing = find_record(phone=seller_phone)
        if existing:
            address = existing.get("property_address", "")

    transcript = (call.get("transcript") or payload.get("transcript")
                  or "")

    rec = find_record(address=address, phone=seller_phone)
    if rec is None:
        rec = upsert_intake(name=ext.get("seller_name", ""),
                            phone=seller_phone or "", address=address,
                            market=ext.get("market", ""),
                            lead_source="call")
        if rec is None:
            return None

    # F3: a payload with no extraction and no transcript (a
    # call_started / call_ended stub) appends NO call entry.
    if not ext and not transcript:
        return rec

    agreed_price, agreed_structure, mismatch, deferral = \
        validate_agreement(ext, transcript)
    figures = ext.get("figures_presented")
    pairs = _presented_pairs(figures)
    opening = None
    terms_test = {}
    if isinstance(figures, list):
        for item in figures:
            if isinstance(item, dict):
                if item.get("role") == "opening":
                    opening = _as_float(item.get("price"))
                if item.get("role") == "terms_test":
                    terms_test = {"price": _as_float(item.get("price")),
                                  "result": item.get("result"),
                                  "max_price": _as_float(item.get("max_price")),
                                  "constraint": item.get("constraint", "")}
    if opening is None and isinstance(figures, str):
        # F4: derive the opening from the parsed string pairs — the
        # price paired with a cash-family structure, when exactly
        # one such pair exists.
        cash_prices = [p for (s, p) in pairs if s in CASH_FAMILY]
        if len(cash_prices) == 1:
            opening = cash_prices[0]

    # F2: known-facts guard. Established facts come from prior call
    # entries; an extraction value that conflicts AND duplicates
    # another figure in the same extraction (a terms payment, a
    # countered monthly, a price) is a garble — keep the stored
    # value on the entry and park the extraction's under claimed_*.
    prior = rec.get("calls") or []
    known = {}
    for field in ("rent", "annual_tax", "repair_tier"):
        for old in prior:
            if old.get(field) not in (None, ""):
                known[field] = old[field]
    # Every numeric figure anywhere in this extraction, by key — a
    # "duplicate" for a field means some OTHER field carries the same
    # number (the field's own key never counts).
    numeric_by_key = {}
    for k, v in ext.items():
        f = _as_float(v)
        if f is not None:
            numeric_by_key[k] = f
    pair_values = {p for (_s, p) in pairs}

    def duplicates_other(field_keys, value):
        if value in pair_values:
            return True
        return any(f == value for k, f in numeric_by_key.items()
                   if k not in field_keys)
    new_rent = _as_float(ext.get("monthly_rent", ext.get("rent")))
    new_tax = _as_float(ext.get("annual_tax", ext.get("tax")))
    new_tier = str(ext.get("repair_tier") or "")
    claimed_facts = {}
    garble = False
    for field, new_val, keys in (
            ("rent", new_rent, ("monthly_rent", "rent")),
            ("annual_tax", new_tax, ("annual_tax", "tax"))):
        if (field in known and new_val is not None
                and new_val != known[field]
                and duplicates_other(keys, new_val)):
            claimed_facts[field] = new_val
            garble = True
    entry_tier = new_tier
    if ("repair_tier" in known and new_tier
            and new_tier != known["repair_tier"]):
        steps = None
        if (new_tier in TIER_ORDER
                and known["repair_tier"] in TIER_ORDER):
            steps = abs(TIER_ORDER.index(new_tier)
                        - TIER_ORDER.index(known["repair_tier"]))
        if garble:
            claimed_facts["repair_tier"] = new_tier
            entry_tier = known["repair_tier"]
        elif steps is not None and steps > 1:
            mismatch = True  # accepted as new info, flagged for review
    if garble:
        mismatch = True

    entry = {
        "date": _now(),
        "direction": direction or "outbound",
        "retell_call_id": (call.get("call_id") or payload.get("call_id")
                           or ""),
        "rent": (known.get("rent") if "rent" in claimed_facts
                 else new_rent),
        "annual_tax": (known.get("annual_tax")
                       if "annual_tax" in claimed_facts else new_tax),
        "repair_tier": entry_tier,
        "sweep_notes": ext.get("sweep_notes", ""),
        "figures_quoted": {"opening": opening,
                           "ceiling_presented":
                               _as_float(ext.get("ceiling_presented")),
                           "terms_test": terms_test},
        "figures_presented_pairs": sorted([list(p) for p in pairs]),
        "pivots_tried": ext.get("pivots_tried") or [],
        "seller_floor": _as_float(ext.get("seller_floor")),
        "outcome": ext.get("outcome", ""),
    }
    for field, val in claimed_facts.items():
        entry["claimed_" + field] = val
    if deferral:
        entry["deferral_detected"] = deferral
    if mismatch:
        # The claimed agreement is stored as the seller's POSITION,
        # never as an agreement (spec, 2026-11-20 evidence).
        entry["claimed_agreed_price"] = _as_float(ext.get("agreed_price"))
        entry["claimed_agreed_structure"] = ext.get("agreed_structure", "")
        if entry["seller_floor"] is None:
            entry["seller_floor"] = _as_float(ext.get("agreed_price"))
        rec["extraction_mismatch"] = True
    # F3: key call entries by retell_call_id — a second webhook event
    # for the same call merges into its entry (the analyzed payload's
    # fields win) instead of appending a duplicate.
    call_id = entry.get("retell_call_id") or ""
    merged = False
    if call_id:
        for idx, old in enumerate(rec.setdefault("calls", [])):
            if old.get("retell_call_id") == call_id:
                combined = dict(old)
                for k, v in entry.items():
                    if k == "figures_quoted" and isinstance(v, dict):
                        fq = dict(old.get("figures_quoted") or {})
                        for fk, fv in v.items():
                            if fv not in (None, "", {}):
                                fq[fk] = fv
                        combined[k] = fq
                    elif v not in (None, "", [], {}):
                        combined[k] = v
                rec["calls"][idx] = combined
                entry = combined
                merged = True
                break
    if not merged:
        rec.setdefault("calls", []).append(entry)

    if ext.get("seller_name"):
        rec["seller_name"] = ext["seller_name"]
    cb = ext.get("seller_callback_number") or ext.get("best_callback_number")
    if cb and _phone_digits(cb) and _phone_digits(cb) not in OUR_NUMBERS:
        rec["seller_callback_number"] = "+1" + _phone_digits(cb)
    if ext.get("follow_up_window"):
        rec["follow_up_window"] = ext["follow_up_window"]

    outcome = str(ext.get("outcome") or "").lower()
    if mismatch and deferral and rec.get("status") in ("new", "", None):
        # F1(b): a deferred "agreement" parks the deal — the claim is
        # stored as the seller's position, never as an agreement.
        rec["status"] = "parked"
    if agreed_price is not None:
        rec["status"] = "agreed"
        rec["agreed_price"] = agreed_price
        rec["agreed_structure"] = agreed_structure
    elif outcome in ("do_not_call", "do not call"):
        rec["status"] = "do_not_call"
    elif outcome in ("parked", "park", "no_agreement", "no agreement"):
        rec["status"] = "parked"
    elif rec.get("status") in ("new", "", None):
        rec["status"] = "negotiating"

    summary = ext.get("prior_call_summary") or ext.get("call_summary")
    rec["prior_call_summary"] = summary or _compose_summary(rec, entry)
    rec["updated_at"] = _now()
    return save_record(rec)


def lookup(address=None, phone=None):
    """READ path: what the next conversation needs before it starts."""
    rec = find_record(address=address, phone=phone)
    if not rec:
        return {"found": False}
    return {"found": True,
            "returning_seller": bool(rec.get("calls")),
            "prior_call_summary": rec.get("prior_call_summary", ""),
            "status": rec.get("status", ""),
            "seller_name": rec.get("seller_name", ""),
            "property_address": rec.get("property_address", ""),
            "market": rec.get("market", ""),
            "follow_up_window": rec.get("follow_up_window", "")}


def all_records():
    return _all_records()
