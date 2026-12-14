---
paths:
  - "email-extractor/app/orders/dl_own_issue.py"
  - "email-extractor/app/orders/dl_nonwarehouse.py"
  - "email-extractor/app/orders/dl_document.py"
---
# Our OWN delivery notes are not goods receipts (#519)

The office scanner (`tlaciaren@`) forwards suppliers' delivery notes AND our own signed ones.
**Never block the scanner or its address** (owner, 14.12.2026) — decide per document, by issuer.

- Own issuer (`dl_own_issue.is_own_name`: extracted name, then the matched card) + own number
  (`<YY>7` + 6 digits) → terminal `not_warehouse`, nothing posted.
- Own issuer + any other number → review, never uploaded: the model may have read the BUYER (us)
  as the supplier of a real delivery. If CODEX ever changes our numbering, own notes show up as
  these reviews — extend `_OWN_NUMBER_RE`, do not drop the number check.
- „Netýka sa skladu" (`dl_nonwarehouse`) does NOT stop a supplier with a matched card whose
  lines match the catalog (the #314 override). A supplier that must never ship needs its own gate.
