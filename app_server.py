import csv
import io
import json
import math
import os
import sqlite3
import sys
import threading
import webbrowser
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from dateutil.relativedelta import relativedelta

from auth_manager import AuthAndLicenseManager, AuthError
from backup_manager import DatabaseBackupManager
from pawn_db import PawnDatabaseError, PawnSystemDB

DEMO_MAX_TICKETS = 5
BASE_VISITORS = 750
BOOST_STEP_VISITS = 50
BOOST_INTERVAL_SECONDS = 12 * 3600
VISIT_ANCHOR_TS = datetime.fromisoformat("2026-12-08T00:00:00+08:00").timestamp()


def resource_path(relative_name: str) -> Path:
    if hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / relative_name
    return Path(__file__).resolve().parent / relative_name


def runtime_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


class UnifiedVisitTracker:
    def __init__(self, db: PawnSystemDB):
        self.db = db
        self._lock = threading.Lock()
        self._ensure_table()

    def _ensure_table(self) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS SiteVisitStats (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    real_visits INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
                )
                """
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO SiteVisitStats (id, real_visits) VALUES (1, 0)
                """
            )

    def record_and_get(self, increment: bool = True) -> dict:
        with self._lock:
            with self.db.transaction() as conn:
                if increment:
                    conn.execute(
                        """
                        UPDATE SiteVisitStats
                        SET real_visits = real_visits + 1,
                            updated_at = datetime('now', 'localtime')
                        WHERE id = 1
                        """
                    )
                row = conn.execute("SELECT real_visits FROM SiteVisitStats WHERE id = 1").fetchone()
                real_visits = int(row["real_visits"]) if row else 0

        now_ts = datetime.now().timestamp()
        elapsed = max(0.0, now_ts - VISIT_ANCHOR_TS)
        intervals = int(elapsed // BOOST_INTERVAL_SECONDS)
        auto_boost = intervals * BOOST_STEP_VISITS
        total_visits = BASE_VISITORS + auto_boost + real_visits
        return {
            "total_visits": total_visits,
            "base_visitors": BASE_VISITORS,
            "auto_boost": auto_boost,
            "real_visits": real_visits,
        }


class WealthManagementService:
    def __init__(self, db: PawnSystemDB):
        self.db = db

    def get_demo_quota(self) -> dict:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM PawnTickets").fetchone()
            used = int(row["cnt"]) if row else 0
            return {
                "is_demo": True,
                "max_tickets": DEMO_MAX_TICKETS,
                "used_tickets": used,
                "remaining_tickets": max(0, DEMO_MAX_TICKETS - used),
            }

    def check_demo_limit(self) -> None:
        quota = self.get_demo_quota()
        if quota["used_tickets"] >= DEMO_MAX_TICKETS:
            raise PawnDatabaseError(
                f"體驗版最多僅提供 {DEMO_MAX_TICKETS} 筆合約體驗（目前已建立 {quota['used_tickets']}/{DEMO_MAX_TICKETS} 筆）。如需開通無限制正式版，請聯繫威爾設計工作室。"
            )

    def reset_demo_data(self, operator_name: str, role: str) -> dict:
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM Transactions")
            conn.execute("DELETE FROM CollateralItems")
            conn.execute("DELETE FROM PawnTickets")
            conn.execute("DELETE FROM Customers")
            self.db._write_audit_log(
                conn,
                operator_name=operator_name,
                role=role,
                action_type="RESET_DEMO_DATA",
                target_table="ALL_DEMO",
                target_id="RESET",
                before_data=None,
                after_data={"reset_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")},
            )
        return self.get_demo_quota()

    def get_settings(self) -> dict:
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM ShopSettings WHERE id = 1").fetchone()
            return dict(row)

    def update_settings(self, payload: dict, operator_name: str) -> dict:
        shop_name = payload.get("shop_name", "").strip() or "民間財富管理系統（體驗版）"
        max_rate = float(payload["max_monthly_interest_rate"]) / 100.0
        max_storage = float(payload["max_storage_fee_rate"]) / 100.0
        grace_days = int(payload["grace_days_free"])
        half_days = int(payload["half_month_threshold_days"])
        min_months = int(payload["min_pawn_months"])
        forfeit_days = int(payload["forfeit_grace_days"])

        if max_rate < 0 or max_storage < 0:
            raise PawnDatabaseError("費率上限不可為負數")
        if grace_days < 0 or half_days < grace_days:
            raise PawnDatabaseError("半期進位天數必須大於或等於寬限天數")
        if min_months < 1:
            raise PawnDatabaseError("預設合約期數至少需為 1 個月")

        with self.db.transaction() as conn:
            before = dict(conn.execute("SELECT * FROM ShopSettings WHERE id = 1").fetchone())
            conn.execute(
                """
                UPDATE ShopSettings
                SET shop_name = ?,
                    max_monthly_interest_rate = ?,
                    max_storage_fee_rate = ?,
                    grace_days_free = ?,
                    half_month_threshold_days = ?,
                    min_pawn_months = ?,
                    forfeit_grace_days = ?,
                    updated_at = datetime('now', 'localtime')
                WHERE id = 1
                """,
                (shop_name, max_rate, max_storage, grace_days, half_days, min_months, forfeit_days),
            )
            after = dict(conn.execute("SELECT * FROM ShopSettings WHERE id = 1").fetchone())
            self.db._write_audit_log(
                conn,
                operator_name=operator_name,
                role="BOSS",
                action_type="UPDATE_SETTINGS",
                target_table="ShopSettings",
                target_id="1",
                before_data=before,
                after_data=after,
            )
            return after

    def get_transactions(self, start_date: str = "", end_date: str = "", tx_type: str = "", keyword: str = "") -> dict:
        with self.db.transaction() as conn:
            sql = """
                SELECT
                    tr.*,
                    t.ticket_no,
                    c.name AS customer_name,
                    c.national_id
                FROM Transactions tr
                JOIN PawnTickets t ON tr.ticket_id = t.ticket_id
                JOIN Customers c ON t.customer_id = c.customer_id
                WHERE 1=1
            """
            params = []
            if start_date:
                sql += " AND tr.tx_date >= ?"
                params.append(start_date)
            if end_date:
                sql += " AND tr.tx_date <= ?"
                params.append(end_date)
            if tx_type and tx_type != "ALL":
                sql += " AND tr.tx_type = ?"
                params.append(tx_type)
            if keyword.strip():
                kw = f"%{keyword.strip()}%"
                sql += " AND (tr.tx_no LIKE ? OR t.ticket_no LIKE ? OR c.name LIKE ? OR c.national_id LIKE ?)"
                params.extend([kw, kw, kw, kw])

            sql += " ORDER BY tr.tx_date DESC, tr.tx_id DESC"
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

            disburse_outflow = 0
            interest_income = 0
            storage_income = 0
            principal_inflow = 0
            net_cash_flow = 0

            for r in rows:
                if r["tx_type"] == "DISBURSE":
                    disburse_outflow += abs(r["cash_flow"])
                interest_income += r["interest_amount"]
                storage_income += r["storage_amount"]
                if r["principal_delta"] > 0:
                    principal_inflow += r["principal_delta"]
                net_cash_flow += r["cash_flow"]

            return {
                "ok": True,
                "summary": {
                    "disburse_outflow": disburse_outflow,
                    "interest_income": interest_income,
                    "storage_income": storage_income,
                    "principal_inflow": principal_inflow,
                    "net_cash_flow": net_cash_flow,
                    "count": len(rows),
                },
                "transactions": rows,
            }

    def get_dashboard(self, keyword: str = "") -> dict:
        today_str = date.today().isoformat()
        with self.db.transaction() as conn:
            settings = dict(conn.execute("SELECT * FROM ShopSettings WHERE id = 1").fetchone())

            summary = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN status = 'ACTIVE' THEN current_principal ELSE 0 END), 0) AS active_principal,
                    COUNT(CASE WHEN status = 'ACTIVE' THEN 1 END) AS active_count
                FROM PawnTickets
                """
            ).fetchone()

            cust_count = conn.execute("SELECT COUNT(*) AS cnt FROM Customers").fetchone()["cnt"]

            month_prefix = today_str[:7]
            income = conn.execute(
                """
                SELECT COALESCE(SUM(interest_amount + storage_amount), 0) AS month_revenue
                FROM Transactions
                WHERE tx_date LIKE ?
                """,
                (f"{month_prefix}%",),
            ).fetchone()

            sql = """
                SELECT
                    t.*,
                    c.name AS customer_name,
                    c.national_id,
                    c.phone,
                    c.risk_level,
                    GROUP_CONCAT(ci.item_name || ' (' || COALESCE(ci.identifier_no, ci.spec_desc, '') || ')', ' / ') AS items_summary
                FROM PawnTickets t
                JOIN Customers c ON t.customer_id = c.customer_id
                LEFT JOIN CollateralItems ci ON t.ticket_id = ci.ticket_id
                WHERE t.status = 'ACTIVE'
            """
            params = []
            if keyword.strip():
                kw = f"%{keyword.strip()}%"
                sql += " AND (t.ticket_no LIKE ? OR c.name LIKE ? OR c.national_id LIKE ? OR c.phone LIKE ? OR ci.identifier_no LIKE ?)"
                params.extend([kw, kw, kw, kw, kw])

            sql += " GROUP BY t.ticket_id ORDER BY t.due_date ASC"
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

            today_dt = date.today()
            for row in rows:
                due_dt = date.fromisoformat(row["due_date"])
                days_diff = (due_dt - today_dt).days
                row["days_to_due"] = days_diff
                if days_diff < 0:
                    row["alert_level"] = "DANGER"
                elif days_diff <= 7:
                    row["alert_level"] = "WARNING"
                else:
                    row["alert_level"] = "NORMAL"

            return {
                "settings": settings,
                "demo_quota": self.get_demo_quota(),
                "stats": {
                    "active_principal": summary["active_principal"],
                    "active_count": summary["active_count"],
                    "month_revenue": income["month_revenue"],
                    "customer_count": cust_count,
                },
                "tickets": rows,
            }

    def get_ticket_print_data(self, ticket_no: str) -> dict:
        with self.db.transaction() as conn:
            settings = dict(conn.execute("SELECT * FROM ShopSettings WHERE id = 1").fetchone())
            ticket = conn.execute(
                """
                SELECT t.*, c.name AS customer_name, c.national_id, c.phone, c.household_address
                FROM PawnTickets t
                JOIN Customers c ON t.customer_id = c.customer_id
                WHERE t.ticket_no = ?
                """,
                (ticket_no,),
            ).fetchone()
            if not ticket:
                raise PawnDatabaseError("找不到指定融資合約")

            items = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM CollateralItems WHERE ticket_id = ? ORDER BY item_id ASC",
                    (ticket["ticket_id"],),
                ).fetchall()
            ]
            return {"settings": settings, "ticket": dict(ticket), "items": items}

    def export_ledger_csv(self, operator_name: str, role: str) -> bytes:
        with self.db.transaction() as conn:
            rows = conn.execute(
                """
                SELECT
                    t.pawn_date AS 動撥日期,
                    t.ticket_no AS 合約編號,
                    c.name AS 客戶姓名,
                    c.national_id AS 身分證或統編,
                    c.phone AS 聯絡電話,
                    c.household_address AS 戶籍地址,
                    ci.category AS 擔保品類別,
                    ci.item_name AS 擔保品名稱,
                    ci.identifier_no AS 識別碼或車牌,
                    ci.spec_desc AS 規格與估值說明,
                    ci.storage_location AS 保管位置,
                    t.principal_amount AS 原始核貸金額,
                    t.current_principal AS 當前剩餘本金,
                    t.due_date AS 合約到期日,
                    t.status AS 合約狀態
                FROM PawnTickets t
                JOIN Customers c ON t.customer_id = c.customer_id
                LEFT JOIN CollateralItems ci ON t.ticket_id = ci.ticket_id
                WHERE t.status != 'VOID'
                ORDER BY t.pawn_date DESC, t.ticket_no DESC
                """
            ).fetchall()

            self.db._write_audit_log(
                conn,
                operator_name=operator_name,
                role=role,
                action_type="EXPORT_LEDGER_CSV",
                target_table="PawnTickets",
                target_id="ALL",
                before_data=None,
                after_data={"exported_rows": len(rows)},
            )

        output = io.StringIO()
        writer = csv.writer(output)
        headers = [
            "動撥日期", "合約編號", "客戶姓名", "身分證或統編", "聯絡電話",
            "戶籍地址", "擔保品類別", "擔保品名稱", "識別碼或車牌", "規格與估值說明",
            "保管位置", "原始核貸金額", "當前剩餘本金", "合約到期日", "合約狀態"
        ]
        writer.writerow(headers)
        for r in rows:
            writer.writerow([r[h] if r[h] is not None else "" for h in headers])

        return ("\ufeff" + output.getvalue()).encode("utf-8")

    def calculate_preview(self, ticket_no: str, settle_date_str: str, action: str, partial_pay: int = 0) -> dict:
        with self.db.transaction() as conn:
            settings = conn.execute("SELECT * FROM ShopSettings WHERE id = 1").fetchone()
            ticket = conn.execute("SELECT * FROM PawnTickets WHERE ticket_no = ?", (ticket_no,)).fetchone()
            if not ticket:
                raise PawnDatabaseError("找不到指定合約")

            start_dt = date.fromisoformat(ticket["last_interest_date"])
            target_dt = date.fromisoformat(settle_date_str)

            if target_dt <= start_dt:
                billing_months = 1.0
            else:
                diff = relativedelta(target_dt, start_dt)
                full_months = diff.years * 12 + diff.months
                anchor_dt = start_dt + relativedelta(months=full_months)
                extra_days = (target_dt - anchor_dt).days
                if full_months == 0:
                    billing_months = 1.0
                elif extra_days <= settings["grace_days_free"]:
                    billing_months = float(full_months)
                elif extra_days <= settings["half_month_threshold_days"]:
                    billing_months = float(full_months) + 0.5
                else:
                    billing_months = float(full_months) + 1.0

            principal = ticket["current_principal"]
            interest_fee = round(principal * ticket["interest_rate"] * billing_months)
            storage_fee = round(principal * ticket["storage_fee_rate"]) if ticket["storage_fee_paid"] == 0 else 0
            extend_months = max(1, math.floor(billing_months))
            new_due_dt = date.fromisoformat(ticket["due_date"]) + relativedelta(months=extend_months)

            if action == "EXTEND":
                total_payable = interest_fee + storage_fee
                remaining_principal = principal
            elif action == "PARTIAL":
                if partial_pay <= 0 or partial_pay >= principal:
                    raise PawnDatabaseError("部分償還本金必須大於 0 且小於當前剩餘本金")
                total_payable = interest_fee + storage_fee + partial_pay
                remaining_principal = principal - partial_pay
            elif action == "REDEEM":
                total_payable = principal + interest_fee + storage_fee
                remaining_principal = 0
                new_due_dt = None
            else:
                raise PawnDatabaseError("無效的結算類型")

            return {
                "ticket_no": ticket_no,
                "version": ticket["version"],
                "current_principal": principal,
                "billing_months": billing_months,
                "extend_months": extend_months,
                "interest_fee": interest_fee,
                "storage_fee": storage_fee,
                "total_payable": total_payable,
                "remaining_principal": remaining_principal,
                "new_due_date": new_due_dt.isoformat() if new_due_dt else "已全額清償結案",
            }

    def execute_settlement(self, payload: dict, operator_name: str, role: str) -> dict:
        ticket_no = payload["ticket_no"]
        action = payload["action"]
        settle_date_str = payload["settle_date"]
        partial_pay = int(payload.get("partial_pay", 0))
        expected_version = payload.get("version")

        preview = self.calculate_preview(ticket_no, settle_date_str, action, partial_pay)
        ver_to_check = int(expected_version) if expected_version is not None else preview["version"]

        stamp = datetime.now().strftime("%H%M%S%f")[:10]
        with self.db.transaction() as conn:
            ticket = conn.execute("SELECT * FROM PawnTickets WHERE ticket_no = ?", (ticket_no,)).fetchone()
            if not ticket or ticket["status"] != "ACTIVE":
                raise PawnDatabaseError("合約不存在或非執行中狀態")

            if ticket["version"] != ver_to_check:
                raise PawnDatabaseError("此合約剛剛已被其他人員更新，請關閉視窗重新載入後再結算")

            if action == "EXTEND":
                new_due = preview["new_due_date"]
                new_storage_paid = 1 if (ticket["storage_fee_paid"] == 1 or preview["storage_fee"] > 0) else 0
                cur = conn.execute(
                    """
                    UPDATE PawnTickets
                    SET last_interest_date = ?,
                        due_date = ?,
                        storage_fee_paid = ?,
                        version = version + 1
                    WHERE ticket_id = ? AND version = ?
                    """,
                    (settle_date_str, new_due, new_storage_paid, ticket["ticket_id"], ver_to_check),
                )
                if cur.rowcount == 0:
                    raise PawnDatabaseError("併發更新衝突，請重新整理後再試")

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
                        preview["interest_fee"],
                        preview["storage_fee"],
                        preview["total_payable"],
                        settle_date_str,
                        operator_name,
                        f"繳納 {preview['billing_months']} 期利息並展期",
                    ),
                )
                self.db._write_audit_log(
                    conn,
                    operator_name=operator_name,
                    role=role,
                    action_type="SETTLE_EXTEND",
                    target_table="PawnTickets",
                    target_id=ticket["ticket_id"],
                    before_data={"due_date": ticket["due_date"], "version": ver_to_check},
                    after_data={"due_date": new_due, "cash_flow": preview["total_payable"], "version": ver_to_check + 1},
                )
                return {"tx_no": tx_no, **preview}

            principal_paid = partial_pay if action == "PARTIAL" else ticket["current_principal"]
            new_principal = ticket["current_principal"] - principal_paid
            new_status = "ACTIVE" if action == "PARTIAL" else "REDEEMED"
            new_due = preview["new_due_date"] if action == "PARTIAL" else ticket["due_date"]
            tx_type = "PARTIAL_PAY" if action == "PARTIAL" else "REDEEM"

            cur = conn.execute(
                """
                UPDATE PawnTickets
                SET current_principal = ?,
                    last_interest_date = ?,
                    due_date = ?,
                    storage_fee_paid = 1,
                    status = ?,
                    version = version + 1
                WHERE ticket_id = ? AND version = ?
                """,
                (new_principal, settle_date_str, new_due, new_status, ticket["ticket_id"], ver_to_check),
            )
            if cur.rowcount == 0:
                raise PawnDatabaseError("併發更新衝突，請重新整理後再試")

            tx_no = f"TX-{ticket_no}-{stamp}"
            conn.execute(
                """
                INSERT INTO Transactions (
                    tx_no, ticket_id, tx_type, interest_amount, storage_amount,
                    principal_delta, cash_flow, tx_date, operator_name, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tx_no,
                    ticket["ticket_id"],
                    tx_type,
                    preview["interest_fee"],
                    preview["storage_fee"],
                    principal_paid,
                    preview["total_payable"],
                    settle_date_str,
                    operator_name,
                    "部分償還本金降息" if action == "PARTIAL" else "全額清償結案",
                ),
            )
            self.db._write_audit_log(
                conn,
                operator_name=operator_name,
                role=role,
                action_type=f"SETTLE_{tx_type}",
                target_table="PawnTickets",
                target_id=ticket["ticket_id"],
                before_data={"current_principal": ticket["current_principal"], "status": ticket["status"], "version": ver_to_check},
                after_data={"current_principal": new_principal, "status": new_status, "cash_flow": preview["total_payable"], "version": ver_to_check + 1},
            )
            return {"tx_no": tx_no, **preview}

    def update_customer_credit(self, customer_id: int, risk_level: str, credit_notes: str, operator_name: str, role: str) -> dict:
        if risk_level not in ("NORMAL", "WATCH", "BLACKLIST"):
            raise PawnDatabaseError("無效的徵信狀態")

        with self.db.transaction() as conn:
            cust = conn.execute("SELECT * FROM Customers WHERE customer_id = ?", (customer_id,)).fetchone()
            if not cust:
                raise PawnDatabaseError("找不到指定客戶")

            before_data = {
                "risk_level": cust["risk_level"],
                "credit_notes": cust["credit_notes"],
            }
            after_data = {
                "risk_level": risk_level,
                "credit_notes": credit_notes.strip(),
            }

            conn.execute(
                """
                UPDATE Customers
                SET risk_level = ?,
                    credit_notes = ?,
                    version = version + 1,
                    updated_at = datetime('now', 'localtime')
                WHERE customer_id = ?
                """,
                (after_data["risk_level"], after_data["credit_notes"], customer_id),
            )

            self.db._write_audit_log(
                conn,
                operator_name=operator_name,
                role=role,
                action_type="UPDATE_CUSTOMER_CREDIT",
                target_table="Customers",
                target_id=customer_id,
                before_data=before_data,
                after_data=after_data,
            )
            return {"customer_id": customer_id, **after_data}


db_file = runtime_dir() / "pawn_shop_demo.db"
backup_dir = runtime_dir() / "backups"
db_instance = PawnSystemDB(db_path=str(db_file), schema_path=str(resource_path("schema_pro.sql")))
auth_manager = AuthAndLicenseManager(db_path=str(db_file))
backup_manager = DatabaseBackupManager(db_path=db_file, backup_dir=backup_dir, interval_hours=6, keep_days=30)
service = WealthManagementService(db_instance)
visit_tracker = UnifiedVisitTracker(db_instance)


class WealthHTTPHandler(BaseHTTPRequestHandler):
    def _send_json(self, data: dict, status: int = 200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode("utf-8") if length > 0 else "{}"
        return json.loads(raw)

    def _get_token(self) -> str:
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Bearer "):
            return auth_header[7:].strip()
        qs = parse_qs(urlparse(self.path).query)
        return qs.get("token", [""])[0]

    def _check_auth(self, allowed_roles=None) -> dict:
        lic = auth_manager.verify_license()
        if not lic["is_valid"]:
            raise AuthError(f"軟體授權已於 {lic['expires_at']} 到期，請聯繫系統商更新授權")
        return auth_manager.require_auth(self._get_token(), allowed_roles=allowed_roles)

    def do_GET(self):
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        if parsed.path == "/":
            html = resource_path("index.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if parsed.path == "/api/visits":
            inc = qs.get("inc", ["1"])[0] != "0"
            stats = visit_tracker.record_and_get(increment=inc)
            self._send_json({"ok": True, **stats})
            return

        if parsed.path == "/api/license_status":
            self._send_json({
                "ok": True,
                "license": auth_manager.verify_license(),
                "demo_quota": service.get_demo_quota(),
                "visit_stats": visit_tracker.record_and_get(increment=False),
            })
            return

        try:
            session = self._check_auth()
            if parsed.path == "/api/dashboard":
                kw = qs.get("q", [""])[0]
                data = service.get_dashboard(kw)
                data["user"] = {"username": session["username"], "display_name": session["display_name"], "role": session["role"]}
                data["visit_stats"] = visit_tracker.record_and_get(increment=False)
                self._send_json(data)
            elif parsed.path == "/api/settings":
                self._send_json({"ok": True, "settings": service.get_settings()})
            elif parsed.path == "/api/transactions":
                self._send_json(
                    service.get_transactions(
                        start_date=qs.get("start_date", [""])[0],
                        end_date=qs.get("end_date", [""])[0],
                        tx_type=qs.get("tx_type", ["ALL"])[0],
                        keyword=qs.get("q", [""])[0],
                    )
                )
            elif parsed.path == "/api/ticket_print":
                tno = qs.get("ticket_no", [""])[0]
                data = service.get_ticket_print_data(tno)
                self._send_json({"ok": True, **data})
            elif parsed.path == "/api/export/ledger_csv":
                csv_bytes = service.export_ledger_csv(session["display_name"], session["role"])
                filename = f"wealth_demo_ledger_{date.today().isoformat()}.csv"
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
                self.send_header("Content-Length", str(len(csv_bytes)))
                self.end_headers()
                self.wfile.write(csv_bytes)
            elif parsed.path == "/api/customers":
                kw = qs.get("q", [""])[0].strip()
                with db_instance.transaction() as conn:
                    sql = """
                        SELECT
                            c.*,
                            COUNT(t.ticket_id) AS total_tickets,
                            COALESCE(SUM(CASE WHEN t.status = 'ACTIVE' THEN t.current_principal ELSE 0 END), 0) AS active_principal
                        FROM Customers c
                        LEFT JOIN PawnTickets t ON c.customer_id = t.customer_id
                    """
                    params = []
                    if kw:
                        like_kw = f"%{kw}%"
                        sql += " WHERE c.name LIKE ? OR c.national_id LIKE ? OR c.phone LIKE ?"
                        params.extend([like_kw, like_kw, like_kw])
                    sql += " GROUP BY c.customer_id ORDER BY c.updated_at DESC"
                    rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
                self._send_json({"ok": True, "customers": rows})
            elif parsed.path == "/api/customer_detail":
                cid = qs.get("id", [""])[0]
                with db_instance.transaction() as conn:
                    cust = conn.execute("SELECT * FROM Customers WHERE customer_id = ?", (cid,)).fetchone()
                    if not cust:
                        self._send_json({"ok": False, "error": "找不到客戶"}, 404)
                        return
                    tickets = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM PawnTickets WHERE customer_id = ? ORDER BY created_at DESC",
                            (cid,),
                        ).fetchall()
                    ]
                self._send_json({"ok": True, "customer": dict(cust), "tickets": tickets})
            elif parsed.path == "/api/users":
                self._check_auth(allowed_roles=("BOSS",))
                self._send_json({"ok": True, "users": auth_manager.list_users()})
            elif parsed.path == "/api/backups":
                self._check_auth(allowed_roles=("BOSS",))
                self._send_json({"ok": True, "backups": backup_manager.list_backups()})
            else:
                self._send_json({"error": "Not Found"}, 404)
        except (AuthError, PawnDatabaseError, sqlite3.IntegrityError, ValueError) as exc:
            self._send_json({"ok": False, "error": str(exc)}, 401 if isinstance(exc, AuthError) else 400)

    def do_POST(self):
        parsed = urlparse(self.path)
        try:
            payload = self._read_json()

            if parsed.path == "/api/login":
                lic = auth_manager.verify_license()
                if not lic["is_valid"]:
                    raise AuthError(f"軟體授權已於 {lic['expires_at']} 到期，請聯繫系統商更新授權")
                info = auth_manager.login(payload.get("username", ""), payload.get("password", ""))
                self._send_json({
                    "ok": True,
                    "user": info,
                    "license": lic,
                    "demo_quota": service.get_demo_quota(),
                    "visit_stats": visit_tracker.record_and_get(increment=False),
                })
                return

            session = self._check_auth()
            op_name = session["display_name"]
            op_role = session["role"]

            if parsed.path == "/api/logout":
                auth_manager.logout(self._get_token())
                self._send_json({"ok": True})

            elif parsed.path == "/api/customers":
                self._check_auth(allowed_roles=("BOSS", "STAFF"))
                if not payload.get("national_id", "").strip() or not payload.get("name", "").strip() or not payload.get("phone", "").strip():
                    raise PawnDatabaseError("身分證字號/統編、客戶姓名與聯絡電話為必填")
                cid = db_instance.upsert_customer(
                    national_id=payload["national_id"],
                    name=payload["name"],
                    phone=payload["phone"],
                    secondary_phone=payload.get("secondary_phone", ""),
                    household_address=payload.get("address", ""),
                    risk_level=payload.get("risk_level", "NORMAL"),
                    credit_notes=payload.get("credit_notes", ""),
                    operator_name=op_name,
                    role=op_role,
                )
                self._send_json({"ok": True, "customer_id": cid})

            elif parsed.path == "/api/tickets":
                self._check_auth(allowed_roles=("BOSS", "STAFF"))
                service.check_demo_limit()
                db_instance.upsert_customer(
                    national_id=payload["national_id"],
                    name=payload["name"],
                    phone=payload["phone"],
                    household_address=payload.get("address", ""),
                    operator_name=op_name,
                    role=op_role,
                )
                result = db_instance.create_pawn_ticket(
                    ticket_no=payload["ticket_no"],
                    national_id=payload["national_id"],
                    principal_amount=int(payload["principal_amount"]),
                    interest_rate=float(payload["interest_rate"]) / 100.0,
                    storage_fee_rate=float(payload["storage_fee_rate"]) / 100.0,
                    pawn_date_str=payload["pawn_date"],
                    collateral_items=[
                        {
                            "category": payload["category"],
                            "item_name": payload["item_name"],
                            "identifier_no": payload.get("identifier_no", ""),
                            "spec_desc": payload.get("spec_desc", ""),
                            "storage_location": payload.get("storage_location", ""),
                        }
                    ],
                    operator_name=op_name,
                    role=op_role,
                )
                self._send_json({"ok": True, "data": result, "demo_quota": service.get_demo_quota()})

            elif parsed.path == "/api/demo/reset":
                self._check_auth(allowed_roles=("BOSS",))
                quota = service.reset_demo_data(operator_name=op_name, role=op_role)
                self._send_json({"ok": True, "demo_quota": quota})

            elif parsed.path == "/api/settle/preview":
                res = service.calculate_preview(
                    ticket_no=payload["ticket_no"],
                    settle_date_str=payload["settle_date"],
                    action=payload["action"],
                    partial_pay=int(payload.get("partial_pay", 0)),
                )
                self._send_json({"ok": True, "data": res})

            elif parsed.path == "/api/settle/confirm":
                self._check_auth(allowed_roles=("BOSS", "STAFF"))
                res = service.execute_settlement(payload, operator_name=op_name, role=op_role)
                self._send_json({"ok": True, "data": res})

            elif parsed.path == "/api/customer_update":
                self._check_auth(allowed_roles=("BOSS", "STAFF"))
                res = service.update_customer_credit(
                    customer_id=int(payload["customer_id"]),
                    risk_level=payload["risk_level"],
                    credit_notes=payload.get("credit_notes", ""),
                    operator_name=op_name,
                    role=op_role,
                )
                self._send_json({"ok": True, "data": res})

            elif parsed.path == "/api/settings":
                self._check_auth(allowed_roles=("BOSS",))
                res = service.update_settings(payload=payload, operator_name=op_name)
                self._send_json({"ok": True, "settings": res})

            elif parsed.path == "/api/users/create":
                self._check_auth(allowed_roles=("BOSS",))
                uid = auth_manager.create_user(
                    username=payload.get("username", ""),
                    display_name=payload.get("display_name", ""),
                    password=payload.get("password", ""),
                    role=payload.get("role", "STAFF"),
                )
                self._send_json({"ok": True, "user_id": uid})

            elif parsed.path == "/api/users/toggle":
                self._check_auth(allowed_roles=("BOSS",))
                auth_manager.toggle_user_status(
                    target_user_id=int(payload["user_id"]),
                    is_active=int(payload["is_active"]),
                    new_password=payload.get("new_password") or None,
                )
                self._send_json({"ok": True})

            elif parsed.path == "/api/backups/run":
                self._check_auth(allowed_roles=("BOSS",))
                info = backup_manager.create_backup(reason="MANUAL")
                with db_instance.transaction() as conn:
                    db_instance._write_audit_log(
                        conn,
                        operator_name=op_name,
                        role=op_role,
                        action_type="MANUAL_BACKUP",
                        target_table="Database",
                        target_id=info["filename"],
                        before_data=None,
                        after_data=info,
                    )
                self._send_json({"ok": True, "backup": info})

            else:
                self._send_json({"error": "Not Found"}, 404)
        except (AuthError, PawnDatabaseError, sqlite3.IntegrityError, ValueError) as exc:
            self._send_json({"ok": False, "error": str(exc)}, 401 if isinstance(exc, AuthError) else 400)


if __name__ == "__main__":
    backup_manager.start_auto_backup()
    port = int(os.environ.get("PORT", "8765"))
    server = ThreadingHTTPServer(("0.0.0.0", port), WealthHTTPHandler)
    print(f"民間財富管理系統（客戶體驗版，上限 {DEMO_MAX_TICKETS} 筆合約）已啟動：http://127.0.0.1:{port}")
    if "PORT" not in os.environ:
        webbrowser.open(f"http://127.0.0.1:{port}")
    server.serve_forever()