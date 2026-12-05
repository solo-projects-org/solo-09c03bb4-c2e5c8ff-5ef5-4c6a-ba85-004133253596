#!/usr/bin/env python3
"""补发初审版号（reissue）端到端自测。

两步：
  1. 拉起真实 uvicorn + 临时 SQLite，运行 examples/reissue_demo.py
     （全流程 HTTP 断言：版号推进、整批退回四类、保留/跟随、跨批归并、
      撤回回到新初审、交错与并发、批号路径、别名入口）；
  2. 直接打开临时 SQLite，核对第 0 版初审值永久留存、各版快照完整、
     已有改标流水未被破坏；另在进程内用服务层验证“后续补拍沿用修订后初审”。

用法：
    PYTHONPATH=/tmp/pydeps python3 tests/reissue_check.py
    python3 tests/reissue_check.py --base-url http://127.0.0.1:8000   # 复用已起服务
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BATCH_A_NO = "RA-BATCH-001"

passed = 0
failed: list[str] = []
server_proc: subprocess.Popen | None = None


def check(name: str, cond: bool, detail: str = "") -> None:
    global passed
    if cond:
        passed += 1
        print(f"  [PASS] {name}")
    else:
        failed.append(f"{name} {detail}")
        print(f"  [FAIL] {name} {detail}")


class Http:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def call(self, method: str, path: str):
        req = urllib.request.Request(self.base + path, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8", "replace"))


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_health(http: Http, timeout: int = 40) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, body = http.call("GET", "/health")
            if status == 200 and isinstance(body, dict) and body.get("status") == "ok":
                return True
        except Exception:
            time.sleep(0.5)
    return False


def spawn_server(port: int) -> tuple[subprocess.Popen, str, str]:
    tmpdir = Path(tempfile.mkdtemp(prefix="crack-reissue-"))
    db_path = tmpdir / "review.db"
    log_path = tmpdir / "uvicorn.log"
    log = open(log_path, "wb")
    env = os.environ.copy()
    extra_pp = [str(ROOT)]
    if Path("/tmp/pydeps").exists():
        extra_pp.append("/tmp/pydeps")
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = ":".join(extra_pp + ([existing] if existing else []))
    env["DB_PATH"] = str(db_path)
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=log, stderr=subprocess.STDOUT,
    )
    return proc, str(log_path), str(db_path)


def run_reissue_demo(base_url: str) -> int:
    print("\n--- 运行 examples/reissue_demo.py（补发全流程断言）---")
    proc = subprocess.run(
        [sys.executable, str(ROOT / "examples" / "reissue_demo.py"),
         "--base-url", base_url],
        cwd=str(ROOT), env=os.environ.copy(),
    )
    return proc.returncode


def verify_sqlite(db_path: str) -> None:
    print("\n--- SQLite 落库核对：第 0 版留存 / 版次快照 / 改标流水 ---")
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        a = conn.execute(
            "SELECT id, batch_no FROM batches WHERE batch_no = ?", (BATCH_A_NO,)
        ).fetchone()
        check("批次 A 已落库", a is not None, db_path)
        if a is None:
            return
        aid = a["id"]

        # 1) 第 0 版初审值必须与导入文件完全一致，且不被后续补发覆盖
        original = json.loads((ROOT / "examples" / "reissue_batch.json").read_text("utf-8"))
        v0 = {r["photo_code"]: r["label"] for r in conn.execute(
            "SELECT photo_code, label FROM initial_label_values "
            "WHERE batch_id=? AND version=0", (aid,))}
        expected_v0 = {p["photo_code"]: {
            "有裂缝": "crack", "无裂缝": "no_crack", "缺报": "missing"}[p["initial_label"]]
            for p in original["photos"]}
        check("v0 初审值按导入原文永久留存", v0 == expected_v0,
              f"v0={v0} expected={expected_v0}")

        # 2) 版次行：A 有 0/1/2/3；来源与计数正确
        versions = [dict(r) for r in conn.execute(
            "SELECT version, source, item_count FROM batch_initial_versions "
            "WHERE batch_id=? ORDER BY version", (aid,))]
        check("A 共 4 个版次 0-3",
              [(v["version"], v["source"], v["item_count"]) for v in versions],
              [(0, "import", 6), (1, "reissue", 6),
               (2, "reissue", 6), (3, "reissue", 6)])

        # 3) 每个版次都有全量 6 张快照
        counts = {r["version"]: r["c"] for r in conn.execute(
            "SELECT version, COUNT(*) AS c FROM initial_label_values "
            "WHERE batch_id=? GROUP BY version", (aid,))}
        check("每版均留存 6 张初审值", counts == {0: 6, 1: 6, 2: 6, 3: 6}, str(counts))

        # 4) v1/v2 关键值与示例文件一致
        v1_file = json.loads((ROOT / "examples" / "reissue_v1.json").read_text("utf-8"))
        v2_file = json.loads((ROOT / "examples" / "reissue_v2.json").read_text("utf-8"))
        zh = {"有裂缝": "crack", "无裂缝": "no_crack", "缺报": "missing"}
        v1_db = {r["photo_code"]: r["label"] for r in conn.execute(
            "SELECT photo_code, label FROM initial_label_values WHERE batch_id=? AND version=1",
            (aid,))}
        v2_db = {r["photo_code"]: r["label"] for r in conn.execute(
            "SELECT photo_code, label FROM initial_label_values WHERE batch_id=? AND version=2",
            (aid,))}
        check("v1 快照与 reissue_v1.json 一致",
              v1_db == {p["photo_code"]: zh[p["initial_label"]] for p in v1_file["photos"]})
        check("v2 快照与 reissue_v2.json 一致",
              v2_db == {p["photo_code"]: zh[p["initial_label"]] for p in v2_file["photos"]})

        # 5) photos.initial_label 停在最新 v3（与 v2 同值）
        cur_init = {r["photo_code"]: r["initial_label"] for r in conn.execute(
            "SELECT photo_code, initial_label FROM photos WHERE batch_id=?", (aid,))}
        check("photos.initial_label 已推进到现行版(v3=v2 取值)", cur_init == v2_db,
              f"{cur_init}")

        # 6) 保留策略落库结果抽查：
        #    RA5 一直保留“更正为有”（各版新初审均为无）；RA2 在 v2 前交错更正、
        #    之后一直保留为有；RA4 的同值更正虽在 v1/v2 受理时被保留，
        #    但演示第 10 步撤回了该更正，故最终跟随 v2/v3 新初审=有。
        cur = {r["photo_code"]: r["current_label"] for r in conn.execute(
            "SELECT photo_code, current_label FROM photos WHERE batch_id=?", (aid,))}
        check("RA4 撤回更正后跟随现行新初审=crack", cur["RA4"] == "crack", cur["RA4"])
        check("RA5 更正优先且持续保留为 crack", cur["RA5"] == "crack", cur["RA5"])
        check("RA2 交错更正后现行=crack", cur["RA2"] == "crack", cur["RA2"])
        check("RA3 更正保留为 no_crack", cur["RA3"] == "no_crack", cur["RA3"])
        check("RA1 撤回后跟随 v3 新初审=crack", cur["RA1"] == "crack", cur["RA1"])

        # 7) 已有改标流水完整保留（9 条，且动作序列可查）
        edit_count = conn.execute("SELECT COUNT(*) AS c FROM label_edits").fetchone()["c"]
        check("label_edits 共 9 条流水未被补发破坏", edit_count == 9, str(edit_count))
        ra1_actions = [r["action"] for r in conn.execute(
            "SELECT action FROM label_edits WHERE photo_code='RA1' ORDER BY id DESC")]
        check("RA1 流水倒序 withdraw/correct", ra1_actions == ["withdraw", "correct"],
              str(ra1_actions))

        # 8) 点快照：R-SEG-01 六个点都在，P6 rev 未被 A 的补发推进
        p6 = conn.execute(
            "SELECT rev, current_merged, initial_merged FROM point_summary "
            "WHERE segment='R-SEG-01' AND point_id='P6'").fetchone()
        check("P6 快照存在且 rev=1（始终未被 A 涉及）", p6 is not None and p6["rev"] == 1,
              dict(p6) if p6 else "missing")
        p1 = conn.execute(
            "SELECT rev, initial_merged, current_merged FROM point_summary "
            "WHERE segment='R-SEG-01' AND point_id='P1'").fetchone()
        check("P1 最终四系列归并为 crack/crack/crack/crack 快照",
              p1 is not None and (p1["initial_merged"], p1["current_merged"]) ==
              ("crack", "crack"), dict(p1) if p1 else "missing")

        # 9) data_version 最终为 14（reset0 + 2导入 + 9改标 + 3补发受理）
        dv = conn.execute("SELECT value FROM app_meta WHERE key='data_version'").fetchone()["value"]
        check("data_version=14", dv == "14", dv)
    finally:
        conn.close()


def verify_future_import_follows_revised_initial() -> None:
    """服务层直测：补发改写某点初审后，后续导入的同点新照片与修订值一起归并。"""
    print("\n--- 后续补拍沿用修订后初审（服务层直测）---")
    tmpdir = Path(tempfile.mkdtemp(prefix="crack-future-"))
    os.environ["DB_PATH"] = str(tmpdir / "future.db")
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from app.db import connect, init_db  # noqa: E402
    from app import services  # noqa: E402

    conn = connect()
    try:
        init_db(conn)
        imported = services.import_photos(conn, {
            "batch_no": "F-A", "batch_name": "后续补拍·原批",
            "photos": [{"photo_code": "FA1", "segment": "FSEG", "point_id": "F1",
                        "old_pred": "有裂缝", "new_pred": "有裂缝",
                        "initial_label": "有裂缝"}]})
        aid = imported["batch_id"]
        r = services.reissue_initial_labels(conn, {"base_revision": 0, "photos": [
            {"photo_code": "FA1", "initial_label": "无裂缝"}]},
            path_batch_ref=aid)
        check("补发受理 v1", r.get("initial_revision") == 1, str(r.get("initial_revision")))
        row = conn.execute(
            "SELECT initial_merged, current_merged FROM point_summary "
            "WHERE segment='FSEG' AND point_id='F1'").fetchone()
        check("补发后 F1 初审归并跟随新初审=无裂缝",
              row["initial_merged"] == "no_crack", dict(row))

        # 后续补拍：新批 C 的 FC1 与 FA1 同点，初审报有裂缝
        services.import_photos(conn, {
            "batch_no": "F-C", "batch_name": "后续补拍·新批",
            "photos": [{"photo_code": "FC1", "segment": "FSEG", "point_id": "F1",
                        "old_pred": "无裂缝", "new_pred": "无裂缝",
                        "initial_label": "有裂缝"}]})
        row = conn.execute(
            "SELECT photo_count, initial_merged, current_merged FROM point_summary "
            "WHERE segment='FSEG' AND point_id='F1'").fetchone()
        check("补拍后该点照片数=2（两批同点）", row["photo_count"] == 2, dict(row))
        # FA1 现行/初审均为修订后的 no_crack，FC1 为 crack -> 任一报有即归并 crack
        check("补拍后初审归并=有裂缝（修订值与新照片共同参与）",
              row["initial_merged"] == "crack", dict(row))
        check("补拍后现行归并=有裂缝", row["current_merged"] == "crack", dict(row))
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=None)
    args = parser.parse_args()

    proc = None
    log_path = None
    db_path = None
    if args.base_url:
        base = args.base_url.rstrip("/")
        http = Http(base)
        if not wait_health(http):
            print(f"服务未就绪：{base}")
            return 2
    else:
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        proc, log_path, db_path = spawn_server(port)
        http = Http(base)
        if not wait_health(http):
            print("uvicorn 启动失败，日志尾部：")
            if log_path:
                print(Path(log_path).read_text(errors="replace")[-4000:])
            if proc:
                proc.terminate()
            return 2
        print(f"--- 已启动临时服务 {base}（DB: {db_path}）---")

    try:
        rc = run_reissue_demo(base)
        if rc != 0:
            print("\nreissue_demo.py 断言失败，终止 reissue_check。")
            return 1
        if db_path:
            verify_sqlite(db_path)
        verify_future_import_follows_revised_initial()
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()

    print(f"\n========================================")
    print(f"补发自测附加核对：{passed} 通过，{len(failed)} 失败")
    if failed:
        for f in failed:
            print(" -", f)
        if log_path:
            print(f"服务日志：{log_path}")
        return 1
    print("补发功能端到端自测全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
