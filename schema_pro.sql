PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

-- 1. 軟體授權資訊表（商業買斷/授權控制）
CREATE TABLE IF NOT EXISTS LicenseInfo (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    licensee_name TEXT NOT NULL DEFAULT '未授權測試版',
    machine_fingerprint TEXT,
    license_key TEXT,
    max_users INTEGER NOT NULL DEFAULT 5,
    expires_at TEXT NOT NULL DEFAULT '2099-12-31',
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

INSERT OR IGNORE INTO LicenseInfo (id, licensee_name) VALUES (1, '客戶公開體驗版（上限 5 筆合約）');

-- 2. 多使用者帳號與角色權限表
CREATE TABLE IF NOT EXISTS Users (
    user_id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'STAFF'
        CHECK (role IN ('BOSS', 'STAFF', 'ACCOUNTANT')),
    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
    last_login_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- 3. 營運與計息規則設定表
CREATE TABLE IF NOT EXISTS ShopSettings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    shop_name TEXT NOT NULL DEFAULT '民間財富管理系統',
    max_monthly_interest_rate REAL NOT NULL DEFAULT 0.025,
    max_storage_fee_rate REAL NOT NULL DEFAULT 0.05,
    grace_days_free INTEGER NOT NULL DEFAULT 3,
    half_month_threshold_days INTEGER NOT NULL DEFAULT 15,
    min_pawn_months INTEGER NOT NULL DEFAULT 3,
    forfeit_grace_days INTEGER NOT NULL DEFAULT 5,
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

INSERT OR IGNORE INTO ShopSettings (id, shop_name) VALUES (1, '民間財富管理系統（體驗版）');

-- 4. 客戶徵信與基本資料表（含樂觀鎖 version）
CREATE TABLE IF NOT EXISTS Customers (
    customer_id INTEGER PRIMARY KEY AUTOINCREMENT,
    national_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    phone TEXT NOT NULL,
    secondary_phone TEXT,
    household_address TEXT,
    mailing_address TEXT,
    risk_level TEXT NOT NULL DEFAULT 'NORMAL'
        CHECK (risk_level IN ('NORMAL', 'WATCH', 'BLACKLIST')),
    credit_notes TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

-- 5. 融資/質押合約主表（含樂觀鎖 version）
CREATE TABLE IF NOT EXISTS PawnTickets (
    ticket_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_no TEXT NOT NULL UNIQUE,
    customer_id INTEGER NOT NULL,
    principal_amount INTEGER NOT NULL CHECK (principal_amount > 0),
    current_principal INTEGER NOT NULL CHECK (current_principal >= 0),
    interest_rate REAL NOT NULL CHECK (interest_rate >= 0),
    storage_fee_rate REAL NOT NULL CHECK (storage_fee_rate >= 0),
    storage_fee_paid INTEGER NOT NULL DEFAULT 0 CHECK (storage_fee_paid IN (0, 1)),
    pawn_date TEXT NOT NULL,
    last_interest_date TEXT NOT NULL,
    due_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ACTIVE'
        CHECK (status IN ('ACTIVE', 'REDEEMED', 'FORFEITED', 'VOID')),
    remark TEXT,
    created_by TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    FOREIGN KEY (customer_id) REFERENCES Customers(customer_id)
);

-- 6. 擔保品明細表
CREATE TABLE IF NOT EXISTS CollateralItems (
    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL,
    category TEXT NOT NULL
        CHECK (category IN ('GOLD', 'JEWELRY', 'WATCH', 'CAR', 'MOTORCYCLE', '3C', 'OTHER')),
    item_name TEXT NOT NULL,
    identifier_no TEXT,
    spec_desc TEXT,
    storage_location TEXT,
    photo_paths_json TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    FOREIGN KEY (ticket_id) REFERENCES PawnTickets(ticket_id)
);

-- 7. 帳務交易流水表
CREATE TABLE IF NOT EXISTS Transactions (
    tx_id INTEGER PRIMARY KEY AUTOINCREMENT,
    tx_no TEXT NOT NULL UNIQUE,
    ticket_id INTEGER NOT NULL,
    tx_type TEXT NOT NULL
        CHECK (tx_type IN ('DISBURSE', 'INTEREST', 'PARTIAL_PAY', 'REDEEM', 'FORFEIT_SALE')),
    interest_amount INTEGER NOT NULL DEFAULT 0,
    storage_amount INTEGER NOT NULL DEFAULT 0,
    principal_delta INTEGER NOT NULL DEFAULT 0,
    cash_flow INTEGER NOT NULL,
    tx_date TEXT NOT NULL,
    operator_name TEXT NOT NULL,
    note TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    FOREIGN KEY (ticket_id) REFERENCES PawnTickets(ticket_id)
);

-- 8. 系統操作稽核日誌
CREATE TABLE IF NOT EXISTS AuditLogs (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    operator_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('BOSS', 'STAFF', 'ACCOUNTANT', 'SYSTEM')),
    action_type TEXT NOT NULL,
    target_table TEXT NOT NULL,
    target_id TEXT NOT NULL,
    before_json TEXT,
    after_json TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_users_username ON Users(username);
CREATE INDEX IF NOT EXISTS idx_customers_national_id ON Customers(national_id);
CREATE INDEX IF NOT EXISTS idx_tickets_status_due ON PawnTickets(status, due_date);
CREATE INDEX IF NOT EXISTS idx_tx_ticket_date ON Transactions(ticket_id, tx_date);
