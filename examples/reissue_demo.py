#!/usr/bin/env python3
"""裂缝复盘接口 · 补发初审版号（reissue）可试跑演示（仅用 Python 标准库）。

完整走一遍需求场景并逐条断言：
  1. 重置 -> 导入原批 A（第 0 版）与同点对照批 B；
  2. 批次查询给出现行初审版号 0；基线统计与按点归并；
  3. 补发前的人工更正（含“同值更正也算”）与一次撤回；
  4. 缺号 / 重号 / 混入其他批 / 编号不存在 / 非法取值 / 版号过期 -> 整批退回，
     版号、data_version、统计全部照旧；
  5. 受理第 1 版补发：最近一次改标为 correct 的照片保留现行标签，其余跟随新初审；
     同点其他批照片照常参与归并，未涉及点 rev 不变；
  6. 补发后再更正并撤回 -> 撤回回到“新初审”（不是第 0 版旧值）；
  7. 补发与改标交错：期间更正的照片在第 2 版受理时仍保留；
     两个同版号并发补发只有一个受理，另一个 409；
  8. 撤回一张被保留的更正 -> 回到第 2 版新初审；
  9. 兼容别名入口（batch_no + seen_revision）受理第 3 版。

用法：
  python3 examples/reissue_demo.py                         # 本机 uvicorn (127.0.0.1:8000)
  python3 examples/reissue_demo.py --base-url http://localhost:8000
  docker compose run --rm reissue-seed
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

SEG = "R-SEG-01"
BATCH_A_NO = "RA-BATCH-001"
BATCH_B_NO = "RB-BATCH-002"
HERE = Path(__file__).resolve().parent

failures: list[str] = []
checks = 0


def check(name: str, actual, expected=None) -> None:
    global checks
    checks += 1
    ok = actual == expected if expected is not None else bool(actual)
    mark = "PASS" if ok else "FAIL"
    if ok:
        print(f"  [{mark}] {name}: {actual if expected is None else ''}")
    else:
        msg = f"  [FAIL] {name}: actual={actual!r}"
        if expected is not None:
            msg += f" expected={expected!r}"
        print(msg)
        failures.append(name)


class Client:
    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def request(self, method: str, path: str, body=None):
        url = self.base + path
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"raw": raw}
            return e.code, payload

    def wait_health(self, tries: int = 40) -> bool:
        for _ in range(tries):
            try:
                status, body = self.request("GET", "/health")
                if status == 200 and body.get("status") == "ok":
                    print(f"[health] 服务就绪：{body}")
                    return True
            except Exception:
                pass
            time.sleep(1)
        return False


def load_json(name: str):
    return json.loads((HERE / name).read_text(encoding="utf-8"))


def matrix(stats: dict) -> list[int]:
    return [stats["error_matrix"][k]["misjudged"] for k in
            ("old_vs_initial", "new_vs_initial",
             "old_vs_current", "new_vs_current")]


def confusion(stats: dict, key: str) -> tuple[int, int]:
    c = stats["error_matrix"][key]
    return c["false_crack"], c["missed_crack"]


def points_by_id(api: Client) -> dict[str, dict]:
    q = urllib.parse.quote(SEG)
    _, pts = api.request("GET", f"/api/review/points?segment={q}")
    return {p["point_id"]: p for p in pts["points"]}


def merged_codes(p: dict) -> tuple[str, str, str, str]:
    m = p["merged"]
    return (m["old_prediction"]["code"], m["new_prediction"]["code"],
            m["initial_label"]["code"], m["current_label"]["code"])


def main() -> int:
    parser = argparse.ArgumentParser(description="补发初审版号流程试跑与断言")
    parser.add_argument("--base-url", default=os.environ.get("API_BASE_URL",
                                                             "http://127.0.0.1:8000"))
    parser.add_argument("--no-reset", action="store_true")
    args = parser.parse_args()

    api = Client(args.base_url)
    print(f"目标服务：{args.base_url}")
    if not api.wait_health():
        print("ERROR: 服务未就绪，请先启动 uvicorn 或 docker compose up")
        return 2

    if not args.no_reset:
        status, body = api.request("POST", "/api/admin/reset")
        print(f"[reset] {status} {body}")
        if status != 200:
            return 2

    batch_a = load_json("reissue_batch.json")
    batch_b = load_json("reissue_other_batch.json")
    v1 = load_json("reissue_v1.json")
    v2 = load_json("reissue_v2.json")

    # ---- 1. 导入原批 A（第 0 版）与同点对照批 B ---------------------------
    status, imp_a = api.request("POST", "/api/import", batch_a)
    print(f"[import A] HTTP {status}: id={imp_a.get('batch_id')} "
          f"batch_no={imp_a.get('batch_no')} rev={imp_a.get('initial_revision')}")
    if status != 200:
        print(json.dumps(imp_a, ensure_ascii=False, indent=2))
        return 2
    id_a = imp_a["batch_id"]
    check("A 导入返回批号", imp_a["batch_no"], BATCH_A_NO)
    check("A 导入即第 0 版", imp_a["initial_revision"], 0)
    check("A 导入 6 张", imp_a["photos_inserted"], 6)

    status, imp_b = api.request("POST", "/api/import", batch_b)
    id_b = imp_b.get("batch_id")
    check("B 导入 2 张", (status, imp_b.get("photos_inserted")), (200, 2))
    check("B 导入即第 0 版", imp_b.get("initial_revision"), 0)

    # ---- 2. 批次查询给出现行初审版号 --------------------------------------
    status, bl = api.request("GET", "/api/batches")
    check("GET /api/batches 200", status, 200)
    by_no = {b["batch_no"]: b for b in bl["batches"]}
    check("批次清单含 A/B", sorted(by_no), [BATCH_A_NO, BATCH_B_NO])
    check("A 现行初审版号=0", by_no[BATCH_A_NO]["initial_revision"], 0)
    check("A 版次历史只有 v0(import)",
          [(v["version"], v["source"]) for v in by_no[BATCH_A_NO]["initial_versions"]],
          [(0, "import")])
    check("B 现行初审版号=0", by_no[BATCH_B_NO]["initial_revision"], 0)

    status, detail = api.request("GET", f"/api/batches/{urllib.parse.quote(BATCH_A_NO)}")
    check("按 batch_no 查批次 200", status, 200)
    check("批次详情版号", detail["batch"]["initial_revision"], 0)
    a_photos = {p["photo_code"]: p for p in detail["photos"]}
    check("详情含 A 全部 6 张", len(a_photos), 6)
    check("RA4 第0版初审=无裂缝(留存)",
          a_photos["RA4"]["import_initial_label"]["code"], "no_crack")
    check("RA6 第0版初审=缺报(留存)",
          a_photos["RA6"]["import_initial_label"]["code"], "missing")

    status, detail_id = api.request("GET", f"/api/batches/{id_a}")
    check("按数字 id 查批次 200", status, 200)
    check("数字 id 与 batch_no 指向同一批", detail_id["batch"]["batch_no"], BATCH_A_NO)

    # ---- 3. 基线统计与归并 -------------------------------------------------
    q = urllib.parse.quote(SEG)
    status, base = api.request("GET", f"/api/review/statistics?segment={q}")
    check("基线 总点数=6", base["point_counts"]["total"], 6)
    check("基线 纳入=5(P5 初审缺报排除)", base["point_counts"]["included"], 5)
    check("基线 排除=1", base["point_counts"]["excluded"], 1)
    check("基线四格 [E00,E10,E01,E11]", matrix(base), [1, 2, 1, 2])
    check("基线 E00 误报=1(P3)", confusion(base, "old_vs_initial"), (1, 0))
    check("基线 E10 误报/漏判", confusion(base, "new_vs_initial"), (1, 1))

    pts = points_by_id(api)
    check("P1 三批照片归并为有裂缝", merged_codes(pts["P1"]),
          ("crack", "crack", "crack", "crack"))
    check("P5 因初审缺报被排除",
          (pts["P5"]["eligible"], sorted(pts["P5"]["unknown_series"])),
          (False, ["current_label", "initial_label"]))
    rev_p6_before = pts["P6"]["rev"]
    check("P6 快照初始 rev=1（B 独占点）", rev_p6_before, 1)
    rev_p1_before = pts["P1"]["rev"]
    check("P1 被两批导入各重算一次 rev=2", rev_p1_before, 2)

    # ---- 4. 补发前的人工更正（保留策略的依据） ------------------------------
    def correct(codes_or_items, label=None, tag=""):
        if label is not None:
            body = {"note": f"补发演示{tag}", "photo_codes": codes_or_items, "label": label}
        else:
            body = {"note": f"补发演示{tag}",
                    "items": [{"photo_code": c, "label": lab} for c, lab in codes_or_items]}
        st, resp = api.request("POST", "/api/labels/correct", body)
        return st, resp

    st, r = correct([("RA3", "无裂缝")], tag="更正 RA3")
    check("更正 RA3 200 且实际变化", (st, r.get("changed_count")), (200, 1))
    st, r = correct([("RA4", "无裂缝")], tag="同值更正 RA4")
    check("RA4 同值更正 200（changed=0 也算改标流水）",
          (st, r.get("changed_count")), (200, 0))
    st, r = correct([("RA5", "有裂缝")], tag="更正 RA5")
    check("更正 RA5 200 且实际变化", (st, r.get("changed_count")), (200, 1))
    st, r = correct([("RA6", "无裂缝")], tag="更正 RA6")
    check("更正 RA6 200", (st, r.get("applied")), (200, 1))
    st, wd = api.request("POST", "/api/labels/withdraw",
                         {"photo_codes": ["RA6"], "note": "补发演示：撤回 RA6 更正"})
    check("撤回 RA6 恢复第0版初审(缺报)",
          (st, wd["changes"][0]["after"]["code"]), (200, "missing"))

    st, meta = api.request("GET", "/api/meta")
    check("5 条改标流水（4 correct + 1 withdraw）", meta["edit_count"], 5)
    check("此时 data_version=7（2 导入 + 5 改标）", meta["data_version"], 7)

    st, edited_stats = api.request("GET", f"/api/review/statistics?segment={q}")
    check("改标后、补发前四格 [1,2,3,2]", matrix(edited_stats), [1, 2, 3, 2])

    # ---- 5. 四类整批退回 + 非法值/缺版号：状态一律照旧 ----------------------
    def reissue(body, path_id=None):
        path = f"/api/batches/{path_id or id_a}/initial-revisions"
        return api.request("POST", path, body)

    full_base0 = {"base_revision": 0, "photos": v1["photos"]}

    st, bad = reissue({"base_revision": 0, "photos": [
        {"photo_code": "RA1", "initial_label": "无裂缝"},
        {"photo_code": "RA1", "initial_label": "有裂缝"}]})
    check("重号 -> 400", st, 400)
    check("重号明细 duplicate_photo_codes",
          bad.get("details", {}).get("duplicate_photo_codes"), ["RA1"])

    missing_body = {"base_revision": 0,
                    "photos": [p for p in v1["photos"] if p["photo_code"] != "RA3"]}
    st, bad = reissue(missing_body)
    check("缺号（少 RA3）-> 400", st, 400)
    check("缺号明细 missing_photo_codes",
          bad.get("details", {}).get("missing_photo_codes"), ["RA3"])

    foreign_body = {"base_revision": 0,
                    "photos": v1["photos"] + [{"photo_code": "RB1", "initial_label": "无裂缝"}]}
    st, bad = reissue(foreign_body)
    check("混入其他批 RB1 -> 400", st, 400)
    check("混入明细 foreign_photo_codes",
          bad.get("details", {}).get("foreign_photo_codes"), ["RB1"])

    unknown_body = {"base_revision": 0,
                    "photos": v1["photos"] + [{"photo_code": "RA-NOPE", "initial_label": "无裂缝"}]}
    st, bad = reissue(unknown_body)
    check("不存在编号 -> 400", st, 400)
    check("未知明细 unknown_photo_codes",
          bad.get("details", {}).get("unknown_photo_codes"), ["RA-NOPE"])

    st, bad = reissue({"base_revision": 1, "photos": v1["photos"]})
    check("版号过期(base=1, 现行=0) -> 409", st, 409)
    check("过期响应带 current_revision=0",
          bad.get("details", {}).get("current_revision"), 0)
    check("过期错误原因码", bad.get("details", {}).get("reason"),
          "initial_revision_stale")

    st, bad = reissue({"base_revision": 0, "photos": [
        {"photo_code": "RA1", "initial_label": "证据不足"}] + v1["photos"][1:]})
    check("非法标签取值 -> 400", st, 400)

    st, bad = reissue({"photos": v1["photos"]})
    check("缺少 base_revision -> 400", st, 400)

    st, bl2 = api.request("GET", "/api/batches")
    a2 = {b["batch_no"]: b for b in bl2["batches"]}[BATCH_A_NO]
    check("所有失败后 A 版号仍为 0", a2["initial_revision"], 0)
    st, meta2 = api.request("GET", "/api/meta")
    check("所有失败后 data_version 仍为 7", meta2["data_version"], 7)
    check("失败未产生版次行（版次表共 2 行=A0+B0）",
          meta2["initial_version_count"], 2)
    check("失败后统计仍是改标后口径 [1,2,3,2]",
          matrix(api.request("GET", f"/api/review/statistics?segment={q}")[1]),
          [1, 2, 3, 2])

    # ---- 6. 受理第 1 版补发 ------------------------------------------------
    st, r1 = reissue(v1)
    print(f"\n[reissue v1] HTTP {st}: rev={r1.get('initial_revision')} "
          f"kept={r1.get('kept_photo_codes')} followed={r1.get('followed_photo_codes')} "
          f"version={r1.get('data_version')}")
    if st != 200:
        print(json.dumps(r1, ensure_ascii=False, indent=2))
        return 2
    check("v1 受理 200", st, 200)
    check("受理后版号=1", r1["initial_revision"], 1)
    check("回显所见版号=0", r1["base_revision"], 0)
    check("保留现行标签的照片=RA3/RA4/RA5",
          sorted(r1["kept_photo_codes"]), ["RA3", "RA4", "RA5"])
    check("跟随新初审的照片=RA1/RA2/RA6",
          sorted(r1["followed_photo_codes"]), ["RA1", "RA2", "RA6"])
    ch = {c["photo_code"]: c for c in r1["changes"]}
    check("RA4 同值更正也保留：新初审=有但现行仍无",
          (ch["RA4"]["new_initial_label"]["code"],
           ch["RA4"]["current_after"]["code"],
           ch["RA4"]["retained_manual_correction"]),
          ("crack", "no_crack", True))
    check("RA5 更正优先于新初审：新=无、现行保留有",
          (ch["RA5"]["new_initial_label"]["code"], ch["RA5"]["current_after"]["code"]),
          ("no_crack", "crack"))
    check("RA6 最近流水为撤回 -> 跟随新初审=无",
          (ch["RA6"]["latest_edit_action"], ch["RA6"]["current_after"]["code"]),
          ("withdraw", "no_crack"))
    check("RA1 无流水 -> 跟随新初审=无",
          (ch["RA1"]["latest_edit_action"], ch["RA1"]["current_after"]["code"]),
          (None, "no_crack"))
    check("v1 只重算 P1..P5",
          sorted(p["point_id"] for p in r1["recomputed_points"]),
          ["P1", "P2", "P3", "P4", "P5"])
    check("v1 推进 data_version=8", r1["data_version"], 8)

    st, bl3 = api.request("GET", "/api/batches")
    a3 = {b["batch_no"]: b for b in bl3["batches"]}[BATCH_A_NO]
    check("批次查询 A 现行版号=1", a3["initial_revision"], 1)
    check("A 版次历史 v0 import + v1 reissue",
          [(v["version"], v["source"], v["item_count"]) for v in a3["initial_versions"]],
          [(0, "import", 6), (1, "reissue", 6)])

    # ---- 7. v1 后的统计与点级归并（手算口径） ------------------------------
    st, s1 = api.request("GET", f"/api/review/statistics?segment={q}")
    print("\n===== v1 补发后统计 =====")
    print(f"  点数 总{s1['point_counts']['total']} 纳入{s1['point_counts']['included']} "
          f"排除{s1['point_counts']['excluded']}；四格={matrix(s1)}")
    check("v1 后 6 点全部纳入（P5 新初审确定）",
          (s1["point_counts"]["total"], s1["point_counts"]["included"],
           s1["point_counts"]["excluded"]), (6, 6, 0))
    check("v1 四格 [E00,E10,E01,E11]", matrix(s1), [3, 2, 5, 4])
    check("v1 E00=3 全为误报", confusion(s1, "old_vs_initial"), (3, 0))
    check("v1 E10=2 全为误报", confusion(s1, "new_vs_initial"), (2, 0))
    check("v1 E01 误报4/漏判1", confusion(s1, "old_vs_current"), (4, 1))
    check("v1 E11 误报3/漏判1", confusion(s1, "new_vs_current"), (3, 1))

    pts1 = points_by_id(api)
    expected_rows = {
        "P1": ("crack", "crack", "no_crack", "no_crack"),  # 含批 B RB1 同点归并
        "P2": ("crack", "no_crack", "no_crack", "no_crack"),
        "P3": ("crack", "crack", "crack", "no_crack"),     # RA4 同值更正保留
        "P4": ("no_crack", "no_crack", "no_crack", "crack"),  # RA5 更正保留
        "P5": ("crack", "crack", "no_crack", "no_crack"),  # RA6 跟随新初审
        "P6": ("no_crack", "no_crack", "no_crack", "no_crack"),
    }
    for pid, row in expected_rows.items():
        check(f"v1 点 {pid} 四系列归并", merged_codes(pts1[pid]), row)
    check("P1 快照 rev 3（两批导入2 + 补发1）", pts1["P1"]["rev"], 3)
    check("P2 rev 3", pts1["P2"]["rev"], 3)
    check("P3 rev 3", pts1["P3"]["rev"], 3)
    check("P4 rev 3", pts1["P4"]["rev"], 3)
    check("P5 rev 4（更正+撤回+补发）", pts1["P5"]["rev"], 4)
    check("未涉及点 P6 rev 仍为 1", pts1["P6"]["rev"], rev_p6_before)

    # ---- 8. 补发后更正再撤回 -> 回到新初审（v1） ---------------------------
    st, rc = correct([("RA1", "有裂缝")], tag="补发后更正 RA1")
    check("补发后更正 RA1 200", (st, rc.get("changed_count")), (200, 1))
    pts_mid = points_by_id(api)
    check("更正后 P1 现行归并变为有裂缝",
          pts_mid["P1"]["merged"]["current_label"]["code"], "crack")
    st, wd1 = api.request("POST", "/api/labels/withdraw",
                          {"photo_codes": ["RA1"], "note": "补发演示：撤回 RA1 更正，应回到 v1 新初审"})
    check("撤回 RA1 200", st, 200)
    check("撤回后 RA1 回到【新初审 v1=无裂缝】而非第0版(有裂缝)",
          wd1["changes"][0]["after"]["code"], "no_crack")
    check("撤回前 RA1 现行=有裂缝", wd1["changes"][0]["before"]["code"], "crack")
    pts_after_wd = points_by_id(api)
    check("撤回后 P1 现行归并回到无裂缝",
          pts_after_wd["P1"]["merged"]["current_label"]["code"], "no_crack")
    check("P1 rev 经更正+撤回增至 5", pts_after_wd["P1"]["rev"], 5)
    st, edits_ra1 = api.request("GET", "/api/labels/edits?photo_code=RA1")
    check("RA1 改标历史两条（倒序 withdraw, correct）",
          [e["action"] for e in edits_ra1["edits"]], ["withdraw", "correct"])
    check("RA1 撤回流水 after=无裂缝",
          edits_ra1["edits"][0]["label_after"], "no_crack")

    # ---- 9. 交错：v2 受理前再更正 RA2；并发同版号提交 ----------------------
    st, rc2 = correct([("RA2", "有裂缝")], tag="v2 前交错更正 RA2")
    check("交错更正 RA2 200", st, 200)

    results: list[tuple[int, dict]] = []

    def concurrent_reissue():
        results.append(reissue(v2))

    threads = [threading.Thread(target=concurrent_reissue) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    statuses = sorted(s for s, _ in results)
    check("两个同 base=1 并发补发：一个 200 一个 409", statuses, [200, 409])
    winner = next((b for s, b in results if s == 200), None)
    loser = next((b for s, b in results if s == 409), None)
    check("并发胜者受理为 v2", winner and winner.get("initial_revision"), 2)
    check("并发败者为版号过期(现行=2)",
          loser and loser.get("details", {}).get("current_revision"), 2)

    st, bl4 = api.request("GET", "/api/batches")
    a4 = {b["batch_no"]: b for b in bl4["batches"]}[BATCH_A_NO]
    check("并发后 A 现行版号=2（只加一）", a4["initial_revision"], 2)
    check("A 版次历史 0/1/2 三条",
          [v["version"] for v in a4["initial_versions"]], [0, 1, 2])
    check("并发后 data_version=12（v1=8 + RA1更正/撤回=2 + RA2更正=1 + v2=1）",
          api.request("GET", "/api/meta")[1]["data_version"], 12)

    check("v2 保留照片含交错更正的 RA2 及 RA3/RA4/RA5",
          sorted(winner["kept_photo_codes"]), ["RA2", "RA3", "RA4", "RA5"])
    check("v2 跟随照片=RA1/RA6（最近流水为撤回）",
          sorted(winner["followed_photo_codes"]), ["RA1", "RA6"])
    wch = {c["photo_code"]: c for c in winner["changes"]}
    check("RA2 交错更正被保留：v2 新初审=无，现行仍=有",
          (wch["RA2"]["new_initial_label"]["code"], wch["RA2"]["current_after"]["code"]),
          ("no_crack", "crack"))

    st, s2 = api.request("GET", f"/api/review/statistics?segment={q}")
    check("v2 后四格 [1,0,3,2]", matrix(s2), [1, 0, 3, 2])
    pts2 = points_by_id(api)
    check("v2 P1 四系列全有裂缝（RA1跟随v2有+RA2保留有+RB1无→归并有）",
          merged_codes(pts2["P1"]), ("crack", "crack", "crack", "crack"))
    check("v2 P3 初审=有、现行仍无（RA4 同值更正保留）",
          merged_codes(pts2["P3"]), ("crack", "crack", "crack", "no_crack"))
    check("v2 P5 四系列全有（RA6 跟随 v2）",
          merged_codes(pts2["P5"]), ("crack", "crack", "crack", "crack"))
    check("P6 仍未被补发重算 rev=1", pts2["P6"]["rev"], 1)

    # ---- 10. 撤回 RA4 的保留更正 -> 回到第 2 版新初审（有裂缝） -------------
    st, wd2 = api.request("POST", "/api/labels/withdraw",
                          {"photo_codes": ["RA4"], "note": "补发演示：撤回 RA4 同值更正，回到 v2 新初审"})
    check("撤回 RA4 200", st, 200)
    check("RA4 撤回后回到 v2 新初审=有裂缝",
          wd2["changes"][0]["after"]["code"], "crack")
    check("RA4 撤回前现行=无裂缝", wd2["changes"][0]["before"]["code"], "no_crack")
    pts3 = points_by_id(api)
    check("撤回后 P3 四系列全有裂缝",
          merged_codes(pts3["P3"]), ("crack", "crack", "crack", "crack"))
    st, s3 = api.request("GET", f"/api/review/statistics?segment={q}")
    check("最终四格 [1,0,2,1]", matrix(s3), [1, 0, 2, 1])
    check("最终 E01 误报1/漏判1", confusion(s3, "old_vs_current"), (1, 1))
    check("最终 E11 漏判1（P4 RA5 保留的更正）",
          confusion(s3, "new_vs_current"), (0, 1))

    # ---- 11. 别名入口 + 别名版号字段受理 v3 --------------------------------
    v3_body = {
        "batch_no": BATCH_A_NO,
        "seen_revision": 2,
        "note": "别名入口受理第 3 版（标签与 v2 相同，状态应不变）",
        "photos": v2["photos"],
    }
    st, r3 = api.request("POST", "/api/initial-labels/reissue", v3_body)
    check("别名入口 v3 受理 200", (st, r3.get("initial_revision")), (200, 3))
    check("v3 保留=RA2/RA3/RA5（RA4 已撤回）",
          sorted(r3.get("kept_photo_codes", [])), ["RA2", "RA3", "RA5"])
    check("v3 跟随=RA1/RA4/RA6",
          sorted(r3.get("followed_photo_codes", [])), ["RA1", "RA4", "RA6"])
    st, s4 = api.request("GET", f"/api/review/statistics?segment={q}")
    check("v3 标签同值于 v2 -> 最终四格仍 [1,0,2,1]", matrix(s4), [1, 0, 2, 1])

    st, meta3 = api.request("GET", "/api/meta")
    check("版次行总数=5（A 四版 0-3 + B 第0版）",
          meta3["initial_version_count"], 5)
    check("初审值快照行总数=26（A 6×4 + B 2）",
          meta3["initial_value_count"], 26)
    check("改标流水仍为 9 条（早期5 + RA1更正/撤回2 + RA2更正1 + RA4撤回1）",
          meta3["edit_count"], 9)

    # 路径里直接用导入批号（非数字）也能定位批次；带旧版号 -> 409，不产生写入
    st, bad_path = api.request(
        "POST", f"/api/batches/{urllib.parse.quote(BATCH_A_NO)}/initial-revisions",
        {"base_revision": 0, "photos": v2["photos"]})
    check("路径用批号定位批次且版号过期 -> 409",
          (st, bad_path.get("details", {}).get("batch_no"),
           bad_path.get("details", {}).get("current_revision")),
          (409, BATCH_A_NO, 3))
    st, meta4 = api.request("GET", "/api/meta")
    check("批号路径的失败请求不推进 data_version（仍=14）",
          meta4["data_version"], 14)

    # ---- 12. OpenAPI 覆盖新路径 --------------------------------------------
    st, spec = api.request("GET", "/openapi.json")
    paths = set(spec.get("paths", {}).keys())
    expected_paths = {
        "/api/batches", "/api/batches/{batch_ref}",
        "/api/batches/{batch_id}/initial-revisions",
        "/api/initial-labels/reissue",
    }
    missing_paths = sorted(expected_paths - paths)
    if missing_paths:
        print(f"  [INFO] OpenAPI 缺少路径：{missing_paths}")
    check("OpenAPI 含补发相关新路径", not missing_paths, True)

    print(f"\n========================================")
    print(f"补发演示断言：{checks - len(failures)}/{checks} 通过")
    if failures:
        print("失败项：")
        for f in failures:
            print(" -", f)
        return 1
    print("补发/撤回全流程断言全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
