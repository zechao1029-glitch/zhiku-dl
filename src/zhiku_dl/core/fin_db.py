# -*- coding: utf-8 -*-
"""SQLite schema and helpers for financial, regulatory, and patent documents."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from pathlib import Path

FIN_SCHEMA = """
CREATE TABLE IF NOT EXISTS fin_documents (
    doc_uid         TEXT PRIMARY KEY,
    domain          TEXT NOT NULL,          -- cninfo | standards | regulators | patents
    source          TEXT NOT NULL,          -- cninfo | mof_kjs | mof_policy | cas | csrc | sse | szse | bse | cnipa_policy | cnipa_patent
    channel         TEXT DEFAULT '',
    title           TEXT NOT NULL,
    doc_no          TEXT DEFAULT '',
    issuer          TEXT DEFAULT '',
    stock_code      TEXT DEFAULT '',
    pub_date        TEXT DEFAULT '',
    detail_url      TEXT DEFAULT '',
    local_dir       TEXT DEFAULT '',
    main_file       TEXT DEFAULT '',
    attach_count    INTEGER DEFAULT 0,
    size_bytes      INTEGER DEFAULT 0,
    content_sha256  TEXT DEFAULT '',
    status          TEXT DEFAULT 'pending', -- pending | done | failed | skipped
    err             TEXT DEFAULT '',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fin_domain_date ON fin_documents(domain, pub_date DESC);
CREATE INDEX IF NOT EXISTS idx_fin_source_date ON fin_documents(source, pub_date DESC);
CREATE INDEX IF NOT EXISTS idx_fin_stock ON fin_documents(stock_code, pub_date DESC);
CREATE INDEX IF NOT EXISTS idx_fin_status ON fin_documents(status);
CREATE INDEX IF NOT EXISTS idx_fin_docno ON fin_documents(doc_no);

CREATE TABLE IF NOT EXISTS fin_attachments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_uid         TEXT NOT NULL,
    seq             INTEGER NOT NULL,
    file_name       TEXT NOT NULL,
    file_url        TEXT NOT NULL,
    local_path      TEXT DEFAULT '',
    size_bytes      INTEGER DEFAULT 0,
    sha256          TEXT DEFAULT '',
    status          TEXT DEFAULT 'pending',
    err             TEXT DEFAULT '',
    UNIQUE(doc_uid, file_url)
);

CREATE TABLE IF NOT EXISTS fin_subscriptions (
    sub_id          TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    domain          TEXT NOT NULL,
    source          TEXT NOT NULL,
    params_json     TEXT NOT NULL,
    last_sync_at    TEXT DEFAULT '',
    last_pub_date   TEXT DEFAULT '',
    last_new_count  INTEGER DEFAULT 0,
    enabled         INTEGER DEFAULT 1,
    created_at      TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def init_fin_db(conn: sqlite3.Connection):
    conn.executescript(FIN_SCHEMA)


def is_doc_done(
    conn: sqlite3.Connection, doc_uid: str, out_dir: Path | None = None
) -> bool:
    row = conn.execute(
        "SELECT status, main_file FROM fin_documents WHERE doc_uid = ?", (doc_uid,)
    ).fetchone()
    if not row or row["status"] != "done":
        return False
    if out_dir is not None:
        rel = (row["main_file"] or "").strip()
        if not rel or not (out_dir / rel).exists():
            return False
    return True


def upsert_document(conn: sqlite3.Connection, doc: dict):
    now = _now()
    conn.execute(
        """
        INSERT INTO fin_documents (
            doc_uid, domain, source, channel, title, doc_no, issuer, stock_code,
            pub_date, detail_url, local_dir, main_file, attach_count, size_bytes,
            content_sha256, status, err, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(doc_uid) DO UPDATE SET
            channel=excluded.channel,
            title=excluded.title,
            doc_no=CASE WHEN excluded.doc_no != '' THEN excluded.doc_no ELSE fin_documents.doc_no END,
            issuer=CASE WHEN excluded.issuer != '' THEN excluded.issuer ELSE fin_documents.issuer END,
            stock_code=CASE WHEN excluded.stock_code != '' THEN excluded.stock_code ELSE fin_documents.stock_code END,
            pub_date=CASE WHEN excluded.pub_date != '' THEN excluded.pub_date ELSE fin_documents.pub_date END,
            detail_url=CASE WHEN excluded.detail_url != '' THEN excluded.detail_url ELSE fin_documents.detail_url END,
            local_dir=excluded.local_dir,
            main_file=excluded.main_file,
            attach_count=excluded.attach_count,
            size_bytes=excluded.size_bytes,
            content_sha256=excluded.content_sha256,
            status=excluded.status,
            err=excluded.err,
            updated_at=excluded.updated_at
        """,
        (
            doc["doc_uid"],
            doc.get("domain", ""),
            doc.get("source", ""),
            doc.get("channel", ""),
            doc.get("title", ""),
            doc.get("doc_no", ""),
            doc.get("issuer", ""),
            doc.get("stock_code", ""),
            doc.get("pub_date", ""),
            doc.get("detail_url", ""),
            doc.get("local_dir", ""),
            doc.get("main_file", ""),
            int(doc.get("attach_count", 0) or 0),
            int(doc.get("size_bytes", 0) or 0),
            doc.get("content_sha256", ""),
            doc.get("status", "pending"),
            doc.get("err", ""),
            now,
            now,
        ),
    )


def upsert_attachment(conn: sqlite3.Connection, att: dict):
    conn.execute(
        """
        INSERT INTO fin_attachments (
            doc_uid, seq, file_name, file_url, local_path, size_bytes, sha256, status, err
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(doc_uid, file_url) DO UPDATE SET
            seq=excluded.seq,
            file_name=excluded.file_name,
            local_path=excluded.local_path,
            size_bytes=excluded.size_bytes,
            sha256=excluded.sha256,
            status=excluded.status,
            err=excluded.err
        """,
        (
            att["doc_uid"],
            int(att.get("seq", 1)),
            att.get("file_name", ""),
            att.get("file_url", ""),
            att.get("local_path", ""),
            int(att.get("size_bytes", 0) or 0),
            att.get("sha256", ""),
            att.get("status", "pending"),
            att.get("err", ""),
        ),
    )


def query_documents(
    conn: sqlite3.Connection,
    *,
    domain: str = "",
    source: str = "",
    status: str = "",
    q: str = "",
    page: int = 1,
    page_size: int = 30,
) -> dict:
    clauses = []
    params: list = []
    if domain:
        clauses.append("domain = ?")
        params.append(domain)
    if source:
        clauses.append("source = ?")
        params.append(source)
    if status:
        clauses.append("status = ?")
        params.append(status)
    if q:
        like = f"%{q}%"
        clauses.append(
            "(title LIKE ? OR doc_no LIKE ? OR issuer LIKE ? OR stock_code LIKE ? OR err LIKE ?)"
        )
        params.extend([like, like, like, like, like])

    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    total = conn.execute(
        f"SELECT COUNT(*) AS cnt FROM fin_documents {where}", params
    ).fetchone()["cnt"]
    offset = max(0, (page - 1) * page_size)
    rows = conn.execute(
        f"""
        SELECT * FROM fin_documents {where}
        ORDER BY pub_date DESC, updated_at DESC
        LIMIT ? OFFSET ?
        """,
        [*params, page_size, offset],
    ).fetchall()
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "rows": [dict(r) for r in rows],
    }


def make_sub_id(domain: str, source: str, params: dict) -> str:
    canonical = json.dumps(
        {"domain": domain, "source": source, "params": params or {}},
        sort_keys=True,
        ensure_ascii=False,
    )
    return "sub_" + hashlib.sha1(canonical.encode("utf-8")).hexdigest()[:12]


def add_subscription(
    conn: sqlite3.Connection,
    *,
    sub_id: str,
    name: str,
    domain: str,
    source: str,
    params: dict,
) -> bool:
    """Insert or update subscription; returns True if newly created, False if already existed."""
    existed = conn.execute(
        "SELECT sub_id FROM fin_subscriptions WHERE sub_id = ?", (sub_id,)
    ).fetchone()
    conn.execute(
        """
        INSERT INTO fin_subscriptions (sub_id, name, domain, source, params_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(sub_id) DO UPDATE SET
            name=excluded.name,
            params_json=excluded.params_json,
            enabled=1
        """,
        (sub_id, name, domain, source, json.dumps(params, ensure_ascii=False), _now()),
    )
    return existed is None


def list_subscriptions(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM fin_subscriptions ORDER BY created_at DESC"
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["params"] = json.loads(d.get("params_json") or "{}")
        except Exception:
            d["params"] = {}
        out.append(d)
    return out


def delete_subscription(conn: sqlite3.Connection, sub_id: str):
    conn.execute("DELETE FROM fin_subscriptions WHERE sub_id = ?", (sub_id,))


def update_subscription_sync(
    conn: sqlite3.Connection, sub_id: str, last_pub_date: str, new_count: int
):
    conn.execute(
        """
        UPDATE fin_subscriptions
        SET last_sync_at = ?, last_pub_date = CASE WHEN ? != '' THEN ? ELSE last_pub_date END,
            last_new_count = ?
        WHERE sub_id = ?
        """,
        (_now(), last_pub_date, last_pub_date, new_count, sub_id),
    )


def delete_documents(conn: sqlite3.Connection, doc_uids: list[str]) -> list[dict]:
    """Delete documents and attachments from SQLite, returning deleted rows for disk cleanup."""
    if not doc_uids:
        return []
    placeholders = ",".join("?" for _ in doc_uids)
    rows = conn.execute(
        f"SELECT doc_uid, domain, local_dir, main_file FROM fin_documents WHERE doc_uid IN ({placeholders})",
        doc_uids,
    ).fetchall()
    att_rows = conn.execute(
        f"SELECT doc_uid, local_path FROM fin_attachments WHERE doc_uid IN ({placeholders})",
        doc_uids,
    ).fetchall()
    att_map: dict[str, list[str]] = {}
    for ar in att_rows:
        if ar["local_path"]:
            att_map.setdefault(ar["doc_uid"], []).append(ar["local_path"])
    conn.execute(f"DELETE FROM fin_attachments WHERE doc_uid IN ({placeholders})", doc_uids)
    conn.execute(f"DELETE FROM fin_documents WHERE doc_uid IN ({placeholders})", doc_uids)
    out = []
    for r in rows:
        d = dict(r)
        d["att_paths"] = att_map.get(r["doc_uid"], [])
        out.append(d)
    return out
