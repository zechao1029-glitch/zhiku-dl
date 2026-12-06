#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
国家法律法规数据库 (flk.npc.gov.cn) 检索预览与全量/批量下载模块。

流程：
  1. POST /law-search/search/list 实时检索预览，或全量/按条件枚举 -> 写入 index.jsonl / index.csv
  2. 分批调用 POST /law-search/download/batch 获取 OBS 预签名 .docx 下载地址
  3. 并发下载 .docx 到按法律性质分类组织的目录，支持断点续传、暂停/继续/停止与失败重试
"""
from __future__ import annotations

import csv
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import certifi
import requests
from requests.adapters import HTTPAdapter

BASE = "https://flk.npc.gov.cn"
LIST_API = f"{BASE}/law-search/search/list"
BATCH_API = f"{BASE}/law-search/download/batch"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0 Safari/537.36"
    ),
    "Referer": f"{BASE}/search",
    "Content-Type": "application/json",
}
VERIFY = certifi.where()

PAGE_SIZE = 1000
BATCH_SIZE = 500
DEFAULT_CONCURRENCY = 16
RETRY = 4

SXX_LABEL = {1: "已废止", 2: "已修改", 3: "有效", 4: "尚未生效"}

# 国家法律法规数据库常用大类与 flfgCodeId 映射
LAW_CATEGORIES = [
    {"key": "all", "label": "全部法规", "codes": []},
    {"key": "xf", "label": "宪法", "codes": [100]},
    {"key": "fl", "label": "法律", "codes": [110, 120, 130, 140, 150, 155, 160, 170, 190, 195, 200]},
    {"key": "xzfg", "label": "行政法规", "codes": [210, 215]},
    {"key": "jcfg", "label": "监察法规", "codes": [220]},
    {"key": "sfjs", "label": "司法解释", "codes": [320, 330, 340]},
    {"key": "dffg", "label": "地方性法规", "codes": [230, 260, 270, 290, 300, 305, 310]},
]
CATEGORY_CODES = {c["key"]: c["codes"] for c in LAW_CATEGORIES}

ILLEGAL = re.compile(r'[\\/:*?"<>|\x00-\x1f]')

LAWS_SCHEMA = """
CREATE TABLE IF NOT EXISTS laws (
    bbbs TEXT PRIMARY KEY,
    title TEXT,
    flxz TEXT,
    zdjg_name TEXT,
    gbrq TEXT,
    sxrq TEXT,
    sxx INTEGER,
    sxx_label TEXT,
    file TEXT,
    size_k INTEGER DEFAULT 0,
    status TEXT DEFAULT 'pending',
    ts TEXT,
    err TEXT
);
CREATE INDEX IF NOT EXISTS idx_laws_status ON laws(status);
CREATE INDEX IF NOT EXISTS idx_laws_flxz ON laws(flxz);
CREATE INDEX IF NOT EXISTS idx_laws_sxx ON laws(sxx);
"""


def sanitize(name: str, maxlen: int = 140) -> str:
    name = ILLEGAL.sub("_", str(name or "")).strip().rstrip(".")
    if len(name) > maxlen:
        name = name[:maxlen].rstrip()
    return name or "unnamed"


def target_path(out_dir: Path, rec: dict) -> Path:
    cat = sanitize(rec.get("flxz") or "未分类", 60)
    title = sanitize(rec.get("title") or "未命名", 110)
    date = (rec.get("gbrq") or "").replace("-", "")
    bbbs8 = (rec.get("bbbs") or "xxxx")[:8]
    fname = f"{title}_{date}_{bbbs8}.docx"
    return out_dir / cat / fname


def rel_file_path(out_dir: Path, path: Path) -> str:
    try:
        return path.relative_to(out_dir).as_posix()
    except Exception:
        return path.name


def api_post(url: str, payload, timeout: int = 60, retry: int = RETRY):
    """带重试的 JSON POST，返回解析后的 dict。"""
    last = None
    for i in range(retry):
        try:
            r = requests.post(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=HEADERS,
                verify=VERIFY,
                timeout=timeout,
            )
            if r.status_code == 200:
                return r.json()
            last = f"HTTP {r.status_code}"
        except Exception as e:
            last = str(e)
        if i < retry - 1:
            time.sleep(1.5 * (i + 1))
    raise RuntimeError(f"POST {url} failed: {last}")


def build_list_payload(
    search_content: str = "",
    category: str = "all",
    flfg_codes: list[int] | None = None,
    sxx: list[int] | None = None,
    order: str = "-1",
    page_num: int = 1,
    page_size: int = 20,
    search_type: int = 2,
) -> dict:
    codes = list(flfg_codes) if flfg_codes else list(CATEGORY_CODES.get(category or "all", []))
    return {
        "searchRange": 1,
        "searchType": search_type,
        "flfgCodeId": codes,
        "zdjgCodeId": [],
        "sxx": [int(x) for x in (sxx or []) if str(x).isdigit()],
        "searchContent": (search_content or "").strip(),
        "orderByParam": {"order": "-1" if str(order) != "1" else "1", "sort": ""},
        "pageNum": max(1, int(page_num)),
        "pageSize": max(1, min(int(page_size), PAGE_SIZE)),
    }


def search_laws(
    search_content: str = "",
    category: str = "all",
    flfg_codes: list[int] | None = None,
    sxx: list[int] | None = None,
    order: str = "-1",
    page_num: int = 1,
    page_size: int = 20,
) -> dict:
    """实时检索国家法律法规数据库单页结果。"""
    payload = build_list_payload(
        search_content=search_content,
        category=category,
        flfg_codes=flfg_codes,
        sxx=sxx,
        order=order,
        page_num=page_num,
        page_size=page_size,
    )
    data = api_post(LIST_API, payload, timeout=30)
    rows = data.get("rows") or []
    items = []
    for r in rows:
        items.append({
            "bbbs": r.get("bbbs") or "",
            "title": r.get("title") or "",
            "flxz": r.get("flxz") or "未分类",
            "zdjgName": r.get("zdjgName") or "",
            "gbrq": r.get("gbrq") or "",
            "sxrq": r.get("sxrq") or "",
            "sxx": r.get("sxx"),
            "sxx_label": SXX_LABEL.get(r.get("sxx"), ""),
            "flfgCodeId": r.get("flfgCodeId"),
            "zdjgCodeId": r.get("zdjgCodeId"),
        })
    return {
        "total": int(data.get("total") or 0),
        "page": page_num,
        "page_size": page_size,
        "items": items,
    }


def write_index_files(out_dir: Path, rows: list[dict]):
    """写入 index.jsonl 与 index.csv（与原脚本完全一致）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    jsonl = out_dir / "index.jsonl"
    csv_path = out_dir / "index.csv"
    with jsonl.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    fields = [
        "bbbs", "title", "flxz", "zdjgName", "gbrq", "sxrq", "sxx",
        "sxx_label", "flfgCodeId", "zdjgCodeId",
    ]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({
                "bbbs": r.get("bbbs"),
                "title": r.get("title"),
                "flxz": r.get("flxz"),
                "zdjgName": r.get("zdjgName"),
                "gbrq": r.get("gbrq"),
                "sxrq": r.get("sxrq"),
                "sxx": r.get("sxx"),
                "sxx_label": SXX_LABEL.get(r.get("sxx"), ""),
                "flfgCodeId": r.get("flfgCodeId"),
                "zdjgCodeId": r.get("zdjgCodeId"),
            })


def load_index_jsonl(out_dir: Path) -> list[dict]:
    jsonl = out_dir / "index.jsonl"
    if not jsonl.exists():
        return []
    rows = []
    with jsonl.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def dedup_rows(rows: list[dict]) -> list[dict]:
    seen = set()
    out = []
    for r in rows:
        b = r.get("bbbs")
        if b and b not in seen:
            seen.add(b)
            out.append(r)
    return out


class LawDownloadManager:
    """法律法规后台下载管理器：支持单选/按条件/全量下载、并发控制、暂停继续停止、SQLite 持久化。"""

    def __init__(self, db_factory, dir_getter):
        self._db_factory = db_factory
        self._dir_getter = dir_getter
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.worker_thread: threading.Thread | None = None
        self.status = {
            "running": False,
            "paused": False,
            "phase": "idle",        # idle / indexing / downloading / done / stopped / error
            "mode": "",             # selected / query / full
            "desc": "",
            "total": 0,
            "indexed": 0,
            "done": 0,
            "already": 0,
            "failed": 0,
            "speed": 0.0,
            "eta_sec": 0,
            "elapsed_sec": 0,
            "logs": [],
        }

    def log(self, msg: str, level: str = "info"):
        ts = datetime.now().strftime("%H:%M:%S")
        with self.lock:
            self.status["logs"].append({"t": ts, "l": level, "m": msg})
            if len(self.status["logs"]) > 400:
                self.status["logs"] = self.status["logs"][-400:]

    def get_status(self) -> dict:
        with self.lock:
            s = dict(self.status)
            s["logs"] = list(self.status["logs"])
            return s

    def clear_logs(self):
        with self.lock:
            self.status["logs"] = []

    def pause(self):
        with self.lock:
            if self.status["running"]:
                self.status["paused"] = True
                self.log("⏸️ 已暂停法律法规下载", "warn")

    def resume(self):
        with self.lock:
            if self.status["running"] and self.status["paused"]:
                self.status["paused"] = False
                self.log("▶️ 已继续法律法规下载", "info")

    def stop(self):
        self.stop_event.set()
        with self.lock:
            self.status["paused"] = False
            if self.status["running"]:
                self.log("🛑 正在停止法律法规下载任务...", "warn")

    def _wait_if_paused(self) -> bool:
        while not self.stop_event.is_set():
            with self.lock:
                if not self.status["paused"]:
                    return True
            time.sleep(0.25)
        return False

    def _upsert_law_db(self, rec: dict, rel_path: str, size_k: int, status_val: str, err: str = ""):
        try:
            with self._db_factory() as c:
                c.execute(
                    "INSERT INTO laws(bbbs,title,flxz,zdjg_name,gbrq,sxrq,sxx,sxx_label,file,size_k,status,ts,err) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(bbbs) DO UPDATE SET "
                    "title=excluded.title, flxz=excluded.flxz, zdjg_name=excluded.zdjg_name, "
                    "gbrq=excluded.gbrq, sxrq=excluded.sxrq, sxx=excluded.sxx, sxx_label=excluded.sxx_label, "
                    "file=excluded.file, size_k=excluded.size_k, status=excluded.status, "
                    "ts=excluded.ts, err=excluded.err",
                    (
                        rec.get("bbbs") or "",
                        rec.get("title") or "",
                        rec.get("flxz") or "未分类",
                        rec.get("zdjgName") or "",
                        rec.get("gbrq") or "",
                        rec.get("sxrq") or "",
                        rec.get("sxx"),
                        SXX_LABEL.get(rec.get("sxx"), ""),
                        rel_path,
                        size_k,
                        status_val,
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                        err,
                    ),
                )
        except Exception:
            pass

    def _download_one(self, session: requests.Session, url: str, path: Path) -> tuple[bool, int | str]:
        for i in range(RETRY):
            if self.stop_event.is_set():
                return False, "stopped"
            try:
                r = session.get(url, verify=VERIFY, timeout=90)
                if r.status_code != 200:
                    raise RuntimeError(f"HTTP {r.status_code}")
                data = r.content
                if not data or len(data) < 64:
                    raise RuntimeError("empty/small body")
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(path.suffix + ".part")
                tmp.write_bytes(data)
                os.replace(tmp, path)
                return True, len(data)
            except Exception as e:
                if i == RETRY - 1:
                    return False, str(e)
                time.sleep(1.0 * (i + 1))
        return False, "unknown"

    def start_task(
        self,
        mode: str,
        records: list[dict] | None = None,
        search_content: str = "",
        category: str = "all",
        sxx: list[int] | None = None,
        order: str = "-1",
        limit: int = 0,
        refresh_index: bool = False,
        concurrency: int = DEFAULT_CONCURRENCY,
    ) -> tuple[bool, str]:
        with self.lock:
            if self.status["running"]:
                return False, "已有法律法规下载任务正在运行，请先停止或等待完成"
            self.stop_event.clear()
            desc_map = {
                "selected": f"已选 {len(records or [])} 条法规",
                "query": f"条件下载：{search_content or category or '全部'}",
                "full": "全量国家法律法规库" + ("（刷新索引）" if refresh_index else ""),
            }
            self.status.update({
                "running": True,
                "paused": False,
                "phase": "indexing" if mode in ("query", "full") else "downloading",
                "mode": mode,
                "desc": desc_map.get(mode, mode),
                "total": len(records or []) if mode == "selected" else 0,
                "indexed": 0,
                "done": 0,
                "already": 0,
                "failed": 0,
                "speed": 0.0,
                "eta_sec": 0,
                "elapsed_sec": 0,
            })

        t = threading.Thread(
            target=self._run_worker,
            kwargs={
                "mode": mode,
                "records": list(records or []),
                "search_content": search_content,
                "category": category,
                "sxx": list(sxx or []),
                "order": order,
                "limit": max(0, int(limit or 0)),
                "refresh_index": bool(refresh_index),
                "concurrency": max(1, min(int(concurrency or DEFAULT_CONCURRENCY), 32)),
            },
            daemon=True,
        )
        self.worker_thread = t
        t.start()
        return True, "任务已启动"

    def _enumerate_records(
        self,
        out_dir: Path,
        mode: str,
        search_content: str,
        category: str,
        sxx: list[int],
        order: str,
        limit: int,
        refresh_index: bool,
    ) -> list[dict]:
        is_full = mode == "full" and not search_content and category in ("", "all") and not sxx
        if is_full and not refresh_index:
            cached = load_index_jsonl(out_dir)
            if cached:
                self.log(f"[index] 复用已有全量索引：{len(cached)} 条 ({out_dir / 'index.jsonl'})")
                return cached[:limit] if limit else cached

        self.log("[index] 开始枚举法律法规索引...")
        all_rows: list[dict] = []
        page = 1
        total = None
        while not self.stop_event.is_set():
            if not self._wait_if_paused():
                break
            payload = build_list_payload(
                search_content="" if is_full else search_content,
                category="all" if is_full else category,
                sxx=[] if is_full else sxx,
                order=order,
                page_num=page,
                page_size=PAGE_SIZE,
            )
            data = api_post(LIST_API, payload, timeout=60)
            total = int(data.get("total") or 0)
            rows = data.get("rows") or []
            if not rows:
                break
            all_rows.extend(rows)
            with self.lock:
                self.status["indexed"] = len(all_rows)
                self.status["total"] = min(total, limit) if limit else total
            self.log(f"[index] 第 {page} 页：+{len(rows)} 条，累计 {len(all_rows)} / {total}")
            if limit and len(all_rows) >= limit:
                break
            if len(all_rows) >= total or len(rows) < PAGE_SIZE:
                break
            page += 1
            time.sleep(0.2)

        dedup = dedup_rows(all_rows)
        if is_full and not self.stop_event.is_set() and not limit:
            write_index_files(out_dir, dedup)
            self.log(f"[index] 索引已写入 index.jsonl 与 index.csv（去重后 {len(dedup)} 条）", "ok")
        if limit:
            dedup = dedup[:limit]
        return dedup

    def _run_worker(
        self,
        mode: str,
        records: list[dict],
        search_content: str,
        category: str,
        sxx: list[int],
        order: str,
        limit: int,
        refresh_index: bool,
        concurrency: int,
    ):
        t0 = time.time()
        out_dir = Path(self._dir_getter())
        out_dir.mkdir(parents=True, exist_ok=True)
        failed_list: list[tuple[str, str, str]] = []

        try:
            if mode in ("query", "full"):
                rows = self._enumerate_records(
                    out_dir, mode, search_content, category, sxx, order, limit, refresh_index
                )
            else:
                rows = dedup_rows(records)

            if self.stop_event.is_set():
                with self.lock:
                    self.status["phase"] = "stopped"
                self.log("🛑 法律法规下载已停止", "warn")
                return

            if not rows:
                with self.lock:
                    self.status["phase"] = "done"
                self.log("没有匹配的可下载法规记录", "warn")
                return

            # 过滤本地已存在（断点续传）
            pending = []
            already_cnt = 0
            for r in rows:
                p = target_path(out_dir, r)
                if p.exists() and p.stat().st_size > 64:
                    already_cnt += 1
                    self._upsert_law_db(
                        r, rel_file_path(out_dir, p), max(1, p.stat().st_size // 1024), "done", ""
                    )
                else:
                    pending.append(r)

            with self.lock:
                self.status["phase"] = "downloading"
                self.status["total"] = len(rows)
                self.status["already"] = already_cnt
                self.status["done"] = 0
                self.status["failed"] = 0

            self.log(
                f"共 {len(rows)} 条法规，本地已有 {already_cnt} 条（跳过），待下载 {len(pending)} 条，"
                f"并发 {concurrency}，目录：{out_dir}"
            )

            if not pending:
                with self.lock:
                    self.status["phase"] = "done"
                    self.status["elapsed_sec"] = int(time.time() - t0)
                self.log("✅ 全部法规已在本地，无需重复下载", "ok")
                return

            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=concurrency + 4, pool_maxsize=concurrency + 4)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            session.headers.update({
                "User-Agent": HEADERS["User-Agent"],
                "Referer": HEADERS["Referer"],
            })

            dl_start = time.time()
            processed = 0
            done_cnt = 0

            try:
                for start in range(0, len(pending), BATCH_SIZE):
                    if self.stop_event.is_set() or not self._wait_if_paused():
                        break
                    batch = pending[start:start + BATCH_SIZE]
                    payload = [{"bbbs": r["bbbs"], "format": "docx"} for r in batch]
                    try:
                        res = api_post(BATCH_API, payload, timeout=90)
                    except Exception as e:
                        self.log(f"[batch] 第 {start + 1}-{start + len(batch)} 批取地址失败：{e}", "err")
                        for r in batch:
                            failed_list.append((r["bbbs"], r.get("title", ""), f"batch_api:{e}"))
                            self._upsert_law_db(r, "", 0, "failed", f"batch_api:{e}")
                            processed += 1
                        with self.lock:
                            self.status["failed"] = len(failed_list)
                        continue

                    data_list = res.get("data") or []
                    urls = [d.get("url") if isinstance(d, dict) else None for d in data_list]
                    if len(urls) < len(batch):
                        urls.extend([None] * (len(batch) - len(urls)))

                    tasks = []
                    for r, url in zip(batch, urls):
                        p = target_path(out_dir, r)
                        if p.exists() and p.stat().st_size > 64:
                            already_cnt += 1
                            processed += 1
                            continue
                        if not url:
                            failed_list.append((r["bbbs"], r.get("title", ""), "no_url"))
                            self._upsert_law_db(r, "", 0, "failed", "无下载地址")
                            processed += 1
                            continue
                        tasks.append((r, url, p))

                    if tasks:
                        with ThreadPoolExecutor(max_workers=concurrency) as pool:
                            fut_map = {
                                pool.submit(self._download_one, session, u, p): (r, p)
                                for r, u, p in tasks
                            }
                            for fut in as_completed(fut_map):
                                r, p = fut_map[fut]
                                ok, info = fut.result()
                                processed += 1
                                if ok:
                                    done_cnt += 1
                                    size_k = max(1, int(info) // 1024)
                                    self._upsert_law_db(r, rel_file_path(out_dir, p), size_k, "done", "")
                                elif info != "stopped":
                                    failed_list.append((r["bbbs"], r.get("title", ""), str(info)))
                                    self._upsert_law_db(r, "", 0, "failed", str(info))

                                elapsed = max(0.1, time.time() - dl_start)
                                spd = round(processed / elapsed, 2)
                                rem = max(0, len(pending) - processed)
                                eta = int(rem / spd) if spd > 0 else 0
                                with self.lock:
                                    self.status["done"] = done_cnt
                                    self.status["already"] = already_cnt
                                    self.status["failed"] = len(failed_list)
                                    self.status["speed"] = spd
                                    self.status["eta_sec"] = eta
                                    self.status["elapsed_sec"] = int(time.time() - t0)

                    self.log(
                        f"[dl] 进度 {done_cnt + already_cnt}/{len(rows)}（本次成功 {done_cnt}，跳过 {already_cnt}，失败 {len(failed_list)}）"
                    )
                    time.sleep(0.15)
            finally:
                session.close()

            if failed_list:
                fail_path = out_dir / "_failed.txt"
                with fail_path.open("w", encoding="utf-8") as f:
                    for bbbs, title, msg in failed_list:
                        f.write(f"{bbbs}\t{title}\t{msg}\n")

            with self.lock:
                self.status["phase"] = "stopped" if self.stop_event.is_set() else "done"
                self.status["elapsed_sec"] = int(time.time() - t0)
            if self.stop_event.is_set():
                self.log(f"🛑 已停止。本次成功 {done_cnt}，跳过 {already_cnt}，失败 {len(failed_list)}", "warn")
            else:
                self.log(f"✅ 下载完成！本次成功 {done_cnt}，跳过 {already_cnt}，失败 {len(failed_list)}", "ok")
        except Exception as e:
            with self.lock:
                self.status["phase"] = "error"
                self.status["elapsed_sec"] = int(time.time() - t0)
            self.log(f"❌ 法律法规下载异常：{e}", "err")
        finally:
            with self.lock:
                self.status["running"] = False
                self.status["paused"] = False
