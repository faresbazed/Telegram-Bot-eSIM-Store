# -*- coding: utf-8 -*-
"""Backup / restore helpers for the eSIM store bot (database + QR images).

The backup is a .zip with: esim_store.db (consistent snapshot), qr_codes/*, meta.json.
Secrets (.env, bot token, API keys) are never included.
"""
import json
import os
import shutil
import sqlite3
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path

import database as db
from config import QR_DIR, BASE_DIR

LOCAL_BACKUP_DIR = Path(BASE_DIR) / "backups"
REQUIRED_TABLES = {"users", "countries", "plans", "esims", "settings"}
MAX_ZIP_BYTES = 20 * 1024 * 1024  # Telegram bot download limit


def _live_db_path() -> str:
    return db._current_db_path()


def _counts(conn: sqlite3.Connection) -> dict:
    out = {}
    for t in ("users", "countries", "plans", "esims"):
        try:
            out[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        except sqlite3.Error:
            out[t] = 0
    return out


def create_backup_zip(dest_dir: str = None, prefix: str = "esim-backup") -> str:
    """Create a backup zip and return its path."""
    dest_dir = dest_dir or tempfile.mkdtemp(prefix="esimbk_")
    os.makedirs(dest_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    zpath = os.path.join(dest_dir, f"{prefix}-{stamp}.zip")
    tmpdb = os.path.join(dest_dir, f"_snap_{stamp}.db")
    src = sqlite3.connect(_live_db_path(), timeout=30.0)
    try:
        dst = sqlite3.connect(tmpdb)
        try:
            src.backup(dst)
            counts = _counts(dst)
        finally:
            dst.close()
    finally:
        src.close()
    qr_files = [p for p in Path(QR_DIR).glob("*") if p.is_file()]
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        z.write(tmpdb, "esim_store.db")
        for p in qr_files:
            z.write(p, f"qr_codes/{p.name}")
        z.writestr("meta.json", json.dumps({
            "created": datetime.now().isoformat(timespec="seconds"),
            "counts": counts, "qr_files": len(qr_files), "version": 1,
        }, ensure_ascii=False))
    os.remove(tmpdb)
    return zpath


def validate_backup_zip(zpath: str) -> dict:
    """Check a zip is a usable backup. Returns info dict, raises ValueError (Arabic message) if not."""
    if not zipfile.is_zipfile(zpath):
        raise ValueError("الملف ليس ملف ZIP صالح.")
    with zipfile.ZipFile(zpath) as z:
        names = z.namelist()
        if "esim_store.db" not in names:
            raise ValueError("الملف لا يحتوي على قاعدة بيانات البوت (esim_store.db).")
        for n in names:
            if n.startswith("/") or ".." in Path(n).parts:
                raise ValueError("الملف يحتوي على مسارات غير آمنة.")
        tmp = tempfile.mkdtemp(prefix="esimchk_")
        z.extract("esim_store.db", tmp)
        dbp = os.path.join(tmp, "esim_store.db")
    try:
        conn = sqlite3.connect(dbp)
        try:
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("قاعدة البيانات داخل النسخة تالفة.")
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not REQUIRED_TABLES.issubset(tables):
                raise ValueError("قاعدة البيانات لا تخص بوت المتجر (جداول ناقصة).")
            counts = _counts(conn)
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        raise ValueError("تعذر قراءة قاعدة البيانات داخل النسخة.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    qr = [n for n in names if n.startswith("qr_codes/") and not n.endswith("/")]
    return {"counts": counts, "qr_files": len(qr)}


def restore_from_zip(zpath: str) -> dict:
    """Restore DB + QR images from a validated zip. Makes a safety backup of the current state first."""
    validate_backup_zip(zpath)
    safety = create_backup_zip(str(LOCAL_BACKUP_DIR), prefix="pre-restore")
    tmp = tempfile.mkdtemp(prefix="esimrestore_")
    try:
        with zipfile.ZipFile(zpath) as z:
            z.extract("esim_store.db", tmp)
            qr_names = [n for n in z.namelist() if n.startswith("qr_codes/") and not n.endswith("/")]
            src = sqlite3.connect(os.path.join(tmp, "esim_store.db"))
            dst = sqlite3.connect(_live_db_path(), timeout=60.0)
            try:
                src.backup(dst)  # replaces live DB content page by page
            finally:
                dst.close()
                src.close()
            restored_qr = 0
            Path(QR_DIR).mkdir(parents=True, exist_ok=True)
            for n in qr_names:
                target = Path(QR_DIR) / Path(n).name
                with z.open(n) as fi, open(target, "wb") as fo:
                    shutil.copyfileobj(fi, fo)
                restored_qr += 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return {"safety_backup": safety, "qr_restored": restored_qr}
