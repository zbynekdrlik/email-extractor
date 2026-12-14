---
paths:
  - "email-extractor/app/orders/dl_own_issue.py"
  - "email-extractor/app/orders/dl_nonwarehouse.py"
  - "email-extractor/app/orders/dl_document.py"
---
# Our OWN delivery notes are not goods receipts (#519)

The office scanner (`tlaciaren@`) forwards suppliers' delivery notes AND our own signed ones.
**Never block the scanner or its address** (owner, 14.12.2026) — decide per document, by issuer.

- Own issuer (`dl_own_issue.is_own_name`) + own number (`<YY>7` + 6 digits, `YY` = year of the
  mail ±1) → terminal `not_warehouse`, nothing posted. The year matters: a supplier numbering
  `1<YY>…` reaches `127xxxxxx` in 2027, the same bare shape.
- Own issuer, not provably ours → review, never uploaded, and decided only AFTER
  `_match_supplier`: the model may have read the BUYER (us) as the supplier, and a taught sender
  can still find the real one. A CMR is never skipped (its consignee box feeds `supplierName`).
- That review passes NO `supplier_ean` to `_post_review`: our card identifies no real supplier, so
  it would merge two suppliers' documents with one number into a single ❗ (same as #407 scanner).
- Matched to our card but another issuer is printed → review too (`may_be_own_name`).
- If CODEX ever changes our numbering, own notes show up as these reviews — extend
  `_OWN_NUMBER_RE`, do not drop the number check.
- „Netýka sa skladu" (`dl_nonwarehouse`) does NOT stop a supplier with a matched card whose
  lines match the catalog (the #314 override). A supplier that must never ship needs its own gate.
