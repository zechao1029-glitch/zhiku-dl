# -*- coding: utf-8 -*-
"""Flask Blueprint (/api/fin/*) for listed-company announcements, standards, regulators, patents & sync."""
from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

from urllib.parse import urlparse
from flask import Blueprint, Response, jsonify, request, send_from_directory, abort

from zhiku_dl.core.fin_db import (
    add_subscription,
    delete_documents,
    delete_subscription,
    list_subscriptions,
    make_sub_id,
    query_documents,
    update_subscription_sync,
)
from zhiku_dl.core.task_engine import fin_task_mgr
from zhiku_dl.providers import cninfo, cnipa, csrc, exchanges, gov_common, mof_cas

fin_bp = Blueprint("fin_bp", __name__)

_CTX: dict = {
    "db_fn": None,
    "dirs_fn": None,
}


def init_fin_routes(*, db_fn, dirs_fn):
    _CTX["db_fn"] = db_fn
    _CTX["dirs_fn"] = dirs_fn


def _db():
    return _CTX["db_fn"]()


def _dir(domain: str) -> Path:
    dirs = _CTX["dirs_fn"]()
    p = dirs[domain]
    p.mkdir(parents=True, exist_ok=True)
    return p


# ==================== 元数据 & 状态 ====================

@fin_bp.route("/api/fin/meta")
def api_fin_meta():
    return jsonify(
        {
            "ok": True,
            "cninfo_categories": cninfo.CNINFO_CATEGORIES,
            "standards_channels": mof_cas.get_standards_channels(),
            "csrc_channels": csrc.get_csrc_channels(),
            "exchange_channels": exchanges.get_exchange_channels(),
            "cnipa_policy_channels": cnipa.get_cnipa_policy_channels(),
        }
    )


@fin_bp.route("/api/fin/status")
def api_fin_status():
    return jsonify({"ok": True, **fin_task_mgr.get_status()})


@fin_bp.route("/api/fin/pause", methods=["POST"])
def api_fin_pause():
    fin_task_mgr.pause()
    return jsonify({"ok": True})


@fin_bp.route("/api/fin/resume", methods=["POST"])
def api_fin_resume():
    fin_task_mgr.resume()
    return jsonify({"ok": True})


@fin_bp.route("/api/fin/stop", methods=["POST"])
def api_fin_stop():
    fin_task_mgr.stop()
    return jsonify({"ok": True})


@fin_bp.route("/api/fin/queue/cancel", methods=["POST"])
def api_fin_queue_cancel():
    body = request.get_json() or {}
    ok = fin_task_mgr.cancel_queued(body.get("task_id", ""))
    return jsonify({"ok": ok})


@fin_bp.route("/api/fin/clear_logs", methods=["POST"])
def api_fin_clear_logs():
    fin_task_mgr.clear_logs()
    return jsonify({"ok": True})


# ==================== 1. 上市公司公告 (巨潮) ====================

@fin_bp.route("/api/fin/cninfo/stocks")
def api_cninfo_stocks():
    q = request.args.get("q", "")
    return jsonify({"ok": True, "items": cninfo.search_stocks(q, limit=20)})


@fin_bp.route("/api/fin/cninfo/resolve_stocks", methods=["POST"])
def api_cninfo_resolve_stocks():
    body = request.get_json() or {}
    items = cninfo.resolve_stocks_text(body.get("text", ""))
    return jsonify({"ok": True, "items": items})


@fin_bp.route("/api/fin/cninfo/search", methods=["POST"])
def api_cninfo_search():
    b = request.get_json() or {}
    try:
        res = cninfo.search_announcements(
            stock=b.get("stock", ""),
            column=b.get("column", "szse"),
            category=b.get("category", ""),
            searchkey=b.get("searchkey", ""),
            start_date=b.get("start_date", ""),
            end_date=b.get("end_date", ""),
            page_num=int(b.get("page_num", 1)),
            page_size=int(b.get("page_size", 30)),
            exclude_summary=bool(b.get("exclude_summary", True)),
            exclude_english=bool(b.get("exclude_english", True)),
            exclude_cancelled=bool(b.get("exclude_cancelled", True)),
        )
        return jsonify({"ok": True, **res})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"检索失败：{e}"})


@fin_bp.route("/api/fin/cninfo/download", methods=["POST"])
def api_cninfo_download():
    b = request.get_json() or {}
    items = b.get("items") or []
    out_dir = _dir("cninfo")

    if items:
        label = b.get("label") or f"上市公司公告({len(items)}份)"

        def _work(ctx):
            cninfo.run_download_items(items, out_dir=out_dir, db_fn=_db, ctx=ctx)

        tid = fin_task_mgr.enqueue("cninfo", label, _work)
        return jsonify({"ok": True, "task_id": tid})

    # Query-based batch download (supports multi-stock or full range with auto-slicing)
    stocks = b.get("stocks") or ([b["stock"]] if b.get("stock") else [""])
    label = b.get("label") or "上市公司公告批量下载"

    def _work_query(ctx):
        all_items: list[dict] = []
        seen: set[str] = set()
        for st in stocks:
            if ctx.should_stop():
                break
            col = b.get("column", "szse")
            if st.startswith(("60", "68")):
                col = "sse"
            elif st.startswith(("8", "4", "92")):
                col = "bj"
            part = cninfo.collect_announcements_sliced(
                stock=st,
                column=col,
                category=b.get("category", ""),
                searchkey=b.get("searchkey", ""),
                start_date=b.get("start_date", ""),
                end_date=b.get("end_date", ""),
                exclude_summary=bool(b.get("exclude_summary", True)),
                exclude_english=bool(b.get("exclude_english", True)),
                exclude_cancelled=bool(b.get("exclude_cancelled", True)),
                ctx=ctx,
            )
            for it in part:
                if it["doc_uid"] not in seen:
                    seen.add(it["doc_uid"])
                    all_items.append(it)
        ctx.log(f"共检索到 {len(all_items)} 条公告，开始去重并下载...")
        cninfo.run_download_items(all_items, out_dir=out_dir, db_fn=_db, ctx=ctx)

    tid = fin_task_mgr.enqueue("cninfo", label, _work_query)
    return jsonify({"ok": True, "task_id": tid})


# ==================== 2. 财会与资产评估准则政策 ====================

@fin_bp.route("/api/fin/standards/search", methods=["POST"])
def api_standards_search():
    b = request.get_json() or {}
    try:
        res = mof_cas.list_standards_items(
            b.get("channel_key", "mof_kjs_standards"),
            page=int(b.get("page", 1)),
            keyword=b.get("keyword", ""),
            doc_no_kw=b.get("doc_no", ""),
            start_date=b.get("start_date", ""),
            end_date=b.get("end_date", ""),
        )
        return jsonify({"ok": True, **res})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"获取栏目列表失败：{e}"})


@fin_bp.route("/api/fin/standards/download", methods=["POST"])
def api_standards_download():
    b = request.get_json() or {}
    out_dir = _dir("standards")
    items = b.get("items") or []

    if items:
        label = b.get("label") or f"财会/评估准则政策({len(items)}份)"

        def _work(ctx):
            mof_cas.download_standards(items, out_dir=out_dir, db_fn=_db, ctx=ctx)

        tid = fin_task_mgr.enqueue("standards", label, _work)
        return jsonify({"ok": True, "task_id": tid})

    # Starter pack or full channel download
    pack = b.get("pack", "")
    if pack:
        channels = [
            c["key"] for c in mof_cas.get_standards_channels() if c.get("pack") == pack
        ]
        pack_names = {
            "qykjzz": "一键包：企业会计准则全套",
            "qykjzz_qa": "一键包：会计准则解释与实施问答",
            "cas_all": "一键包：资产评估准则与指引全套",
        }
        label = pack_names.get(pack, "一键包：准则政策")
        max_pages = int(b.get("max_pages", 50))
    else:
        channels = [b.get("channel_key", "mof_kjs_standards")]
        label = b.get("label") or "财会/评估准则批量下载"
        max_pages = int(b.get("max_pages", 50))

    def _work_channels(ctx):
        ch_labels = {c["key"]: c["label"] for c in mof_cas.get_standards_channels()}
        all_items: list[dict] = []
        seen: set[str] = set()
        for ck in channels:
            if ctx.should_stop():
                break
            ctx.log(f"正在扫描栏目：{ch_labels.get(ck, ck)} ...")
            part = mof_cas.collect_channel_pages(
                ck,
                max_pages=max_pages,
                keyword=b.get("keyword", ""),
                doc_no_kw=b.get("doc_no", ""),
                start_date=b.get("start_date", ""),
                end_date=b.get("end_date", ""),
                ctx=ctx,
            )
            for it in part:
                if it["doc_uid"] not in seen:
                    seen.add(it["doc_uid"])
                    all_items.append(it)
        ctx.log(f"共扫描到 {len(all_items)} 条政策文档，开始抽取 Markdown 与下载附件...")
        mof_cas.download_standards(all_items, out_dir=out_dir, db_fn=_db, ctx=ctx)

    tid = fin_task_mgr.enqueue("standards", label, _work_channels)
    return jsonify({"ok": True, "task_id": tid})


# ==================== 3. 证监会与三大交易所 ====================

@fin_bp.route("/api/fin/regulators/search", methods=["POST"])
def api_regulators_search():
    b = request.get_json() or {}
    org = b.get("org", "csrc")
    ck = b.get("channel_key", "")
    try:
        page_size = int(b.get("page_size", 20))
        if org == "csrc":
            res = csrc.list_csrc_items(
                ck or "csrc_notice",
                page=int(b.get("page", 1)),
                page_size=page_size,
                keyword=b.get("keyword", ""),
                start_date=b.get("start_date", ""),
                end_date=b.get("end_date", ""),
            )
        else:
            res = exchanges.list_exchange_items(
                ck or f"{org}_rules",
                page=int(b.get("page", 1)),
                page_size=page_size,
                keyword=b.get("keyword", ""),
                start_date=b.get("start_date", ""),
                end_date=b.get("end_date", ""),
            )
        return jsonify({"ok": True, **res})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"获取列表失败：{e}"})


@fin_bp.route("/api/fin/regulators/download", methods=["POST"])
def api_regulators_download():
    b = request.get_json() or {}
    out_dir = _dir("regulators")
    items = b.get("items") or []
    org = b.get("org", "csrc")
    ck = b.get("channel_key", "")

    if items:
        label = b.get("label") or f"监管与交易所公告({len(items)}份)"

        def _work(ctx):
            if org == "csrc":
                csrc.download_csrc_items(items, out_dir=out_dir, db_fn=_db, ctx=ctx)
            else:
                exchanges.download_exchange_items(items, out_dir=out_dir, db_fn=_db, ctx=ctx)

        tid = fin_task_mgr.enqueue("regulators", label, _work)
        return jsonify({"ok": True, "task_id": tid})

    label = b.get("label") or f"{org.upper()} 栏目批量下载"
    max_pages = int(b.get("max_pages", 50))

    def _work_pages(ctx):
        if org == "csrc":
            all_items = csrc.collect_csrc_pages(
                ck or "csrc_notice",
                max_pages=max_pages,
                keyword=b.get("keyword", ""),
                start_date=b.get("start_date", ""),
                end_date=b.get("end_date", ""),
                ctx=ctx,
            )
            csrc.download_csrc_items(all_items, out_dir=out_dir, db_fn=_db, ctx=ctx)
        else:
            all_items = exchanges.collect_exchange_pages(
                ck or f"{org}_rules",
                max_pages=max_pages,
                keyword=b.get("keyword", ""),
                start_date=b.get("start_date", ""),
                end_date=b.get("end_date", ""),
                ctx=ctx,
            )
            exchanges.download_exchange_items(all_items, out_dir=out_dir, db_fn=_db, ctx=ctx)

    tid = fin_task_mgr.enqueue("regulators", label, _work_pages)
    return jsonify({"ok": True, "task_id": tid})


# ==================== 4. 专利查询与知识产权 ====================

@fin_bp.route("/api/fin/patents/search", methods=["POST"])
def api_patents_search():
    b = request.get_json() or {}
    try:
        res = cnipa.search_patents(
            applicant=b.get("applicant", ""),
            keyword=b.get("keyword", ""),
            pub_no=b.get("pub_no", ""),
            patent_type=b.get("patent_type", ""),
            start_date=b.get("start_date", ""),
            end_date=b.get("end_date", ""),
            page_num=int(b.get("page_num", 1)),
            page_size=int(b.get("page_size", 10)),
        )
        return jsonify({"ok": True, **res})
    except Exception as e:
        return jsonify({"ok": False, "msg": str(e)})


@fin_bp.route("/api/fin/patents/download", methods=["POST"])
def api_patents_download():
    b = request.get_json() or {}
    out_dir = _dir("patents")
    items = b.get("items") or []
    raw_numbers = b.get("pub_numbers_text", "")

    if raw_numbers:
        nums = cnipa.parse_patent_numbers(raw_numbers)
        if not nums:
            return jsonify({"ok": False, "msg": "未识别到有效的公开号或申请号（如 CN112345678A）"})
        items = [
            {
                "doc_uid": f"cnipa_patent:{n}",
                "pub_no": n,
                "title": n,
                "applicant": "",
                "pub_date": "",
                "file_url": f"{cnipa.EPUB_BASE}/Dxb/Download?pn={n}",
            }
            for n in nums
        ]

    if not items:
        return jsonify({"ok": False, "msg": "请先勾选专利或粘贴公开号"})

    batch_name = b.get("batch_name") or b.get("applicant") or "专利批量下载"
    label = f"专利全文 PDF ({len(items)}件)"

    def _work(ctx):
        cnipa.download_patent_pdfs(
            items, out_dir=out_dir, db_fn=_db, ctx=ctx, batch_name=batch_name
        )

    tid = fin_task_mgr.enqueue("patents", label, _work)
    return jsonify({"ok": True, "task_id": tid})


@fin_bp.route("/api/fin/patents/policy_search", methods=["POST"])
def api_patents_policy_search():
    b = request.get_json() or {}
    try:
        res = cnipa.list_cnipa_policy_items(
            b.get("channel_key", "cnipa_zhengce"),
            keyword=b.get("keyword", ""),
            start_date=b.get("start_date", ""),
            end_date=b.get("end_date", ""),
        )
        return jsonify({"ok": True, **res})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"获取国知局栏目失败：{e}"})


@fin_bp.route("/api/fin/patents/policy_download", methods=["POST"])
def api_patents_policy_download():
    b = request.get_json() or {}
    out_dir = _dir("patents")
    items = b.get("items") or []
    if not items:
        pack = b.get("pack", "")
        channels = (
            [c["key"] for c in cnipa.get_cnipa_policy_channels()]
            if pack
            else [b.get("channel_key", "cnipa_zhengce")]
        )
        label = "一键包：专利/商标审查指南与国知局政策" if pack else "国知局政策批量下载"

        def _work_all(ctx):
            all_items = []
            seen = set()
            for ck in channels:
                try:
                    res = cnipa.list_cnipa_policy_items(
                        ck,
                        keyword=b.get("keyword", ""),
                        start_date=b.get("start_date", ""),
                        end_date=b.get("end_date", ""),
                    )
                    for it in res["items"]:
                        if it["doc_uid"] not in seen:
                            seen.add(it["doc_uid"])
                            all_items.append(it)
                except Exception as exc:
                    ctx.log(f"扫描 {ck} 失败：{exc}", "warn")
            cnipa.download_cnipa_policies(all_items, out_dir=out_dir, db_fn=_db, ctx=ctx)

        tid = fin_task_mgr.enqueue("patents", label, _work_all)
        return jsonify({"ok": True, "task_id": tid})

    label = b.get("label") or f"国知局政策({len(items)}份)"

    def _work(ctx):
        cnipa.download_cnipa_policies(items, out_dir=out_dir, db_fn=_db, ctx=ctx)

    tid = fin_task_mgr.enqueue("patents", label, _work)
    return jsonify({"ok": True, "task_id": tid})


# ==================== 5. 我的常用同步 & 本地文件库 ====================

@fin_bp.route("/api/fin/subscriptions")
def api_fin_subs_list():
    with _db() as conn:
        return jsonify({"ok": True, "items": list_subscriptions(conn)})


@fin_bp.route("/api/fin/subscriptions", methods=["POST"])
def api_fin_subs_add():
    b = request.get_json() or {}
    name = (b.get("name") or "").strip()
    domain = (b.get("domain") or "").strip()
    source = (b.get("source") or "").strip()
    params = b.get("params") or {}
    if not name or not domain:
        return jsonify({"ok": False, "msg": "订阅名称或类型不能为空"})
    sub_id = b.get("sub_id") or make_sub_id(domain, source, params)
    with _db() as conn:
        created = add_subscription(
            conn, sub_id=sub_id, name=name, domain=domain, source=source, params=params
        )
    return jsonify({"ok": True, "sub_id": sub_id, "created": created})


@fin_bp.route("/api/fin/subscriptions/delete", methods=["POST"])
def api_fin_subs_del():
    b = request.get_json() or {}
    with _db() as conn:
        delete_subscription(conn, b.get("sub_id", ""))
    return jsonify({"ok": True})


@fin_bp.route("/api/fin/subscriptions/sync", methods=["POST"])
def api_fin_subs_sync():
    b = request.get_json() or {}
    target_id = b.get("sub_id", "")
    force_full = bool(b.get("force_full", False))
    with _db() as conn:
        subs = [s for s in list_subscriptions(conn) if s.get("enabled", 1)]
    if target_id:
        subs = [s for s in subs if s["sub_id"] == target_id]
    if not subs:
        return jsonify({"ok": False, "msg": "暂无可同步的常用订阅，请先在其他页面点击「★ 收藏为常用同步」"})

    def _work_sync(ctx):
        ctx.log(f"开始同步 {len(subs)} 个常用检索条件...")
        for s in subs:
            if ctx.should_stop():
                break
            p = s["params"]
            dom = s["domain"]
            src = s["source"]
            new_n = 0
            latest_d = ""
            # 首次同步或点「全量补漏」时不做提前截停；日常增量连续命中 15 条本地文件真实存在再截停
            early_n = 0 if (force_full or not s.get("last_sync_at")) else 15
            mode_label = "全量核对补漏" if early_n == 0 else "增量追新"
            ctx.log(f"正在检查更新：{s['name']}（{mode_label}）")
            try:
                if dom == "cninfo":
                    out_dir = _dir("cninfo")
                    stocks = p.get("stocks") or [p.get("stock", "")]
                    all_it = []
                    seen_it = set()
                    for st in stocks:
                        if ctx.should_stop():
                            break
                        col = p.get("column", "szse")
                        if st.startswith(("60", "68")):
                            col = "sse"
                        elif st.startswith(("8", "4", "92")):
                            col = "bj"
                        part = cninfo.collect_announcements_sliced(
                            stock=st,
                            column=col,
                            category=p.get("category", ""),
                            searchkey=p.get("searchkey", ""),
                            start_date=p.get("start_date", ""),
                            end_date=p.get("end_date", ""),
                            exclude_summary=bool(p.get("exclude_summary", True)),
                            exclude_english=bool(p.get("exclude_english", True)),
                            exclude_cancelled=bool(p.get("exclude_cancelled", True)),
                            ctx=ctx,
                        )
                        for x in part:
                            if x["doc_uid"] not in seen_it:
                                seen_it.add(x["doc_uid"])
                                all_it.append(x)
                    if all_it:
                        latest_d = max((x.get("pub_date", "") for x in all_it), default="")
                    ctx.log(f"「{s['name']}」共检索到 {len(all_it)} 条符合条件的公告，开始去重并下载...")
                    new_n = cninfo.run_download_items(
                        all_it, out_dir=out_dir, db_fn=_db, ctx=ctx, early_stop_n=early_n
                    )
                elif dom == "standards":
                    out_dir = _dir("standards")
                    items = mof_cas.collect_channel_pages(
                        p.get("channel_key", "mof_kjs_policy"),
                        max_pages=50,
                        keyword=p.get("keyword", ""),
                        doc_no_kw=p.get("doc_no", ""),
                        start_date=p.get("start_date", ""),
                        end_date=p.get("end_date", ""),
                        ctx=ctx,
                    )
                    if items:
                        latest_d = max((x.get("pub_date", "") for x in items), default="")
                    new_n = mof_cas.download_standards(
                        items, out_dir=out_dir, db_fn=_db, ctx=ctx, early_stop_n=early_n
                    )
                elif dom == "regulators":
                    out_dir = _dir("regulators")
                    if src == "csrc":
                        items = csrc.collect_csrc_pages(
                            p.get("channel_key", "csrc_notice"),
                            max_pages=50,
                            keyword=p.get("keyword", ""),
                            start_date=p.get("start_date", ""),
                            end_date=p.get("end_date", ""),
                            ctx=ctx,
                        )
                        if items:
                            latest_d = max((x.get("pub_date", "") for x in items), default="")
                        new_n = csrc.download_csrc_items(
                            items, out_dir=out_dir, db_fn=_db, ctx=ctx, early_stop_n=early_n
                        )
                    else:
                        items = exchanges.collect_exchange_pages(
                            p.get("channel_key", "sse_rules"),
                            max_pages=50,
                            keyword=p.get("keyword", ""),
                            start_date=p.get("start_date", ""),
                            end_date=p.get("end_date", ""),
                            ctx=ctx,
                        )
                        if items:
                            latest_d = max((x.get("pub_date", "") for x in items), default="")
                        new_n = exchanges.download_exchange_items(
                            items, out_dir=out_dir, db_fn=_db, ctx=ctx, early_stop_n=early_n
                        )
                elif dom == "patents":
                    out_dir = _dir("patents")
                    if src == "cnipa_patent":
                        res = cnipa.search_patents(
                            applicant=p.get("applicant", ""),
                            keyword=p.get("keyword", ""),
                            pub_no=p.get("pub_no", ""),
                            page_num=1,
                            page_size=50,
                        )
                        items = res["items"]
                        if items:
                            latest_d = max((x.get("pub_date", "") for x in items), default="")
                        new_n = cnipa.download_patent_pdfs(
                            items, out_dir=out_dir, db_fn=_db, ctx=ctx,
                            batch_name=p.get("applicant") or s["name"],
                        )
                    else:
                        res = cnipa.list_cnipa_policy_items(
                            p.get("channel_key", "cnipa_zhengce"),
                            keyword=p.get("keyword", ""),
                        )
                        items = res["items"]
                        if items:
                            latest_d = max((x.get("pub_date", "") for x in items), default="")
                        new_n = cnipa.download_cnipa_policies(
                            items, out_dir=out_dir, db_fn=_db, ctx=ctx, early_stop_n=early_n
                        )
                with _db() as conn:
                    update_subscription_sync(conn, s["sub_id"], latest_d, new_n)
                ctx.log(f"「{s['name']}」同步完成，本次新增 {new_n} 份", "ok")
            except Exception as exc:
                ctx.log(f"「{s['name']}」同步出错：{exc}", "err")

    tid = fin_task_mgr.enqueue("sync", f"常用检索同步({len(subs)}项)", _work_sync)
    return jsonify({"ok": True, "task_id": tid})


def _detect_url_target(url: str) -> tuple[str, str, str]:
    """Infer (domain, source, issuer) from URL hostname for quick single-page saving."""
    host = urlparse(url).netloc.lower()
    if "csrc.gov.cn" in host:
        return ("regulators", "csrc", "中国证监会")
    if "sse.com.cn" in host:
        return ("regulators", "sse", "上交所")
    if "szse.cn" in host:
        return ("regulators", "szse", "深交所")
    if "bse.cn" in host:
        return ("regulators", "bse", "北交所")
    if "kjs.mof.gov.cn" in host:
        return ("standards", "mof_kjs", "财政部会计司")
    if "mof.gov.cn" in host:
        return ("standards", "mof_policy", "财政部")
    if "cas.org.cn" in host:
        return ("standards", "cas", "中国资产评估协会")
    if "cnipa.gov.cn" in host:
        return ("patents", "cnipa_policy", "国家知识产权局")
    return ("regulators", "web_clip", host or "网页收藏")


@fin_bp.route("/api/fin/quick_save", methods=["POST"])
def api_fin_quick_save():
    b = request.get_json() or {}
    url = (b.get("url") or "").strip()
    export_pdf = bool(b.get("export_pdf", True))
    if not url.startswith(("http://", "https://")):
        return jsonify({"ok": False, "msg": "请输入以 http:// 或 https:// 开头的有效网址"})
    domain, source, issuer = _detect_url_target(url)
    out_dir = _dir(domain)
    doc_uid = gov_common.make_doc_uid(source, url)
    item = {
        "doc_uid": doc_uid,
        "domain": domain,
        "source": source,
        "channel": "单篇快捷保存",
        "issuer": issuer,
        "title": "",
        "doc_no": "",
        "pub_date": "",
        "detail_url": url,
    }
    try:
        _, total_sz, rel_main = gov_common.download_article_bundle(
            item, out_dir=out_dir, db_fn=_db, export_pdf=export_pdf
        )
        with _db() as conn:
            doc = conn.execute(
                "SELECT * FROM fin_documents WHERE doc_uid = ?", (doc_uid,)
            ).fetchone()
            att_pdf = conn.execute(
                "SELECT local_path FROM fin_attachments WHERE doc_uid = ? AND seq = 0 AND status = 'done'",
                (doc_uid,),
            ).fetchone()
        doc_d = dict(doc) if doc else {}
        return jsonify(
            {
                "ok": True,
                "domain": domain,
                "title": doc_d.get("title", ""),
                "doc_no": doc_d.get("doc_no", ""),
                "pub_date": doc_d.get("pub_date", ""),
                "issuer": doc_d.get("issuer", ""),
                "main_file": rel_main,
                "pdf_file": att_pdf["local_path"] if att_pdf else "",
                "attach_count": doc_d.get("attach_count", 0),
                "size_kb": round(total_sz / 1024, 1),
            }
        )
    except Exception as e:
        return jsonify({"ok": False, "msg": f"保存失败：{e}"})


@fin_bp.route("/api/fin/docs")
def api_fin_docs():
    domain = request.args.get("domain", "")
    status = request.args.get("status", "")
    q = request.args.get("q", "")
    page = int(request.args.get("page", 1))
    page_size = int(request.args.get("page_size", 30))
    with _db() as conn:
        res = query_documents(
            conn, domain=domain, status=status, q=q, page=page, page_size=page_size
        )
        uids = [r["doc_uid"] for r in res["rows"]]
        if uids:
            placeholders = ",".join("?" for _ in uids)
            pdf_rows = conn.execute(
                f"SELECT doc_uid, local_path FROM fin_attachments WHERE doc_uid IN ({placeholders}) AND seq = 0 AND status = 'done'",
                uids,
            ).fetchall()
            pdf_map = {pr["doc_uid"]: pr["local_path"] for pr in pdf_rows}
            for r in res["rows"]:
                r["pdf_file"] = pdf_map.get(r["doc_uid"], "")
    return jsonify({"ok": True, **res})


@fin_bp.route("/api/fin/docs/delete", methods=["POST"])
def api_fin_docs_delete():
    b = request.get_json() or {}
    doc_uids = b.get("doc_uids") or []
    if not doc_uids:
        return jsonify({"ok": False, "msg": "请先选择要删除的记录"})
    with _db() as conn:
        deleted = delete_documents(conn, doc_uids)

    dirs = _CTX["dirs_fn"]()
    removed_files = 0
    for row in deleted:
        root = dirs.get(row["domain"])
        if not root:
            continue
        root_res = root.resolve()
        for rel in [row.get("main_file", ""), *row.get("att_paths", [])]:
            if not rel:
                continue
            p = (root / rel).resolve()
            if root_res in p.parents and p.is_file():
                try:
                    p.unlink()
                    removed_files += 1
                    # Clean up empty parent dirs up to root
                    cur = p.parent
                    while cur != root_res and cur.exists():
                        try:
                            cur.rmdir()
                            cur = cur.parent
                        except OSError:
                            break
                except Exception:
                    pass
    return jsonify({"ok": True, "deleted_count": len(deleted), "removed_files": removed_files})


@fin_bp.route("/api/fin/export_csv")
def api_fin_export_csv():
    domain = request.args.get("domain", "")
    with _db() as conn:
        res = query_documents(conn, domain=domain, page=1, page_size=10000)
    buf = io.StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(["领域", "来源", "栏目", "发布日期", "发文字号/号", "发布机构/公司", "标题", "状态", "本地文件", "原网址"])
    for r in res["rows"]:
        writer.writerow(
            [
                r.get("domain", ""),
                r.get("source", ""),
                r.get("channel", ""),
                r.get("pub_date", ""),
                r.get("doc_no", ""),
                r.get("issuer", ""),
                r.get("title", ""),
                r.get("status", ""),
                r.get("main_file", ""),
                r.get("detail_url", ""),
            ]
        )
    return Response(
        buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="zhiku_fin_docs.csv"'},
    )


@fin_bp.route("/api/fin/open_local", methods=["POST"])
def api_fin_open_local():
    b = request.get_json() or {}
    domain = b.get("domain", "")
    rel = b.get("main_file", "")
    reveal = bool(b.get("reveal", False))
    try:
        root = _dir(domain)
        target = (root / rel).resolve() if rel else root.resolve()
        if not target.exists():
            return jsonify({"ok": False, "msg": "文件或目录不存在"})
        if sys.platform == "darwin":
            cmd = ["open", "-R", str(target)] if reveal and target.is_file() else ["open", str(target)]
            subprocess.Popen(cmd)
        elif sys.platform.startswith("win"):
            if reveal and target.is_file():
                subprocess.Popen(["explorer", "/select,", str(target)])
            else:
                os.startfile(str(target))
        else:
            subprocess.Popen(["xdg-open", str(target.parent if reveal and target.is_file() else target)])
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"打开失败：{e}"})


@fin_bp.route("/fin_files/<domain>/<path:filename>")
def serve_fin_file(domain: str, filename: str):
    if domain not in ("cninfo", "standards", "regulators", "patents"):
        abort(404)
    root = _dir(domain)
    return send_from_directory(root, filename, as_attachment=False)
