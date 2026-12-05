#!/usr/bin/env bash
# 裂缝复盘接口 · 补发初审版号 + 撤回 可试跑 curl 序列（不依赖 jq；用 python3 美化/取 id）
# 用法： bash examples/reissue_curl.sh [BASE_URL]
#
# 它会：重置演示库 -> 导入原批 A(第0版) 与同点对照批 B -> 补发前人工更正
#       （含同值更正）-> 查询现行版号 -> 提交第 1 版补发（整批 6 张）->
#       查看保留/跟随结果与统计 -> 补发后更正并撤回（回到新初审）->
#       演示 重号/缺号/混入其他批/版号过期 四类整批退回 ->
#       交错更正后受理第 2 版 -> 撤回一张被保留的更正（回到第 2 版新初审）。
set -euo pipefail

BASE_URL="${1:-${BASE_URL:-http://127.0.0.1:8000}}"
SEG="R-SEG-01"
BATCH_NO_A="RA-BATCH-001"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

pp() {
  if command -v python3 >/dev/null 2>&1; then
    python3 -m json.tool --no-ensure-ascii 2>/dev/null || cat
  else
    cat
  fi
}

# 从 /api/batches 响应里按批号取数字 id（导入批号）
batch_id() {
  curl -fsS "$BASE_URL/api/batches" \
    | python3 -c 'import sys,json; b=json.load(sys.stdin)["batches"]; print(next(x["id"] for x in b if x["batch_no"] == sys.argv[1]))' "$BATCH_NO_A"
}

echo "==> 0. 健康检查: $BASE_URL/health"
curl -fsS "$BASE_URL/health" | pp

echo; echo "==> 1. 清空旧演示数据（便于重复试跑）"
curl -fsS -X POST "$BASE_URL/api/admin/reset" | pp

echo; echo "==> 2. 导入原批 A（reissue_batch.json，6 张；初审=第 0 版）"
curl -fsS -X POST "$BASE_URL/api/import" \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary @"$HERE/reissue_batch.json" | pp

echo; echo "==> 2b. 导入同点对照批 B（RB1 与 A 的 RA1/RA2 同在 P1；RB2 独占 P6）"
curl -fsS -X POST "$BASE_URL/api/import" \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary @"$HERE/reissue_other_batch.json" | pp

echo; echo "==> 3. 批次查询：给出现行初审版号（A 应为 initial_revision=0）"
curl -fsS "$BASE_URL/api/batches" | pp
ID_A="$(batch_id)"
echo "   解析到批 A 数字 id = $ID_A（也可直接用批号 $BATCH_NO_A 查详情）"

echo; echo "==> 4. 补发前的人工更正：RA3 改无、RA4 同值改无（同值更正也算改标流水）、RA5 改有"
curl -fsS -X POST "$BASE_URL/api/labels/correct" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{
    "note": "补发前人工更正（保留策略依据）",
    "items": [
      {"photo_code": "RA3", "label": "无裂缝"},
      {"photo_code": "RA4", "label": "无裂缝"},
      {"photo_code": "RA5", "label": "有裂缝"}
    ]
  }' | pp

echo; echo "==> 5. 批次详情：每张照片的第0版初审值 / 现行初审 / 现行标签 / 最近改标"
curl -fsS "$BASE_URL/api/batches/$BATCH_NO_A" | pp

echo; echo "==> 6. 【补发 API】凭批号路径 + 所见版号 base_revision=0 提交全批新标签（reissue_v1.json）"
echo "    POST /api/batches/$ID_A/initial-revisions"
curl -fsS -X POST "$BASE_URL/api/batches/$ID_A/initial-revisions" \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary @"$HERE/reissue_v1.json" | pp

echo; echo "==> 7. 再查批次：现行初审版号应为 1，版次历史含 v0(import)/v1(reissue)"
curl -fsS "$BASE_URL/api/batches/$BATCH_NO_A" | pp

echo; echo "==> 8. 补发后复盘统计（R-SEG-01）：四格应约为 [3,2,5,4]，6 点全纳入"
curl -fsS --get "$BASE_URL/api/review/statistics" \
  --data-urlencode "segment=$SEG" | pp

echo; echo "==> 9. 补发后对 RA1 再更正为有裂缝，随后撤回 -> 应回到【新初审 v1=无裂缝】"
curl -fsS -X POST "$BASE_URL/api/labels/correct" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{"items":[{"photo_code":"RA1","label":"有裂缝"}],"note":"补发后临时更正"}' | pp
curl -fsS -X POST "$BASE_URL/api/labels/withdraw" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{"photo_codes":["RA1"],"note":"撤回 RA1：应恢复为补发后的新初审"}' | pp

echo; echo "==> 10. 失败示范（当前现行版号=1；以下均整批退回，版号/统计照旧）"
echo "--- 10a. 重号：RA1 在列表中出现两次 -> 400 duplicate_photo_codes"
set +e
curl -sS -X POST "$BASE_URL/api/batches/$ID_A/initial-revisions" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{"base_revision":1,"photos":[
        {"photo_code":"RA1","initial_label":"无裂缝"},
        {"photo_code":"RA1","initial_label":"有裂缝"}]}' \
  -w '\nHTTP_STATUS=%{http_code}\n'
echo "--- 10b. 缺号：漏掉 RA3 -> 400 missing_photo_codes=[RA3]"
curl -sS -X POST "$BASE_URL/api/batches/$ID_A/initial-revisions" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{"base_revision":1,"photos":[
        {"photo_code":"RA1","initial_label":"无裂缝"},
        {"photo_code":"RA2","initial_label":"无裂缝"},
        {"photo_code":"RA4","initial_label":"有裂缝"},
        {"photo_code":"RA5","initial_label":"无裂缝"},
        {"photo_code":"RA6","initial_label":"无裂缝"}]}' \
  -w '\nHTTP_STATUS=%{http_code}\n'
echo "--- 10c. 混入其他批照片 RB1（属于 RB-BATCH-002）-> 400 foreign_photo_codes=[RB1]"
curl -sS -X POST "$BASE_URL/api/batches/$ID_A/initial-revisions" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{"base_revision":1,"photos":[
        {"photo_code":"RA1","initial_label":"无裂缝"},
        {"photo_code":"RA2","initial_label":"无裂缝"},
        {"photo_code":"RA3","initial_label":"无裂缝"},
        {"photo_code":"RA4","initial_label":"有裂缝"},
        {"photo_code":"RA5","initial_label":"无裂缝"},
        {"photo_code":"RA6","initial_label":"无裂缝"},
        {"photo_code":"RB1","initial_label":"无裂缝"}]}' \
  -w '\nHTTP_STATUS=%{http_code}\n'
echo "--- 10d. 版号过期：仍报 base_revision=0（现行已是 1）-> 409 initial_revision_stale"
curl -sS -X POST "$BASE_URL/api/batches/$ID_A/initial-revisions" \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary @"$HERE/reissue_v1.json" \
  -w '\nHTTP_STATUS=%{http_code}\n'
set -e

echo; echo "==> 11. 补发与改标交错：先更正 RA2 为有裂缝（最近改标=correct）"
curl -fsS -X POST "$BASE_URL/api/labels/correct" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{"items":[{"photo_code":"RA2","label":"有裂缝"}],"note":"v2 受理前的交错更正"}' | pp

echo; echo "==> 12. 受理第 2 版补发（reissue_v2.json，base_revision=1）：RA2 保留现行有，其余按规则"
curl -fsS -X POST "$BASE_URL/api/batches/$ID_A/initial-revisions" \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary @"$HERE/reissue_v2.json" | pp

echo; echo "==> 13. 撤回 RA4 的更正 -> 回到第 2 版新初审（有裂缝）"
curl -fsS -X POST "$BASE_URL/api/labels/withdraw" \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{"photo_codes":["RA4"],"note":"撤回 RA4 同值更正，回到 v2 新初审"}' | pp

echo; echo "==> 14. 最终统计与批次版号（A 现行版号=2；四格约 [1,0,2,1]）"
curl -fsS --get "$BASE_URL/api/review/statistics" \
  --data-urlencode "segment=$SEG" | pp
curl -fsS "$BASE_URL/api/batches" | pp

echo; echo "完成。也可运行带 124 条断言的零依赖演示："
echo "  python3 examples/reissue_demo.py --base-url $BASE_URL"
echo "或在 Compose 里： docker compose run --rm reissue-seed"
echo "交互式文档： $BASE_URL/docs"
