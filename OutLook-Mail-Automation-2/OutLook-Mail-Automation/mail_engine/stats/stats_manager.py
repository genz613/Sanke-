import os
import re
import csv
import time
from datetime import datetime
from mail_engine.stats.sqlite_manager import DatabaseManager
from mail_engine.templates import ContentManager
from mail_engine.config import config
from mail_engine.stats.entities import RESTRICTIONS, daily_usage, event, transaction

PERSISTENT_RECIPIENT_STATUSES = frozenset({"SEND_UNCONFIRMED", "USED", "USED-L", "PROCESSING"})


class DuplicateAddressesError(ValueError):
    """A source list repeats campaign identities; report locations, not addresses."""

    def __init__(self, table, folder, row_pairs, source_path=None):
        self.table = table
        self.folder = folder
        self.row_pairs = tuple(row_pairs)
        self.source_path = source_path
        self.address_count = len({first for first, _ in self.row_pairs})
        preview = self.row_pairs[:10]
        locations = ", ".join(f"{first}/{again}" for first, again in preview)
        remaining = len(self.row_pairs) - len(preview)
        if remaining:
            locations += f" (+{remaining:,} more repeated rows)"
        source = f" ({os.path.basename(source_path)})" if source_path else ""
        message = (
            f"Duplicate addresses in {table}{source} for campaign {folder!r}. "
            f"{len(self.row_pairs):,} repeated rows across {self.address_count:,} addresses. "
            f"spreadsheet rows (first/repeated): {locations}"
        )
        super().__init__(message)


class SyncManager:
    def __init__(self):
        self.db = DatabaseManager()

    def _get_today_str(self):
        return datetime.now().strftime("%d-%m")

    def _is_csv(self, path):
        return path.lower().endswith(".csv")

    def _is_status_header(self, value):
        if value is None:
            return False

        header = str(value).strip()
        if not header:
            return False

        if header.lower() == "status":
            return True

        return bool(re.fullmatch(r"\d{1,2}-\d{1,2}(?:-\d{4})?", header))

    def _is_valid_email(self, value):
        if value is None:
            return False
        email = str(value).strip()
        if not email:
            return False
        return bool(
            re.fullmatch(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", email)
        )

    @staticmethod
    def _clean_sender_credential(value):
        """Remove whitespace and the known Excel UTF-8 mojibake at cell edges.

        ``\u00c2\u00a0`` is what a UTF-8 non-breaking space looks like after
        being decoded as Windows-1252 and then saved as UTF-8 again.  A second
        bad decode produces ``\u00c3\u201a\u00c2\u00a0``.  Both forms have
        appeared as invisible padding beside emails and passwords, where they
        make otherwise valid credentials fail. Only edge padding is removed;
        intentional characters inside a password are left untouched.
        """
        if value is None:
            return ""

        text = str(value)
        mojibake_padding = r"(?:\u00c3\u201a)?\u00c2\u00a0"
        return re.sub(rf"^(?:{mojibake_padding}|\s)+|(?:{mojibake_padding}|\s)+$", "", text)

    def _clean_sender_credentials(self, rows, email_col, password_col):
        """Clean malformed padding from sender email/password cells in place."""
        changed = False
        for row in rows:
            for col in (email_col, password_col):
                if col is None or col >= len(row):
                    continue
                clean_value = self._clean_sender_credential(row[col])
                if clean_value != row[col]:
                    row[col] = clean_value
                    changed = True
        return changed

    # ---------------------------------------------------------
    # UNIFIED FILE I/O HELPERS
    # ---------------------------------------------------------
    def _read_file(self, path):
        """Read CSV or XLSX and return (headers, rows) where rows is a list of lists.
        Handles both formats transparently. Returns ([], []) if empty."""
        rows = []
        if self._is_csv(path):
            # Excel on Windows commonly exports CSV files in the system ANSI
            # code page (usually cp1252), not UTF-8.  Try UTF-8 first so files
            # written by this app retain their normal path, then fall back for
            # existing Excel-created lists (for example, byte 0xA0).
            for encoding in ("utf-8-sig", "cp1252", "latin-1"):
                try:
                    with open(path, "r", encoding=encoding, newline="") as f:
                        rows = list(csv.reader(f))
                    break
                except UnicodeDecodeError:
                    rows = []
            else:
                # This is unreachable with latin-1, but preserves a clear
                # failure if the fallback list changes in the future.
                raise UnicodeDecodeError("unknown", b"", 0, 1, "Unsupported CSV encoding")
        else:
            # read_only=True streams the sheet instead of building the full
            # in-memory object model, and iter_rows(values_only=True) avoids the
            # slow per-cell ws.cell() lookups. Together this is ~5-20x faster on
            # large files (e.g. 140k rows) and uses far less memory than the old
            # nested ws.cell() loop.
            from openpyxl import load_workbook
            wb = load_workbook(path, read_only=True, data_only=True)
            ws = wb.active
            for row in ws.iter_rows(values_only=True):
                rows.append(["" if v is None else v for v in row])
            wb.close()
            # Normalize ragged rows to a uniform width, matching the old reader
            # (which padded every row out to ws.max_column).
            if rows:
                width = max(len(r) for r in rows)
                for r in rows:
                    if len(r) < width:
                        r.extend([""] * (width - len(r)))

        if not rows:
            return [], []
        return rows[0], rows[1:]

    def _write_file(self, path, headers, rows):
        """Write headers + rows back to a CSV or XLSX file."""
        def text_cells(ws, row):
            """Store text such as an "=abc" password as text; openpyxl would make it an empty formula."""
            cells = list(row)
            for i, value in enumerate(cells):
                if isinstance(value, str) and value.startswith("="):
                    cells[i] = WriteOnlyCell(ws, value)
                    cells[i].data_type = "s"
            return cells

        attempts = 3
        for attempt in range(1, attempts + 1):
            try:
                if self._is_csv(path):
                    # The BOM lets Windows Excel identify the file as UTF-8
                    # instead of decoding it with the local ANSI code page.
                    with open(path, "w", encoding="utf-8-sig", newline="") as f:
                        writer = csv.writer(f)
                        writer.writerow(headers)
                        writer.writerows(rows)
                elif len(rows) > 5000:
                    # Large sheet (e.g. 140k recipients): rewrite with write_only
                    # mode — streamed appends, no load_workbook + per-cell writes.
                    # Much faster and far less memory. Cell FORMATTING is not
                    # preserved, which is fine for big data lists (email+status);
                    # the small, formatted sender file uses the branch below.
                    from openpyxl import Workbook
                    from openpyxl.cell import WriteOnlyCell
                    wb = Workbook(write_only=True)
                    ws = wb.create_sheet()
                    ws.append(text_cells(ws, headers))
                    for r in rows:
                        ws.append(text_cells(ws, r))
                    wb.save(path)
                    wb.close()
                else:
                    from openpyxl import load_workbook, Workbook
                    from openpyxl.cell import WriteOnlyCell
                    if os.path.exists(path):
                        wb = load_workbook(path)
                        ws = wb.active
                        # Overwrite values, keeping existing formatting intact where possible
                        for r_idx, row_data in enumerate([headers] + rows, start=1):
                            for c_idx, val in enumerate(row_data, start=1):
                                cell = ws.cell(row=r_idx, column=c_idx, value=val)
                                if isinstance(val, str) and val.startswith("="):
                                    cell.data_type = "s"
                        wb.save(path)
                        wb.close()
                    else:
                        wb = Workbook()
                        ws = wb.active
                        ws.append(text_cells(ws, headers))
                        for r in rows:
                            ws.append(text_cells(ws, r))
                        wb.save(path)
                        wb.close()
                return
            except PermissionError:
                if attempt == attempts:
                    raise PermissionError(
                        f"Permission denied for '{path}'. Close the file if open in Excel/Editor and retry."
                    )
                time.sleep(0.5 * attempt)

    def _find_col_index(self, headers, keyword):
        for i, h in enumerate(headers):
            if keyword in str(h).strip().lower():
                return i
        return None

    def _find_status_col_index(self, headers):
        for i, h in enumerate(headers):
            if self._is_status_header(h):
                return i
        return None

    def _infer_email_col_from_data(self, rows, max_scan=50):
        col_hits = {}
        sample_by_col = {}
        for row in rows[:max_scan]:
            for i, val in enumerate(row):
                if self._is_valid_email(val):
                    col_hits[i] = col_hits.get(i, 0) + 1
                    if i not in sample_by_col:
                        sample_by_col[i] = str(val).strip()
        if not col_hits:
            return None, None
        inferred = max(col_hits, key=lambda c: (col_hits[c], -c))
        return inferred, sample_by_col.get(inferred)

    def _reset_daily_statuses(self, headers, rows, file_path, status_col_idx, today_str, label, statuses_to_reset=None):
        """Unified daily status reset logic working on lists."""
        if not headers or len(headers) <= status_col_idx:
            return False
            
        header_val = str(headers[status_col_idx]).strip()

        if header_val == today_str:
            return False

        headers[status_col_idx] = today_str

        # An undated column is not evidence of yesterday's usage.
        if header_val.lower() == "status" or header_val == f"{today_str}-{datetime.now().year}":
            return True

        for row in rows:
            while len(row) <= status_col_idx:
                row.append("")
            val = row[status_col_idx]
            if not val or not str(val).strip():
                continue

            s_val = str(val).strip().upper()
            # Restrictions and recipient holds are not daily usage.
            base_status = s_val.split("|", 1)[0]
            if base_status in RESTRICTIONS | {"SEND_UNCONFIRMED"}:
                continue
            if label == "Recipients" and base_status in PERSISTENT_RECIPIENT_STATUSES:
                continue

            if statuses_to_reset is None:
                row[status_col_idx] = ""
            else:
                for reset_status in statuses_to_reset:
                    if reset_status == s_val or reset_status in s_val:
                        row[status_col_idx] = ""
                        break
                else:
                    if s_val.isdigit():
                        row[status_col_idx] = ""

        return True

    # ---------------------------------------------------------
    # IMPORT: CSV/Excel -> SQLite
    # ---------------------------------------------------------
    def import_from_excel(self):
        # Either both lists reconcile, or neither list changes in SQLite.
        for path in (config.SENDER_EXCEL_PATH, config.RECIPIENT_EXCEL_PATH):
            if not os.path.exists(path):
                raise FileNotFoundError(path)
        self._import_writes = []
        try:
            with transaction(self.db):
                self._import_senders()
                self._import_recipients()
            for args in self._import_writes:
                self._write_file(*args)
        finally:
            del self._import_writes
        ContentManager()

    def _write_import_file(self, path, headers, rows):
        if hasattr(self, "_import_writes"):
            self._import_writes.append((path, headers, rows))
        else:
            self._write_file(path, headers, rows)

    def _merge_entities(self, table, entries):
        """Reconcile one complete source list, preserving IDs and durable state."""
        if table not in ("senders", "recipients"):
            raise ValueError("Unknown entity type")
        folder = config.ACTIVE_FOLDER
        campaign_id = self.db.campaign_id
        today = datetime.now().date().isoformat()
        first_rows = {}
        duplicate_rows = []
        for entry in entries:
            email = entry["email"].lower()
            source_row = entry.get("source_row", entry["original_row"])
            if email in first_rows:
                duplicate_rows.append((first_rows[email], source_row))
            else:
                first_rows[email] = source_row
        if duplicate_rows:
            source_path = config.SENDER_EXCEL_PATH if table == "senders" else config.RECIPIENT_EXCEL_PATH
            raise DuplicateAddressesError(table, folder, duplicate_rows, source_path)
        with transaction(self.db) as conn:
            existing = {row["email"].lower(): row for row in conn.execute(
                f"SELECT * FROM {table} WHERE campaign_id=?", (campaign_id,))}
            for entry in entries:
                email = entry["email"]
                old = existing.pop(email.lower(), None)
                incoming = entry["status"]
                if table == "senders":
                    restriction = None
                    if old:
                        restriction = old["restriction"] or (
                            old["status"] if old["status"] in RESTRICTIONS else None)
                    if incoming in RESTRICTIONS:
                        if not restriction and not (old and old["restriction_managed"]):
                            restriction = incoming
                        incoming = None
                    status = old["status"] if old else incoming
                    if status in RESTRICTIONS:
                        status = None
                    rounds = old["rounds_completed"] if old else 0
                    # Only daily usage expires; restriction and retry state are separate.
                    if old and old["status_date"] and old["status_date"] != today:
                        if daily_usage(status):
                            status, rounds = None, 0
                    # Once imported, DB runtime state is authoritative. A stale
                    # file cannot undo an explicit requeue or restore expired usage.
                    if old:
                        conn.execute("""UPDATE senders SET email=?, password=?, original_row=?,
                            source_present=1, status=?, restriction=?, rounds_completed=?, status_date=?,
                            updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                            (email, entry["password"], entry["original_row"], status, restriction, rounds, today, old["id"]))
                        entity_id = old["id"]
                    else:
                        entity_id = conn.execute("""INSERT INTO senders
                            (email, password, folder, original_row, status, restriction, status_date, campaign_id)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                            (email, entry["password"], folder, entry["original_row"], status, restriction, today, campaign_id)).lastrowid
                    if restriction and (not old or old["restriction"] != restriction):
                        event(conn, table, entity_id, "restricted", old["restriction"] if old else None,
                              restriction, "spreadsheet import")
                else:
                    # An imported hold can tighten eligibility; import never releases one.
                    status = (old["status"] if old else None) or incoming
                    if incoming == "SEND_UNCONFIRMED" or (
                        incoming in PERSISTENT_RECIPIENT_STATUSES and status in ("None", "NaN")
                    ):
                        status = incoming
                    if old:
                        conn.execute("""UPDATE recipients SET email=?, original_row=?, source_present=1,
                            status=?, updated_at=CURRENT_TIMESTAMP WHERE id=?""",
                            (email, entry["original_row"], status, old["id"]))
                    else:
                        conn.execute("""INSERT INTO recipients (email, folder, original_row, status, campaign_id)
                            VALUES (?, ?, ?, ?, ?)""", (email, folder, entry["original_row"], status, campaign_id))
            for old in existing.values():
                if old["source_present"]:
                    conn.execute(f"""UPDATE {table} SET active=0, source_present=0, original_row=NULL,
                        updated_at=CURRENT_TIMESTAMP WHERE id=?""", (old["id"],))
                    event(conn, table, old["id"], "deactivated", "present", "absent", "removed from spreadsheet")

    def _import_senders(self):
        if not os.path.exists(config.SENDER_EXCEL_PATH):
            raise FileNotFoundError(config.SENDER_EXCEL_PATH)

        headers, rows = self._read_file(config.SENDER_EXCEL_PATH)
        
        # 1. Detect Columns
        email_col = self._find_col_index(headers, "email")
        password_col = self._find_col_index(headers, "password")

        if email_col is None:
            raise ValueError(f"'email' column not found in {config.SENDER_EXCEL_PATH}")

        credentials_cleaned = self._clean_sender_credentials(rows, email_col, password_col)

        # 2. Daily Status Logic
        today_str = self._get_today_str()
        status_col = self._find_status_col_index(headers)

        statuses_reset = False
        if status_col is not None:
            statuses_to_reset = ["USED", "USED-L", "L(", "R("]
            statuses_reset = self._reset_daily_statuses(
                headers=headers,
                rows=rows,
                file_path=config.SENDER_EXCEL_PATH,
                status_col_idx=status_col,
                today_str=today_str,
                label="Senders",
                statuses_to_reset=statuses_to_reset,
            )

        # Normalize source locations, then reconcile by identity in one transaction.
        senders_data = []
        for i, row in enumerate(rows):
            email = self._clean_sender_credential(row[email_col]) if email_col < len(row) else ""
            password = self._clean_sender_credential(row[password_col]) if password_col is not None and password_col < len(row) else ""
            status = str(row[status_col]).strip().upper() if status_col is not None and status_col < len(row) and str(row[status_col]).strip() else None

            if not email:
                continue

            senders_data.append(dict(email=email, password=password, status=status, original_row=i + 2))

        self._merge_entities("senders", senders_data)
        if credentials_cleaned or statuses_reset:
            self._write_import_file(config.SENDER_EXCEL_PATH, headers, rows)


    def _import_recipients(self):
        if not os.path.exists(config.RECIPIENT_EXCEL_PATH):
            raise FileNotFoundError(config.RECIPIENT_EXCEL_PATH)

        headers, rows = self._read_file(config.RECIPIENT_EXCEL_PATH)
        today_str = self._get_today_str()

        # 1. Detect Columns
        email_col = self._find_col_index(headers, "email")
        status_col = self._find_status_col_index(headers)
        data_start_offset = 0
        file_changed = False

        if email_col is None:
            # Try to infer from data
            inferred_col, sample_email = self._infer_email_col_from_data(rows)
            if inferred_col is None:
                # A single headerless recipient is still a valid complete list.
                inferred_col = next((i for i, value in enumerate(headers) if self._is_valid_email(value)), None)
            if inferred_col is None:
                raise ValueError(f"'email' column not found in {config.RECIPIENT_EXCEL_PATH}")
            email_col = inferred_col
            # Prepend headers back to rows since there was no real header.
            # Name the email column "Email" so future imports detect it via the
            # header and do NOT re-enter this headerless path (which would keep
            # injecting the dummy header as a data row and grow the column count).
            rows.insert(0, headers)
            headers = ["Email" if i == email_col else f"Col{i}" for i in range(len(rows[0]))]

            if status_col is None:
                for i in range(len(rows[0]) if rows else 0):
                    if i != email_col:
                        status_col = i
                        break

            # Normalise the file so that re-reads during export see a consistent
            # header row.  This keeps original_row = i + 2 valid for all paths.
            file_changed = True
            data_start_offset = 1  # rows[0] is now the first data row (file row 2)

        # Header date update
        if status_col is not None and email_col is not None and data_start_offset == 0 and len(headers) > 0:
            if self._is_status_header(headers[status_col] if status_col < len(headers) else None):
                file_changed = self._reset_daily_statuses(
                    headers=headers,
                    rows=rows,
                    file_path=config.RECIPIENT_EXCEL_PATH,
                    status_col_idx=status_col,
                    today_str=today_str,
                    label="Recipients",
                    statuses_to_reset=None,
                )

        # Existing database state survives even if the final export never ran.
        recipients_data = []
        for i, row in enumerate(rows):
            email = str(row[email_col]).strip() if email_col < len(row) else ""
            if not email or not self._is_valid_email(email):
                continue

            status_val = str(row[status_col]).strip() if status_col is not None and status_col < len(row) else ""

            db_status = None
            if status_val.split("|", 1)[0].upper() in PERSISTENT_RECIPIENT_STATUSES:
                db_status = status_val.split("|", 1)[0].upper()
            elif status_val:
                if "|" in status_val:
                    parts = status_val.split("|")
                    if parts[-1] == today_str:
                        db_status = parts[0]
                    else:
                        db_status = None
                else:
                    db_status = None

            original_row = i + 2  # file has a header row (real or dummy), so data starts at row 2
            # A headerless file gains a dummy header only after a successful
            # import. Until then, diagnostics must name its current file rows.
            source_row = i + 1 if data_start_offset else original_row
            recipients_data.append(dict(email=email, status=db_status,
                                        original_row=original_row, source_row=source_row))

        self._merge_entities("recipients", recipients_data)
        if file_changed:
            self._write_import_file(config.RECIPIENT_EXCEL_PATH, headers, rows)


    # ---------------------------------------------------------
    # EXPORT: SQLite -> CSV/Excel
    # ---------------------------------------------------------
    def export_to_excel(self):
        self._export_senders()
        self._export_recipients()

    def _export_senders(self):
        if not os.path.exists(config.SENDER_EXCEL_PATH):
            print(f"❌ Sender file missing, skipping export: {config.SENDER_EXCEL_PATH}")
            return

        from mail_engine.stats.sender_day import sender_export_snapshot
        snapshot = sender_export_snapshot(self.db)
        if snapshot is None:
            db_rows = self.db.fetch_all(
                "SELECT email, COALESCE(restriction, status) AS status, rounds_completed FROM senders WHERE campaign_id = ?",
                (self.db.campaign_id,),
            )
        else:
            _, db_rows = snapshot

        headers, rows = self._read_file(config.SENDER_EXCEL_PATH)
        today_str = (datetime.strptime(snapshot[0], '%Y-%m-%d').strftime('%d-%m-%Y')
                     if snapshot is not None else self._get_today_str())

        email_col = self._find_col_index(headers, "email")
        password_col = self._find_col_index(headers, "password")
        self._clean_sender_credentials(rows, email_col, password_col)

        status_col = self._find_status_col_index(headers)
        if status_col is None:
            status_col = len(headers)
            headers.append(today_str)
        else:
            headers[status_col] = today_str

        email_col = self._find_col_index(headers, "email")
        if email_col is None:
            return
        locations = {self._clean_sender_credential(row[email_col]).lower(): index
                     for index, row in enumerate(rows) if email_col < len(row)}
        for item in db_rows:
            csv_idx = locations.get(item["email"].lower(), -1)
            stat = item['status']
            rounds = item['rounds_completed']

            if stat == "PENDING" and rounds > 0:
                final_val = f"PENDING:{rounds}"
            else:
                final_val = stat or ""

            if 0 <= csv_idx < len(rows):
                while len(rows[csv_idx]) <= status_col:
                    rows[csv_idx].append("")
                rows[csv_idx][status_col] = final_val

        self._write_file(config.SENDER_EXCEL_PATH, headers, rows)

    def _export_recipients(self):
        if not os.path.exists(config.RECIPIENT_EXCEL_PATH):
            print(f"❌ Recipient file missing, skipping export: {config.RECIPIENT_EXCEL_PATH}")
            return

        db_rows = self.db.fetch_all(
            "SELECT email, status FROM recipients WHERE status IS NOT NULL AND campaign_id = ?",
            (self.db.campaign_id,),
        )

        headers, rows = self._read_file(config.RECIPIENT_EXCEL_PATH)
        today_str = self._get_today_str()

        status_col = self._find_status_col_index(headers)
        if status_col is None:
            status_col = len(headers)
            headers.append(today_str)
        else:
            headers[status_col] = today_str

        email_col = self._find_col_index(headers, "email")
        if email_col is None:
            return
        locations = {self._clean_sender_credential(row[email_col]).lower(): index
                     for index, row in enumerate(rows) if email_col < len(row)}
        for item in db_rows:
            csv_idx = locations.get(item["email"].lower(), -1)
            stat = item['status']
            full_stat = f"{stat}|{today_str}"

            if 0 <= csv_idx < len(rows):
                while len(rows[csv_idx]) <= status_col:
                    rows[csv_idx].append("")
                rows[csv_idx][status_col] = full_stat

        self._write_file(config.RECIPIENT_EXCEL_PATH, headers, rows)
