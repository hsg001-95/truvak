"""
Truvak v4 Address Quality & PIN-City Consistency Scorer (A-01..A-08, FR-2, FR-3).

Privacy (R-F6): Raw address text is scored in memory and discarded;
only derived numeric features are returned.
"""

import csv
import os
import re
from typing import Dict, Optional, Set, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PINCODE_CSV_PATH = os.path.join(ROOT, "data", "india_pincodes.csv")

HOUSE_PATTERN = re.compile(
    r"\b(house|h\.?\s*no|flat|plot|apt|apartment|floor|flr|room|makan|gali|khasra|sector|sec|block|blk|phase|wing|tower)\b|\b\d+[/-]?\w*\b",
    re.IGNORECASE,
)
LANDMARK_PATTERN = re.compile(
    r"\b(near|nr|opp|opposite|behind|next\s+to|beside|adj|adjacent|landmark|mandir|temple|masjid|church|school|hospital|chowk|market|mall|metro|station|circle|gate)\b",
    re.IGNORECASE,
)
REPEAT_CHAR_PATTERN = re.compile(r"(.)\1{3,}")
KEYBOARD_RUNS = ("qwerty", "asdf", "zxcv", "12345", "aaaaa", "xxxxx")


class PinReferenceLookup:
    """In-memory PIN -> (districts/taluks, states) lookup from india_pincodes.csv."""

    def __init__(self, csv_path: str = PINCODE_CSV_PATH):
        self._pins: Dict[str, Tuple[Set[str], Set[str]]] = {}
        if os.path.exists(csv_path):
            with open(csv_path, newline="", encoding="utf-8", errors="ignore") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    pin = str(row.get("pincode", "")).strip().zfill(6)
                    if not pin.isdigit():
                        continue
                    cities, states = self._pins.setdefault(pin, (set(), set()))
                    for col in ("Districtname", "Taluk", "divisionname", "regionname"):
                        val = str(row.get(col, "")).strip().lower()
                        if val and val != "na":
                            cities.add(val)
                    st = str(row.get("statename", "")).strip().lower()
                    if st and st != "na":
                        states.add(st)

    def is_valid_pin(self, pin_code: str) -> bool:
        return str(pin_code).strip().zfill(6) in self._pins

    def matches_city_state(self, pin_code: str, city: Optional[str] = None, state: Optional[str] = None) -> int:
        pin = str(pin_code).strip().zfill(6)
        entry = self._pins.get(pin)
        if not entry:
            return 0
        cities, states = entry
        city_ok = True
        state_ok = True
        if city:
            cn = city.strip().lower()
            city_ok = any(cn in c or c in cn for c in cities)
        if state:
            sn = state.strip().lower()
            state_ok = any(sn in s or s in sn for s in states)
        return int(city_ok and state_ok and (bool(city) or bool(state)))


_DEFAULT_LOOKUP: Optional[PinReferenceLookup] = None


def get_pin_lookup() -> PinReferenceLookup:
    global _DEFAULT_LOOKUP
    if _DEFAULT_LOOKUP is None:
        _DEFAULT_LOOKUP = PinReferenceLookup()
    return _DEFAULT_LOOKUP


def score_address_quality(
    address_text: Optional[str],
    pin_code: str,
    city: Optional[str] = None,
    state: Optional[str] = None,
    lookup: Optional[PinReferenceLookup] = None,
) -> Dict[str, float]:
    """
    Compute A-01..A-08 address quality features without retaining raw text.
    """
    if not address_text or not str(address_text).strip():
        return {
            "addr_token_count": 0,
            "addr_char_len": 0,
            "addr_has_house_marker": 0,
            "addr_has_landmark": 0,
            "addr_gibberish_score": 1.0,
            "addr_pin_valid": int((lookup or get_pin_lookup()).is_valid_pin(pin_code)),
            "addr_pin_city_match": 0,
            "address_quality_score": 0.0,
            "addr_missing": 1,
        }

    text = re.sub(r"\s+", " ", str(address_text).strip())
    tokens = text.split(" ")
    token_count = len(tokens)
    char_len = len(text)

    has_house = int(bool(HOUSE_PATTERN.search(text)))
    has_landmark = int(bool(LANDMARK_PATTERN.search(text)))

    letters = [ch for ch in text.lower() if ch.isalpha()]
    vowel_ratio = (sum(1 for ch in letters if ch in "aeiou") / len(letters)) if letters else 0.0
    has_repeat = int(bool(REPEAT_CHAR_PATTERN.search(text.lower())))
    has_kb = int(any(kb in text.lower() for kb in KEYBOARD_RUNS))
    single_char_share = sum(1 for t in tokens if len(t) == 1 and t.isalpha()) / max(token_count, 1)

    gibberish = 0.0
    if vowel_ratio < 0.15:
        gibberish += 0.35
    if has_repeat:
        gibberish += 0.30
    if has_kb:
        gibberish += 0.35
    if single_char_share > 0.50:
        gibberish += 0.25
    gibberish = min(gibberish, 1.0)

    lk = lookup or get_pin_lookup()
    pin_valid = int(lk.is_valid_pin(pin_code))
    pin_city_match = lk.matches_city_state(pin_code, city=city, state=state) if (city or state) else pin_valid

    # Spec Section 8 Rubric (0..100)
    score = 0.0
    score += 20.0 * pin_valid
    score += 20.0 * pin_city_match
    score += 15.0 * has_house
    score += 15.0 * int(4 <= token_count <= 25)
    score += 10.0 * has_landmark
    score += 20.0 * (1.0 - gibberish)

    return {
        "addr_token_count": int(token_count),
        "addr_char_len": int(char_len),
        "addr_has_house_marker": has_house,
        "addr_has_landmark": has_landmark,
        "addr_gibberish_score": round(float(gibberish), 4),
        "addr_pin_valid": pin_valid,
        "addr_pin_city_match": pin_city_match,
        "address_quality_score": round(float(score), 2),
        "addr_missing": 0,
    }
