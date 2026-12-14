"""#519 — a delivery note WE issued is never a goods receipt.

The office scanner forwards suppliers' delivery notes AND our own signed ones (our goods
delivered to a customer). Ours resolve to the SLOVNORMAL supplier card and every line matches
our own products, so nothing downstream would stop them. The decision is per DOCUMENT, by its
issuer — never by the sender: scanned supplier delivery notes must keep going through."""
from __future__ import annotations

import re

from . import dl_match

# CODEX numbers our delivery notes <YY>7<6 digits> (all 27 seen 10-12/2026; no supplier's does)
_OWN_NUMBER_RE = re.compile(r"\d{2}7\d{6}")

SKIP_OUTCOME = "náš vlastný dodací list (vystavil SLOVNORMAL) — nie je príjem, bez EDI"
REVIEW_REASON = ("Ako dodávateľ je na doklade prečítaný SLOVNORMAL (my), ale číslo nie je z nášho "
                 "číslovania. Do ORIONu sa NEnahral — pozri, kto doklad naozaj vystavil, a "
                 "príjem od dodávateľa zadaj ručne.")


def is_own_name(name: str) -> bool:
    """Our company or one of our shops („SLOVNORMALs.r.o.  KE Štúrova") as the issuer."""
    return dl_match.supplier_name_key(name).startswith("slovnormal")


def is_own_number(doc_number: str) -> bool:
    return _OWN_NUMBER_RE.fullmatch(re.sub(r"\s+", "", doc_number or "")) is not None
