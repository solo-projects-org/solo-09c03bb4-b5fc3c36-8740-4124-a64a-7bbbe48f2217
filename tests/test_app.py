# -*- coding: utf-8 -*-
"""自测：换报、校验退回、核查快照与版号一致性。"""
import io
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as app_module  # noqa: E402

SAMPLES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "samples")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("APP_DB", str(tmp_path / "test.db"))
    app_module.init_db()
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as c:
        yield c


def load_sample(client, name):
    return client.post(f"/load_sample/{name}", follow_redirects=True)


def upload(client, table, filename):
    with open(os.path.join(SAMPLES, filename), "rb") as f:
        data = {"file": (io.BytesIO(f.read()), filename)}
        return client.post(f"/upload/{table}", data=data,
                           content_type="multipart/form-data",
                           follow_redirects=True)


def test_sample_load_and_review(client):
    r = load_sample(client, "ledger_v1")
    assert r.status_code == 200 and "换报成功".encode() in r.data
    r = load_sample(client, "control_v1")
    assert "换报成功".encode() in r.data

    r = client.get("/package/PKG-001")
    assert r.status_code == 200
    html = r.data.decode()
    # 三家投标方共用最终控股方 E900，控股链逐级完整
    assert "E101 → E201 → E301 → E900" in html
    assert "E102 → E201 → E301 → E900" in html
    assert "E201 → E301 → E900" in html
    assert "共用最终控股方" in html
    # 版号须展示且为当前生效版本
    assert "v1" in html


def test_control_replace_rewrites_history_for_old_packages(client):
    load_sample(client, "ledger_v1")
    load_sample(client, "control_v1")
    r = upload(client, "control", "control_v2.csv")
    assert "v2".encode() in r.data

    # 重查旧标包：使用更正后的历史
    html = client.get("/package/PKG-001").data.decode()
    assert "E102 → E201" not in html          # E102 开标日已无上级
    assert "E102（自身，无上级）" in html
    assert "E101 → E201 → E301 → E900" in html
    assert "控股历史 <b>v2</b>" in html and "开标台账 <b>v1</b>" in html

    # 跨年区间：E301 自 2025-01-01 起改受 E800 控制
    html = client.get("/package/PKG-003").data.decode()
    assert "E102 → E201 → E301 → E800" in html
    assert "E301 → E800" in html
    # PKG-002 开标日 2023-12-20 仍指向 E900
    html = client.get("/package/PKG-002").data.decode()
    assert "E101 → E201 → E301 → E900" in html


def test_bad_control_rejected_with_date_and_enterprise(client):
    load_sample(client, "ledger_v1")
    load_sample(client, "control_v1")
    upload(client, "control", "control_v2.csv")   # 当前 v2
    r = upload(client, "control", "control_bad.csv")
    html = r.data.decode()
    # 冲突注明日期和企业；控股环注明日期和环上企业；旧表保留
    assert "2024-06-01" in html and "E101" in html and "E201、E202" in html
    assert "2023-06-01" in html and "控股环 E201 → E203 → E201" in html
    assert "退回" in html and "旧表继续生效" in html
    # 当前生效版仍是 v2，核查结果不变
    html = client.get("/package/PKG-001").data.decode()
    assert "控股历史 <b>v2</b>" in html
    assert "E102（自身，无上级）" in html


def test_ledger_replace_and_versions_on_review(client):
    load_sample(client, "ledger_v1")
    load_sample(client, "control_v1")
    r = upload(client, "ledger", "ledger_v2.csv")
    assert "v2".encode() in r.data
    html = client.get("/").data.decode()
    assert "PKG-004" in html
    html = client.get("/package/PKG-004").data.decode()
    assert "开标台账 <b>v2</b>" in html and "控股历史 <b>v1</b>" in html
    assert "未发现共用最终控股方" in html   # E101 开标日无上级，E301→E900


def test_cross_year_overlap_and_boundary_rules(client):
    """单元级：跨年区间重叠、含首不含尾边界、环检测。"""
    recs = [
        {"subsidiary": "A", "controller": "B", "start_date": "2023-01-01",
         "end_date": "2025-01-01", "_lineno": 2},
        {"subsidiary": "A", "controller": "C", "start_date": "2024-06-01",
         "end_date": "2024-07-01", "_lineno": 3},
    ]
    rows, errors = app_module.validate_control(recs)
    assert rows is None
    assert any("2024-06-01" in e and "A" in e and "B" in e and "C" in e for e in errors)

    # 首尾相接 [2020,2025) [2025,∞) 不算冲突（含首不含尾）
    recs = [
        {"subsidiary": "A", "controller": "B", "start_date": "2020-01-01",
         "end_date": "2025-01-01", "_lineno": 2},
        {"subsidiary": "A", "controller": "C", "start_date": "2025-01-01",
         "end_date": "", "_lineno": 3},
    ]
    rows, errors = app_module.validate_control(recs)
    assert errors == [] and rows is not None

    # 环只在某段日期形成也要退回
    recs = [
        {"subsidiary": "A", "controller": "B", "start_date": "2022-01-01",
         "end_date": "2022-07-01", "_lineno": 2},
        {"subsidiary": "B", "controller": "A", "start_date": "2022-03-01",
         "end_date": "2022-09-01", "_lineno": 3},
    ]
    rows, errors = app_module.validate_control(recs)
    assert rows is None
    assert any("2022-03-01" in e and "控股环" in e for e in errors)


def test_review_requires_both_tables(client):
    r = client.get("/package/PKG-001", follow_redirects=True)
    assert "请先换报".encode() in r.data
    load_sample(client, "ledger_v1")
    r = client.get("/package/PKG-001", follow_redirects=True)
    assert "请先换报".encode() in r.data


# ------------------------------------------------------------ 控股方导出

def export_csv(client, version):
    r = client.get(f"/exports/{version}/download")
    assert r.status_code == 200, r.status_code
    return r.data.decode("utf-8-sig")


def generate(client, version):
    return client.post("/exports/generate", data={"source_version": str(version)},
                       follow_redirects=False)


def generate_page(client, version):
    """生成后跟随 302 到导出页，返回最终页面。"""
    return client.post("/exports/generate", data={"source_version": str(version)},
                       follow_redirects=True)


def test_build_holdings_intervals_and_merge():
    """单元级：首现日起覆盖、切段、相邻同值合并、末段留空、无直接控股方留空。"""
    recs = [
        {"subsidiary": "A", "controller": "B", "start_date": "2020-01-01", "end_date": ""},
        {"subsidiary": "B", "controller": "C", "start_date": "2022-01-01",
         "end_date": "2024-01-01"},
        {"subsidiary": "B", "controller": "D", "start_date": "2024-01-01", "end_date": ""},
    ]
    rows = app_module.build_holdings(recs)
    got = [(r["subsidiary"], r["direct_controller"], r["ultimate_controller"],
            r["start_date"], r["end_date"]) for r in rows]
    # A：2020-01-01 起（B 在 2022 年才出现，区间仍从 A 首现日起算，
    # 2022 年前沿 B 上溯无上级，最终方为 B）；直接/最终任一变化即切段
    assert ("A", "B", "B", "2020-01-01", "2022-01-01") in got
    assert ("A", "B", "C", "2022-01-01", "2024-01-01") in got
    assert ("A", "B", "D", "2024-01-01", "") in got
    # B：作为控股方在 2022 年首次出现，之后两段，末段留空
    assert ("B", "", "B", "2020-01-01", "2022-01-01") in got
    assert ("B", "C", "C", "2022-01-01", "2024-01-01") in got
    assert ("B", "D", "D", "2024-01-01", "") in got
    # C、D 在关系中作为控股方出现，自首次引用日起覆盖，无直接控股方留空；
    # C 自身没有任何变化，自 2022-01-01 起一整段（相邻同值合并）至末段
    assert ("C", "", "C", "2022-01-01", "") in got
    assert ("D", "", "D", "2024-01-01", "") in got
    # 相邻同值合并：每个企业每个事件点最多一行，不会出现首尾相接的碎段
    for sub in {r["subsidiary"] for r in rows}:
        own = [r for r in rows if r["subsidiary"] == sub]
        for a, b in zip(own, own[1:]):
            assert a["end_date"] == b["start_date"]
            assert (a["direct_controller"], a["ultimate_controller"]) != (
                b["direct_controller"], b["ultimate_controller"])
    # 末段仅一家且生效止留空
    assert sum(1 for r in rows if r["end_date"] == "") == len(
        {r["subsidiary"] for r in rows})


def test_build_holdings_merges_adjacent_same_values():
    recs = [
        {"subsidiary": "A", "controller": "B", "start_date": "2020-01-01",
         "end_date": "2021-01-01"},
        {"subsidiary": "A", "controller": "B", "start_date": "2021-01-01",
         "end_date": "2022-01-01"},
        {"subsidiary": "A", "controller": "B", "start_date": "2022-01-01", "end_date": ""},
    ]
    rows = app_module.build_holdings(recs)
    a = [r for r in rows if r["subsidiary"] == "A"]
    assert len(a) == 1
    assert (a[0]["start_date"], a[0]["end_date"]) == ("2020-01-01", "")


def test_build_holdings_rejects_cycle_and_overlap():
    cyc = [
        {"subsidiary": "A", "controller": "B", "start_date": "2020-01-01", "end_date": ""},
        {"subsidiary": "B", "controller": "A", "start_date": "2020-01-01", "end_date": ""},
    ]
    with pytest.raises(app_module.GenerationError) as e:
        app_module.build_holdings(cyc)
    assert "控股环" in str(e.value)

    ovl = [
        {"subsidiary": "A", "controller": "B", "start_date": "2020-01-01",
         "end_date": "2022-01-01"},
        {"subsidiary": "A", "controller": "C", "start_date": "2021-01-01", "end_date": ""},
    ]
    with pytest.raises(app_module.GenerationError) as e:
        app_module.build_holdings(ovl)
    assert "2021-01-01" in str(e.value) and "A" in str(e.value) and "重叠" in str(e.value)


def test_export_generate_download_and_rules(client):
    load_sample(client, "control_demo")
    r = generate(client, 1)
    # 生成成功后直接跳到下载（浏览器点一次即得文件）
    assert r.status_code == 302
    assert r.headers["Location"].endswith("/exports/1/download")
    csv_text = export_csv(client, 1)
    lines = csv_text.splitlines()
    assert lines[0] == "企业码,直接控股方,最终控股方,生效起,生效止"
    assert "E101,E201,E900,2023-01-01,2025-01-01" in lines
    assert "E500,E101,E900,2024-01-01,2025-01-01" in lines
    assert "E500,E102,E800,2025-01-01," in lines   # 直接/最终同时变化
    assert "E900,,E900,2020-01-01," in lines        # 无直接控股方留空、最终为自身
    # 末段生效止留空：每家企业最后一行 end 为空
    last = {}
    for line in lines[1:]:
        code, direct, ult, start, end = line.split(",")
        last[code] = end
    assert all(v == "" for v in last.values())
    # 生成成功的提示在下一次渲染页面时可见
    assert "已发布".encode() in client.get("/exports").data


def test_export_same_source_version_single_publish(client):
    load_sample(client, "control_demo")
    generate(client, 1)
    r = generate_page(client, 1)
    assert "只发布一份".encode() in r.data
    # 只保留一份导出记录
    db = app_module.get_db()
    assert db.execute("SELECT COUNT(*) FROM holdings_exports WHERE source_version=1"
                      " AND _published=1").fetchone()[0] == 1


def test_export_uses_selected_old_version_after_replacement(client):
    upload(client, "control", "control_v1.csv")
    upload(client, "control", "control_v2.csv")   # 当前 v2
    # 选 v1 生成：按 v1 数据，E102 自 2024-01-01 起受 E201，最终 E900
    generate(client, 1)
    csv_v1 = export_csv(client, 1)
    assert "E102,E201,E900,2024-01-01," in csv_v1
    assert "E800" not in csv_v1
    # v2 另生成一份：E102 自 2024-07-01；E301 最终方切换
    generate(client, 2)
    csv_v2 = export_csv(client, 2)
    assert "E102,E201,E900,2024-07-01,2025-01-01" in csv_v2
    assert "E301,E800,E800,2025-01-01," in csv_v2


def test_export_failure_not_published_old_still_downloadable(client):
    load_sample(client, "control_demo")
    generate(client, 1)
    # 人为注入一份"曾生效"但含环的 v2（绕过换报校验，模拟历史坏数据）
    db = app_module.get_db()
    db.execute("INSERT INTO versions(table_name,version,uploaded_at,filename,rows,status,"
               "message) VALUES('control',2,'x','manual',2,'applied','')")
    db.executemany("INSERT INTO control_rows VALUES(2,?,?,?,NULL)",
                   [("A", "B", "2024-01-01"), ("B", "A", "2024-01-01")])
    db.execute("INSERT INTO current_version(table_name,version) VALUES('control',2)"
               " ON CONFLICT(table_name) DO UPDATE SET version=excluded.version")
    r = generate_page(client, 2)
    html = r.data.decode()
    assert "本次结果不发布" in html and "控股环" in html
    assert "已发布的数据保持不变".encode() in r.data
    assert client.get("/exports/2/download").status_code == 404
    assert export_csv(client, 1)        # 旧导出仍可下载


def test_export_rejects_non_effective_version(client):
    load_sample(client, "control_demo")
    r = generate_page(client, 99)
    assert "不是曾生效的版本".encode() in r.data
    # 被退回的换报不占版号，也不出现在可导出列表
    load_sample(client, "control_bad")
    html = client.get("/exports").data.decode()
    assert "v2" not in html.split("<select")[1].split("</select>")[0]


def test_export_snapshot_unaffected_by_concurrent_replacement(client, monkeypatch):
    """生成期间照常换报：导出内容仍取所选版，版号也不变。"""
    import threading
    import time

    load_sample(client, "control_demo")     # v1 = demo（含 E500 两段）
    started = threading.Event()
    orig = app_module.build_holdings

    def slow(records):
        started.set()
        time.sleep(0.5)
        return orig(records)

    monkeypatch.setattr(app_module, "build_holdings", slow)
    result = {}

    def run_generate():
        with app_module.app.test_client() as c:
            r = c.post("/exports/generate", data={"source_version": "1"})
            result["location"] = r.headers.get("Location")

    t = threading.Thread(target=run_generate)
    t.start()
    assert started.wait(5)
    upload(client, "control", "control_v2.csv")   # 当前版升为 v2
    t.join()
    monkeypatch.setattr(app_module, "build_holdings", orig)

    assert result["location"].endswith("/exports/1/download")
    csv_v1 = export_csv(client, 1)
    assert "E500,E101,E900,2024-01-01,2025-01-01" in csv_v1   # v1 独有
    assert "E800" in csv_v1 and "E301,E800,E800,2025-01-01," in csv_v1
    # 另生成 v2：两条来源版各自一份、互不影响
    generate(client, 2)
    csv_v2 = export_csv(client, 2)
    assert "E500" not in csv_v2
    assert "E102,E201,E900,2024-07-01,2025-01-01" in csv_v2
