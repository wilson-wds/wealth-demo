import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path


class DatabaseBackupManager:
    def __init__(self, db_path: Path, backup_dir: Path, interval_hours: int = 6, keep_days: int = 30):
        self.db_path = Path(db_path)
        self.backup_dir = Path(backup_dir)
        self.interval_hours = max(1, int(interval_hours))
        self.keep_days = max(1, int(keep_days))
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread = None

    def create_backup(self, reason: str = "MANUAL") -> dict:
        with self._lock:
            if not self.db_path.exists():
                raise FileNotFoundError(f"找不到主資料庫檔案：{self.db_path}")

            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            safe_reason = "".join(c for c in reason if c.isalnum() or c in ("_", "-")) or "AUTO"
            target_file = self.backup_dir / f"wealth_backup_{stamp}_{safe_reason}.db"

            src_conn = sqlite3.connect(str(self.db_path), timeout=10)
            dst_conn = sqlite3.connect(str(target_file))
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()

            self._cleanup_old_backups()
            size_kb = round(target_file.stat().st_size / 1024, 1)
            return {
                "filename": target_file.name,
                "path": str(target_file),
                "size_kb": size_kb,
                "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }

    def _cleanup_old_backups(self) -> None:
        cutoff = datetime.now() - timedelta(days=self.keep_days)
        for f in self.backup_dir.glob("wealth_backup_*.db"):
            try:
                mtime = datetime.fromtimestamp(f.stat().st_mtime)
                if mtime < cutoff:
                    f.unlink()
            except OSError:
                pass

    def list_backups(self) -> list[dict]:
        files = sorted(self.backup_dir.glob("wealth_backup_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        result = []
        for f in files[:20]:
            stat = f.stat()
            result.append({
                "filename": f.name,
                "size_kb": round(stat.st_size / 1024, 1),
                "modified_at": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            })
        return result

    def start_auto_backup(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()

        def _worker():
            if not self._stop_event.wait(30):
                try:
                    self.create_backup(reason="AUTO")
                except Exception as exc:
                    print(f"[自動備份提醒] 首次自動備份失敗：{exc}")

            while not self._stop_event.wait(self.interval_hours * 3600):
                try:
                    self.create_backup(reason="AUTO")
                except Exception as exc:
                    print(f"[自動備份提醒] 定時備份失敗：{exc}")

        self._thread = threading.Thread(target=_worker, daemon=True)
        self._thread.start()

    def stop_auto_backup(self) -> None:
        self._stop_event.set()
