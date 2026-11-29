#!/usr/bin/env python3
"""采购复核：同一标包投标方最终控股核查。

- 开标台账、控股历史两张表存 SQLite，均可整表换报（CSV 上传）。
- 控股表换报前校验：同一企业同一日期至多一个控股方（区间含首不含尾，
  跨年记录同样按区间校验）；任一日期形成控股环也整单退回。
  校验失败注明日期和企业，旧表继续生效。
- 核查页在同一读事务内取两张表的当前版本，保证开标信息、控股链与版号
  来自核查期间同时生效的两张表；控股换报后重查旧标包即使用更正后的历史。
- 导出页可选定一份曾生效的控股历史版，按区间生成「企业直接/最终控股方」
  全量 CSV；先用一条读事务按该版号取版号与数据（生成期间换报不影响结果），
  再用短的写事务发布；错误（控股环、同一企业直接控股区间重叠等）则本次
  不发布，已发布的导出保留可下载。
"""
import csv
import io
import os
import sqlite3
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta

from flask import (Flask, Response, abort, flash, g, redirect, render_template,
                   request, send_from_directory, url_for)

sys.setrecursionlimit(10000)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SAMPLE_DIR = os.environ.get("SAMPLE_DIR", os.path.join(BASE_DIR, "samples"))

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")

INF = date(9999, 12, 31)  # 生效止为空（至今）时的上界

SCHEMA = """
CREATE TABLE IF NOT EXISTS versions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  table_name TEXT NOT NULL,          -- ledger / control
  version INTEGER,                   -- 退回的换报不占版号，记 NULL
  uploaded_at TEXT NOT NULL,
  filename TEXT,
  rows INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL,              -- applied / rejected
  message TEXT
);
CREATE TABLE IF NOT EXISTS current_version(
  table_name TEXT PRIMARY KEY,
  version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_rows(
  version INTEGER NOT NULL,
  package_no TEXT NOT NULL,
  open_date TEXT NOT NULL,           -- ISO 日期字符串
  bidder_code TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS control_rows(
  version INTEGER NOT NULL,
  subsidiary TEXT NOT NULL,
  controller TEXT NOT NULL,
  start_date TEXT NOT NULL,          -- 含首
  end_date TEXT                      -- 不含尾；NULL = 至今
);
CREATE INDEX IF NOT EXISTS idx_ledger_version ON ledger_rows(version);
CREATE INDEX IF NOT EXISTS idx_control_version ON control_rows(version);
-- 控股方导出：每份"曾生效的控股历史版"至多发布一份；_published=1 才对外提供
CREATE TABLE IF NOT EXISTS holdings_exports(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_version INTEGER NOT NULL UNIQUE,
  filename TEXT NOT NULL,
  generated_at TEXT NOT NULL,
  rows INTEGER NOT NULL,
  content TEXT NOT NULL,
  _published INTEGER NOT NULL DEFAULT 0
);
"""

TABLES = {
    "ledger": {
        "label": "开标台账",
        "aliases": {
            "package_no": ["标包号", "包号", "标包", "package_no", "package"],
            "open_date": ["开标日", "开标日期", "open_date"],
            "bidder_code": ["投标企业码", "投标企业", "企业码", "bidder_code", "bidder"],
        },
    },
    "control": {
        "label": "控股历史",
        "aliases": {
            "subsidiary": ["子公司", "子企业", "subsidiary"],
            "controller": ["控股方", "母公司", "controller"],
            "start_date": ["生效起", "生效起始日", "生效自", "start_date", "start"],
            "end_date": ["生效止", "生效截止日", "生效至", "end_date", "end"],
        },
    },
}

SAMPLES = {
    "ledger_v1": ("ledger", "ledger_v1.csv"),
    "control_v1": ("control", "control_v1.csv"),
    "control_demo": ("control", "control_holdings_demo.csv"),
}
SAMPLE_FILES = {
    "ledger_v1.csv", "ledger_v2.csv",
    "control_v1.csv", "control_v2.csv", "control_bad.csv",
    "control_holdings_demo.csv",
}


def db_path():
    return os.environ.get("APP_DB", os.path.join(BASE_DIR, "data", "app.db"))


def get_db():
    if "db" not in g:
        conn = sqlite3.connect(db_path(), isolation_level=None, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    path = db_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    # 旧库升级：早期版本的 holdings_exports 若没有 _published 列（可能含
    # 未完成生成的半成品），补列且不发布，避免把半成品当成已发布数据。
    cols = {r[1] for r in conn.execute("PRAGMA table_info(holdings_exports)")}
    if "_published" not in cols:
        conn.execute("ALTER TABLE holdings_exports ADD COLUMN _published"
                     " INTEGER NOT NULL DEFAULT 0")
    conn.close()


# ---------------------------------------------------------------- CSV 解析

def parse_csv(text, aliases):
    """按表头别名定位列，返回 [{field: value, _lineno: n}, ...]。"""
    rows = [r for r in csv.reader(io.StringIO(text)) if any(c.strip() for c in r)]
    if not rows:
        raise ValueError("CSV 为空")
    header = [h.strip() for h in rows[0]]
    colmap = {}
    for field, names in aliases.items():
        idx = [i for i, h in enumerate(header)
               if h.lower() in {n.lower() for n in names}]
        if not idx:
            raise ValueError(f"缺少列：{names[0]}（可用名：{'、'.join(names)}）")
        if len(idx) > 1:
            raise ValueError(f"列重复：{names[0]}")
        colmap[field] = idx[0]
    out = []
    for lineno, r in enumerate(rows[1:], start=2):
        rec = {f: (r[i].strip() if i < len(r) else "") for f, i in colmap.items()}
        rec["_lineno"] = lineno
        out.append(rec)
    return out


def parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


# ---------------------------------------------------------------- 校验

def validate_ledger(recs):
    rows, errors = [], []
    for r in recs:
        if not r["package_no"] or not r["bidder_code"]:
            errors.append(f"第{r['_lineno']}行：标包号或投标企业码为空")
            continue
        try:
            d = parse_date(r["open_date"])
        except ValueError:
            errors.append(f"第{r['_lineno']}行：开标日格式无效（{r['open_date']}），应为 YYYY-MM-DD")
            continue
        rows.append((r["package_no"], d.isoformat(), r["bidder_code"]))
    return rows, errors


def find_cycle(edges):
    """在有向图（子公司 -> 控股方，可能一对多）中找环，返回环上节点列表。"""
    WHITE, GRAY, BLACK = 0, 1, 2
    color = defaultdict(int)
    stack = []

    def dfs(u):
        color[u] = GRAY
        stack.append(u)
        for v in edges.get(u, []):
            if color[v] == GRAY:
                return stack[stack.index(v):] + [v]
            if color[v] == WHITE:
                r = dfs(v)
                if r:
                    return r
        stack.pop()
        color[u] = BLACK
        return None

    for n in list(edges):
        if color[n] == WHITE:
            r = dfs(n)
            if r:
                return r
    return None


def validate_control(recs):
    """返回 (rows, errors)。rows 为 dict 列表；有任何错误则整体退回。"""
    rows, errors = [], []
    for r in recs:
        sub, ctl = r["subsidiary"], r["controller"]
        if not sub or not ctl:
            errors.append(f"第{r['_lineno']}行：子公司或控股方为空")
            continue
        try:
            s = parse_date(r["start_date"])
        except ValueError:
            errors.append(f"第{r['_lineno']}行：生效起格式无效（{r['start_date']}），应为 YYYY-MM-DD")
            continue
        e = None
        if r["end_date"]:
            try:
                e = parse_date(r["end_date"])
            except ValueError:
                errors.append(f"第{r['_lineno']}行：生效止格式无效（{r['end_date']}），应为 YYYY-MM-DD")
                continue
            if e <= s:
                errors.append(f"第{r['_lineno']}行：企业 {sub} 生效止（{e}）须晚于生效起（{s}）")
                continue
        rows.append({"sub": sub, "ctl": ctl, "start": s, "end": e,
                     "_lineno": r["_lineno"]})
    if errors:
        return None, errors

    # 1) 同一企业同一日期至多一个控股方（区间含首不含尾，跨年按区间判定）
    by_sub = defaultdict(list)
    for row in rows:
        by_sub[row["sub"]].append(row)
    for sub, ivs in by_sub.items():
        ivs.sort(key=lambda x: (x["start"], x["end"] or INF))
        max_end, max_ctl = None, None
        for iv in ivs:
            if max_end is not None and iv["start"] < max_end:
                errors.append(
                    f"{iv['start'].isoformat()}：企业 {sub} 在该日同时受 "
                    f"{max_ctl}、{iv['ctl']} 控股（同一企业同日至多一个控股方）")
            if max_end is None or (iv["end"] or INF) > max_end:
                max_end, max_ctl = iv["end"] or INF, iv["ctl"]

    # 2) 任一日期不得形成控股环：以全部区间端点切分日期，逐段查环
    bounds = sorted({x["start"] for x in rows} | {x["end"] for x in rows if x["end"]})
    checkpoints = list(bounds)
    checkpoints.append((bounds[-1] + timedelta(days=1)) if bounds else date.today())
    seen_cycles = set()
    for d in checkpoints:
        intervals = [(x["sub"], x["ctl"]) for x in rows
                     if x["start"] <= d and (x["end"] is None or d < x["end"])]
        cyc = find_effective_cycle(intervals)
        if cyc:
            key = tuple(sorted(set(cyc)))
            if key not in seen_cycles:
                seen_cycles.add(key)
                errors.append(f"{d.isoformat()}：控股环 {' → '.join(cyc)}（任一日期形成控股环均须退回）")
    return (rows if not errors else None), errors


def find_effective_cycle(intervals):
    """在某一日期的生效关系集合上查环。

    intervals 为 (子企业, 直接控股方) 列表。除校验会用外，控股方导出也复用它：
    导出时不允许"跳过"控股环，必须让本次生成失败。
    """
    edges = defaultdict(list)
    for sub, ctl in intervals:
        edges[sub].append(ctl)
    return find_cycle(edges)


# -------------------------------------------------------- 控股方导出（区间）

EXPORT_HEADER = ["企业码", "直接控股方", "最终控股方", "生效起", "生效止"]
EXPORT_COLUMNS = ["subsidiary", "direct_controller", "ultimate_controller",
                  "start_date", "end_date"]


class GenerationError(Exception):
    """控股方导出生成失败：本次不发布，已发布数据保留。"""



def build_holdings(records):
    """由一份控股历史版的区间记录生成「企业 × 连续区间」的控股方明细。

    records: [{subsidiary, controller, start_date, end_date, _lineno, ...}]
    （control_rows 行或尚未落库的导入记录；日期为 ISO 字符串。）

    返回 [{subsidiary, direct_controller, ultimate_controller,
           start_date, end_date}, ...]，按企业码、生效起排序；
    end_date 为空字符串表示末段（至今）。

    规则：
    - 覆盖对象为在该版关系中出现的每家企业（子公司或控股方），
      从各自首次出现的日期起连续覆盖至无变化为止；
    - 区间含首不含尾；直接或最终控股方任一变化即切段，
      相邻区间两值都相同则合并；末段生效止留空；
    - 无直接控股方时留空；无上级时最终控股方为企业自身；
    - 同一企业同日多个直接控股方、任一区间形成控股环、
      最终控股方不能唯一确定（链上某企业当日有多个直接控股方）
      均抛 GenerationError（附日期与企业），整次结果不发布。
    """
    by_sub = defaultdict(list)
    first_seen = {}
    for r in records:
        sub = r["subsidiary"]
        start = parse_date(r["start_date"])
        end = parse_date(r["end_date"]) if r["end_date"] else None
        if end is not None and end <= start:
            raise GenerationError(
                f"第{r.get('_lineno', '?')}行：企业 {sub} 生效止须晚于生效起")
        by_sub[sub].append((start, end, r["controller"]))
        first_seen[sub] = min(first_seen.get(sub, start), start)
        # 控股方也算"在该版关系中出现"，自其首次被引用的日期起覆盖
        first_seen[r["controller"]] = min(
            first_seen.get(r["controller"], start), start)

    if not first_seen:
        return []

    # 事件日：全部区间端点；区间 [起点, 下一终点) 内关系恒定。缺省上界为
    # 末段"至今"，此时取当前日期判定（与核查页一致：末段表示今天仍在生效）。
    events = sorted({d for ivs in by_sub.values() for s, e, _ in ivs
                     for d in (s, e) if d is not None})
    in_service = list(zip(events, events[1:] + [None]))
    today = date.today()

    def effective_edges(day):
        return [(sub, ctl) for sub, ivs in by_sub.items()
                for s, e, ctl in ivs if s <= day and (e is None or day < e)]

    def direct_at(sub, day):
        hits = [ctl for s, e, ctl in by_sub.get(sub, ())
                if s <= day and (e is None or day < e)]
        if len(hits) > 1:
            raise GenerationError(
                f"{day.isoformat()}：企业 {sub} 在该日同时存在多个直接控股方 "
                f"{'、'.join(sorted(set(hits)))}（同一企业直接控股区间重叠）")
        return hits[0] if hits else None

    # 先集中扫描错误：同一企业同日多控股方、任一日期上的控股环。
    # 末段按当前日期扫描（末段的事件起点与今天都看），确保"至今"的取值
    # 实际存在；同时避免把末段终点强解为无穷大导致的取值歧义。
    check_points = set(events)
    check_points.add(today)
    errors, seen_err = [], set()
    for day in sorted(check_points):
        for sub in sorted(by_sub):
            hits = sorted({ctl for s, e, ctl in by_sub[sub]
                           if s <= day and (e is None or day < e)})
            if len(hits) > 1:
                key = ("overlap", sub, tuple(hits))
                if key not in seen_err:
                    seen_err.add(key)
                    errors.append(
                        f"{day.isoformat()}：企业 {sub} 在该日同时存在多个直接控股方 "
                        f"{'、'.join(hits)}（同一企业直接控股区间重叠）")
        cyc = find_effective_cycle(effective_edges(day))
        if cyc:
            key = ("cycle", tuple(sorted(set(cyc))))
            if key not in seen_err:
                seen_err.add(key)
                errors.append(
                    f"{day.isoformat()}：控股环 {' → '.join(cyc)}")
    if errors:
        raise GenerationError("\n".join(errors))

    def ultimate_at(sub, day):
        cur, seen = sub, {sub}
        while True:
            ups = direct_at(cur, day)
            if ups is None:
                return cur
            if ups in seen:
                raise GenerationError(
                    f"{day.isoformat()}：控股环 {' → '.join(list(seen) + [ups])}")
            seen.add(ups)
            cur = ups

    # 每家企业从首次出现日起，按事件切段；相邻两值相同则合并。
    # 末段没有终点：按当前日期取值（末段表示"今天仍在生效"）。
    out = []
    for sub in sorted(first_seen):
        merged = []  # [(start, end_or_None, direct_or_None, ultimate)]
        for start, end in in_service:
            if start < first_seen[sub]:
                continue
            # 区间 [start, end) 内关系恒定，取区间起点求值即可；
            # 末段取今天，避免"末段起点在将来"时把未生效关系提前输出
            probe = start if end is not None else max(start, today)
            direct = direct_at(sub, probe)
            ult = ultimate_at(sub, probe)
            if merged and merged[-1][2] == direct and merged[-1][3] == ult:
                merged[-1] = (merged[-1][0], end, direct, ult)
            else:
                merged.append((start, end, direct, ult))
        for start, end, direct, ult in merged:
            out.append({
                "subsidiary": sub,
                "direct_controller": direct or "",
                "ultimate_controller": ult,
                "start_date": start.isoformat(),
                "end_date": end.isoformat() if end else "",
            })
    return out


def holdings_csv(rows):
    """把生成结果渲染为 CSV 文本（带 UTF-8 BOM，便于 Excel 打开）。"""
    buf = io.StringIO(newline="")
    w = csv.writer(buf)
    w.writerow(EXPORT_HEADER)
    for r in rows:
        w.writerow([r[c] for c in EXPORT_COLUMNS])
    return "﻿" + buf.getvalue()


# ---------------------------------------------------------------- 换报

def replace_table(table, text, filename):
    """校验并整表替换。返回 (ok, errors, version, n_rows)；失败不改库，旧表继续生效。"""
    label = TABLES[table]["label"]
    try:
        recs = parse_csv(text, TABLES[table]["aliases"])
    except ValueError as e:
        return False, [f"{label} CSV 解析失败：{e}"], None, 0
    if table == "ledger":
        rows, errors = validate_ledger(recs)
    else:
        rows, errors = validate_control(recs)
        if not errors:
            # 换报前即以真实区间数据试生成一次控股方明细：同一企业直接
            # 控股区间重叠、控股环（含"仅某段日期成立"的环）与最终控股方
            # 不能唯一确定都整单退回，旧表继续生效。
            try:
                build_holdings([
                    {"subsidiary": r["sub"], "controller": r["ctl"],
                     "start_date": r["start"].isoformat(),
                     "end_date": r["end"].isoformat() if r["end"] else "",
                     "_lineno": r["_lineno"]} for r in rows])
            except GenerationError as e:
                errors = str(e).splitlines()

    db = get_db()
    now = datetime.now().isoformat(timespec="seconds")
    if errors:
        db.execute(
            "INSERT INTO versions(table_name,version,uploaded_at,filename,rows,status,message)"
            " VALUES(?,?,?,?,?,?,?)",
            (table, None, now, filename, 0, "rejected", "\n".join(errors)[:2000]))
        return False, errors, None, 0

    db.execute("BEGIN IMMEDIATE")
    try:
        cur = db.execute("SELECT version FROM current_version WHERE table_name=?",
                         (table,)).fetchone()
        version = (cur["version"] + 1) if cur else 1
        if table == "ledger":
            db.executemany("INSERT INTO ledger_rows VALUES(?,?,?,?)",
                           [(version, p, d, b) for p, d, b in rows])
        else:
            db.executemany(
                "INSERT INTO control_rows(version,subsidiary,controller,start_date,end_date)"
                " VALUES(?,?,?,?,?)",
                [(version, r["sub"], r["ctl"], r["start"].isoformat(),
                  r["end"].isoformat() if r["end"] else None) for r in rows])
            # 旧版数据不删除：已发布导出与历史版回看都以版号+行数据为准。
        db.execute(
            "INSERT INTO current_version(table_name,version) VALUES(?,?)"
            " ON CONFLICT(table_name) DO UPDATE SET version=excluded.version",
            (table, version))
        db.execute(
            "INSERT INTO versions(table_name,version,uploaded_at,filename,rows,status,message)"
            " VALUES(?,?,?,?,?,?,?)",
            (table, version, now, filename, len(rows), "applied", ""))
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    return True, [], version, len(rows)


def do_replace_and_flash(table, text, filename):
    label = TABLES[table]["label"]
    ok, errors, version, n_rows = replace_table(table, text, filename)
    if ok:
        flash(f"{label}换报成功：v{version}（{n_rows} 行数据）", "ok")
    else:
        for e in errors:
            flash(e, "error")
        flash(f"{label}换报被退回，旧表继续生效", "error")
    return ok


# ---------------------------------------------------------------- 核查

def build_chain(control_rows, bidder, day):
    """沿开标日生效的控股关系逐级追到无上级的企业。day 为 ISO 字符串。"""
    chain, seen, cur, status = [bidder], {bidder}, bidder, "ok"
    while True:
        ups = [r for r in control_rows
               if r["subsidiary"] == cur and r["start_date"] <= day
               and (r["end_date"] is None or day < r["end_date"])]
        if not ups:
            break
        if len(ups) > 1:  # 已通过校验，理论不出现；兜底标注
            status = "conflict"
            break
        nxt = ups[0]["controller"]
        chain.append(nxt)
        if nxt in seen:
            status = "cycle"
            break
        seen.add(nxt)
        cur = nxt
    return chain, status


# ---------------------------------------------------------------- 路由

@app.route("/")
def index():
    db = get_db()
    current = {}
    for t in TABLES:
        current[t] = db.execute(
            "SELECT v.* FROM current_version c"
            " JOIN versions v ON v.table_name=c.table_name AND v.version=c.version"
            " WHERE c.table_name=?", (t,)).fetchone()
    packages = []
    if current["ledger"]:
        packages = db.execute(
            "SELECT package_no, GROUP_CONCAT(DISTINCT open_date) AS dates,"
            " COUNT(DISTINCT bidder_code) AS n"
            " FROM ledger_rows WHERE version=?"
            " GROUP BY package_no ORDER BY package_no",
            (current["ledger"]["version"],)).fetchall()
    history = db.execute("SELECT * FROM versions ORDER BY id DESC LIMIT 30").fetchall()
    return render_template("index.html", tables=TABLES, current=current,
                           packages=packages, history=history)


def control_versions_for_export(db):
    """曾生效的控股历史版（已生效、未被退回）及其已发布导出，供导出页展示。

    每个来源版至多一行已发布导出（发布以唯一约束兜底，重复生成只发布一份）。
    """
    return db.execute(
        "SELECT v.version, v.uploaded_at, v.filename, v.rows,"
        "       e.filename AS export_name, e.generated_at AS export_at"
        " FROM versions v"
        " LEFT JOIN holdings_exports e"
        "   ON e.source_version=v.version AND e._published=1"
        " WHERE v.table_name='control' AND v.status='applied' AND v.version IS NOT NULL"
        " ORDER BY v.version DESC").fetchall()


def _export_filename(version):
    return f"holdings_v{version}.csv"


@app.route("/exports")
def exports():
    db = get_db()
    vers = control_versions_for_export(db)
    return render_template("exports.html", versions=vers)


@app.route("/exports/generate", methods=["POST"])
def generate_export():
    raw = (request.form.get("source_version") or "").strip()
    try:
        source_version = int(raw)
    except ValueError:
        flash("请选择一份曾生效的控股历史版", "error")
        return redirect(url_for("exports"))

    db = get_db()
    # 第一步：用一条只读事务（WAL 快照）把所选版号和该版区间数据一次读出。
    # 不阻塞换报；生成期间换报也不影响本次结果——数据和版号都以所选版为准。
    db.execute("BEGIN")
    try:
        meta = db.execute(
            "SELECT * FROM versions WHERE table_name='control' AND version=?"
            " AND status='applied'", (source_version,)).fetchone()
        existing = db.execute(
            "SELECT * FROM holdings_exports WHERE source_version=? AND _published=1",
            (source_version,)).fetchone()
        rows = db.execute(
            "SELECT subsidiary, controller, start_date, end_date"
            " FROM control_rows WHERE version=? ORDER BY subsidiary, start_date",
            (source_version,)).fetchall()
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise

    if meta is None:
        flash(f"控股历史 v{source_version} 不是曾生效的版本，无法生成", "error")
        return redirect(url_for("exports"))
    if existing:
        flash(f"控股历史 v{source_version} 已发布过导出（{existing['filename']}），"
              "同一来源版只发布一份，未重复生成。", "ok")
        return redirect(url_for("exports"))

    try:
        built = build_holdings([dict(r) for r in rows])
    except GenerationError as e:
        flash(f"控股历史 v{source_version} 生成失败，本次结果不发布：", "error")
        for line in str(e).splitlines():
            flash(line, "error")
        flash("已发布的数据保持不变，仍可下载。", "error")
        return redirect(url_for("exports"))

    filename = _export_filename(source_version)
    content = holdings_csv(built)
    # 第二步：短写事务发布结果。UNIQUE(source_version) 兜底并发重复生成。
    db.execute("BEGIN IMMEDIATE")
    try:
        existing = db.execute(
            "SELECT * FROM holdings_exports WHERE source_version=?",
            (source_version,)).fetchone()
        if existing:
            db.execute("ROLLBACK")
            flash(f"控股历史 v{source_version} 已发布过导出（{existing['filename']}），"
                  "同一来源版只发布一份，未重复生成。", "ok")
            return redirect(url_for("exports"))
        db.execute(
            "INSERT INTO holdings_exports(source_version,filename,generated_at,rows,"
            " content,_published) VALUES(?,?,?,?,?,1)",
            (source_version, filename,
             datetime.now().isoformat(timespec="seconds"), len(built), content))
        db.execute("COMMIT")
    except sqlite3.IntegrityError:
        db.execute("ROLLBACK")
        flash(f"控股历史 v{source_version} 已有发布中的导出，同一来源版只发布一份", "ok")
        return redirect(url_for("exports"))
    except Exception:
        db.execute("ROLLBACK")
        raise
    flash(f"控股历史 v{source_version} 的控股方明细已生成：{filename}（{len(built)} 行），"
          "已发布", "ok")
    return redirect(url_for("download_export", source_version=source_version))


@app.route("/exports/<int:source_version>/download")
def download_export(source_version):
    db = get_db()
    row = db.execute(
        "SELECT * FROM holdings_exports WHERE source_version=? AND _published=1",
        (source_version,)).fetchone()
    if row is None:
        abort(404)
    return Response(row["content"], mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition":
                             f'attachment; filename="{row["filename"]}"'})


@app.route("/upload/<table>", methods=["POST"])
def upload(table):
    if table not in TABLES:
        abort(404)
    f = request.files.get("file")
    if not f or not f.filename:
        flash("请选择 CSV 文件", "error")
        return redirect(url_for("index"))
    try:
        text = f.read().decode("utf-8-sig")
    except UnicodeDecodeError:
        flash("文件须为 UTF-8 编码的 CSV", "error")
        return redirect(url_for("index"))
    do_replace_and_flash(table, text, f.filename)
    return redirect(url_for("index"))


@app.route("/load_sample/<name>", methods=["POST"])
def load_sample(name):
    if name not in SAMPLES:
        abort(404)
    table, fname = SAMPLES[name]
    with open(os.path.join(SAMPLE_DIR, fname), encoding="utf-8-sig") as f:
        do_replace_and_flash(table, f.read(), fname)
    return redirect(url_for("index"))


@app.route("/samples/<path:filename>")
def download_sample(filename):
    if filename not in SAMPLE_FILES:
        abort(404)
    return send_from_directory(SAMPLE_DIR, filename, as_attachment=True)


@app.route("/package/<package_no>")
def review(package_no):
    db = get_db()
    # 同一读事务内取两张表的当前版本与数据：开标信息、控股链、版号
    # 均来自核查期间同时生效的两张表；核查期间他人换报不影响本快照。
    db.execute("BEGIN")
    try:
        vers = {r["table_name"]: r["version"]
                for r in db.execute("SELECT table_name, version FROM current_version")}
        if "ledger" not in vers or "control" not in vers:
            db.execute("COMMIT")
            flash("请先换报开标台账和控股历史两张表", "error")
            return redirect(url_for("index"))
        meta = {r["table_name"]: r for r in db.execute(
            "SELECT * FROM versions WHERE (table_name='ledger' AND version=?)"
            " OR (table_name='control' AND version=?)",
            (vers["ledger"], vers["control"]))}
        led = db.execute(
            "SELECT open_date, bidder_code FROM ledger_rows"
            " WHERE version=? AND package_no=? ORDER BY open_date, bidder_code",
            (vers["ledger"], package_no)).fetchall()
        ctl = db.execute(
            "SELECT subsidiary, controller, start_date, end_date"
            " FROM control_rows WHERE version=?", (vers["control"],)).fetchall()
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise

    if not led:
        abort(404)

    by_date = defaultdict(list)
    for r in led:
        if r["bidder_code"] not in by_date[r["open_date"]]:
            by_date[r["open_date"]].append(r["bidder_code"])

    sections = []
    for day in sorted(by_date):
        items, groups = [], defaultdict(list)
        for b in sorted(by_date[day]):
            chain, status = build_chain(ctl, b, day)
            items.append({"bidder": b, "chain": chain,
                          "ultimate": chain[-1], "status": status})
            groups[chain[-1]].append(b)
        shared = {u: bs for u, bs in groups.items() if len(bs) > 1}
        sections.append({"open_date": day, "rows": items, "shared": shared})

    return render_template("review.html", package_no=package_no, sections=sections,
                           ledger_version=vers["ledger"], control_version=vers["control"],
                           lmeta=meta["ledger"], cmeta=meta["control"])


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)), threaded=True)
