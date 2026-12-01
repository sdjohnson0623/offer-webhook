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
  3. agreed_structure is a real structure (never "none").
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


def _addr_key(address):
    """Loose match key: (house number, first street token, zip)."""
    s = re.sub(r"[^a-z0-9 ]", " ", str(address or "").lower())
    toks = [_SUFFIX.get(t, t) for t in s.split()]
    nums = [t for t in toks if t.isdigit()]
    zip5 = next((t for t in toks if len(t) == 5 and t.isdigit()), "")
    house = nums[0] if nums else ""
    street = next((t for t in toks if not t.isdigit() and len(t) > 1
                   and t not in _CITIES and t != zip5), "")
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


def validate_agreement(ext):
    """The spec's three checks. Returns (agreed_price, agreed_structure,
    mismatch) — the values are (None, None, True) when an agreement was
    claimed but does not validate."""
    price = _as_float(ext.get("agreed_price"))
    struct = str(ext.get("agreed_structure") or "").strip().lower()
    claimed = price is not None or bool(struct)
    if not claimed:
        return None, None, False
    presented = _presented_pairs(ext.get("figures_presented"))
    check1 = any(p == price and (s == struct or s in REAL_STRUCTURES)
                 for (s, p) in presented)
    check2 = ext.get("seller_accepted") is True
    check3 = struct in REAL_STRUCTURES
    if check1 and check2 and check3:
        return price, struct, False
    return None, None, True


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

    rec = find_record(address=address, phone=seller_phone)
    if rec is None:
        rec = upsert_intake(name=ext.get("seller_name", ""),
                            phone=seller_phone or "", address=address,
                            market=ext.get("market", ""),
                            lead_source="call")
        if rec is None:
            return None

    agreed_price, agreed_structure, mismatch = validate_agreement(ext)
    figures = ext.get("figures_presented")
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
    entry = {
        "date": _now(),
        "direction": direction or "outbound",
        "retell_call_id": (call.get("call_id") or payload.get("call_id")
                           or ""),
        "rent": _as_float(ext.get("monthly_rent", ext.get("rent"))),
        "annual_tax": _as_float(ext.get("annual_tax", ext.get("tax"))),
        "repair_tier": ext.get("repair_tier", ""),
        "sweep_notes": ext.get("sweep_notes", ""),
        "figures_quoted": {"opening": opening,
                           "ceiling_presented":
                               _as_float(ext.get("ceiling_presented")),
                           "terms_test": terms_test},
        "pivots_tried": ext.get("pivots_tried") or [],
        "seller_floor": _as_float(ext.get("seller_floor")),
        "outcome": ext.get("outcome", ""),
    }
    if mismatch:
        # The claimed agreement is stored as the seller's POSITION,
        # never as an agreement (spec, 2026-11-20 evidence).
        entry["claimed_agreed_price"] = _as_float(ext.get("agreed_price"))
        entry["claimed_agreed_structure"] = ext.get("agreed_structure", "")
        if entry["seller_floor"] is None:
            entry["seller_floor"] = _as_float(ext.get("agreed_price"))
        rec["extraction_mismatch"] = True
    rec.setdefault("calls", []).append(entry)

    if ext.get("seller_name"):
        rec["seller_name"] = ext["seller_name"]
    cb = ext.get("seller_callback_number") or ext.get("best_callback_number")
    if cb and _phone_digits(cb):
        rec["seller_callback_number"] = "+1" + _phone_digits(cb)
    if ext.get("follow_up_window"):
        rec["follow_up_window"] = ext["follow_up_window"]

    outcome = str(ext.get("outcome") or "").lower()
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
