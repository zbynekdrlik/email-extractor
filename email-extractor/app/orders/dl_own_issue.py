"""#519 — a delivery note WE issued is never a goods receipt.

The office scanner forwards suppliers' delivery notes AND our own signed ones (our goods
delivered to a customer). Ours resolve to the SLOVNORMAL supplier card and every line matches
our own products, so nothing downstream would stop them. The decision is per DOCUMENT, by its
issuer — never by the sender: scanned supplier delivery notes must keep going through."""
from __future__ import annotations

import difflib
import re
from datetime import datetime

from . import dl_match

# CODEX numbers our delivery notes <YY>7<6 digits> (all 27 seen 10-12/2026). The year is part of
# the check: a supplier numbering 1<YY>… reaches 127xxxxxx in 2027, the same bare shape.
_OWN_NUMBER_RE = re.compile(r"(\d{2})7\d{6}")

SKIP_OUTCOME = "náš vlastný dodací list (vystavil SLOVNORMAL) — nie je príjem, bez EDI"
REVIEW_KEY = "own_issuer_not_provable"   # #495 reason key: the text carries model-read words


def is_own_name(name: str) -> bool:
    """Our company or one of our shops („SLOVNORMALs.r.o.  KE Štúrova") as the issuer."""
    return dl_match.supplier_name_key(name).startswith("slovnormal")


def is_own_number(doc_number: str, received: datetime) -> bool:
    """Our own numbering, of the year the mail came in (±1: turn of the year)."""
    m = _OWN_NUMBER_RE.fullmatch(re.sub(r"\s+", "", doc_number or ""))
    return m is not None and abs(int(m.group(1)) - received.year % 100) <= 1


def may_be_own_name(printed: str) -> bool:
    """The printed issuer is ours, unread, or a misread of ours („SL0VNORMAL", „SLOV NORMAL")."""
    key = dl_match.supplier_name_key(printed).replace(" ", "")[:len("slovnormal")]
    return not key or difflib.SequenceMatcher(None, key, "slovnormal").ratio() >= 0.8


def review_reason(doc_number: str, printed: str, cmr: bool) -> str:
    """Why a document that resolves to us as its supplier needs a human, in the sklad's words."""
    if cmr:
        why = "ide o CMR, kde sme skôr príjemca než dodávateľ"
    elif not may_be_own_name(printed):
        why = f"na doklade je ako dodávateľ napísané „{printed}“"
    elif not (doc_number or "").strip():
        why = "číslo dokladu sa neprečítalo"
    else:
        why = "číslo nie je z nášho číslovania"
    return (f"Ako dodávateľ vyšiel SLOVNORMAL (my), ale {why}. Do ORIONu sa NEnahral — pozri, "
            "kto doklad naozaj vystavil, a príjem od dodávateľa zadaj ručne.")
