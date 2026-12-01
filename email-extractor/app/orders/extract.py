"""Extraction: email text -> orders (#61).

Authority order, deliberately:

1. **A recognized tabular attachment is parsed by CODE and overrides the model.** A grid
   is deterministic; the model reading a grid is not. The live pipeline already does this
   (buried inside its citation validator) — here it is the first thing that happens.
2. **Whatever the model returns is citation-checked** against the source text, so an
   invented item cannot reach ORION.
3. **An unverifiable item is reported, never dropped.** The warehouse adds it by hand.

The prompt lives in `prompts/extract.md` so a prompt change shows up as a diff and as a
cache miss; its hash is recorded on the run.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from . import store_key

log = logging.getLogger("orders.extract")

PROMPT_PATH = Path(__file__).with_name("prompts") / "extract.md"
# A template read as an order shows up as many items all with quantity 1.
PRICELIST_MIN_ITEMS = 10
ZERO_WIDTH = dict.fromkeys(
    [0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x2060, 0x2061, 0x2062, 0x2063, 0x2064,
     0xFEFF, 0x00AD, 0x180E], " ")

ORDER_SCHEMA = {
    "type": "object",
    "properties": {
        "senderName": {"type": "string"},
        "senderEmail": {"type": "string"},
        "companyName": {"type": "string"},
        "isChangeRequest": {"type": "boolean"},
        "notes": {"type": "string"},
        "orders": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "orderNumber": {"type": "string"},
                "deliveryDate": {"type": "string"},
                "recipientGroup": {"type": "string"},
                # The block header of this order's own half of a multi-shop attachment
                # (#101) — it is what separates two branches registered under one address.
                "store": {"type": "string"},
                "items": {"type": "array", "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "quantity": {"type": "number"},
                        "unit": {"type": "string"},
                        # #360: the per-unit price where the mail states one (else omitted).
                        # Optional — most order mails carry only quantities. Shown on the
                        # warehouse board for confirmation; never sent to ORION.
                        "unitPrice": {"type": "number"},
                        "sourceQuote": {"type": "string"},
                    },
                    "required": ["name", "quantity", "unit", "sourceQuote"],
                }},
            },
            "required": ["deliveryDate", "items"],
        }},
    },
    "required": ["orders"],
}


def clean_text(text: str) -> str:
    """Strip invisible format characters.

    Some mail clients send a zero-width space inside "45​ks"; the model, the citation
    check and the parser must all see the same string or a real item silently becomes
    unverified (#41, the AGEL incident).
    """
    return str(text or "").translate(ZERO_WIDTH)


def prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


DAYS_SK = ("pondelok", "utorok", "streda", "štvrtok", "piatok", "sobota", "nedeľa")


def today_header(today=None) -> str:
    """The date line the prompt counts relative dates from.

    Without it the model dates "zajtra" / "pondelok" from its own training cutoff, which
    is a silently wrong delivery date — found in the first live run of this stage.
    Passing `today` in makes a golden-corpus case reproducible years later.
    """
    import datetime
    if isinstance(today, str) and today:
        day = datetime.date.fromisoformat(today)
    elif isinstance(today, datetime.date):
        day = today
    else:
        day = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=2))).date()
    return (f"Dnešný dátum: {day.strftime('%d.%m.%Y')}, deň: {DAYS_SK[day.weekday()]}, "
            f"rok: {day.year}. Relatívne aj predvolené dátumy (zajtra, pondelok, "
            f"„na 26.6\", default tomorrow) počítaj VŽDY od tohto dňa; nikdy nehádaj.")


# --- 1) deterministic table parsing --------------------------------------

def _attachment_block(text: str) -> list[str] | None:
    idx = text.find("Attachments:")
    if idx == -1:
        return None
    return text[idx:].splitlines()


def _kosik_header(line: str) -> bool:
    return "Č.mat.dodavat." in line or ("EAN kus" in line and "Název" in line)


def _pricelist_header(line: str) -> bool:
    return "%DPH" in line and ("VO bez DPH" in line or "VO s DPH" in line)


def table_attachments(text: str) -> int:
    """How many attachments (`===== <file> =====` sections) carry a recognized table."""
    lines = _attachment_block(clean_text(text)) or []
    part, with_table = 0, set()
    for line in lines:
        if line.startswith("====="):
            part += 1
        elif _kosik_header(line) or _pricelist_header(line):
            with_table.add(part)
    return len(with_table)


def _several_tables(source: str, extracted: dict) -> bool:
    """Is this a mail of several shops the table path must not read as one? #493:
    `parse_table` reads the FIRST table only (and straight through the next sheet) and keeps
    only the model's first order — with two shops' tables, or a table next to another shop's
    order, the second shop's order vanished or merged into the first (review rounds 9-11). So:
    two attachments with a table, or a model naming two shops, go to the model."""
    if table_attachments(source) > 1:
        return True
    stores = {str(o.get("store") or "").strip() for o in extracted.get("orders") or []}
    return len(stores - {""}) > 1


def parse_table(text: str) -> list[dict] | None:
    """Items from a recognized tabular attachment, or None when there is no such table."""
    lines = _attachment_block(clean_text(text))
    if not lines:
        return None
    for i, line in enumerate(lines):
        if _kosik_header(line):
            return _parse_kosik(lines, i)
        if _pricelist_header(line):
            return _parse_pricelist(lines, i)
    return None


def _rows_after(lines: list[str], header_idx: int):
    for line in lines[header_idx + 1:]:
        stripped = line.strip()
        if not stripped or stripped.startswith("====="):
            break
        yield stripped


def _parse_kosik(lines: list[str], header_idx: int) -> list[dict] | None:
    header = [h.strip() for h in lines[header_idx].split(",")]
    try:
        name_i, qty_i = header.index("Název"), header.index("Množství")
    except ValueError:
        return None
    items = []
    for row in _rows_after(lines, header_idx):
        cols = row.split(",")
        if len(cols) <= max(name_i, qty_i):
            continue
        name = cols[name_i].strip().strip('"')
        qty = _number(cols[qty_i])
        if name and qty and qty > 0:
            items.append({"name": name, "quantity": round(qty), "unit": "ks"})
    return items or None


def _parse_pricelist(lines: list[str], header_idx: int) -> list[dict] | None:
    """The order quantity is the column AFTER the last labelled header column.

    Templates differ in how many price columns they carry (5 or 7), so the header row
    decides — a fixed index reads a price as a quantity, which is how a 1.50 € price
    once became "1.5 pieces".
    """
    header = lines[header_idx].split("\t")
    last_labelled = max((i for i, h in enumerate(header) if h.strip()), default=0)
    qty_i = last_labelled + 1
    items = []
    for row in _rows_after(lines, header_idx):
        cols = row.split("\t")
        name = (cols[0] if cols else "").strip().strip('"')
        if not name:
            continue
        # A product row carries prices; a note or a section title does not.
        if not any((_number(c) or 0) > 0 for c in cols[1:last_labelled + 1]):
            continue
        qty = _number(cols[qty_i]) if len(cols) > qty_i else None
        if qty and qty > 0:
            items.append({"name": name, "quantity": round(qty), "unit": "ks"})
    return items or None


def _number(value) -> float | None:
    try:
        return float(str(value).strip().replace(",", "."))
    except (TypeError, ValueError):
        return None


# --- 2) citation checking ------------------------------------------------

def _fold(text: str) -> str:
    s = unicodedata.normalize("NFD", clean_text(text).lower())
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", s).strip()


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", _fold(text))


def quote_in_source(quote: str, source: str) -> bool:
    if not quote or len(quote) < 5:
        return False
    folded_source = _fold(source)
    if _fold(quote) in folded_source:
        return True
    squashed = _squash(quote)
    if len(squashed) >= 8 and squashed in _squash(source):
        return True
    # The model sometimes quotes a whole table row; half its cells matching the source is
    # enough proof that the row exists.
    parts = [p.strip() for p in re.split(r"[\t,;|]+", _fold(quote)) if len(p.strip()) > 3]
    if not parts:
        return False
    hits = sum(1 for p in parts if p in folded_source)
    return hits >= -(-len(parts) // 2)


# A folded item name at least this long, found verbatim inside a SINGLE folded source cell,
# proves the item on its own (#346). A cyclic/table order puts the name in one column and
# the quantities in separate tab/line-delimited day columns, so no quantity-adjacent pattern
# ever matches and the model's quote is reformatted — the verbatim name is then the only
# honest proof left. Matching PER CELL (not against the whole folded blob) stops the name
# from spanning a column boundary onto a neighbouring number; the length floor stops a very
# short name from matching an unrelated substring; a hallucinated name is nowhere in the
# source at all, so the anti-phantom guard is unchanged.
_MIN_PLAIN_NAME_LEN = 8


def _source_cells(source: str) -> list[str]:
    """The source's individually-delimited fields, each folded — split on tabs and line
    breaks BEFORE folding (which collapses both to spaces). A table/spreadsheet order puts
    the item name in its OWN cell, so a per-cell match cannot span a column boundary the way
    a substring of the whole folded blob can (#346 review)."""
    return [c for c in (_fold(f) for f in re.split(r"[\t\r\n]+", source)) if c]


def item_in_source(item: dict, source: str) -> bool:
    """The item LINE proves the item even when the quote does not exist contiguously.

    VERIFY sometimes glues a section header onto the item line; ČSB (2026-07-23) shipped
    1 of 9 items because of it. A cyclic/TABLE order (#346) puts the quantity in a separate
    day column, so a plain, long-enough item name found verbatim in a single source CELL is
    itself proof. A phantom item still fails — its name is nowhere in the source.
    """
    name = _fold(item.get("name", ""))
    folded_source = _fold(source)
    if len(name) >= _MIN_PLAIN_NAME_LEN and any(
            name in cell for cell in _source_cells(source)):
        return True
    qty = _number(item.get("quantity"))
    if len(name) < 4 or not qty or qty <= 0:
        return False
    n = str(round(qty))
    for candidate in (f"{n}x {name}", f"{n} x {name}", f"{n}x{name}",
                      f"{n}ks {name}", f"{n} ks {name}", f"{name} {n}"):
        if candidate in folded_source:
            return True
    squashed = _squash(f"{n}x{name}")
    return len(squashed) >= 8 and squashed in _squash(source)


def _located(source_file: str, sections) -> dict:
    """#493: `sourceFile` + `fileUnknown` — the mail HAS attachments and this order's could
    not be told (its lines tie between two files, or it came from the body): never guessed,
    a sender with learned shop rules is asked for it (`customer.collapsed_shops`)."""
    out: dict[str, Any] = {"sourceFile": source_file}
    if sections and not source_file:
        out["fileUnknown"] = True
    return out


def verify(extracted: dict, source: str) -> dict:
    """Keep only items provable from the source; report the rest.

    An order left with no provable item is dropped entirely — there is nothing to ship —
    but its items still appear in `unverified`, so nothing disappears quietly.
    """
    orders, unverified = [], []
    sections = store_key.attachment_sections(source)   # #493: once per mail
    body = store_key.body_text(source)
    for order in extracted.get("orders", []) or []:
        kept = []
        for item in (order.get("items") or []) + (order.get("missedItems") or []):
            if str(item.get("status", "")).upper() == "PHANTOM":
                unverified.append(_plain(item))
                continue
            if quote_in_source(item.get("sourceQuote", ""), source) or \
                    item_in_source(item, source):
                kept.append(_plain(item))
            else:
                unverified.append(_plain(item))
        if kept:
            orders.append({"orderNumber": order.get("orderNumber", "") or "",
                           "deliveryDate": order.get("deliveryDate", "") or "",
                           "recipientGroup": order.get("recipientGroup", "") or "",
                           "store": order.get("store", "") or "",
                           # #493: the attachment this order was read from (located by
                           # its block header, else its own quotes — never asked of the
                           # model) — with the header it is the order's shop identity
                           **_located(store_key.locate_file(
                               [(i.get("sourceQuote") or "", i.get("name") or "")
                                for i in order.get("items") or []], sections=sections,
                               header=order.get("store", "") or "", body=body), sections),
                           "items": kept})
    if unverified:
        log.warning("%d item(s) could not be verified against the email: %s",
                    len(unverified), [i["name"] for i in unverified])
    return {
        "senderName": extracted.get("senderName", "") or "",
        "senderEmail": extracted.get("senderEmail", "") or "",
        "companyName": extracted.get("companyName", "") or "",
        "isChangeRequest": bool(extracted.get("isChangeRequest")),
        "notes": extracted.get("notes", "") or "",
        "orders": orders,
        "unverified": unverified,
        # #493: how many attachments the mail has — „several files" for a sender with
        # learned shop rules, also when an order's file could not be told (review round 8)
        "attachments": len(sections),
    }


def _plain(item: dict) -> dict:
    # #360: carry the optional per-line unit price through verification so the pipeline can
    # store it on the board question. None when the mail stated no price (the common case).
    return {"name": item.get("name", ""), "quantity": item.get("quantity"),
            "unit": item.get("unit", "ks") or "ks", "unitPrice": item.get("unitPrice")}


# --- 3) sanity guard -----------------------------------------------------

def sanity(extracted: dict) -> str | None:
    """A reason to refuse the whole extraction, or None when it looks like an order."""
    items = [i for o in extracted.get("orders", []) or [] for i in (o.get("items") or [])]
    if len(items) > PRICELIST_MIN_ITEMS and all(
            _number(i.get("quantity")) == 1 for i in items):
        return (f"Podozrenie na cenník — všetky položky ({len(items)}) majú množstvo 1. "
                "Pravdepodobne sa spracovala šablóna cenníka namiesto objednávky.")
    return None


# --- the stage -----------------------------------------------------------

def run(client, email: dict) -> dict:
    """Extract orders from one email. `client` is an `llm.Client`.

    A recognized table replaces the model's item list but keeps its header fields (dates,
    PO number, sender) — those are not in the grid.
    """
    source = unquote_fully_quoted(clean_text(email.get("combined_text") or ""),
                                  today=email.get("today") or "")
    user = (f"{today_header(email.get('today'))}\n\n"
            f"FROM: {email.get('from_name', '')} <{email.get('from_addr', '')}>\n"
            f"SUBJECT: {email.get('subject', '')}\n\n--- ORDER EMAIL ---\n{source}\n--- END ---")
    extracted = client.json_call(prompt(), user, ORDER_SCHEMA, name="orders")

    refusal = sanity(extracted)
    if refusal:
        return {"orders": [], "unverified": [], "refusal": refusal,
                "isChangeRequest": bool(extracted.get("isChangeRequest")),
                "notes": extracted.get("notes", "") or "",
                "senderName": extracted.get("senderName", "") or "",
                "senderEmail": extracted.get("senderEmail", "") or "",
                "companyName": extracted.get("companyName", "") or "",
                "prompt_hash": client.last_prompt_hash}

    table = parse_table(source)
    if table and _several_tables(source, extracted):
        log.info("several shops next to a table — read by the model, the code reads only the "
                 "first table and order (#493)")
        table = None
    if table:
        sections = store_key.attachment_sections(source)   # #493
        head = (extracted.get("orders") or [{}])[0]
        log.info("tabular attachment recognized: %d item(s) parsed by code (model said %d)",
                 len(table), len(head.get("items") or []))
        result: dict[str, Any] = {
            "senderName": extracted.get("senderName", "") or "",
            "senderEmail": extracted.get("senderEmail", "") or "",
            "companyName": extracted.get("companyName", "") or "",
            "isChangeRequest": bool(extracted.get("isChangeRequest")),
            "notes": extracted.get("notes", "") or "",
            "orders": [{"orderNumber": head.get("orderNumber", "") or "",
                        "deliveryDate": head.get("deliveryDate", "") or "",
                        "recipientGroup": head.get("recipientGroup", "") or "",
                        "store": head.get("store", "") or "",
                        **_located(store_key.locate_file(
                            [i.get("name") or "" for i in table], sections=sections,
                            header=head.get("store", "") or ""), sections),
                        "items": table}],
            "unverified": [],
            "attachments": len(sections),
            "source": "table",
        }
    else:
        result = dict(verify(extracted, source), source="model")

    # #163/#420: an order whose deliveryDate the source text never wrote is suspect — the
    # model may have INVENTED a plausible future day (msg 5679: re-dating a stale quoted
    # order onto "next Saturday") OR corrected a real typo at a stated weekday (msg 11059:
    # "14.8." + "pondelok" -> 14.09.). #163 silently DROPPED both, which for the typo case
    # lost a genuine order to "(nezistený zákazník)". #420 KEEPS the order and surfaces a
    # `date_conflict` so pipeline.py resolves the customer + items, HOLDS the order and
    # raises a `date` board question with candidates — the order is never lost, and the
    # model's guessed date is never silently shipped either.
    conflicts = [(o, w) for o in result["orders"]
                 if (w := date_ground_conflict(o.get("deliveryDate", ""), source))]
    if conflicts:
        written_all: set[tuple[int, int]] = set().union(*(w for _, w in conflicts))
        model_dates = [o.get("deliveryDate", "") for o, _ in conflicts]
        written_str = ", ".join(f"{d}.{m}." for d, m in sorted(written_all))
        model_str = ", ".join(dict.fromkeys(_compact_day(md) for md in model_dates))
        log.warning("%d order(s) held (date conflict): extracted %s not written in the "
                    "source; written days %s", len(conflicts), model_dates,
                    sorted(written_all))
        result["date_conflict"] = {
            "written": sorted(written_all),
            "model_dates": model_dates,
            "candidates": date_conflict_candidates(written_all, model_dates,
                                                    email.get("today") or ""),
            "reason": (f"Dátum v maile ({written_str}) nesedí s očakávaným ({model_str}) "
                       f"— potvrď na nástenke"),
        }
    # the order(s) are KEPT (no drop) — grounded ones ship as before; a conflicting one is
    # held by pipeline.py via `result["date_conflict"]`.

    # #187: a genuine SECOND order hiding in quoted ('>') text must not vanish with zero
    # trace. `unquote_fully_quoted` only strips markers when the WHOLE body is quoted; a
    # mixed body (fresh content above, a real second order quoted below) keeps them, and
    # the prompt tells the model to ignore '>'-prefixed lines entirely — so the quoted
    # order never reaches the model's output at all, not even as an "ungrounded" order.
    covered_days: set[tuple[int, int]] = set()
    for order in result["orders"]:
        covered_days |= _days_in(order.get("deliveryDate", "") or "")
    missed_quoted = quoted_future_dates_uncovered(
        source, email.get("today") or "", covered_days)
    if missed_quoted:
        dates_str = ", ".join(f"{d}.{m}." for d, m in missed_quoted)
        log.warning("quoted ('>') text names a still-ahead date with no order produced: %s",
                   dates_str)
        note = (f"V citovanom texte e-mailu (za '>') je dátum {dates_str}, ktorý ešte "
               f"neprešiel, no objednávka preň nevznikla — skontrolujte, či ide o novú "
               f"objednávku, alebo len starý citovaný text.")
        result["notes"] = f"{result['notes']} {note}".strip() if result.get("notes") else note

    result["prompt_hash"] = client.last_prompt_hash
    return result


# --- the subject and the body must agree about the day (#81.5) -------------

_SUBJ_DAY = re.compile(r"\b(\d{1,2})\s*\.\s*(\d{1,2})\s*\.(\s*(\d{4}|\d{2}))?")
# The SECOND endpoint always carries its own day.month; the FIRST endpoint's month is
# OPTIONAL (`m1`) — a common Slovak shorthand shares one month between both ends of a
# range ("17. - 22. 08. 2026", #289 incident: PNO Poprad's real subject). Named groups
# so `_range_days()` can read `d1`/`m1`/`d2`/`m2` directly instead of re-scanning the
# matched span for exactly two day.month pairs, which silently found only ONE pair (and
# therefore dropped the whole range) whenever the first endpoint's month was omitted —
# that gap was the actual root cause of #289, not a #163 regression.
_RANGE = re.compile(
    r"(?P<d1>\d{1,2})\s*\.\s*(?:(?P<m1>\d{1,2})\s*\.?\s*)?(?:-|–|do)\s*"
    r"(?P<d2>\d{1,2})\s*\.\s*(?P<m2>\d{1,2})")


_WEEKDAY = re.compile(
    r"\b(pondel|utor|stred|štvrt|stvrt|piat|sobot|nedeľ|nedel)\w*", re.IGNORECASE)


def _body_only(text: str) -> str:
    """The message text WITHOUT the `Subject:` / `From:` header block.

    `combined_text` is stored as "Subject: …\\nFrom: …\\nBody: …", so a naive scan finds the
    subject's day inside the body and every subject-vs-body contradiction looks like a mail
    that simply named two days.
    """
    text = text or ""
    marker = re.search(r"^Body:\s*", text, re.MULTILINE)
    if marker:
        return text[marker.end():]
    return re.sub(r"^(Subject|From|To|Date):.*$", "", text, flags=re.MULTILINE)


# An explicit day.month ANNOUNCED with "na" needs no trailing dot (#190). Real customer
# wording routinely omits it ("na 11.8 poprosím" — verified live on the 2026-08-06 CÉDER
# incident mail itself, messages.id=6091: neither "10.8" nor "11.8" carries a trailing dot
# anywhere in the message). `_SUBJ_DAY` above stays STRICT (trailing dot required) — it is
# also used, unwidened, by `date_conflict()`'s own direct subject-only single-day check,
# which needs "exactly one candidate" precision and every real subject line seen in this
# corpus so far already writes the trailing dot ("Objednávka 29.6.2026", "Objednávka od
# 06.07. - 11.07."). `_days_in()` below is the shared "was this day WRITTEN anywhere" scan
# (feeds `date_grounded`, `_orders_a_day_still_ahead`, and `date_conflict`'s BODY check) —
# it is widened here to ALSO catch the no-dot form, guarded by the announcing word "na" so
# a bare decimal quantity ("3.5 kg") is never misread as a date. This is the SAME guard
# `quoted_future_dates_uncovered` already used, narrower, for quoted text only (#187) —
# reused here, not reinvented, and now shared by both.
_ANNOUNCED_DAY = re.compile(
    r"\bna\s+(\d{1,2})\s*\.\s*(\d{1,2})(?:\s*\.\s*(\d{4}|\d{2}))?\b", re.IGNORECASE)
# "na" also precedes a WEIGHT or a PRICE ("chlieb na 3.5 kg", "cena na 1.50 eur"), not only
# a date — a unit/currency word immediately after still rules those out (a calendar-range
# check alone lets "3.5" through, since day=3/month=5 are both individually plausible).
_ANNOUNCED_DAY_UNIT_AFTER = re.compile(r"^\s*(?:kg|gr|g|ml|l|eur|€|ks|x)\b", re.IGNORECASE)


def _announced_days_in(text: str) -> set[tuple[int, int]]:
    """(day, month) pairs from an explicit 'na D.M[.Y]' mention, trailing dot optional,
    guarded against a weight/price immediately following (#190/#187)."""
    text = text or ""
    out: set[tuple[int, int]] = set()
    for m in _ANNOUNCED_DAY.finditer(text):
        day, month = int(m.group(1)), int(m.group(2))
        if not (1 <= day <= 31 and 1 <= month <= 12):
            continue
        if _ANNOUNCED_DAY_UNIT_AFTER.match(text[m.end():]):
            continue
        out.add((day, month))
    return out


def _days_in(text: str) -> set[tuple[int, int]]:
    """Every explicit day.month written in the text — the strict dotted form
    ("11.8."/"11.8.2026") plus the announced-but-undotted form ("na 11.8", #190)."""
    strict = {(int(d), int(m)) for d, m, _, _ in _SUBJ_DAY.findall(text or "")}
    return strict | _announced_days_in(text)



# --- #513: the mail's OWN text — never the quoted reply/forward history ------------------
# A reply quotes the earlier thread, and its dates ("Dňa ut 24. 11. 2026 … napísala(a):",
# "*Sent:* Tuesday, November 17, 2026", "> na štvrtok 12.11") are not the day the customer
# writes NOW. Date grounding read them as written days and held every such reply as a date
# conflict (Foyer msg 22510, 35 holds in 30 days).
_ATTACHMENTS_MARK = "\n\nAttachments:\n"
_ATTRIBUTION_START = re.compile(r"^\s*(dňa|dna|on|v|am)\b", re.IGNORECASE)
_ATTRIBUTION_VERB = re.compile(r"\b(nap[ií]sal|wrote|schrieb|napsal)", re.IGNORECASE)
_HISTORY_MARKER = re.compile(
    r"^\s*-{2,}\s*(original message|p[ôo]vodn[áa] spr[áa]va|forwarded message|"
    r"preposlan[áa] spr[áa]va)", re.IGNORECASE)
_HEADER_FROM = re.compile(r"^\s*\*?(from|od)\s*:\*?\s", re.IGNORECASE)
_HEADER_SENT = re.compile(r"^\s*\*?(sent|odoslan[ée]|date|d[áa]tum)\s*:\*?\s", re.IGNORECASE)


def _history_starts(lines: list[str], i: int) -> bool:
    line = lines[i]
    if _HISTORY_MARKER.match(line):
        return True
    if _ATTRIBUTION_START.match(line):
        # the attribution often wraps: "Dňa … <mail>" / "> napísala(a):" on a later line
        return any(_ATTRIBUTION_VERB.search(nxt) for nxt in lines[i:i + 3])
    if _HEADER_FROM.match(line):
        return any(_HEADER_SENT.match(nxt) for nxt in lines[i + 1:i + 3])
    return False


def own_text(text: str) -> str:
    """The customer's OWN words: the envelope and the body down to the first reply/forward
    history (an attribution line, an "Original Message" marker, an Outlook From/Sent block),
    without any `>`-quoted line — and the attachment texts, which are always kept."""
    text = text or ""
    head, sep, tail = text.partition(_ATTACHMENTS_MARK)
    lines = head.split("\n")
    # the envelope (Subject/From before "Body:") is never reply history
    body_at = next((i for i, ln in enumerate(lines) if ln.startswith("Body:")), 0)
    kept: list[str] = []
    own_body = False
    for i, line in enumerate(lines):
        if i > body_at and _history_starts(lines, i):
            break
        if line.lstrip().startswith(">"):
            continue
        kept.append(line)
        if i >= body_at and line.removeprefix("Body:").strip():
            own_body = True
    if not own_body:
        # nothing of its own (a bare forward / an all-quoted mail the #155 unquote kept):
        # the quoted text IS the order — keep grounding it on that (#163/#420)
        return text
    return "\n".join(kept) + (sep + tail if sep else "")

# --- a body that is quoted from line one is the order itself (#155) ---------

_QUOTE_PREFIX = re.compile(r"^\s*(?:>\s*)+")
# The envelope THIS add-on writes around the customer's text, plus the `===== file =====`
# attachment separator. None of it is customer content, so none of it may decide whether
# the customer's own text is quoted.
_ENVELOPE_LINE = re.compile(r"^(?:Subject|From|To|Date|Body|Attachments)\s*:", re.IGNORECASE)


def _today_day_month(today: str) -> tuple[int, int] | None:
    """(day, month) from `today`, accepting both `DD.MM.YYYY` and `YYYY-MM-DD`."""
    s = str(today or "").strip()
    parts = re.findall(r"\d+", s)
    if len(parts) < 3:
        return None
    if re.match(r"^\d{4}\b", s):
        return int(parts[2]), int(parts[1])
    return int(parts[0]), int(parts[1])


def _orders_a_day_still_ahead(text: str, today: str) -> bool:
    """Does the text ask for a day that has NOT already passed?

    The guard for the one case where unquoting would be harmful: an empty reply whose
    client quoted an OLD thread. That body is last week's order, and a past delivery date
    is not refused downstream — it ships (`pipeline` only skips the hold). So a quoted body
    is only accepted when at least one day it names is still ahead; otherwise the message
    keeps its old outcome, "no order found → enter by hand", which is the safe one.

    A relative-date order ("na pondelok") names no day to judge, and without a reference
    day nothing can be judged — both stay accepted rather than being blocked on a guess.
    """
    ref = _today_day_month(today)
    days = _days_in(_body_only(text))
    if not ref or not days:
        return True
    tday, tmonth = ref
    # `month + 6 < tmonth` = the order wraps into next year (December mail, January order).
    return any((m, d) >= (tmonth, tday) or m + 6 < tmonth for d, m in days)


def _unquote_line(line: str) -> str:
    """Drop the quote marker, keeping an envelope prefix (`Body: > …`) intact."""
    if _ENVELOPE_LINE.match(line.strip()):
        head, sep, rest = line.partition(":")
        return f"{head}{sep} {_QUOTE_PREFIX.sub('', rest.lstrip())}".rstrip()
    return _QUOTE_PREFIX.sub("", line)


def unquote_fully_quoted(text: str, today: str = "") -> str:
    """Strip `>` markers when the customer's WHOLE body is quoted (#155).

    Some mail clients quote every line of the message being composed, and customers do
    re-send a week's order that way. `prompts/extract.md` tells the model to ignore lines
    starting with `>` — correctly, so that a reply's old thread is not read as today's
    order — so such an email arrives at the model as nothing at all: CÉDER's four-day
    order (5.–8.8.) came back as "no order found" and was never entered.

    Markers are stripped ONLY when the body has no unquoted text of its own. A normal
    reply that adds fresh lines above an old thread keeps them, so the history goes on
    being ignored.

    This runs on the SAME string the model, the citation check and the table parser all
    read, so an item the model quotes without its `>` stays findable in the source —
    unquoting for the model alone would drop real items as unverifiable, which is the
    zero-width-space failure (#41, the AGEL order) all over again.
    """
    raw = str(text or "")
    lines = raw.splitlines()
    content = [s for s in (ln.strip() for ln in lines)
               if s and not _ENVELOPE_LINE.match(s) and not s.startswith("=====")]
    if not content or not all(_QUOTE_PREFIX.match(s) for s in content):
        return raw
    unquoted = "\n".join(_unquote_line(ln) for ln in lines)
    return unquoted if _orders_a_day_still_ahead(unquoted, today) else raw


# --- a genuine second order hiding in quoted text must be surfaced, not dropped (#187) -

def _quoted_body_only(text: str) -> str:
    """Just the QUOTED ('>'-prefixed) lines of the body, markers dropped — the portion the
    prompt (`prompts/extract.md`) tells the model to ignore entirely."""
    lines = []
    for ln in _body_only(text).splitlines():
        s = ln.strip()
        if _QUOTE_PREFIX.match(s):
            lines.append(_QUOTE_PREFIX.sub("", s))
    return "\n".join(lines)


# `_ANNOUNCED_DAY`/`_announced_days_in` (defined above, next to `_days_in`) used to live
# here as `_QUOTED_DAY`/`_quoted_days_in`, scoped only to quoted text — #190 generalized
# them to the whole "was this day written anywhere" scan, so `quoted_future_dates_uncovered`
# below now just calls the shared helper on the quoted-only text.


def quoted_future_dates_uncovered(source: str, today: str,
                                  covered: set[tuple[int, int]]) -> list[tuple[int, int]]:
    """Day.month dates written ONLY inside quoted ('>') lines, still ahead of `today`, that
    are not already covered by an order the pipeline actually produced.

    The model is told to ignore '>'-prefixed lines (correctly — #155 — so a stale quoted
    thread is not read as today's order) but in a MIXED body (fresh content above, a
    genuine SECOND order quoted below, e.g. a customer forwarding next week's order under
    this week's) that means the second order is thrown away with no trace at all: not
    shipped, not "ungrounded", not anywhere in the output. This never reads what the
    quoted text IS for — it only proves a still-ahead day was named there and never turned
    into an order, so a human can decide. `covered` is the set of (day, month) pairs the
    orders that WERE produced already account for — a day named in BOTH the fresh and the
    quoted portion is not a miss.
    """
    ref = _today_day_month(today)
    quoted_days = _announced_days_in(_quoted_body_only(source))
    if not ref or not quoted_days:
        return []
    tday, tmonth = ref
    still_ahead = {(d, m) for d, m in quoted_days
                  if (m, d) >= (tmonth, tday) or m + 6 < tmonth}
    return sorted(still_ahead - covered)


# --- the delivery date itself must be grounded (#163) -----------------------

def _range_days(source: str) -> set[tuple[int, int]]:
    """Every (day, month) spanned by an explicit range in the text ("06.07. - 11.07."),
    inclusive of both ends.

    A week written as a range and then broken down by weekday name ("Pondelok: ...
    Utorok: ...") DERIVES its individual days from that range — the same "reading the
    email, not inventing days" reasoning `date_conflict()` already applies (its own
    `derives_days`), extended here into the actual calendar days a delivery date is
    allowed to land on.
    """
    days: set[tuple[int, int]] = set()
    for m in _RANGE.finditer(source):
        # #289 review finding: making the first endpoint's month optional also makes
        # `_RANGE` match plain decimal-range prose with a lone leading digit ("5. - 6.5
        # kg chleba" -> d1=5, m1=None, d2=6, m2=5) that the OLD (both-endpoints-mandatory)
        # regex correctly rejected — this is a genuinely NEW false-positive class, not
        # just more of the pre-existing "3.5 - 4.5" tolerance (both endpoints already had
        # their own day.month there). Guarded the same way `_ANNOUNCED_DAY_UNIT_AFTER`
        # already guards `_ANNOUNCED_DAY` (#187/#190): a weight/currency/count unit
        # immediately after the match means this was never a date range.
        if _ANNOUNCED_DAY_UNIT_AFTER.match(source[m.end():]):
            continue
        d1, m1, d2, m2 = m.group("d1"), m.group("m1"), m.group("d2"), m.group("m2")
        # The first endpoint's month is optional in the regex — when omitted, the
        # shorthand shares the SECOND endpoint's month ("17. - 22. 08." = 17.08.-22.08.,
        # #289). Reading the two endpoints straight off the named groups (rather than
        # re-scanning the matched text for exactly two day.month pairs, the old
        # approach) is what makes this shorthand recognizable at all: a plain pair-scan
        # never finds a pair for a month-less first endpoint, so it always found only
        # ONE pair and dropped the whole range.
        m1_omitted = m1 is None
        if m1_omitted:
            m1 = m2
        # 2000 and 2004 are both leap years, four apart — a placeholder pair that lets a
        # literal "29.02." endpoint construct cleanly in EITHER branch below, instead of
        # raising ValueError and silently dropping the whole range.
        try:
            start = date(2000, int(m1), int(d1))
            end = date(2000, int(m2), int(d2))
        except ValueError:
            continue
        if end < start:
            # #289 review finding: a range whose first month was OMITTED (m1 defaulted to
            # m2) has no reliable month to wrap into — eliding the month only makes sense
            # when both ends genuinely share it, so a defaulted m1 producing end < start
            # means the text is malformed/ambiguous ("28. - 3. 01." with no way to tell
            # whether 28. means December or January), not a real Dec->Jan range. Guessing
            # a wrap here produced a bogus ~40-day span in the wrong months (verified:
            # "od 28. - 3. 01. 2026" -> dates scattered across Jan-March). Skip the range
            # instead of inventing days from an unresolvable ambiguity — an explicit month
            # on BOTH ends (m1 not omitted) still wraps exactly as before.
            if m1_omitted:
                continue
            end = date(2004, end.month, end.day)   # wraps into the next year (Dec -> Jan)
        cur = start
        while cur <= end and (cur - start).days < 40:   # a "week" range, not unbounded
            days.add((cur.day, cur.month))
            cur += timedelta(days=1)
    return days


def date_grounded(date_str: str, source: str) -> bool:
    """Is this delivery date actually written (or derivable) in the source text?

    The same citation requirement `verify()` already applies to every ITEM
    (`quote_in_source`/`item_in_source`) — applied here to the date itself. A delivery date
    is grounded when:

    - its (day, month) appears as a written day.month token ANYWHERE in the source
      (subject + body, quoted content included: a stale quoted date is exactly the
      evidence that proves an order is stale, so dropping it here would hide the
      staleness), OR
    - it falls inside an explicit range written in the text ("od 06.07. - 11.07." legitimately
      derives every day 06.07.-11.07., even though a per-weekday breakdown never repeats each
      one's digits — `_range_days` above), OR
    - the source names no explicit day.month token (and no range) at all — the ordinary
      relative-date case ("zajtra", "pondelok", the prompt's own "no date at all -> tomorrow"
      default) has nothing written to hold the computed date accountable against, so it is
      accepted as before.

    Only fails when the text DOES name explicit day(s)/a range and the returned date matches
    NONE of them — the exact shape of a model re-dating a stale quoted order onto an
    unwritten day (#163, msg 5679: text says "25.7." with no range, the model invented
    "08.08.2026" — 8.8 occurs nowhere in the mail and no range could derive it either).
    """
    return date_ground_conflict(date_str, source) is None


def date_ground_conflict(date_str: str, source: str) -> set[tuple[int, int]] | None:
    """The written day(s) an extracted delivery date matches NONE of, or `None` when the
    date is grounded.

    `None` (grounded — accept exactly as `date_grounded` always did) when the date is
    unparseable, when the source names no explicit day/range at all (ordinary
    relative-date order), or when the date matches a written day/range. Returns the
    non-empty set of written `(day, month)` pairs ONLY in the #163 shape — the text DID
    name explicit day(s) and the returned date landed on none of them.

    #420: that shape is NOT only a model-invented date (msg 5679: text "25.7.", model
    "08.08." — nowhere in the mail); it is ALSO a corrected typo at a stated weekday
    (msg 11059: text "14.8." + "pondelok", model "14.09."). #163 dropped both silently;
    the caller now KEEPS the order and holds it with a `date` board question instead, so
    neither is ever lost or silently shipped on a guess.
    """
    claimed = _days_in(str(date_str or ""))
    if not claimed:
        return None   # unparseable — nothing to hold accountable, don't invent a reject
    own = own_text(source)      # #513: never the quoted reply history
    written = _days_in(own) | _range_days(own)
    if not written:
        return None   # no explicit day or range anywhere -> ordinary relative-date order
    if claimed & written:
        return None   # the extracted date matches a written day -> grounded
    return written


def _ref_date(today: str) -> date | None:
    """The mail's own date as a `date`, from `DD.MM.YYYY` or ISO `YYYY-MM-DD`."""
    s = str(today or "").strip()
    iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)   # tolerate an ISO datetime suffix too
    if iso:
        y, mo, d = int(iso.group(1)), int(iso.group(2)), int(iso.group(3))
    else:
        parts = re.findall(r"\d+", s)
        if len(parts) < 3:
            return None
        d, mo, y = int(parts[0]), int(parts[1]), int(parts[2])
    try:
        return date(y, mo, d)
    except ValueError:
        return None   # not a real calendar date -> caller treats the mail date as unknown


def _next_future_day_month(day: int, month: int, ref: date) -> date | None:
    """The soonest date >= `ref` for a WRITTEN `day.month`.

    The written month in the mail's own year when that is not already past (a stated month
    still ahead is trusted — "20.12." stays 20.12.); otherwise the next month forward that
    contains that day (#420: the typo is almost always in the MONTH — the customer writes
    last month's number — while the DAY is right, so "14.8." written in September, 14.8.
    already gone, resolves to 14.9.). Never the naive "next year's exact 14.8." — that is
    useless to the warehouse.
    """
    written_month = None
    try:
        written_month = date(ref.year, month, day)
    except ValueError:
        written_month = None   # e.g. 31 in a 30-day month -> fall through to the walk
    if written_month is not None and written_month >= ref:
        return written_month
    y, m = ref.year, month
    for _ in range(13):
        m += 1
        if m > 12:
            m, y = 1, y + 1
        try:
            cand = date(y, m, day)
        except ValueError:
            continue   # this month has no such day (e.g. 31 in Feb) -> try the next
        if cand >= ref:
            return cand
    return None


def _compact_day(date_str: str) -> str:
    """"14.09.2026" / "2026-09-14" -> "14.9." for a human-readable reason line."""
    ref = _ref_date(date_str)
    if ref:
        return f"{ref.day}.{ref.month}."
    return str(date_str or "")


def date_conflict_candidates(written: set[tuple[int, int]], model_dates: list[str],
                             today: str) -> list[str]:
    """The ordered, deduplicated `DD.MM.YYYY` candidates offered on the board when a
    written day.month conflicts with the extracted date (#420):

    1. the next FUTURE occurrence of each written day.month relative to the mail date,
    2. the model's own extracted date(s),
    3. the mail date + 7 days.

    The free "iný dátum" input is offered by the `date` question kind itself
    (`teach._validate_date` accepts any valid DD.MM.RRRR), so it needs no entry here.
    """
    ref = _ref_date(today)
    out: list[str] = []

    def _add(value: str) -> None:
        if value and value not in out:
            out.append(value)

    if ref:
        # the next-future written date(s) come first, SOONEST first (chronological, not
        # day-major) so the top button is the most likely day; a junk token the strict
        # scan produced ("verzia 1.13." -> month 13) is range-filtered out, and a written
        # RANGE (which `date_ground_conflict` also feeds in) is capped so the board never
        # renders dozens of date buttons.
        resolved = sorted(
            nxt for d, m in written
            if 1 <= d <= 31 and 1 <= m <= 12
            and (nxt := _next_future_day_month(d, m, ref)) is not None)
        for nxt in resolved[:6]:
            _add(nxt.strftime("%d.%m.%Y"))
    for md in model_dates:
        parsed = _ref_date(md)
        _add(parsed.strftime("%d.%m.%Y") if parsed else str(md or ""))
    if ref:
        _add((ref + timedelta(days=7)).strftime("%d.%m.%Y"))
    return out


def date_conflict(subject: str, dates: list[str], body: str = "") -> str:
    """The problem to report when the stated day and the ordered day(s) disagree.

    Two independent checks, both ending in "a human decides instead of the model guessing":

    1. The SUBJECT names ONE day and the order is for another (#81.5). Real mail: subject
       "Objednávka 29.6.2026", body "na 28.6.2026" — a Sunday. A RANGE in the subject
       ("od 06.07. - 11.07.") is not a contradiction, nor is a subject day among the ordered days.
    2. The BODY names exactly ONE delivery day but the order came back with SEVERAL. The same
       AGEL Levoča mail flipped between live corpus runs (2026-08-01): sometimes the model
       refused the contradiction, sometimes it "solved" it by shipping BOTH days as separate
       orders — which check 1 cannot see, because the subject's 29.6. IS then among the ordered
       days. A day nobody wrote is a day nobody ordered; this is the item `sourceQuote` rule
       applied to dates. Only a body that spells out exactly one day can prove this, so a
       relative-date mail ("na pondelok", no day written) is untouched.
    """
    subject = subject or ""
    if not dates:
        return ""
    ordered_days = set()
    for d in dates:
        parts = re.findall(r"\d+", str(d))
        if len(parts) >= 2:
            ordered_days.add((int(parts[0]), int(parts[1])))
    text = own_text(_body_only(body))   # #513: never the quoted reply history
    body_days = _days_in(text)
    # A mail that names the week once and then lists "Pondelok:/Utorok:/…", or states a
    # range, DERIVES its extra days from what it says — that is reading the email, not
    # inventing days. Only a body with neither may be held to its single written day.
    derives_days = bool(_WEEKDAY.search(text) or _RANGE.search(text))
    if not derives_days and len(body_days) == 1 and len(ordered_days) > 1:
        only = next(iter(body_days))
        return (f"E-mail hovorí o jedinom dni {only[0]}.{only[1]}., ale objednávka vyšla na "
                f"{', '.join(dates)} — ostatné dni nikto nenapísal, treba potvrdiť")
    if _RANGE.search(subject):
        return ""
    found = _SUBJ_DAY.findall(subject)
    if len(found) != 1:
        return ""                       # no day, or several: not a single stated day
    day, month = int(found[0][0]), int(found[0][1])
    if not ordered_days or (day, month) in ordered_days:
        return ""
    return (f"Predmet e-mailu hovorí {found[0][0]}.{found[0][1]}., ale objednávka je na "
            f"{', '.join(dates)} — dva rôzne dni, treba potvrdiť")
