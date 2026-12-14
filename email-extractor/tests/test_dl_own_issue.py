"""#519 — a delivery note WE issued (supplier = SLOVNORMAL) is never a goods receipt.

The office scanner forwards both suppliers' delivery notes and our own signed ones, so the
decision is per document, never per sender."""
from datetime import UTC, datetime

import pytest
from test_dl_cmr import _CMR_TEXT
from test_dl_worker import (
    ITEM_MATCHED,
    SUPPLIER_MATCHED,
    FakeClient,
    _attach,
    _cfg,
    _dl_question_count,
    _doc,
    _msg,
    _snapshot,
)

from app.orders import dl_own_issue, dl_snapshot, dl_supplier_memory, dl_worker

SCANNER = "tlaciaren@slovnormal.sk"
OWN_NUMBER = f"{datetime.now(UTC):%y}7000001"
OWN_CARD = {"matched": True, "ean_edi": "2000000000009", "name": "SLOVNORMAL, s.r.o.",
            "matchConfidence": 0.98, "matchReason": "presná zhoda"}


def _own_doc(number=OWN_NUMBER, name="SLOVNORMAL, s.r.o."):
    doc = _doc(doc_number=number)["documents"][0]
    doc.update(supplierName=name, supplierCity="Granč - Petrovce", supplierEmail="")
    return doc


def _run(pg, tmp_path, docs, *, from_addr=SCANNER, text="dodaci list text", **answers):
    _snapshot(pg)
    pg.execute(   # prod's supplier list carries our own card too
        "INSERT INTO dl_supplier_snapshot (snapshot_id, ean_edi, name, emails, city) "
        "VALUES (%s, %s, %s, '{}', 'Granč - Petrovce')",
        (dl_snapshot.latest_snapshot_id(pg), OWN_CARD["ean_edi"], OWN_CARD["name"]))
    _msg(pg, mid="scan1", subject="Scan", from_addr=from_addr)
    _attach(pg, tmp_path, "scan1", filename="scan.pdf", text=text)
    client = FakeClient({"dl_documents": [{"documents": docs}], **answers})
    uploaded, posted = [], []
    cfg = _cfg(delivery_notes_engine="python", delivery_notes_scanner_senders=SCANNER, data_dir=str(tmp_path),
               dashboard_base_url="http://board.test")
    assert dl_worker.tick(
        pg, cfg, client=client,
        upload=lambda c, name, content, dir_override=None: uploaded.append(name),
        post=lambda c, h: posted.append(h) or 1) == 1
    status = pg.execute(
        "SELECT proc_status FROM messages WHERE message_id='scan1'").fetchone()[0]
    return uploaded, posted, status


def test_our_own_delivery_note_is_not_uploaded_and_bothers_nobody(pg, tmp_path):
    uploaded, posted, status = _run(pg, tmp_path, [_own_doc()],
                                    dl_supplier=[OWN_CARD], dl_item=[ITEM_MATCHED])
    assert uploaded == [] and posted == []
    assert status == "not_warehouse"
    assert pg.execute("SELECT count(*) FROM desadv_sent").fetchone()[0] == 0
    assert _dl_question_count(pg) == 0


def test_a_suppliers_delivery_note_in_the_same_scan_still_ships(pg, tmp_path):
    supplier_doc = _doc(doc_number="0100000077")["documents"][0]
    uploaded, posted, status = _run(
        pg, tmp_path, [_own_doc(), supplier_doc],
        dl_supplier=[SUPPLIER_MATCHED], dl_item=[ITEM_MATCHED])
    assert len(uploaded) == 1 and "0100000077" in uploaded[0]
    assert status == "ok"


def test_our_name_with_a_foreign_number_is_reviewed_never_lost(pg, tmp_path):
    """The model may read the BUYER (us) as the supplier of a real delivery."""
    uploaded, posted, status = _run(pg, tmp_path, [_own_doc(number="DL-5512")],
                                    dl_supplier=[OWN_CARD], dl_item=[ITEM_MATCHED])
    assert uploaded == [] and status == "review"
    assert len(posted) == 1 and "SLOVNORMAL" in posted[0]


def test_a_suppliers_number_of_the_same_shape_is_reviewed_not_skipped(pg, tmp_path):
    """A supplier numbering 1<YY>… reaches 127xxxxxx in 2027: nine digits with a 7 in third
    place, but not OUR year — a real receipt with a misread issuer must stay visible."""
    uploaded, posted, status = _run(pg, tmp_path, [_own_doc(number="127000001")],
                                    dl_supplier=[OWN_CARD], dl_item=[ITEM_MATCHED])
    assert uploaded == [] and status == "review" and len(posted) == 1


def test_a_taught_sender_still_ships_when_the_issuer_was_misread_as_us(pg, tmp_path):
    dl_supplier_memory.remember(pg, "dodavatel@lunys.sk", SUPPLIER_MATCHED["ean_edi"],
                                "Pekáreň Lunys")
    uploaded, _posted, status = _run(pg, tmp_path, [_own_doc(number="DL-5512")],
                                     from_addr="dodavatel@lunys.sk", dl_item=[ITEM_MATCHED])
    assert len(uploaded) == 1 and status == "ok"


def test_our_name_without_a_matched_card_is_reviewed(pg, tmp_path):
    uploaded, posted, status = _run(
        pg, tmp_path, [_own_doc(number="DL-5512", name="SLOVNORMAL neznáma prevádzka")],
        dl_supplier=[{"matched": False, "ean_edi": "", "name": "", "matchConfidence": 0.1,
                      "matchReason": "nenájdený"}])
    assert uploaded == [] and status == "review"
    assert len(posted) == 1 and "nie je z nášho" in posted[0]
    assert _dl_question_count(pg) == 0


def test_a_cmr_naming_us_is_never_skipped_silently(pg, tmp_path):
    """On a CMR the consignee box feeds `supplierName`, so our name there means a delivery TO us."""
    uploaded, posted, status = _run(pg, tmp_path, [_own_doc()], text=_CMR_TEXT,
                                    dl_supplier=[OWN_CARD], dl_item=[ITEM_MATCHED])
    assert uploaded == [] and status == "review" and len(posted) == 1
    assert "CMR" in posted[0] and "nie je z nášho" not in posted[0]


def test_two_deliveries_misread_as_us_with_one_number_are_both_reported(pg, tmp_path):
    """Our own card identifies no real supplier, so it must not merge two reviews into one."""
    _uploaded, posted, _status = _run(pg, tmp_path, [_own_doc(number="100123")],
                                      dl_supplier=[OWN_CARD])
    _msg(pg, mid="scan2", subject="Scan", from_addr=SCANNER)
    _attach(pg, tmp_path, "scan2", filename="scan.pdf")
    client = FakeClient({"dl_documents": [{"documents": [_own_doc(number="0100123")]}],
                         "dl_supplier": [OWN_CARD]})
    cfg = _cfg(delivery_notes_engine="python", delivery_notes_scanner_senders=SCANNER, data_dir=str(tmp_path))
    dl_worker.tick(pg, cfg, client=client, upload=lambda *a, **k: None,
                   post=lambda c, h: posted.append(h) or 1)
    assert len(posted) == 2


def test_another_printed_issuer_matched_to_our_card_is_reviewed(pg, tmp_path):
    uploaded, posted, status = _run(pg, tmp_path, [_own_doc(name="Pekáreň Vzorová")],
                                    dl_supplier=[OWN_CARD], dl_item=[ITEM_MATCHED])
    assert uploaded == [] and status == "review"
    assert len(posted) == 1 and "Pekáreň Vzorová" in posted[0]


def test_an_unread_issuer_matched_to_our_own_card_is_stopped_too(pg, tmp_path):
    uploaded, _posted, status = _run(pg, tmp_path, [_own_doc(name="SL0VNORMAL, s.r.o.")],
                                     dl_supplier=[OWN_CARD], dl_item=[ITEM_MATCHED])
    assert uploaded == [] and status == "not_warehouse"


@pytest.mark.parametrize("name,own", [
    ("SLOVNORMAL, s.r.o.", True), ("SLOVNORMALs.r.o.  KE Štúrova", True),
    ("slovnormal", True), ("SLOVNORMAL-MIX, Granč-Petrovce", True),
    ("Pekáreň Lunys", False), ("Dodávateľ pre SLOVNORMAL, s.r.o.", False), ("", False)])
def test_is_own_name(name, own):
    assert dl_own_issue.is_own_name(name) is own


@pytest.mark.parametrize("number,own", [
    ("267000001", True), ("267 000 001", True), ("257999999", True), ("277000001", True),
    ("127000001", False), ("247000001", False), ("26700001", False), ("", False)])
def test_is_own_number_is_tied_to_the_year_of_the_mail(number, own):
    assert dl_own_issue.is_own_number(number, datetime(2026, 12, 14, tzinfo=UTC)) is own


@pytest.mark.parametrize("number,printed,cmr,expected", [
    ("", "SLOVNORMAL", False, "číslo dokladu sa neprečítalo"),
    ("DL-1", "SLOVNORMAL", False, "nie je z nášho číslovania"),
    (OWN_NUMBER, "SLOVNORMAL", True, "CMR"),
    (OWN_NUMBER, "Pekáreň Vzorová", False, "„Pekáreň Vzorová“")])
def test_the_review_says_what_is_actually_wrong(number, printed, cmr, expected):
    assert expected in dl_own_issue.review_reason(number, printed, cmr)
