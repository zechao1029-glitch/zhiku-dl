# -*- coding: utf-8 -*-
"""三大证券交易所（上交所 SSE / 深交所 SZSE / 北交所 BSE）业务规则与监管公告适配器。"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import urljoin

from zhiku_dl.core.doc_saver import extract_doc_no
from zhiku_dl.core.http_client import shared_client
from zhiku_dl.providers.gov_common import (
    fetch_html,
    make_doc_uid,
    normalize_date,
    parse_static_list_page,
    run_bundle_batch,
)

CHANNELS_FILE = Path(__file__).resolve().parent.parent / "data" / "fin_channels.json"

SSE_HEADERS = {
    "Referer": "https://www.sse.com.cn/",
    "Origin": "https://www.sse.com.cn",
}
SZSE_HEADERS = {
    "Referer": "https://www.szse.cn/",
    "Origin": "https://www.szse.cn",
}
BSE_HEADERS = {
    "Referer": "https://www.bse.cn/",
    "Origin": "https://www.bse.cn",
    "X-Requested-With": "XMLHttpRequest",
}


def get_exchange_channels() -> list[dict]:
    data = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
    return [{"key": k, **v} for k, v in data.get("exchanges", {}).items()]


def _strip_jsonp(text: str):
    s = text.strip()
    if s.startswith(("{", "[")):
        return json.loads(s)
    m = re.match(r"^[a-zA-Z0-9_$]+\((.*)\);?$", s, re.S)
    if m:
        return json.loads(m.group(1))
    raise ValueError("无法解析 JSONP 响应")


def _list_sse(cfg: dict, page: int, page_size: int) -> tuple[int, list[dict]]:
    base = cfg["url"].rstrip("/") + "/"
    page_url = base if page <= 1 else f"{base}index_{page}.shtml"
    try:
        html_text = fetch_html(page_url, headers=SSE_HEADERS)
    except Exception:
        if page > 1:
            return 0, []
        raise
    items = parse_static_list_page(
        html_text,
        page_url=page_url,
        source="sse",
        domain="regulators",
        channel=cfg["label"],
        issuer="上交所",
    )
    # Estimate total generously if full page returned so pagination works smoothly
    total = len(items) if len(items) < 15 else (page + 2) * len(items)
    return total, items[:page_size]


def _list_szse(cfg: dict, page: int, page_size: int, keyword: str = "") -> tuple[int, list[dict]]:
    url = "https://www.szse.cn/api/search/content"
    payload = {
        "keyword": keyword or "",
        "range": "site",
        "channelCode": cfg["channel_code"],
        "currentPage": str(page),
        "pageSize": str(page_size),
    }
    r = shared_client.post(url, data=payload, headers=SZSE_HEADERS, timeout=25)
    if r.status_code != 200:
        raise RuntimeError(f"深交所接口返回 HTTP {r.status_code}")
    j = r.json()
    total = int(j.get("totalSize") or 0)
    rows = j.get("data") or []
    items = []
    for row in rows:
        title = re.sub(r"<[^>]+>", "", str(row.get("doctitle") or "")).strip()
        raw_url = str(row.get("docpuburl") or "").strip()
        if not title or not raw_url:
            continue
        abs_url = urljoin("https://www.szse.cn/", raw_url)
        pub_ts = row.get("docpubtime")
        pub_date = ""
        if pub_ts:
            try:
                pub_date = datetime.fromtimestamp(int(pub_ts) / 1000).strftime("%Y-%m-%d")
            except Exception:
                pub_date = normalize_date(str(pub_ts))
        if not pub_date:
            pub_date = normalize_date(raw_url)
        items.append(
            {
                "doc_uid": make_doc_uid("szse", abs_url, str(row.get("id") or "")),
                "domain": "regulators",
                "source": "szse",
                "channel": cfg["label"],
                "issuer": "深交所",
                "title": title,
                "doc_no": extract_doc_no(f"{title} {row.get('doccontent', '')}"),
                "pub_date": pub_date,
                "detail_url": abs_url,
            }
        )
    return total, items


def _get_bse_cookie() -> str:
    r0 = shared_client.get("https://www.bse.cn/", timeout=15)
    m = re.search(r'cookie="(C3VK=[^;"]+)', r0.text)
    return m.group(1) if m else ""


def _list_bse(cfg: dict, page: int, page_size: int, keyword: str = "") -> tuple[int, list[dict]]:
    ck = _get_bse_cookie()
    hdrs = {**BSE_HEADERS, **({"Cookie": ck} if ck else {})}
    bse_page = max(0, page - 1)
    kind = cfg["type"]

    if kind == "bse_supervision":
        r = shared_client.post(
            "https://www.bse.cn/AnnouncementController/infoResult.do",
            data={
                "page": str(bse_page),
                "pageSize": str(page_size),
                "announcementYn": "1",
                "newThreeArray[]": "3",
                "keyword": keyword or "",
            },
            headers=hdrs,
            timeout=25,
        )
        arr = _strip_jsonp(r.text)
        pl = (arr[0] if isinstance(arr, list) and arr else {}).get("pageList") or {}
        total = int(pl.get("totalElements") or 0)
        rows = pl.get("content") or []
        items = []
        for row in rows:
            title = str(row.get("title") or row.get("announcementTitle") or row.get("companyName") or "").strip()
            file_path = str(row.get("filePath") or row.get("destFilePath") or "").strip()
            if not title or not file_path:
                continue
            abs_url = urljoin("https://www.bse.cn/", file_path)
            pub_date = ""
            ad = row.get("announcementDate") or {}
            if isinstance(ad, dict) and ad.get("time"):
                pub_date = datetime.fromtimestamp(int(ad["time"]) / 1000).strftime("%Y-%m-%d")
            items.append(
                {
                    "doc_uid": make_doc_uid("bse", abs_url),
                    "domain": "regulators",
                    "source": "bse",
                    "channel": cfg["label"],
                    "issuer": "北交所",
                    "title": title,
                    "doc_no": extract_doc_no(title),
                    "pub_date": pub_date,
                    "detail_url": abs_url,
                }
            )
        return total, items

    # bse_notice: market disclosures
    r = shared_client.post(
        "https://www.bse.cn/disclosureInfoController/stockInfoResult.do",
        data={
            "page": str(bse_page),
            "pageSize": str(page_size),
            "keyword": keyword or "",
        },
        headers=hdrs,
        timeout=25,
    )
    arr = _strip_jsonp(r.text)
    li = (arr[0] if isinstance(arr, list) and arr else {}).get("listInfo") or {}
    total = int(li.get("totalElements") or 0)
    rows = li.get("content") or []
    items = []
    for row in rows:
        title = str(row.get("disclosureTitle") or "").strip()
        fp = str(row.get("destFilePath") or "").strip()
        if not title or not fp:
            continue
        abs_url = urljoin("https://www.bse.cn/", fp)
        pub_date = normalize_date(str(row.get("publishDate") or fp))
        comp = str(row.get("companyName") or "").strip()
        full_title = f"{comp}：{title}" if comp and comp not in title else title
        items.append(
            {
                "doc_uid": make_doc_uid("bse", abs_url, str(row.get("disclosureCode") or "")),
                "domain": "regulators",
                "source": "bse",
                "channel": cfg["label"],
                "issuer": "北交所",
                "title": full_title,
                "doc_no": str(row.get("companyCd") or ""),
                "pub_date": pub_date,
                "detail_url": abs_url,
            }
        )
    return total, items


def list_exchange_items(
    channel_key: str,
    *,
    page: int = 1,
    page_size: int = 20,
    keyword: str = "",
    start_date: str = "",
    end_date: str = "",
) -> dict:
    data = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
    cfg = data.get("exchanges", {}).get(channel_key)
    if not cfg:
        raise ValueError(f"未知交易所栏目: {channel_key}")

    ex = cfg["exchange"]
    if ex == "sse":
        total, raw_items = _list_sse(cfg, page, page_size)
    elif ex == "szse":
        total, raw_items = _list_szse(cfg, page, page_size, keyword=keyword)
    else:
        total, raw_items = _list_bse(cfg, page, page_size, keyword=keyword)

    kw = (keyword or "").strip().lower()
    items = []
    for it in raw_items:
        if ex == "sse" and kw and kw not in it["title"].lower() and kw not in it.get("doc_no", "").lower():
            continue
        d = it.get("pub_date", "")
        if start_date and d and d < start_date:
            continue
        if end_date and d and d > end_date:
            continue
        items.append(it)

    return {"channel": cfg["label"], "issuer": cfg["issuer"], "page": page, "total": total, "items": items}


def collect_exchange_pages(
    channel_key: str,
    *,
    max_pages: int = 5,
    keyword: str = "",
    start_date: str = "",
    end_date: str = "",
    ctx=None,
) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for p in range(1, max_pages + 1):
        if ctx and (ctx.should_stop() or not ctx.wait_if_paused()):
            break
        res = list_exchange_items(
            channel_key,
            page=p,
            keyword=keyword,
            start_date=start_date,
            end_date=end_date,
        )
        if not res["items"]:
            break
        for it in res["items"]:
            if it["doc_uid"] not in seen:
                seen.add(it["doc_uid"])
                out.append(it)
    return out


def download_exchange_items(
    items: list[dict], *, out_dir: Path, db_fn, ctx, early_stop_n: int = 0
) -> int:
    return run_bundle_batch(
        items, out_dir=out_dir, db_fn=db_fn, ctx=ctx, early_stop_n=early_stop_n
    )
