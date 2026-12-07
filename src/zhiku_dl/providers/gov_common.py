# -*- coding: utf-8 -*-
"""Shared HTML-to-Markdown + attachment extraction + download runner for gov/regulator/IP sites."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup

from zhiku_dl.core.doc_saver import (
    append_index_jsonl,
    atomic_download_file,
    extract_article_bundle,
    extract_doc_no,
    render_clean_pdf,
    sanitize_name,
    write_text_atomic,
)
from zhiku_dl.core.fin_db import is_doc_done, upsert_attachment, upsert_document
from zhiku_dl.core.http_client import shared_client

DATE_RE = re.compile(r"(20\d{2}|19\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})")


def normalize_date(text: str) -> str:
    m = DATE_RE.search(text or "")
    if not m:
        return ""
    return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def make_doc_uid(source: str, url: str, native_id: str = "") -> str:
    if native_id:
        return f"{source}:{native_id}"
    h = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
    return f"{source}:{h}"


def fetch_html(url: str, *, headers: dict | None = None, timeout: int = 25) -> str:
    r = shared_client.get(url, headers=headers, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}")
    if not r.encoding or r.encoding.lower() == "iso-8859-1":
        r.encoding = r.apparent_encoding or "utf-8"
    return r.text


def parse_static_list_page(
    html_text: str,
    *,
    page_url: str,
    source: str,
    domain: str,
    channel: str,
    issuer: str,
) -> list[dict]:
    """Generic parser for Chinese government/association static list pages (excludes nav links)."""
    soup = BeautifulSoup(html_text, "lxml")
    items: list[dict] = []
    seen: set[str] = set()

    # Prefer list containers if present, else fallback to all <li>
    containers = soup.select(
        ".liBox, .xwfb_listbox, .list_con, .ul_list, .news_list, .list-box, .zwgk_list, #list, .main-list, .sse_list_1"
    )
    nodes = []
    for c in containers:
        nodes.extend(c.find_all(["li", "tr"]))
    if not nodes:
        nodes = soup.find_all(["li", "dd"])

    for node in nodes:
        a = node.find("a", href=True)
        if not a:
            continue
        href = a["href"].strip()
        if not href or href.startswith(("javascript:", "#", "mailto:")):
            continue
        title = (a.get("title") or a.get_text(" ", strip=True) or "").strip()
        title = re.sub(r"\s+", " ", title)
        if len(title) < 4:
            continue

        node_txt = node.get_text(" ", strip=True)
        pub_date = normalize_date(node_txt) or normalize_date(href)
        is_article_href = bool(
            re.search(r"(/t20\d{6}_|/c_20\d{6}_|/art/|/flfgk/|/20\d{2}/.*\.html?$|\.pdf$)", href, re.I)
        )
        # Skip site navigation links that have neither a date nor an article URL pattern
        if not pub_date and not is_article_href:
            continue

        abs_url = urljoin(page_url, href)
        if abs_url in seen:
            continue
        seen.add(abs_url)

        doc_no = extract_doc_no(title)
        items.append(
            {
                "doc_uid": make_doc_uid(source, abs_url),
                "domain": domain,
                "source": source,
                "channel": channel,
                "issuer": issuer,
                "title": title,
                "doc_no": doc_no,
                "pub_date": pub_date,
                "detail_url": abs_url,
            }
        )
    return items


def download_article_bundle(
    item: dict,
    *,
    out_dir: Path,
    db_fn,
    headers: dict | None = None,
    export_pdf: bool = True,
) -> tuple[str, int, str]:
    """Download a single policy/announcement (direct PDF or HTML->Markdown + A4 PDF + attachments)."""
    url = item["detail_url"]
    domain = item["domain"]
    source = item["source"]
    channel = sanitize_name(item.get("channel") or "默认栏目", 40)
    issuer = item.get("issuer") or ""
    pub_date = item.get("pub_date") or ""
    title = item.get("title") or ""
    doc_no = item.get("doc_no") or ""
    doc_uid = item["doc_uid"]

    url_path = urlparse(url).path.lower()
    direct_exts = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".wps", ".ofd")

    # Case 1: Detail URL itself is a direct downloadable file (common in exchanges)
    if any(url_path.endswith(ext) for ext in direct_exts):
        ext = Path(url_path).suffix.lower() or ".pdf"
        pub_date = pub_date or "未知日期"
        title = title or "未命名"
        prefix = f"{pub_date}_" if pub_date else ""
        no_part = f"{sanitize_name(doc_no, 30)}_" if doc_no else ""
        fname = f"{prefix}{no_part}{sanitize_name(title, 90)}{ext}"
        dest = out_dir / sanitize_name(issuer or source, 30) / channel / fname
        sz, sha = atomic_download_file(shared_client, url, dest, headers=headers)
        rel = dest.relative_to(out_dir).as_posix()
        with db_fn() as conn:
            upsert_document(
                conn,
                {
                    "doc_uid": doc_uid,
                    "domain": domain,
                    "source": source,
                    "channel": channel,
                    "title": title,
                    "doc_no": doc_no,
                    "issuer": issuer,
                    "pub_date": pub_date,
                    "detail_url": url,
                    "local_dir": str(dest.parent.relative_to(out_dir).as_posix()),
                    "main_file": rel,
                    "attach_count": 0,
                    "size_bytes": sz,
                    "content_sha256": sha,
                    "status": "done",
                },
            )
        append_index_jsonl(
            out_dir,
            {
                "doc_uid": doc_uid,
                "source": source,
                "channel": channel,
                "doc_no": doc_no,
                "title": title,
                "pub_date": pub_date,
                "file": rel,
                "url": url,
            },
        )
        return ("done", sz, rel)

    # Case 2: HTML page -> extract clean Markdown + optional clean A4 PDF + embedded attachments
    html_text = fetch_html(url, headers=headers)
    bundle = extract_article_bundle(
        html_text,
        base_url=url,
        title=title,
        doc_no=doc_no,
        issuer=issuer,
        pub_date=pub_date,
        channel=channel,
    )
    title = bundle["title"]
    doc_no = bundle["doc_no"]
    issuer = bundle["issuer"] or issuer
    pub_date = bundle["pub_date"] or pub_date or "未知日期"
    channel = sanitize_name(bundle["channel"] or channel, 40)
    md_text = bundle["markdown"]
    atts = bundle["attachments"]
    party_part = f"_{bundle['subject_suffix']}" if bundle.get("subject_suffix") else ""

    no_part = f"{sanitize_name(doc_no, 30)}_" if doc_no else ""
    base_name = f"{pub_date}_{no_part}{sanitize_name(title, 75)}{party_part}"
    issuer_dir = sanitize_name(issuer or source, 30)

    if atts:
        bundle_dir = out_dir / issuer_dir / channel / base_name
        md_path = bundle_dir / "正文.md"
        pdf_path = bundle_dir / "正文.pdf"
    else:
        bundle_dir = out_dir / issuer_dir / channel
        md_path = bundle_dir / f"{base_name}.md"
        pdf_path = bundle_dir / f"{base_name}.pdf"

    total_sz, md_sha = write_text_atomic(md_path, md_text)
    rel_pdf = ""
    if export_pdf:
        try:
            p_sz, p_sha = render_clean_pdf(
                clean_html_body=bundle["clean_html_body"],
                title=title,
                doc_no=doc_no,
                issuer=issuer,
                pub_date=pub_date,
                index_no=bundle.get("index_no", ""),
                source_url=url,
                dest_pdf=pdf_path,
            )
            total_sz += p_sz
            rel_pdf = pdf_path.relative_to(out_dir).as_posix()
            with db_fn() as conn:
                upsert_attachment(
                    conn,
                    {
                        "doc_uid": doc_uid,
                        "seq": 0,
                        "file_name": pdf_path.name,
                        "file_url": url + "#pdf",
                        "local_path": rel_pdf,
                        "size_bytes": p_sz,
                        "sha256": p_sha,
                        "status": "done",
                    },
                )
        except Exception:
            rel_pdf = ""

    att_ok = 0
    for idx, att in enumerate(atts, 1):
        att_ext = Path(urlparse(att["url"]).path).suffix.lower() or ".pdf"
        att_name = f"附件{idx}_{sanitize_name(Path(att['name']).stem, 60)}{att_ext}"
        att_dest = bundle_dir / att_name
        try:
            a_sz, a_sha = atomic_download_file(
                shared_client, att["url"], att_dest, headers={"Referer": url}
            )
            total_sz += a_sz
            att_ok += 1
            with db_fn() as conn:
                upsert_attachment(
                    conn,
                    {
                        "doc_uid": doc_uid,
                        "seq": idx,
                        "file_name": att_name,
                        "file_url": att["url"],
                        "local_path": att_dest.relative_to(out_dir).as_posix(),
                        "size_bytes": a_sz,
                        "sha256": a_sha,
                        "status": "done",
                    },
                )
        except Exception as e:
            with db_fn() as conn:
                upsert_attachment(
                    conn,
                    {
                        "doc_uid": doc_uid,
                        "seq": idx,
                        "file_name": att_name,
                        "file_url": att["url"],
                        "status": "failed",
                        "err": str(e),
                    },
                )

    rel_main = md_path.relative_to(out_dir).as_posix()
    with db_fn() as conn:
        upsert_document(
            conn,
            {
                "doc_uid": doc_uid,
                "domain": domain,
                "source": source,
                "channel": channel,
                "title": title,
                "doc_no": doc_no,
                "issuer": issuer,
                "pub_date": pub_date,
                "detail_url": url,
                "local_dir": bundle_dir.relative_to(out_dir).as_posix(),
                "main_file": rel_main,
                "attach_count": att_ok,
                "size_bytes": total_sz,
                "content_sha256": md_sha,
                "status": "done",
            },
        )
    append_index_jsonl(
        out_dir,
        {
            "doc_uid": doc_uid,
            "source": source,
            "channel": channel,
            "doc_no": doc_no,
            "title": title,
            "pub_date": pub_date,
            "file": rel_main,
            "pdf_file": rel_pdf,
            "attachments": att_ok,
            "url": url,
        },
    )
    return ("done", total_sz, rel_main)


def run_bundle_batch(
    items: list[dict],
    *,
    out_dir: Path,
    db_fn,
    ctx,
    headers: dict | None = None,
    early_stop_n: int = 0,
) -> int:
    """Download a batch of policy/regulator items sequentially (gentle pacing) with dedup."""
    ctx.set_target(len(items))
    new_count = 0
    done_streak = 0

    for idx, it in enumerate(items, 1):
        if ctx.should_stop() or not ctx.wait_if_paused():
            break
        with db_fn() as conn:
            if is_doc_done(conn, it["doc_uid"], out_dir=out_dir):
                ctx.inc_progress(already=1)
                done_streak += 1
                if len(items) <= 30:
                    ctx.log(f"↷ [已存在跳过] {it['title']} ({it.get('pub_date', '')})")
                if early_stop_n > 0 and done_streak >= early_stop_n:
                    ctx.log(f"连续 {early_stop_n} 条已存在本地，增量同步提前完成")
                    break
                continue
        done_streak = 0
        try:
            _, sz, _ = download_article_bundle(it, out_dir=out_dir, db_fn=db_fn, headers=headers)
            new_count += 1
            ctx.inc_progress(done=1, bytes_delta=sz, current_item=it["title"])
            sz_txt = f"{sz / (1024 * 1024):.2f} MB" if sz >= 1024 * 1024 else f"{max(1, round(sz / 1024))} KB"
            ctx.log(f"✅ [{idx}/{len(items)}] {it['title']} ({it.get('pub_date', '')}, {sz_txt})", "ok")
        except Exception as exc:
            with db_fn() as conn:
                upsert_document(
                    conn,
                    {
                        "doc_uid": it["doc_uid"],
                        "domain": it["domain"],
                        "source": it["source"],
                        "channel": it.get("channel", ""),
                        "title": it["title"],
                        "doc_no": it.get("doc_no", ""),
                        "issuer": it.get("issuer", ""),
                        "pub_date": it.get("pub_date", ""),
                        "detail_url": it["detail_url"],
                        "status": "failed",
                        "err": str(exc),
                    },
                )
            ctx.inc_progress(failed=1, current_item=it["title"])
            ctx.log(f"下载失败：{it['title']}（{exc}）", "err")
    return new_count
