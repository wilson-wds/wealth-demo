import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Optional
from dateutil.relativedelta import relativedelta


class PawnDatabaseError(Exception):
    """業務規則或資料庫操作例外"""


class PawnSystemDB:
    def __init__(self, db_path: str, schema_path: Optional[str] = None):
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.schema_path = schema_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            if self.schema_path and Path(self.schema_path).exists():
                sql_script = Path(self.schema_path).read_text(encoding="utf-8")
                conn.executescript(sql_script)
            conn.commit()

    @contextmanager
    def transaction(self):
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _write_audit_log(
        self,
        conn: sqlite3.Connection,
        operator_name: str,
        role: str,
        action_type: str,
        target_table: str,
        target_id,
        before_data: Optional[dict],
        after_data: Optional[dict],
    ) -> None:
        conn.execute(
            """
            INSERT INTO AuditLogs (
                operator_name, role, action_type, target_table, target_id, before_json, after_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                operator_name,
                role if role in ("BOSS", "STAFF", "ACCOUNTANT", "SYSTEM") else "STAFF",
                action_type,
                target_table,
                str(target_id),
                json.dumps(before_data, ensure_ascii=False) if before_data is not None else None,
                json.dumps(after_data, ensure_ascii=False) if after_data is not None else None,
            ),
        )

    def upsert_customer(
        self,
        national_id: str,
        name: str,
        phone: str,
        secondary_phone: str = "",
        household_address: str = "",
        mailing_address: str = "",
        risk_level: str = "NORMAL",
        credit_notes: str = "",
        operator_name: str = "理財專員",
        role: str = "STAFF",
    ) -> int:
        nid = national_id.strip().upper()
        name = name.strip()
        phone = phone.strip()
        if not nid or not name or not phone:
            raise PawnDatabaseError("身分證字號/統編、客戶姓名與聯絡電話不可為空")
        if risk_level not in ("NORMAL", "WATCH", "BLACKLIST"):
            risk_level = "NORMAL"

        with self.transaction() as conn:
            existing = conn.execute("SELECT * FROM Customers WHERE national_id = ?", (nid,)).fetchone()
            if existing:
                before = dict(existing)
                new_addr = household_address.strip() if household_address.strip() else (existing["household_address"] or "")
                new_sec_phone = secondary_phone.strip() if secondary_phone.strip() else (existing["secondary_phone"] or "")
                new_notes = credit_notes.strip() if credit_notes.strip() else (existing["credit_notes"] or "")
                conn.execute(
                    """
                    UPDATE Customers
                    SET name = ?,
                        phone = ?,
                        secondary_phone = ?,
                        household_address = ?,
                        mailing_address = ?,
                        credit_notes = ?,
                        version = version + 1,
                        updated_at = datetime('now', 'localtime')
                    WHERE customer_id = ?
                    """,
                    (name, phone, new_sec_phone, new_addr, mailing_address.strip(), new_notes, existing["customer_id"]),
                )
                after = dict(conn.execute("SELECT * FROM Customers WHERE customer_id = ?", (existing["customer_id"],)).fetchone())
                self._write_audit_log(
                    conn,
                    operator_name=operator_name,
                    role=role,
                    action_type="UPSERT_CUSTOMER_UPDATE",
                    target_table="Customers",
                    target_id=existing["customer_id"],
                    before_data=before,
                    after_data=after,
                )
                return existing["customer_id"]
            else:
                cur = conn.execute(
                    """
                    INSERT INTO Customers (
                        national_id, name, phone, secondary_phone, household_address,
                        mailing_address, risk_level, credit_notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (nid, name, phone, secondary_phone.strip(), household_address.strip(), mailing_address.strip(), risk_level, credit_notes.strip()),
                )
                cid = cur.lastrowid
                after = dict(conn.execute("SELECT * FROM Customers WHERE customer_id = ?", (cid,)).fetchone())
                self._write_audit_log(
                    conn,
                    operator_name=operator_name,
                    role=role,
                    action_type="CREATE_CUSTOMER",
                    target_table="Customers",
                    target_id=cid,
                    before_data=None,
                    after_data=after,
                )
                return cid

    def create_pawn_ticket(
        self,
        ticket_no: str,
        national_id: str,
        principal_amount: int,
        interest_rate: float,
        storage_fee_rate: float,
        pawn_date_str: str,
        collateral_items: list[dict],
        operator_name: str = "理財專員",
        role: str = "STAFF",
        remark: str = "",
    ) -> dict:
        ticket_no = ticket_no.strip().upper()
        nid = national_id.strip().upper()
        if not ticket_no:
            raise PawnDatabaseError("合約編號不可為空")
        if principal_amount <= 0:
            raise PawnDatabaseError("核貸動撥本金必須大於 0")
        if not collateral_items:
            raise PawnDatabaseError("至少需登錄一項擔保品明細")

        pawn_dt = date.fromisoformat(pawn_date_str)
        stamp = datetime.now().strftime("%H%M%S%f")[:10]

        with self.transaction() as conn:
            settings = conn.execute("SELECT * FROM ShopSettings WHERE id = 1").fetchone()
            if interest_rate < 0 or interest_rate > settings["max_monthly_interest_rate"] + 1e-9:
                raise PawnDatabaseError(f"月費率超出系統上限（{settings['max_monthly_interest_rate']*100:.2f}%）")
            if storage_fee_rate < 0 or storage_fee_rate > settings["max_storage_fee_rate"] + 1e-9:
                raise PawnDatabaseError(f"管理/保管費率超出系統上限（{settings['max_storage_fee_rate']*100:.2f}%）")

            cust = conn.execute("SELECT * FROM Customers WHERE national_id = ?", (nid,)).fetchone()
            if not cust:
                raise PawnDatabaseError("找不到客戶資料，請先建立客戶檔案")
            if cust["risk_level"] == "BLACKLIST":
                raise PawnDatabaseError(f"此客戶（{cust['name']}）列為黑名單，禁止動撥放款")

            due_dt = pawn_dt + relativedelta(months=int(settings["min_pawn_months"]))
            cur = conn.execute(
                """
                INSERT INTO PawnTickets (
                    ticket_no, customer_id, principal_amount, current_principal,
                    interest_rate, storage_fee_rate, storage_fee_paid,
                    pawn_date, last_interest_date, due_date, status, remark, created_by
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, ?, 'ACTIVE', ?, ?)
                """,
                (
                    ticket_no,
                    cust["customer_id"],
                    principal_amount,
                    principal_amount,
                    interest_rate,
                    storage_fee_rate,
                    pawn_dt.isoformat(),
                    pawn_dt.isoformat(),
                    due_dt.isoformat(),
                    remark.strip(),
                    operator_name,
                ),
            )
            ticket_id = cur.lastrowid

            for item in collateral_items:
                conn.execute(
                    """
                    INSERT INTO CollateralItems (
                        ticket_id, category, item_name, identifier_no, spec_desc, storage_location
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ticket_id,
                        item.get("category", "OTHER"),
                        item.get("item_name", "").strip() or "擔保品",
                        item.get("identifier_no", "").strip(),
                        item.get("spec_desc", "").strip(),
                        item.get("storage_location", "").strip(),
                    ),
                )

            tx_no = f"TX-{ticket_no}-{stamp}"
            conn.execute(
                """
                INSERT INTO Transactions (
                    tx_no, ticket_id, tx_type, interest_amount, storage_amount,
                    principal_delta, cash_flow, tx_date, operator_name, note
                ) VALUES (?, ?, 'DISBURSE', 0, 0, ?, ?, ?, ?, '新合約核准動撥放款')
                """,
                (
                    tx_no,
                    ticket_id,
                    -principal_amount,
                    -principal_amount,
                    pawn_dt.isoformat(),
                    operator_name,
                ),
            )

            self._write_audit_log(
                conn,
                operator_name=operator_name,
                role=role,
                action_type="CREATE_CONTRACT_DISBURSE",
                target_table="PawnTickets",
                target_id=ticket_id,
                before_data=None,
                after_data={
                    "ticket_no": ticket_no,
                    "customer_id": cust["customer_id"],
                    "principal_amount": principal_amount,
                    "due_date": due_dt.isoformat(),
                },
            )

            return {
                "ticket_id": ticket_id,
                "ticket_no": ticket_no,
                "tx_no": tx_no,
                "due_date": due_dt.isoformat(),
                "principal_amount": principal_amount,
            }

    def record_interest_payment(
        self,
        ticket_no: str,
        interest_amount: int,
        storage_amount: int,
        extend_months: int,
        tx_date_str: str,
        operator_name: str = "理財專員",
        note: str = "",
    ) -> dict:
        stamp = datetime.now().strftime("%H%M%S%f")[:10]
        with self.transaction() as conn:
            ticket = conn.execute("SELECT * FROM PawnTickets WHERE ticket_no = ?", (ticket_no,)).fetchone()
            if not ticket or ticket["status"] != "ACTIVE":
                raise PawnDatabaseError("合約不存在或非執行中狀態")

            new_due = (date.fromisoformat(ticket["due_date"]) + relativedelta(months=max(1, int(extend_months)))).isoformat()
            new_storage_paid = 1 if (ticket["storage_fee_paid"] == 1 or storage_amount > 0) else 0
            total_cash = int(interest_amount) + int(storage_amount)

            conn.execute(
                """
                UPDATE PawnTickets
                SET last_interest_date = ?,
                    due_date = ?,
                    storage_fee_paid = ?,
                    version = version + 1
                WHERE ticket_id = ?
                """,
                (tx_date_str, new_due, new_storage_paid, ticket["ticket_id"]),
            )

            tx_no = f"TX-{ticket_no}-{stamp}"
            conn.execute(
                """
                INSERT INTO Transactions (
                    tx_no, ticket_id, tx_type, interest_amount, storage_amount,
                    principal_delta, cash_flow, tx_date, operator_name, note
                ) VALUES (?, ?, 'INTEREST', ?, ?, 0, ?, ?, ?, ?)
                """,
                (
                    tx_no,
                    ticket["ticket_id"],
                    int(interest_amount),
                    int(storage_amount),
                    total_cash,
                    tx_date_str,
                    operator_name,
                    note or "繳息展期",
                ),
            )

            self._write_audit_log(
                conn,
                operator_name=operator_name,
                role="STAFF",
                action_type="RECORD_INTEREST",
                target_table="PawnTickets",
                target_id=ticket["ticket_id"],
                before_data={"due_date": ticket["due_date"], "last_interest_date": ticket["last_interest_date"]},
                after_data={"due_date": new_due, "last_interest_date": tx_date_str, "cash_flow": total_cash},
            )

            return {
                "tx_no": tx_no,
                "ticket_no": ticket_no,
                "new_due_date": new_due,
                "total_payable": total_cash,
            }
