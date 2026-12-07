# -*- coding: utf-8 -*-
"""财政部会计司 / 财政部官网 / 中国资产评估协会 准则与政策抓取适配器。"""
from __future__ import annotations

import json
from pathlib import Path

from zhiku_dl.providers.gov_common import (
    fetch_html,
    parse_static_list_page,
    run_bundle_batch,
)

CHANNELS_FILE = Path(__file__).resolve().parent.parent / "data" / "fin_channels.json"


def get_standards_channels() -> list[dict]:
    data = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
    out = []
    for key, cfg in data.get("standards", {}).items():
        out.append({"key": key, **cfg})
    return out


def _static_page_url(base_url: str, page: int) -> str:
    base = base_url.rstrip("/") + "/"
    if page <= 1:
        return base + "index.htm"
    return f"{base}index_{page - 1}.htm"


def list_standards_items(
    channel_key: str,
    *,
    page: int = 1,
    keyword: str = "",
    doc_no_kw: str = "",
    start_date: str = "",
    end_date: str = "",
) -> dict:
    data = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
    cfg = data.get("standards", {}).get(channel_key)
    if not cfg:
        raise ValueError(f"未知栏目: {channel_key}")

    url = _static_page_url(cfg["base_url"], page)
    try:
        html_text = fetch_html(url)
    except Exception:
        # Some sites use index.html instead of index.htm
        if page <= 1:
            html_text = fetch_html(cfg["base_url"].rstrip("/") + "/index.html")
        else:
            raise

    items = parse_static_list_page(
        html_text,
        page_url=url,
        source=cfg["source"],
        domain="standards",
        channel=cfg["label"],
        issuer=cfg["issuer"],
    )

    # Filter locally when keyword/doc_no/date provided (also apply channel default_keyword if no user keyword)
    effective_kw = (keyword or "").strip() or (cfg.get("default_keyword") or "")
    kw = effective_kw.lower()
    dn = (doc_no_kw or "").strip().lower()
    filtered = []
    for it in items:
        if kw and kw not in it["title"].lower() and kw not in it.get("doc_no", "").lower():
            continue
        if dn and dn not in it.get("doc_no", "").lower() and dn not in it["title"].lower():
            continue
        d = it.get("pub_date", "")
        if start_date and d and d < start_date:
            continue
        if end_date and d and d > end_date:
            continue
        filtered.append(it)

    return {"channel": cfg["label"], "page": page, "items": filtered, "raw_count": len(items)}


def collect_channel_pages(
    channel_key: str,
    *,
    max_pages: int = 10,
    keyword: str = "",
    doc_no_kw: str = "",
    start_date: str = "",
    end_date: str = "",
    ctx=None,
) -> list[dict]:
    collected: list[dict] = []
    seen: set[str] = set()
    for p in range(1, max_pages + 1):
        if ctx and (ctx.should_stop() or not ctx.wait_if_paused()):
            break
        try:
            res = list_standards_items(
                channel_key,
                page=p,
                keyword=keyword,
                doc_no_kw=doc_no_kw,
                start_date=start_date,
                end_date=end_date,
            )
        except Exception:
            break
        if res["raw_count"] == 0:
            break
        for it in res["items"]:
            if it["doc_uid"] not in seen:
                seen.add(it["doc_uid"])
                collected.append(it)
    return collected


def download_standards(
    items: list[dict],
    *,
    out_dir: Path,
    db_fn,
    ctx,
    early_stop_n: int = 0,
) -> int:
    return run_bundle_batch(
        items, out_dir=out_dir, db_fn=db_fn, ctx=ctx, early_stop_n=early_stop_n
    )
