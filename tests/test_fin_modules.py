# -*- coding: utf-8 -*-
"""Unit tests for financial, regulatory, accounting standards, and patent modules."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from zhiku_dl import server
from zhiku_dl.core.doc_saver import extract_article_to_markdown, verify_file_magic
from zhiku_dl.core.fin_db import (
    add_subscription,
    delete_subscription,
    is_doc_done,
    list_subscriptions,
    query_documents,
    upsert_document,
)
from zhiku_dl.providers import cninfo, cnipa


class TestFinModules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name)
        self._orig_db = server.DB_PATH
        self._orig_cninfo = server.CNINFO_DOWNLOAD_DIR
        self._orig_std = server.STANDARDS_DOWNLOAD_DIR
        self._orig_reg = server.REGULATORS_DOWNLOAD_DIR
        self._orig_pat = server.PATENTS_DOWNLOAD_DIR
        server.DB_PATH = self.tmp_path / "test_zhiku.db"
        server.CNINFO_DOWNLOAD_DIR = self.tmp_path / "cninfo"
        server.STANDARDS_DOWNLOAD_DIR = self.tmp_path / "standards"
        server.REGULATORS_DOWNLOAD_DIR = self.tmp_path / "regulators"
        server.PATENTS_DOWNLOAD_DIR = self.tmp_path / "patents"
        server.db_init()
        self.client = server.app.test_client()

    def tearDown(self):
        server.DB_PATH = self._orig_db
        server.CNINFO_DOWNLOAD_DIR = self._orig_cninfo
        server.STANDARDS_DOWNLOAD_DIR = self._orig_std
        server.REGULATORS_DOWNLOAD_DIR = self._orig_reg
        server.PATENTS_DOWNLOAD_DIR = self._orig_pat
        self.tmp.cleanup()

    def test_html_to_clean_markdown_and_attachments(self):
        html = """
        <html><body>
          <nav>导航菜单</nav>
          <div class="TRS_Editor">
            <p>财会〔2024〕18号</p>
            <h2>一、关于长期股权投资的会计处理</h2>
            <p>企业应当按照相关规定执行。</p>
            <a href="./202412/P020241206001.pdf">附件1：解释第18号原文.pdf</a>
          </div>
          <footer>版权所有</footer>
        </body></html>
        """
        md, atts = extract_article_to_markdown(
            html,
            base_url="https://kjs.mof.gov.cn/zhengcefabu/202412/t20241206_12345.htm",
            title="关于印发《企业会计准则解释第18号》的通知",
            issuer="财政部会计司",
            pub_date="2024-12-06",
            channel="企业会计准则解释",
        )
        self.assertIn('doc_no: "财会〔2024〕18号"', md)
        self.assertIn("## 一、关于长期股权投资的会计处理", md)
        self.assertNotIn("导航菜单", md)
        self.assertNotIn("版权所有", md)
        self.assertEqual(len(atts), 1)
        self.assertEqual(
            atts[0]["url"],
            "https://kjs.mof.gov.cn/zhengcefabu/202412/202412/P020241206001.pdf",
        )

    def test_csrc_boilerplate_table_strip_and_party_suffix(self):
        from zhiku_dl.core.doc_saver import extract_article_bundle
        html = """
        <html>
        <head>
          <meta name="ArticleTitle" content="中国证券监督管理委员会行政处罚决定书">
          <meta name="PubDate" content="2026-10-30 17:52:52">
          <meta name="ContentSource" content="中国证监会">
        </head>
        <body>
          <div class="detail-news">
            <table><tr><th>索 引 号</th><td>bm56000001/2026-00012500</td><th>发布机构</th><td></td></tr></table>
            <p>〔2026〕59号</p>
            <p>当事人:高裕弟,男,时任苏州清越光电科技股份有限公司(以下简称清越科技)董事长。</p>
            <p>令第\n185\n号规定。</p>
            <a class="print" href="javascript:window.print()">【打印】</a>
          </div>
        </body>
        </html>
        """
        b = extract_article_bundle(
            html,
            base_url="https://www.csrc.gov.cn/csrc/c101928/c7667584/content.shtml",
        )
        self.assertEqual(b["title"], "中国证券监督管理委员会行政处罚决定书")
        self.assertEqual(b["doc_no"], "〔2026〕59号")
        self.assertEqual(b["pub_date"], "2026-10-30")
        self.assertEqual(b["issuer"], "中国证监会")
        self.assertEqual(b["subject_suffix"], "高裕弟_清越科技")
        self.assertNotIn("索 引 号", b["markdown"])
        self.assertNotIn("【打印】", b["markdown"])
        self.assertIn("令第185号", b["markdown"])

    def test_verify_file_magic(self):
        bad_pdf = self.tmp_path / "bad.pdf"
        bad_pdf.write_bytes(b"<html><body>403 Forbidden</body></html>" + b" " * 50)
        ok, _ = verify_file_magic(bad_pdf)
        self.assertFalse(ok)

        good_pdf = self.tmp_path / "good.pdf"
        good_pdf.write_bytes(b"%PDF-1.7\n" + b"0" * 100)
        ok2, _ = verify_file_magic(good_pdf)
        self.assertTrue(ok2)

    def test_cninfo_date_bisection(self):
        calls = []

        def fake_post_query(**kwargs):
            se = kwargs["se_date"]
            calls.append(se)
            s1, s2 = se.split("~")
            if s1 == "2024-01-01" and s2 == "2024-01-04":
                return {"totalAnnouncement": 3200, "announcements": []}
            return {
                "totalAnnouncement": 1,
                "announcements": [
                    {
                        "announcementId": f"id_{s1}",
                        "secCode": "000001",
                        "secName": "平安银行",
                        "announcementTitle": f"测试公告_{s1}",
                        "announcementTime": 1704067200000,
                        "adjunctUrl": f"final/{s1}.pdf",
                        "adjunctType": "PDF",
                    }
                ],
            }

        with patch.object(cninfo, "_post_query", side_effect=fake_post_query):
            items = cninfo.collect_announcements_sliced(
                start_date="2024-01-01", end_date="2024-01-04"
            )
        self.assertEqual(len(items), 2)
        self.assertIn("2024-01-01~2024-01-02", calls)
        self.assertIn("2024-01-03~2024-01-04", calls)

    def test_patent_number_parser(self):
        nums = cnipa.parse_patent_numbers("CN112345678A, cn213456789u\nINVALID\nCN112345678A")
        self.assertEqual(nums, ["CN112345678A", "CN213456789U"])

    def test_cninfo_infer_category_label(self):
        self.assertEqual(
            cninfo.infer_category_label({"announcementTitle": "贵州茅台2026年第三季度报告", "announcementType": "010307"}, ""),
            "三季度报告",
        )
        self.assertEqual(
            cninfo.infer_category_label({"announcementTitle": "贵州茅台第五届董事会第八次会议决议公告", "announcementType": "01010503"}, ""),
            "董事会公告",
        )
        self.assertEqual(
            cninfo.infer_category_label({"announcementTitle": "贵州茅台2026年中期利润分配方案公告", "announcementType": "011301"}, ""),
            "权益分派_分红",
        )

    def test_fin_db_and_routes(self):
        with server.db() as conn:
            upsert_document(
                conn,
                {
                    "doc_uid": "mof_kjs:abc123",
                    "domain": "standards",
                    "source": "mof_kjs",
                    "channel": "企业会计准则",
                    "title": "企业会计准则第14号——收入",
                    "doc_no": "财会〔2017〕22号",
                    "issuer": "财政部会计司",
                    "pub_date": "2017-07-05",
                    "main_file": "财政部会计司/企业会计准则/收入.md",
                    "status": "done",
                },
            )
            self.assertTrue(is_doc_done(conn, "mof_kjs:abc123"))
            res = query_documents(conn, domain="standards", q="收入")
            self.assertEqual(res["total"], 1)

            add_subscription(
                conn,
                sub_id="sub1",
                name="财政部政策",
                domain="standards",
                source="mof_cas",
                params={"channel_key": "mof_kjs_policy"},
            )
            self.assertEqual(len(list_subscriptions(conn)), 1)
            delete_subscription(conn, "sub1")
            self.assertEqual(len(list_subscriptions(conn)), 0)

        r_meta = self.client.get("/api/fin/meta")
        self.assertEqual(r_meta.status_code, 200)
        self.assertTrue(r_meta.get_json()["ok"])

        r_docs = self.client.get("/api/fin/docs?domain=standards")
        self.assertEqual(r_docs.status_code, 200)
        self.assertEqual(r_docs.get_json()["total"], 1)

        r_csv = self.client.get("/api/fin/export_csv")
        self.assertEqual(r_csv.status_code, 200)
        self.assertIn("企业会计准则第14号", r_csv.data.decode("utf-8"))

        # Test delete document endpoint
        f_rel = "财政部会计司/企业会计准则/收入.md"
        f_abs = server.STANDARDS_DOWNLOAD_DIR / f_rel
        f_abs.parent.mkdir(parents=True, exist_ok=True)
        f_abs.write_text("# 收入", encoding="utf-8")
        r_del = self.client.post("/api/fin/docs/delete", json={"doc_uids": ["mof_kjs:abc123"]})
        self.assertEqual(r_del.status_code, 200)
        self.assertTrue(r_del.get_json()["ok"])
        self.assertFalse(f_abs.exists())
        with server.db() as conn:
            self.assertFalse(is_doc_done(conn, "mof_kjs:abc123"))


if __name__ == "__main__":
    unittest.main()
