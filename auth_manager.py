import hashlib
import hmac
import platform
import secrets
import sqlite3
import uuid
from datetime import datetime, timedelta
from typing import Optional


class AuthError(Exception):
    """登入驗證或授權例外"""


def hash_password(password: str, salt: Optional[str] = None) -> str:
    if not password or len(password) < 4:
        raise AuthError("密碼長度至少需 4 個字元")
    actual_salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), actual_salt.encode("utf-8"), 120_000)
    return f"{actual_salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt, hex_digest = stored_hash.split("$", 1)
        candidate = hash_password(password, salt)
        return hmac.compare_digest(candidate, f"{salt}${hex_digest}")
    except Exception:
        return False


def get_machine_fingerprint() -> str:
    raw = f"{platform.node()}-{platform.machine()}-{uuid.getnode()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16].upper()


class AuthAndLicenseManager:
    def __init__(self, db_path: str, secret_salt: str = "WELL_STUDIO_WEALTH_2026"):
        self.db_path = db_path
        self.secret_salt = secret_salt
        self._sessions: dict[str, dict] = {}
        self._ensure_default_admin()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    def _ensure_default_admin(self) -> None:
        with self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) AS cnt FROM Users").fetchone()["cnt"]
            if count == 0:
                conn.execute(
                    """
                    INSERT INTO Users (username, display_name, password_hash, role, is_active)
                    VALUES (?, ?, ?, 'BOSS', 1)
                    """,
                    ("admin", "系統主管", hash_password("1234")),
                )
            conn.commit()

    def generate_license_key(self, licensee_name: str, machine_fp: str, expires_at: str) -> str:
        msg = f"{licensee_name}|{machine_fp}|{expires_at}".encode("utf-8")
        sig = hmac.new(self.secret_salt.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:20].upper()
        return f"WL-{sig[:5]}-{sig[5:10]}-{sig[10:15]}-{sig[15:20]}"

    def verify_license(self) -> dict:
        with self._connect() as conn:
            lic = dict(conn.execute("SELECT * FROM LicenseInfo WHERE id = 1").fetchone())
        current_fp = get_machine_fingerprint()
        today_str = datetime.now().strftime("%Y-%m-%d")
        is_expired = today_str > lic["expires_at"]
        return {
            "licensee_name": lic["licensee_name"],
            "machine_fingerprint": current_fp,
            "expires_at": lic["expires_at"],
            "max_users": lic["max_users"],
            "is_valid": not is_expired,
        }

    def login(self, username: str, password: str) -> dict:
        username = username.strip()
        with self._connect() as conn:
            user = conn.execute("SELECT * FROM Users WHERE username = ?", (username,)).fetchone()
            if not user:
                raise AuthError("帳號或密碼錯誤")
            if user["is_active"] != 1:
                raise AuthError("此帳號已被停用，請聯繫主管")
            if not verify_password(password, user["password_hash"]):
                raise AuthError("帳號或密碼錯誤")

            conn.execute(
                "UPDATE Users SET last_login_at = datetime('now', 'localtime') WHERE user_id = ?",
                (user["user_id"],),
            )
            conn.commit()

        token = secrets.token_urlsafe(32)
        session_info = {
            "token": token,
            "user_id": user["user_id"],
            "username": user["username"],
            "display_name": user["display_name"],
            "role": user["role"],
            "expires_at": datetime.now() + timedelta(hours=12),
        }
        self._sessions[token] = session_info
        return {
            "token": token,
            "username": user["username"],
            "display_name": user["display_name"],
            "role": user["role"],
        }

    def logout(self, token: str) -> None:
        self._sessions.pop(token, None)

    def require_auth(self, token: Optional[str], allowed_roles: Optional[tuple[str, ...]] = None) -> dict:
        if not token or token not in self._sessions:
            raise AuthError("尚未登入或登入已逾時，請重新登入")
        session = self._sessions[token]
        if datetime.now() > session["expires_at"]:
            self._sessions.pop(token, None)
            raise AuthError("登入憑證已過期，請重新登入")
        if allowed_roles and session["role"] not in allowed_roles:
            raise AuthError("權限不足，無法執行此操作")
        return session

    def list_users(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT user_id, username, display_name, role, is_active, last_login_at, created_at FROM Users ORDER BY user_id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def create_user(self, username: str, display_name: str, password: str, role: str) -> int:
        if role not in ("BOSS", "STAFF", "ACCOUNTANT"):
            raise AuthError("無效的角色權限")
        username = username.strip()
        display_name = display_name.strip()
        if not username or not display_name:
            raise AuthError("帳號與顯示姓名不可為空")
        pw_hash = hash_password(password)
        with self._connect() as conn:
            lic = conn.execute("SELECT max_users FROM LicenseInfo WHERE id = 1").fetchone()
            active_count = conn.execute("SELECT COUNT(*) AS cnt FROM Users WHERE is_active = 1").fetchone()["cnt"]
            if active_count >= lic["max_users"]:
                raise AuthError(f"已達授權人數上限（{lic['max_users']} 人），請升級授權")
            try:
                cur = conn.execute(
                    """
                    INSERT INTO Users (username, display_name, password_hash, role, is_active)
                    VALUES (?, ?, ?, ?, 1)
                    """,
                    (username, display_name, pw_hash, role),
                )
                conn.commit()
                return cur.lastrowid
            except sqlite3.IntegrityError:
                raise AuthError(f"登入帳號 '{username}' 已存在")

    def toggle_user_status(self, target_user_id: int, is_active: int, new_password: Optional[str] = None) -> None:
        with self._connect() as conn:
            if new_password:
                conn.execute(
                    "UPDATE Users SET is_active = ?, password_hash = ? WHERE user_id = ?",
                    (is_active, hash_password(new_password), target_user_id),
                )
            else:
                conn.execute(
                    "UPDATE Users SET is_active = ? WHERE user_id = ?",
                    (is_active, target_user_id),
                )
            conn.commit()
