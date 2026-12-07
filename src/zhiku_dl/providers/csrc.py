# -*- coding: utf-8 -*-
"""中国证监会 (csrc.gov.cn) 公告、规章与行政处罚抓取适配器。"""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urljoin

from zhiku_dl.core.doc_saver import extract_doc_no
from zhiku_dl.core.http_client import shared_client
from zhiku_dl.providers.gov_common import make_doc_uid, normalize_date, run_bundle_batch

CSRC_BASE = "https://www.csrc.gov.cn"
CHANNELS_FILE = Path(__file__).resolve().parent.parent / "data" / "fin_channels.json"
HEADERS = {
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Referer": f"{CSRC_BASE}/",
}


def get_csrc_channels() -> list[dict]:
    data = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
    return [{"key": k, **v} for k, v in data.get("csrc", {}).items()]


def list_csrc_items(
    channel_key: str,
    *,
    page: int = 1,
    page_size: int = 20,
    keyword: str = "",
    start_date: str = "",
    end_date: str = "",
) -> dict:
    data = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
    cfg = data.get("csrc", {}).get(channel_key)
    if not cfg:
        raise ValueError(f"未知证监会栏目: {channel_key}")

    cid = cfg["channel_id"]
    url = f"{CSRC_BASE}/searchList/{cid}"
    params = {
        "_isAgg": "true",
        "_isJson": "true",
        "_pageSize": str(page_size),
        "_template": "index",
        "page": str(page),
    }
    r = shared_client.get(url, params=params, headers=HEADERS, timeout=25)
    if r.status_code != 200:
        raise RuntimeError(f"证监会接口返回 HTTP {r.status_code}")
    payload = r.json()
    raw_list = (
        payload.get("data", {}).get("results")
        or payload.get("results")
        or payload.get("list")
        or []
    )
    total = int(
        payload.get("data", {}).get("total")
        or payload.get("total")
        or len(raw_list)
    )

    kw = (keyword or "").strip().lower()
    items: list[dict] = []
    for row in raw_list:
        title = re.sub(r"<[^>]+>", "", str(row.get("title") or "")).strip()
        raw_url = str(row.get("url") or row.get("docUrl") or "").strip()
        if not title or not raw_url:
            continue
        abs_url = urljoin(CSRC_BASE + "/", raw_url)
        pub_date = normalize_date(
            str(row.get("publishedTimeStr") or row.get("pubDate") or row.get("publishedTime") or "")
        )
        doc_no = str(row.get("docNo") or row.get("wenhao") or "").strip() or extract_doc_no(title)
        if kw and kw not in title.lower() and kw not in doc_no.lower():
            continue
        if start_date and pub_date and pub_date < start_date:
            continue
        if end_date and pub_date and pub_date > end_date:
            continue
        items.append(
            {
                "doc_uid": make_doc_uid("csrc", abs_url, str(row.get("id") or "")),
                "domain": "regulators",
                "source": "csrc",
                "channel": cfg["label"],
                "issuer": "中国证监会",
                "title": title,
                "doc_no": doc_no,
                "pub_date": pub_date,
                "detail_url": abs_url,
            }
        )

    return {"channel": cfg["label"], "page": page, "total": total, "items": items}


def collect_csrc_pages(
    channel_key: str,
    *,
    max_pages: int = 10,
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
        res = list_csrc_items(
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


def download_csrc_items(
    items: list[dict], *, out_dir: Path, db_fn, ctx, early_stop_n: int = 0
) -> int:
    return run_bundle_batch(
        items, out_dir=out_dir, db_fn=db_fn, ctx=ctx, headers=HEADERS, early_stop_n=early_stop_n
    )
