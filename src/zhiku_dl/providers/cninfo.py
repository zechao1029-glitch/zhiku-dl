# -*- coding: utf-8 -*-
"""巨潮资讯网 (cninfo.com.cn) 上市公司公告检索与批量下载适配器。"""
from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path

from zhiku_dl.core.doc_saver import (
    append_index_jsonl,
    atomic_download_file,
    sanitize_name,
)
from zhiku_dl.core.fin_db import is_doc_done, upsert_document
from zhiku_dl.core.http_client import shared_client

CNINFO_BASE = "https://www.cninfo.com.cn"
QUERY_URL = f"{CNINFO_BASE}/new/hisAnnouncement/query"
STATIC_HTTPS = "https://static.cninfo.com.cn"
STATIC_HTTP = "http://static.cninfo.com.cn"

STOCK_SOURCES = [
    ("szse", f"{CNINFO_BASE}/new/data/szse_stock.json"),
    ("sse", f"{CNINFO_BASE}/new/data/sse_stock.json"),
    ("bj", f"{CNINFO_BASE}/new/data/bj_stock.json"),
]

HEADERS = {
    "Origin": CNINFO_BASE,
    "Referer": f"{CNINFO_BASE}/new/commonUrl/pageOfSearch?url=disclosure/list/search",
    "X-Requested-With": "XMLHttpRequest",
}

CNINFO_CATEGORIES = [
    {"key": "", "label": "全部公告"},
    {"key": "category_ndbg_szsh", "label": "年度报告"},
    {"key": "category_bndbg_szsh", "label": "半年度报告"},
    {"key": "category_yjdbg_szsh", "label": "一季度报告"},
    {"key": "category_sjdbg_szsh", "label": "三季度报告"},
    {"key": "category_sf_szsh", "label": "首发(IPO)/招股书"},
    {"key": "category_zf_szsh", "label": "增发/再融资"},
    {"key": "category_kzzq_szsh", "label": "可转债"},
    {"key": "category_rcjy_szsh", "label": "日常经营/重大合同"},
    {"key": "category_gszl_szsh", "label": "公司治理"},
    {"key": "category_dshgg_szsh", "label": "董事会公告"},
    {"key": "category_gddh_szsh", "label": "股东大会"},
    {"key": "category_gqbd_szsh", "label": "股权变动"},
    {"key": "category_yjygjxz_szsh", "label": "业绩预告"},
    {"key": "category_qyfpxzcs_szsh", "label": "权益分派/分红"},
    {"key": "category_fxts_szsh", "label": "风险提示"},
    {"key": "category_tbclts_szsh", "label": "退市与ST"},
]
CAT_LABEL_MAP = {c["key"]: c["label"] for c in CNINFO_CATEGORIES if c["key"]}

# 巨潮 announcementType 前缀到中文分类目录映射（优先匹配更具体的子类）
_TYPE_CODE_MAP = [
    ("010301", "年度报告"),
    ("010303", "半年度报告"),
    ("010305", "一季度报告"),
    ("010307", "三季度报告"),
    ("0105", "首发(IPO)_招股书"),
    ("0107", "增发_再融资"),
    ("0109", "可转债"),
    ("0113", "权益分派_分红"),
    ("0115", "股东大会"),
    ("0117", "董事会公告"),
    ("0119", "监事会公告"),
    ("0121", "业绩预告"),
    ("0123", "日常经营_重大合同"),
    ("0125", "公司治理"),
    ("0127", "股权变动"),
    ("0129", "风险提示"),
    ("0131", "退市与ST"),
]

_TITLE_CAT_RULES = [
    (("年度报告", "年报"), "年度报告"),
    (("半年度报告", "半年报", "中期报告"), "半年度报告"),
    (("第一季度报告", "一季度报告", "一季报"), "一季度报告"),
    (("第三季度报告", "三季度报告", "三季报"), "三季度报告"),
    (("招股说明书", "首次公开发行", "上市公告书"), "首发(IPO)_招股书"),
    (("可转换公司债券", "可转债"), "可转债"),
    (("非公开发行", "向特定对象发行", "定增", "配股"), "增发_再融资"),
    (("利润分配", "权益分派", "分红", "派息"), "权益分派_分红"),
    (("业绩预告", "业绩快报"), "业绩预告"),
    (("股权激励", "限制性股票", "股票期权"), "股权激励"),
    (("增持", "减持", "权益变动", "质押", "解禁"), "股权变动"),
    (("股东大会",), "股东大会"),
    (("董事会",), "董事会公告"),
    (("监事会",), "监事会公告"),
    (("公司章程", "制度", "规则", "治理", "独立董事"), "公司治理"),
    (("风险提示", "异常波动"), "风险提示"),
    (("退市", "*ST", "ST"), "退市与ST"),
    (("关联交易", "对外投资", "担保", "合同", "中标", "回购", "经营数据", "业绩说明会"), "日常经营_重大合同"),
]


def infer_category_label(raw_item: dict, query_category: str = "") -> str:
    """Resolve concrete Chinese category folder for an announcement (never '全部公告')."""
    if query_category and query_category in CAT_LABEL_MAP:
        return CAT_LABEL_MAP[query_category]
    title = _clean_title(raw_item.get("announcementTitle", ""))
    for kws, label in _TITLE_CAT_RULES:
        if any(k in title for k in kws):
            return label
    type_str = str(raw_item.get("announcementType") or "")
    codes = [c.strip() for c in type_str.split("||") if c.strip()]
    for prefix, label in _TYPE_CODE_MAP:
        if any(c.startswith(prefix) for c in codes):
            return label
    return "其他临时公告"

STOCK_CACHE_FILE = Path.home() / ".zhiku-dl" / "cninfo_stocks.json"
_STOCK_LOCK = threading.Lock()
_STOCK_MEM: list[dict] = []


def load_stock_list(force_refresh: bool = False) -> list[dict]:
    global _STOCK_MEM
    with _STOCK_LOCK:
        if _STOCK_MEM and not force_refresh:
            return _STOCK_MEM
        if not force_refresh and STOCK_CACHE_FILE.exists():
            age = time.time() - STOCK_CACHE_FILE.stat().st_mtime
            if age < 86400:
                try:
                    data = json.loads(STOCK_CACHE_FILE.read_text(encoding="utf-8"))
                    if isinstance(data, list) and data:
                        _STOCK_MEM = data
                        return _STOCK_MEM
                except Exception:
                    pass
        merged: list[dict] = []
        seen: set[str] = set()
        for market, url in STOCK_SOURCES:
            try:
                r = shared_client.get(url, headers={"Referer": CNINFO_BASE}, timeout=20)
                if r.status_code == 200:
                    j = r.json()
                    for item in j.get("stockList", []):
                        code = str(item.get("code", "")).strip()
                        org_id = str(item.get("orgId", "")).strip()
                        name = str(item.get("zwjc", "")).strip()
                        pinyin = str(item.get("pinyin", "")).strip().lower()
                        if code and org_id and code not in seen:
                            seen.add(code)
                            merged.append(
                                {
                                    "code": code,
                                    "orgId": org_id,
                                    "name": name,
                                    "pinyin": pinyin,
                                    "market": market,
                                    "stock_param": f"{code},{org_id}",
                                }
                            )
            except Exception:
                continue
        if merged:
            _STOCK_MEM = merged
            try:
                STOCK_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
                STOCK_CACHE_FILE.write_text(
                    json.dumps(merged, ensure_ascii=False), encoding="utf-8"
                )
            except Exception:
                pass
        return _STOCK_MEM


def search_stocks(q: str, limit: int = 20) -> list[dict]:
    q = (q or "").strip().lower()
    stocks = load_stock_list()
    if not q:
        return stocks[:limit]
    exact = []
    prefix = []
    substr = []
    for s in stocks:
        c = s["code"].lower()
        n = s["name"].lower()
        py = s["pinyin"]
        if c == q or n == q:
            exact.append(s)
        elif c.startswith(q) or n.startswith(q) or py.startswith(q):
            prefix.append(s)
        elif q in c or q in n or q in py:
            substr.append(s)
    return (exact + prefix + substr)[:limit]


def resolve_stocks_text(raw_text: str) -> list[dict]:
    """Resolve user-pasted stock codes or company names (comma/space/newline separated)."""
    tokens = [t.strip() for t in re.split(r"[\s,，;；、\n]+", raw_text or "") if t.strip()]
    stocks = load_stock_list()
    by_code = {s["code"]: s for s in stocks}
    by_name = {s["name"]: s for s in stocks}
    out = []
    seen = set()
    for tok in tokens:
        hit = by_code.get(tok) or by_name.get(tok)
        if not hit:
            matches = search_stocks(tok, limit=1)
            hit = matches[0] if matches else None
        if hit and hit["code"] not in seen:
            seen.add(hit["code"])
            out.append(hit)
    return out


def _clean_title(raw: str) -> str:
    return re.sub(r"<[^>]+>", "", raw or "").strip()


def _ms_to_date(ms) -> str:
    if not ms:
        return ""
    try:
        return datetime.fromtimestamp(int(ms) / 1000).strftime("%Y-%m-%d")
    except Exception:
        return ""


def _should_filter(
    title: str,
    *,
    exclude_summary: bool = True,
    exclude_english: bool = True,
    exclude_cancelled: bool = True,
) -> bool:
    if exclude_summary and ("摘要" in title):
        return True
    if exclude_english and ("英文版" in title or "English" in title):
        return True
    if exclude_cancelled and ("已取消" in title or "取消公告" in title):
        return True
    return False


def _post_query(
    *,
    stock: str = "",
    column: str = "szse",
    category: str = "",
    searchkey: str = "",
    se_date: str = "",
    page_num: int = 1,
    page_size: int = 30,
) -> dict:
    payload = {
        "pageNum": str(page_num),
        "pageSize": str(page_size),
        "column": column or "szse",
        "tabName": "fulltext",
        "plate": "",
        "stock": stock,
        "searchkey": searchkey,
        "category": category,
        "trade": "",
        "seDate": se_date,
        "sortName": "",
        "sortType": "",
        "isHLtitle": "false",
    }
    r = shared_client.post(QUERY_URL, data=payload, headers=HEADERS, timeout=25)
    if r.status_code != 200:
        raise RuntimeError(f"巨潮接口返回 HTTP {r.status_code}")
    return r.json()


def search_announcements(
    *,
    stock: str = "",
    column: str = "szse",
    category: str = "",
    searchkey: str = "",
    start_date: str = "",
    end_date: str = "",
    page_num: int = 1,
    page_size: int = 30,
    exclude_summary: bool = True,
    exclude_english: bool = True,
    exclude_cancelled: bool = True,
) -> dict:
    se_date = f"{start_date}~{end_date}" if (start_date and end_date) else ""
    data = _post_query(
        stock=stock,
        column=column,
        category=category,
        searchkey=searchkey,
        se_date=se_date,
        page_num=page_num,
        page_size=page_size,
    )
    raw_items = data.get("announcements") or []
    items = []
    for it in raw_items:
        title = _clean_title(it.get("announcementTitle", ""))
        if _should_filter(
            title,
            exclude_summary=exclude_summary,
            exclude_english=exclude_english,
            exclude_cancelled=exclude_cancelled,
        ):
            continue
        adj = (it.get("adjunctUrl") or "").lstrip("/")
        if not adj:
            continue
        ann_id = str(it.get("announcementId", ""))
        pub_date = _ms_to_date(it.get("announcementTime"))
        items.append(
            {
                "doc_uid": f"cninfo:{ann_id}",
                "announcementId": ann_id,
                "secCode": str(it.get("secCode") or "").strip(),
                "secName": str(it.get("secName") or "").strip(),
                "title": title,
                "pub_date": pub_date,
                "adjunctUrl": adj,
                "adjunctType": str(it.get("adjunctType") or "PDF").upper(),
                "file_url": f"{STATIC_HTTPS}/{adj}",
                "category_label": infer_category_label(it, category),
            }
        )
    return {
        "total": int(data.get("totalAnnouncement") or 0),
        "total_pages": int(data.get("totalpages") or 0),
        "page_num": page_num,
        "page_size": page_size,
        "items": items,
    }


def _parse_d(s: str) -> date:
    return datetime.strptime(s, "%Y-%m-%d").date()


def collect_announcements_sliced(
    *,
    stock: str = "",
    column: str = "szse",
    category: str = "",
    searchkey: str = "",
    start_date: str = "",
    end_date: str = "",
    exclude_summary: bool = True,
    exclude_english: bool = True,
    exclude_cancelled: bool = True,
    ctx=None,
) -> list[dict]:
    """Enumerate all announcements with automatic date bisection when total > 2500."""
    collected: list[dict] = []
    seen_ids: set[str] = set()

    # If no date range specified, try querying directly first; only slice if > 2500
    if not start_date and not end_date:
        first = search_announcements(
            stock=stock,
            column=column,
            category=category,
            searchkey=searchkey,
            start_date="",
            end_date="",
            page_num=1,
            page_size=30,
            exclude_summary=exclude_summary,
            exclude_english=exclude_english,
            exclude_cancelled=exclude_cancelled,
        )
        total = first["total"]
        if total == 0:
            return []
        if total <= 2500:
            for it in first["items"]:
                if it["doc_uid"] not in seen_ids:
                    seen_ids.add(it["doc_uid"])
                    collected.append(it)
            total_pages = min(100, (total + 29) // 30)
            for p in range(2, total_pages + 1):
                if ctx and (ctx.should_stop() or not ctx.wait_if_paused()):
                    break
                res = search_announcements(
                    stock=stock,
                    column=column,
                    category=category,
                    searchkey=searchkey,
                    start_date="",
                    end_date="",
                    page_num=p,
                    page_size=30,
                    exclude_summary=exclude_summary,
                    exclude_english=exclude_english,
                    exclude_cancelled=exclude_cancelled,
                )
                for it in res["items"]:
                    if it["doc_uid"] not in seen_ids:
                        seen_ids.add(it["doc_uid"])
                        collected.append(it)
            return collected
        start_date = "2000-01-01"
        end_date = date.today().strftime("%Y-%m-%d")
    else:
        today = date.today()
        end_date = end_date or today.strftime("%Y-%m-%d")
        start_date = start_date or "2000-01-01"

    def _walk_range(d1: date, d2: date):
        if ctx and ctx.should_stop():
            return
        if ctx and not ctx.wait_if_paused():
            return
        s1, s2 = d1.strftime("%Y-%m-%d"), d2.strftime("%Y-%m-%d")
        first = search_announcements(
            stock=stock,
            column=column,
            category=category,
            searchkey=searchkey,
            start_date=s1,
            end_date=s2,
            page_num=1,
            page_size=30,
            exclude_summary=exclude_summary,
            exclude_english=exclude_english,
            exclude_cancelled=exclude_cancelled,
        )
        total = first["total"]
        if total == 0:
            return
        if total > 2500 and d1 < d2:
            mid = d1 + (d2 - d1) // 2
            if ctx:
                ctx.log(f"区间 {s1}~{s2} 共 {total} 条超过单次上限，自动细分日期拉取...")
            _walk_range(d1, mid)
            _walk_range(mid + timedelta(days=1), d2)
            return

        for it in first["items"]:
            if it["doc_uid"] not in seen_ids:
                seen_ids.add(it["doc_uid"])
                collected.append(it)

        total_pages = min(100, (total + 29) // 30)
        for p in range(2, total_pages + 1):
            if ctx and (ctx.should_stop() or not ctx.wait_if_paused()):
                return
            res = search_announcements(
                stock=stock,
                column=column,
                category=category,
                searchkey=searchkey,
                start_date=s1,
                end_date=s2,
                page_num=p,
                page_size=30,
                exclude_summary=exclude_summary,
                exclude_english=exclude_english,
                exclude_cancelled=exclude_cancelled,
            )
            for it in res["items"]:
                if it["doc_uid"] not in seen_ids:
                    seen_ids.add(it["doc_uid"])
                    collected.append(it)

    _walk_range(_parse_d(start_date), _parse_d(end_date))
    return collected


def _target_pdf_path(out_dir: Path, item: dict) -> Path:
    code = sanitize_name(item.get("secCode") or "000000", 20)
    name = sanitize_name(item.get("secName") or "未知公司", 30)
    cat = sanitize_name(item.get("category_label") or "综合公告", 30)
    pub = item.get("pub_date") or "未知日期"
    title = sanitize_name(item.get("title") or "未命名公告", 95)
    ann_id = sanitize_name(item.get("announcementId") or "", 20)
    ext = Path(item.get("adjunctUrl", "")).suffix.lower()
    if not ext or len(ext) > 6:
        ext = ".pdf"
    fname = f"{pub}_{title}_{ann_id}{ext}"
    return out_dir / f"{code}_{name}" / cat / fname


def _fmt_size(sz: int) -> str:
    if sz >= 1024 * 1024:
        return f"{sz / (1024 * 1024):.2f} MB"
    return f"{max(1, round(sz / 1024))} KB"


def run_download_items(
    items: list[dict],
    *,
    out_dir: Path,
    db_fn,
    ctx,
    max_workers: int = 4,
    early_stop_n: int = 0,
) -> int:
    """Download a list of announcement items concurrently with SQLite dedup."""
    ctx.set_target(len(items))
    new_count = 0
    already_count = 0
    done_streak = 0

    # Pre-filter already downloaded
    todo: list[dict] = []
    with db_fn() as conn:
        for it in items:
            if is_doc_done(conn, it["doc_uid"], out_dir=out_dir):
                ctx.inc_progress(already=1)
                already_count += 1
                done_streak += 1
                if len(items) <= 30:
                    ctx.log(f"↷ [已存在跳过] {it.get('secCode', '')} {it.get('secName', '')} - {it['title']} ({it.get('pub_date', '')})")
                if early_stop_n > 0 and done_streak >= early_stop_n:
                    ctx.log(f"连续 {early_stop_n} 条已存在本地，增量同步提前完成")
                    break
            else:
                done_streak = 0
                todo.append(it)

    if todo:
        ctx.log(f"待下载 {len(todo)} 份（已跳过本地已有 {already_count} 份）")
    elif items:
        ctx.log(f"全部 {len(items)} 份公告均已在本地，无需重复下载", "ok")

    if not todo or ctx.should_stop():
        return 0

    def _one(it: dict):
        if ctx.should_stop() or not ctx.wait_if_paused():
            return ("stopped", it, 0, "", "")
        dest = _target_pdf_path(out_dir, it)
        adj = it["adjunctUrl"]
        urls = [f"{STATIC_HTTPS}/{adj}", f"{STATIC_HTTP}/{adj}"]
        last_err = ""
        for u in urls:
            try:
                sz, sha = atomic_download_file(shared_client, u, dest, timeout=60)
                return ("done", it, sz, sha, dest.relative_to(out_dir).as_posix())
            except Exception as e:
                last_err = str(e)
        return ("failed", it, 0, "", last_err)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [pool.submit(_one, it) for it in todo]
        for fut in as_completed(futs):
            if ctx.should_stop():
                break
            status_str, it, sz, sha, extra = fut.result()
            if status_str == "stopped":
                continue
            if status_str == "done":
                new_count += 1
                with db_fn() as conn:
                    upsert_document(
                        conn,
                        {
                            "doc_uid": it["doc_uid"],
                            "domain": "cninfo",
                            "source": "cninfo",
                            "channel": it.get("category_label", ""),
                            "title": it["title"],
                            "issuer": it.get("secName", ""),
                            "stock_code": it.get("secCode", ""),
                            "pub_date": it.get("pub_date", ""),
                            "detail_url": it["file_url"],
                            "local_dir": str(Path(extra).parent.as_posix()),
                            "main_file": extra,
                            "attach_count": 0,
                            "size_bytes": sz,
                            "content_sha256": sha,
                            "status": "done",
                            "err": "",
                        },
                    )
                append_index_jsonl(
                    out_dir,
                    {
                        "doc_uid": it["doc_uid"],
                        "source": "cninfo",
                        "stock_code": it.get("secCode", ""),
                        "stock_name": it.get("secName", ""),
                        "category": it.get("category_label", ""),
                        "title": it["title"],
                        "pub_date": it.get("pub_date", ""),
                        "file": extra,
                        "url": it["file_url"],
                    },
                )
                ctx.inc_progress(
                    done=1,
                    bytes_delta=sz,
                    current_item=f"{it.get('secName', '')} - {it['title']}",
                )
                ctx.log(
                    f"✅ [{new_count}/{len(todo)}] {it.get('secCode', '')} {it.get('secName', '')} - {it['title']} ({it.get('pub_date', '')}, {_fmt_size(sz)})",
                    "ok",
                )
            else:
                with db_fn() as conn:
                    upsert_document(
                        conn,
                        {
                            "doc_uid": it["doc_uid"],
                            "domain": "cninfo",
                            "source": "cninfo",
                            "channel": it.get("category_label", ""),
                            "title": it["title"],
                            "issuer": it.get("secName", ""),
                            "stock_code": it.get("secCode", ""),
                            "pub_date": it.get("pub_date", ""),
                            "detail_url": it["file_url"],
                            "status": "failed",
                            "err": extra,
                        },
                    )
                ctx.inc_progress(failed=1, current_item=it["title"])
                ctx.log(f"下载失败：{it['title']}（{extra}）", "err")
    return new_count
