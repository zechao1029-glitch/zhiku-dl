"""核心逻辑单元测试。"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

from zhiku_dl import server


class TestServerCore(unittest.TestCase):
    def test_parse_search_form_linkage_and_filters(self):
        conds, page_id, sort_fields = server.parse_search_form({
            "keyword": "买卖合同 违约金",
            "level": "1",
            "ajlx": "02",
            "spcx": "0201",
            "spcx_level": "1",
            "ay_code": "100",
            "ay_level": "2",
            "cprq_start": "2024-01-01",
            "cprq_end": "2024-12-31",
            "sort": "desc",
        })
        keys = [(c["key"], c["value"]) for c in conds]
        self.assertIn(("s21", "买卖合同"), keys)
        self.assertIn(("s21", "违约金"), keys)
        self.assertIn(("s4", "1"), keys)
        self.assertIn(("s8", "02"), keys)
        self.assertIn(("s9", "0201"), keys)
        self.assertIn(("s12", "100"), keys)
        self.assertIn(("cprq", "2024-01-01 TO 2024-12-31"), keys)
        self.assertEqual(page_id, "ff65ff289318d50f7558238a86790979")
        self.assertEqual(sort_fields, "s50%3Adesc")

    def test_reject_project_dir_as_download_dir(self):
        client = server.app.test_client()
        resp = client.post("/api/settings", json={"download_dir": str(server.BASE)})
        data = resp.get_json()
        self.assertFalse(data["ok"])
        self.assertIn("代码仓库", data["msg"])

        resp_sub = client.post("/api/settings", json={"download_dir": str(server.PKG_DIR)})
        self.assertFalse(resp_sub.get_json()["ok"])

    def test_download_failure_reason_persisted_and_searchable(self):
        orig_db, orig_dl = server.DB_PATH, server.DOWNLOAD_DIR
        try:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                server.DB_PATH = td_path / "test.db"
                server.DOWNLOAD_DIR = td_path / "dl"
                server.DOWNLOAD_DIR.mkdir()
                server.db_init()
                with server.db() as c:
                    c.execute(
                        "INSERT INTO docs(doc_id,title,court,case_no,date,keyword,status) VALUES(?,?,?,?,?,?,?)",
                        ("doc_timeout", "超时测试", "最高法", "(2026)1号", "2026-01-01", "测试", "pending"),
                    )
                    c.execute(
                        "INSERT INTO docs(doc_id,title,court,case_no,date,keyword,status) VALUES(?,?,?,?,?,?,?)",
                        ("doc_502", "网关测试", "最高法", "(2026)2号", "2026-01-01", "测试", "pending"),
                    )

                m_timeout = MagicMock()
                m_timeout.post.side_effect = requests.Timeout("timed out")
                with patch.object(server, "build_session", return_value=m_timeout):
                    res, *_ = server._download_single_doc("doc_timeout", "c", "ua")
                self.assertEqual(res, "failed")

                ok_post = MagicMock()
                ok_post.status_code = 200
                ok_post.json.return_value = {"code": 0}
                bad_get = MagicMock()
                bad_get.status_code = 502
                bad_get.text = "Bad Gateway"
                m_502 = MagicMock()
                m_502.post.return_value = ok_post
                m_502.get.return_value = bad_get
                with patch.object(server, "build_session", return_value=m_502):
                    res2, *_ = server._download_single_doc("doc_502", "c", "ua")
                self.assertEqual(res2, "failed")

                client = server.app.test_client()
                r = client.get("/api/db_docs?q=502").get_json()
                self.assertEqual(r["total"], 1)
                self.assertIn("HTTP 502", r["items"][0]["err"])
        finally:
            server.DB_PATH = orig_db
            server.DOWNLOAD_DIR = orig_dl

    def test_reject_project_dir_as_laws_download_dir(self):
        client = server.app.test_client()
        resp = client.post("/api/settings", json={"laws_download_dir": str(server.BASE)})
        data = resp.get_json()
        self.assertFalse(data["ok"])
        self.assertIn("代码仓库", data["msg"])

    def test_portable_home_paths_and_split_subdirs(self):
        defaults = server._default_settings()
        self.assertEqual(defaults["download_dir"], "~/智库快下/诉讼案例")
        self.assertEqual(defaults["laws_download_dir"], "~/智库快下/法律法规")
        self.assertEqual(defaults["db_path"], "~/.zhiku-dl/zhiku.db")
        self.assertEqual(defaults["config_path"], "~/.zhiku-dl/config.json")
        # Portable path formatting strips machine-specific home prefix
        sample = Path.home() / "智库快下" / "法律法规"
        self.assertEqual(server._to_portable_path(sample), "~/智库快下/法律法规")
        client = server.app.test_client()
        s = client.get("/api/settings").get_json()
        for key in ("download_dir", "laws_download_dir", "db_path", "config_path"):
            if Path(s[key]).expanduser().is_relative_to(Path.home()):
                self.assertTrue(s[key].startswith("~/"), f"{key} should start with ~/: {s[key]}")

    def test_health_and_posix_rel_path(self):
        from zhiku_dl import laws

        client = server.app.test_client()
        h = client.get("/api/health").get_json()
        self.assertEqual(h, {"ok": True, "app": "zhiku-dl"})

        rel = laws.rel_file_path(Path("/tmp/laws"), Path("/tmp/laws/法律/民法典.docx"))
        self.assertEqual(rel, "法律/民法典.docx")
        self.assertNotIn("\\", rel)

    def test_resolve_port_detects_running_or_busy(self):
        with patch.object(server, "_is_port_in_use", return_value=False):
            p, running = server._resolve_port(5050)
            self.assertEqual((p, running), (5050, False))

        with patch.object(server, "_is_port_in_use", return_value=True), \
             patch.object(server, "_is_zhiku_running_on", return_value=True):
            p, running = server._resolve_port(5050)
            self.assertEqual((p, running), (5050, True))

        # Port 5050 busy by another app, 5051 free
        with patch.object(server, "_is_port_in_use", side_effect=lambda port: port == 5050), \
             patch.object(server, "_is_zhiku_running_on", return_value=False):
            p, running = server._resolve_port(5050)
            self.assertEqual((p, running), (5051, False))

    def test_laws_payload_and_target_path(self):
        from zhiku_dl import laws

        p = laws.build_list_payload(search_content="民法典", category="fl", sxx=[3], order="1", page_num=2, page_size=50)
        self.assertEqual(p["searchContent"], "民法典")
        self.assertIn(110, p["flfgCodeId"])
        self.assertEqual(p["sxx"], [3])
        self.assertEqual(p["orderByParam"]["order"], "1")
        self.assertEqual(p["pageNum"], 2)
        self.assertEqual(p["pageSize"], 50)

        out = laws.target_path(
            Path("/tmp/laws"),
            {"bbbs": "abcdef1234567890", "title": "测试/法:规", "flxz": "法律", "gbrq": "2026-05-01"},
        )
        self.assertEqual(out, Path("/tmp/laws/法律/测试_法_规_20260501_abcdef12.docx"))

    def test_laws_download_and_db_docs_api(self):
        import time
        from zhiku_dl import laws

        orig_db, orig_laws_dir = server.DB_PATH, server.LAWS_DOWNLOAD_DIR
        try:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                server.DB_PATH = td_path / "test.db"
                server.LAWS_DOWNLOAD_DIR = td_path / "laws"
                server.LAWS_DOWNLOAD_DIR.mkdir()
                server.db_init()

                sample_rec = {
                    "bbbs": "ff808181a22bc96801a235931a2925d1",
                    "title": "测试行政法规条例",
                    "flxz": "行政法规",
                    "zdjgName": "国务院",
                    "gbrq": "2026-11-23",
                    "sxrq": "2027-01-01",
                    "sxx": 4,
                }
                fake_docx = b"PK\x03\x04" + b"0" * 200
                mock_resp = MagicMock()
                mock_resp.status_code = 200
                mock_resp.content = fake_docx

                with patch.object(laws, "api_post", return_value={"code": 200, "data": [{"url": "https://obs.example/test.docx"}]}), \
                     patch("requests.Session.get", return_value=mock_resp):
                    client = server.app.test_client()
                    r = client.post("/api/laws/download", json={"mode": "selected", "records": [sample_rec], "concurrency": 2}).get_json()
                    self.assertTrue(r["ok"])
                    for _ in range(50):
                        st = client.get("/api/laws/status").get_json()
                        if not st["running"]:
                            break
                        time.sleep(0.05)
                    self.assertEqual(st["phase"], "done")
                    self.assertEqual(st["done"], 1)
                    self.assertEqual(st["failed"], 0)

                    docs = client.get("/api/laws/db_docs?q=行政法规").get_json()
                    self.assertEqual(docs["total"], 1)
                    self.assertEqual(docs["done"], 1)
                    rel_file = docs["items"][0]["file"]
                    dl = client.get(f"/laws_downloads/{rel_file}")
                    self.assertEqual(dl.status_code, 200)
                    self.assertEqual(dl.data, fake_docx)
        finally:
            server.DB_PATH = orig_db
            server.LAWS_DOWNLOAD_DIR = orig_laws_dir


if __name__ == "__main__":
    unittest.main()
