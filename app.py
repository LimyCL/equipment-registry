from __future__ import annotations

import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from http.cookies import SimpleCookie
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import RLock
from urllib.parse import parse_qs, unquote, urlparse


BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
DATA_DIR = Path(os.environ.get("APP_DATA_DIR", BASE_DIR / "data"))
UPLOAD_DIR = Path(os.environ.get("APP_UPLOAD_DIR", BASE_DIR / "uploads"))
DB_PATH = Path(os.environ.get("APP_DB_PATH", DATA_DIR / "equipment_registry.sqlite3"))
PORT = int(os.environ.get("PORT", "8080"))
MAX_JSON_BYTES = int(os.environ.get("MAX_JSON_BYTES", str(25 * 1024 * 1024)))
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_BYTES", str(10 * 1024 * 1024)))
SESSION_TTL_SECONDS = int(os.environ.get("APP_SESSION_TTL_SECONDS", str(8 * 60 * 60)))
BOOTSTRAP_ADMIN_USERNAME = os.environ.get("APP_BOOTSTRAP_ADMIN_USERNAME", "admin").strip()
BOOTSTRAP_ADMIN_PASSWORD = os.environ.get("APP_BOOTSTRAP_ADMIN_PASSWORD", "")
COOKIE_SECURE = os.environ.get("APP_COOKIE_SECURE", "1") != "0"
COOKIE_PATH = os.environ.get("APP_COOKIE_PATH", "/")
ALLOWED_UPLOAD_EXTENSIONS = {
    item.strip().lower()
    for item in os.environ.get(
        "ALLOWED_UPLOAD_EXTENSIONS",
        ".pdf,.png,.jpg,.jpeg,.webp,.doc,.docx,.xls,.xlsx,.txt,.csv",
    ).split(",")
    if item.strip()
}

SESSION_LOCK = RLock()
EQUIPMENT_LOCK = RLock()
SESSIONS: dict[str, dict[str, object]] = {}
USER_ROLES = {"admin", "operator"}


EQUIPMENT_FIELDS = [
    "parent_equipment_id",
    "code",
    "asset_number",
    "name",
    "category",
    "status",
    "location",
    "owner",
    "manufacturer",
    "supplier_contact",
    "model",
    "serial_number",
    "voltage",
    "current",
    "power",
    "purchase_date",
    "warranty_months",
    "warranty_until",
    "purchase_channel",
    "notes",
]

ENTRY_FIELDS = [
    "equipment_id",
    "maintenance_plan_id",
    "type",
    "title",
    "content",
    "severity",
    "status",
    "event_date",
]

MAINTENANCE_PLAN_FIELDS = [
    "equipment_id",
    "title",
    "cycle_days",
    "next_due_date",
    "reminder_days",
    "owner",
    "content",
    "active",
    "last_completed_date",
]


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def iso_from_timestamp(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).replace(microsecond=0).isoformat()


def db(path: Path | None = None) -> sqlite3.Connection:
    target = path or DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    return conn


def load_json(value: str | None, fallback):
    if not value:
        return fallback
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return fallback


def dump_json(value) -> str:
    return json.dumps(value if value is not None else [], ensure_ascii=False)


def clean_text(value, default: str = "") -> str:
    if value is None:
        return default
    return str(value).strip()


def password_hash(password: str, salt: bytes | None = None) -> tuple[str, str]:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1)
    return salt.hex(), digest.hex()


def verify_password(password: str, salt_hex: str, digest_hex: str) -> bool:
    try:
        salt = bytes.fromhex(salt_hex)
        _, expected = password_hash(password, salt)
        return hmac.compare_digest(expected, digest_hex)
    except (TypeError, ValueError):
        return False


def create_user(conn: sqlite3.Connection, username: str, password: str, role: str) -> None:
    username = clean_text(username)
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,64}", username):
        raise ValueError("账号必须是 3-64 位字母、数字或 . _ -")
    if len(password) < 6:
        raise ValueError("密码至少需要 6 位")
    if role not in USER_ROLES:
        raise ValueError("角色必须是 admin 或 operator")
    salt, digest = password_hash(password)
    now = utc_now()
    conn.execute(
        """
        INSERT INTO users (id, username, password_salt, password_hash, role, active, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 1, ?, ?)
        """,
        (str(uuid.uuid4()), username, salt, digest, role, now, now),
    )


def ensure_bootstrap_admin(conn: sqlite3.Connection) -> None:
    total = conn.execute("SELECT COUNT(*) AS total FROM users").fetchone()["total"]
    if total:
        return
    if not BOOTSTRAP_ADMIN_PASSWORD:
        raise RuntimeError("请先设置 APP_BOOTSTRAP_ADMIN_PASSWORD，再启动系统。")
    create_user(conn, BOOTSTRAP_ADMIN_USERNAME or "admin", BOOTSTRAP_ADMIN_PASSWORD, "admin")


def normalize_tags(value) -> list[str]:
    if isinstance(value, list):
        source = value
    elif isinstance(value, str):
        source = re.split(r"[,，\n]", value)
    else:
        source = []

    tags: list[str] = []
    for item in source:
        text = clean_text(item)
        if text and text not in tags:
            tags.append(text)
    return tags


def normalize_mapping(value) -> dict:
    if isinstance(value, dict):
        return {clean_text(k): v for k, v in value.items() if clean_text(k)}
    return {}


def normalize_attachments(value) -> list[dict]:
    if not isinstance(value, list):
        return []
    cleaned = []
    for item in value:
        if not isinstance(item, dict):
            continue
        filename = clean_text(item.get("filename") or item.get("name"))
        url = clean_text(item.get("url"))
        if not filename and not url:
            continue
        cleaned.append(
            {
                "id": clean_text(item.get("id"), str(uuid.uuid4())),
                "filename": filename or url,
                "url": url,
                "content_type": clean_text(item.get("content_type")),
                "size": int(item.get("size") or 0),
                "uploaded_at": clean_text(item.get("uploaded_at"), utc_now()),
            }
        )
    return cleaned


def equipment_from_row(row: sqlite3.Row) -> dict:
    item = {field: row[field] for field in EQUIPMENT_FIELDS}
    item.update(
        {
            "id": row["id"],
            "tags": load_json(row["tags"], []),
            "custom_fields": load_json(row["custom_fields"], {}),
            "attachments": load_json(row["attachments"], []),
            "manual_pinned": bool(row["manual_pinned"]),
            "manual_pinned_at": row["manual_pinned_at"] or "",
            "sort_order": int(row["sort_order"] or 0),
            "created_at": row["created_at"],
            "created_by": row["created_by"],
            "updated_at": row["updated_at"],
            "updated_by": row["updated_by"],
        }
    )
    return item


def entry_from_row(row: sqlite3.Row) -> dict:
    item = {field: row[field] for field in ENTRY_FIELDS}
    item.update(
        {
            "id": row["id"],
            "tags": load_json(row["tags"], []),
            "custom_fields": load_json(row["custom_fields"], {}),
            "attachments": load_json(row["attachments"], []),
            "created_at": row["created_at"],
            "created_by": row["created_by"],
            "updated_at": row["updated_at"],
            "updated_by": row["updated_by"],
        }
    )
    return item


def maintenance_plan_from_row(row: sqlite3.Row) -> dict:
    item = {field: row[field] for field in MAINTENANCE_PLAN_FIELDS}
    item.update(
        {
            "id": row["id"],
            "cycle_days": int(row["cycle_days"] or 0),
            "reminder_days": int(row["reminder_days"] or 0),
            "active": bool(row["active"]),
            "created_at": row["created_at"],
            "created_by": row["created_by"],
            "updated_at": row["updated_at"],
            "updated_by": row["updated_by"],
        }
    )
    return item


def normalized_date(value, field_name: str, required: bool = False) -> str:
    cleaned = clean_text(value)
    if not cleaned:
        if required:
            raise ValueError(f"{field_name}不能为空")
        return ""
    try:
        return date.fromisoformat(cleaned).isoformat()
    except ValueError as exc:
        raise ValueError(f"{field_name}格式无效") from exc


def bounded_int(value, field_name: str, minimum: int, maximum: int, default: int) -> int:
    if value in (None, ""):
        return default
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name}必须是整数") from exc
    if result < minimum or result > maximum:
        raise ValueError(f"{field_name}必须在 {minimum} 到 {maximum} 之间")
    return result


def maintenance_summary(plans: list[dict]) -> dict | None:
    active_plans = [plan for plan in plans if plan.get("active") and plan.get("next_due_date")]
    if not active_plans:
        return None
    today = date.today()
    active_plans.sort(key=lambda plan: plan["next_due_date"])
    next_plan = active_plans[0]
    days_remaining = (date.fromisoformat(next_plan["next_due_date"]) - today).days
    reminder_days = int(next_plan.get("reminder_days") or 0)
    if days_remaining < 0:
        status = "overdue"
    elif days_remaining <= reminder_days:
        status = "due_soon"
    else:
        status = "scheduled"
    return {
        "status": status,
        "plan_id": next_plan["id"],
        "title": next_plan["title"],
        "next_due_date": next_plan["next_due_date"],
        "days_remaining": days_remaining,
        "active_count": len(active_plans),
    }


def ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS equipment (
            id TEXT PRIMARY KEY,
            parent_equipment_id TEXT,
            code TEXT,
            asset_number TEXT,
            name TEXT NOT NULL,
            category TEXT,
            location TEXT,
            owner TEXT,
            status TEXT,
            manufacturer TEXT,
            supplier_contact TEXT,
            model TEXT,
            serial_number TEXT,
            voltage TEXT,
            current TEXT,
            power TEXT,
            purchase_date TEXT,
            warranty_months TEXT,
            warranty_until TEXT,
            purchase_channel TEXT,
            notes TEXT,
            tags TEXT NOT NULL DEFAULT '[]',
            custom_fields TEXT NOT NULL DEFAULT '{}',
            attachments TEXT NOT NULL DEFAULT '[]',
            manual_pinned INTEGER NOT NULL DEFAULT 0,
            manual_pinned_at TEXT,
            sort_order INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL DEFAULT ''
        )
        """
    )
    ensure_column(conn, "equipment", "supplier_contact", "TEXT")
    ensure_column(conn, "equipment", "purchase_channel", "TEXT")
    ensure_column(conn, "equipment", "asset_number", "TEXT")
    ensure_column(conn, "equipment", "voltage", "TEXT")
    ensure_column(conn, "equipment", "current", "TEXT")
    ensure_column(conn, "equipment", "power", "TEXT")
    ensure_column(conn, "equipment", "warranty_months", "TEXT")
    ensure_column(conn, "equipment", "created_by", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "equipment", "updated_by", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "equipment", "parent_equipment_id", "TEXT")
    ensure_column(conn, "equipment", "manual_pinned", "INTEGER NOT NULL DEFAULT 0")
    ensure_column(conn, "equipment", "manual_pinned_at", "TEXT")
    ensure_column(conn, "equipment", "sort_order", "INTEGER NOT NULL DEFAULT 0")
    unpositioned = conn.execute("SELECT COUNT(*) AS total FROM equipment WHERE sort_order <= 0").fetchone()["total"]
    if unpositioned:
        ordered_rows = conn.execute(
            "SELECT id FROM equipment ORDER BY CASE WHEN sort_order > 0 THEN sort_order ELSE 2147483647 END, updated_at DESC"
        ).fetchall()
        for index, ordered_row in enumerate(ordered_rows, start=1):
            conn.execute("UPDATE equipment SET sort_order = ? WHERE id = ?", (index * 10, ordered_row["id"]))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_equipment_updated ON equipment(updated_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_equipment_parent ON equipment(parent_equipment_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_equipment_manual_pinned ON equipment(manual_pinned, manual_pinned_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_equipment_sort_order ON equipment(sort_order)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_equipment_category ON equipment(category)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_equipment_status ON equipment(status)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS equipment_group_settings (
            group_key TEXT PRIMARY KEY,
            display_name TEXT,
            display_note TEXT,
            updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL DEFAULT ''
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS entries (
            id TEXT PRIMARY KEY,
            equipment_id TEXT NOT NULL,
            maintenance_plan_id TEXT,
            type TEXT NOT NULL,
            title TEXT NOT NULL,
            content TEXT,
            severity TEXT,
            status TEXT,
            event_date TEXT,
            tags TEXT NOT NULL DEFAULT '[]',
            custom_fields TEXT NOT NULL DEFAULT '{}',
            attachments TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(equipment_id) REFERENCES equipment(id) ON DELETE CASCADE
        )
        """
    )
    ensure_column(conn, "entries", "maintenance_plan_id", "TEXT")
    ensure_column(conn, "entries", "created_by", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "entries", "updated_by", "TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entries_equipment ON entries(equipment_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entries_maintenance_plan ON entries(maintenance_plan_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entries_type ON entries(type)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_entries_status ON entries(status)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS maintenance_plans (
            id TEXT PRIMARY KEY,
            equipment_id TEXT NOT NULL,
            title TEXT NOT NULL,
            cycle_days INTEGER NOT NULL DEFAULT 90,
            next_due_date TEXT NOT NULL,
            reminder_days INTEGER NOT NULL DEFAULT 7,
            owner TEXT,
            content TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            last_completed_date TEXT,
            created_at TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(equipment_id) REFERENCES equipment(id) ON DELETE CASCADE
        )
        """
    )
    ensure_column(conn, "maintenance_plans", "created_by", "TEXT NOT NULL DEFAULT ''")
    ensure_column(conn, "maintenance_plans", "updated_by", "TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_maintenance_plans_equipment ON maintenance_plans(equipment_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_maintenance_plans_due ON maintenance_plans(active, next_due_date)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_logs (
            id TEXT PRIMARY KEY,
            action TEXT NOT NULL,
            resource_type TEXT NOT NULL,
            resource_id TEXT NOT NULL,
            client_ip TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY,
            username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            password_salt TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin', 'operator')),
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_users_username ON users(username)")


def init_db() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        ensure_schema(conn)
        ensure_bootstrap_admin(conn)





def validate_parent_equipment(
    conn: sqlite3.Connection,
    equipment_id: str,
    parent_equipment_id: object,
) -> str:
    parent_id = clean_text(parent_equipment_id)
    if not parent_id:
        return ""
    if equipment_id and parent_id == equipment_id:
        raise ValueError("设备不能设置为自己的子设备")
    parent = conn.execute(
        "SELECT id, parent_equipment_id FROM equipment WHERE id = ?",
        (parent_id,),
    ).fetchone()
    if parent is None:
        raise ValueError("选择的主设备不存在")
    if clean_text(parent["parent_equipment_id"]):
        raise ValueError("子设备不能继续作为主设备，仅支持一层主从关系")
    if equipment_id:
        child_count = conn.execute(
            "SELECT COUNT(*) AS total FROM equipment WHERE parent_equipment_id = ?",
            (equipment_id,),
        ).fetchone()["total"]
        if child_count:
            raise ValueError("当前设备已有子设备，不能再归入其他主设备")
    return parent_id


def insert_equipment(conn: sqlite3.Connection, payload: dict, actor: str = "") -> dict:
    now = utc_now()
    editor = clean_text(actor)
    next_sort_order = conn.execute("SELECT COALESCE(MAX(sort_order), 0) + 10 AS value FROM equipment").fetchone()["value"]
    item = {
        "id": str(uuid.uuid4()),
        "parent_equipment_id": validate_parent_equipment(conn, "", payload.get("parent_equipment_id")),
        "code": clean_text(payload.get("code")),
        "asset_number": clean_text(payload.get("asset_number")),
        "name": clean_text(payload.get("name"), "未命名设备") or "未命名设备",
        "category": clean_text(payload.get("category")),
        "status": clean_text(payload.get("status"), "running"),
        "location": clean_text(payload.get("location")),
        "owner": clean_text(payload.get("owner")),
        "manufacturer": clean_text(payload.get("manufacturer")),
        "supplier_contact": clean_text(payload.get("supplier_contact")),
        "model": clean_text(payload.get("model")),
        "serial_number": clean_text(payload.get("serial_number")),
        "voltage": clean_text(payload.get("voltage")),
        "current": clean_text(payload.get("current")),
        "power": clean_text(payload.get("power")),
        "purchase_date": clean_text(payload.get("purchase_date")),
        "warranty_months": clean_text(payload.get("warranty_months")),
        "warranty_until": clean_text(payload.get("warranty_until")),
        "purchase_channel": clean_text(payload.get("purchase_channel")),
        "notes": clean_text(payload.get("notes")),
        "tags": normalize_tags(payload.get("tags")),
        "custom_fields": normalize_mapping(payload.get("custom_fields")),
        "attachments": normalize_attachments(payload.get("attachments")),
        "sort_order": int(next_sort_order or 10),
        "created_at": now,
        "created_by": editor,
        "updated_at": now,
        "updated_by": editor,
    }
    conn.execute(
        """
        INSERT INTO equipment (
            id, parent_equipment_id, code, asset_number, name, category, status, location, owner, manufacturer, supplier_contact,
            model, serial_number, voltage, current, power, purchase_date, warranty_months, warranty_until, purchase_channel, notes,
            tags, custom_fields, attachments, sort_order, created_at, created_by, updated_at, updated_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            item["id"],
            item["parent_equipment_id"],
            item["code"],
            item["asset_number"],
            item["name"],
            item["category"],
            item["status"],
            item["location"],
            item["owner"],
            item["manufacturer"],
            item["supplier_contact"],
            item["model"],
            item["serial_number"],
            item["voltage"],
            item["current"],
            item["power"],
            item["purchase_date"],
            item["warranty_months"],
            item["warranty_until"],
            item["purchase_channel"],
            item["notes"],
            dump_json(item["tags"]),
            dump_json(item["custom_fields"]),
            dump_json(item["attachments"]),
            item["sort_order"],
            item["created_at"],
            item["created_by"],
            item["updated_at"],
            item["updated_by"],
        ),
    )
    return item


def update_equipment(conn: sqlite3.Connection, equipment_id: str, payload: dict, actor: str = "") -> dict | None:
    row = conn.execute("SELECT * FROM equipment WHERE id = ?", (equipment_id,)).fetchone()
    if row is None:
        return None

    current = equipment_from_row(row)
    for field in EQUIPMENT_FIELDS:
        if field in payload:
            current[field] = clean_text(payload.get(field))
    if "parent_equipment_id" in payload:
        current["parent_equipment_id"] = validate_parent_equipment(
            conn,
            equipment_id,
            payload.get("parent_equipment_id"),
        )
    if "name" in payload and not current["name"]:
        current["name"] = "未命名设备"
    if "tags" in payload:
        current["tags"] = normalize_tags(payload.get("tags"))
    if "custom_fields" in payload:
        current["custom_fields"] = normalize_mapping(payload.get("custom_fields"))
    if "attachments" in payload:
        current["attachments"] = normalize_attachments(payload.get("attachments"))
    current["updated_at"] = utc_now()
    current["updated_by"] = clean_text(actor) or current.get("updated_by", "")

    conn.execute(
        """
        UPDATE equipment
        SET parent_equipment_id = ?, code = ?, asset_number = ?, name = ?, category = ?, status = ?, location = ?, owner = ?,
            manufacturer = ?, supplier_contact = ?, model = ?, serial_number = ?, voltage = ?, current = ?, power = ?, purchase_date = ?,
            warranty_months = ?, warranty_until = ?, purchase_channel = ?, notes = ?, tags = ?, custom_fields = ?,
            attachments = ?, updated_at = ?, updated_by = ?
        WHERE id = ?
        """,
        (
            current["parent_equipment_id"],
            current["code"],
            current["asset_number"],
            current["name"],
            current["category"],
            current["status"],
            current["location"],
            current["owner"],
            current["manufacturer"],
            current["supplier_contact"],
            current["model"],
            current["serial_number"],
            current["voltage"],
            current["current"],
            current["power"],
            current["purchase_date"],
            current["warranty_months"],
            current["warranty_until"],
            current["purchase_channel"],
            current["notes"],
            dump_json(current["tags"]),
            dump_json(current["custom_fields"]),
            dump_json(current["attachments"]),
            current["updated_at"],
            current["updated_by"],
            equipment_id,
        ),
    )
    return current


def set_equipment_manual_pin(
    conn: sqlite3.Connection,
    equipment_id: str,
    pinned: bool,
) -> dict | None:
    row = conn.execute("SELECT * FROM equipment WHERE id = ?", (equipment_id,)).fetchone()
    if row is None:
        return None
    current = equipment_from_row(row)
    if bool(current.get("manual_pinned")) == pinned:
        return current
    if pinned:
        pinned_count = conn.execute(
            "SELECT COUNT(*) AS total FROM equipment WHERE manual_pinned = 1 AND id <> ?",
            (equipment_id,),
        ).fetchone()["total"]
        if pinned_count >= 3:
            raise ValueError("手动置顶最多支持 3 台设备，请先取消其他设备的置顶")
    pinned_at = utc_now() if pinned else None
    conn.execute(
        "UPDATE equipment SET manual_pinned = ?, manual_pinned_at = ? WHERE id = ?",
        (1 if pinned else 0, pinned_at, equipment_id),
    )
    current["manual_pinned"] = pinned
    current["manual_pinned_at"] = pinned_at or ""
    return current


def reorder_equipment(conn: sqlite3.Connection, equipment_ids: object) -> list[str]:
    if not isinstance(equipment_ids, list):
        raise ValueError("设备排序数据格式无效")
    ordered_ids = [clean_text(item) for item in equipment_ids if clean_text(item)]
    if len(ordered_ids) < 2:
        raise ValueError("至少需要两台设备才能调整顺序")
    if len(set(ordered_ids)) != len(ordered_ids):
        raise ValueError("设备排序数据中存在重复项")
    placeholders = ",".join("?" for _ in ordered_ids)
    rows = conn.execute(
        f"SELECT id, sort_order FROM equipment WHERE id IN ({placeholders})",
        ordered_ids,
    ).fetchall()
    if len(rows) != len(ordered_ids):
        raise ValueError("设备列表已经发生变化，请刷新后重新排序")
    available_slots = sorted(int(row["sort_order"] or 0) for row in rows)
    if not available_slots or available_slots[0] <= 0 or len(set(available_slots)) != len(available_slots):
        available_slots = [index * 10 for index in range(1, len(ordered_ids) + 1)]
    for equipment_id, sort_order in zip(ordered_ids, available_slots):
        conn.execute("UPDATE equipment SET sort_order = ? WHERE id = ?", (sort_order, equipment_id))
    return ordered_ids


def validate_maintenance_plan_link(
    conn: sqlite3.Connection,
    equipment_id: str,
    entry_type: str,
    maintenance_plan_id: str,
) -> str:
    plan_id = clean_text(maintenance_plan_id)
    if not plan_id or entry_type != "maintenance":
        return ""
    row = conn.execute(
        "SELECT id, equipment_id FROM maintenance_plans WHERE id = ?",
        (plan_id,),
    ).fetchone()
    if row is None:
        raise ValueError("关联的保养计划不存在")
    if row["equipment_id"] != equipment_id:
        raise ValueError("保养计划不属于当前设备")
    return plan_id


def advance_maintenance_plan(conn: sqlite3.Connection, entry: dict) -> None:
    plan_id = clean_text(entry.get("maintenance_plan_id"))
    if (
        not plan_id
        or entry.get("type") != "maintenance"
        or entry.get("status") not in {"resolved", "archived"}
    ):
        return
    row = conn.execute("SELECT * FROM maintenance_plans WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        return
    plan = maintenance_plan_from_row(row)
    completed_date = normalized_date(entry.get("event_date") or date.today().isoformat(), "保养日期", required=True)
    if plan.get("last_completed_date") and completed_date < plan["last_completed_date"]:
        return
    next_due_date = (date.fromisoformat(completed_date) + timedelta(days=plan["cycle_days"])).isoformat()
    editor = clean_text(entry.get("updated_by")) or plan.get("updated_by", "")
    conn.execute(
        """
        UPDATE maintenance_plans
        SET last_completed_date = ?, next_due_date = ?, updated_at = ?, updated_by = ?
        WHERE id = ?
        """,
        (completed_date, next_due_date, utc_now(), editor, plan_id),
    )


def insert_entry(conn: sqlite3.Connection, payload: dict, actor: str = "") -> dict:
    now = utc_now()
    editor = clean_text(actor)
    equipment_id = clean_text(payload.get("equipment_id"))
    entry_type = clean_text(payload.get("type"), "other") or "other"
    item = {
        "id": str(uuid.uuid4()),
        "equipment_id": equipment_id,
        "maintenance_plan_id": validate_maintenance_plan_link(
            conn,
            equipment_id,
            entry_type,
            clean_text(payload.get("maintenance_plan_id")),
        ),
        "type": entry_type,
        "title": clean_text(payload.get("title"), "未命名记录") or "未命名记录",
        "content": clean_text(payload.get("content")),
        "severity": clean_text(payload.get("severity"), "none"),
        "status": clean_text(payload.get("status"), "open"),
        "event_date": clean_text(payload.get("event_date")),
        "tags": normalize_tags(payload.get("tags")),
        "custom_fields": normalize_mapping(payload.get("custom_fields")),
        "attachments": normalize_attachments(payload.get("attachments")),
        "created_at": now,
        "created_by": editor,
        "updated_at": now,
        "updated_by": editor,
    }
    conn.execute(
        """
        INSERT INTO entries (
            id, equipment_id, maintenance_plan_id, type, title, content, severity, status, event_date,
            tags, custom_fields, attachments, created_at, created_by, updated_at, updated_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            item["id"],
            item["equipment_id"],
            item["maintenance_plan_id"],
            item["type"],
            item["title"],
            item["content"],
            item["severity"],
            item["status"],
            item["event_date"],
            dump_json(item["tags"]),
            dump_json(item["custom_fields"]),
            dump_json(item["attachments"]),
            item["created_at"],
            item["created_by"],
            item["updated_at"],
            item["updated_by"],
        ),
    )
    conn.execute("UPDATE equipment SET updated_at = ? WHERE id = ?", (now, item["equipment_id"]))
    advance_maintenance_plan(conn, item)
    return item


def update_entry(conn: sqlite3.Connection, entry_id: str, payload: dict, actor: str = "") -> dict | None:
    row = conn.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
    if row is None:
        return None

    current = entry_from_row(row)
    for field in ENTRY_FIELDS:
        if field in payload:
            current[field] = clean_text(payload.get(field))
    current["maintenance_plan_id"] = validate_maintenance_plan_link(
        conn,
        current["equipment_id"],
        current["type"],
        current.get("maintenance_plan_id", ""),
    )
    if not current["title"]:
        current["title"] = "未命名记录"
    if "tags" in payload:
        current["tags"] = normalize_tags(payload.get("tags"))
    if "custom_fields" in payload:
        current["custom_fields"] = normalize_mapping(payload.get("custom_fields"))
    if "attachments" in payload:
        current["attachments"] = normalize_attachments(payload.get("attachments"))
    current["updated_at"] = utc_now()
    current["updated_by"] = clean_text(actor) or current.get("updated_by", "")

    conn.execute(
        """
        UPDATE entries
        SET equipment_id = ?, maintenance_plan_id = ?, type = ?, title = ?, content = ?, severity = ?,
            status = ?, event_date = ?, tags = ?, custom_fields = ?, attachments = ?,
            updated_at = ?, updated_by = ?
        WHERE id = ?
        """,
        (
            current["equipment_id"],
            current["maintenance_plan_id"],
            current["type"],
            current["title"],
            current["content"],
            current["severity"],
            current["status"],
            current["event_date"],
            dump_json(current["tags"]),
            dump_json(current["custom_fields"]),
            dump_json(current["attachments"]),
            current["updated_at"],
            current["updated_by"],
            entry_id,
        ),
    )
    conn.execute("UPDATE equipment SET updated_at = ? WHERE id = ?", (current["updated_at"], current["equipment_id"]))
    advance_maintenance_plan(conn, current)
    return current


def bool_value(value, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in {"0", "false", "no", "off", ""}


def insert_maintenance_plan(conn: sqlite3.Connection, equipment_id: str, payload: dict, actor: str = "") -> dict:
    now = utc_now()
    editor = clean_text(actor)
    item = {
        "id": str(uuid.uuid4()),
        "equipment_id": equipment_id,
        "title": clean_text(payload.get("title"), "设备定期保养") or "设备定期保养",
        "cycle_days": bounded_int(payload.get("cycle_days"), "保养周期", 1, 3650, 90),
        "next_due_date": normalized_date(payload.get("next_due_date"), "下次保养日期", required=True),
        "reminder_days": bounded_int(payload.get("reminder_days"), "提前提醒天数", 0, 365, 7),
        "owner": clean_text(payload.get("owner")),
        "content": clean_text(payload.get("content")),
        "active": bool_value(payload.get("active"), True),
        "last_completed_date": normalized_date(payload.get("last_completed_date"), "上次保养日期"),
        "created_at": now,
        "created_by": editor,
        "updated_at": now,
        "updated_by": editor,
    }
    conn.execute(
        """
        INSERT INTO maintenance_plans (
            id, equipment_id, title, cycle_days, next_due_date, reminder_days,
            owner, content, active, last_completed_date, created_at, created_by, updated_at, updated_by
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            item["id"],
            item["equipment_id"],
            item["title"],
            item["cycle_days"],
            item["next_due_date"],
            item["reminder_days"],
            item["owner"],
            item["content"],
            int(item["active"]),
            item["last_completed_date"],
            item["created_at"],
            item["created_by"],
            item["updated_at"],
            item["updated_by"],
        ),
    )
    conn.execute("UPDATE equipment SET updated_at = ? WHERE id = ?", (now, equipment_id))
    return item


def update_maintenance_plan(conn: sqlite3.Connection, plan_id: str, payload: dict, actor: str = "") -> dict | None:
    row = conn.execute("SELECT * FROM maintenance_plans WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        return None
    current = maintenance_plan_from_row(row)
    if "title" in payload:
        current["title"] = clean_text(payload.get("title"), "设备定期保养") or "设备定期保养"
    if "cycle_days" in payload:
        current["cycle_days"] = bounded_int(payload.get("cycle_days"), "保养周期", 1, 3650, 90)
    if "next_due_date" in payload:
        current["next_due_date"] = normalized_date(payload.get("next_due_date"), "下次保养日期", required=True)
    if "reminder_days" in payload:
        current["reminder_days"] = bounded_int(payload.get("reminder_days"), "提前提醒天数", 0, 365, 7)
    if "owner" in payload:
        current["owner"] = clean_text(payload.get("owner"))
    if "content" in payload:
        current["content"] = clean_text(payload.get("content"))
    if "active" in payload:
        current["active"] = bool_value(payload.get("active"), current["active"])
    if "last_completed_date" in payload:
        current["last_completed_date"] = normalized_date(payload.get("last_completed_date"), "上次保养日期")
    current["updated_at"] = utc_now()
    current["updated_by"] = clean_text(actor) or current.get("updated_by", "")
    conn.execute(
        """
        UPDATE maintenance_plans
        SET title = ?, cycle_days = ?, next_due_date = ?, reminder_days = ?,
            owner = ?, content = ?, active = ?, last_completed_date = ?, updated_at = ?, updated_by = ?
        WHERE id = ?
        """,
        (
            current["title"],
            current["cycle_days"],
            current["next_due_date"],
            current["reminder_days"],
            current["owner"],
            current["content"],
            int(current["active"]),
            current["last_completed_date"],
            current["updated_at"],
            current["updated_by"],
            plan_id,
        ),
    )
    conn.execute(
        "UPDATE equipment SET updated_at = ? WHERE id = ?",
        (current["updated_at"], current["equipment_id"]),
    )
    return current


def safe_upload_name(filename: str) -> str:
    name = Path(filename or "attachment.bin").name
    name = re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", name, flags=re.UNICODE).strip("._")
    return name or "attachment.bin"


def clear_upload_dir(target_dir: Path) -> None:
    target_dir.mkdir(parents=True, exist_ok=True)
    for child in target_dir.iterdir():
        if child.name == ".gitkeep":
            continue
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink(missing_ok=True)




def audit(conn: sqlite3.Connection, action: str, resource_type: str, resource_id: str, client_ip: str) -> None:
    conn.execute(
        "INSERT INTO audit_logs (id, action, resource_type, resource_id, client_ip, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (str(uuid.uuid4()), action, resource_type, resource_id, client_ip, utc_now()),
    )


def expire_sessions_locked() -> None:
    now = time.time()
    for session_id in [key for key, value in SESSIONS.items() if float(value["expires_at"]) <= now]:
        SESSIONS.pop(session_id, None)


class AppHandler(BaseHTTPRequestHandler):
    server_version = "EquipmentRegistry/5.5"

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-CSRF-Token, Authorization")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
        self.send_security_headers()
        self.end_headers()

    def do_GET(self) -> None:
        self.route()

    def do_POST(self) -> None:
        self.route()

    def do_PUT(self) -> None:
        self.route()

    def do_DELETE(self) -> None:
        self.route()

    def route(self) -> None:
        try:
            parsed = urlparse(self.path)
            path = unquote(parsed.path)
            if path == "/":
                self.serve_file(STATIC_DIR / "index.html")
                return
            if path.startswith("/static/"):
                self.serve_static(path)
                return
            if path.startswith("/uploads/"):
                self.serve_upload(path)
                return
            if path.startswith("/api/"):
                self.route_api(path, parse_qs(parsed.query))
                return
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
        except ValueError as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:  # pragma: no cover - kept visible for demo operations.
            self.send_json({"error": "server_error", "detail": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def route_api(self, path: str, query: dict[str, list[str]]) -> None:
        parts = [p for p in path.strip("/").split("/") if p]
        method = self.command.upper()

        if parts == ["api", "health"] and method == "GET":
            self.send_json({"ok": True, "time": utc_now()})
            return
        if parts == ["api", "session"] and method == "POST":
            self.handle_session_login()
            return
        if parts == ["api", "session"] and method == "GET":
            if self.require_authenticated():
                self.handle_session_status()
            return
        if parts == ["api", "session"] and method == "DELETE":
            if not self.require_authenticated() or not self.require_csrf():
                return
            self.handle_session_logout()
            return
        if not self.require_authenticated():
            return
        if method != "GET":
            if not self.require_csrf():
                return
            if method in {"POST", "DELETE"} and not self.require_admin():
                return
        if parts == ["api", "stats"] and method == "GET":
            self.handle_stats()
            return
        if parts == ["api", "export"] and method == "GET":
            self.handle_export()
            return
        if parts == ["api", "attachments"] and method == "POST":
            self.handle_attachment_upload()
            return
        if parts == ["api", "equipment"]:
            if method == "GET":
                self.handle_equipment_list(query)
                return
            if method == "POST":
                self.handle_equipment_create()
                return
        if parts == ["api", "equipment-order"] and method == "PUT":
            self.handle_equipment_order()
            return
        if parts == ["api", "equipment-group-settings"] and method == "PUT":
            self.handle_equipment_group_settings_update()
            return
        if len(parts) == 3 and parts[:2] == ["api", "equipment"]:
            equipment_id = parts[2]
            if method == "GET":
                self.handle_equipment_detail(equipment_id)
                return
            if method == "PUT":
                self.handle_equipment_update(equipment_id)
                return
            if method == "DELETE":
                self.handle_equipment_delete(equipment_id)
                return
        if len(parts) == 4 and parts[:2] == ["api", "equipment"] and parts[3] == "pin":
            equipment_id = parts[2]
            if method == "PUT":
                self.handle_equipment_pin(equipment_id)
                return
        if len(parts) == 4 and parts[:2] == ["api", "equipment"] and parts[3] == "entries":
            equipment_id = parts[2]
            if method == "GET":
                self.handle_entry_list(equipment_id, query)
                return
            if method == "POST":
                self.handle_entry_create(equipment_id)
                return
        if len(parts) == 4 and parts[:2] == ["api", "equipment"] and parts[3] == "maintenance-plans":
            equipment_id = parts[2]
            if method == "GET":
                self.handle_maintenance_plan_list(equipment_id)
                return
            if method == "POST":
                self.handle_maintenance_plan_create(equipment_id)
                return
        if len(parts) == 3 and parts[:2] == ["api", "entries"]:
            entry_id = parts[2]
            if method == "PUT":
                self.handle_entry_update(entry_id)
                return
            if method == "DELETE":
                self.handle_entry_delete(entry_id)
                return
        if len(parts) == 3 and parts[:2] == ["api", "maintenance-plans"]:
            plan_id = parts[2]
            if method == "PUT":
                self.handle_maintenance_plan_update(plan_id)
                return
            if method == "DELETE":
                self.handle_maintenance_plan_delete(plan_id)
                return

        self.send_json({"error": "api_not_found"}, HTTPStatus.NOT_FOUND)

    def client_ip(self) -> str:
        forwarded = clean_text(self.headers.get("X-Forwarded-For"))
        if forwarded:
            return forwarded.split(",")[0].strip()
        return self.client_address[0] if self.client_address else "unknown"

    def cookie_value(self, name: str) -> str:
        cookie = SimpleCookie()
        cookie.load(self.headers.get("Cookie", ""))
        morsel = cookie.get(name)
        return morsel.value if morsel else ""

    def authenticated_session(self) -> dict | None:
        session_id = self.cookie_value("equipment_registry_session")
        if not session_id:
            return None
        with SESSION_LOCK:
            expire_sessions_locked()
            session = SESSIONS.get(session_id)
        if not session:
            return None
        with db() as conn:
            user = conn.execute(
                "SELECT username, role, active FROM users WHERE id = ?",
                (session["user_id"],),
            ).fetchone()
        if not user or not user["active"]:
            with SESSION_LOCK:
                SESSIONS.pop(session_id, None)
            return None
        session["username"] = user["username"]
        session["role"] = user["role"]
        return session

    def require_authenticated(self) -> bool:
        session = self.authenticated_session()
        if session:
            self.request_session = session
            return True
        self.send_json({"error": "authentication_required", "message": "请先登录。"}, HTTPStatus.UNAUTHORIZED)
        return False

    def require_admin(self) -> bool:
        session = getattr(self, "request_session", None)
        if session and session.get("role") == "admin":
            return True
        self.send_json({"error": "admin_required", "message": "该操作仅限管理员。"}, HTTPStatus.FORBIDDEN)
        return False

    def require_csrf(self) -> bool:
        session = getattr(self, "request_session", None)
        if not session:
            return True
        provided = clean_text(self.headers.get("X-CSRF-Token"))
        if provided and hmac.compare_digest(str(session["csrf"]), provided):
            return True
        self.send_json({"error": "csrf_failed", "message": "请求校验失败，请刷新后重试。"}, HTTPStatus.FORBIDDEN)
        return False

    def current_db_path(self) -> Path:
        return DB_PATH

    def current_upload_dir(self) -> Path:
        return UPLOAD_DIR

    def current_username(self) -> str:
        session = getattr(self, "request_session", None) or {}
        return clean_text(session.get("username"))

    def handle_session_login(self) -> None:
        payload = self.read_json()
        username = clean_text(payload.get("username"))
        password = str(payload.get("password") or "")
        with db() as conn:
            user = conn.execute(
                "SELECT id, username, password_salt, password_hash, role, active FROM users WHERE username = ?",
                (username,),
            ).fetchone()
        if not user or not user["active"] or not verify_password(password, user["password_salt"], user["password_hash"]):
            self.send_json({"error": "invalid_credentials", "message": "账号或密码错误。"}, HTTPStatus.UNAUTHORIZED)
            return
        session_id = secrets.token_urlsafe(32)
        csrf = secrets.token_urlsafe(24)
        expires_at = time.time() + SESSION_TTL_SECONDS
        with SESSION_LOCK:
            expire_sessions_locked()
            SESSIONS[session_id] = {
                "csrf": csrf,
                "expires_at": expires_at,
                "user_id": user["id"],
                "username": user["username"],
                "role": user["role"],
            }
        attributes = f"Path={COOKIE_PATH}; HttpOnly; SameSite=Strict; Max-Age={SESSION_TTL_SECONDS}"
        if COOKIE_SECURE:
            attributes += "; Secure"
        self.send_json(
            {
                "authenticated": True,
                "csrf_token": csrf,
                "expires_at": iso_from_timestamp(expires_at),
                "user": {"username": user["username"], "role": user["role"]},
            },
            headers={"Set-Cookie": f"equipment_registry_session={session_id}; {attributes}"},
        )

    def handle_session_logout(self) -> None:
        session_id = self.cookie_value("equipment_registry_session")
        with SESSION_LOCK:
            SESSIONS.pop(session_id, None)
        self.send_json({"ok": True}, headers={"Set-Cookie": f"equipment_registry_session=; Path={COOKIE_PATH}; HttpOnly; SameSite=Strict; Max-Age=0"})

    def handle_session_status(self) -> None:
        session = getattr(self, "request_session", None)
        self.send_json(
            {
                "authenticated": True,
                "csrf_token": session["csrf"],
                "expires_at": iso_from_timestamp(float(session["expires_at"])),
                "user": {"username": session["username"], "role": session["role"]},
            }
        )

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_JSON_BYTES:
            raise ValueError("请求体过大")
        if length == 0:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("JSON 格式错误") from exc
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def send_security_headers(self, allow_same_origin_frame: bool = False) -> None:
        frame_policy = "SAMEORIGIN" if allow_same_origin_frame else "DENY"
        frame_ancestors = "'self'" if allow_same_origin_frame else "'none'"
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", frame_policy)
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            f"default-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors {frame_ancestors}",
        )

    def send_json(self, data, status: int | HTTPStatus = HTTPStatus.OK, headers: dict[str, str] | None = None) -> None:
        body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_security_headers()
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def serve_static(self, path: str) -> None:
        relative = path.removeprefix("/static/").strip("/")
        target = (STATIC_DIR / relative).resolve()
        if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        self.serve_file(target)

    def serve_upload(self, path: str) -> None:
        if not self.require_authenticated():
            return
        relative = path.removeprefix("/uploads/").strip("/")
        base_dir = UPLOAD_DIR
        target = (base_dir / relative).resolve()
        if base_dir.resolve() not in target.parents and target != base_dir.resolve():
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        self.serve_file(target, attachment=True)

    def serve_file(self, target: Path, attachment: bool = False) -> None:
        if not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND, "Not found")
            return
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        body = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_security_headers(allow_same_origin_frame=attachment)
        self.end_headers()
        self.wfile.write(body)

    def handle_equipment_list(self, query: dict[str, list[str]]) -> None:
        search = clean_text((query.get("query") or [""])[0]).lower()
        category = clean_text((query.get("category") or [""])[0])
        status = clean_text((query.get("status") or [""])[0])

        with db(self.current_db_path()) as conn:
            rows = conn.execute("SELECT * FROM equipment ORDER BY sort_order ASC, updated_at DESC").fetchall()
            items = [equipment_from_row(row) for row in rows]
            group_setting_rows = conn.execute(
                "SELECT group_key, display_name, display_note, updated_at, updated_by FROM equipment_group_settings"
            ).fetchall()
            plan_rows = conn.execute(
                "SELECT * FROM maintenance_plans WHERE active = 1 ORDER BY next_due_date ASC"
            ).fetchall()
            plans_by_equipment: dict[str, list[dict]] = {}
            for plan_row in plan_rows:
                plan = maintenance_plan_from_row(plan_row)
                plans_by_equipment.setdefault(plan["equipment_id"], []).append(plan)
            equipment_by_id = {item["id"]: item for item in items}
            child_counts: dict[str, int] = {}
            for item in items:
                parent_id = clean_text(item.get("parent_equipment_id"))
                if parent_id:
                    child_counts[parent_id] = child_counts.get(parent_id, 0) + 1
            for item in items:
                item["maintenance_summary"] = maintenance_summary(plans_by_equipment.get(item["id"], []))
                item["automatic_pinned"] = item["maintenance_summary"] is not None and item["maintenance_summary"]["status"] in {
                    "due_soon",
                    "overdue",
                }
                item["child_count"] = child_counts.get(item["id"], 0)
                parent = equipment_by_id.get(clean_text(item.get("parent_equipment_id")))
                item["parent_name"] = parent["name"] if parent else ""

        if category:
            items = [item for item in items if item["category"] == category]
        if status:
            items = [item for item in items if item["status"] == status]
        if search:
            items = [item for item in items if search in json.dumps(item, ensure_ascii=False).lower()]

        # Automatic maintenance reminders always lead. Manual pins follow, while
        # the persisted sort order controls the stable position inside each tier.
        items.sort(
            key=lambda item: (
                0 if item.get("automatic_pinned") else 1 if item.get("manual_pinned") else 2,
                item.get("maintenance_summary", {}).get("next_due_date", "9999-12-31")
                if item.get("automatic_pinned")
                else "",
                int(item.get("sort_order") or 0),
            )
        )

        self.send_json(
            {
                "items": items,
                "group_settings": {
                    row["group_key"]: {
                        "display_name": row["display_name"] or "",
                        "display_note": row["display_note"] or "",
                        "updated_at": row["updated_at"],
                        "updated_by": row["updated_by"] or "",
                    }
                    for row in group_setting_rows
                },
            }
        )

    def handle_equipment_detail(self, equipment_id: str) -> None:
        with db(self.current_db_path()) as conn:
            row = conn.execute("SELECT * FROM equipment WHERE id = ?", (equipment_id,)).fetchone()
            if row is None:
                self.send_json({"error": "equipment_not_found"}, HTTPStatus.NOT_FOUND)
                return
            entries = conn.execute(
                "SELECT * FROM entries WHERE equipment_id = ? ORDER BY COALESCE(event_date, created_at) DESC, updated_at DESC",
                (equipment_id,),
            ).fetchall()
            plan_rows = conn.execute(
                """
                SELECT p.*,
                       (SELECT COUNT(*) FROM entries e WHERE e.maintenance_plan_id = p.id) AS linked_entry_count
                FROM maintenance_plans p
                WHERE p.equipment_id = ?
                ORDER BY p.active DESC, p.next_due_date ASC, p.updated_at DESC
                """,
                (equipment_id,),
            ).fetchall()
            item = equipment_from_row(row)
            parent_id = clean_text(item.get("parent_equipment_id"))
            if parent_id:
                parent_row = conn.execute("SELECT name FROM equipment WHERE id = ?", (parent_id,)).fetchone()
                item["parent_name"] = parent_row["name"] if parent_row else ""
            else:
                item["parent_name"] = ""
            item["child_count"] = conn.execute(
                "SELECT COUNT(*) AS total FROM equipment WHERE parent_equipment_id = ?",
                (equipment_id,),
            ).fetchone()["total"]
            plans = []
            plan_titles = {}
            for plan_row in plan_rows:
                plan = maintenance_plan_from_row(plan_row)
                plan["linked_entry_count"] = int(plan_row["linked_entry_count"] or 0)
                plans.append(plan)
                plan_titles[plan["id"]] = plan["title"]
            item_entries = [entry_from_row(entry) for entry in entries]
            for entry in item_entries:
                entry["maintenance_plan_title"] = plan_titles.get(entry.get("maintenance_plan_id"), "")
            item["entries"] = item_entries
            item["maintenance_plans"] = plans
            item["maintenance_summary"] = maintenance_summary(plans)
            item["automatic_pinned"] = item["maintenance_summary"] is not None and item["maintenance_summary"]["status"] in {
                "due_soon",
                "overdue",
            }
        self.send_json(item)

    def handle_equipment_create(self) -> None:
        payload = self.read_json()
        with db(self.current_db_path()) as conn:
            item = insert_equipment(conn, payload, self.current_username())
            audit(conn, "create", "equipment", item["id"], self.client_ip())
        self.send_json(item, HTTPStatus.CREATED)

    def handle_equipment_update(self, equipment_id: str) -> None:
        payload = self.read_json()
        with db(self.current_db_path()) as conn:
            item = update_equipment(conn, equipment_id, payload, self.current_username())
            if item is None:
                self.send_json({"error": "equipment_not_found"}, HTTPStatus.NOT_FOUND)
                return
            audit(conn, "update", "equipment", equipment_id, self.client_ip())
        self.send_json(item)

    def handle_equipment_pin(self, equipment_id: str) -> None:
        payload = self.read_json()
        pinned = payload.get("pinned") is True
        with EQUIPMENT_LOCK, db(self.current_db_path()) as conn:
            item = set_equipment_manual_pin(conn, equipment_id, pinned)
            if item is None:
                self.send_json({"error": "equipment_not_found"}, HTTPStatus.NOT_FOUND)
                return
            audit(conn, "pin" if pinned else "unpin", "equipment", equipment_id, self.client_ip())
        self.send_json(item)

    def handle_equipment_order(self) -> None:
        payload = self.read_json()
        with EQUIPMENT_LOCK, db(self.current_db_path()) as conn:
            ordered_ids = reorder_equipment(conn, payload.get("equipment_ids"))
            audit(conn, "reorder", "equipment", ",".join(ordered_ids), self.client_ip())
        self.send_json({"ok": True, "equipment_ids": ordered_ids})

    def handle_equipment_group_settings_update(self) -> None:
        payload = self.read_json()
        group_key = clean_text(payload.get("group_key"))
        if not group_key or len(group_key) > 240 or not (group_key.startswith("parent:") or group_key.startswith("name:")):
            raise ValueError("设备集合标识无效")
        display_name = clean_text(payload.get("display_name"))
        display_note = clean_text(payload.get("display_note"))
        if len(display_name) > 80:
            raise ValueError("集合显示名称不能超过 80 个字符")
        if len(display_note) > 160:
            raise ValueError("集合说明不能超过 160 个字符")
        now = utc_now()
        username = self.current_username()
        with db(self.current_db_path()) as conn:
            if display_name or display_note:
                conn.execute(
                    """
                    INSERT INTO equipment_group_settings (
                        group_key, display_name, display_note, updated_at, updated_by
                    ) VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(group_key) DO UPDATE SET
                        display_name = excluded.display_name,
                        display_note = excluded.display_note,
                        updated_at = excluded.updated_at,
                        updated_by = excluded.updated_by
                    """,
                    (group_key, display_name, display_note, now, username),
                )
                action = "update"
            else:
                conn.execute("DELETE FROM equipment_group_settings WHERE group_key = ?", (group_key,))
                action = "reset"
            audit(conn, action, "equipment_group_settings", group_key, self.client_ip())
        self.send_json(
            {
                "group_key": group_key,
                "display_name": display_name,
                "display_note": display_note,
                "updated_at": now,
                "updated_by": username,
            }
        )

    def handle_equipment_delete(self, equipment_id: str) -> None:
        with db(self.current_db_path()) as conn:
            row = conn.execute("SELECT id FROM equipment WHERE id = ?", (equipment_id,)).fetchone()
            if row is None:
                self.send_json({"error": "equipment_not_found"}, HTTPStatus.NOT_FOUND)
                return
            conn.execute("DELETE FROM entries WHERE equipment_id = ?", (equipment_id,))
            conn.execute("DELETE FROM maintenance_plans WHERE equipment_id = ?", (equipment_id,))
            now = utc_now()
            conn.execute(
                """
                UPDATE equipment
                SET parent_equipment_id = '', updated_at = ?, updated_by = ?
                WHERE parent_equipment_id = ?
                """,
                (now, self.current_username(), equipment_id),
            )
            conn.execute("DELETE FROM equipment WHERE id = ?", (equipment_id,))
            conn.execute("DELETE FROM equipment_group_settings WHERE group_key = ?", (f"parent:{equipment_id}",))
            audit(conn, "delete", "equipment", equipment_id, self.client_ip())
        self.send_json({"ok": True})

    def handle_entry_list(self, equipment_id: str, query: dict[str, list[str]]) -> None:
        entry_type = clean_text((query.get("type") or [""])[0])
        with db(self.current_db_path()) as conn:
            row = conn.execute("SELECT id FROM equipment WHERE id = ?", (equipment_id,)).fetchone()
            if row is None:
                self.send_json({"error": "equipment_not_found"}, HTTPStatus.NOT_FOUND)
                return
            if entry_type:
                rows = conn.execute(
                    "SELECT * FROM entries WHERE equipment_id = ? AND type = ? ORDER BY COALESCE(event_date, created_at) DESC",
                    (equipment_id, entry_type),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM entries WHERE equipment_id = ? ORDER BY COALESCE(event_date, created_at) DESC",
                    (equipment_id,),
                ).fetchall()
        self.send_json({"items": [entry_from_row(row) for row in rows]})

    def handle_entry_create(self, equipment_id: str) -> None:
        payload = self.read_json()
        payload["equipment_id"] = equipment_id
        with db(self.current_db_path()) as conn:
            row = conn.execute("SELECT id FROM equipment WHERE id = ?", (equipment_id,)).fetchone()
            if row is None:
                self.send_json({"error": "equipment_not_found"}, HTTPStatus.NOT_FOUND)
                return
            item = insert_entry(conn, payload, self.current_username())
            audit(conn, "create", "entry", item["id"], self.client_ip())
        self.send_json(item, HTTPStatus.CREATED)

    def handle_entry_update(self, entry_id: str) -> None:
        payload = self.read_json()
        with db(self.current_db_path()) as conn:
            item = update_entry(conn, entry_id, payload, self.current_username())
            if item is None:
                self.send_json({"error": "entry_not_found"}, HTTPStatus.NOT_FOUND)
                return
            audit(conn, "update", "entry", entry_id, self.client_ip())
        self.send_json(item)

    def handle_entry_delete(self, entry_id: str) -> None:
        with db(self.current_db_path()) as conn:
            row = conn.execute("SELECT equipment_id FROM entries WHERE id = ?", (entry_id,)).fetchone()
            if row is None:
                self.send_json({"error": "entry_not_found"}, HTTPStatus.NOT_FOUND)
                return
            conn.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
            conn.execute("UPDATE equipment SET updated_at = ? WHERE id = ?", (utc_now(), row["equipment_id"]))
            audit(conn, "delete", "entry", entry_id, self.client_ip())
        self.send_json({"ok": True})

    def handle_maintenance_plan_list(self, equipment_id: str) -> None:
        with db(self.current_db_path()) as conn:
            equipment = conn.execute("SELECT id FROM equipment WHERE id = ?", (equipment_id,)).fetchone()
            if equipment is None:
                self.send_json({"error": "equipment_not_found"}, HTTPStatus.NOT_FOUND)
                return
            rows = conn.execute(
                """
                SELECT p.*,
                       (SELECT COUNT(*) FROM entries e WHERE e.maintenance_plan_id = p.id) AS linked_entry_count
                FROM maintenance_plans p
                WHERE p.equipment_id = ?
                ORDER BY p.active DESC, p.next_due_date ASC, p.updated_at DESC
                """,
                (equipment_id,),
            ).fetchall()
            items = []
            for row in rows:
                item = maintenance_plan_from_row(row)
                item["linked_entry_count"] = int(row["linked_entry_count"] or 0)
                items.append(item)
        self.send_json({"items": items, "summary": maintenance_summary(items)})

    def handle_maintenance_plan_create(self, equipment_id: str) -> None:
        payload = self.read_json()
        with db(self.current_db_path()) as conn:
            equipment = conn.execute("SELECT id FROM equipment WHERE id = ?", (equipment_id,)).fetchone()
            if equipment is None:
                self.send_json({"error": "equipment_not_found"}, HTTPStatus.NOT_FOUND)
                return
            item = insert_maintenance_plan(conn, equipment_id, payload, self.current_username())
            audit(conn, "create", "maintenance_plan", item["id"], self.client_ip())
        self.send_json(item, HTTPStatus.CREATED)

    def handle_maintenance_plan_update(self, plan_id: str) -> None:
        payload = self.read_json()
        with db(self.current_db_path()) as conn:
            item = update_maintenance_plan(conn, plan_id, payload, self.current_username())
            if item is None:
                self.send_json({"error": "maintenance_plan_not_found"}, HTTPStatus.NOT_FOUND)
                return
            audit(conn, "update", "maintenance_plan", plan_id, self.client_ip())
        self.send_json(item)

    def handle_maintenance_plan_delete(self, plan_id: str) -> None:
        with db(self.current_db_path()) as conn:
            row = conn.execute(
                "SELECT id, equipment_id FROM maintenance_plans WHERE id = ?",
                (plan_id,),
            ).fetchone()
            if row is None:
                self.send_json({"error": "maintenance_plan_not_found"}, HTTPStatus.NOT_FOUND)
                return
            conn.execute("UPDATE entries SET maintenance_plan_id = NULL WHERE maintenance_plan_id = ?", (plan_id,))
            conn.execute("DELETE FROM maintenance_plans WHERE id = ?", (plan_id,))
            conn.execute("UPDATE equipment SET updated_at = ? WHERE id = ?", (utc_now(), row["equipment_id"]))
            audit(conn, "delete", "maintenance_plan", plan_id, self.client_ip())
        self.send_json({"ok": True})

    def handle_attachment_upload(self) -> None:
        payload = self.read_json()
        filename = safe_upload_name(clean_text(payload.get("filename"), "attachment.bin"))
        content_type = clean_text(payload.get("content_type"), "application/octet-stream")
        data_base64 = clean_text(payload.get("data_base64"))
        if not data_base64:
            raise ValueError("缺少 data_base64")
        if Path(filename).suffix.lower() not in ALLOWED_UPLOAD_EXTENSIONS:
            raise ValueError("不支持该附件类型")

        try:
            content = base64.b64decode(data_base64, validate=True)
        except Exception as exc:
            raise ValueError("附件 Base64 格式错误") from exc
        if len(content) > MAX_UPLOAD_BYTES:
            raise ValueError(f"附件不能超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")

        day_dir = datetime.now().strftime("%Y%m%d")
        target_dir = self.current_upload_dir() / day_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        stored_name = f"{uuid.uuid4().hex}-{filename}"
        target = target_dir / stored_name
        target.write_bytes(content)
        info = {
            "id": str(uuid.uuid4()),
            "filename": filename,
            "url": f"/uploads/{day_dir}/{stored_name}",
            "content_type": content_type,
            "size": len(content),
            "uploaded_at": utc_now(),
        }
        with db(self.current_db_path()) as conn:
            audit(conn, "upload", "attachment", info["id"], self.client_ip())
        self.send_json(info, HTTPStatus.CREATED)

    def handle_stats(self) -> None:
        with db(self.current_db_path()) as conn:
            equipment_count = conn.execute("SELECT COUNT(*) AS total FROM equipment").fetchone()["total"]
            equipment_set_count = conn.execute(
                "SELECT COUNT(*) AS total FROM equipment WHERE COALESCE(parent_equipment_id, '') = ''"
            ).fetchone()["total"]
            entry_count = conn.execute("SELECT COUNT(*) AS total FROM entries").fetchone()["total"]
            open_fault_count = conn.execute(
                """
                SELECT COUNT(*) AS total
                FROM entries
                WHERE type = 'fault' AND status NOT IN ('resolved', 'archived')
                """
            ).fetchone()["total"]
            maintenance_due_count = conn.execute(
                """
                SELECT COUNT(*) AS total
                FROM maintenance_plans
                WHERE active = 1
                  AND date(next_due_date) <= date('now', '+' || reminder_days || ' days')
                """
            ).fetchone()["total"]
            maintenance_overdue_count = conn.execute(
                """
                SELECT COUNT(*) AS total
                FROM maintenance_plans
                WHERE active = 1 AND date(next_due_date) < date('now')
                """
            ).fetchone()["total"]
            category_rows = conn.execute(
                """
                SELECT category AS value,
                       COALESCE(NULLIF(category, ''), '未分类') AS name,
                       COUNT(*) AS total
                FROM equipment
                GROUP BY category
                ORDER BY total DESC, name ASC
                """
            ).fetchall()
        self.send_json(
            {
                "equipment_count": equipment_count,
                "equipment_set_count": equipment_set_count,
                "entry_count": entry_count,
                "open_fault_count": open_fault_count,
                "maintenance_due_count": maintenance_due_count,
                "maintenance_overdue_count": maintenance_overdue_count,
                "categories": [
                    {"name": row["name"], "value": row["value"] or "", "total": row["total"]}
                    for row in category_rows
                ],
            }
        )

    def handle_export(self) -> None:
        with db(self.current_db_path()) as conn:
            equipment_rows = conn.execute("SELECT * FROM equipment ORDER BY updated_at DESC").fetchall()
            group_setting_rows = conn.execute(
                "SELECT group_key, display_name, display_note, updated_at, updated_by FROM equipment_group_settings"
            ).fetchall()
            entry_rows = conn.execute("SELECT * FROM entries ORDER BY updated_at DESC").fetchall()
            maintenance_plan_rows = conn.execute(
                "SELECT * FROM maintenance_plans ORDER BY updated_at DESC"
            ).fetchall()
        self.send_json(
            {
                "exported_at": utc_now(),
                "equipment": [equipment_from_row(row) for row in equipment_rows],
                "equipment_group_settings": [dict(row) for row in group_setting_rows],
                "entries": [entry_from_row(row) for row in entry_rows],
                "maintenance_plans": [maintenance_plan_from_row(row) for row in maintenance_plan_rows],
            }
        )

    def log_message(self, format: str, *args) -> None:
        print(f"{self.address_string()} - {format % args}")


def main() -> None:
    init_db()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), AppHandler)
    print(f"Equipment Registry running on http://0.0.0.0:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
