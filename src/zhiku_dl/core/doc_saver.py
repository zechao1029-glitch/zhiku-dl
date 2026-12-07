# -*- coding: utf-8 -*-
"""Document cleaning, HTML-to-Markdown extraction, clean A4 PDF rendering, attachment sniffing, and atomic saving."""
from __future__ import annotations

import hashlib
import html as html_lib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from markdownify import markdownify as md_convert

ILLEGAL_CHARS = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
DOC_NO_FORMAL_RE = re.compile(
    r"(财[会税建金预办库]|国知发[保运办字]?|证监会[公告令]|证监发|上证[发公告]|深证[上会]|北证[公告])"
    r"[〔\[【\(（]?\d{4}[〕\]】\)）]?\s*第?\s*\d+\s*号"
)
DOC_NO_BRACKET_RE = re.compile(r"[〔\[【](?:19|20)\d{2}[〕\]】]\s*\d+\s*号")
DOC_NO_FALLBACK_RE = re.compile(r"第\s*\d+\s*号(?:令|公告)?")
ATTACH_EXTS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".wps", ".ofd", ".zip", ".rar", ".txt")
_INDEX_LOCK = threading.Lock()


def sanitize_name(name: str, maxlen: int = 120) -> str:
    s = ILLEGAL_CHARS.sub("_", str(name or "")).strip().rstrip(".")
    s = re.sub(r"\s+", " ", s)
    if len(s) > maxlen:
        s = s[:maxlen].rstrip()
    return s or "unnamed"


def extract_doc_no(text: str) -> str:
    if not text:
        return ""
    snippet = text[:1500]
    m = (
        DOC_NO_FORMAL_RE.search(snippet)
        or DOC_NO_BRACKET_RE.search(snippet[:500])
        or DOC_NO_FALLBACK_RE.search(snippet)
    )
    if m:
        return re.sub(r"\s+", "", m.group(0))
    return ""


def extract_subject_suffix(title: str, body_text: str) -> str:
    """For generic titles like 行政处罚决定书, extract party/company short tags for unique filenames."""
    if not any(k in title for k in ("行政处罚决定书", "市场禁入决定书", "自律监管措施", "纪律处分")):
        return ""
    tags: list[str] = []
    m_party = re.search(r"当事人[:：]\s*([^，,。\n(（]{2,20})", body_text[:1200])
    if m_party:
        tags.append(m_party.group(1).strip())
    m_abbr = re.search(r"[（\(]以下简称([^）\)]{2,18})[）\)]", body_text[:1500])
    if m_abbr:
        abbr = m_abbr.group(1).strip()
        if abbr not in tags:
            tags.append(abbr)
    return sanitize_name("_".join(tags), 40) if tags else ""


def extract_html_head_meta(html_text: str) -> dict:
    """Extract standard Chinese gov CMS <meta> tags (ArticleTitle, PubDate, ContentSource, ColumnName)."""
    soup = BeautifulSoup(html_text, "lxml")
    meta_map: dict[str, str] = {}
    for m in soup.find_all("meta"):
        k = (m.get("name") or m.get("property") or "").strip().lower()
        v = (m.get("content") or "").strip()
        if k and v:
            meta_map[k] = v
    title = meta_map.get("articletitle") or ""
    if not title and soup.title:
        title = soup.title.get_text(" ", strip=True)
    pub_raw = meta_map.get("pubdate") or meta_map.get("publishdate") or ""
    m_d = re.search(r"(20\d{2}|19\d{2})[-/.](\d{1,2})[-/.](\d{1,2})", pub_raw)
    pub_date = f"{int(m_d.group(1)):04d}-{int(m_d.group(2)):02d}-{int(m_d.group(3)):02d}" if m_d else ""
    issuer = meta_map.get("contentsource") or meta_map.get("sitename") or ""
    channel = meta_map.get("columnname") or ""
    return {"title": title, "pub_date": pub_date, "issuer": issuer, "channel": channel}


def verify_file_magic(path: Path) -> tuple[bool, str]:
    """Validate downloaded binary file header to reject HTML error/block pages."""
    if not path.exists():
        return False, "文件不存在"
    size = path.stat().st_size
    if size < 64:
        return False, f"文件过小({size}B)"
    ext = path.suffix.lower()
    with open(path, "rb") as f:
        head = f.read(64)
    head_l = head.lstrip().lower()
    if head_l.startswith(b"<!doctype") or head_l.startswith(b"<html"):
        if ext in (".pdf", ".docx", ".xlsx", ".zip", ".ofd"):
            return False, f"返回了网页而非{ext}文件（可能触发了官网限流或链接失效）"
    if ext == ".pdf" and not head.lstrip().startswith(b"%PDF-"):
        return False, "非有效 PDF 文件头"
    if ext in (".docx", ".xlsx", ".zip") and not head.startswith(b"PK"):
        return False, f"非有效 {ext} 压缩包文件头"
    return True, ""


def atomic_download_file(
    client,
    url: str,
    dest_path: Path,
    *,
    headers: dict | None = None,
    timeout: int = 60,
) -> tuple[int, str]:
    """Download URL to dest_path via .part temp file with magic check and SHA-256."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(dest_path.name + ".part")
    h = hashlib.sha256()
    total = 0
    try:
        resp = client.get(url, headers=headers, timeout=timeout, stream=True)
        if resp.status_code != 200:
            resp.close()
            raise RuntimeError(f"HTTP {resp.status_code}")
        with open(part_path, "wb") as f:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    f.write(chunk)
                    h.update(chunk)
                    total += len(chunk)
        resp.close()
        ok, reason = verify_file_magic(part_path)
        if not ok:
            part_path.unlink(missing_ok=True)
            raise RuntimeError(reason)
        os.replace(part_path, dest_path)
        return total, h.hexdigest()
    except Exception:
        part_path.unlink(missing_ok=True)
        raise


def _pick_main_container(soup: BeautifulSoup):
    for sel in (
        ".detail-news",
        ".xxgk-detail",
        ".TRS_Editor",
        "#Zoom",
        "#UCAP-CONTENT",
        ".article-content",
        ".article_con",
        ".detail_content",
        ".con_main",
        ".content",
        "article",
        "main",
    ):
        el = soup.select_one(sel)
        if el and len(el.get_text(strip=True)) > 40:
            return el
    return soup.body or soup


def _clean_container_dom(container) -> str:
    """Strip CMS metadata boilerplate tables, print/close buttons, and wrap-broken HTML newlines."""
    for el in container.select(
        "a[href^='javascript:'], .print, .close, .btn-print, .share, [onclick*='print'], [onclick*='close']"
    ):
        el.decompose()

    index_no = ""
    for tbl in list(container.find_all("table")):
        txt = re.sub(r"\s+", "", tbl.get_text(" ", strip=True))
        if "索引号" in txt and any(k in txt for k in ("发布机构", "发文日期", "主题词", "文号")):
            m = re.search(r"索引号([a-zA-Z0-9/_-]+)", txt)
            if m:
                index_no = m.group(1)
            tbl.decompose()

    # Remove trailing 【打印】【关闭窗口】 text nodes or blocks
    for el in list(container.find_all(["p", "div", "span", "a"])):
        t = re.sub(r"\s+", "", el.get_text())
        if t in ("【打印】", "【关闭窗口】", "打印", "关闭窗口", "【打印】【关闭窗口】"):
            el.decompose()

    # Collapse raw HTML source newlines inside <p> / <td> / <th> / <li> so lines like 令第\n185\n号 become 令第185号
    for tag in container.find_all(["p", "td", "th", "li", "h1", "h2", "h3", "h4"]):
        for txt_node in list(tag.find_all(string=True)):
            if "\n" in txt_node or "\r" in txt_node:
                collapsed = re.sub(r"\s*\r?\n\s*", "", str(txt_node))
                txt_node.replace_with(collapsed)
    return index_no


def extract_article_bundle(
    html_text: str,
    *,
    base_url: str,
    title: str = "",
    doc_no: str = "",
    issuer: str = "",
    pub_date: str = "",
    channel: str = "",
) -> dict:
    """Extract clean Markdown, sanitized HTML body fragment (for A4 PDF), metadata, and attachments."""
    head_meta = extract_html_head_meta(html_text)
    title = (title or "").strip() or head_meta["title"] or "未命名文档"
    pub_date = (pub_date or "").strip() or head_meta["pub_date"]
    issuer = (issuer or "").strip() or head_meta["issuer"]
    channel = (channel or "").strip() or head_meta["channel"]

    soup = BeautifulSoup(html_text, "lxml")
    for tag in soup(["script", "style", "noscript", "iframe", "nav", "header", "footer"]):
        tag.decompose()

    container = _pick_main_container(soup)

    # Collect attachment links before cleaning
    attachments: list[dict] = []
    seen_urls: set[str] = set()
    for a in container.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("javascript:", "mailto:", "#")):
            continue
        abs_url = urljoin(base_url, href)
        path_lower = urlparse(abs_url).path.lower()
        if any(path_lower.endswith(ext) for ext in ATTACH_EXTS):
            if abs_url in seen_urls:
                continue
            seen_urls.add(abs_url)
            link_text = re.sub(r"\s+", " ", a.get_text(" ", strip=True))
            fname = Path(urlparse(abs_url).path).name
            if not link_text or len(link_text) < 2:
                link_text = fname
            attachments.append({"url": abs_url, "name": link_text, "filename": fname})

    index_no = _clean_container_dom(container)

    # Strip icons/buttons images (e.g., print.png, download.png) while keeping clean body HTML
    for img in list(container.find_all("img")):
        src = (img.get("src") or "").lower()
        if any(k in src for k in ("print", "download", "share", "icon", "close", "btn")):
            img.decompose()
        else:
            img["src"] = urljoin(base_url, img.get("src") or "")

    clean_html_body = str(container)
    raw_md = md_convert(clean_html_body, heading_style="ATX", bullets="-", strip=["img"])
    lines = [ln.rstrip() for ln in raw_md.splitlines()]
    cleaned_lines: list[str] = []
    blank_streak = 0
    for ln in lines:
        if not ln.strip():
            blank_streak += 1
            if blank_streak <= 2:
                cleaned_lines.append("")
        else:
            blank_streak = 0
            cleaned_lines.append(ln)
    body_md = "\n".join(cleaned_lines).strip()

    if not doc_no:
        doc_no = extract_doc_no(f"{title}\n{body_md}")
    subject_suffix = extract_subject_suffix(title, body_md)

    fm_lines = ["---", f'title: "{title.replace(chr(34), chr(39))}"']
    if doc_no:
        fm_lines.append(f'doc_no: "{doc_no}"')
    if index_no:
        fm_lines.append(f'index_no: "{index_no}"')
    if issuer:
        fm_lines.append(f'issuer: "{issuer}"')
    if channel:
        fm_lines.append(f'channel: "{channel}"')
    if pub_date:
        fm_lines.append(f'pub_date: "{pub_date}"')
    fm_lines.append(f'source_url: "{base_url}"')
    fm_lines.append("---")

    header = ["\n".join(fm_lines), "", f"# {title}", ""]
    meta_badges = []
    if doc_no:
        meta_badges.append(f"**发文字号**：{doc_no}")
    if issuer:
        meta_badges.append(f"**发布机构**：{issuer}")
    if pub_date:
        meta_badges.append(f"**发布日期**：{pub_date}")
    if index_no:
        meta_badges.append(f"**索引号**：{index_no}")
    if meta_badges:
        header.append(" | ".join(meta_badges))
        header.append("")

    full_md = "\n".join(header) + "\n" + body_md + "\n"
    if attachments:
        full_md += "\n---\n\n## 原文附件\n\n"
        for idx, att in enumerate(attachments, 1):
            full_md += f"{idx}. [{att['name']}]({att['url']})\n"

    return {
        "title": title,
        "doc_no": doc_no,
        "index_no": index_no,
        "issuer": issuer,
        "pub_date": pub_date,
        "channel": channel,
        "subject_suffix": subject_suffix,
        "markdown": full_md,
        "clean_html_body": clean_html_body,
        "attachments": attachments,
    }


def extract_article_to_markdown(
    html_text: str,
    *,
    base_url: str,
    title: str = "",
    doc_no: str = "",
    issuer: str = "",
    pub_date: str = "",
    channel: str = "",
) -> tuple[str, list[dict]]:
    """Backward-compatible wrapper returning (markdown_str, attachments)."""
    res = extract_article_bundle(
        html_text,
        base_url=base_url,
        title=title,
        doc_no=doc_no,
        issuer=issuer,
        pub_date=pub_date,
        channel=channel,
    )
    return res["markdown"], res["attachments"]


def find_browser_bin() -> str | None:
    """Locate Chrome or Edge binary for clean headless A4 PDF export."""
    candidates = []
    if sys.platform == "darwin":
        candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    elif sys.platform.startswith("win"):
        pf = os.environ.get("PROGRAMFILES", r"C:\Program Files")
        pf86 = os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        la = os.environ.get("LOCALAPPDATA", "")
        candidates = [
            rf"{pf}\Google\Chrome\Application\chrome.exe",
            rf"{pf86}\Google\Chrome\Application\chrome.exe",
            rf"{la}\Google\Chrome\Application\chrome.exe",
            rf"{pf86}\Microsoft\Edge\Application\msedge.exe",
            rf"{pf}\Microsoft\Edge\Application\msedge.exe",
        ]
    else:
        for cmd in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
            found = shutil.which(cmd)
            if found:
                return found
    for c in candidates:
        if c and Path(c).exists():
            return c
    return None


def render_clean_pdf(
    *,
    clean_html_body: str,
    title: str,
    doc_no: str = "",
    issuer: str = "",
    pub_date: str = "",
    index_no: str = "",
    source_url: str = "",
    dest_pdf: Path,
) -> tuple[int, str]:
    """Render cleaned article HTML into a crisp A4 PDF via headless Chrome/Edge."""
    browser = find_browser_bin()
    if not browser:
        raise RuntimeError("未检测到 Chrome/Edge 浏览器，已跳过 PDF 渲染")

    badges = []
    if doc_no:
        badges.append(f"<span><b>发文字号：</b>{html_lib.escape(doc_no)}</span>")
    if issuer:
        badges.append(f"<span><b>发布机构：</b>{html_lib.escape(issuer)}</span>")
    if pub_date:
        badges.append(f"<span><b>发布日期：</b>{html_lib.escape(pub_date)}</span>")
    if index_no:
        badges.append(f"<span><b>索引号：</b>{html_lib.escape(index_no)}</span>")

    print_doc = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>{html_lib.escape(title)}</title>
<style>
  @page {{ size: A4; margin: 18mm 16mm; }}
  body {{
    font-family: "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "SimSun", sans-serif;
    color: #1e293b; font-size: 10.5pt; line-height: 1.75; margin: 0;
  }}
  .doc-head {{ border-bottom: 2px solid #991b1b; padding-bottom: 10px; margin-bottom: 16px; }}
  .doc-title {{ font-size: 16pt; font-weight: 700; color: #0f172a; margin: 0 0 8px 0; text-align: center; }}
  .doc-meta {{ font-size: 9pt; color: #475569; display: flex; flex-wrap: wrap; gap: 12px; justify-content: center; }}
  .doc-src {{ font-size: 8.5pt; color: #64748b; text-align: center; margin-top: 4px; word-break: break-all; }}
  p {{ margin: 0 0 9pt 0; text-align: justify; }}
  h1, h2, h3 {{ color: #0f172a; margin: 14pt 0 6pt 0; page-break-after: avoid; }}
  table {{ width: 100%; border-collapse: collapse; margin: 10pt 0; font-size: 9.5pt; }}
  th, td {{ border: 1px solid #cbd5e1; padding: 5pt 7pt; text-align: left; }}
  th {{ background: #f8fafc; }}
</style>
</head>
<body>
  <div class="doc-head">
    <h1 class="doc-title">{html_lib.escape(title)}</h1>
    <div class="doc-meta">{"".join(badges)}</div>
    {f'<div class="doc-src">原文链接：{html_lib.escape(source_url)}</div>' if source_url else ''}
  </div>
  <div class="doc-body">{clean_html_body}</div>
</body>
</html>"""

    dest_pdf.parent.mkdir(parents=True, exist_ok=True)
    part_pdf = dest_pdf.with_name(dest_pdf.name + ".part.pdf")
    with tempfile.NamedTemporaryFile("w", suffix=".html", encoding="utf-8", delete=False) as tf:
        tf.write(print_doc)
        tmp_html = Path(tf.name)
    try:
        cmd = [
            browser,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--no-pdf-header-footer",
            f"--print-to-pdf={part_pdf}",
            tmp_html.as_uri(),
        ]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=45, check=True)
        ok, reason = verify_file_magic(part_pdf)
        if not ok:
            raise RuntimeError(f"PDF 生成校验失败: {reason}")
        data = part_pdf.read_bytes()
        os.replace(part_pdf, dest_pdf)
        return len(data), hashlib.sha256(data).hexdigest()
    finally:
        tmp_html.unlink(missing_ok=True)
        part_pdf.unlink(missing_ok=True)


def write_text_atomic(dest_path: Path, content: str) -> tuple[int, str]:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_name(dest_path.name + ".part")
    data = content.encode("utf-8")
    part_path.write_bytes(data)
    os.replace(part_path, dest_path)
    return len(data), hashlib.sha256(data).hexdigest()


def append_index_jsonl(root_dir: Path, record: dict):
    root_dir.mkdir(parents=True, exist_ok=True)
    idx_path = root_dir / "index.jsonl"
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with _INDEX_LOCK:
        with open(idx_path, "a", encoding="utf-8") as f:
            f.write(line)
