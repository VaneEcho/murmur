from __future__ import annotations

import json
import os
import sqlite3
from datetime import date, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_DATA_DIR = os.path.join(os.path.dirname(__file__), "..", "data")


def _resolve_data_dir() -> str:
    if env_dir := os.environ.get("DATA_DIR", "").strip():
        return env_dir
    if legacy_db := os.environ.get("DB_PATH", "").strip():
        return os.path.dirname(legacy_db) or "."
    return DEFAULT_DATA_DIR


DATA_DIR = _resolve_data_dir()
CONFIG_PATH = os.environ.get("CONFIG_PATH", "").strip() or os.path.join(DATA_DIR, "config.json")
LEGACY_DB_PATH = os.environ.get("DB_PATH", "").strip() or os.path.join(DATA_DIR, "murmur.db")

DEFAULT_CONFIG: dict[str, str] = {
    "memos_url": "",
    "memos_token": "",
    "diary_tag": "日记",
}


def get_timezone() -> ZoneInfo:
    """获取本地时区，默认 Asia/Shanghai；非法值时回退默认。"""
    tz_name = os.environ.get("TZ", "Asia/Shanghai").strip() or "Asia/Shanghai"
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return ZoneInfo("Asia/Shanghai")


def local_today(tz: ZoneInfo | None = None) -> date:
    return datetime.now(tz or get_timezone()).date()


def _normalize_config(raw: dict) -> dict[str, str]:
    cfg = dict(DEFAULT_CONFIG)
    for key in DEFAULT_CONFIG:
        if key in raw and raw[key] is not None:
            cfg[key] = str(raw[key]).strip()
    cfg["diary_tag"] = cfg["diary_tag"].lstrip("#").strip() or DEFAULT_CONFIG["diary_tag"]
    return cfg


def _migrate_legacy_sqlite(legacy_db_path: str) -> dict[str, str] | None:
    """从旧版 murmur.db 的 settings 表只读迁移必要配置，失败则静默跳过。"""
    if not legacy_db_path or not os.path.isfile(legacy_db_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{legacy_db_path}?mode=ro", uri=True)
        try:
            rows = conn.execute(
                "SELECT key, value FROM settings WHERE key IN ('memos_url', 'memos_token', 'diary_tag')"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None

    migrated = {k: (v or "") for k, v in rows}
    if not any(migrated.get(k) for k in ("memos_url", "memos_token", "diary_tag")):
        return None
    return _normalize_config(migrated)


def load_config(
    config_path: str | None = None,
    legacy_db_path: str | None = None,
) -> dict[str, str]:
    """读取配置；若 config.json 不存在，尝试从旧版 murmur.db 自动迁移。"""
    path = config_path or CONFIG_PATH
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return _normalize_config(data)
        except (OSError, json.JSONDecodeError):
            pass

    legacy_path = legacy_db_path if legacy_db_path is not None else LEGACY_DB_PATH
    migrated = _migrate_legacy_sqlite(legacy_path)
    if migrated is not None:
        save_config(migrated, config_path=path)
        return migrated

    return dict(DEFAULT_CONFIG)


def save_config(data: dict, config_path: str | None = None) -> dict[str, str]:
    """合并并原子保存配置到 config.json。"""
    path = config_path or CONFIG_PATH
    current = dict(DEFAULT_CONFIG)
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                existing = json.load(f)
            if isinstance(existing, dict):
                current = _normalize_config(existing)
        except (OSError, json.JSONDecodeError):
            pass

    merged = dict(current)
    for key in DEFAULT_CONFIG:
        if key in data and data[key] is not None:
            merged[key] = str(data[key])
    normalized = _normalize_config(merged)

    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(normalized, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp_path, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return normalized
