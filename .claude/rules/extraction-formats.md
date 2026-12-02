---
paths:
  - "email-extractor/app/extract.py"
  - "email-extractor/tests/test_extract*.py"
---

# Attachment extraction — format gotchas that cost us real orders

Everything here was a live data-loss bug (#23, #41, #37). Read before touching a
handler; do not re-derive it from the library docs.

## The declared MIME lies — sniff the bytes

Senders mislabel spreadsheets constantly. `application/vnd.ms-excel` regularly
arrives on real OOXML or CSV, and pushing that into `xlrd` raises → `flag='error'`
and **the whole order text is lost** (no classifier, no Vision, nothing).

Dispatch on magic bytes: `PK` → `_extract_xlsx`, `\xd0\xcf\x11\xe0` (OLE2) → `_extract_xls`,
otherwise decode as text. Same reflex for any new format: trust bytes, not headers,
not extensions.

## Spreadsheet grids: empty cells are DATA

A blank trailing "quantity" column must stay blank so the columns line up — the AI
reads the grid positionally. Hence `_grid_rows()` pads rows and preserves empty cells.

Two consequences:

- **ODF `number-columns-repeated` MUST be expanded** (`_odf_row_cells`). Calc
  run-length-encodes runs of identical cells; reading a run as one cell shifts every
  following column LEFT and the quantity is read from the wrong column.
- **Cap the expansion** (`ODF_MAX_REPEAT = 256`) and trim only *trailing* padding —
  Calc pads rows to 1024+ empty columns, which would otherwise bloat `combined_text`.

## ODF comes in two containers

`odf.opendocument.load()` reads ONLY zip-packaged ODF. Flat single-XML ODF
(`.fods`/`.fodt`, what LibreOffice writes on "flat XML" export) raises `BadZipFile`.
`_extract_flat_odf()` handles it with ElementTree. If you add an ODF path, decide the
container first (`data[:2] == b"PK"`).

## Legacy `.xls` dates are floats

`xlrd` returns date cells as serials, so a delivery date silently became `46237`.
Convert `XL_CELL_DATE` via `xlrd.xldate.xldate_as_datetime(v, book.datemode)`
(`_xls_cell`); time-only serials (< 1) render as `HH:MM`; an out-of-range serial falls
back to the raw value rather than raising.

## TNEF (`winmail.dat`) is deliberately NOT handled

Outlook sometimes wraps the real attachments in `application/ms-tnef`. Those land as
`flag='unsupported'` (visible, never silently dropped). Measured on live data
2026-07-30 (7 days): 3 occurrences, all from read receipts ("Prečítané: …"), an
auto-reply and internal mail — **zero customer orders**. So a TNEF handler (a new
runtime dependency in the add-on image) is not worth it. Re-measure with the query
below before revisiting; if real orders start arriving this way, then add it.

```sql
SELECT m.from_addr, left(m.subject,60), m.category, count(*)
FROM attachments a JOIN messages m ON m.message_id = a.message_id
WHERE a.mime LIKE '%tnef' GROUP BY 1,2,3 ORDER BY 4 DESC;
```

## Invisible characters break quantities

Strip zero-width characters (U+200B & co.) at ingest — `45​ks` parsed as a different
number (#41, AGEL incident).

## Testing rules for this file

- Fixtures are **synthetic and generated in the test** (odfpy / openpyxl / xlwt), never
  real customer files. `xlwt` is in `requirements-dev.txt` purely to author `.xls`.
- One fixture + one assertion per sub-bug, RED committed before GREEN.
- Assert on the tab-joined grid (`_grid_rows` joins with `\t`), and assert the quantity
  lands in the expected column index — that is the thing that actually regresses.
- Never let a handler swallow an exception into `flag='error'` silently in a test: assert
  `r["flag"] != "error"` with `r.get("error")` in the message, or the next regression
  looks like a pass.

## Every external OCR/render call needs a timeout — ingest is serial (#515)

`main.run_once` → `_poll_folder` → `extract_attachment` runs one mail at a time. One
`tesseract`/`pdftoppm` call that never finishes therefore stops ingest of ALL later mail,
orders included (2.12.2026: one ordinary 2480×3508 A4 scan, ~50 min with no orders). A
restart does not help, because the first cycle OCRs the same attachment again.
`image_to_data(..., timeout=OCR_PAGE_TIMEOUT_S)` and `convert_from_bytes(..., timeout=
OCR_RENDER_TIMEOUT_S)` bound it. A timed-out page ends OCR for that attachment and routes it
to AI Vision.

- Match ONLY pytesseract's own `RuntimeError("Tesseract process timeout")`, checked by exact
  type and message. `TesseractError` is a `RuntimeError` subclass, and its stderr can contain
  "timeout", so a substring check would swallow a real failure.
- Live diagnosis of a stall: `ps` inside the container. The main python thread waits on a
  long-running `tesseract` child, and the IMAP UIDNEXT has moved past our max `imap_uid`.
- Tests: real tesseract with `OCR_PAGE_TIMEOUT_S = 0.001`, no mocks. The result dict ALWAYS
  has an `error` key (None on success), so assert `res.get("error") is None`, never
  `"error" not in res`.
