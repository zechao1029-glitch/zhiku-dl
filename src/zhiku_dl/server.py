#!/usr/bin/env python3
"""
智库快下 — 多源公开资料（诉讼案例、法律法规等）检索预览与批量下载中心
启动: uv run zhiku-dl
访问: http://localhost:5050
"""
import argparse, requests, json, base64, time, random, threading, os, signal, re, sqlite3, shutil, subprocess, sys, logging, socket, webbrowser
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, unquote
from datetime import datetime
from collections import deque
from Crypto.Cipher import DES3
from flask import Flask, request, jsonify, send_from_directory, abort

from zhiku_dl import laws as flk
from zhiku_dl.core.fin_db import init_fin_db
from zhiku_dl.routes.fin_api import fin_bp, init_fin_routes

app = Flask(__name__)
PKG_DIR = Path(__file__).parent.resolve()
BASE = PKG_DIR.parent.parent
HOME_APP_DIR = Path.home() / ".zhiku-dl"
HOME_APP_DIR.mkdir(parents=True, exist_ok=True)
INDEX_HTML = PKG_DIR / "static" / "index.html"
CASES_DIC_JSON = PKG_DIR / "data" / "cases_dic.json"
SETTINGS_FILE = HOME_APP_DIR / "settings.json"

def _is_project_path(path_obj: Path) -> bool:
    """判断路径是否位于代码仓库目录内，防止下载文件污染源码。"""
    try:
        r = path_obj.resolve()
        return r == BASE or BASE in r.parents
    except Exception:
        return False

# ============ 目录配置（默认放在用户家目录，可通过设置页修改） ============
def _load_settings():
    if SETTINGS_FILE.exists():
        try:
            return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}

def _to_portable_path(path_obj: Path | str) -> str:
    """将位于用户家目录下的路径统一转为跨平台的 ~/... 相对写法，避免硬编码本机用户名或盘符。"""
    p = Path(path_obj).expanduser()
    try:
        resolved = p.resolve() if p.exists() else p
        home = Path.home().resolve()
        if resolved == home:
            return "~"
        rel = resolved.relative_to(home)
        return "~/" + rel.as_posix()
    except Exception:
        return str(p)

def _default_settings():
    return {
        "download_dir": "~/智库快下/诉讼案例",
        "laws_download_dir": "~/智库快下/法律法规",
        "cninfo_download_dir": "~/智库快下/上市公司公告",
        "standards_download_dir": "~/智库快下/财会与评估准则政策",
        "regulators_download_dir": "~/智库快下/监管规则与交易所公告",
        "patents_download_dir": "~/智库快下/专利与知识产权",
        "db_path": "~/.zhiku-dl/zhiku.db",
        "config_path": "~/.zhiku-dl/config.json",
        "auto_create_dir": True,
    }

def _upgrade_legacy_settings_dict(raw: dict) -> bool:
    """将旧版默认路径字段（文书快下 / 法库快下）平滑升级为 ~/智库快下/... 规范路径，返回是否有修改。"""
    changed = False
    rules = (
        ("download_dir", ("文书快下/downloads", "法库快下/诉讼案例"), "~/智库快下/诉讼案例"),
        ("laws_download_dir", ("文书下载/laws", "法库快下/法律法规"), "~/智库快下/法律法规"),
        ("db_path", (".faku-dl/faku.db", ".wenshu-dl/wenshu.db"), "~/.zhiku-dl/zhiku.db"),
        ("config_path", (".faku-dl/config.json", ".wenshu-dl/config.json"), "~/.zhiku-dl/config.json"),
    )
    for k, old_suffixes, new_val in rules:
        v = str(raw.get(k, "")).replace("\\", "/")
        if any(v.endswith(s) for s in old_suffixes):
            raw[k] = new_val
            changed = True
    return changed


def _migrate_legacy_files():
    """首次迁移：把旧 ~/.faku-dl/、~/.wenshu-dl/ 或 ~/.benchbot/ 的数据平滑迁移到 ~/.zhiku-dl/"""
    legacy_dirs = (Path.home() / ".faku-dl", Path.home() / ".wenshu-dl", Path.home() / ".benchbot", BASE)
    # 1. 迁移数据库（旧名 faku.db / wenshu.db -> 新名 zhiku.db）
    db_target = HOME_APP_DIR / "zhiku.db"
    if not db_target.exists():
        for src_dir in legacy_dirs:
            for old_name in ("zhiku.db", "faku.db", "wenshu.db"):
                legacy = src_dir / old_name
                if legacy.exists():
                    try:
                        shutil.copy2(legacy, db_target)
                        break
                    except Exception:
                        pass
            if db_target.exists():
                break
    # 2. 迁移认证配置与路径设置
    for fname in ("config.json", "settings.json"):
        target = HOME_APP_DIR / fname
        if target.exists():
            if fname == "settings.json":
                try:
                    raw = json.loads(target.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and _upgrade_legacy_settings_dict(raw):
                        target.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass
            continue
        for src_dir in legacy_dirs:
            legacy = src_dir / fname
            if legacy.exists():
                try:
                    if fname == "settings.json":
                        raw = json.loads(legacy.read_text(encoding="utf-8"))
                        if isinstance(raw, dict):
                            _upgrade_legacy_settings_dict(raw)
                            target.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
                            break
                    shutil.copy2(legacy, target)
                    break
                except Exception:
                    pass

_migrate_legacy_files()

def get_settings():
    defaults = _default_settings()
    s = dict(defaults)
    loaded = _load_settings()
    for k, v in loaded.items():
        if isinstance(v, str) and not v.strip() and k in defaults:
            s[k] = defaults[k]
        else:
            s[k] = v
    # 路径规范化（严禁把代码目录或其子目录当作下载目录；统一以跨平台 ~/... 展示与存储）
    for key in (
        "download_dir",
        "laws_download_dir",
        "cninfo_download_dir",
        "standards_download_dir",
        "regulators_download_dir",
        "patents_download_dir",
    ):
        p = Path(s[key]).expanduser()
        if _is_project_path(p):
            p = Path(defaults[key]).expanduser()
        s[key] = _to_portable_path(p)
    s["db_path"] = _to_portable_path(Path(s["db_path"]).expanduser())
    s["config_path"] = _to_portable_path(Path(s["config_path"]).expanduser())
    return s

def save_settings(s):
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")

# 启动时根据 settings 初始化路径
_SETT = get_settings()
DOWNLOAD_DIR = Path(_SETT["download_dir"]).expanduser()
LAWS_DOWNLOAD_DIR = Path(_SETT["laws_download_dir"]).expanduser()
CNINFO_DOWNLOAD_DIR = Path(_SETT["cninfo_download_dir"]).expanduser()
STANDARDS_DOWNLOAD_DIR = Path(_SETT["standards_download_dir"]).expanduser()
REGULATORS_DOWNLOAD_DIR = Path(_SETT["regulators_download_dir"]).expanduser()
PATENTS_DOWNLOAD_DIR = Path(_SETT["patents_download_dir"]).expanduser()
DB_PATH = Path(_SETT["db_path"]).expanduser()
CONFIG_PATH = Path(_SETT["config_path"]).expanduser()
for _d in (
    DOWNLOAD_DIR,
    LAWS_DOWNLOAD_DIR,
    CNINFO_DOWNLOAD_DIR,
    STANDARDS_DOWNLOAD_DIR,
    REGULATORS_DOWNLOAD_DIR,
    PATENTS_DOWNLOAD_DIR,
):
    _d.mkdir(parents=True, exist_ok=_SETT.get("auto_create_dir", True))
Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
Path(CONFIG_PATH).parent.mkdir(parents=True, exist_ok=True)


def get_fin_dirs() -> dict[str, Path]:
    return {
        "cninfo": CNINFO_DOWNLOAD_DIR,
        "standards": STANDARDS_DOWNLOAD_DIR,
        "regulators": REGULATORS_DOWNLOAD_DIR,
        "patents": PATENTS_DOWNLOAD_DIR,
    }

# ============ SQLite ============
SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (
    doc_id TEXT PRIMARY KEY,
    title TEXT,
    court TEXT,
    case_no TEXT,
    date TEXT,
    keyword TEXT,
    file TEXT,
    size_k INTEGER DEFAULT 0,
    status TEXT DEFAULT 'pending',   -- pending / downloading / done / skipped / failed
    ts TEXT,
    err TEXT
);
CREATE INDEX IF NOT EXISTS idx_docs_status ON docs(status);
CREATE INDEX IF NOT EXISTS idx_docs_keyword ON docs(keyword);
"""

@contextmanager
def db():
    conn = sqlite3.connect(str(DB_PATH), timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def db_init():
    with db() as c:
        c.executescript(SCHEMA)
        c.executescript(flk.LAWS_SCHEMA)
        init_fin_db(c)
        cols = {r["name"] for r in c.execute("PRAGMA table_info(docs)").fetchall()}
        if "err" not in cols:
            c.execute("ALTER TABLE docs ADD COLUMN err TEXT")
        c.execute("UPDATE docs SET status='failed', err='任务被中断（服务重启）' WHERE status='downloading'")
    # 从 meta.jsonl 导入历史记录（首次运行）
    meta = DOWNLOAD_DIR / "meta.jsonl"
    if meta.exists():
        with open(meta, encoding="utf-8") as f:
            rows = [json.loads(l) for l in f if l.strip()]
        if rows:
            with db() as c:
                for r in rows:
                    c.execute(
                        "INSERT OR IGNORE INTO docs(doc_id,title,court,case_no,date,keyword,file,size_k,status,ts) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (r.get("docId"), r.get("title"), r.get("court"), r.get("case_no"),
                         r.get("date"), r.get("keyword","supreme"), r.get("file",""),
                         0, "done", r.get("ts", ""))
                    )

init_fin_routes(db_fn=db, dirs_fn=get_fin_dirs)
app.register_blueprint(fin_bp)

# ============ 全局状态与任务队列 ============
status = {
    "running": False,
    "paused": False,
    "task_id": "",
    "target": 0,
    "done": 0,
    "already": 0,
    "skipped": 0,
    "failed": 0,
    "page": 0,
    "keyword": "",
    "speed": 0,
    "eta_sec": 0,
    "logs": [],
    "count": 0,
    "elapsed_sec": 0,
    "title_match": "",
}
speed_series = deque(maxlen=120)
lock = threading.RLock()
queue_cond = threading.Condition(lock)
worker_thread = None
stop_event = threading.Event()
task_seq = 0
task_queue = deque()
task_history = deque(maxlen=30)
law_mgr = flk.LawDownloadManager(db_factory=db, dir_getter=lambda: LAWS_DOWNLOAD_DIR)
current_task = None

def log(msg, level="info"):
    ts = datetime.now().strftime("%H:%M:%S")
    with lock:
        status["logs"].append({
            "t": ts,
            "m": msg[:300],
            "level": level
        })
        if len(status["logs"]) > 500:
            status["logs"] = status["logs"][-500:]
    print(f"[{ts}] [{level.upper()}] {msg}", flush=True)

def _load_saved_config():
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}

def _save_auth_config(cookie_str, token, ua=None):
    if not cookie_str or "..." in cookie_str:
        return
    cfg_save = _load_saved_config()
    cfg_save["cookie"] = cookie_str
    if token:
        cfg_save["token"] = token
    if ua:
        cfg_save["ua"] = ua
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg_save, ensure_ascii=False, indent=2), encoding="utf-8")

def _resolve_auth(req_cfg):
    saved = _load_saved_config()
    raw_cookie = (req_cfg.get("cookie") or "").strip()
    if not raw_cookie or "..." in raw_cookie:
        cookie_str = (saved.get("cookie") or "").strip()
    else:
        cookie_str = raw_cookie
    raw_token = (req_cfg.get("token") or "").strip()
    token = raw_token or (saved.get("token") or "WFMbcfX319q3Yq2CreVIh65n")
    ua = req_cfg.get("ua") or saved.get("ua")
    return cookie_str, token, ua

# ============ 官网同款搜索条件解析 ============
# 官网高级检索 → queryCondition key 映射（从 wenshu 前端 index.js addParams 函数逆向）
#   s1  = 案件名称 / 标题关键词
#   s2  = 法院名称
#   s3  = 案号
#   s4  = 法院层级 (fycj code: 1最高 2高级 3中级 4基层)
#   s6  = 文书类型 (wslx code)
#   s8  = 案件类型 (ajlx code)
#   s9  = 审判程序 (spcx code)
#   s11~s15 = 案由 (按层级，value 是案由 id)
#   s21 = 全文检索
#   cprq = 裁判日期范围
def parse_search_form(form):
    """把前端表单 dict 转成 queryCondition 列表"""
    conditions = []
    
    # 全文检索（s21，空格分词支持多个）
    kw = form.get("keyword", "").strip()
    if kw:
        for w in kw.split():
            if w:
                conditions.append({"key": "s21", "value": w})
    
    # 案件名称
    title = form.get("title", "").strip()
    if title:
        conditions.append({"key": "s1", "value": title})
    
    # 法院名称
    court = form.get("court", "").strip()
    if court:
        conditions.append({"key": "s2", "value": court})
    
    # 案号
    case_no = form.get("case_no", "").strip()
    if case_no:
        conditions.append({"key": "s3", "value": case_no})
    
    # 法院层级 (s4) — fycj code (0=全部)
    level = form.get("level", "").strip()
    FYCJ = {"supreme": "1", "high": "2", "middle": "3", "base": "4", "1": "1", "2": "2", "3": "3", "4": "4"}
    if level in FYCJ:
        conditions.append({"key": "s4", "value": FYCJ[level]})
    
    # 案件类型 (s8) — ajlx code
    ajlx = form.get("ajlx", "").strip()
    if ajlx:
        conditions.append({"key": "s8", "value": ajlx})
    
    # 文书类型 (s6) — wslx code (00=全部)
    wslx = form.get("wslx", "").strip()
    if wslx and wslx != "00":
        conditions.append({"key": "s6", "value": wslx})
    
    # 审判程序 (一级 s9 / 二级 s10) — spcx code
    spcx = form.get("spcx", "").strip()
    spcx_level = str(form.get("spcx_level") or "1").strip()
    if spcx:
        spcx_key = "s10" if spcx_level == "2" else "s9"
        conditions.append({"key": spcx_key, "value": spcx})

    # 案例等级 (s44)
    aldj = form.get("aldj", "").strip()
    if aldj:
        conditions.append({"key": "s44", "value": aldj})

    # 公开类型 (s43)
    gklx = form.get("gklx", "").strip()
    if gklx:
        conditions.append({"key": "s43", "value": gklx})
    
    # 案由 (s11~s15) — 前端算好层级和 code
    ay_code = form.get("ay_code", "").strip()
    ay_level = int(form.get("ay_level") or 0)
    if ay_code and 1 <= ay_level <= 5:
        conditions.append({"key": f"s{10 + ay_level}", "value": ay_code})
    elif form.get("ay", "").strip():
        # 兼容旧：传了中文名就当 s21 全文兜底
        conditions.append({"key": "s21", "value": form.get("ay").strip()})

    # 关键字聚合筛选 (s45，支持多选)
    s45_vals = form.get("s45") or []
    if isinstance(s45_vals, str):
        s45_vals = [x.strip() for x in s45_vals.split(",") if x.strip()]
    for kw45 in s45_vals:
        kw45 = str(kw45).strip()
        if kw45:
            conditions.append({"key": "s45", "value": kw45})
    
    # 裁判日期范围
    cprq_start = form.get("cprq_start", "").strip()
    cprq_end = form.get("cprq_end", "").strip()
    if cprq_start or cprq_end:
        start = cprq_start or "2000-01-01"
        end = cprq_end or "2099-01-01"
        conditions.append({"key": "cprq", "value": f"{start} TO {end}"})
    
    # page_id 频道映射
    PAGE_IDS = {
        "supreme": "ff65ff289318d50f7558238a86790979",
        "1": "ff65ff289318d50f7558238a86790979",
        "high": "8727eb1e82a9cbb7dbead06ad6d5018b",
        "2": "8727eb1e82a9cbb7dbead06ad6d5018b",
        "middle": "8727eb1e82a9cbb7dbead06ad6d5018b",
        "3": "8727eb1e82a9cbb7dbead06ad6d5018b",
        "base": "8727eb1e82a9cbb7dbead06ad6d5018b",
        "4": "8727eb1e82a9cbb7dbead06ad6d5018b",
    }
    page_id = PAGE_IDS.get(level, form.get("page_id") or "ff65ff289318d50f7558238a86790979")
    
    # 排序
    sort = form.get("sort", "desc")
    sortFields = f"s50%3A{sort}"
    
    return conditions, page_id, sortFields

# ============ cURL 粘贴解析 ============
def parse_curl(raw):
    """从 cURL 命令里提取 Cookie / Token / Referer / UA"""
    result = {"cookie": "", "token": "", "ua": "", "referer": "", "page_id": "", "error": ""}
    
    if not raw: return result
    
    # Cookie
    m = re.search(r"-b\s+['\"]([^'\"]+)['\"]", raw) or re.search(r"-H\s+['\"]Cookie:\s*([^'\"]+)['\"]", raw)
    if m: result["cookie"] = m.group(1)
    
    # Referer
    m = re.search(r"-H\s+['\"]Referer:\s*([^'\"]+)['\"]", raw)
    if m:
        result["referer"] = m.group(1)
        pid_m = re.search(r"pageId=([a-f0-9]{32})", m.group(1))
        if pid_m: result["page_id"] = pid_m.group(1)
    
    # UA
    m = re.search(r"-H\s+['\"]User-Agent:\s*([^'\"]+)['\"]", raw)
    if m: result["ua"] = m.group(1)
    
    # Token（通常在 body）
    m = re.search(r"__RequestVerificationToken=([^&'\"]+)", raw)
    if m: result["token"] = m.group(1)
    
    return result

# ============ DES3 解密 ============
def des3_decrypt(b64_result, secret_key, iv):
    key = secret_key.encode()
    ct = base64.b64decode(b64_result)
    cipher = DES3.new(key, DES3.MODE_CBC, iv)
    plain = cipher.decrypt(ct)
    idx = plain.find(b'{')
    if idx < 0:
        for off in range(8):
            idx = plain.find(b'{', off)
            if idx >= 0: break
    if idx < 0: raise ValueError("解密无 JSON")
    plain = plain[idx:]
    pad = plain[-1]
    if 1 <= pad <= 8: plain = plain[:-pad]
    end = plain.rfind(b'}')
    return json.loads(plain[:end+1].decode())

# ============ 核心搜索 ============
def build_session(cookie_str, ua=None):
    cookies_custom = {}
    for part in cookie_str.split(";"):
        if "=" in part.strip():
            k, v = part.strip().split("=", 1)
            cookies_custom[k] = v
    headers = {
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
        "User-Agent": ua or "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36",
        "Origin": "https://wenshu.court.gov.cn",
        "X-Requested-With": "XMLHttpRequest",
    }
    s = requests.Session()
    s.headers.update(headers)
    s.cookies.update(cookies_custom)
    return s

def do_search(cookie_str, page_id, sortFields, conditions, token, page_num=1, page_size=15, ua=None):
    """单页搜索，返回 (list[dict] | None, total, err_msg)"""
    t0 = time.time()
    s = build_session(cookie_str, ua)
    s.headers["Referer"] = f"https://wenshu.court.gov.cn/website/wenshu/181217BMTKHNT2W0/index.html?pageId={page_id}&pageNum={page_num}"
    
    cipher = " ".join([bin(ord(c))[2:] for c in "search"[:5] + str(page_num)])[:200]
    qc_enc = requests.utils.quote(json.dumps(conditions), safe="")
    
    body = (
        f"pageId={page_id}&sortFields={sortFields}"
        f"&ciphertext={cipher}&pageNum={page_num}&pageSize={page_size}"
        f"&queryCondition={qc_enc}"
        "&cfg=com.lawyee.judge.dc.parse.dto.SearchDataDsoDTO%40queryDoc"
        f"&__RequestVerificationToken={token}"
        "&wh=621&ww=1624&cs=0"
    )
    try:
        r = s.post("https://wenshu.court.gov.cn/website/parse/rest.q4w", data=body, timeout=15)
    except Exception as e:
        log(f"❌ 搜索请求网络异常: {e}", "error")
        return None, 0, f"请求裁判文书网失败: {e}"

    if r.status_code != 200:
        log(f"❌ 搜索 HTTP {r.status_code}: {r.text[:160]}", "error")
        return None, 0, f"官网返回 HTTP {r.status_code}，请检查 Cookie 或网络"

    try:
        j = r.json()
    except Exception:
        preview = (r.text or "").strip().replace("\n", " ")[:160]
        log(f"❌ 官网返回非 JSON (可能 Cookie 失效或触发风控): {preview}", "error")
        return None, 0, "官网返回非 JSON 数据，请更换最新 cURL/Cookie 后重试"

    if j.get("code") != 1:
        msg = j.get("description") or f"code={j.get('code')}"
        log(f"❌ 搜索失败 code={j.get('code')} msg={msg}", "error")
        return None, 0, f"搜索失败（{msg}），请检查 Cookie 是否过期"

    try:
        iv = datetime.now().strftime("%Y%m%d").encode()
        data = des3_decrypt(j["result"], j["secretKey"], iv)
        qr = data.get("queryResult") or {}
        items = qr.get("resultList") or []
        total = qr.get("resultCount", 0)
    except Exception as e:
        log(f"❌ 搜索结果解密失败: {e}", "error")
        return None, 0, f"结果解密失败: {e}"

    out = []
    for row in items:
        out.append({
            "doc_id": row["rowkey"],
            "title": row.get("1", "").replace('<span style="color:red">', '').replace('</span>', ''),
            "court": row.get("2", ""),
            "case_no": row.get("7", ""),
            "date": row.get("31", ""),
        })
    ms = int((time.time() - t0) * 1000)
    if page_num > 1 and len(out) == 0:
        log(f"⚠️ 第 {page_num} 页返回 0 条（已超出裁判文书网翻页深度上限）({ms}ms)", "warn")
    else:
        log(f"✅ 搜索完成: 第 {page_num} 页返回 {len(out)} 条 / 总计 {total} 条 ({ms}ms)", "success")
    return out, total, ""

def do_facets(cookie_str, page_id, conditions, token, ua=None):
    """调用官网 leftDataItem 接口获取当前条件下的关键字(s45)等聚合统计。"""
    s = build_session(cookie_str, ua)
    s.headers["Referer"] = f"https://wenshu.court.gov.cn/website/wenshu/181217BMTKHNT2W0/index.html?pageId={page_id}"
    qc_enc = requests.utils.quote(json.dumps(conditions), safe="")
    body = (
        f"pageId={page_id}"
        "&groupFields=s45%3Bs42"
        f"&queryCondition={qc_enc}"
        "&cfg=com.lawyee.judge.dc.parse.dto.SearchDataDsoDTO%40leftDataItem"
        f"&__RequestVerificationToken={token}"
    )
    try:
        r = s.post("https://wenshu.court.gov.cn/website/parse/rest.q4w", data=body, timeout=12)
        if r.status_code != 200:
            return {}
        j = r.json()
        if j.get("code") != 1:
            return {}
        res = j.get("result")
        if not isinstance(res, dict) and j.get("secretKey"):
            iv = datetime.now().strftime("%Y%m%d").encode()
            res = des3_decrypt(res, j["secretKey"], iv)
        if not isinstance(res, dict):
            return {}
        return {
            "s45": [{"value": x.get("value"), "count": x.get("count", 0)} for x in (res.get("s45") or []) if x.get("value")],
            "s42": [{"value": x.get("value"), "count": x.get("count", 0)} for x in (res.get("s42") or []) if x.get("value")],
        }
    except Exception:
        return {}

# ============ 下载 ============
def _check_downloadable(doc_id, cookie_str, ua=None):
    """校验单篇文书是否可下载，返回 (ok, fail_status, reason)。"""
    s = build_session(cookie_str, ua)
    encoded = quote(quote(doc_id, safe=""), safe="")
    try:
        r = s.post("https://wenshu.court.gov.cn/down/isDown",
                   data=f"docId={encoded}", timeout=10)
    except requests.Timeout:
        return False, "failed", "校验下载权限超时(10s)"
    except requests.RequestException as e:
        return False, "failed", f"校验权限网络异常: {str(e)[:120]}"
    except Exception as e:
        return False, "failed", f"校验权限异常: {str(e)[:120]}"

    if r.status_code != 200:
        return False, "failed", f"校验接口 HTTP {r.status_code}"
    try:
        j = r.json()
    except Exception:
        return False, "failed", "校验接口返回非 JSON（Cookie 可能失效或触发风控）"

    code = j.get("code")
    if code == 0:
        return True, "", ""
    msg = str(j.get("msg") or j.get("message") or "").strip()
    reason = f"官网限制: {msg}" if msg else f"官网需实名认证或无下载权限 (code={code})"
    return False, "skipped", reason

def is_downloadable(doc_id, cookie_str, ua=None):
    ok, _, _ = _check_downloadable(doc_id, cookie_str, ua)
    return ok

def do_download_with_reason(doc_id, cookie_str, ua=None):
    """下载单篇文书，返回 (fname, err_reason)。"""
    s = build_session(cookie_str, ua)
    url = f"https://wenshu.court.gov.cn/down/one?docId={quote(doc_id, safe='')}"
    try:
        r = s.get(url, timeout=30)
    except requests.Timeout:
        return None, "下载请求超时(30s)"
    except requests.RequestException as e:
        return None, f"下载网络异常: {str(e)[:120]}"
    except Exception as e:
        return None, f"下载请求异常: {str(e)[:120]}"

    if r.status_code != 200:
        preview = (r.text or "")[:80].replace("\n", " ").replace("\r", " ").strip()
        return None, f"HTTP {r.status_code}" + (f": {preview}" if preview else "")

    if len(r.content) < 5000:
        ct = (r.headers.get("content-type") or "").lower()
        body_txt = ""
        try:
            body_txt = r.content.decode("utf-8", errors="ignore").strip()
        except Exception:
            pass
        if "json" in ct or body_txt.startswith("{"):
            try:
                j = json.loads(body_txt)
                jmsg = str(j.get("msg") or j.get("message") or j.get("code") or "").strip()
                if jmsg:
                    return None, f"官网拒绝下载: {jmsg[:120]}"
            except Exception:
                pass
        low = body_txt[:300].lower()
        if "<html" in low or "<!doctype" in low or "登录" in body_txt[:300]:
            return None, "返回网页而非文书（Cookie 可能已失效或触发风控验证）"
        return None, f"返回文件异常过小({len(r.content)}B)"

    cd = r.headers.get('content-disposition', '')
    fname = "case.doc"
    if 'filename=' in cd:
        fname = unquote(cd.split('filename=')[-1].strip('"').strip("'"))
    fname = fname.replace('/', '_').replace('\\', '_').replace('"', '_')[:120]
    save_path = DOWNLOAD_DIR / fname
    if save_path.exists():
        stem, ext = os.path.splitext(fname)
        save_path = DOWNLOAD_DIR / f"{stem}_{int(time.time())}{ext}"
        fname = save_path.name
    try:
        with open(save_path, "wb") as f:
            f.write(r.content)
    except OSError as e:
        return None, f"写入本地文件失败: {str(e)[:120]}"
    return fname, ""

def do_download(doc_id, cookie_str, ua=None):
    fname, _ = do_download_with_reason(doc_id, cookie_str, ua)
    return fname

# ============ Worker ============
def _download_single_doc(doc_id, cookie_str, ua):
    """下载单篇文书，返回 ('already'|'done'|'skipped'|'failed', title, fname, sz_bytes, err_reason)。"""
    with db() as c:
        existing = c.execute("SELECT status, title FROM docs WHERE doc_id=?", (doc_id,)).fetchone()
    title = (existing["title"] or "") if existing else ""
    if existing and existing["status"] == "done":
        return "already", title, "", 0, ""

    now_iso = datetime.now().isoformat(timespec="seconds")
    with db() as c:
        c.execute("UPDATE docs SET status='downloading', ts=?, err='' WHERE doc_id=?", (now_iso, doc_id))

    try:
        ok_dl, fail_st, check_err = _check_downloadable(doc_id, cookie_str, ua)
        if not ok_dl:
            with db() as c:
                c.execute("UPDATE docs SET status=?, err=?, ts=? WHERE doc_id=?",
                          (fail_st, check_err[:240], datetime.now().isoformat(timespec="seconds"), doc_id))
            return fail_st, title, "", 0, check_err

        fname, dl_err = do_download_with_reason(doc_id, cookie_str, ua)
        if fname:
            sz = (DOWNLOAD_DIR / fname).stat().st_size
            with db() as c:
                c.execute("UPDATE docs SET status='done', file=?, size_k=?, ts=?, err='' WHERE doc_id=?",
                          (fname, sz // 1024, datetime.now().isoformat(timespec="seconds"), doc_id))
            return "done", title, fname, sz, ""

        reason = dl_err or "下载失败（未知原因）"
        with db() as c:
            c.execute("UPDATE docs SET status='failed', err=?, ts=? WHERE doc_id=?",
                      (reason[:240], datetime.now().isoformat(timespec="seconds"), doc_id))
        return "failed", title, "", 0, reason
    except Exception as e:
        reason = f"未预期异常: {str(e)[:180]}"
        with db() as c:
            c.execute("UPDATE docs SET status='failed', err=?, ts=? WHERE doc_id=?",
                      (reason[:240], datetime.now().isoformat(timespec="seconds"), doc_id))
        return "failed", title, "", 0, reason

def _update_worker_metrics(start_ts, done_n, processed_n, target, last_speed_check):
    now = time.time()
    if now - last_speed_check < 2:
        return last_speed_check
    elapsed = now - start_ts
    rate = done_n / max(elapsed / 60, 0.5)
    remaining = max(0, target - processed_n)
    eta = int(remaining / max(rate / 60, 0.01)) if rate > 0 else 0
    with lock:
        status["speed"] = round(rate, 1)
        status["eta_sec"] = eta
        status["elapsed_sec"] = int(elapsed)
        speed_series.append({"t": datetime.now().strftime("%H:%M:%S"), "v": round(rate, 1)})
    return now

def _init_worker_status(task_id, target, keyword):
    with lock:
        status.update({
            "running": True, "paused": False, "task_id": task_id,
            "target": target, "done": 0, "already": 0, "skipped": 0, "failed": 0,
            "page": 0, "keyword": keyword or "(选中)",
            "count": target, "eta_sec": 0, "speed": 0,
            "elapsed_sec": 0, "title_match": "",
        })
        speed_series.clear()
        speed_series.append({"t": datetime.now().strftime("%H:%M:%S"), "v": 0})

def _task_view(t):
    if not t:
        return None
    return {
        "id": t["id"],
        "keyword": t["keyword"],
        "mode": t["mode"],
        "status": t["status"],
        "target": t["target"],
        "done": t["done"],
        "already": t["already"],
        "skipped": t["skipped"],
        "failed": t["failed"],
        "page": t["page"],
        "created_at": t["created_at"],
        "finished_at": t.get("finished_at", ""),
    }

def _record_doc_outcome(task, res, title, fname, sz, doc_id, target, prefix="", err_reason=""):
    label = (title[:28] + "...") if len(title) > 28 else (title or f"docId={doc_id[:20]}...")
    if res == "already":
        with lock:
            task["already"] += 1
            status["already"] = task["already"]
    elif res == "skipped":
        with lock:
            task["skipped"] += 1
            status["skipped"] = task["skipped"]
            n = task["skipped"]
        if n <= 5:
            log(f"  跳过({err_reason or '需认证'}) {label}", "warn")
    elif res == "done":
        with lock:
            task["done"] += 1
            status["done"] = task["done"]
            status["title_match"] = title[:60]
            done_n = task["done"]
        log(f"  ✅ [{prefix}{done_n}/{target}] {fname[:55]} ({sz//1024}K)", "success")
    else:
        with lock:
            task["failed"] += 1
            status["failed"] = task["failed"]
        log(f"  ❌ 下载失败 {label} — {err_reason or '未知原因'}", "error")

def _exec_selected_task(task):
    cfg = task["_cfg"]
    doc_ids = task["_doc_ids"]
    cookie_str = cfg.get("cookie", "")
    ua = cfg.get("ua")
    target = len(doc_ids)
    start_ts = time.time()
    _init_worker_status(task["id"], target, task["keyword"])
    log(f"🚀 [{task['id']}] 开始批量下载! 选中 {target} 条 ({task['keyword']})")

    last_speed_check = start_ts
    for doc_id in doc_ids:
        processed = task["done"] + task["already"] + task["skipped"] + task["failed"]
        if stop_event.is_set() or processed >= target:
            break
        while status.get("paused") and not stop_event.is_set():
            time.sleep(0.5)
        if stop_event.is_set():
            break

        res, title, fname, sz, err_reason = _download_single_doc(doc_id, cookie_str, ua)
        _record_doc_outcome(task, res, title, fname, sz, doc_id, target, err_reason=err_reason)
        if res == "already" or res == "skipped":
            continue

        last_speed_check = _update_worker_metrics(
            start_ts, task["done"],
            task["done"] + task["already"] + task["skipped"] + task["failed"],
            target, last_speed_check
        )
        time.sleep(random.uniform(1.5, 3.5))

    return start_ts

def _exec_query_task(task):
    cfg = task["_cfg"]
    conditions = task["_conditions"]
    page_id = task["_page_id"]
    sortFields = task["_sortFields"]
    token = task["_token"]
    keyword = task["keyword"]
    target_cap = task["_target_cap"]
    cookie_str = cfg.get("cookie", "")
    ua = cfg.get("ua")
    max_pages = (target_cap + 14) // 15
    start_ts = time.time()
    _init_worker_status(task["id"], target_cap, keyword or "(全量检索)")
    log(f"🚀 [{task['id']}] 开始按条件全量下载（上限 {target_cap} 条，每页 15 条）")

    last_speed_check = start_ts
    real_target = target_cap

    for page in range(1, max_pages + 1):
        processed = task["done"] + task["already"] + task["skipped"] + task["failed"]
        if stop_event.is_set() or processed >= real_target:
            break
        while status.get("paused") and not stop_event.is_set():
            time.sleep(0.5)
        if stop_event.is_set():
            break

        with lock:
            task["page"] = page
            status["page"] = page

        items, total, err_msg = do_search(cookie_str, page_id, sortFields, conditions, token, page, 15, ua)
        if items is None:
            log(f"❌ [{task['id']}] 第 {page} 页检索失败，停止当前任务: {err_msg}", "error")
            break
        if not items:
            log(f"ℹ️ [{task['id']}] 第 {page} 页无更多数据，结束翻页", "info")
            break

        if page == 1 and total > 0:
            real_target = min(total, target_cap, 600)
            with lock:
                task["target"] = real_target
                status["target"] = real_target
                status["count"] = real_target

        with db() as c:
            for d in items:
                c.execute(
                    "INSERT OR IGNORE INTO docs(doc_id,title,court,case_no,date,keyword,status) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (d.get("doc_id"), d.get("title"), d.get("court"), d.get("case_no"),
                     d.get("date"), keyword, "pending")
                )

        for d in items:
            processed = task["done"] + task["already"] + task["skipped"] + task["failed"]
            if stop_event.is_set() or processed >= real_target:
                break
            while status.get("paused") and not stop_event.is_set():
                time.sleep(0.5)
            if stop_event.is_set():
                break

            doc_id = d.get("doc_id")
            res, title, fname, sz, err_reason = _download_single_doc(doc_id, cookie_str, ua)
            _record_doc_outcome(task, res, title, fname, sz, doc_id, real_target, prefix=f"P{page} ", err_reason=err_reason)
            if res == "already" or res == "skipped":
                continue

            last_speed_check = _update_worker_metrics(
                start_ts, task["done"],
                task["done"] + task["already"] + task["skipped"] + task["failed"],
                real_target, last_speed_check
            )
            time.sleep(random.uniform(1.5, 3.5))

        time.sleep(0.6)

    return start_ts

def _dispatcher_loop():
    """后台任务队列调度器：按 FIFO 顺序依次执行排队中的下载任务，绝不丢弃未完成任务。"""
    global current_task
    while True:
        with queue_cond:
            while not task_queue:
                queue_cond.wait(timeout=5.0)
            task = task_queue.popleft()
            task["status"] = "running"
            current_task = task
            stop_event.clear()

        start_ts = time.time()
        try:
            if task["mode"] == "all":
                start_ts = _exec_query_task(task)
            else:
                start_ts = _exec_selected_task(task)
        except Exception as e:
            task["status"] = "error"
            log(f"❌ [{task['id']}] 任务异常: {e}", "error")
        finally:
            stopped = stop_event.is_set()
            if task["status"] not in ("error",):
                task["status"] = "stopped" if stopped else "done"
            task["finished_at"] = datetime.now().strftime("%H:%M:%S")
            with lock:
                task_history.append(task)
                current_task = None
                has_next = len(task_queue) > 0
                status["paused"] = False
                status["eta_sec"] = 0
                status["speed"] = 0
                status["elapsed_sec"] = int(time.time() - start_ts)
                if not has_next:
                    status["running"] = False
            stop_event.clear()
            tag = "已停止" if stopped else "完成"
            log(f"🎉 [{task['id']}] {tag}! 新下载 {task['done']}, 已跳过(之前下过) {task['already']}, 需认证 {task['skipped']}, 失败 {task['failed']}")

def _ensure_dispatcher():
    global worker_thread
    if worker_thread is None or not worker_thread.is_alive():
        worker_thread = threading.Thread(target=_dispatcher_loop, daemon=True)
        worker_thread.start()

def _enqueue_task(task):
    _ensure_dispatcher()
    with queue_cond:
        busy = (current_task is not None) or (len(task_queue) > 0)
        task_queue.append(task)
        pos = len(task_queue)
        if not busy:
            status["running"] = True
        queue_cond.notify()
    return busy, pos

# ============ 工具 ============
def format_sec(s):
    if s <= 0: return "-"
    h = s // 3600
    m = (s % 3600) // 60
    sec = s % 60
    if h > 0: return f"{h}h {m}m"
    if m > 0: return f"{m}m {sec}s"
    return f"{sec}s"

def mask_cookie(c):
    if not c: return c
    return c[:40] + "..." + c[-20:] if len(c) > 70 else c

def sanitize(s):
    out = dict(s)
    return out

# ============ Flask ============
@app.after_request
def no_cache(resp):
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    resp.headers["Expires"] = "0"
    return resp

@app.route("/")
def index():
    if INDEX_HTML.exists():
        return INDEX_HTML.read_text(encoding="utf-8")
    abort(404)

# ---- API ----
DIC_CACHE = None
def get_dic():
    global DIC_CACHE
    if DIC_CACHE is None:
        p = CASES_DIC_JSON
        if p.exists():
            DIC_CACHE = json.loads(p.read_text(encoding="utf-8"))
    return DIC_CACHE or {}

@app.route("/api/dic")
def api_dic():
    """返回官网同款字典：案由树、法院层级、案件类型、文书类型、审判程序等"""
    d = get_dic()
    if not d:
        return jsonify({"ok": False, "msg": "字典未加载"})
    # 案由：构建成前端友好的树形（带层级 depth）
    ays = d.get("ay", [])
    by_id = {a["id"]: a for a in ays}
    # 算每个节点的 depth（根=1）
    for a in ays:
        depth = 1
        parent = a.get("parent")
        while parent and parent != "#" and parent in by_id:
            depth += 1
            parent = by_id[parent].get("parent")
        a["depth"] = depth
    # 构建父子 children 索引
    children = {}
    for a in ays:
        children.setdefault(a.get("parent"), []).append(a)
    # 审判程序：dic["spcx"] 同时包含按案件类型分组的树列表("01".."11","99")与扁平映射("0101": name)
    raw_spcx = d.get("spcx", {})
    spcx_trees = {}
    spcx_flat = {}
    for k, v in raw_spcx.items():
        if isinstance(v, list):
            nodes = []
            by_sp_id = {n["id"]: n for n in v}
            for n in v:
                node = dict(n)
                depth = 1
                parent = node.get("parent")
                while parent and parent != "#" and parent in by_sp_id:
                    depth += 1
                    parent = by_sp_id[parent].get("parent")
                node["depth"] = depth
                nodes.append(node)
            spcx_trees[k] = nodes
        elif isinstance(v, str):
            spcx_flat[k] = v

    return jsonify({
        "ok": True,
        "ay": ays,                 # 扁平列表，每项带 depth
        "ay_children": children,   # parent_id → 子列表
        "fycj": d.get("fycj", []),  # 法院层级
        "ajlx": d.get("ajlx", []),  # 案件类型
        "wslx": d.get("wslx", []),  # 文书类型
        "spcx_trees": spcx_trees,  # 按 ajlx code 分组的审判程序树
        "spcx": spcx_flat,         # 扁平审判程序 {code: name}
        "gklx": d.get("gklx", []),  # 公开类型
        "aldj": d.get("aldj", []),  # 案例等级
    })

@app.route("/api/curl_parse", methods=["POST"])
def api_curl_parse():
    raw = (request.get_json() or {}).get("curl", "")
    parsed = parse_curl(raw)
    if parsed.get("cookie"):
        _save_auth_config(parsed["cookie"], parsed.get("token"), parsed.get("ua"))
        log("🔑 解析 cURL 成功并已保存 Cookie/Token", "success")
    else:
        log("⚠️ cURL 解析未找到 Cookie", "warn")
    return jsonify(parsed)

@app.route("/api/search", methods=["POST"])
def api_search():
    """搜索预览：返回结果列表 + 总数（不上传 docId 到 SQLite，只在前端选）"""
    cfg = request.get_json() or {}
    cookie_str, token, ua = _resolve_auth(cfg)
    page = max(1, int(cfg.get("page", 1)))
    raw_size = int(cfg.get("page_size", 15))
    page_size = raw_size if raw_size in (5, 10, 15) else 15
    form = cfg.get("form", {})
    
    conditions, page_id, sortFields = parse_search_form(form)
    log(f"🔎 触发 /api/search: page={page}, size={page_size}, 条件={len(conditions)} 项 {json.dumps(conditions, ensure_ascii=False)}")

    if not cookie_str:
        log("⚠️ /api/search 被拒绝: Cookie 为空", "warn")
        return jsonify({"ok": False, "msg": "Cookie 不能为空，请点「更换认证」粘贴 cURL"})
    
    if not conditions:
        log("⚠️ /api/search 被拒绝: 搜索条件为空", "warn")
        return jsonify({"ok": False, "msg": "请至少输入一个搜索条件（关键词/法院/日期等）"})
    
    # 若前端传入了新的完整 Cookie，顺手保存以便刷新后复用
    if cfg.get("cookie") and "..." not in cfg.get("cookie"):
        _save_auth_config(cookie_str, token, ua)

    items, total, err_msg = do_search(cookie_str, page_id, sortFields, conditions, token, page, page_size, ua)
    if items is None:
        return jsonify({"ok": False, "msg": err_msg or "搜索失败，请检查 Cookie 是否过期"})
    
    # 查 SQLite 标记已下载
    for it in items:
        with db() as c:
            row = c.execute("SELECT status FROM docs WHERE doc_id=?", (it["doc_id"],)).fetchone()
            it["downloaded"] = row and row["status"] == "done"
    
    return jsonify({
        "ok": True,
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": (total + page_size - 1) // page_size,
        "conditions": conditions,
        "page_id": page_id,
    })

@app.route("/api/facets", methods=["POST"])
def api_facets():
    """获取当前搜索条件下的官方聚合关键字(s45)列表"""
    cfg = request.get_json() or {}
    cookie_str, token, ua = _resolve_auth(cfg)
    form = cfg.get("form", {})
    conditions, page_id, _ = parse_search_form(form)
    if not cookie_str:
        return jsonify({"ok": False, "s45": [], "s42": []})
    facets = do_facets(cookie_str, page_id, conditions, token, ua)
    return jsonify({"ok": True, "s45": facets.get("s45", []), "s42": facets.get("s42", [])})

@app.route("/api/suggest", methods=["POST"])
def api_suggest():
    """官网同款智能提示候选词（smartTipSearch）：返回关键字(s2->s45)、案由(s1)、法院(s3)、法律依据(s8)"""
    cfg = request.get_json() or {}
    cookie_str, token, ua = _resolve_auth(cfg)
    kw = (cfg.get("keyword") or "").strip()
    if not cookie_str or not kw:
        return jsonify({"ok": True, "keywords": [], "causes": [], "courts": [], "laws": []})
    s = build_session(cookie_str, ua)
    page_id = "ff65ff289318d50f7558238a86790979"
    s.headers["Referer"] = f"https://wenshu.court.gov.cn/website/wenshu/181217BMTKHNT2W0/index.html?pageId={page_id}"
    body = (
        f"pageId={page_id}"
        f"&keyword={quote(kw, safe='')}"
        "&cfg=com.lawyee.judge.dc.parse.dto.SearchDataDsoDTO%40smartTipSearch"
        f"&__RequestVerificationToken={token}"
    )
    try:
        r = s.post("https://wenshu.court.gov.cn/website/parse/rest.q4w", data=body, timeout=8)
        j = r.json()
        res = j.get("result") if j.get("code") == 1 else {}
        if not isinstance(res, dict):
            res = {}
        return jsonify({
            "ok": True,
            "causes": res.get("s1") or [],
            "keywords": res.get("s2") or [],
            "courts": res.get("s3") or [],
            "laws": res.get("s8") or [],
        })
    except Exception:
        return jsonify({"ok": False, "keywords": [], "causes": [], "courts": [], "laws": []})

@app.route("/api/download", methods=["POST"])
def api_download():
    """接收前端选定的 docId 列表（或 mode='all'），自动加入 FIFO 下载队列执行，绝不丢弃运行中任务"""
    global task_seq
    cfg = request.get_json() or {}
    mode = cfg.get("mode", "selected")
    doc_ids = cfg.get("doc_ids", [])
    cookie_str, token, ua = _resolve_auth(cfg)
    keyword = (cfg.get("keyword") or "cases").strip()

    if not cookie_str:
        return jsonify({"ok": False, "msg": "Cookie 不能为空"})

    if mode == "all":
        form = cfg.get("form", {})
        conditions, page_id, sortFields = parse_search_form(form)
        if not conditions:
            return jsonify({"ok": False, "msg": "请至少设置一个搜索条件"})
        target_cap = max(1, min(int(cfg.get("max_items", 600) or 600), 600))
        _save_auth_config(cookie_str, token, ua)
        worker_cfg = {**cfg, "cookie": cookie_str, "token": token, "ua": ua}
        with lock:
            task_seq += 1
            tid = f"T{task_seq}"
        task = {
            "id": tid, "keyword": keyword, "mode": "all", "status": "queued",
            "target": target_cap, "done": 0, "already": 0, "skipped": 0, "failed": 0, "page": 0,
            "created_at": datetime.now().strftime("%H:%M:%S"), "finished_at": "",
            "_cfg": worker_cfg, "_conditions": conditions, "_page_id": page_id,
            "_sortFields": sortFields, "_token": token, "_target_cap": target_cap,
        }
        queued, pos = _enqueue_task(task)
        if queued:
            log(f"📋 [{tid}] 全量任务已加入队列（第 {pos} 位，上限 {target_cap} 条，{keyword}）")
        else:
            log(f"📥 触发 /api/download [{tid}] (全量模式): 上限={target_cap}, keyword={keyword}")
        return jsonify({
            "ok": True, "task_id": tid, "queued": queued, "queue_pos": pos,
            "mode": "all", "selected": target_cap, "to_download": target_cap, "skipped": 0,
        })

    if not doc_ids:
        return jsonify({"ok": False, "msg": "请先在搜索结果中勾选要下载的文书"})
    
    # 存入 SQLite（状态 pending）
    with db() as c:
        for d in doc_ids:
            c.execute(
                "INSERT OR IGNORE INTO docs(doc_id,title,court,case_no,date,keyword,status) "
                "VALUES(?,?,?,?,?,?,?)",
                (d.get("doc_id"), d.get("title"), d.get("court"), d.get("case_no"),
                 d.get("date"), keyword, "pending")
            )
    
    # 只取 status != done 的去下载
    to_download = []
    with db() as c:
        for d in doc_ids:
            row = c.execute("SELECT status FROM docs WHERE doc_id=?", (d.get("doc_id"),)).fetchone()
            if row and row["status"] != "done":
                to_download.append(d.get("doc_id"))
    
    if not to_download:
        return jsonify({
            "ok": True, "task_id": "", "queued": False, "queue_pos": 0,
            "mode": "selected", "selected": len(doc_ids), "to_download": 0, "skipped": len(doc_ids),
        })

    _save_auth_config(cookie_str, token, ua)
    worker_cfg = {**cfg, "cookie": cookie_str, "token": token, "ua": ua}
    with lock:
        task_seq += 1
        tid = f"T{task_seq}"
    task = {
        "id": tid, "keyword": keyword, "mode": "selected", "status": "queued",
        "target": len(to_download), "done": 0, "already": 0, "skipped": 0, "failed": 0, "page": 0,
        "created_at": datetime.now().strftime("%H:%M:%S"), "finished_at": "",
        "_cfg": worker_cfg, "_doc_ids": to_download,
    }
    queued, pos = _enqueue_task(task)
    if queued:
        log(f"📋 [{tid}] 选中任务已加入队列（第 {pos} 位，共 {len(to_download)} 份，{keyword}）")
    else:
        log(f"📥 触发 /api/download [{tid}]: 选中 {len(doc_ids)} 条, 待下 {len(to_download)} 条, keyword={keyword}")
    
    return jsonify({
        "ok": True,
        "task_id": tid,
        "queued": queued,
        "queue_pos": pos,
        "mode": "selected",
        "selected": len(doc_ids),
        "to_download": len(to_download),
        "skipped": len(doc_ids) - len(to_download),
    })

@app.route("/api/status")
def api_status():
    with lock:
        s = dict(status)
        q_list = ([_task_view(current_task)] if current_task else []) + [_task_view(t) for t in task_queue]
        h_list = [_task_view(t) for t in reversed(list(task_history))]
    eta = s.get("eta_sec", 0)
    elapsed = s.get("elapsed_sec", 0)
    s["eta_str"] = format_sec(eta) if eta > 0 else "-"
    s["elapsed_str"] = format_sec(elapsed) if elapsed > 0 else "-"
    s["queue"] = q_list
    s["history"] = h_list
    return jsonify(s)

@app.route("/api/speed")
def api_speed():
    with lock:
        return jsonify(list(speed_series))

@app.route("/api/db_overview")
def api_db_overview():
    """SQLite 统计"""
    with db() as c:
        total = c.execute("SELECT COUNT(*) as c FROM docs").fetchone()["c"]
        done = c.execute("SELECT COUNT(*) as c FROM docs WHERE status='done'").fetchone()["c"]
        skip = c.execute("SELECT COUNT(*) as c FROM docs WHERE status='skipped'").fetchone()["c"]
        fail = c.execute("SELECT COUNT(*) as c FROM docs WHERE status='failed'").fetchone()["c"]
        pending = c.execute("SELECT COUNT(*) as c FROM docs WHERE status='pending'").fetchone()["c"]
        total_k = c.execute("SELECT COALESCE(SUM(size_k),0) as s FROM docs WHERE status='done'").fetchone()["s"]
        kw_rows = c.execute("SELECT keyword, COUNT(*) as c FROM docs GROUP BY keyword ORDER BY c DESC").fetchall()
    return jsonify({
        "total": total, "done": done, "skipped": skip, "failed": fail, "pending": pending,
        "total_size_mb": round(total_k / 1024, 2),
        "keywords": [dict(r) for r in kw_rows],
    })

@app.route("/api/db_docs")
def api_db_docs():
    """从 SQLite 查已下载文书"""
    q = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "").strip()
    keyword = request.args.get("keyword", "").strip()
    page = int(request.args.get("page", 1))
    size = int(request.args.get("size", 50))
    
    sql = "SELECT * FROM docs WHERE 1=1"
    params = []
    if q:
        sql += " AND (title LIKE ? OR court LIKE ? OR case_no LIKE ? OR doc_id LIKE ? OR err LIKE ?)"
        ql = f"%{q}%"
        params.extend([ql, ql, ql, ql, ql])
    if status_filter:
        sql += " AND status=?"
        params.append(status_filter)
    if keyword:
        sql += " AND keyword=?"
        params.append(keyword)
    
    count_sql = sql.replace("SELECT *", "SELECT COUNT(*) as c")
    with db() as c:
        total = c.execute(count_sql, params).fetchone()["c"]
        sql += " ORDER BY CASE ts WHEN '' THEN '1970' ELSE ts END DESC LIMIT ? OFFSET ?"
        rows = c.execute(sql, params + [size, (page - 1) * size]).fetchall()
    
    items = []
    for r in rows:
        items.append({
            "doc_id": r["doc_id"], "title": r["title"], "court": r["court"],
            "case_no": r["case_no"], "date": r["date"], "keyword": r["keyword"],
            "file": r["file"], "size_k": r["size_k"], "status": r["status"], "ts": r["ts"], "err": r["err"],
            "name": r["file"],  # 兼容前端 files table
            "mtime": r["ts"] or "-",
        })
    return jsonify({
        "total": total, "page": page, "size": size,
        "pages": (total + size - 1) // size,
        "items": items,
    })

@app.route("/api/pause", methods=["POST"])
def api_pause():
    with lock:
        status["paused"] = True
        if current_task:
            current_task["status"] = "paused"
    log("⏸️ 已暂停", "warn")
    return jsonify({"ok": True})

@app.route("/api/resume", methods=["POST"])
def api_resume():
    with lock:
        status["paused"] = False
        if current_task:
            current_task["status"] = "running"
    log("▶️ 继续", "info")
    return jsonify({"ok": True})

@app.route("/api/stop", methods=["POST"])
def api_stop():
    global stop_event
    body = request.get_json(silent=True) or {}
    clear_q = bool(body.get("clear_queue", False))
    stop_event.set()
    if clear_q:
        with lock:
            while task_queue:
                t = task_queue.popleft()
                t["status"] = "stopped"
                t["finished_at"] = datetime.now().strftime("%H:%M:%S")
                task_history.append(t)
        log("🛑 请求停止当前任务并清空排队队列...", "warn")
    else:
        log("🛑 请求停止当前任务（队列中后续任务将继续执行）...", "warn")
    return jsonify({"ok": True})

@app.route("/api/queue/cancel", methods=["POST"])
def api_queue_cancel():
    tid = ((request.get_json(silent=True) or {}).get("task_id") or "").strip()
    if not tid:
        return jsonify({"ok": False, "msg": "缺少 task_id"})
    action = ""
    kw = ""
    with lock:
        if current_task and current_task["id"] == tid:
            stop_event.set()
            action = "stopped_running"
        else:
            for idx, t in enumerate(task_queue):
                if t["id"] == tid:
                    del task_queue[idx]
                    t["status"] = "stopped"
                    t["finished_at"] = datetime.now().strftime("%H:%M:%S")
                    task_history.append(t)
                    action = "cancelled_queued"
                    kw = t["keyword"]
                    break
    if action == "stopped_running":
        log(f"🛑 正在停止当前任务 [{tid}]", "warn")
        return jsonify({"ok": True, "action": action})
    if action == "cancelled_queued":
        log(f"🗑️ 已取消排队任务 [{tid}] ({kw})", "warn")
        return jsonify({"ok": True, "action": action})
    return jsonify({"ok": False, "msg": f"未找到任务 {tid}"})

@app.route("/api/queue/clear", methods=["POST"])
def api_queue_clear():
    scope = ((request.get_json(silent=True) or {}).get("scope") or "history").strip()
    with lock:
        if scope in ("queued", "all"):
            while task_queue:
                t = task_queue.popleft()
                t["status"] = "stopped"
                t["finished_at"] = datetime.now().strftime("%H:%M:%S")
                task_history.append(t)
        if scope in ("history", "all"):
            task_history.clear()
    return jsonify({"ok": True})

@app.route("/api/clear_logs", methods=["POST"])
def api_clear_logs():
    with lock:
        status["logs"] = []
    return jsonify({"ok": True})

@app.route("/api/config")
def api_config():
    cfg = _load_saved_config()
    cookie = (cfg.get("cookie") or "").strip()
    return jsonify({
        "has_cookie": bool(cookie),
        "cookie_masked": mask_cookie(cookie) if cookie else "",
        "token": cfg.get("token", ""),
        "page_id": cfg.get("page_id", ""),
    })

def _resolve_existing_dir(raw_path):
    """找到最接近且已存在的目录，用于系统选择器初始位置。"""
    if raw_path:
        try:
            p = Path(raw_path).expanduser()
            while not p.exists() and p != p.parent:
                p = p.parent
            if p.is_file():
                p = p.parent
            if p.exists() and p.is_dir():
                return str(p)
        except Exception:
            pass
    return str(Path.home())

def _pick_native_path(mode="dir", initial="", prompt="", extensions=None):
    """调用系统原生选择框选目录或文件，返回 (path, cancelled, err)。"""
    init_dir = _resolve_existing_dir(initial)
    if sys.platform == "darwin":
        if mode == "dir":
            lines = [
                "on run argv",
                "set promptText to item 1 of argv",
                "set defaultDir to item 2 of argv",
                "try",
                "activate",
                "set chosen to choose folder with prompt promptText default location (POSIX file defaultDir)",
                "return POSIX path of chosen",
                "on error number -128",
                'return "__CANCELLED__"',
                "end try",
                "end run",
            ]
        else:
            type_clause = ""
            if extensions:
                ext_list = ", ".join(f'"{e.lstrip(".")}"' for e in extensions if e)
                if ext_list:
                    type_clause = f"of type {{{ext_list}}} "
            lines = [
                "on run argv",
                "set promptText to item 1 of argv",
                "set defaultDir to item 2 of argv",
                "try",
                "activate",
                f"set chosen to choose file with prompt promptText {type_clause}default location (POSIX file defaultDir)",
                "return POSIX path of chosen",
                "on error number -128",
                'return "__CANCELLED__"',
                "end try",
                "end run",
            ]
        cmd = ["osascript"]
        for line in lines:
            cmd.extend(["-e", line])
        cmd.extend(["--", prompt or ("选择目录" if mode == "dir" else "选择文件"), init_dir])
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            return None, False, "选择超时"
        except Exception as e:
            return None, False, str(e)
        if proc.returncode != 0:
            err = (proc.stderr or "").strip()
            if "-128" in err or "canceled" in err.lower():
                return None, True, ""
            return None, False, err or "系统选择器调用失败"
        out = (proc.stdout or "").strip()
        if not out or out == "__CANCELLED__":
            return None, True, ""
        return str(Path(out)), False, ""

    # 非 macOS 平台：优先尝试 tkinter；若缺失则 on Windows 使用 PowerShell 原生对话框兜底
    tk_script = (
        "import sys, tkinter as tk; from tkinter import filedialog; "
        "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
        + ("p = filedialog.askdirectory(initialdir=sys.argv[1], title=sys.argv[2]); "
           if mode == "dir" else
           "p = filedialog.askopenfilename(initialdir=sys.argv[1], title=sys.argv[2]); ")
        + "print(p or '')"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-c", tk_script, init_dir, prompt or "选择路径"],
            capture_output=True, text=True, timeout=120,
        )
        if proc.returncode == 0:
            out = (proc.stdout or "").strip()
            if not out:
                return None, True, ""
            return str(Path(out)), False, ""
    except Exception:
        pass

    if sys.platform == "win32":
        ps_prompt = (prompt or ("选择目录" if mode == "dir" else "选择文件")).replace("'", "''")
        ps_init = init_dir.replace("'", "''")
        if mode == "dir":
            ps_code = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
                f"$d.Description = '{ps_prompt}'; $d.SelectedPath = '{ps_init}'; "
                "if ($d.ShowDialog() -eq 'OK') { Write-Output $d.SelectedPath }"
            )
        else:
            filt = "All Files (*.*)|*.*"
            if extensions:
                pats = ";".join(f"*.{e.lstrip('.')}" for e in extensions if e)
                if pats:
                    filt = f"Files ({pats})|{pats}|All Files (*.*)|*.*"
            ps_code = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$d = New-Object System.Windows.Forms.OpenFileDialog; "
                f"$d.Title = '{ps_prompt}'; $d.InitialDirectory = '{ps_init}'; $d.Filter = '{filt}'; "
                "if ($d.ShowDialog() -eq 'OK') { Write-Output $d.FileName }"
            )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps_code],
                capture_output=True, text=True, timeout=120,
            )
            out = (proc.stdout or "").strip()
            if not out:
                return None, True, ""
            return str(Path(out)), False, ""
        except Exception as e:
            return None, False, str(e)

    return None, False, "当前环境缺少图形界面选择器，请直接粘贴路径"

@app.route("/api/pick_dir", methods=["POST"])
def api_pick_dir():
    body = request.get_json() or {}
    path, cancelled, err = _pick_native_path(
        mode="dir",
        initial=body.get("initial", ""),
        prompt=body.get("prompt", "选择目录"),
    )
    if cancelled:
        return jsonify({"ok": False, "cancelled": True, "msg": "已取消选择"})
    if err:
        return jsonify({"ok": False, "msg": err})
    return jsonify({"ok": True, "path": _to_portable_path(path)})

@app.route("/api/pick_file", methods=["POST"])
def api_pick_file():
    body = request.get_json() or {}
    path, cancelled, err = _pick_native_path(
        mode="file",
        initial=body.get("initial", ""),
        prompt=body.get("prompt", "选择文件"),
        extensions=body.get("extensions"),
    )
    if cancelled:
        return jsonify({"ok": False, "cancelled": True, "msg": "已取消选择"})
    if err:
        return jsonify({"ok": False, "msg": err})
    return jsonify({"ok": True, "path": _to_portable_path(path)})

@app.route("/api/settings")
def api_settings_get():
    s = get_settings()
    dl_abs = Path(s["download_dir"]).expanduser()
    laws_abs = Path(s["laws_download_dir"]).expanduser()
    db_abs = Path(s["db_path"]).expanduser()
    cfg_abs = Path(s["config_path"]).expanduser()
    s["download_dir_exists"] = dl_abs.exists()
    s["laws_download_dir_exists"] = laws_abs.exists()
    s["db_dir_exists"] = db_abs.parent.exists()
    s["db_exists"] = db_abs.exists()
    s["config_exists"] = cfg_abs.exists()
    s["settings_file"] = _to_portable_path(SETTINGS_FILE)
    s["current_download_dir"] = _to_portable_path(DOWNLOAD_DIR)
    s["current_laws_download_dir"] = _to_portable_path(LAWS_DOWNLOAD_DIR)
    s["current_cninfo_download_dir"] = _to_portable_path(CNINFO_DOWNLOAD_DIR)
    s["current_standards_download_dir"] = _to_portable_path(STANDARDS_DOWNLOAD_DIR)
    s["current_regulators_download_dir"] = _to_portable_path(REGULATORS_DOWNLOAD_DIR)
    s["current_patents_download_dir"] = _to_portable_path(PATENTS_DOWNLOAD_DIR)
    s["current_db_path"] = _to_portable_path(DB_PATH)
    s["current_config_path"] = _to_portable_path(CONFIG_PATH)
    return jsonify(s)

@app.route("/api/settings", methods=["POST"])
def api_settings_put():
    """更新设置并立即生效。"""
    global DOWNLOAD_DIR, LAWS_DOWNLOAD_DIR, CNINFO_DOWNLOAD_DIR, STANDARDS_DOWNLOAD_DIR, REGULATORS_DOWNLOAD_DIR, PATENTS_DOWNLOAD_DIR, DB_PATH, CONFIG_PATH
    if status.get("running") or law_mgr.get_status().get("running"):
        return jsonify({"ok": False, "msg": "下载任务正在运行，请先停止任务再修改路径"})

    body = request.get_json() or {}
    defaults = _default_settings()
    old = get_settings()

    # 合并新值（空字符串回退到默认家目录路径）
    merged = {**old}
    for k in [
        "download_dir",
        "laws_download_dir",
        "cninfo_download_dir",
        "standards_download_dir",
        "regulators_download_dir",
        "patents_download_dir",
        "db_path",
        "config_path",
        "auto_create_dir",
    ]:
        if k in body:
            val = body[k]
            if isinstance(val, str) and not val.strip():
                merged[k] = defaults[k]
            else:
                merged[k] = val

    # 校验与规范化
    try:
        dl = Path(merged["download_dir"]).expanduser()
        laws_dl = Path(merged["laws_download_dir"]).expanduser()
        cninfo_dl = Path(merged["cninfo_download_dir"]).expanduser()
        std_dl = Path(merged["standards_download_dir"]).expanduser()
        reg_dl = Path(merged["regulators_download_dir"]).expanduser()
        pat_dl = Path(merged["patents_download_dir"]).expanduser()
        dbp = Path(merged["db_path"]).expanduser()
        cfgp = Path(merged["config_path"]).expanduser()
    except Exception as e:
        return jsonify({"ok": False, "msg": f"路径无效: {e}"})

    if any(_is_project_path(p) for p in (dl, laws_dl, cninfo_dl, std_dl, reg_dl, pat_dl)):
        return jsonify({"ok": False, "msg": "下载目录不能位于代码仓库目录内，请选择独立文件夹（如 ~/智库快下/诉讼案例）"})

    # 自动创建目录
    try:
        if merged.get("auto_create_dir", True):
            for p in (dl, laws_dl, cninfo_dl, std_dl, reg_dl, pat_dl):
                p.mkdir(parents=True, exist_ok=True)
        dbp.parent.mkdir(parents=True, exist_ok=True)
        cfgp.parent.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        return jsonify({"ok": False, "msg": f"创建目录失败: {e}"})

    merged["download_dir"] = _to_portable_path(dl)
    merged["laws_download_dir"] = _to_portable_path(laws_dl)
    merged["cninfo_download_dir"] = _to_portable_path(cninfo_dl)
    merged["standards_download_dir"] = _to_portable_path(std_dl)
    merged["regulators_download_dir"] = _to_portable_path(reg_dl)
    merged["patents_download_dir"] = _to_portable_path(pat_dl)
    merged["db_path"] = _to_portable_path(dbp)
    merged["config_path"] = _to_portable_path(cfgp)

    # 若切换了 DB / Config 且新目标不存在、旧文件存在，自动迁移一份数据避免丢失
    if dbp != DB_PATH and not dbp.exists() and DB_PATH.exists():
        try:
            shutil.copy2(DB_PATH, dbp)
        except Exception:
            pass
    if cfgp != CONFIG_PATH and not cfgp.exists() and CONFIG_PATH.exists():
        try:
            shutil.copy2(CONFIG_PATH, cfgp)
        except Exception:
            pass

    save_settings(merged)

    DOWNLOAD_DIR = dl
    LAWS_DOWNLOAD_DIR = laws_dl
    CNINFO_DOWNLOAD_DIR = cninfo_dl
    STANDARDS_DOWNLOAD_DIR = std_dl
    REGULATORS_DOWNLOAD_DIR = reg_dl
    PATENTS_DOWNLOAD_DIR = pat_dl
    DB_PATH = dbp
    CONFIG_PATH = cfgp
    db_init()

    return jsonify({
        "ok": True,
        "settings": get_settings(),
        "need_restart": False,
        "msg": "设置已保存并立即生效",
    })

@app.route("/api/test_path", methods=["POST"])
def api_test_path():
    """测试一个目录路径是否可写"""
    body = request.get_json() or {}
    p = body.get("path", "").strip()
    try:
        path = Path(p).expanduser()
        path.mkdir(parents=True, exist_ok=True)
        test_file = path / ".zhiku_dl_write_test"
        test_file.write_text("ok")
        test_file.unlink()
        return jsonify({"ok": True, "writable": True, "abs": str(path.resolve())})
    except Exception as e:
        return jsonify({"ok": False, "writable": False, "msg": str(e)})

@app.route("/api/health")
def api_health():
    return jsonify({"ok": True, "app": "zhiku-dl"})

@app.route("/downloads/<path:filename>")
def download_file(filename):
    fpath = (DOWNLOAD_DIR / filename).resolve()
    root = DOWNLOAD_DIR.resolve()
    if root not in fpath.parents and fpath != root:
        abort(403)
    if not fpath.exists(): abort(404)
    return send_from_directory(DOWNLOAD_DIR, filename, as_attachment=True)


# ============ 国家法律法规数据库 (flk.npc.gov.cn) API ============
@app.route("/api/laws/meta")
def api_laws_meta():
    idx_file = LAWS_DOWNLOAD_DIR / "index.jsonl"
    idx_count = 0
    if idx_file.exists():
        try:
            with idx_file.open(encoding="utf-8") as f:
                idx_count = sum(1 for line in f if line.strip())
        except Exception:
            idx_count = 0
    with db() as c:
        done_cnt = c.execute("SELECT COUNT(*) AS c FROM laws WHERE status='done'").fetchone()["c"]
        fail_cnt = c.execute("SELECT COUNT(*) AS c FROM laws WHERE status='failed'").fetchone()["c"]
        sz = c.execute("SELECT COALESCE(SUM(size_k),0) AS s FROM laws WHERE status='done'").fetchone()["s"]
    return jsonify({
        "categories": flk.LAW_CATEGORIES,
        "sxx_labels": flk.SXX_LABEL,
        "laws_download_dir": str(LAWS_DOWNLOAD_DIR),
        "index_exists": idx_file.exists(),
        "index_count": idx_count,
        "done": done_cnt,
        "failed": fail_cnt,
        "size_mb": round(sz / 1024, 1),
    })


@app.route("/api/laws/search", methods=["POST"])
def api_laws_search():
    body = request.get_json() or {}
    try:
        res = flk.search_laws(
            search_content=body.get("searchContent", ""),
            category=body.get("category", "all"),
            sxx=body.get("sxx") or [],
            order=body.get("order", "-1"),
            page_num=int(body.get("pageNum", 1)),
            page_size=int(body.get("pageSize", 20)),
        )
        bbbs_list = [x["bbbs"] for x in res["items"] if x.get("bbbs")]
        done_set = set()
        if bbbs_list:
            placeholders = ",".join("?" for _ in bbbs_list)
            with db() as c:
                rows = c.execute(
                    f"SELECT bbbs FROM laws WHERE status='done' AND bbbs IN ({placeholders})",
                    bbbs_list,
                ).fetchall()
                done_set = {r["bbbs"] for r in rows}
        for item in res["items"]:
            p = flk.target_path(LAWS_DOWNLOAD_DIR, item)
            item["downloaded"] = (item["bbbs"] in done_set) or (p.exists() and p.stat().st_size > 64)
            item["rel_file"] = flk.rel_file_path(LAWS_DOWNLOAD_DIR, p) if item["downloaded"] else ""
        return jsonify({"ok": True, **res})
    except Exception as e:
        return jsonify({"ok": False, "msg": f"检索国家法律法规数据库失败：{e}"})


@app.route("/api/laws/download", methods=["POST"])
def api_laws_download():
    body = request.get_json() or {}
    mode = body.get("mode", "selected")
    if mode not in ("selected", "query", "full"):
        return jsonify({"ok": False, "msg": f"不支持的下载模式：{mode}"})
    records = body.get("records") or []
    if mode == "selected" and not records:
        return jsonify({"ok": False, "msg": "请先勾选至少一条法律法规"})
    ok, msg = law_mgr.start_task(
        mode=mode,
        records=records,
        search_content=body.get("searchContent", ""),
        category=body.get("category", "all"),
        sxx=body.get("sxx") or [],
        order=body.get("order", "-1"),
        limit=int(body.get("limit") or 0),
        refresh_index=bool(body.get("refresh_index", False)),
        concurrency=int(body.get("concurrency") or flk.DEFAULT_CONCURRENCY),
    )
    return jsonify({"ok": ok, "msg": msg})


@app.route("/api/laws/status")
def api_laws_status():
    s = law_mgr.get_status()
    s["eta_fmt"] = format_sec(s.get("eta_sec", 0))
    s["elapsed_fmt"] = format_sec(s.get("elapsed_sec", 0))
    return jsonify(s)


@app.route("/api/laws/pause", methods=["POST"])
def api_laws_pause():
    law_mgr.pause()
    return jsonify({"ok": True})


@app.route("/api/laws/resume", methods=["POST"])
def api_laws_resume():
    law_mgr.resume()
    return jsonify({"ok": True})


@app.route("/api/laws/stop", methods=["POST"])
def api_laws_stop():
    law_mgr.stop()
    return jsonify({"ok": True})


@app.route("/api/laws/clear_logs", methods=["POST"])
def api_laws_clear_logs():
    law_mgr.clear_logs()
    return jsonify({"ok": True})


@app.route("/api/laws/db_docs")
def api_laws_db_docs():
    st = (request.args.get("status") or "all").strip()
    flxz = (request.args.get("flxz") or "").strip()
    q = (request.args.get("q") or "").strip()
    page = max(1, int(request.args.get("page", 1)))
    size = max(1, min(200, int(request.args.get("size", 20))))

    where, params = [], []
    if st and st != "all":
        where.append("status = ?")
        params.append(st)
    if flxz:
        where.append("flxz = ?")
        params.append(flxz)
    if q:
        where.append("(title LIKE ? OR zdjg_name LIKE ? OR flxz LIKE ? OR err LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like, like, like])
    clause = ("WHERE " + " AND ".join(where)) if where else ""

    with db() as c:
        total = c.execute(f"SELECT COUNT(*) AS c FROM laws {clause}", params).fetchone()["c"]
        rows = c.execute(
            f"SELECT * FROM laws {clause} ORDER BY ts DESC LIMIT ? OFFSET ?",
            params + [size, (page - 1) * size],
        ).fetchall()
        done_cnt = c.execute("SELECT COUNT(*) AS c FROM laws WHERE status='done'").fetchone()["c"]
        fail_cnt = c.execute("SELECT COUNT(*) AS c FROM laws WHERE status='failed'").fetchone()["c"]
        sz = c.execute("SELECT COALESCE(SUM(size_k),0) AS s FROM laws WHERE status='done'").fetchone()["s"]
        cats = [
            r["flxz"]
            for r in c.execute("SELECT DISTINCT flxz FROM laws WHERE flxz IS NOT NULL AND flxz != '' ORDER BY flxz").fetchall()
        ]
    return jsonify({
        "total": total,
        "page": page,
        "size": size,
        "done": done_cnt,
        "failed": fail_cnt,
        "size_mb": round(sz / 1024, 1),
        "categories": cats,
        "items": [dict(r) for r in rows],
    })


@app.route("/laws_downloads/<path:filename>")
def download_law_file(filename):
    fpath = (LAWS_DOWNLOAD_DIR / filename).resolve()
    root = LAWS_DOWNLOAD_DIR.resolve()
    if root not in fpath.parents and fpath != root:
        abort(403)
    if not fpath.exists():
        abort(404)
    return send_from_directory(LAWS_DOWNLOAD_DIR, filename, as_attachment=True)

# ============ Main ============
def _configure_stdio():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _is_port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _is_zhiku_running_on(port: int) -> bool:
    try:
        r = requests.get(f"http://127.0.0.1:{port}/api/health", timeout=1.0)
        return r.status_code == 200 and r.json().get("app") == "zhiku-dl"
    except Exception:
        return False


def _resolve_port(preferred: int = 5050) -> tuple[int, bool]:
    """返回 (可用端口, 是否已有实例在运行)。"""
    if not _is_port_in_use(preferred):
        return preferred, False
    if _is_zhiku_running_on(preferred):
        return preferred, True
    for p in range(preferred + 1, preferred + 30):
        if not _is_port_in_use(p):
            return p, False
    return preferred, False


def _open_browser_when_ready(port: int):
    url = f"http://127.0.0.1:{port}"
    def _wait_and_open():
        for _ in range(40):
            if _is_port_in_use(port):
                try:
                    webbrowser.open(url)
                except Exception:
                    pass
                return
            time.sleep(0.25)
    threading.Thread(target=_wait_and_open, daemon=True).start()


def main(argv=None):
    _configure_stdio()
    parser = argparse.ArgumentParser(description="智库快下 · 多源公开资料批量下载中心")
    parser.add_argument("--port", type=int, default=int(os.environ.get("ZHIKU_PORT", "5050")), help="服务端口 (默认 5050)")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--reload", action="store_true", help="开发模式：修改 .py 文件自动热重启")
    args, _ = parser.parse_known_args(argv)

    use_reload = args.reload or os.environ.get("ZHIKU_RELOAD") == "1"
    no_browser = args.no_browser or os.environ.get("ZHIKU_NO_BROWSER") == "1"
    is_reloader = os.environ.get("WERKZEUG_RUN_MAIN") == "true"

    if not is_reloader:
        port, already_running = _resolve_port(args.port)
        os.environ["_ZHIKU_ACTIVE_PORT"] = str(port)
        if already_running:
            url = f"http://127.0.0.1:{port}"
            print("=" * 60)
            print(f"  ✅ 智库快下已在运行中：{url}")
            print("  🌐 正在为您打开浏览器...")
            print("=" * 60)
            if not no_browser:
                try:
                    webbrowser.open(url)
                except Exception:
                    pass
            return

        def graceful(signum, frame):
            stop_event.set()
            law_mgr.stop()
            from zhiku_dl.core.task_engine import fin_task_mgr
            fin_task_mgr.stop()
            print("\n🛑 正在安全退出...")
            time.sleep(0.3)
            os._exit(0)
        signal.signal(signal.SIGINT, graceful)
        if hasattr(signal, "SIGTERM"):
            signal.signal(signal.SIGTERM, graceful)
    else:
        port = int(os.environ.get("_ZHIKU_ACTIVE_PORT", str(args.port)))

    db_init()
    with db() as c:
        total = c.execute("SELECT COUNT(*) as c FROM docs").fetchone()["c"]
        done = c.execute("SELECT COUNT(*) as c FROM docs WHERE status='done'").fetchone()["c"]
        sz = c.execute("SELECT COALESCE(SUM(size_k),0) as s FROM docs WHERE status='done'").fetchone()["s"]
        laws_done = c.execute("SELECT COUNT(*) as c FROM laws WHERE status='done'").fetchone()["c"]

    if not is_reloader:
        url = f"http://127.0.0.1:{port}"
        print("=" * 60)
        print("  智库快下 · 多源公开资料批量下载中心")
        print("=" * 60)
        print(f"  📂 案例目录:   {_to_portable_path(DOWNLOAD_DIR)}")
        print(f"  📚 法规目录:   {_to_portable_path(LAWS_DOWNLOAD_DIR)}")
        print(f"  🗄️  数据库:     {_to_portable_path(DB_PATH)}")
        print(f"  🔑 认证配置:   {_to_portable_path(CONFIG_PATH)}")
        print(f"  ⚙️  设置文件:   {_to_portable_path(SETTINGS_FILE)}")
        print(f"  📊 已有记录:   案例 {done}/{total} ({round(sz/1024,1)} MB) · 法规 {laws_done} 条")
        print(f"  🌐 访问地址:   {url}")
        if use_reload:
            print("  🔥 热重启:     已开启（改 .py 文件自动 reload）")
        print("  🛑 关闭本窗口或按 Ctrl+C 即可停止服务")
        print("=" * 60)
        if not no_browser:
            _open_browser_when_ready(port)

    # 过滤掉高频监控轮询的 Werkzeug 访问日志，避免刷屏淹没业务日志
    class _QuietPollFilter(logging.Filter):
        def filter(self, record):
            msg = record.getMessage()
            return not any(p in msg for p in ("/api/status ", "/api/speed ", "/api/db_overview ", "/api/laws/status ", "/api/fin/status "))
    logging.getLogger("werkzeug").addFilter(_QuietPollFilter())

    run_kwargs = dict(host="0.0.0.0", port=port, debug=False, use_reloader=use_reload)
    if use_reload:
        run_kwargs["reloader_type"] = "stat"
    app.run(**run_kwargs)

if __name__ == "__main__":
    main()
