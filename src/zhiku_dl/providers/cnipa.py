# -*- coding: utf-8 -*-
"""国家知识产权局 (cnipa.gov.cn & epub.cnipa.gov.cn) 政策指南与专利公开全文下载适配器。"""
from __future__ import annotations

import json
import re
from pathlib import Path

from zhiku_dl.core.doc_saver import (
    append_index_jsonl,
    atomic_download_file,
    extract_doc_no,
    sanitize_name,
)
from zhiku_dl.core.fin_db import is_doc_done, upsert_document
from zhiku_dl.core.http_client import CaptchaOrBlockError, shared_client
from zhiku_dl.providers.gov_common import (
    make_doc_uid,
    normalize_date,
    run_bundle_batch,
)

CHANNELS_FILE = Path(__file__).resolve().parent.parent / "data" / "fin_channels.json"
EPUB_BASE = "https://epub.cnipa.gov.cn"
EPUB_HEADERS = {
    "Origin": EPUB_BASE,
    "Referer": f"{EPUB_BASE}/",
    "X-Requested-With": "XMLHttpRequest",
}


def get_cnipa_policy_channels() -> list[dict]:
    data = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
    return [{"key": k, **v} for k, v in data.get("cnipa_policy", {}).items()]


def list_cnipa_policy_items(
    channel_key: str,
    *,
    keyword: str = "",
    start_date: str = "",
    end_date: str = "",
    page: int = 1,
    page_size: int = 30,
) -> dict:
    data = json.loads(CHANNELS_FILE.read_text(encoding="utf-8"))
    cfg = data.get("cnipa_policy", {}).get(channel_key)
    if not cfg:
        raise ValueError(f"未知国知局栏目: {channel_key}")

    start_rec = (max(1, page) - 1) * page_size + 1
    end_rec = start_rec + page_size - 1
    r = shared_client.post(
        "https://www.cnipa.gov.cn/module/web/jpage/dataproxy.jsp",
        params={"startrecord": str(start_rec), "endrecord": str(end_rec), "perpage": str(page_size)},
        data={
            "col": "1",
            "appid": "1",
            "webid": "1",
            "path": "/",
            "columnid": cfg["column_id"],
            "unitid": cfg["unit_id"],
        },
        timeout=25,
    )
    if r.status_code != 200:
        raise RuntimeError(f"国知局接口返回 HTTP {r.status_code}")

    items = []
    seen = set()
    for block in re.findall(r"<record><!\[CDATA\[(.*?)\]\]></record>", r.text, re.S):
        m = re.search(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', block, re.S)
        if not m:
            continue
        href = m.group(1).strip()
        title = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        title = re.sub(r"\s+", " ", title)
        if not title or not href:
            continue
        abs_url = href if href.startswith("http") else f"https://www.cnipa.gov.cn{href if href.startswith('/') else '/' + href}"
        if abs_url in seen:
            continue
        seen.add(abs_url)
        pub_date = normalize_date(block)
        items.append(
            {
                "doc_uid": make_doc_uid("cnipa_policy", abs_url),
                "domain": "patents",
                "source": "cnipa_policy",
                "channel": cfg["label"],
                "issuer": cfg["issuer"],
                "title": title,
                "doc_no": extract_doc_no(title),
                "pub_date": pub_date,
                "detail_url": abs_url,
            }
        )

    kw = (keyword or "").strip().lower()
    filtered = []
    for it in items:
        if kw and kw not in it["title"].lower() and kw not in it.get("doc_no", "").lower():
            continue
        d = it.get("pub_date", "")
        if start_date and d and d < start_date:
            continue
        if end_date and d and d > end_date:
            continue
        filtered.append(it)
    return {"channel": cfg["label"], "items": filtered}


def download_cnipa_policies(
    items: list[dict], *, out_dir: Path, db_fn, ctx, early_stop_n: int = 0
) -> int:
    return run_bundle_batch(
        items, out_dir=out_dir, db_fn=db_fn, ctx=ctx, early_stop_n=early_stop_n
    )


def parse_patent_numbers(raw_text: str) -> list[str]:
    """Parse user-pasted patent publication/application numbers (e.g., CN112345678A)."""
    tokens = [
        t.strip().upper()
        for t in re.split(r"[\s,，;；、\n]+", raw_text or "")
        if t.strip()
    ]
    seen = set()
    out = []
    for t in tokens:
        if re.match(r"^(CN)?\d{6,}[A-Z0-9]*$", t) and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def search_patents(
    *,
    applicant: str = "",
    keyword: str = "",
    pub_no: str = "",
    patent_type: str = "",
    start_date: str = "",
    end_date: str = "",
    page_num: int = 1,
    page_size: int = 10,
) -> dict:
    """Query epub.cnipa.gov.cn public patent announcement list."""
    # Construct search expression compatible with epub.cnipa.gov.cn
    parts = []
    if applicant:
        parts.append(f"申请(专利权)人=({applicant})")
    if keyword:
        parts.append(f"发明名称=({keyword})")
    if pub_no:
        parts.append(f"公开(公告)号=({pub_no})")
    if start_date and end_date:
        parts.append(f"公开(公告)日=({start_date.replace('-', '.')} TO {end_date.replace('-', '.')})")
    expr = " AND ".join(parts)
    if not expr:
        return {"total": 0, "items": [], "msg": "请至少填写申请人、关键词或公开号"}

    payload = {
        "searchStr": expr,
        "pageNow": page_num,
        "pageSize": page_size,
        "sortField": "PD",
        "sortType": "DESC",
    }
    if patent_type:
        payload["pubType"] = patent_type

    try:
        r = shared_client.post(
            f"{EPUB_BASE}/Dxb/PageQuery", json_body=payload, headers=EPUB_HEADERS, timeout=20, retries=1
        )
    except Exception:
        raise CaptchaOrBlockError(
            "中国专利公布公告官网（epub.cnipa.gov.cn）当前启用了浏览器安全验证，暂不支持直连检索；请改用上方「审查指南与国知局政策公告」或官方专利检索系统导出公开号"
        )
    if r.status_code in (202, 403, 429):
        raise CaptchaOrBlockError(
            "中国专利公布公告官网（epub.cnipa.gov.cn）当前启用了安全验证拦截，无法直接在线检索，请前往官网人工检索"
        )
    if r.status_code != 200:
        raise RuntimeError(f"专利官网返回 HTTP {r.status_code}")

    ct = r.headers.get("Content-Type", "").lower()
    if "json" not in ct and r.text.lstrip().startswith("<"):
        raise CaptchaOrBlockError("专利官网返回了安全验证页面，请稍后重试或降低频率")

    j = r.json()
    rows = j.get("list") or j.get("rows") or j.get("data", {}).get("list") or []
    total = int(j.get("total") or j.get("data", {}).get("total") or len(rows))
    items = []
    for row in rows:
        pno = str(row.get("pubNumber") or row.get("pn") or pub_no or "").strip()
        title = str(row.get("title") or row.get("ti") or pno or "未命名专利").strip()
        app_name = str(row.get("applicantName") or row.get("pa") or applicant or "").strip()
        pub_d = str(row.get("pubDate") or row.get("pd") or "").replace(".", "-")
        pdf_url = str(row.get("pdfUrl") or "").strip()
        if not pdf_url and pno:
            pdf_url = f"{EPUB_BASE}/Dxb/Download?pn={pno}"
        items.append(
            {
                "doc_uid": f"cnipa_patent:{pno}",
                "pub_no": pno,
                "title": title,
                "applicant": app_name,
                "pub_date": pub_d,
                "file_url": pdf_url,
            }
        )
    return {"total": total, "page_num": page_num, "items": items}


def download_patent_pdfs(
    items: list[dict],
    *,
    out_dir: Path,
    db_fn,
    ctx,
    batch_name: str = "专利查询下载",
) -> int:
    """Download patent full-text PDFs gently (single-threaded pacing to avoid IP block)."""
    ctx.set_target(len(items))
    new_count = 0
    folder_name = sanitize_name(batch_name, 40)

    for idx, it in enumerate(items, 1):
        if ctx.should_stop() or not ctx.wait_if_paused():
            break
        doc_uid = it["doc_uid"]
        with db_fn() as conn:
            if is_doc_done(conn, doc_uid, out_dir=out_dir):
                ctx.inc_progress(already=1)
                if len(items) <= 30:
                    ctx.log(f"↷ [已存在跳过] {it.get('pub_no', '')} {it.get('title', '')}")
                continue

        pno = sanitize_name(it.get("pub_no") or "UNKNOWN", 30)
        title = sanitize_name(it.get("title") or pno, 80)
        dest = out_dir / "专利全文" / folder_name / f"{pno}_{title}.pdf"
        url = it.get("file_url") or f"{EPUB_BASE}/Dxb/Download?pn={pno}"
        try:
            sz, sha = atomic_download_file(shared_client, url, dest, headers=EPUB_HEADERS, timeout=60)
            rel = dest.relative_to(out_dir).as_posix()
            with db_fn() as conn:
                upsert_document(
                    conn,
                    {
                        "doc_uid": doc_uid,
                        "domain": "patents",
                        "source": "cnipa_patent",
                        "channel": "专利全文",
                        "title": it.get("title") or pno,
                        "doc_no": pno,
                        "issuer": it.get("applicant") or "",
                        "pub_date": it.get("pub_date") or "",
                        "detail_url": url,
                        "local_dir": str(dest.parent.relative_to(out_dir).as_posix()),
                        "main_file": rel,
                        "size_bytes": sz,
                        "content_sha256": sha,
                        "status": "done",
                    },
                )
            append_index_jsonl(
                out_dir,
                {
                    "doc_uid": doc_uid,
                    "source": "cnipa_patent",
                    "pub_no": pno,
                    "applicant": it.get("applicant") or "",
                    "title": it.get("title") or pno,
                    "pub_date": it.get("pub_date") or "",
                    "file": rel,
                    "url": url,
                },
            )
            new_count += 1
            ctx.inc_progress(done=1, bytes_delta=sz, current_item=f"{pno} {title}")
            sz_txt = f"{sz / (1024 * 1024):.2f} MB" if sz >= 1024 * 1024 else f"{max(1, round(sz / 1024))} KB"
            ctx.log(f"✅ [{idx}/{len(items)}] {pno} {title} ({sz_txt})", "ok")
        except Exception as exc:
            msg = str(exc)
            with db_fn() as conn:
                upsert_document(
                    conn,
                    {
                        "doc_uid": doc_uid,
                        "domain": "patents",
                        "source": "cnipa_patent",
                        "channel": "专利全文",
                        "title": it.get("title") or pno,
                        "doc_no": pno,
                        "issuer": it.get("applicant") or "",
                        "pub_date": it.get("pub_date") or "",
                        "detail_url": url,
                        "status": "failed",
                        "err": msg,
                    },
                )
            ctx.inc_progress(failed=1, current_item=pno)
            ctx.log(f"专利 {pno} 下载失败：{msg}", "err")
            if "验证" in msg or "403" in msg or "429" in msg:
                ctx.log("检测到专利官网安全验证限制，任务已自动暂停，请稍后再继续", "warn")
                ctx._mgr.pause()
    return new_count
