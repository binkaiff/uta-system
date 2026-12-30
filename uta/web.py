from flask import (
    Flask,
    render_template,
    request,
    jsonify,
    send_file,
    session,
    redirect,
    url_for,
)

from werkzeug.utils import secure_filename

from openpyxl import Workbook, load_workbook

from openpyxl.styles import Font, PatternFill, Alignment

import os

import shutil

from datetime import datetime, timedelta, timezone

import json

from functools import wraps

import hashlib


import tempfile

import threading

from io import BytesIO

from reportlab.pdfgen import canvas

from reportlab.lib.pagesizes import A4

from reportlab.lib.utils import ImageReader




app = Flask(__name__)


def local_now():
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).replace(tzinfo=None)


from . import guard, storage
import sys, uuid, re
from flask import g
from openpyxl.comments import Comment
from decimal import Decimal
from pathlib import Path
from . import paperwork

# storage.bind supplies these paths for each temporary Accounts workspace
# and during migration. Never fall back to the project's legacy data files.
EXCEL_DIR: str
CHEQUE_UPLOAD_DIR: str
BACKUP_DIR: str
DELETED_MONTHS_DIR: str
MONTHS_FILE: str
CHEQUE_DEPOSITS_FILE: str
BACKUP_MONTHS_FILE: str

guard.install(app, sys.modules[__name__])
from .refund_storage import refund_pending_count
from .refund_module import bp as refund_bp
app.register_blueprint(refund_bp)
CHEQUE_SECTION_MARKER = "CHEQUE DEPOSITS"
ALLOWED_CHEQUE_EXTENSIONS = {"png", "jpg", "jpeg", "webp"}

app.config["MAX_CONTENT_LENGTH"] = 10 * 1024 * 1024

# Serialize Accounts Excel reads/writes so simultaneous requests cannot overwrite each other.
RECORD_IO_LOCK = threading.RLock()


def load_cheque_deposits():
    p = Path(CHEQUE_DEPOSITS_FILE)
    rows = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    if not isinstance(rows, dict):
        raise ValueError("Invalid deposit file")
    return rows


def save_cheque_deposits(data):

    with open(CHEQUE_DEPOSITS_FILE, "w", encoding="utf-8") as f:

        json.dump(data, f, indent=2, ensure_ascii=False)


def get_month_cheque_deposits(month_name):

    if not month_name:

        return []

    deposits = load_cheque_deposits()

    # Hidden auto-generated deposits are kept as small tombstones so a deleted
    # cheque does not immediately reappear the next time Accounts records sync.
    # They are internal state only and must never be shown in the UI/PDF list.
    rows = [
        item
        for item in deposits.values()
        if item.get("month") == month_name
        and not item.get("auto_hidden")
        and not item.get("manual_hidden")
        and item.get("deposit_id")
    ]

    rows.sort(
        key=lambda x: (
            str(x.get("date", "")),
            str(x.get("time", "")),
            str(x.get("created_at", "")),
        )
    )

    return rows


def next_cheque_deposit_id(month_name):

    prefix = "CHQ-" + local_now().strftime("%Y%m%d")

    deposits = load_cheque_deposits()

    used = []

    for dep_id in deposits.keys():

        if dep_id.startswith(prefix + "-"):

            try:

                used.append(int(dep_id.rsplit("-", 1)[1]))

            except Exception:

                pass

    return f"{prefix}-{max(used, default=0) + 1:03d}"


def cheque_file_allowed(filename):

    return (
        "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_CHEQUE_EXTENSIONS
    )


def find_cheque_section_row(ws):

    for row_no in range(1, ws.max_row + 1):

        if str(ws.cell(row_no, 1).value or "").strip().upper() == CHEQUE_SECTION_MARKER:

            return row_no

    return None


def remove_cheque_section(ws):
    """Remove the cheque-history block and any merged cells it created.

    OpenPyXL does not reliably move/remove merged ranges when rows are deleted. A
    stale merged A:F range can later land on a normal transaction row and silently
    erase Ref/Date/Subject/Payment cells when the workbook is saved. That was the
    root cause of records disappearing and UTA references jumping backwards.
    """
    marker_row = find_cheque_section_row(ws)
    if marker_row:
        for merged in list(ws.merged_cells.ranges):
            if merged.min_row >= marker_row or merged.max_row >= marker_row:
                ws.unmerge_cells(str(merged))
        ws.delete_rows(marker_row, ws.max_row - marker_row + 1)
        try:
            ws._current_row = _last_meaningful_record_row(ws)
        except Exception:
            pass


def _cheque_subject_matches(subject, in_payment=0, out_payment=0):
    """Identify transaction rows that represent cheque *deposits*.

    Plain 'Cheque' and explicit 'Cheque Deposit' labels are deposits. Variants such
    as 'Cheque x4' are also accepted when money is coming IN, but outgoing cheque
    payment labels and 'Bureau Cheque' are not turned into deposit slips.
    """
    text = " ".join(str(subject or "").strip().lower().split())
    if not text:
        return False
    if text == "cheque" or "cheque deposit" in text:
        return True
    return "cheque" in text and parse_amount(in_payment, 0) > 0


def _auto_cheque_deposit_id(month_name, ref_no):
    """Create a deterministic display ID from the current UTA reference."""
    try:
        month_code = datetime.strptime(month_name, "%B_%Y").strftime("%Y%m")
    except Exception:
        month_code = (
            "".join(ch for ch in str(month_name or "") if ch.isalnum())[:12] or "MONTH"
        )
    ref_code = "".join(ch for ch in str(ref_no or "").upper() if ch.isalnum()) or "REF"
    return f"AUTO-{month_code}-{ref_code}"


def _auto_cheque_source_key(
    month_name, date_value, subject, in_payment, out_payment, occurrence=1
):
    """Stable-ish source identity independent of the mutable UTA reference number.

    References are re-numbered when records are inserted/deleted.  Using the record
    values plus a duplicate occurrence counter lets an edited/deleted cheque-deposit
    preference survive normal UTA re-indexing.
    """
    subject_norm = " ".join(str(subject or "").strip().lower().split())
    payload = "|".join(
        [
            str(month_name or ""),
            str(date_value or ""),
            subject_norm,
            f"{parse_amount(in_payment, 0):.2f}",
            f"{parse_amount(out_payment, 0):.2f}",
            str(int(occurrence or 1)),
        ]
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def _auto_cheque_hidden_key(source_key):
    return f"__AUTO_HIDDEN__{source_key}"


def _normalise_cheque_amount(value):
    return round(parse_amount(value, 0), 2)


def _deposit_ref_values(entry):
    """Return all UTA reference-like values stored on a cheque deposit."""
    values = set()
    for key in ("linked_ref", "source_ref"):
        value = str((entry or {}).get(key) or "").strip().upper()
        if value.startswith("UTA-"):
            values.add(value)
    return values


def _linked_cheque_deposit_ids(month_name, ref_no, record_id):
    """Find cheque-deposit rows that represent the given Accounts transaction."""
    target = str(ref_no or "").strip().upper()
    if not month_name or not target:
        return []

    deposits = load_cheque_deposits()
    matches = []
    for dep_id, entry in deposits.items():
        if entry.get("month") != month_name:
            continue
        if entry.get("auto_hidden") or entry.get("manual_hidden"):
            continue
        uid = (
            entry.get("source_uid")
            if entry.get("auto_generated")
            else entry.get("linked_uid")
        )
        if uid == record_id or (
            not uid
            and entry.get("excel_added")
            and target in _deposit_ref_values(entry)
        ):
            matches.append(dep_id)
    return matches


def _delete_cheque_deposit_entries(deposit_ids):
    """Delete cheque deposit JSON rows and their uploaded images without touching Accounts rows."""
    ids = {str(x or "").strip() for x in (deposit_ids or []) if str(x or "").strip()}
    if not ids:
        return 0

    deposits = load_cheque_deposits()
    removed = 0
    for dep_id in list(ids):
        entry = deposits.get(dep_id)
        if not entry:
            continue
        image_filename = str(entry.get("image_filename") or "").strip()
        if image_filename:
            image_path = os.path.join(CHEQUE_UPLOAD_DIR, image_filename)
            if os.path.exists(image_path):
                try:
                    os.remove(image_path)
                except OSError:
                    pass
        del deposits[dep_id]
        removed += 1

    if removed:
        save_cheque_deposits(deposits)
    return removed


def _sync_manual_cheque_deposits_from_transaction(
    deposit_ids,
    month_name,
    new_ref,
    date_value,
    subject,
    in_payment,
    out_payment,
):
    """Keep manual cheque slips identical to their linked Accounts transaction.

    Auto-generated slips are rebuilt by sync_auto_cheque_deposits_from_records().
    Manual slips remain user-entered documents, but their transaction-bound date,
    amount and UTA link must follow the Accounts row so the two views cannot drift.
    """
    ids = {str(x or "").strip() for x in (deposit_ids or []) if str(x or "").strip()}
    if not ids:
        return {"updated": 0, "deleted": 0}

    in_amount = _normalise_cheque_amount(in_payment)
    out_amount = _normalise_cheque_amount(out_payment)
    is_cheque = _cheque_subject_matches(subject, in_amount, out_amount)
    amount = in_amount if in_amount != 0 else out_amount

    deposits = load_cheque_deposits()
    updated = 0
    delete_ids = []
    now_text = local_now().strftime("%Y-%m-%d %H:%M:%S")

    for dep_id in ids:
        entry = deposits.get(dep_id)
        if not entry:
            continue
        if entry.get("auto_generated"):
            # Source-bound fields for AUTO rows are handled by the auto sync below.
            continue
        if not is_cheque or amount <= 0:
            delete_ids.append(dep_id)
            continue

        entry["date"] = _normalise_record_date(date_value)
        entry["amount"] = amount
        entry["linked_ref"] = str(new_ref or "").strip()
        entry["linked_month"] = month_name
        entry["excel_added"] = True
        entry["updated_at"] = now_text
        deposits[dep_id] = entry
        updated += 1

    if updated:
        save_cheque_deposits(deposits)
    deleted = _delete_cheque_deposit_entries(delete_ids)
    return {"updated": updated, "deleted": deleted}


def _cheque_transaction_matches(row, entry):
    """Return True when a canonical Accounts row is the transaction for a cheque deposit."""
    if not row or len(row) < 7:
        return False
    date_value = _normalise_record_date(row[2])
    subject = str(row[3] or "").strip()
    in_payment = _normalise_cheque_amount(row[4])
    out_payment = _normalise_cheque_amount(row[5])
    entry_date = _normalise_record_date(entry.get("date"))
    entry_amount = _normalise_cheque_amount(entry.get("amount"))
    return (
        bool(entry_date)
        and date_value == entry_date
        and _cheque_subject_matches(subject, in_payment, out_payment)
        and in_payment == entry_amount
        and out_payment == 0
    )


def _find_transaction_row_by_ref(ws, ref_no):
    ref_no = str(ref_no or "").strip().upper()
    if not ref_no:
        return None
    for row_no in range(3, ws.max_row + 1):
        if str(ws.cell(row_no, 2).value or "").strip().upper() == ref_no:
            return row_no
    return None


def _find_matching_cheque_transaction_row(
    ws, entry, excluded_refs=None, trust_linked_ref=False
):
    """Find an existing cheque transaction without accidentally linking a second deposit to it."""
    excluded_refs = {
        str(x or "").strip().upper()
        for x in (excluded_refs or set())
        if str(x or "").strip()
    }

    if entry.get("linked_uid"):
        for idx in range(3, ws.max_row + 1):
            tag = ws.cell(idx, 2).comment
            if tag and tag.text == entry["linked_uid"]:
                return idx
        return None
    linked_ref = str(entry.get("linked_ref") or "").strip().upper()
    if linked_ref:
        row_no = _find_transaction_row_by_ref(ws, linked_ref)
        if row_no:
            row = [ws.cell(row_no, col).value for col in range(1, 8)]
            if trust_linked_ref and _cheque_subject_matches(row[3], row[4], row[5]):
                return row_no
            if _cheque_transaction_matches(row, entry):
                return row_no

    matches = []
    for row_no in range(3, ws.max_row + 1):
        row = [ws.cell(row_no, col).value for col in range(1, 8)]
        ref_no = str(row[1] or "").strip().upper()
        if ref_no in excluded_refs:
            continue
        if _cheque_transaction_matches(row, entry):
            matches.append(row_no)

    # Deterministic: if several identical imported cheque rows exist, link the first
    # currently-unclaimed one rather than creating an unnecessary duplicate.
    return matches[0] if matches else None


def refresh_manual_cheque_links(month_name):
    """Refresh manual deposit -> Accounts links and keep source-bound values aligned.

    UTA references can be rebuilt whenever records are inserted, edited or deleted.
    We first re-identify a deposit by exact date+amount when needed, then use the
    current linked reference as a conservative fallback for an amount edit on the
    same cheque/date. Once a confident row is found, the cheque slip's date/amount
    are synchronized from Accounts so both sections show the same transaction.
    """
    if not month_name:
        return 0
    filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")
    if not os.path.exists(filename):
        return 0

    with RECORD_IO_LOCK:
        wb = load_workbook(filename, data_only=True)
        ws = wb["Records"] if "Records" in wb.sheetnames else wb.active
        deposits = load_cheque_deposits()
        changed = False
        claimed_refs = set()

        manual_items = [
            (dep_id, dep)
            for dep_id, dep in deposits.items()
            if dep.get("month") == month_name
            and dep.get("deposit_id")
            and not dep.get("auto_generated")
            and not dep.get("auto_hidden")
            and not dep.get("manual_hidden")
            and dep.get("excel_added")
        ]
        manual_items.sort(
            key=lambda item: (str(item[1].get("created_at", "")), str(item[0]))
        )

        for dep_id, entry in manual_items:
            current_ref = str(entry.get("linked_ref") or "").strip().upper()
            row_no = None
            linked_ref_candidate = None

            # First prefer a current reference only when it still matches exactly.
            if entry.get("linked_uid"):
                row_no = _find_matching_cheque_transaction_row(ws, entry)
                if not row_no:
                    entry["linked_ref"] = ""
                    entry["linked_uid"] = None
                    entry["excel_added"] = False
                    entry["linked_transaction_created"] = False
                    changed = True
                    continue
            if not row_no and current_ref and current_ref not in claimed_refs:
                candidate = _find_transaction_row_by_ref(ws, current_ref)
                if candidate:
                    linked_ref_candidate = candidate
                    row = [ws.cell(candidate, col).value for col in range(1, 8)]
                    if _cheque_transaction_matches(row, entry):
                        row_no = candidate

            # If UTA numbers moved, exact date+amount is the safest re-identification.
            if row_no is None:
                row_no = _find_matching_cheque_transaction_row(
                    ws, entry, excluded_refs=claimed_refs
                )

            # If the amount itself was edited in Accounts, exact amount matching cannot
            # succeed. In that case trust the already-linked reference only when it is
            # still a cheque row on the same date. This fixes amount edits without
            # mis-linking a reference that moved to an unrelated record.
            if row_no is None and linked_ref_candidate is not None:
                row = [ws.cell(linked_ref_candidate, col).value for col in range(1, 8)]
                row_date = _normalise_record_date(row[2])
                entry_date = _normalise_record_date(entry.get("date"))
                if (
                    row_date
                    and row_date == entry_date
                    and _cheque_subject_matches(row[3], row[4], row[5])
                    and str(row[1] or "").strip().upper() not in claimed_refs
                ):
                    row_no = linked_ref_candidate

            if not row_no:
                if not current_ref:
                    entry["excel_added"] = False
                    changed = True
                continue

            row = [ws.cell(row_no, col).value for col in range(1, 8)]
            new_ref = str(row[1] or "").strip()
            row_date = _normalise_record_date(row[2])
            in_payment = _normalise_cheque_amount(row[4])
            out_payment = _normalise_cheque_amount(row[5])
            amount = in_payment if in_payment != 0 else out_payment
            claimed_refs.add(new_ref.upper())
            entry_changed = False
            tag = ws.cell(row_no, 2).comment
            if tag and entry.get("linked_uid") != tag.text:
                entry["linked_uid"] = tag.text
                entry_changed = True

            if new_ref and new_ref != entry.get("linked_ref"):
                entry["linked_ref"] = new_ref
                entry_changed = True
            if entry.get("linked_month") != month_name:
                entry["linked_month"] = month_name
                entry_changed = True
            if row_date and _normalise_record_date(entry.get("date")) != row_date:
                entry["date"] = row_date
                entry_changed = True
            if amount > 0 and _normalise_cheque_amount(entry.get("amount")) != amount:
                entry["amount"] = amount
                entry_changed = True

            if entry_changed:
                entry["updated_at"] = local_now().strftime("%Y-%m-%d %H:%M:%S")
                changed = True
            deposits[dep_id] = entry

        wb.close()
        if changed:
            save_cheque_deposits(deposits)
        return sum(1 for _id, dep in manual_items if dep.get("linked_ref"))


def upsert_manual_cheque_transaction(entry):
    """Create/update exactly one normal Accounts transaction for a manual cheque deposit.

    The visible Accounts row remains the normal 7-column format. A temporary unique
    subject marker is used only in memory while re-sorting so the newly linked row can
    be found reliably even when UTA references are re-numbered.
    """
    if not entry or entry.get("auto_generated"):
        return {
            "linked_ref": str(entry.get("source_ref") or entry.get("linked_ref") or ""),
            "created": False,
            "total_records": None,
        }

    month_name = str(entry.get("month") or "").strip()
    if not month_name:
        raise ValueError("Cheque deposit month is missing.")
    filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")
    if not os.path.exists(filename):
        raise ValueError("Month Excel file was not found.")

    date_value = _normalise_record_date(entry.get("date"))
    amount = _normalise_cheque_amount(entry.get("amount"))
    if not date_value:
        raise ValueError("Cheque deposit date is required.")
    if amount <= 0:
        raise ValueError("Cheque deposit amount must be greater than zero.")

    deposit_id = str(entry.get("deposit_id") or "").strip()
    if not deposit_id:
        raise ValueError("Cheque deposit ID is missing.")

    with RECORD_IO_LOCK:
        wb = load_workbook(filename)
        ws = wb["Records"] if "Records" in wb.sheetnames else wb.active
        remove_cheque_section(ws)
        before_count = recalculate_and_sort_sheet(ws)

        deposits = load_cheque_deposits()
        excluded_refs = set()
        for other_id, other in deposits.items():
            if other_id == deposit_id:
                continue
            if (
                other.get("month") == month_name
                and not other.get("auto_generated")
                and not other.get("auto_hidden")
                and other.get("excel_added")
                and other.get("linked_ref")
            ):
                excluded_refs.add(str(other.get("linked_ref")).strip().upper())

        row_no = _find_matching_cheque_transaction_row(
            ws, entry, excluded_refs=excluded_refs, trust_linked_ref=True
        )
        created = row_no is None
        marker = f"__UTA_CHEQUE_LINK__{hashlib.sha1(deposit_id.encode('utf-8')).hexdigest()[:16]}"

        if row_no is None:
            _append_transaction_row(
                ws, [0, "PENDING", date_value, marker, amount, 0, 0]
            )
        else:
            ws.cell(row_no, 3).value = date_value
            ws.cell(row_no, 4).value = marker
            ws.cell(row_no, 5).value = amount
            ws.cell(row_no, 6).value = 0

        after_marker_count = recalculate_and_sort_sheet(ws)
        marker_row = None
        for scan_row in range(3, ws.max_row + 1):
            if str(ws.cell(scan_row, 4).value or "") == marker:
                marker_row = scan_row
                break
        if marker_row is None:
            wb.close()
            raise RuntimeError(
                "Could not link the cheque deposit to its Accounts transaction."
            )

        linked_ref = str(ws.cell(marker_row, 2).value or "").strip()
        ws.cell(marker_row, 4).value = "Cheque"
        final_count = recalculate_and_sort_sheet(ws)

        expected_count = before_count + (1 if created else 0)
        if final_count != expected_count or final_count != after_marker_count:
            wb.close()
            raise RuntimeError(
                "Cheque transaction integrity check failed. Nothing was saved."
            )

        # The second rebuild keeps the row in the same date/order position.
        final_row = _find_transaction_row_by_ref(ws, linked_ref)
        if final_row is None:
            # Defensive fallback: locate the exact cheque record and read its rebuilt ref.
            temp_entry = dict(entry)
            temp_entry["date"] = date_value
            temp_entry["amount"] = amount
            final_row = _find_matching_cheque_transaction_row(ws, temp_entry)
        if final_row is None:
            wb.close()
            raise RuntimeError("Cheque transaction reference could not be verified.")
        linked_ref = str(ws.cell(final_row, 2).value or "").strip()
        entry["linked_uid"] = ws.cell(final_row, 2).comment.text

        _atomic_save_workbook(wb, filename)
        wb.close()

    return {
        "linked_ref": linked_ref,
        "created": created,
        "total_records": final_count,
        "next_reference": f"UTA-{final_count + 1:02d}",
    }


def delete_linked_manual_cheque_transaction(entry):
    """Delete the Accounts row only when that row was originally created by this deposit."""
    if (
        not entry
        or entry.get("auto_generated")
        or not entry.get("linked_transaction_created")
    ):
        return False
    month_name = str(entry.get("month") or "").strip()
    filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")
    if not month_name or not os.path.exists(filename):
        return False

    with RECORD_IO_LOCK:
        wb = load_workbook(filename)
        ws = wb["Records"] if "Records" in wb.sheetnames else wb.active
        remove_cheque_section(ws)
        before_count = recalculate_and_sort_sheet(ws)
        row_no = _find_matching_cheque_transaction_row(ws, entry, trust_linked_ref=True)
        if row_no is None:
            wb.close()
            return False
        ws.delete_rows(row_no)
        after_count = recalculate_and_sort_sheet(ws)
        if after_count != before_count - 1:
            wb.close()
            raise RuntimeError(
                "Linked cheque transaction delete integrity check failed."
            )
        _atomic_save_workbook(wb, filename)
        wb.close()
    return True


def _last_meaningful_record_row(ws):
    """Return the last row containing visible Records data, ignoring styled blank rows."""
    for row_no in range(ws.max_row, 0, -1):
        if any(ws.cell(row_no, col).value not in (None, "") for col in range(1, 8)):
            return row_no
    return 1


def reset_auto_cheque_state_for_month(month_name):
    """Clear only auto-generated cheque state for one month.

    This is used when a full-month Excel workbook is imported in Replace mode.
    It removes old auto-generated cheque rows and hidden deletion tombstones so
    the freshly imported canonical records can regenerate their cheque slips.
    Manually created cheque deposits are preserved.
    """
    if not month_name:
        return 0

    deposits = load_cheque_deposits()
    removed = 0
    for dep_id in list(deposits.keys()):
        entry = deposits.get(dep_id) or {}
        if entry.get("month") == month_name and entry.get("auto_generated"):
            del deposits[dep_id]
            removed += 1

    if removed:
        save_cheque_deposits(deposits)
    return removed


# Auto cheque slips are a second view of the same Accounts transaction.
# Source-bound fields (date/reference/amount) must always come from the Accounts
# row so editing a transaction immediately updates the linked cheque slip.
# Only cheque-specific metadata is preserved when auto slips are regenerated.
AUTO_CHEQUE_METADATA_FIELDS = (
    "time",
    "location",
    "account_number",
    "account_name",
    "nic_number",
    "contact_number",
    "cheque_no",
    "bank",
    "branch",
    "notes",
    "raw_text",
    "image_filename",
)


def _auto_cheque_identity_key(month_name, date_value, subject, occurrence=1):
    """Stable identity for one cheque row while its amount changes.

    Amount is deliberately excluded: an Accounts amount edit must update the same
    cheque slip rather than creating a new/stale linked slip.
    """
    payload = "|".join(
        [
            str(month_name or "").strip(),
            _normalise_record_date(date_value),
            " ".join(str(subject or "").strip().lower().split()),
            str(int(occurrence or 1)),
        ]
    )
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()


def sync_auto_cheque_deposits_from_records(month_name):
    """Rebuild auto cheque deposits while preserving user edits/deletions.

    Auto cheque deposits are derived from Accounts records, but users can still edit
    or delete the generated cheque slip.  A deleted auto slip is represented by a
    hidden tombstone keyed to the source transaction, preventing it from being
    re-created on every page load.  User edits are overlaid onto the regenerated
    source-linked entry, so they also survive UTA reference re-numbering.
    """
    if not month_name:
        return 0

    filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")
    if not os.path.exists(filename):
        return 0

    with RECORD_IO_LOCK:
        wb = load_workbook(filename, data_only=True)
        ws = wb["Records"] if "Records" in wb.sheetnames else wb.active
        _opening, items = _collect_normal_transactions(ws)
        for item in items:
            tag = ws.cell(item["source_order"], 2).comment
            item["uid"] = tag.text if tag else None
        wb.close()

        deposits = load_cheque_deposits()

        old_auto_by_uid = {}
        old_auto_by_source = {}
        old_auto_by_identity = {}
        hidden_by_source = {}
        hidden_by_identity = {}

        # Capture current auto state before rebuilding it.  Older generated rows may
        # not yet have source_key/source_occurrence, so derive a compatible key.
        for dep_id, entry in list(deposits.items()):
            if entry.get("month") != month_name or not entry.get("auto_generated"):
                continue

            if entry.get("source_uid"):
                old_auto_by_uid[entry["source_uid"]] = entry
            source_key = entry.get("source_key")
            if not source_key:
                source_key = _auto_cheque_source_key(
                    month_name,
                    entry.get("source_date") or entry.get("date"),
                    entry.get("source_subject"),
                    entry.get("source_in_payment", 0),
                    entry.get("source_out_payment", 0),
                    entry.get("source_occurrence", 1),
                )
                entry["source_key"] = source_key

            identity_key = _auto_cheque_identity_key(
                month_name,
                entry.get("source_date") or entry.get("date"),
                entry.get("source_subject") or "",
                entry.get("source_occurrence", 1),
            )

            if entry.get("auto_hidden"):
                hidden_by_source[source_key] = entry
                hidden_by_identity[identity_key] = entry
            else:
                old_auto_by_source[source_key] = entry
                old_auto_by_identity[identity_key] = entry

        # Remove generated rows for this month, then put hidden tombstones back.
        for dep_id in list(deposits.keys()):
            entry = deposits.get(dep_id) or {}
            if entry.get("month") == month_name and entry.get("auto_generated"):
                del deposits[dep_id]

        for source_key, hidden in hidden_by_source.items():
            hidden_copy = dict(hidden)
            hidden_copy["auto_generated"] = True
            hidden_copy["auto_hidden"] = True
            hidden_copy["source_key"] = source_key
            deposits[_auto_cheque_hidden_key(source_key)] = hidden_copy

        now_text = local_now().strftime("%Y-%m-%d %H:%M:%S")
        generated = 0
        occurrence_counts = {}

        for item in items:
            row = item.get("row") or []
            if len(row) < 7:
                continue

            ref_no = str(row[1] or "").strip()
            date_value = _normalise_record_date(row[2])
            subject = str(row[3] or "").strip()
            in_payment = parse_amount(row[4], 0)
            out_payment = parse_amount(row[5], 0)

            if (
                not ref_no
                or not date_value
                or not _cheque_subject_matches(subject, in_payment, out_payment)
            ):
                continue

            subject_norm = " ".join(subject.lower().split())
            base = (date_value, subject_norm, float(in_payment), float(out_payment))
            occurrence_counts[base] = occurrence_counts.get(base, 0) + 1
            occurrence = occurrence_counts[base]
            source_key = _auto_cheque_source_key(
                month_name, date_value, subject, in_payment, out_payment, occurrence
            )

            identity_key = _auto_cheque_identity_key(
                month_name, date_value, subject, occurrence
            )

            # Respect an explicit user deletion even when only the source amount
            # changes. This avoids a deleted slip silently reappearing after an edit.
            uid = item.get("uid")
            legacy_hidden = hidden_by_source.get(source_key) or hidden_by_identity.get(
                identity_key
            )
            if old_auto_by_uid.get(uid, {}).get("auto_hidden") or (
                legacy_hidden and not legacy_hidden.get("source_uid")
            ):
                continue

            # A manual deposit explicitly linked to this UTA reference takes priority.
            manually_linked = False
            for manual in deposits.values():
                if (
                    manual.get("month") != month_name
                    or manual.get("auto_generated")
                    or manual.get("auto_hidden")
                ):
                    continue
                manual_ref = (
                    str(manual.get("linked_ref") or manual.get("source_ref") or "")
                    .strip()
                    .upper()
                )
                if manual_ref and manual_ref == ref_no.upper():
                    manually_linked = True
                    break
                if manual.get("manual_hidden"):
                    hidden_date = _normalise_record_date(manual.get("date"))
                    hidden_amount = _normalise_cheque_amount(manual.get("amount"))
                    if (
                        hidden_date == date_value
                        and hidden_amount == _normalise_cheque_amount(in_payment)
                    ):
                        manually_linked = True
                        break
            if manually_linked:
                continue

            amount = in_payment if in_payment != 0 else out_payment
            direction = "In Payment" if in_payment != 0 else "Out Payment"
            dep_id = _auto_cheque_deposit_id(month_name, ref_no)
            # Exact source match is preferred.  The amount-insensitive identity
            # fallback keeps cheque-only metadata attached when the Accounts amount
            # is edited, while the amount/date/reference themselves come from source.
            old_entry = (
                old_auto_by_source.get(source_key)
                or old_auto_by_identity.get(identity_key)
                or {}
            )

            if uid in old_auto_by_uid:
                old_entry = old_auto_by_uid[uid]
            elif old_entry.get("source_uid"):
                old_entry = {}
            entry = {
                "source_uid": uid,
                "deposit_id": dep_id,
                "month": month_name,
                "date": date_value,
                "time": "",
                "transaction_id": ref_no,
                "location": "",
                "account_number": "",
                "account_name": "",
                "nic_number": "",
                "contact_number": "",
                "reference_number": ref_no,
                "cheque_no": "",
                "bank": "",
                "branch": "",
                "amount": amount,
                "notes": f"Auto from {ref_no} · {subject} · {direction}",
                "raw_text": "",
                "image_filename": "",
                "excel_added": True,
                "auto_generated": True,
                "auto_hidden": False,
                "user_modified": False,
                "source_key": source_key,
                "source_occurrence": occurrence,
                "source_ref": ref_no,
                "source_date": date_value,
                "source_subject": subject,
                "source_in_payment": in_payment,
                "source_out_payment": out_payment,
                "created_by": old_entry.get("created_by") or "System",
                "created_at": old_entry.get("created_at") or now_text,
                "updated_at": now_text,
            }

            # Preserve only cheque-specific metadata. Source-bound fields such as
            # amount/date/reference are intentionally NOT overlaid: Accounts is the
            # canonical transaction source and both UI sections must stay identical.
            if old_entry.get("user_modified"):
                for field in AUTO_CHEQUE_METADATA_FIELDS:
                    if field in old_entry:
                        entry[field] = old_entry.get(field)
                entry["user_modified"] = True

            deposits[dep_id] = entry
            generated += 1

        save_cheque_deposits(deposits)
        return generated


def sync_cheque_deposits_to_excel(month_name, include_all=False):
    """Write cheque deposits immediately below normal transactions in Records.

    Exactly two blank rows are kept between the last transaction and the cheque
    section. Styled/previously-used empty rows are removed so exported workbooks do
    not force users to scroll far down to find deposit history.
    """
    if not month_name:
        return False

    # First keep any manual deposit links current after UTA re-numbering, then build
    # auto deposits for cheque-labelled Accounts rows that are not manually linked.
    refresh_manual_cheque_links(month_name)
    sync_auto_cheque_deposits_from_records(month_name)

    filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")
    if not os.path.exists(filename):
        return False

    with RECORD_IO_LOCK:
        wb = load_workbook(filename)
        if "Cheque Deposits" in wb.sheetnames:
            del wb["Cheque Deposits"]

        ws = wb["Records"] if "Records" in wb.sheetnames else wb.active
        remove_cheque_section(ws)

        # Remove stale formatted blank rows left by earlier cheque sections/exports.
        last_record_row = _last_meaningful_record_row(ws)
        for merged in list(ws.merged_cells.ranges):
            if merged.min_row > last_record_row:
                ws.unmerge_cells(str(merged))
        if ws.max_row > last_record_row:
            ws.delete_rows(last_record_row + 1, ws.max_row - last_record_row)

        deposits = get_month_cheque_deposits(month_name)
        if not include_all:
            deposits = [d for d in deposits if d.get("excel_added")]

        if deposits:
            # Two clean blank lines, then deposit history.
            marker_row = last_record_row + 3
            ws.cell(marker_row, 1).value = CHEQUE_SECTION_MARKER
            ws.merge_cells(
                start_row=marker_row, start_column=1, end_row=marker_row, end_column=6
            )
            title_cell = ws.cell(marker_row, 1)
            title_cell.fill = PatternFill(
                start_color="1A1A2E", end_color="1A1A2E", fill_type="solid"
            )
            title_cell.font = Font(bold=True, color="FFFFFF", size=12)
            title_cell.alignment = Alignment(horizontal="left", vertical="center")
            ws.row_dimensions[marker_row].height = 22

            headers = ["No", "Date", "Time", "Deposit ID", "Amount", "Notes"]
            header_row = marker_row + 1
            header_fill = PatternFill(
                start_color="D7193F", end_color="D7193F", fill_type="solid"
            )
            for col, header in enumerate(headers, start=1):
                cell = ws.cell(header_row, col)
                cell.value = header
                cell.fill = header_fill
                cell.font = Font(bold=True, color="FFFFFF")
                cell.alignment = Alignment(horizontal="center", vertical="center")
            ws.row_dimensions[header_row].height = 20

            for idx, dep in enumerate(deposits, start=1):
                row_no = header_row + idx
                values = [
                    idx,
                    dep.get("date", ""),
                    dep.get("time", ""),
                    dep.get("deposit_id", ""),
                    parse_amount(dep.get("amount", 0)),
                    dep.get("notes", ""),
                ]
                for col, value in enumerate(values, start=1):
                    ws.cell(row_no, col).value = value
                ws.cell(row_no, 1).alignment = Alignment(
                    horizontal="center", vertical="center"
                )
                ws.cell(row_no, 2).alignment = Alignment(
                    horizontal="center", vertical="center"
                )
                ws.cell(row_no, 3).alignment = Alignment(
                    horizontal="center", vertical="center"
                )
                ws.cell(row_no, 4).alignment = Alignment(
                    horizontal="left", vertical="center"
                )
                ws.cell(row_no, 5).alignment = Alignment(
                    horizontal="right", vertical="center"
                )
                ws.cell(row_no, 5).number_format = "#,##0.00"
                ws.cell(row_no, 6).alignment = Alignment(
                    horizontal="left", vertical="top", wrap_text=True
                )
                ws.row_dimensions[row_no].height = 20

            widths = {"A": 7, "B": 14, "C": 12, "D": 26, "E": 16, "F": 42}
            for col, width in widths.items():
                current = ws.column_dimensions[col].width or 0
                ws.column_dimensions[col].width = max(current, width)

        _atomic_save_workbook(wb, filename)
        wb.close()
    return True


def load_candidate_invoices():
    return storage.docs("invoice")


def save_candidate_invoices(rows):
    storage.store_docs(g.db, "invoice", rows)


def load_candidate_salary_slips():
    return storage.docs("salary")


def save_candidate_salary_slips(rows):
    storage.store_docs(g.db, "salary", rows)


def next_candidate_salary_slip_number():
    year = datetime.now(timezone(timedelta(hours=5, minutes=30))).year
    prefix = f"SAL-{year}-"
    max_no = 0
    for slip in load_candidate_salary_slips():
        number = str(slip.get("slipNo", ""))
        if number.startswith(prefix):
            try:
                max_no = max(max_no, int(number.rsplit("-", 1)[1]))
            except Exception:
                pass
    last = g.db.execute("SELECT v FROM meta WHERE k=?", (prefix,)).fetchone()
    return f"{prefix}{max(max_no,int(last[0]) if last else 0)+1:03d}"


# Display information for authorised UTA users.
# Portraits are served only to the authenticated user.

USER_PROFILES = {
    "thanzeel": {
        "name": "Thanzeel",
        "role": "Administrator",
        "photo": "thanzeel.png",
    },
    "kaiff": {
        "name": "Kaiff",
        "role": "Administrator",
        "photo": "kaiff.png",
    },
    "firnas": {
        "name": "Firnas",
        "role": "Candidate Staff",
        "photo": "firnas.png",
    },
}


def get_accounts_user():
    return guard.current("accounts")


def get_candidate_user():
    return guard.current("candidate")


def get_request_system():
    """Identify which system is serving the current request."""
    path = request.path or ""
    if path.startswith("/candidate/") or path.startswith("/api/candidate/"):
        return "candidate"
    return "accounts"


@app.context_processor
def inject_current_user_profile():
    """Make the correct signed-in user's profile available to every template."""
    current_system = get_request_system()

    if current_system == "candidate":
        username = get_candidate_user() or ""
    else:
        username = get_accounts_user() or ""

    profile = USER_PROFILES.get(
        username,
        {
            "name": username.title() if username else "User",
            "role": (
                "Candidate Staff" if current_system == "candidate" else "Administrator"
            ),
            "photo": "logo.png",
        },
    )

    profile = dict(profile)
    if current_system == "accounts" and username:
        profile["role"] = guard.role(username).title()
    if current_system == "candidate" and username in USER_PROFILES:
        profile = dict(USER_PROFILES[username])
        profile["role"] = "Candidate Staff"

    return {
        "current_user_profile": profile,
        "can_candidates": (
            "candidate" in storage.ROLES.get(guard.role(username), set())
            if username
            else False
        ),
        "is_admin": guard.role(username) == "admin" if username else False,
        "current_system": current_system,
    }


def login_required(f):
    """Protect Accounts System routes."""

    @wraps(f)
    def wrapper(*args, **kwargs):
        if not get_accounts_user():
            if request.path.startswith("/get_") or request.method != "GET":
                return (
                    jsonify(
                        {
                            "success": False,
                            "message": "Unauthorized. Please login to Accounts again.",
                        }
                    ),
                    401,
                )
            return redirect(url_for("login_page"))
        return f(*args, **kwargs)

    return wrapper


def candidate_login_required(f):
    """Protect Candidate Management System routes."""

    @wraps(f)
    def wrapper(*args, **kwargs):
        if not get_candidate_user():
            if request.path.startswith("/api/"):
                return (
                    jsonify(
                        {
                            "success": False,
                            "message": "Unauthorized. Please login to Candidates again.",
                        }
                    ),
                    401,
                )
            return redirect(url_for("login_page"))
        return f(*args, **kwargs)

    return wrapper


def create_backup(reason, month_name=None):
    # The transaction guard takes a complete snapshot before dispatch.
    return storage.BACKUPS


def load_backup_months():

    if os.path.exists(BACKUP_MONTHS_FILE):

        with open(BACKUP_MONTHS_FILE, "r") as f:

            return json.load(f)

    return {}


def save_backup_months(data):

    with open(BACKUP_MONTHS_FILE, "w") as f:

        json.dump(data, f, indent=2)


def move_month_to_backup(month_name):
    """Move a deleted month into the Backup page instead of permanently deleting it."""

    months_data = load_months_data()

    if month_name not in months_data:

        return False

    os.makedirs(DELETED_MONTHS_DIR, exist_ok=True)

    month_data = months_data[month_name].copy()

    source_file = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")

    backup_file = os.path.join(DELETED_MONTHS_DIR, f"{month_name}.xlsx")

    if not os.path.isfile(source_file) or os.path.exists(backup_file):
        return False
    if os.path.exists(source_file):

        shutil.move(source_file, backup_file)

    month_data["deleted_date"] = local_now().strftime("%Y-%m-%d %H:%M:%S")

    month_data["backup_filename"] = os.path.relpath(
        backup_file, os.path.dirname(MONTHS_FILE)
    )

    month_data["status"] = "backup"

    backup_months = load_backup_months()

    backup_months[month_name] = month_data

    save_backup_months(backup_months)

    del months_data[month_name]

    save_months_data(months_data)

    return True


def load_months_data():
    """Load months data from JSON file"""

    if os.path.exists(MONTHS_FILE):

        with open(MONTHS_FILE, "r") as f:

            return json.load(f)

    return {}


def save_months_data(data):
    """Save months data to JSON file"""

    with open(MONTHS_FILE, "w") as f:

        json.dump(data, f, indent=2)


parse_amount = guard.money


def _normalise_record_date(value):
    """Return record dates as YYYY-MM-DD where possible."""
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        try:
            return value.strftime("%Y-%m-%d")
        except Exception:
            pass
    raw = str(value).strip()
    if not raw:
        return ""
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(raw, fmt).strftime("%Y-%m-%d")
        except Exception:
            continue
    try:
        return datetime.fromisoformat(raw).strftime("%Y-%m-%d")
    except Exception:
        return raw


def _record_date_sort_key(value):
    normalised = _normalise_record_date(value)
    try:
        return datetime.strptime(normalised, "%Y-%m-%d")
    except Exception:
        return datetime(9999, 12, 31)


def _normalise_import_header(value):
    """Normalise an uploaded Excel column heading for reliable matching."""
    text = str(value or "").strip().lower()
    for ch in ("_", "-", ".", ":", "/", "\\", "(", ")"):
        text = text.replace(ch, " ")
    return " ".join(text.split())


EXCEL_IMPORT_HEADER_ALIASES = {
    "ref_no": {
        "ref no",
        "reference no",
        "reference number",
        "ref number",
        "reference",
    },
    "date": {
        "date",
        "transaction date",
        "entry date",
        "payment date",
        "record date",
    },
    "subject": {
        "subject",
        "description",
        "details",
        "detail",
        "particulars",
        "particular",
        "narration",
        "purpose",
        "remarks",
        "remark",
    },
    "in_payment": {
        "in payment",
        "in",
        "credit",
        "income",
        "received",
        "receipt",
        "cash in",
        "deposit",
        "amount in",
    },
    "out_payment": {
        "out payment",
        "out",
        "debit",
        "expense",
        "paid",
        "payment",
        "cash out",
        "withdrawal",
        "amount out",
    },
    "balance": {
        "balance",
        "running balance",
        "current balance",
        "closing balance",
    },
}


def _match_import_header(value):
    normalised = _normalise_import_header(value)
    if not normalised:
        return None
    for canonical, aliases in EXCEL_IMPORT_HEADER_ALIASES.items():
        normalised_aliases = {_normalise_import_header(alias) for alias in aliases}
        if normalised in normalised_aliases:
            return canonical
    return None


def _parse_excel_import_amount(value):
    if value in ("", None):
        return 0.0
    raw = re.sub(r"^(?:rs\.?|lkr)\s*", "", str(value).strip(), flags=re.I)
    if raw.startswith("(") and raw.endswith(")"):
        raw = "-" + raw[1:-1]
    return parse_amount(raw)


def _find_excel_import_header(ws):
    """Find the best header row in the first 20 rows and return its field mapping."""
    best = None
    max_scan = min(ws.max_row or 0, 20)
    for row_no in range(1, max_scan + 1):
        values = [cell.value for cell in ws[row_no]]
        mapping = {}
        for col_idx, value in enumerate(values, start=1):
            canonical = _match_import_header(value)
            if canonical and canonical not in mapping:
                mapping[canonical] = col_idx
        score = len(mapping)
        # Date + subject are essential for Enter Records. Other fields are optional.
        if "date" in mapping and "subject" in mapping:
            candidate = (score, -row_no, row_no, mapping)
            if best is None or candidate > best:
                best = candidate
    if best is None:
        return None, {}
    return best[2], best[3]


def _excel_cell_value(ws, row_no, mapping, field):
    col = mapping.get(field)
    return ws.cell(row_no, col).value if col else None


def _record_sheet_is_legacy(ws):
    """Detect the old 9-column Accounts layout from header names, not max_column.

    Some historical workbooks retain formatting in columns H/I even after migration.
    Using ws.max_column alone can therefore misclassify a correct 7-column workbook
    and shift payment/balance values. Header-name detection is deterministic.
    """
    headers = [
        _normalise_import_header(ws.cell(1, col).value)
        for col in range(1, min(ws.max_column, 12) + 1)
    ]
    new_schema = len(headers) >= 7 and headers[:7] == [
        "no",
        "ref no",
        "date",
        "subject",
        "in payment",
        "out payment",
        "balance",
    ]
    if new_schema:
        return False
    return (
        "pass no" in headers
        or "pass number" in headers
        or "passport no" in headers
        or "sub agent" in headers
        or (len(headers) >= 9 and headers[8] == "balance")
    )


def _canonical_account_row(values, legacy=False):
    """Convert historical/new/mixed rows to the canonical 7-column layout.

    Canonical columns: No, Ref No, Date, Subject, In Payment, Out Payment, Balance.
    A few live workbooks went through both schemas. For a legacy-header sheet, a row
    with a populated column I is treated as old 9-column data; otherwise a populated
    7-column row is treated as already migrated. This prevents silent amount shifts.
    """
    row = list(values)
    if len(row) < 9:
        row.extend([None] * (9 - len(row)))

    if legacy:
        old_balance_present = row[8] not in (None, "")
        looks_new_row = (not old_balance_present) and any(
            row[idx] not in (None, "") for idx in (4, 5, 6)
        )
        if not looks_new_row:
            return [row[0], row[1], row[2], row[3], row[5], row[6], row[8]]

    return [row[0], row[1], row[2], row[3], row[4], row[5], row[6]]


def _month_key_from_date(value):
    """Return internal month key (e.g. May_2026) for a valid record date."""
    normalised = _normalise_record_date(value)
    try:
        return datetime.strptime(normalised, "%Y-%m-%d").strftime("%B_%Y")
    except Exception:
        return ""


def _month_display_from_key(month_key):
    try:
        return datetime.strptime(month_key, "%B_%Y").strftime("%B %Y")
    except Exception:
        return str(month_key or "").replace("_", " ")


def _collect_normal_transactions(ws):
    """Read all Accounts transactions using the new 7-column schema.

    Existing 9-column workbooks are read safely and automatically migrated the next
    time the sheet is repaired/saved. Pass No and Sub Agent are dropped permanently.
    """
    opening_row = None
    transactions = []
    legacy = _record_sheet_is_legacy(ws)

    for source_order, values in enumerate(
        ws.iter_rows(min_row=2, values_only=True), start=2
    ):
        raw = list(values)
        if raw and str(raw[0] or "").strip().upper() == CHEQUE_SECTION_MARKER:
            break

        row = _canonical_account_row(raw, legacy=legacy)
        ref_text = str(row[1] or "").strip()
        if ref_text.upper() == "OPENING":
            opening_row = row
            continue

        has_transaction_data = bool(
            ref_text
            or str(row[2] or "").strip()
            or str(row[3] or "").strip()
            or parse_amount(row[4], 0)
            or parse_amount(row[5], 0)
        )

        if ref_text.upper().startswith("UTA-") or (
            str(row[2] or "").strip() and str(row[3] or "").strip()
        ):
            transactions.append({"source_order": source_order, "row": row})
        elif has_transaction_data and (
            str(row[2] or "").strip() or str(row[3] or "").strip()
        ):
            transactions.append({"source_order": source_order, "row": row})

    return opening_row, transactions


def _atomic_save_workbook(wb, filename):
    """Save an Excel workbook via a temporary file, then replace the live file atomically."""
    directory = os.path.dirname(filename) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".uta-save-", suffix=".xlsx", dir=directory)
    os.close(fd)
    try:
        _format_records(wb["Records"] if "Records" in wb.sheetnames else wb.active)
        wb.save(temp_path)
        os.replace(temp_path, filename)
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except Exception:
                pass


def repair_month_records_file(month_name, sync_cheques=True):
    """Repair ordering, numbering, references and balances for one month in-place."""
    filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")
    if not os.path.exists(filename):
        return 0

    with RECORD_IO_LOCK:
        wb = load_workbook(filename)
        ws = wb.active
        remove_cheque_section(ws)
        count = recalculate_and_sort_sheet(ws)
        _atomic_save_workbook(wb, filename)
        wb.close()
        if sync_cheques:
            month_info = load_months_data().get(month_name, {})
            sync_cheque_deposits_to_excel(
                month_name, include_all=(month_info.get("status") == "closed")
            )
        return count


def format_amount(value):
    """Format amounts with comma grouping across the app."""

    try:

        number = float(value or 0)

    except (TypeError, ValueError):

        number = 0.0

    if number.is_integer():

        return f"{int(number):,}"

    return f"{number:,.2f}"


app.jinja_env.filters["amount"] = format_amount


def apply_excel_amount_format(filename):
    """Format normal record amounts and cheque-deposit amounts before download."""

    if not os.path.exists(filename):

        return

    wb = load_workbook(filename)

    ws = wb.active

    marker_row = find_cheque_section_row(ws)

    normal_end = (marker_row - 1) if marker_row else ws.max_row

    for row_no in range(2, normal_end + 1):

        for col in [5, 6, 7]:

            cell = ws.cell(row_no, col)

            cell.number_format = "#,##0"

            if isinstance(cell.value, float) and cell.value.is_integer():

                cell.value = int(cell.value)

    if marker_row:

        for row_no in range(marker_row + 2, ws.max_row + 1):

            ws.cell(row_no, 5).number_format = "#,##0.00"

    _format_records(ws)
    wb.save(filename)

    wb.close()


def get_current_month():
    """Get current month-year string"""

    return local_now().strftime("%B_%Y")


def get_current_month_display():
    """Get current month display name"""

    return local_now().strftime("%B %Y")


def create_monthly_sheet(month_name, opening_balance, opening_date=None):
    """Create a new Excel sheet for a month"""

    filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")

    wb = Workbook()

    ws = wb.active

    ws.title = "Records"

    # Add headers

    headers = [
        "No",
        "Ref No",
        "Date",
        "Subject",
        "In Payment",
        "Out Payment",
        "Balance",
    ]

    ws.append(headers)

    # Style headers

    header_fill = PatternFill(
        start_color="1a1a2e", end_color="1a1a2e", fill_type="solid"
    )

    header_font = Font(bold=True, color="FFFFFF")

    for col in range(1, len(headers) + 1):

        cell = ws.cell(1, col)

        cell.fill = header_fill

        cell.font = header_font

        cell.alignment = Alignment(horizontal="center")

    # Add opening balance row

    if not opening_date:

        opening_date = local_now().strftime("%Y-%m-%d")

    ws.append([1, "OPENING", opening_date, "OPENING BALANCE", 0, 0, opening_balance])

    # Style opening balance row

    opening_fill = PatternFill(
        start_color="E8F5E9", end_color="E8F5E9", fill_type="solid"
    )

    opening_font = Font(bold=True, color="2E7D32")

    for col in range(1, 8):

        cell = ws.cell(2, col)

        cell.fill = opening_fill

        cell.font = opening_font

    for col in [5, 6, 7]:

        ws.cell(2, col).number_format = "#,##0.00"

    # Adjust column widths

    ws.column_dimensions["A"].width = 8

    ws.column_dimensions["B"].width = 12

    ws.column_dimensions["C"].width = 12

    ws.column_dimensions["D"].width = 30

    ws.column_dimensions["E"].width = 15

    ws.column_dimensions["F"].width = 15

    ws.column_dimensions["G"].width = 15

    _format_records(ws)
    wb.save(filename)

    return filename


def close_monthly_sheet(month_name):
    """Close a monthly sheet (mark as completed)"""

    months_data = load_months_data()

    if month_name in months_data:

        months_data[month_name]["status"] = "closed"

        months_data[month_name]["closed_date"] = local_now().strftime(
            "%Y-%m-%d %H:%M:%S"
        )

        save_months_data(months_data)


def delete_month_sheet(month_name):
    """Delete a monthly sheet completely"""

    try:

        months_data = load_months_data()

        # Delete Excel file

        filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")

        if os.path.exists(filename):

            os.remove(filename)

        # Remove from months data

        if month_name in months_data:

            del months_data[month_name]

            save_months_data(months_data)

        return True

    except Exception as e:

        print(f"Error deleting month: {e}")

        return False


def is_month_active(month_name):
    """Check if a month sheet is active"""

    months_data = load_months_data()

    if month_name in months_data:

        return months_data[month_name].get("status") == "active"

    return False


def get_active_month():
    """Get the currently active month"""

    months_data = load_months_data()

    for month, data in months_data.items():

        if data.get("status") == "active":

            return month

    return None


def get_next_reference_number(month_name):
    """Return the next sequential UTA reference from the actual transaction count."""
    filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")
    if not os.path.exists(filename):
        return 1
    with RECORD_IO_LOCK:
        wb = load_workbook(filename, data_only=False)
        ws = wb.active
        _, transactions = _collect_normal_transactions(ws)
        wb.close()
    return len(transactions) + 1


def get_next_row_number(month_name):
    """Return the next display row number after the opening-balance row."""
    filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")
    if not os.path.exists(filename):
        return 2
    with RECORD_IO_LOCK:
        wb = load_workbook(filename, data_only=False)
        ws = wb.active
        _, transactions = _collect_normal_transactions(ws)
        wb.close()
    return len(transactions) + 2


def get_current_balance(month_name):
    """Calculate the balance from opening balance + all normal transactions."""
    filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")
    if not os.path.exists(filename):
        return 0
    with RECORD_IO_LOCK:
        wb = load_workbook(filename, data_only=False)
        ws = wb.active
        opening_row, transactions = _collect_normal_transactions(ws)
        wb.close()
    if opening_row is None:
        return 0
    balance = parse_amount(opening_row[6], 0)
    for item in transactions:
        row = item["row"]
        balance = round(balance + parse_amount(row[4], 0) - parse_amount(row[5], 0), 2)
    return balance


@app.route("/")
def index():
    accounts_user = get_accounts_user()
    candidate_user = get_candidate_user()
    last_system = session.get("last_system")

    if last_system == "candidate" and candidate_user:
        return redirect(url_for("candidate_dashboard"))

    if last_system == "accounts" and accounts_user:
        return redirect(url_for("dashboard"))

    if accounts_user:
        return redirect(url_for("dashboard"))

    if candidate_user:
        return redirect(url_for("candidate_dashboard"))

    return redirect(url_for("login_page"))


@app.route("/login", methods=["GET"])
def login_page():
    # Always show the selector page so a user can sign in to the other system
    # without logging out of the system that is already open in another tab.
    return render_template("login.html")


@app.route("/login", methods=["POST"])
def login():
    return guard.login()


@app.route("/logout", methods=["POST"])
def logout():
    """
    Log out only the system that sent the request.

    Existing templates can continue using /logout. Candidate pages are
    detected from the Referer. You can also use /logout?system=accounts
    or /logout?system=candidate explicitly.
    """
    requested_system = str(request.args.get("system", "")).strip().lower()

    if requested_system not in {"accounts", "candidate"}:
        referrer = request.referrer or ""
        if "/candidate/" in referrer:
            requested_system = "candidate"
        elif referrer:
            requested_system = "accounts"

    if requested_system == "candidate":
        session.pop("candidate_user", None)
        session.pop("candidate_login_time", None)

        if session.get("last_system") == "candidate":
            session["last_system"] = "accounts" if get_accounts_user() else None

    elif requested_system == "accounts":
        session.pop("accounts_user", None)
        session.pop("accounts_login_time", None)
        session.pop("active_month", None)

        if session.get("last_system") == "accounts":
            session["last_system"] = "candidate" if get_candidate_user() else None

    else:
        # Direct /logout with no useful Referer clears both systems.
        session.pop("accounts_user", None)
        session.pop("accounts_login_time", None)
        session.pop("candidate_user", None)
        session.pop("candidate_login_time", None)
        session.pop("active_month", None)
        session.pop("last_system", None)

    # Remove legacy shared-login keys if an old cookie still has them.
    session.pop("user", None)
    session.pop("system", None)
    session.pop("login_time", None)

    if session.get("last_system") is None:
        session.pop("last_system", None)

    return jsonify(success=True)


@app.route("/candidate/open")
@login_required
def open_candidate_from_accounts():
    """Open Candidates using an already-authorized Accounts login."""
    username = get_accounts_user()
    if guard.candidate_key({"name": username, "epoch": session["accounts_epoch"]}):
        return redirect(url_for("login_page", system="candidate"))
    if "candidate" not in storage.ROLES.get(guard.role(username), set()) or (
        get_candidate_user() and get_candidate_user() != username
    ):
        return (
            jsonify(
                {
                    "success": False,
                    "message": "Candidate access is not allowed for this account.",
                }
            ),
            403,
        )

    session.permanent = False
    session["candidate_user"] = username
    session["candidate_epoch"] = session["accounts_epoch"]
    session["candidate_login_time"] = local_now().strftime("%Y-%m-%d %H:%M:%S")
    session["last_system"] = "candidate"
    destination = {"invoice": "candidate_invoice", "salary-slip": "candidate_salary_slip"}
    return redirect(url_for(destination.get(request.args.get("page"), "candidate_dashboard")))


@app.route("/candidate/dashboard")
@candidate_login_required
def candidate_dashboard():
    invoices = load_candidate_invoices()
    invoices.sort(
        key=lambda x: str(x.get("updatedAt") or x.get("createdAt", "")), reverse=True
    )

    salary_slips = load_candidate_salary_slips()
    salary_slips.sort(
        key=lambda x: str(x.get("updatedAt") or x.get("createdAt", "")), reverse=True
    )

    today_key = local_now().strftime("%Y-%m-%d")
    total_invoice_value = 0.0
    total_salary_value = 0.0
    today_invoices = 0
    today_salary_slips = 0

    for invoice in invoices:
        try:
            total_invoice_value += float(invoice.get("grandTotal", 0) or 0)
        except (TypeError, ValueError):
            pass
        if str(invoice.get("date", "")).strip() == today_key:
            today_invoices += 1

    for slip in salary_slips:
        try:
            total_salary_value += float(slip.get("totalAmount", 0) or 0)
        except (TypeError, ValueError):
            pass
        if str(slip.get("date", "")).strip() == today_key:
            today_salary_slips += 1

    return render_template(
        "candidate/dashboard.html",
        current_user=get_candidate_user(),
        current_date=local_now().strftime("%A, %d %B %Y"),
        total_invoices=len(invoices),
        today_invoices=today_invoices,
        total_invoice_value=total_invoice_value,
        recent_invoices=invoices[:5],
        total_salary_slips=len(salary_slips),
        today_salary_slips=today_salary_slips,
        total_salary_value=total_salary_value,
        recent_salary_slips=salary_slips[:5],
    )


@app.route("/candidate/invoice")
@candidate_login_required
def candidate_invoice():
    return render_template(
        "candidate/invoice.html",
        current_user=get_candidate_user(),
        current_date=local_now().strftime("%A, %d %B %Y"),
    )


@app.route("/candidate/salary-slip")
@candidate_login_required
def candidate_salary_slip():
    return render_template(
        "candidate/salary_slip.html",
        current_user=get_candidate_user(),
        current_date=local_now().strftime("%A, %d %B %Y"),
    )


# ---------------- Candidate Invoice API ----------------


@app.route("/api/candidate/invoices", methods=["GET"])
@candidate_login_required
def candidate_invoices_api():
    invoices = load_candidate_invoices()
    invoices.sort(
        key=lambda x: str(x.get("updatedAt") or x.get("createdAt", "")), reverse=True
    )
    return jsonify({"success": True, "invoices": invoices})


def _clean_invoice_payload(data, doc_id=None):
    try:
        choice = signatures.selection("invoice", data, doc_id)
    except ValueError as exc:
        return None, str(exc)
    clean, error = paperwork.clean("invoice", dict(data, **choice))
    if clean:
        clean.update(choice)
    return clean, error


@app.route("/api/candidate/invoices", methods=["POST"])
@candidate_login_required
def candidate_invoice_create_api():
    data = request.get_json(silent=True) or {}
    clean, error = _clean_invoice_payload(data)
    if error:
        return jsonify({"success": False, "message": error}), 400

    invoices = load_candidate_invoices()
    invoice_no = str(data.get("invoiceNo", "")).strip()
    if any(
        str(inv.get("invoiceNo", "")).strip().lower() == invoice_no.lower()
        for inv in invoices
    ):
        return guard.fail("Invoice number already exists. Choose another number.", 409)

    invoice = {
        "id": uuid.uuid4().int % (2**52),
        "invoiceNo": invoice_no,
        **clean,
        "createdAt": local_now().isoformat(timespec="seconds"),
        "createdBy": get_candidate_user(),
    }
    invoices.append(invoice)
    save_candidate_invoices(invoices)
    return jsonify(
        {"success": True, "message": "Invoice saved successfully.", "invoice": invoice}
    )


@app.route("/api/candidate/invoices/<int:invoice_id>", methods=["GET"])
@candidate_login_required
def candidate_invoice_get_api(invoice_id):
    invoice = next(
        (
            inv
            for inv in load_candidate_invoices()
            if int(inv.get("id", 0) or 0) == invoice_id
        ),
        None,
    )
    if not invoice:
        return jsonify({"success": False, "message": "Invoice not found."}), 404
    return jsonify({"success": True, "invoice": invoice})


@app.route("/api/candidate/invoices/<int:invoice_id>", methods=["PUT"])
@candidate_login_required
def candidate_invoice_update_api(invoice_id):
    data = request.get_json(silent=True) or {}
    clean, error = _clean_invoice_payload(data, invoice_id)
    if error:
        return jsonify({"success": False, "message": error}), 400

    invoices = load_candidate_invoices()
    index = next(
        (
            i
            for i, inv in enumerate(invoices)
            if int(inv.get("id", 0) or 0) == invoice_id
        ),
        None,
    )
    if index is None:
        return jsonify({"success": False, "message": "Invoice not found."}), 404

    existing = invoices[index]
    invoice_no = str(data.get("invoiceNo", "")).strip()
    if any(
        i != index
        and str(inv.get("invoiceNo", "")).strip().lower() == invoice_no.lower()
        for i, inv in enumerate(invoices)
    ):
        return (
            jsonify({"success": False, "message": "Invoice number already exists."}),
            400,
        )

    updated = {
        **existing,
        "invoiceNo": invoice_no,
        **clean,
        "updatedAt": local_now().isoformat(timespec="seconds"),
        "updatedBy": get_candidate_user(),
    }
    invoices[index] = updated
    save_candidate_invoices(invoices)
    return jsonify(
        {
            "success": True,
            "message": "Invoice updated successfully.",
            "invoice": updated,
        }
    )


@app.route("/api/candidate/invoices/<int:invoice_id>", methods=["DELETE"])
@candidate_login_required
def candidate_invoice_delete_api(invoice_id):
    invoices = load_candidate_invoices()
    new_invoices = [inv for inv in invoices if int(inv.get("id", 0) or 0) != invoice_id]
    if len(new_invoices) == len(invoices):
        return jsonify({"success": False, "message": "Invoice not found."}), 404
    save_candidate_invoices(new_invoices)
    return jsonify({"success": True, "message": "Invoice deleted successfully."})


# ---------------- Candidate Salary Slip API ----------------


@app.route("/api/candidate/salary-slips", methods=["GET"])
@candidate_login_required
def candidate_salary_slips_api():
    slips = load_candidate_salary_slips()
    slips.sort(
        key=lambda x: str(x.get("updatedAt") or x.get("createdAt", "")), reverse=True
    )
    return jsonify({"success": True, "salarySlips": slips})


def _clean_salary_slip_payload(data, doc_id=None):
    try:
        choice = signatures.selection("salary", data, doc_id)
    except ValueError as exc:
        return None, str(exc)
    clean, error = paperwork.clean("salary", dict(data, **choice))
    if clean:
        clean.update(choice)
    return clean, error


@app.route("/api/candidate/salary-slips", methods=["POST"])
@candidate_login_required
def candidate_salary_slip_create_api():
    data = request.get_json(silent=True) or {}
    clean, error = _clean_salary_slip_payload(data)
    if error:
        return jsonify({"success": False, "message": error}), 400

    slips = load_candidate_salary_slips()
    slip = {
        "id": uuid.uuid4().int % (2**52),
        "slipNo": next_candidate_salary_slip_number(),
        **clean,
        "createdAt": local_now().isoformat(timespec="seconds"),
        "createdBy": get_candidate_user(),
    }
    g.db.execute(
        "INSERT OR REPLACE INTO meta VALUES(?,?)",
        (slip["slipNo"][:9], int(slip["slipNo"][9:])),
    )
    slips.append(slip)
    save_candidate_salary_slips(slips)
    return jsonify(
        {
            "success": True,
            "message": "Salary slip saved successfully.",
            "salarySlip": slip,
        }
    )


@app.route("/api/candidate/salary-slips/<int:slip_id>", methods=["GET"])
@candidate_login_required
def candidate_salary_slip_get_api(slip_id):
    slip = next(
        (
            row
            for row in load_candidate_salary_slips()
            if int(row.get("id", 0) or 0) == slip_id
        ),
        None,
    )
    if not slip:
        return jsonify({"success": False, "message": "Salary slip not found."}), 404
    return jsonify({"success": True, "salarySlip": slip})


@app.route("/api/candidate/salary-slips/<int:slip_id>", methods=["PUT"])
@candidate_login_required
def candidate_salary_slip_update_api(slip_id):
    data = request.get_json(silent=True) or {}
    clean, error = _clean_salary_slip_payload(data, slip_id)
    if error:
        return jsonify({"success": False, "message": error}), 400

    slips = load_candidate_salary_slips()
    index = next(
        (i for i, row in enumerate(slips) if int(row.get("id", 0) or 0) == slip_id),
        None,
    )
    if index is None:
        return jsonify({"success": False, "message": "Salary slip not found."}), 404

    existing = slips[index]
    updated = {
        **existing,
        **clean,
        "updatedAt": local_now().isoformat(timespec="seconds"),
        "updatedBy": get_candidate_user(),
    }
    slips[index] = updated
    save_candidate_salary_slips(slips)
    return jsonify(
        {
            "success": True,
            "message": "Salary slip updated successfully.",
            "salarySlip": updated,
        }
    )


@app.route("/api/candidate/salary-slips/<int:slip_id>", methods=["DELETE"])
@candidate_login_required
def candidate_salary_slip_delete_api(slip_id):
    slips = load_candidate_salary_slips()
    new_slips = [row for row in slips if int(row.get("id", 0) or 0) != slip_id]
    if len(new_slips) == len(slips):
        return jsonify({"success": False, "message": "Salary slip not found."}), 404
    save_candidate_salary_slips(new_slips)
    return jsonify({"success": True, "message": "Salary slip deleted successfully."})


def group_months_by_year(months_data):
    """Group existing month entries for display only; do not move stored files."""
    yearly_months = {}
    for month_name, month_data in months_data.items():
        year = month_name.rsplit("_", 1)[-1]
        if not (len(year) == 4 and year.isdigit()):
            year = str(month_data.get("created_date", ""))[:4]
        yearly_months.setdefault(year, {})[month_name] = month_data
    return dict(sorted(yearly_months.items(), reverse=True))


@app.route("/dashboard")
@login_required
def dashboard():
    """Dashboard showing all months"""

    months_data = load_months_data()

    active_month = get_active_month()

    current_month_display = get_current_month_display()

    stats = get_stats().get_json()
    return render_template(
        "dashboard.html",
        refund_pending=stats["refund_pending"],
        initial_stats=stats,
        months_data=months_data,
        yearly_months=group_months_by_year(months_data),
        active_month=active_month,
        current_month_display=current_month_display,
        current_user=get_accounts_user(),
    )


@app.route("/create_month", methods=["POST"])
@login_required
def create_month():
    """Create a new month sheet"""

    try:

        data = request.json

        opening_balance = parse_amount(data.get("opening_balance", 0))

        creation_date_str = data.get("creation_date", "").strip()

        # Validate and parse the creation date

        if creation_date_str:

            try:

                creation_date = datetime.strptime(creation_date_str, "%Y-%m-%d")

            except ValueError:

                return jsonify(
                    {
                        "success": False,
                        "message": "Invalid date format. Please use YYYY-MM-DD.",
                    }
                )

        else:

            creation_date = local_now()

        # Derive month key and display name from the chosen date

        current_month = creation_date.strftime("%B_%Y")

        month_display = creation_date.strftime("%B %Y")

        # Check if month already exists

        months_data = load_months_data()

        if current_month in load_backup_months():
            return guard.fail("Restore the archived month first.")
        if get_active_month():
            return guard.fail("End the active month first.")
        if current_month in months_data:

            return jsonify(
                {"success": False, "message": f"Month {month_display} already exists!"}
            )

        # Create Excel file using the chosen date as the opening balance date

        opening_date_str = creation_date.strftime("%Y-%m-%d")

        filename = create_monthly_sheet(
            current_month, opening_balance, opening_date=opening_date_str
        )

        # Save month data — store the chosen date (not server now()) as created_date

        months_data[current_month] = {
            "display_name": month_display,
            "created_date": creation_date.strftime("%Y-%m-%d") + " 00:00:00",
            "opening_balance": opening_balance,
            "status": "active",
            "filename": "excel_sheets/" + current_month + ".xlsx",
        }

        save_months_data(months_data)

        session["active_month"] = current_month

        return jsonify(
            {
                "success": True,
                "message": f"Month {month_display} created successfully!",
                "month_name": current_month,
            }
        )

    except Exception as e:

        return guard.fail("Unable to complete operation.", 500)


@app.route("/delete_month", methods=["POST"])
@login_required
def delete_month():
    """Delete a month sheet completely"""

    try:

        data = request.json

        month_name = data.get("month_name")

        if not month_name:

            return jsonify({"success": False, "message": "Month name not provided"})

        # Check if it's the active month

        active_month = get_active_month()

        if active_month == month_name:

            return jsonify(
                {
                    "success": False,
                    "message": "Cannot delete active month! Please end the month first.",
                }
            )

        # Move the month to the Backup page instead of deleting permanently

        create_backup("delete_month", month_name)

        if move_month_to_backup(month_name):

            return jsonify(
                {"success": True, "message": "Month moved to Backup successfully!"}
            )

        else:

            return jsonify(
                {"success": False, "message": "Error moving month to Backup"}
            )

    except Exception as e:

        return guard.fail("Unable to complete operation.", 500)


@app.route("/end_month", methods=["POST"])
@login_required
def end_month():
    """Close the current month"""

    try:

        active_month = get_active_month()

        if not active_month:

            return jsonify({"success": False, "message": "No active month found!"})

        deposits = load_cheque_deposits()

        changed = False

        for dep in deposits.values():

            if dep.get("month") == active_month and not dep.get("excel_added"):

                dep["excel_added"] = True

                changed = True

        if changed:

            save_cheque_deposits(deposits)

        sync_cheque_deposits_to_excel(active_month, include_all=True)

        close_monthly_sheet(active_month)

        session.pop("active_month", None)

        return jsonify({"success": True, "message": f"Month closed successfully!"})

    except Exception as e:

        return guard.fail("Unable to complete operation.", 500)


@app.route("/enter")
@login_required
def enter_records():
    """Enter records page"""

    active_month = get_active_month()

    if not active_month:

        return render_template("no_active_month.html")

    months_data = load_months_data()

    import calendar
    start = datetime.strptime(active_month, "%B_%Y")
    end = start.replace(day=calendar.monthrange(start.year, start.month)[1])
    return render_template(
        "enter_records.html",
        next_ref=f"UTA-{get_next_reference_number(active_month):02d}",
        first_day=start.date().isoformat(),
        last_day=end.date().isoformat(),
        active_month=active_month,
        month_display=months_data[active_month]["display_name"],
    )


@app.route("/preview_excel_records", methods=["POST"])
@login_required
def preview_excel_records():
    """Preview an uploaded workbook without modifying live data.

    The preview also detects the transaction month. Excel imports are deliberately
    separated from the currently active month so a May workbook cannot silently be
    written into October. UTA full-month exports default to REPLACE mode; generic
    spreadsheets default to APPEND mode.
    """
    try:
        active_month = get_active_month()
        if not active_month:
            return (
                jsonify(
                    {
                        "success": False,
                        "message": "No active month. Create or activate a month first.",
                    }
                ),
                400,
            )

        uploaded = request.files.get("excel_file")
        if uploaded is None or not uploaded.filename:
            return (
                jsonify({"success": False, "message": "Choose an Excel file first."}),
                400,
            )

        extension = os.path.splitext(uploaded.filename)[1].lower()
        if extension not in {".xlsx", ".xlsm"}:
            return (
                jsonify(
                    {
                        "success": False,
                        "message": "Please upload an .xlsx or .xlsm Excel file. For old .xls files, open them in Excel and Save As .xlsx first.",
                    }
                ),
                400,
            )

        raw = uploaded.read()
        if not raw:
            return (
                jsonify(
                    {"success": False, "message": "The uploaded Excel file is empty."}
                ),
                400,
            )

        try:
            guard.excel_ok(raw)
            wb = load_workbook(BytesIO(raw), data_only=True, read_only=False)
        except Exception as exc:
            return (
                jsonify(
                    {"success": False, "message": "Invalid or oversized Excel file."}
                ),
                400,
            )

        ws = wb.active
        if ws.max_row > 5000 or ws.max_column > 120:
            return guard.fail("Workbook exceeds preview limits.")
        sheet_name = ws.title
        header_row, mapping = _find_excel_import_header(ws)
        if not header_row:
            wb.close()
            return (
                jsonify(
                    {
                        "success": False,
                        "message": (
                            "Could not identify the Excel headings. The sheet must contain at least Date and Subject/Description columns. "
                            "Supported optional columns include In Payment and Out Payment."
                        ),
                    }
                ),
                400,
            )

        rows = []
        skipped_blank = 0
        skipped_special = 0
        max_import_rows = 1000
        opening_balance = None
        opening_date = None
        has_opening_row = False
        has_uta_refs = False

        for row_no in range(header_row + 1, ws.max_row + 1):
            first_values = [
                ws.cell(row_no, col).value
                for col in range(1, min(ws.max_column, 3) + 1)
            ]
            if any(
                str(v or "").strip().upper() == CHEQUE_SECTION_MARKER
                for v in first_values
            ):
                break

            ref_raw = _excel_cell_value(ws, row_no, mapping, "ref_no")
            date_raw = _excel_cell_value(ws, row_no, mapping, "date")
            subject_raw = _excel_cell_value(ws, row_no, mapping, "subject")
            in_raw = _excel_cell_value(ws, row_no, mapping, "in_payment")
            out_raw = _excel_cell_value(ws, row_no, mapping, "out_payment")
            balance_raw = _excel_cell_value(ws, row_no, mapping, "balance")

            raw_values = [ref_raw, date_raw, subject_raw, in_raw, out_raw, balance_raw]
            if all(v is None or str(v).strip() == "" for v in raw_values):
                skipped_blank += 1
                continue

            ref_text = str(ref_raw or "").strip()
            subject_text = str(subject_raw or "").strip()
            combined = " ".join(
                str(v or "").strip().upper()
                for v in first_values + [ref_raw, subject_raw]
            )

            if (
                ref_text.upper() == "OPENING"
                or "OPENING BALANCE" in combined
                or subject_text.upper() == "OPENING BALANCE"
            ):
                has_opening_row = True
                opening_date = _normalise_record_date(date_raw)
                if balance_raw not in (None, ""):
                    opening_balance = _parse_excel_import_amount(balance_raw)
                skipped_special += 1
                continue

            if subject_text.upper() in {"TOTAL", "TOTAL AMOUNT", "GRAND TOTAL"}:
                skipped_special += 1
                continue

            if ref_text.upper().startswith("UTA-"):
                has_uta_refs = True

            date_value = _normalise_record_date(date_raw)
            in_payment = _parse_excel_import_amount(in_raw)
            out_payment = _parse_excel_import_amount(out_raw)
            errors = []

            if not date_value or _record_date_sort_key(date_value).year == 9999:
                errors.append("Valid date required")
            if not subject_text:
                errors.append("Subject required")

            rows.append(
                {
                    "source_row": row_no,
                    "date": (
                        date_value
                        if _record_date_sort_key(date_value).year != 9999
                        else str(date_raw or "").strip()
                    ),
                    "subject": subject_text,
                    "in_payment": in_payment,
                    "out_payment": out_payment,
                    "valid": not errors,
                    "errors": errors,
                }
            )

            if len(rows) > max_import_rows:
                return guard.fail("Split the import into batches of at most 1000 rows.")

        wb.close()

        valid_rows = [row for row in rows if row["valid"]]
        invalid_rows = [row for row in rows if not row["valid"]]
        if invalid_rows:
            return guard.fail(
                "Correct invalid rows before importing. First invalid row: "
                + str(invalid_rows[0]["source_row"])
            )
        total_in = sum(float(row["in_payment"] or 0) for row in valid_rows)
        total_out = sum(float(row["out_payment"] or 0) for row in valid_rows)

        detected_months = sorted(
            {m for m in (_month_key_from_date(row["date"]) for row in valid_rows) if m}
        )
        detected_month = detected_months[0] if len(detected_months) == 1 else ""
        multiple_months = len(detected_months) > 1
        months_data = load_months_data()
        target_exists = bool(detected_month and detected_month in months_data)
        full_month_export = bool(has_opening_row or has_uta_refs or "ref_no" in mapping)
        recommended_mode = "replace" if full_month_export else "append"
        can_create_target = bool(
            detected_month
            and not target_exists
            and full_month_export
            and opening_balance is not None
        )
        can_load = (
            bool(valid_rows)
            and not multiple_months
            and (target_exists or can_create_target)
        )

        response = jsonify(
            {
                "success": True,
                "filename": secure_filename(uploaded.filename),
                "sheet_name": sheet_name,
                "header_row": header_row,
                "rows": rows,
                "total_rows": len(rows),
                "valid_count": len(valid_rows),
                "invalid_count": len(invalid_rows),
                "total_in": total_in,
                "total_out": total_out,
                "net": total_in - total_out,
                "skipped_blank": skipped_blank,
                "skipped_special": skipped_special,
                "limited": len(rows) >= max_import_rows,
                "active_month": active_month,
                "active_month_display": _month_display_from_key(active_month),
                "detected_month": detected_month,
                "detected_month_display": (
                    _month_display_from_key(detected_month) if detected_month else ""
                ),
                "detected_months": detected_months,
                "multiple_months": multiple_months,
                "target_exists": target_exists,
                "can_create_target": can_create_target,
                "can_load": can_load,
                "full_month_export": full_month_export,
                "recommended_mode": recommended_mode,
                "opening_balance": opening_balance,
                "opening_date": opening_date,
            }
        )
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        return response
    except Exception as e:
        print(f"Excel import preview error: {e}")
        return guard.fail("Invalid workbook. Check dates, amounts and column headings.")


@app.route("/view")
@login_required
def view_records():
    """View records page"""

    months_data = load_months_data()

    return render_template(
        "view_records.html",
        months_data=months_data,
        yearly_months=group_months_by_year(months_data),
    )


@app.route("/view_month/<month_name>")
@login_required
def view_month_records(month_name):
    """View specific month records"""

    months_data = load_months_data()

    if month_name not in months_data:

        return "Month not found", 404

    # Keep both directions synchronized before rendering. Manual deposits follow
    # their linked transaction's current reference/date/amount, while AUTO deposits
    # are rebuilt from cheque-labelled Accounts rows.
    refresh_manual_cheque_links(month_name)
    sync_auto_cheque_deposits_from_records(month_name)

    return render_template(
        "view_month.html",
        month_name=month_name,
        month_data=months_data[month_name],
        cheque_deposits=get_month_cheque_deposits(month_name),
    )


@app.route("/delete_record_from_month", methods=["POST"])
@login_required
def delete_record_from_month():
    """Delete one record, then rebuild every No/UTA reference/balance safely."""
    try:
        data = request.get_json(silent=True) or {}
        month_name = data.get("month_name")
        ref_no = str(data.get("ref_no") or data.get("record_no") or "").strip()
        if not month_name or not ref_no:
            return jsonify({"success": False, "message": "Missing required data"})

        filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")
        if not os.path.exists(filename):
            return jsonify({"success": False, "message": "Month file not found"})

        with RECORD_IO_LOCK:
            wb = load_workbook(filename)
            ws = wb.active
            remove_cheque_section(ws)
            before_count = recalculate_and_sort_sheet(ws)

            row_to_delete = None
            for row_no in range(3, ws.max_row + 1):
                if (
                    str(ws.cell(row_no, 2).value or "").strip().upper()
                    == ref_no.upper()
                ):
                    if (
                        not ws.cell(row_no, 2).comment
                        or data.get("record_id") != ws.cell(row_no, 2).comment.text
                    ):
                        return guard.fail(
                            "This record changed. Refresh before continuing.", 409
                        )
                    row_to_delete = row_no
                    break

            if row_to_delete is None:
                wb.close()
                return (
                    jsonify(
                        {
                            "success": False,
                            "message": "Record not found. Refresh the page and try again.",
                        }
                    ),
                    404,
                )

            # Capture linked cheque slips BEFORE references are rebuilt. When the
            # transaction is deleted, its cheque slip is the same business record and
            # must disappear with it instead of becoming an orphan.
            linked_deposit_ids = _linked_cheque_deposit_ids(
                month_name, ref_no, data["record_id"]
            )

            create_backup("delete_record", month_name)
            ws.delete_rows(row_to_delete)
            after_count = recalculate_and_sort_sheet(ws)
            if after_count != before_count - 1:
                wb.close()
                raise RuntimeError("Delete integrity check failed. Nothing was saved.")

            _atomic_save_workbook(wb, filename)
            wb.close()

            linked_deposits_deleted = _delete_cheque_deposit_entries(linked_deposit_ids)
            sync_cheque_deposits_to_excel(month_name)

        return jsonify(
            {
                "success": True,
                "message": "Record deleted. Dates, row numbers, references, balances and linked cheque slips were rebuilt successfully.",
                "total_records": after_count,
                "next_reference": f"UTA-{after_count + 1:02d}",
                "linked_cheque_deposits_deleted": linked_deposits_deleted,
            }
        )
    except Exception as e:
        print(f"Error deleting record: {e}")
        return jsonify({"success": False, "message": f"Error deleting: {str(e)}"}), 500


@app.route("/update_record_in_month", methods=["POST"])
@login_required
def update_record_in_month():
    """Edit one record, then re-sort and rebuild references/balances without changing record count."""
    try:
        data = request.get_json(silent=True) or {}
        month_name = data.get("month_name")
        ref_no = str(data.get("ref_no") or "").strip()
        date_value = _normalise_record_date(data.get("date"))
        subject = str(data.get("subject") or "").strip()

        if not month_name or not ref_no:
            return jsonify({"success": False, "message": "Missing required data"})
        if not date_value or not subject:
            return jsonify(
                {"success": False, "message": "Date and Subject are required"}
            )
        if _record_date_sort_key(date_value).year == 9999:
            return jsonify({"success": False, "message": "Invalid date"})

        filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")
        if not os.path.exists(filename):
            return jsonify({"success": False, "message": "Month file not found"})

        with RECORD_IO_LOCK:
            wb = load_workbook(filename)
            ws = wb.active
            remove_cheque_section(ws)
            before_count = recalculate_and_sort_sheet(ws)

            row_to_update = None
            for row_no in range(3, ws.max_row + 1):
                if (
                    str(ws.cell(row_no, 2).value or "").strip().upper()
                    == ref_no.upper()
                ):
                    if (
                        not ws.cell(row_no, 2).comment
                        or data.get("record_id") != ws.cell(row_no, 2).comment.text
                    ):
                        return guard.fail(
                            "This record changed. Refresh before continuing.", 409
                        )
                    row_to_update = row_no
                    break

            if row_to_update is None:
                wb.close()
                return (
                    jsonify(
                        {
                            "success": False,
                            "message": "Record not found. Refresh the page and try again.",
                        }
                    ),
                    404,
                )

            linked_deposit_ids = _linked_cheque_deposit_ids(
                month_name, ref_no, data["record_id"]
            )
            in_payment = parse_amount(data.get("in_payment", 0), 0)
            out_payment = parse_amount(data.get("out_payment", 0), 0)

            create_backup("update_record", month_name)

            # A temporary unique subject marker lets us follow THIS exact row through
            # date sorting and UTA re-numbering. This is essential when several cheque
            # rows have the same date/amount. The marker is never written to disk.
            marker = f"__UTA_RECORD_EDIT__{hashlib.sha1((month_name + '|' + ref_no + '|' + local_now().isoformat()).encode('utf-8')).hexdigest()[:18]}"
            ws.cell(row_to_update, 3).value = date_value
            ws.cell(row_to_update, 4).value = marker if linked_deposit_ids else subject
            ws.cell(row_to_update, 5).value = in_payment
            ws.cell(row_to_update, 6).value = out_payment

            after_count = recalculate_and_sort_sheet(ws)
            if after_count != before_count:
                wb.close()
                raise RuntimeError("Update integrity check failed. Nothing was saved.")

            new_ref = ref_no
            if linked_deposit_ids:
                marker_row = None
                for scan_row in range(3, ws.max_row + 1):
                    if str(ws.cell(scan_row, 4).value or "") == marker:
                        marker_row = scan_row
                        break
                if marker_row is None:
                    wb.close()
                    raise RuntimeError(
                        "Could not preserve the cheque transaction link during edit. Nothing was saved."
                    )

                new_ref = str(ws.cell(marker_row, 2).value or "").strip()
                ws.cell(marker_row, 4).value = subject
                final_count = recalculate_and_sort_sheet(ws)
                if final_count != before_count:
                    wb.close()
                    raise RuntimeError(
                        "Final update integrity check failed. Nothing was saved."
                    )
                after_count = final_count

            _atomic_save_workbook(wb, filename)
            wb.close()

            cheque_sync = _sync_manual_cheque_deposits_from_transaction(
                linked_deposit_ids,
                month_name,
                new_ref,
                date_value,
                subject,
                in_payment,
                out_payment,
            )
            sync_cheque_deposits_to_excel(month_name)

        return jsonify(
            {
                "success": True,
                "message": "Record updated. Dates, row numbers, references, balances and linked cheque slips were synchronized successfully.",
                "total_records": after_count,
                "next_reference": f"UTA-{after_count + 1:02d}",
                "linked_cheque_deposits_updated": cheque_sync.get("updated", 0),
                "linked_cheque_deposits_deleted": cheque_sync.get("deleted", 0),
            }
        )
    except Exception as e:
        print(f"Error updating record: {e}")
        return jsonify({"success": False, "message": f"Error updating: {str(e)}"}), 500


@app.route("/get_month_records/<month_name>")
@login_required
def get_month_records(month_name):
    """Return a repaired, canonical list of normal transactions for a month."""
    try:
        filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")
        if not os.path.exists(filename):
            return jsonify({"records": [], "next_reference": "UTA-01"})

        # Repair legacy gaps/misaligned row numbers before displaying or editing them.
        repair_month_records_file(month_name)

        with RECORD_IO_LOCK:
            wb = load_workbook(filename, data_only=False)
            ws = wb.active
            records = []
            for row in ws.iter_rows(min_row=2, values_only=True):
                if str(row[0] or "").strip().upper() == CHEQUE_SECTION_MARKER:
                    break
                ref_text = str(row[1] or "").strip()
                if ref_text.upper() == "OPENING":
                    continue
                if ref_text.upper().startswith("UTA-"):
                    records.append(
                        {
                            "no": (
                                int(row[0])
                                if isinstance(row[0], (int, float))
                                else len(records) + 2
                            ),
                            "ref_no": ref_text,
                            "record_id": ws.cell(len(records) + 3, 2).comment.text,
                            "date": _normalise_record_date(row[2]),
                            "subject": row[3] or "",
                            "in_payment": parse_amount(row[4], 0),
                            "out_payment": parse_amount(row[5], 0),
                            "balance": parse_amount(row[6], 0),
                        }
                    )
            wb.close()

        response = jsonify(
            {
                "records": records,
                "next_reference": f"UTA-{len(records) + 1:02d}",
            }
        )
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        return response
    except Exception as e:
        print(f"Error getting records: {e}")
        return jsonify({"records": [], "error": str(e)}), 500


def _write_sheet_row(ws, row_no, values):
    """Write values to an exact row without Worksheet.append side effects."""
    for col_no, value in enumerate(values, start=1):
        ws.cell(row_no, col_no).value = value
        if isinstance(value, str):
            ws.cell(row_no, col_no).data_type = "s"


def _append_transaction_row(ws, values):
    """Append a normal Accounts row directly after the last meaningful Records row.

    OpenPyXL's Worksheet.append can use a stale internal current-row value after row
    deletions/rebuilds, which previously caused records to be written far below the
    visible transaction table and later disappear/re-number incorrectly. This helper
    always writes to an explicit physical row.
    """
    row_no = _last_meaningful_record_row(ws) + 1
    _write_sheet_row(ws, row_no, values)
    try:
        ws._current_row = max(getattr(ws, "_current_row", 0), row_no)
    except Exception:
        pass
    return row_no


def recalculate_and_sort_sheet(ws):
    """Canonicalise Accounts records into the 7-column layout deterministically.

    Every rebuild writes physical rows 2..N explicitly. This avoids OpenPyXL's stale
    append pointer after row deletion, the root cause of missing records, UTA gaps and
    next-reference values jumping backwards after a successful save.
    """
    opening_row_data, transaction_items = _collect_normal_transactions(ws)
    for item in transaction_items:
        comment = ws.cell(item["source_order"], 2).comment
        item["uid"] = (
            comment.text
            if comment and re.fullmatch("[a-f0-9]{32}", comment.text)
            else uuid.uuid4().hex
        )
    if opening_row_data is None:
        raise ValueError(
            "Opening balance row is missing. Save cancelled to protect existing data."
        )

    transaction_items.sort(
        key=lambda item: (_record_date_sort_key(item["row"][2]), item["source_order"])
    )

    # Accounts transaction rows never need merged cells. Remove any stale cheque
    # merge that survived an older row deletion before rebuilding the sheet.
    for merged in list(ws.merged_cells.ranges):
        if merged.min_row >= 2:
            ws.unmerge_cells(str(merged))

    # Remove all data rows and stale cheque/export rows. Reset the append cursor too.
    if ws.max_row >= 2:
        ws.delete_rows(2, ws.max_row - 1)
    try:
        ws._current_row = 1
    except Exception:
        pass

    if ws.max_column > 7:
        ws.delete_cols(8, ws.max_column - 7)

    headers = [
        "No",
        "Ref No",
        "Date",
        "Subject",
        "In Payment",
        "Out Payment",
        "Balance",
    ]
    header_fill = PatternFill(
        start_color="1A1A2E", end_color="1A1A2E", fill_type="solid"
    )
    header_font = Font(bold=True, color="FFFFFF")
    for col, header in enumerate(headers, start=1):
        cell = ws.cell(1, col)
        cell.value = header
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    opening_balance = parse_amount(opening_row_data[6], 0)
    opening_date = _normalise_record_date(opening_row_data[2])
    _write_sheet_row(
        ws,
        2,
        [
            1,
            "OPENING",
            opening_date,
            opening_row_data[3] or "OPENING BALANCE",
            0,
            0,
            opening_balance,
        ],
    )

    opening_fill = PatternFill(
        start_color="E8F5E9", end_color="E8F5E9", fill_type="solid"
    )
    opening_font = Font(bold=True, color="2E7D32")
    for col in range(1, 8):
        ws.cell(2, col).fill = opening_fill
        ws.cell(2, col).font = opening_font
    for col in [5, 6, 7]:
        ws.cell(2, col).number_format = "#,##0.00"

    balance = opening_balance
    for index, item in enumerate(transaction_items, start=1):
        row = item["row"]
        in_payment = parse_amount(row[4], 0)
        out_payment = parse_amount(row[5], 0)
        balance = float(
            Decimal(str(balance)) + Decimal(str(in_payment)) - Decimal(str(out_payment))
        )
        physical_row = index + 2
        ws.cell(physical_row, 2).comment = Comment(item["uid"], "UTA")
        _write_sheet_row(
            ws,
            physical_row,
            [
                index + 1,
                f"UTA-{index:02d}",
                _normalise_record_date(row[2]),
                str(row[3] or "").strip(),
                in_payment,
                out_payment,
                balance,
            ],
        )
        for col in [5, 6, 7]:
            ws.cell(physical_row, col).number_format = "#,##0.00"

    final_row = len(transaction_items) + 2
    try:
        ws._current_row = final_row
    except Exception:
        pass

    ws.column_dimensions["A"].width = 8
    ws.column_dimensions["B"].width = 12
    ws.column_dimensions["C"].width = 12
    ws.column_dimensions["D"].width = 34
    ws.column_dimensions["E"].width = 16
    ws.column_dimensions["F"].width = 16
    ws.column_dimensions["G"].width = 16

    return len(transaction_items)


@app.route("/save_records", methods=["POST"])
@login_required
def save_records():
    return _save_account_rows(request.get_json(silent=True) or {})


def _save_account_rows(payload):
    """Save manual rows or an Excel import with strict count verification.

    Manual entry always appends to the active month. Excel import may target the month
    detected from its dates. A UTA full-month export can REPLACE the normal transaction
    section exactly, which is the safe recovery path for restoring historical sheets.
    """
    try:
        active_month = get_active_month()
        if not active_month:
            return jsonify(
                {
                    "success": False,
                    "message": "No active month! Please create a new month first.",
                }
            )

        records = payload.get("records", [])
        if not isinstance(records, list) or not records:
            return jsonify({"success": False, "message": "No records to save"})

        source = str(payload.get("source") or "manual").strip().lower()
        import_mode = str(payload.get("import_mode") or "append").strip().lower()
        if import_mode not in {"append", "replace"}:
            import_mode = "append"

        cleaned_records = []
        record_months = set()
        for index, record in enumerate(records, start=1):
            if not isinstance(record, dict):
                return jsonify(
                    {"success": False, "message": f"Row {index}: invalid record data"}
                )
            date_value = _normalise_record_date(record.get("date"))
            subject = str(record.get("subject") or "").strip()
            if not date_value or not subject:
                return jsonify(
                    {
                        "success": False,
                        "message": f"Row {index}: Date and Subject are required",
                    }
                )
            if _record_date_sort_key(date_value).year == 9999:
                return jsonify(
                    {"success": False, "message": f"Row {index}: invalid date"}
                )
            month_key = _month_key_from_date(date_value)
            if month_key:
                record_months.add(month_key)
            cleaned_records.append(
                {
                    "date": date_value,
                    "subject": subject,
                    "in_payment": parse_amount(record.get("in_payment", 0), 0),
                    "out_payment": parse_amount(record.get("out_payment", 0), 0),
                }
            )

        if source == "excel_import":
            if len(record_months) != 1:
                return (
                    jsonify(
                        {
                            "success": False,
                            "message": "Excel import must contain records from one month only.",
                        }
                    ),
                    400,
                )
            detected_month = next(iter(record_months))
            requested_target = str(payload.get("target_month") or "").strip()
            if requested_target and requested_target != detected_month:
                return (
                    jsonify(
                        {
                            "success": False,
                            "message": f"Import month mismatch: rows are {_month_display_from_key(detected_month)}, not {_month_display_from_key(requested_target)}.",
                        }
                    ),
                    400,
                )
            target_month = detected_month
        else:
            target_month = active_month
            import_mode = "append"

        if import_mode == "replace" and g.db.execute(
            "SELECT 1 FROM refund_account_links WHERE month=?", (target_month,)
        ).fetchone():
            return guard.fail("Replace blocked: this month contains linked refund income.", 409)
        months_data = load_months_data()
        target_created = False
        if target_month in load_backup_months():
            return guard.fail("Restore the archived month first.")
        if target_month not in months_data:
            if source != "excel_import" or import_mode != "replace":
                return (
                    jsonify(
                        {
                            "success": False,
                            "message": f"{_month_display_from_key(target_month)} does not exist in the system. Import a full UTA export in Replace mode or create that month first.",
                        }
                    ),
                    400,
                )

            opening_balance_raw = payload.get("import_opening_balance")
            opening_date = (
                _normalise_record_date(payload.get("import_opening_date"))
                or cleaned_records[0]["date"]
            )
            if opening_balance_raw is None:
                return (
                    jsonify(
                        {
                            "success": False,
                            "message": "Opening balance was not found in the uploaded full-month workbook.",
                        }
                    ),
                    400,
                )
            opening_balance = parse_amount(opening_balance_raw, 0)
            create_monthly_sheet(target_month, opening_balance, opening_date)
            months_data[target_month] = {
                "display_name": _month_display_from_key(target_month),
                "created_date": local_now().strftime("%Y-%m-%d %H:%M:%S"),
                "opening_balance": opening_balance,
                "status": "closed" if target_month != active_month else "active",
                "filename": "excel_sheets/" + target_month + ".xlsx",
            }
            save_months_data(months_data)
            target_created = True

        filename = os.path.join(EXCEL_DIR, f"{target_month}.xlsx")
        if not os.path.exists(filename):
            return jsonify(
                {"success": False, "message": "Target month file not found!"}
            )

        with RECORD_IO_LOCK:
            wb = load_workbook(filename)
            ws = wb.active
            remove_cheque_section(ws)

            # Normalise the target first. This repairs old 9-column/mixed-schema files.
            before_count = recalculate_and_sort_sheet(ws)

            if source == "excel_import" and import_mode == "replace":
                opening_row, _ = _collect_normal_transactions(ws)
                if opening_row is None:
                    wb.close()
                    raise RuntimeError(
                        "Opening balance row is missing. Replace cancelled."
                    )

                uploaded_opening = payload.get("import_opening_balance")
                opening_balance = (
                    parse_amount(uploaded_opening, opening_row[6])
                    if uploaded_opening is not None
                    else parse_amount(opening_row[6], 0)
                )
                opening_date = _normalise_record_date(
                    payload.get("import_opening_date")
                ) or _normalise_record_date(opening_row[2])

                # Remove all normal rows, then rebuild from the import only.
                if ws.max_row >= 2:
                    ws.delete_rows(2, ws.max_row - 1)
                _write_sheet_row(
                    ws,
                    2,
                    [
                        1,
                        "OPENING",
                        opening_date,
                        "OPENING BALANCE",
                        0,
                        0,
                        opening_balance,
                    ],
                )
                try:
                    ws._current_row = 2
                except Exception:
                    pass

                start_row = _last_meaningful_record_row(ws) + 1
                for line, record in enumerate(cleaned_records, start_row):
                    _write_sheet_row(
                        ws,
                        line,
                        [
                            0,
                            "PENDING",
                            record["date"],
                            record["subject"],
                            record["in_payment"],
                            record["out_payment"],
                            0,
                        ],
                    )

                after_count = recalculate_and_sort_sheet(ws)
                expected_count = len(cleaned_records)
            else:
                start_row = _last_meaningful_record_row(ws) + 1
                for line, record in enumerate(cleaned_records, start_row):
                    _write_sheet_row(
                        ws,
                        line,
                        [
                            0,
                            "PENDING",
                            record["date"],
                            record["subject"],
                            record["in_payment"],
                            record["out_payment"],
                            0,
                        ],
                    )
                after_count = recalculate_and_sort_sheet(ws)
                expected_count = before_count + len(cleaned_records)

            if after_count != expected_count:
                wb.close()
                raise RuntimeError(
                    f"Data integrity check failed: expected {expected_count} records, found {after_count}. Nothing was saved."
                )

            # Verify references are perfectly sequential before the atomic replace.
            _, verify_items = _collect_normal_transactions(ws)
            expected_refs = [f"UTA-{i:02d}" for i in range(1, len(verify_items) + 1)]
            actual_refs = [str(item["row"][1] or "").strip() for item in verify_items]
            if actual_refs != expected_refs:
                wb.close()
                raise RuntimeError(
                    "Reference integrity check failed. Nothing was saved."
                )

            _atomic_save_workbook(wb, filename)
            wb.close()

            if source == "excel_import" and import_mode == "replace":
                months_data[target_month]["opening_balance"] = opening_balance
                save_months_data(months_data)
            # A full-month Replace import is a fresh canonical restore. Clear only
            # previous AUTO cheque state (including hidden deletion tombstones) so
            # cheque rows from the newly uploaded workbook can regenerate normally.
            # Manual cheque deposits are intentionally preserved.
            if source == "excel_import" and import_mode == "replace":
                reset_auto_cheque_state_for_month(target_month)
                deposits = load_cheque_deposits()
                for entry in deposits.values():
                    if entry.get("month") == target_month and not entry.get(
                        "auto_generated"
                    ):
                        entry["linked_uid"] = None
                        entry["linked_ref"] = ""
                        entry["linked_transaction_created"] = False
                save_cheque_deposits(deposits)

            sync_cheque_deposits_to_excel(target_month)

        mode_word = (
            "replaced"
            if (source == "excel_import" and import_mode == "replace")
            else "saved"
        )
        response = jsonify(
            {
                "success": True,
                "message": f"Successfully {mode_word} {len(cleaned_records)} record(s) in {_month_display_from_key(target_month)}!",
                "saved_count": len(cleaned_records),
                "total_records": after_count,
                "next_reference": f"UTA-{after_count + 1:02d}",
                "target_month": target_month,
                "target_month_display": _month_display_from_key(target_month),
                "target_created": target_created,
                "import_mode": import_mode,
            }
        )
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        return response
    except Exception as e:
        print(f"Error saving records: {e}")
        return jsonify({"success": False, "message": f"Error saving: {str(e)}"}), 500


@app.route("/get_next_reference")
@login_required
def get_next_reference():
    """Repair the active month if needed and return the true next sequential reference."""
    active_month = get_active_month()
    if not active_month:
        return jsonify({"next_reference": "No Active Month"})
    try:
        total_records = get_next_reference_number(active_month) - 1
        response = jsonify({"next_reference": f"UTA-{total_records + 1:02d}"})
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        return response
    except Exception as e:
        print(f"Error getting next reference: {e}")
        return jsonify({"next_reference": "Error", "message": str(e)}), 500


@app.route("/get_stats")
@login_required
def get_stats():
    """Dashboard statistics for the active month using canonical transaction rows only."""
    months_data = load_months_data()
    total_months = len(months_data)
    active_month = get_active_month()
    total_records = 0
    total_in_payment = 0
    total_out_payment = 0
    total_references = 0
    net_balance = 0

    if active_month:
        filename = os.path.join(EXCEL_DIR, f"{active_month}.xlsx")
        if os.path.exists(filename):
            with RECORD_IO_LOCK:
                wb = load_workbook(filename, data_only=False)
                ws = wb.active
                opening_row, transactions = _collect_normal_transactions(ws)
                opening_balance = parse_amount(opening_row[6], 0) if opening_row else 0
                total_records = len(transactions)
                total_references = len(transactions)
                for item in transactions:
                    row = item["row"]
                    total_in_payment = round(
                        total_in_payment + parse_amount(row[4], 0), 2
                    )
                    total_out_payment = round(
                        total_out_payment + parse_amount(row[5], 0), 2
                    )
                wb.close()
                net_balance = round(
                    opening_balance + total_in_payment - total_out_payment, 2
                )

    response = jsonify(
        {
            "refund_pending": refund_pending_count(),
            "total_months": total_months,
            "total_records": total_records,
            "total_in_payment": total_in_payment,
            "total_out_payment": total_out_payment,
            "total_references": total_references,
            "net_balance": net_balance,
            "active_month": active_month,
            "active_month_display": (
                months_data.get(active_month, {}).get("display_name", "None")
                if active_month
                else "None"
            ),
        }
    )
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.route("/get_month_stats/<month_name>")
@login_required
def get_month_stats(month_name):
    """Statistics for one month; opening balance is read from Ref No = OPENING."""
    try:
        filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")
        if not os.path.exists(filename):
            return jsonify({"error": "Month not found"}), 404

        with RECORD_IO_LOCK:
            wb = load_workbook(filename, data_only=False)
            ws = wb.active
            opening_row, transactions = _collect_normal_transactions(ws)
            opening_balance = parse_amount(opening_row[6], 0) if opening_row else 0
            total_in_payment = 0
            total_out_payment = 0
            for item in transactions:
                row = item["row"]
                total_in_payment = round(total_in_payment + parse_amount(row[4], 0), 2)
                total_out_payment = round(
                    total_out_payment + parse_amount(row[5], 0), 2
                )
            wb.close()

        closing_balance = round(
            opening_balance + total_in_payment - total_out_payment, 2
        )
        response = jsonify(
            {
                "total_records": len(transactions),
                "total_in_payment": total_in_payment,
                "total_out_payment": total_out_payment,
                "total_references": len(transactions),
                "opening_balance": opening_balance,
                "closing_balance": closing_balance,
                "net_change": round(closing_balance - opening_balance, 2),
            }
        )
        response.headers["Cache-Control"] = (
            "no-store, no-cache, must-revalidate, max-age=0"
        )
        return response
    except Exception as e:
        print(f"Error getting month stats: {e}")
        return jsonify({"error": str(e)}), 500


@app.route("/cheque-deposits")
@login_required
def cheque_deposits_page():

    active_month = get_active_month()

    months_data = load_months_data()

    if active_month:
        sync_auto_cheque_deposits_from_records(active_month)

    deposits = get_month_cheque_deposits(active_month)

    return render_template(
        "cheque_deposits.html",
        active_month=active_month,
        month_display=(
            months_data.get(active_month, {}).get("display_name", "No Active Month")
            if active_month
            else "No Active Month"
        ),
        deposits=deposits,
        next_deposit_id=next_cheque_deposit_id(active_month) if active_month else "",
    )


@app.route("/save_cheque_deposit", methods=["POST"])
@login_required
def save_cheque_deposit():

    try:

        active_month = get_active_month()

        if not active_month:

            return (
                jsonify(
                    {
                        "success": False,
                        "message": "No active month. Create a month first.",
                    }
                ),
                400,
            )

        deposit_id = str(
            request.form.get("deposit_id", "")
        ).strip() or next_cheque_deposit_id(active_month)

        deposits = load_cheque_deposits()

        existing = deposits.get(deposit_id, {})

        image_filename = existing.get("image_filename", "")

        image = request.files.get("slip_image")

        image_skipped = False
        if image and image.filename:
            try:
                if not cheque_file_allowed(image.filename):
                    raise ValueError("Unsupported slip format")
                ext, encoded = guard.decode_slip(image)
                # Never truncate a previous attachment on a failed replacement.
                candidate = f"{secure_filename(deposit_id)}.{ext}"
                with tempfile.TemporaryDirectory(dir=CHEQUE_UPLOAD_DIR) as staging:
                    tmp = Path(staging) / candidate
                    tmp.write_bytes(encoded)
                    os.replace(tmp, Path(CHEQUE_UPLOAD_DIR) / candidate)
                image_filename = candidate
            except Exception as exc:
                # Limit the fallback to the optional attachment, never a ledger write.
                app.logger.warning("Slip attachment skipped (%s)", type(exc).__name__)
                if request.form.get("allow_details_only") != "1":
                    return guard.fail("Invalid cheque image or file format.")
                image_skipped = True

        entry = {
            "deposit_id": deposit_id,
            "month": active_month,
            "date": str(request.form.get("date", "")).strip(),
            "time": str(request.form.get("time", "")).strip(),
            "transaction_id": str(request.form.get("transaction_id", "")).strip(),
            "location": str(request.form.get("location", "")).strip(),
            "account_number": str(request.form.get("account_number", "")).strip(),
            "account_name": str(request.form.get("account_name", "")).strip(),
            "nic_number": str(request.form.get("nic_number", "")).strip(),
            "contact_number": str(request.form.get("contact_number", "")).strip(),
            "reference_number": str(request.form.get("reference_number", "")).strip(),
            "cheque_no": str(request.form.get("cheque_no", "")).strip(),
            "bank": str(request.form.get("bank", "")).strip(),
            "branch": str(request.form.get("branch", "")).strip(),
            "amount": parse_amount(request.form.get("amount", 0)),
            "notes": str(request.form.get("notes", "")).strip(),
            "raw_text": str(request.form.get("raw_text", "")).strip(),
            "image_filename": image_filename,
            "excel_added": bool(existing.get("excel_added", False)),
            "auto_generated": bool(existing.get("auto_generated", False)),
            "auto_hidden": False,
            # Saving an auto-generated deposit from the edit form means the user
            # intentionally customized it; preserve those fields on future syncs.
            "user_modified": bool(existing.get("auto_generated", False))
            or bool(existing.get("user_modified", False)),
            "source_uid": existing.get("source_uid"),
            "linked_uid": existing.get("linked_uid"),
            "source_key": existing.get("source_key", ""),
            "source_occurrence": existing.get("source_occurrence", 1),
            "source_ref": existing.get("source_ref", ""),
            "source_date": existing.get("source_date", ""),
            "source_subject": existing.get("source_subject", ""),
            "source_in_payment": existing.get("source_in_payment", 0),
            "source_out_payment": existing.get("source_out_payment", 0),
            # Link metadata for manual cheque deposits that are also normal Accounts
            # transactions. These fields live only in cheque_deposits.json; the
            # visible Records worksheet remains the requested 7-column layout.
            "linked_ref": existing.get("linked_ref", ""),
            "linked_month": existing.get("linked_month", active_month),
            "linked_transaction_created": bool(
                existing.get("linked_transaction_created", False)
            ),
            "created_by": existing.get("created_by") or get_accounts_user(),
            "created_at": existing.get("created_at")
            or local_now().strftime("%Y-%m-%d %H:%M:%S"),
            "updated_at": local_now().strftime("%Y-%m-%d %H:%M:%S"),
        }

        deposits[deposit_id] = entry
        save_cheque_deposits(deposits)

        # If this saved manual deposit was already added to Excel, keep its linked
        # normal Accounts transaction updated as the user edits the deposit. Auto
        # deposits already originate from Accounts records and must never duplicate.
        link_result = None
        if entry["excel_added"] and not entry.get("auto_generated"):
            link_result = upsert_manual_cheque_transaction(entry)
            entry["linked_ref"] = link_result.get(
                "linked_ref", entry.get("linked_ref", "")
            )
            entry["linked_month"] = active_month
            entry["linked_transaction_created"] = bool(
                entry.get("linked_transaction_created") or link_result.get("created")
            )
            deposits = load_cheque_deposits()
            deposits[deposit_id] = entry
            save_cheque_deposits(deposits)

        if entry["excel_added"]:
            sync_cheque_deposits_to_excel(active_month)

        message = "Cheque deposit saved successfully."
        if link_result and entry.get("linked_ref"):
            message = f"Cheque deposit saved and transaction {entry['linked_ref']} updated successfully."

        return jsonify(
            {
                "success": True,
                "message": message,
                "deposit_id": deposit_id,
                "deposit": entry,
                "image_skipped": image_skipped,
                "transaction_ref": entry.get("linked_ref", ""),
                "next_reference": (link_result or {}).get("next_reference", ""),
            }
        )

    except Exception:
        app.logger.exception("Cheque deposit could not be saved")
        return guard.fail("Unable to save deposit.", 500)


@app.route("/add_cheque_deposit_to_excel", methods=["POST"])
@login_required
def add_cheque_deposit_to_excel():
    """Add a saved cheque deposit to Accounts exactly once.

    Manual cheque deposits become a normal Accounts transaction (Subject=Cheque,
    In Payment=deposit amount) and also remain in the cheque-deposit history section.
    Auto-generated deposits already come from an Accounts transaction, so they are
    never inserted a second time.
    """
    try:
        data = request.get_json(silent=True) or {}
        deposit_id = str(data.get("deposit_id", "")).strip()
        deposits = load_cheque_deposits()

        if deposit_id not in deposits:
            return (
                jsonify(
                    {"success": False, "message": "Save the cheque deposit first."}
                ),
                404,
            )

        entry = deposits[deposit_id]
        month_name = str(entry.get("month") or "").strip()
        if not month_name:
            return (
                jsonify(
                    {"success": False, "message": "Cheque deposit month is missing."}
                ),
                400,
            )

        link_result = None
        if not entry.get("auto_generated"):
            link_result = upsert_manual_cheque_transaction(entry)
            entry["linked_ref"] = link_result.get(
                "linked_ref", entry.get("linked_ref", "")
            )
            entry["linked_month"] = month_name
            entry["linked_transaction_created"] = bool(
                entry.get("linked_transaction_created") or link_result.get("created")
            )
        else:
            # It already represents an existing Accounts row.
            entry["linked_ref"] = entry.get("source_ref") or entry.get("linked_ref", "")
            entry["linked_month"] = month_name

        entry["excel_added"] = True
        entry["updated_at"] = local_now().strftime("%Y-%m-%d %H:%M:%S")
        deposits = load_cheque_deposits()
        deposits[deposit_id] = entry
        save_cheque_deposits(deposits)

        # Rebuild the compact cheque-history section after the normal transaction is
        # safely committed. This also refreshes links after any UTA re-numbering.
        sync_cheque_deposits_to_excel(month_name)

        transaction_ref = entry.get("linked_ref") or entry.get("source_ref") or ""
        if transaction_ref:
            message = f"Added to Accounts as {transaction_ref} and updated cheque deposit history."
        else:
            message = "Cheque deposit history updated successfully."

        return jsonify(
            {
                "success": True,
                "message": message,
                "transaction_ref": transaction_ref,
                "next_reference": (link_result or {}).get("next_reference", ""),
            }
        )
    except Exception as e:
        return (
            jsonify({"success": False, "message": f"Error adding to Excel: {str(e)}"}),
            500,
        )


@app.route("/delete_cheque_deposit", methods=["POST"])
@login_required
def delete_cheque_deposit():
    try:
        data = request.get_json(silent=True) or {}
        deposit_id = str(data.get("deposit_id", "")).strip()
        deposits = load_cheque_deposits()

        if deposit_id not in deposits:
            return (
                jsonify({"success": False, "message": "Cheque deposit not found."}),
                404,
            )

        entry = deposits[deposit_id]
        month_name = entry.get("month")
        image_filename = entry.get("image_filename")

        if image_filename:
            image_path = os.path.join(CHEQUE_UPLOAD_DIR, image_filename)
            if os.path.exists(image_path):
                try:
                    os.remove(image_path)
                except OSError:
                    pass

        linked_transaction_deleted = False

        if entry.get("auto_generated"):
            # Auto rows are rebuilt from Accounts transactions. Keep a hidden source
            # tombstone so an explicit user deletion does not immediately reappear.
            source_key = entry.get("source_key") or _auto_cheque_source_key(
                month_name,
                entry.get("source_date") or entry.get("date"),
                entry.get("source_subject"),
                entry.get("source_in_payment", 0),
                entry.get("source_out_payment", 0),
                entry.get("source_occurrence", 1),
            )
            hidden = {
                "deposit_id": deposit_id,
                "month": month_name,
                "auto_generated": True,
                "auto_hidden": True,
                "source_uid": entry.get("source_uid"),
                "source_key": source_key,
                "source_occurrence": entry.get("source_occurrence", 1),
                "source_ref": entry.get("source_ref", ""),
                "source_date": entry.get("source_date") or entry.get("date", ""),
                "source_subject": entry.get("source_subject", ""),
                "source_in_payment": entry.get("source_in_payment", 0),
                "source_out_payment": entry.get("source_out_payment", 0),
                "deleted_by": get_accounts_user(),
                "deleted_at": local_now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            del deposits[deposit_id]
            deposits[_auto_cheque_hidden_key(source_key)] = hidden
        else:
            # If this manual deposit created its own normal Accounts row, delete that
            # linked row too so the two views cannot drift apart. If it was merely
            # linked to an already-existing imported transaction, keep the Accounts
            # row but preserve a hidden manual tombstone to prevent auto recreation.
            if entry.get("excel_added") and entry.get("linked_transaction_created"):
                linked_transaction_deleted = delete_linked_manual_cheque_transaction(
                    entry
                )
                del deposits[deposit_id]
            elif entry.get("excel_added") and entry.get("linked_ref"):
                hidden = dict(entry)
                hidden["manual_hidden"] = True
                hidden["deposit_id"] = deposit_id
                hidden["deleted_by"] = get_accounts_user()
                hidden["deleted_at"] = local_now().strftime("%Y-%m-%d %H:%M:%S")
                deposits[deposit_id] = hidden
            else:
                del deposits[deposit_id]

        save_cheque_deposits(deposits)

        if month_name:
            sync_cheque_deposits_to_excel(month_name)

        return jsonify(
            {
                "success": True,
                "message": "Cheque deposit deleted successfully.",
                "auto_generated": bool(entry.get("auto_generated")),
                "linked_transaction_deleted": linked_transaction_deleted,
            }
        )

    except Exception as e:
        return (
            jsonify(
                {
                    "success": False,
                    "message": f"Error deleting cheque deposit: {str(e)}",
                }
            ),
            500,
        )


@app.route("/cheque_deposit_image/<deposit_id>")
@login_required
def cheque_deposit_image(deposit_id):

    deposits = load_cheque_deposits()

    entry = deposits.get(deposit_id)

    if not entry or not entry.get("image_filename"):

        return "Image not found", 404

    path = os.path.join(CHEQUE_UPLOAD_DIR, entry["image_filename"])

    if not os.path.exists(path):

        return "Image not found", 404

    return send_file(BytesIO(Path(path).read_bytes()), download_name=Path(path).name)


@app.route("/cheque_deposit_pdf/<deposit_id>")
@login_required
def cheque_deposit_pdf(deposit_id):

    deposits = load_cheque_deposits()

    entry = deposits.get(deposit_id)

    if not entry:

        return "Cheque deposit not found", 404

    buffer = BytesIO()

    pdf = canvas.Canvas(buffer, pagesize=A4)

    width, height = A4

    pdf.setTitle(f"UTA Cheque Deposit - {deposit_id}")

    pdf.setFont("Helvetica-Bold", 18)

    pdf.drawString(48, height - 55, "UTA Manpower Service")

    pdf.setFont("Helvetica-Bold", 14)

    pdf.drawString(48, height - 82, "Cheque Deposit Slip Record")

    pdf.setStrokeColorRGB(0.85, 0.08, 0.20)

    pdf.line(48, height - 94, width - 48, height - 94)

    fields = [
        ("Deposit ID", entry.get("deposit_id", "")),
        ("Date", entry.get("date", "")),
        ("Time", entry.get("time", "")),
        ("Transaction ID", entry.get("transaction_id", "")),
        ("Location", entry.get("location", "")),
        ("Account Number", entry.get("account_number", "")),
        ("Account Name", entry.get("account_name", "")),
        ("NIC Number", entry.get("nic_number", "")),
        ("Contact Number", entry.get("contact_number", "")),
        ("Reference Number", entry.get("reference_number", "")),
        ("Cheque No", entry.get("cheque_no", "")),
        ("Bank", entry.get("bank", "")),
        ("Branch", entry.get("branch", "")),
        ("Amount", format_amount(entry.get("amount", 0))),
        ("Notes", entry.get("notes", "")),
    ]

    y = height - 125

    for label, value in fields:

        pdf.setFont("Helvetica-Bold", 10)

        pdf.drawString(48, y, f"{label}:")

        pdf.setFont("Helvetica", 10)

        display = str(value or "-")

        if len(display) > 70:

            display = display[:67] + "..."

        pdf.drawString(155, y, display)

        y -= 18

        if y < 180:

            pdf.showPage()

            y = height - 60

    image_filename = entry.get("image_filename")

    if image_filename:

        image_path = os.path.join(CHEQUE_UPLOAD_DIR, image_filename)

        if os.path.exists(image_path):

            try:

                img = ImageReader(image_path)

                iw, ih = img.getSize()

                max_w, max_h = width - 96, min(280, y - 55)

                if max_h > 80:

                    scale = min(max_w / iw, max_h / ih)

                    draw_w, draw_h = iw * scale, ih * scale

                    pdf.drawImage(
                        img,
                        48,
                        max(45, y - draw_h - 10),
                        width=draw_w,
                        height=draw_h,
                        preserveAspectRatio=True,
                    )

            except Exception:

                pass

    pdf.save()

    buffer.seek(0)

    return send_file(
        buffer,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"{deposit_id}.pdf",
    )


@app.route("/backup")
@login_required
def backup_page():

    backup_months = load_backup_months()

    return render_template("backup.html", backup_months=backup_months)


@app.route("/restore_backup_month", methods=["POST"])
@login_required
def restore_backup_month():

    try:

        data = request.json

        month_name = data.get("month_name")

        if not month_name:

            return jsonify({"success": False, "message": "Month name not provided"})

        backup_months = load_backup_months()

        if month_name not in backup_months:

            return jsonify({"success": False, "message": "Backup month not found"})

        months_data = load_months_data()

        if month_name in months_data:

            return jsonify(
                {"success": False, "message": "This month already exists in records"}
            )

        os.makedirs(EXCEL_DIR, exist_ok=True)

        backup_data = backup_months[month_name].copy()

        backup_file = os.path.join(DELETED_MONTHS_DIR, f"{month_name}.xlsx")

        restore_file = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")

        if not os.path.isfile(backup_file):
            return guard.fail("Backup workbook missing.")
        if os.path.exists(backup_file):

            shutil.move(backup_file, restore_file)

        backup_data.pop("deleted_date", None)

        backup_data.pop("backup_filename", None)

        backup_data["status"] = "closed"

        backup_data["filename"] = "excel_sheets/" + month_name + ".xlsx"

        months_data[month_name] = backup_data

        save_months_data(months_data)

        del backup_months[month_name]

        save_backup_months(backup_months)

        return jsonify(
            {"success": True, "message": "Month restored from Backup successfully!"}
        )

    except Exception as e:

        return guard.fail("Unable to complete operation.", 500)


@app.route("/delete_backup_month", methods=["POST"])
@login_required
def delete_backup_month():

    try:

        data = request.json

        month_name = data.get("month_name")

        if not month_name:

            return jsonify({"success": False, "message": "Month name not provided"})

        backup_months = load_backup_months()

        if month_name not in backup_months:

            return jsonify({"success": False, "message": "Backup month not found"})

        backup_file = os.path.join(DELETED_MONTHS_DIR, f"{month_name}.xlsx")

        if os.path.exists(backup_file):

            os.remove(backup_file)

        del backup_months[month_name]

        save_backup_months(backup_months)

        return jsonify(
            {"success": True, "message": "Backup month deleted permanently!"}
        )

    except Exception as e:

        return guard.fail("Unable to complete operation.", 500)


# UTA_STYLED_DOWNLOAD_START


def _format_records(ws):
    """Shared layout for monthly workbooks and downloads. Preserve cell values."""
    from openpyxl.styles import Border, Side
    from math import ceil

    marker = find_cheque_section_row(ws)
    edge = Side(style="thin", color="D4D5DB")
    grid = Border(left=edge, right=edge, top=edge, bottom=edge)
    fonts = [Font(name="Times New Roman", size=11, bold=bold, color=color)
             for bold, color in [(False,"000000"),(True,"FFFFFF"),(True,"29763D")]]
    fills = [PatternFill("solid", fgColor=color)
             for color in ("FFFFFF", "1B1B30", "E7F5EB", "D42142")]
    for col, width in zip("ABCDEFG", (8, 14, 14, 34, 16, 42, 16)):
        ws.column_dimensions[col].width = width
    for r in range(1, ws.max_row + 1):
        cheque = bool(marker and r >= marker)
        title = r == marker
        header = r == 1 or (cheque and r == marker + 1)
        opening = not cheque and ws.cell(r, 2).value == "OPENING"
        lines = 1
        for col in range(1, (1 if title else 6 if cheque else 7) + 1):
            c = ws.cell(r, col)
            c.border = grid
            c.font = fonts[1 if header or title else 2 if opening else 0]
            c.fill = fills[3 if header and cheque else 1 if header or title else 2 if opening else 0]
            numeric = col == 5 if cheque else col >= 5
            wrap = not header and (col == 6 if cheque else col == 4)
            if wrap:
                lines = sum(max(1, ceil(len(line) / (40 if cheque else 32)))
                            for line in str(c.value or "").split("\n"))
            align = ("left" if title else "center" if header or (cheque and col <= 3)
                     else "right" if numeric or col == 1 else "left")
            c.alignment = Alignment(horizontal=align, vertical="center", wrap_text=wrap)
            if not header and numeric:
                fractional = isinstance(c.value, float) and not c.value.is_integer()
                c.number_format = "#,##0.00" if cheque or fractional else "#,##0"
            if col == (2 if cheque else 3) and hasattr(c.value, "strftime"):
                c.number_format = "yyyy-mm-dd"
        ws.row_dimensions[r].height = min(409, max(20 if cheque else 15, lines * 15))


def _uta_make_styled_download(filename):
    from openpyxl.utils import get_column_letter
    wb = load_workbook(filename)
    ws = wb["Records"] if "Records" in wb.sheetnames else wb.active
    _format_records(ws)
    ws.sheet_view.showGridLines = False
    ws.sheet_view.zoomScale = 90
    ws.freeze_panes = "A2"
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.print_options.horizontalCentered = True
    ws.print_title_rows = "1:1"
    ws.sheet_properties.pageSetUpPr.autoPageBreaks = False
    ws.print_area = "A1:" + get_column_letter(max(7, ws.max_column)) + str(ws.max_row)

    result = BytesIO()
    try:
        for row in ws.iter_rows():
            for cell in row:
                if cell.column == 2 and cell.comment:
                    cell.comment = None
                if cell.data_type == "f":
                    cell.data_type = "s"
        wb.save(result)
        result.seek(0)
        return result
    finally:
        wb.close()


# UTA_STYLED_DOWNLOAD_END


@app.route("/download_excel/<month_name>")
@login_required
def download_excel(month_name):
    """Download a repaired month workbook."""
    try:
        filename = os.path.join(EXCEL_DIR, f"{month_name}.xlsx")
        if not os.path.exists(filename):
            return jsonify({"error": "File not found"}), 404
        repair_month_records_file(month_name, sync_cheques=False)
        month_info = load_months_data().get(month_name, {})
        sync_cheque_deposits_to_excel(
            month_name, include_all=(month_info.get("status") == "closed")
        )
        download_buffer = _uta_make_styled_download(filename)
        return send_file(
            download_buffer,
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True,
            download_name=f"UTA_{month_name}.xlsx",
        )
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.get("/activity")
@login_required
def activity():
    return render_template(
        "activity.html",
        events=g.db.execute("SELECT * FROM audit ORDER BY id DESC LIMIT 300").fetchall(),
        event_total=g.db.execute("SELECT COUNT(*) FROM audit").fetchone()[0],
    )


@app.post("/activity/delete")
@login_required
def delete_activity():
    data = request.get_json(silent=True) or {}
    if guard.role(g.actor) != "admin":
        return guard.fail("Admin required.", 403)
    if data.get("confirm") != "delete":
        return guard.fail("Confirm deletion.")
    if data.get("all") is True:
        current = g.db.execute("SELECT count(*),max(id) FROM audit").fetchone()
        if tuple(current) != (data.get("total"), data.get("latest")):
            return guard.fail(
                "Activity changed. Refresh and check before clearing.", 409
            )
        removed = g.db.execute("DELETE FROM audit").rowcount
    else:
        ids = data.get("ids")
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= 300
            or not all(type(i) is int and 0 < i < 2**63 for i in ids)
        ):
            return guard.fail("Choose one or more events.")
        removed = g.db.executemany(
            "DELETE FROM audit WHERE id=?", [(i,) for i in ids]
        ).rowcount
        if removed != len(ids):
            return guard.fail("Activity changed. Refresh first.", 409)
    return jsonify(success=True, removed=removed)


from . import signatures


@app.route("/api/candidate/signatures", methods=["GET", "POST"])
@candidate_login_required
def signature_options():
    if request.method == "POST":
        if guard.role(get_candidate_user()) != "admin":
            return guard.fail("Only admins can replace signatures.", 403)
        slot = request.form.get("slot")
        upload = request.files.get("file")
        if slot not in ("1", "2") or not upload:
            return guard.fail("Select a slot and an image.")
        try:
            signatures.replace(g.db, slot, upload.stream)
        except ValueError as exc:
            return guard.fail(str(exc))
    return jsonify(success=True, slots=[signatures.current(i) for i in (1, 2)],
                   sealVersion=signatures.current("seal"))


@app.get("/api/candidate/signatures/<int:slot>")
@candidate_login_required
def signature_thumbnail(slot):
    key = signatures.current(slot) if slot in (1, 2) else None
    if not key:
        return guard.fail("Signature not found.", 404)
    return send_file(signatures.ink(key), mimetype="image/png")


@app.post("/api/candidate/document/<kind>")
@candidate_login_required
def render_document(kind):
    if kind not in ("invoice", "salary"):
        return guard.fail("Unknown document", 404)
    data = request.get_json()
    printing = request.args.get("format") == "pdf"
    if kind == "salary":
        slip = next(
            (r for r in load_candidate_salary_slips() if r["id"] == data.get("id")),
            None,
        )
        data["slipNo"] = slip["slipNo"] if slip else next_candidate_salary_slip_number()

    elif printing:
        if any(
            r["invoiceNo"].lower() == str(data.get("invoiceNo", "")).lower()
            and r["id"] != data.get("id")
            for r in load_candidate_invoices()
        ):
            return guard.fail("Invoice number already exists.", 409)
    try:
        data.update(signatures.selection(kind, data, data.get("id")))
        buf = paperwork.render(kind, data, printing)
    except ValueError as exc:
        return guard.fail(str(exc))
    return send_file(
        buf,
        mimetype="application/pdf" if printing else "image/png",
        download_name=kind + (".pdf" if printing else ".png"),
    )


@app.get("/profile-photo")
def profile_photo():
    name = guard.current(
        "candidate" if request.args.get("workspace") == "candidate" else "accounts"
    )
    if not name:
        return guard.fail("Sign in first", 401)
    image = storage.HOME / "profiles" / (name + ".png")
    from PIL import Image
    for path in (image, Path(__file__).parent / "assets" / "profiles" / (name + ".png")):
        if path.is_file():
            try:
                with Image.open(path, formats=["PNG", "JPEG", "WEBP"]) as photo:
                    mime = Image.MIME[photo.format]
                    photo.verify()
                return send_file(path, mimetype=mime, conditional=False)
            except (OSError, SyntaxError, ValueError, Image.DecompressionBombError):
                continue
    return redirect(url_for("static", filename="logo.png"))


if __name__ == "__main__":
    app.config["SESSION_COOKIE_SECURE"] = False
    app.run(host="127.0.0.1", port=int(os.getenv("PORT", "5000")), debug=False)
