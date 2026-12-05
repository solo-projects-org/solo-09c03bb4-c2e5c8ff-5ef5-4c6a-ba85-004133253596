# 裂缝巡检复盘接口（FastAPI + SQLite + Docker Compose）

质检员要回答的问题：**裂缝误判数的变化，有多少来自“换模型”，有多少来自“改标”？**
本服务把一批照片的编号、路段、点位、新旧两版预测和初审标签导入 SQLite，
按巡检点归并后，在同一份“四项均非未知”的点集上交叉计算
`2 版预测 × 2 套标签 = 4 个误判数`，并给出**先换模型**与**先改标**两种顺序下
每一步的差值与平均归因。同一巡检点拍了多张照片，只计一次。

**补发初审版号（本次新增）**：承包方补发某导入批次的一批新初审标签后，质检员要按
**新初审**复盘，同时**保留已做的人工更正**。新增补发 API：凭**导入批号**与
**所见初审版号**提交该批**全部照片**的新标签；原批记为**第 0 版**，批次查询返回
**现行初审版号**，每次受理加一。缺号、重号、混入其他批照片或版号过期时整批退回
（标签、版号、统计照旧）。受理时，最近一次改标是“更正”的照片保留现行标签
（**同值更正也算**），其余照片跟随新初审；之后撤回更正也回到**新初审**。
导入时保存的第 0 版初审值与已有改标流水永久留存；只重算该批涉及的点，
同点其他批照片照常参与归并；补发与改标交错按提交先后生效。
可直接试跑：`bash examples/reissue_curl.sh`（或 `python3 examples/reissue_demo.py`，
Docker 下 `docker compose run --rm reissue-seed`）。

---

## 1. 统计口径（严格对应需求）

### 1.1 取值与按点归并

每张照片的 `old_pred` / `new_pred` / `initial_label` 以及改标后的 `current_label`
取值为三选一（接口同时接受中文与英文码）：

| 含义 | 规范码 | 可接受写法 |
|---|---|---|
| 有裂缝 | `crack` | `有裂缝` / `有` / `crack` / `yes` / `1` |
| 无裂缝 | `no_crack` | `无裂缝` / `无` / `no_crack` / `no` / `0` |
| 缺报 | `missing` | `缺报` / `未报` / `missing` / `n/a` |

四个系列（旧预测、新预测、初审标签、现行标签）**各自**按 `(路段, 点位)` 归并：

- 任一张照片为 `crack` → 点归并为 **有裂缝**（有一张报有就算有）；
- 所有照片均为 `no_crack` → 点归并为 **无裂缝**（张张报无才算无）；
- 其余情况（含 `缺报` 混合、全缺报）→ **未知 `unknown`**。

### 1.2 纳入集合与误判矩阵

按路段查询时，只保留**四项归并结果都不是未知**（即都是 `crack/no_crack`）的点；
四个交叉单元格共用这同一份纳入点集，因此路径差值严格首尾相接。

- 误判数 = 预测与标签判定不一致的点数（`crack ↔ no_crack`）。
- 响应同时给出混淆拆分：`false_crack`（标签无、预测有＝误报裂缝）与
  `missed_crack`（标签有、预测无＝漏判裂缝）。

四个角点：

| 记号 | 交叉 | 含义 |
|---|---|---|
| `E00` | `old_vs_initial` | 旧模型 × 初审标签（原始基线） |
| `E10` | `new_vs_initial` | 新模型 × 初审标签 |
| `E01` | `old_vs_current` | 旧模型 × 现行标签 |
| `E11` | `new_vs_current` | 新模型 × 现行标签（最终状态） |

### 1.3 两种顺序的分步差值

- **先换模型**：`E00 → E10`（换模型，差值 `E10-E00`）→ `E11`（改标，差值 `E11-E10`）
- **先改标**：`E00 → E01`（改标，差值 `E01-E00`）→ `E11`（换模型，差值 `E11-E01`）

两条路径的步差之和都等于总变化 `E11 - E00`。由于交互效应存在，两种顺序的
单步归因可能不同；响应额外给出对两种顺序取平均的归因（Shapley 式）：

```
换模型平均效应 = ((E10-E00) + (E11-E01)) / 2
改标平均效应   = ((E01-E00) + (E11-E10)) / 2
两者之和恒等于 E11 - E00
```

### 1.4 数据一致性与增量维护

- `photos` 存照片明细；`point_summary` 存每个点四个系列的归并快照（含 `rev`）。
- **统计查询只读 `point_summary` + `app_meta`，不重扫照片明细**
  （响应里 `computed_from="point_summary"`、`read_tables` 可核对）。
- 导入在一个事务内写明细并重建涉及点的快照；
  成批更正/撤回在**单个 `BEGIN IMMEDIATE` 事务**内完成校验、更新、审计与快照重算，
  任一步失败整体回滚——**标签和统计都照旧**，`data_version` 不推进。
- 改标只重算批次涉及的 `(路段, 点位)` 的 `current_merged`（`rev+1`），
  未涉及点位的快照与 `rev` 不变（E2E 有专门断言）。
- 每次统计请求在一个只读事务中读取快照与版本号，保证一次查询看到同一份已提交数据。

> 撤回语义：`POST /api/labels/withdraw` 表示**撤回更正**，把这些照片的现行标签
> 恢复为**当前现行初审版**的标签（未发生过补发时就是导入时的初审值；补发后则是
> 最新一版新初审，见 1.5）。审计表保留 `correct/withdraw` 历史。
> 若要把某张照片直接置为“缺报”，用 `POST /api/labels/correct` 传 `"label":"缺报"`。

### 1.5 补发初审版号：按新初审复盘，同时保留人工更正

#### 版号与留存

- 每个导入批次有一条初审版号轴：**导入原批 = 第 0 版**（`batch_initial_versions`
  中 `source='import'`）；承包方每次补发被受理，版号 **+1**（`source='reissue'`）。
- 每个版号都在 `initial_label_values` 中保存**该批全部照片**的初审标签快照；
  **第 0 版就是导入时保存的初审值，之后补发也不覆盖**。
- `photos.initial_label` 始终指向**现行初审版**的取值，因此既有统计口径
  （E00/E10 的“初审标签”系列、按点归并、纳入集合）自动按新初审计算；
  `photos.current_label` 是质检员的现行标签。
- 已有 `label_edits` / `label_edit_batches` 改标流水原样保留，补发不写入、不修改
  改标流水；补发的版次与每版取值由两张新表独立审计。
- 批次查询 `GET /api/batches`、`GET /api/batches/{batch_ref}` 与 `GET /api/meta`
  的批次清单都返回 `initial_revision`（现行初审版号）和版次历史。
  `batch_ref` 可以是数字批次 id、导入批号 `batch_no`（导入时可用 `batch_no`
  指定，缺省生成 `B000001` 形式）或批次名称。

#### 补发请求与整批退回

`POST /api/batches/{batch_id}/initial-revisions`（另有别名入口
`POST /api/initial-labels/reissue`，批次定位放在 body）：

```json
{
  "base_revision": 0,
  "note": "承包方补发第 1 版初审标签",
  "photos": [
    {"photo_code": "RA1", "initial_label": "无裂缝"},
    {"photo_code": "RA2", "initial_label": "无裂缝"}
  ]
}
```

- `base_revision` 是提交者**所见的现行版号**（原批为 0）；标签键也接受
  `label` / `new_initial_label`，照片号键接受 `code`；列表也兼容
  `{"labels": {"RA1": "crack"}}` 字典形式；版号字段兼容
  `seen_revision / seen_version / expected_revision / base_version / revision / version`。
- 请求必须**恰好覆盖目标批次的全部照片**。以下任一情况在单个
  `BEGIN IMMEDIATE` 事务内整批退回，**标签、版号、`data_version`、统计全部照旧**：

  | 情形 | HTTP | details 关键字段 |
  |---|---|---|
  | 列表内照片号重复（重号） | 400 | `duplicate_photo_codes`、`errors` |
  | 漏掉该批部分照片（缺号） | 400 | `missing_photo_codes` |
  | 提交了 photos 表中不存在的编号 | 400 | `unknown_photo_codes` |
  | 编号属于**其他导入批**（混入其他批照片） | 400 | `foreign_photo_codes` |
  | 标签取值非法 / 编号为空 / 列表为空 | 400 | `errors` |
  | 缺少所见版号 | 400 | `missing_field=base_revision` |
  | **版号过期**（`base_revision != 服务端现行版号`，含并发下输家） | **409** | `reason=initial_revision_stale`、`base_revision`、`current_revision` |
  | 批次不存在 | 404 | — |

  失败不留版次行、不写改标流水、不推进 `data_version`、不重算快照。

#### 受理后的标签落点（保留人工更正）

对该批每张照片，按 `label_edits` 中**自增 id 最大的最近一条流水**判定：

- 最近一次改标动作是 **`correct`（更正）** → **保留现行标签不变**。
  即使这次更正是**同值更正**（`before == after`，响应里 `changed=false`），
  它仍是一条 correct 流水，照样构成“人工更正锚点”。
- 最近一次是 **`withdraw`（撤回）**，或该照片**从无改标流水** →
  现行标签**跟随本次新初审**（`current_label = 新初审值`）。
- 补发之后再调用 `/api/labels/withdraw` 撤回某照片的更正时，恢复的是
  `photos.initial_label`，即**最新一版新初审**（不再是第 0 版旧值）。

#### 归并范围、并发与统计可见性

- 补发只重算**该批照片涉及的 `(路段, 点位)`** 的点快照（四列全量重算、
  `rev+1`）；未涉及点的快照与 `rev` 不变。
- 重算通过 `photos` 明细按点归并，**同点其他批的照片照常参与**
  （例如批 A 与批 B 的照片同在 P1，补发 A 后 P1 的初审/现行归并同时包含
  两批照片）；后续补拍（新导入的照片/批次）自然沿用修订后的初审，因为
  `photos.initial_label` 已是现行版、归并扫描全点明细。
- 所有写操作串行化在 `BEGIN IMMEDIATE` + `busy_timeout` 上：补发与改标交错时
  按**提交先后**生效——补发事务内读到的最近改标流水包含此前已提交的更正；
  两个携带同一旧版号的并发补发只有一个受理（版号 +1），另一个得到 409。
- 统计请求在只读事务中读 `point_summary` + `app_meta`，只看到**完整提交**的
  结果；补发事务未提交时统计与版号都不变化。

---

## 2. 用 Docker Compose 启动（推荐）

```bash
# 在仓库根目录 /workspace
docker compose up --build -d          # 构建并后台启动 api（端口 8000，SQLite 卷 review-data）
docker compose ps                      # 健康检查通过后 api 为 healthy
curl -s http://localhost:8000/health   # {"status":"ok",...}
```

然后任选一种方式试跑（请求文件见 `examples/`）：

```bash
# 方式 A：curl 序列（会导入样例、更正 4 张、撤回 1 张、打印全部统计，含失败示范）
bash examples/curl_demo.sh http://localhost:8000

# 方式 B：零依赖 Python 演示客户端（标准库，内含 41 条口径断言）
python3 examples/demo.py --base-url http://localhost:8000

# 方式 C：在 Compose 里跑一次性 demo-seed 容器（自动等 api 健康）
docker compose run --rm demo-seed
# 或：docker compose --profile demo up --build

# 方式 D：浏览器打开交互式文档
#   http://localhost:8000/docs
# 或用 VS Code / JetBrains 打开 examples/requests.http 逐段发送
```

补发初审版号的试跑（新增功能，独立场景，自带 124 条断言）：

```bash
# 方式 E：curl 序列（导入 A/B 两批 -> 补发前更正 -> 查询版号 ->
#         提交 v1 补发 -> 补发后更正/撤回回到新初审 -> 四类整批退回示范 ->
#         交错后受理 v2 -> 撤回 -> 最终统计）
bash examples/reissue_curl.sh http://localhost:8000

# 方式 F：零依赖 Python 演示客户端（124 条断言，含并发补发与 SQLite 落库核对由
#         tests/reissue_check.py 追加）
python3 examples/reissue_demo.py --base-url http://localhost:8000

# 方式 G：在 Compose 里跑一次性 reissue-seed 容器（自动等 api 健康）
docker compose run --rm reissue-seed
# 或： docker compose --profile reissue up --build
# 注意：reissue-seed 与原 demo-seed 分属不同 profile，两个演示开头都会 reset，
# 不要用 --profile demo 同时拉起两者。
```

补发场景使用 `examples/reissue_batch.json`（原批 A，批号 `RA-BATCH-001`，
6 张/5 点）、`examples/reissue_other_batch.json`（同点对照批 B，2 张）、
`examples/reissue_v1.json` / `reissue_v2.json`（补发请求体）。脚本开头会
reset，可反复试跑。手工最小请求：

```bash
# 1) 查现行版号（原批导入后 initial_revision=0；id 也可直接用批号）
curl -s http://localhost:8000/api/batches | python3 -m json.tool
# 2) 提交补发（必须覆盖该批全部照片，并带上所见版号）
curl -X POST http://localhost:8000/api/batches/1/initial-revisions \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary @examples/reissue_v1.json | python3 -m json.tool
# 3) 补发后撤回一张照片的更正：现行标签回到“最新新初审”
curl -X POST http://localhost:8000/api/labels/withdraw \
  -H 'Content-Type: application/json' \
  -d '{"photo_codes":["RA1"],"note":"撤回后回到新初审"}' | python3 -m json.tool
```

停止与清理：

```bash
docker compose down              # 停服务，保留数据卷
docker compose down -v           # 同时删除 SQLite 数据卷（恢复全新）
```

---

## 3. 本地直接运行（不用 Docker）

要求 Python 3.11+（代码用 `from __future__ import annotations`，3.10+ 即可）：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export DB_PATH=./data/review.db   # 可不设，默认就是仓库 data/review.db
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 另一个终端：
python3 examples/demo.py            # 原始改标/撤回流程（41 条断言）
python3 examples/reissue_demo.py    # 补发初审版号全流程（124 条断言）
```

---

## 4. API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 |
| GET | `/` | 服务信息与端点清单 |
| GET | `/docs` | FastAPI 交互式文档（Swagger UI） |
| GET | `/api/meta` | 数据集规模、`data_version`、批次清单（含 `batch_no` 与 `initial_revision`） |
| GET | `/api/batches` | **批次查询**：批号、照片/点数、**现行初审版号**与版次历史 |
| GET | `/api/batches/{batch_ref}` | 单批详情：版次、每照片第 0 版初审值/现行初审/现行标签/最近改标 |
| POST | `/api/import` | 导入一批照片（整批校验、整批事务；编号重复→409；可带 `batch_no`） |
| POST | `/api/batches/{batch_id}/initial-revisions` | **补发新初审标签（规范路径）**：凭批号 id + `base_revision` 提交全批新标签 |
| POST | `/api/initial-labels/reissue` | **补发别名入口**：批次（`batch_id/batch_no/batch_name`）与版号放在 body |
| POST | `/api/labels/correct` | 按照片号成批更正现行标签（两种 body 形式） |
| POST | `/api/labels/withdraw` | 按照片号成批撤回更正（恢复**现行初审版**标签） |
| GET | `/api/labels/edits?photo_code=&limit=` | 改标审计历史 |
| GET | `/api/segments` | 路段清单（照片/点数、纳入/排除、四格误判数、总差值） |
| GET | `/api/review/statistics?segment=...` | **核心复盘统计**；省略 `segment` 返回全部路段+分段明细 |
| GET | `/api/review/points?segment=...&eligible_only=false` | 点位级归并/纳入/交叉误判明细 |
| POST | `/api/admin/reset` | 清空数据（仅演示/自测重复跑用） |

### 4.1 导入

```bash
curl -X POST http://localhost:8000/api/import \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary @examples/sample_photos.json
```

请求体：

```json
{
  "batch_name": "裂缝复盘样例批次",
  "photos": [
    {"photo_code": "P001", "segment": "G108-K12-K18", "point_id": "A1",
     "old_pred": "有裂缝", "new_pred": "有裂缝", "initial_label": "有裂缝"}
  ]
}
```

### 4.2 成批更正（两种形式）

```bash
# 逐照片指定标签（标签可用中文）
curl -X POST http://localhost:8000/api/labels/correct \
  -H 'Content-Type: application/json; charset=utf-8' \
  -d '{"note":"复检更正","items":[
        {"photo_code":"P005","label":"无裂缝"},
        {"photo_code":"P006","label":"有裂缝"}]}'

# 一批照片统一改成同一标签（英文码亦可）
curl -X POST http://localhost:8000/api/labels/correct \
  -H 'Content-Type: application/json' \
  -d '{"photo_codes":["P001","P002"],"label":"no_crack"}'
```

响应含 `edit_batch_id`、每条 `before/after`、`recomputed_points`（只含被涉及点）
与推进后的 `data_version`。

### 4.3 撤回

```bash
curl -X POST http://localhost:8000/api/labels/withdraw \
  -H 'Content-Type: application/json' \
  -d '{"photo_codes":["P008"],"note":"撤回该照片的更正"}'
```

### 4.4 查询复盘统计

```bash
curl --get 'http://localhost:8000/api/review/statistics' \
  --data-urlencode 'segment=G108-K12-K18' | python3 -m json.tool
```

关键字段：`point_counts{total,included,excluded}`、`exclusion_breakdown`、
`error_matrix`（四个单元格的 `misjudged/false_crack/missed_crack/confusion/accuracy`）、
`decomposition.order_model_first`、`decomposition.order_label_first`、
`decomposition.attribution`。

失败约定：编号不存在/取值非法/批次内重复 → `400`（`details` 给出问题编号或逐条错误）；
照片编号已存在、导入批号重复 → `409`；**补发所见版号过期（含并发输家）→ `409`**；
路段/批次无数据 → `404`；请求体形状错误 → FastAPI `422`。
所有写失败都不改变已提交数据。

### 4.5 补发初审版号

先查现行版号：

```bash
curl -s http://localhost:8000/api/batches | python3 -m json.tool
# batches[].initial_revision：原批导入后为 0；每次补发受理 +1
# batches[].initial_versions：[{version:0,source:"import"},{version:1,source:"reissue"},...]
```

提交补发（请求体必须包含该批**全部**照片；`base_revision` 填刚查到的现行版号）：

```bash
curl -X POST http://localhost:8000/api/batches/1/initial-revisions \
  -H 'Content-Type: application/json; charset=utf-8' \
  --data-binary @examples/reissue_v1.json
```

成功响应关键字段：

```json
{
  "accepted": true,
  "batch_id": 1, "batch_no": "RA-BATCH-001",
  "base_revision": 0, "initial_revision": 1,
  "photos_submitted": 6,
  "kept_photo_codes": ["RA3", "RA4", "RA5"],
  "followed_photo_codes": ["RA1", "RA2", "RA6"],
  "changes": [
    {"photo_code": "RA4",
     "import_initial_label": {"code": "no_crack", "label": "无裂缝"},
     "previous_initial_label": {"code": "no_crack", "label": "无裂缝"},
     "new_initial_label": {"code": "crack", "label": "有裂缝"},
     "current_before": {"code": "no_crack", "label": "无裂缝"},
     "current_after":  {"code": "no_crack", "label": "无裂缝"},
     "retained_manual_correction": true,
     "latest_edit_action": "correct",
     "decision": "keep_current_after_latest_correct"}
  ],
  "recomputed_points": [ {"segment": "R-SEG-01", "point_id": "P1", "rev": 3} ... ],
  "data_version": 8
}
```

`changes[].decision` 说明每张照片的落点：`keep_current_after_latest_correct`
（最近流水为更正，保留现行）、`follow_new_initial_after_withdraw`（最近为撤回，
跟随新初审）、`follow_new_initial_no_edit`（无流水，跟随新初审）。
退回示例（版号过期）：

```json
{"error":"所见初审版号 0 已过期（现行版号为 1）：整批退回，标签、版号与统计保持照旧",
 "status_code":409,
 "details":{"reason":"initial_revision_stale","base_revision":0,"current_revision":1}}
```

补发后撤回更正的请求与 4.3 相同；撤回恢复的是**现行初审版**标签，
因此在 v1 补发后撤回会回到 v1 新初审，在 v2 后撤回则回到 v2。

---

## 5. 样例数据给出的复盘结论（可直接复现）

`examples/sample_photos.json`：21 张照片、12 个点、2 个路段。
主路段 `G108-K12-K18` 有 9 个点，其中 **7 个四项均确定、纳入计算，2 个排除**
（A7 含 `无裂缝+缺报` 混合→四项全未知；A8 旧/新预测为缺报→未知；
A9 虽有一张缺报，但另一张报有裂缝，按规则归并有裂缝并纳入）。

演示动作：把 P005（A3）更正为无裂缝、P006（A4）更正为有裂缝、
P010（A6）更正为无裂缝、P008（A5）临时更正为有裂缝后又撤回。

主路段最终数字（与 `python3 examples/demo.py` 断言一致）：

| 交叉 | 误判数 |
|---|---|
| 旧模型 × 初审 `E00` | 2 |
| 新模型 × 初审 `E10` | 4 |
| 旧模型 × 现行 `E01` | 1 |
| 新模型 × 现行 `E11` | 1 |

总变化 `E11-E00 = -1`（误判净减少 1）：

- **先换模型**：2 →（换模型，**+2**）→ 4 →（改标，**-3**）→ 1
- **先改标**：2 →（改标，**-1**）→ 1 →（换模型，**0**）→ 1
- 平均归因：**换模型 `+1`**（在初审标签下 +2、在现行标签下 0），
  **改标 `-2`**（在旧模型下 -1、在新模型下 -3）。

另一路段 `G205-K03-K09`（3 点，纳入 2、排除 1）：四格为 `[0,1,0,1]`，
总变化 `+1`，说明按路段过滤是必要的、两段结论不同。

### 5.1 补发专项场景（`examples/reissue_*`，路段 `R-SEG-01`）

`reissue_demo.py` / `reissue_curl.sh` 使用两批数据：批 A `RA-BATCH-001`
（RA1–RA6，P1–P5）与批 B `RB-BATCH-002`（RB1 与 A 同在 P1、RB2 独占 P6）。
关键可复现数字（均由脚本断言）：

- 基线（v0，5 点纳入、P5 因初审缺报排除）：四格 `[1,2,1,2]`；
- 补发前人工更正 RA3/RA4（同值）/RA5 并更正后撤回 RA6：现行口径四格 `[1,2,3,2]`；
- 受理 v1（RA4/RA5 等“最近改标=correct”的照片保留现行，RA1/RA2/RA6 跟随新初审；
  P1 归并含批 B 的 RB1）：6 点全纳入，四格 **`[3,2,5,4]`**；
- 补发后更正并撤回 RA1 → 回到 v1 新初审“无裂缝”（而非第 0 版“有裂缝”）；
- 交错更正 RA2 后并发受理 v2（一个 200、一个 409）：四格 **`[1,0,3,2]`**；
- 撤回 RA4 的同值更正（回到 v2 新初审“有裂缝”）后最终四格 **`[1,0,2,1]`**；
- 别名入口受理 v3（标签同 v2）数字不变；未涉及点 P6 的 `rev` 全程为 1。

---

## 6. 目录结构

```
/workspace
├── app/
│   ├── main.py        # FastAPI 路由、异常处理、CORS、lifespan 建表
│   ├── config.py      # DB_PATH 等配置（环境变量）
│   ├── db.py          # SQLite 连接、schema（含初审版号两表）、旧库迁移/第0版回填
│   ├── labels.py      # 三值枚举、中英文归一化、按点归并规则
│   ├── analytics.py   # 纳入集合、2×2 误判矩阵、两种顺序分解（纯函数）
│   ├── services.py     # 导入/更正/撤回/补发初审事务、版号与快照增量维护、只读查询
│   └── schemas.py      # Pydantic 请求模型（含补发请求与字段别名）
├── examples/
│   ├── sample_photos.json        # 可导入样例批次（21 照片/12 点/2 路段）
│   ├── demo.py                   # 零依赖试跑+41 条断言（主机或 demo-seed 容器）
│   ├── curl_demo.sh              # 可试跑 curl 序列（含失败示范）
│   ├── reissue_batch.json        # 补发场景·原批 A（批号 RA-BATCH-001，6 照片/5 点）
│   ├── reissue_other_batch.json  # 补发场景·同点对照批 B（2 照片/2 点）
│   ├── reissue_v1.json           # 第 1 版补发请求体（base_revision=0，全批 6 张）
│   ├── reissue_v2.json           # 第 2 版补发请求体（base_revision=1）
│   ├── reissue_demo.py           # 补发全流程零依赖试跑+124 条断言（含并发）
│   ├── reissue_curl.sh           # 补发/撤回可试跑 curl 序列（含四类整批退回）
│   └── requests.http             # REST Client 逐请求文件（含 #18-#28 补发段）
├── tests/
│   ├── unit_check.py      # 归并/归一化/分解口径单元测试（11 项）
│   ├── e2e_check.py       # 拉起真实 uvicorn+SQLite 的端到端校验（demo 41 + 31 项）
│   └── reissue_check.py   # 补发端到端：reissue_demo 124 断言 + 22 项 SQLite/服务层核对
├── Dockerfile
├── docker-compose.yml     # api + demo-seed(profile=demo) + reissue-seed(profile=reissue)
├── requirements.txt
├── .dockerignore
└── README.md
```

---

## 7. 自测记录（交付前实际执行）

在交付沙箱（Debian 12 / Python 3.11，无系统 pip，已用独立引导的 pip 把
`fastapi==0.115.6 / uvicorn[standard]==0.34.0 / pydantic==2.14.4`
装入临时目录用于测试）中实际执行：

1. `python3 -m py_compile app/*.py examples/demo.py tests/*.py` —— 通过。
2. `python3 tests/unit_check.py` —— **11/11 通过**：
   归并规则全部分支、中英文归一化与非法值、样例 A 段完整矩阵与两种顺序差值、
   中间状态、未知点排除、200 组随机数据的恒等关系与朴素计数比对。
3. `python3 tests/e2e_check.py` —— 脚本自动在临时端口拉起真实
   `uvicorn app.main:app` + 临时 SQLite，先跑 `examples/demo.py`
   （**41/41 断言通过**），再做 **31 项**原子性/校验/增量/OpenAPI 校验，全部通过：
   - 不存在编号/非法标签/批内重复/撤回含幽灵编号 → 400 且 `data_version` 不推进、
     统计仍为最终口径、不留审计记录；
   - 重复导入 → 409 且照片数仍为 21；空批次 → 422；未知路段 → 404；
   - 单点更正响应只含 A3；未涉及点 A1 的 `rev` 不变、A3 的 `rev+1`；
   - `/openapi.json` 含全部核心路径，`/docs` 可访问；全路段汇总为 12 点/纳入 9。
4. 另起常驻 uvicorn（端口 8000）执行 `bash examples/curl_demo.sh` ——
   **退出码 0**，十段请求输出与预期数字一致，失败示范正确返回
   `400 {"missing_photo_codes":["P-NOPE"]}`；
   并用系统 Python（无第三方包路径）运行 `examples/demo.py` —— **41/41 通过**。
5. 用锁定的 `requirements.txt` 独立 `pip install --target` 解析成功并可导入；
   `docker-compose.yml` 经 PyYAML 解析，服务/端口/卷/健康检查结构正确。

### 7.1 本轮“补发初审版号”改动的实测结果（2026-12-05）

测试方式与基线一致：系统 Python 3.11.2（无 pip，用 get-pip 引导 pip 并把
锁定依赖装到 `/tmp/pydeps`），各 E2E 脚本自动在临时端口拉起真实
`uvicorn app.main:app` + 临时 SQLite。本轮实际执行：

1. `python3 -m py_compile app/*.py examples/*.py tests/*.py` —— **通过**
   （含新增 `reissue_demo.py` / `reissue_check.py` / 修改后的 `services.py`
   / `db.py` / `schemas.py` / `main.py`）。
2. `python3 tests/unit_check.py` —— **11/11 通过**（既有口径无回归）。
3. `python3 tests/e2e_check.py` —— 先跑原 `examples/demo.py` **41/41 通过**，
   再做 **31/31** 原子性/校验/增量/OpenAPI 校验，全部通过（证明补发改动未破坏
   原导入/更正/撤回/统计链路；撤回仍恢复当时现行初审）。
4. `python3 tests/reissue_check.py` —— **退出码 0**：
   - `examples/reissue_demo.py` 全流程 **124/124 断言通过**（以系统 Python、
     无第三方包路径运行，证明演示客户端零依赖）；
   - 追加 **22/22 项落库与服务层核对通过**：17 项直接打开临时 SQLite 核对
     （第 0 版初审值与导入文件逐字一致且不被后续补发覆盖；A 批 0/1/2/3 四个
     版次与每版 6 张快照齐全；v1/v2 快照与示例 JSON 一致；`photos.initial_label`
     推进到现行版；RA5/RA2 等更正被持续保留、RA4 撤回后回到新初审；9 条既有
     改标流水完整；未涉及点 P6 的 `rev` 始终为 1；最终 `data_version=14`
     与计数一致），外加 5 项服务层直测验证**后续补拍同点照片与修订后的初审
     一起归并**（补发改写后再导入同点新批照片，点归并正确包含两批取值）。
   - 场景内手算口径全部核对：v1 后 R-SEG-01 六点评级
     `[E00,E10,E01,E11]=[3,2,5,4]`（纳入 6），v2 后 `[1,0,3,2]`，
     撤回 RA4 后最终 `[1,0,2,1]`；P1 跨 A/B 两批三张照片归并正确。
   - 失败路径实测：重号→400 `duplicate_photo_codes`；缺 RA3→400
     `missing_photo_codes`；混入 B 批 RB1→400 `foreign_photo_codes`；
     未知编号→400 `unknown_photo_codes`；非法标签/缺版号→400；
     版号过期→409 `initial_revision_stale`（含两个同 `base_revision=1`
     并发补发：一个 200 受理 v2、一个 409，版号只加一）；
     每次失败后 `initial_revision`、`data_version`、统计矩阵均不变。
5. 另起常驻 uvicorn（127.0.0.1:8000，独立临时库）执行
   `bash examples/reissue_curl.sh` —— **退出码 0**，14 段输出与预期一致
   （v1 受理 rev=1、统计 `[3,2,5,4]`；四类退回状态码
   400/400/400/409 与明细正确；v2 受理 rev=2；最终 `[1,0,2,1]`）；
   同服务再跑原 `bash examples/curl_demo.sh` —— **退出码 0**，
   原失败示范仍为 `400 {"missing_photo_codes":["P-NOPE"]}`。
6. **旧库迁移实测**：用基线代码（git 归档原件 `/tmp/head-archive`）建一个
   旧 schema 数据库（无 `batch_no`、无版号表，含 1 批 2 照片与既有
   `data_version=3`），再用新代码启动服务：启动即自动 `ALTER TABLE` 补
   `batch_no`（回填 `B000001`）、建唯一索引、回填 v0 版次与 2 条第 0 版初审
   快照；`GET /api/batches` 显示 `initial_revision=0`、旧统计 `[0,0,0,0]`
   正常；对该迁移批次补发 v1 → 200 rev=1、统计变 `[1,1,1,1]`、过期重提→409；
   只读核对 v0 仍为旧值 `{OLD1:crack, OLD2:no_crack}`、v1 为新值、
   `data_version=4`。
7. `docker-compose.yml` 经 PyYAML 解析：`api` / `demo-seed` /
   `reissue-seed` 三服务、端口 8000、命名卷 `review-data`、健康检查、
   profile 与 `depends_on: service_healthy`、reissue-seed 命令均正确；
   Dockerfile 仍 `COPY app ./app` 与 `COPY examples ./examples`，新增
   JSON/脚本会随镜像进入 `/app/examples`。
8. **自测中发现并修复的一个并发隐患**：补发演示包含“两个同版号请求并发
   补发”的用例；首轮全量连跑时，并发败者偶发得到 500 而非预期 409。
   查 uvicorn 日志定位到：FastAPI 同步端点在线程池执行，请求级 SQLite
   连接在一个工作线程创建、依赖 teardown 的 `conn.close()` 被 anyio 调度到
   另一个工作线程，触发 `sqlite3.ProgrammingError: SQLite objects created in
   a thread can only be used in that same thread`，该清理异常掩盖了本应返回
   的 409（基线串行用例从不触发，属既有 `get_db` 的潜在线程亲和问题）。
   修复：`app/db.py` 的 `connect()` 增加 `check_same_thread=False`
   （连接仍为每请求独占、请求结束后才关闭，无跨线程并发使用）。修复后
   `tests/reissue_check.py` 连续 **3 次**完整运行均 **124/124 + 22/22**
   通过，并发用例稳定为 `[200, 409]`；随后重跑 `unit_check`（11/11）与
   `e2e_check`（demo 41/41 + 31/31）以及两个 curl 脚本（均退出码 0）
   全部通过，确认修复无回归。

### 未完成 / 环境限制（如实说明）

- **本沙箱没有 Docker 引擎与 docker CLI（无 `/var/run/docker.sock`、无 root、
  无 sudo），因此 `Dockerfile` 镜像构建与 `docker compose up` /
  `docker compose run --rm reissue-seed` 未在本机实际执行**；Compose 文件已做
  YAML 与结构校验，应用依赖按 `requirements.txt` 同一套锁定版本在 Python 3.11
  实际安装并跑通全部真实 HTTP 自测（镜像基于 `python:3.12-slim`，所用依赖均有
  cp312 wheel；新增代码只用既有依赖与标准库）。在有 Docker 的环境按第 2 节即可
  启动并运行 `docker compose run --rm reissue-seed`；若构建环境无外网，需先准备
  PyPI 镜像/离线 wheel。
- 并发只做了“两个同版号补发同时提交”的应用级验证（线程 + 真实 uvicorn/SQLite，
  修复连接跨线程 teardown 问题后连跑 3 轮稳定通过），未做高并发压测；
  SQLite + 单 uvicorn 进程面向单人/小团队复盘场景，写事务用
  `BEGIN IMMEDIATE` + `busy_timeout=5000` + WAL + 连接 `check_same_thread=False`
  保证批次原子性与版号乐观锁。
- 接口为无鉴权的本地复盘工具，未做认证/多用户/权限；`/api/admin/reset` 仅供演示。
- 导入/补发只提供 JSON 批量接口（样例即 JSON）；未实现 CSV/Excel 直接上传。
- 未创建 git commit（按约定仅在用户要求时提交）；所有交付文件目前在工作区
  未提交状态（会话开始时索引中原有文件为 staged-deleted、工作区为同名未跟踪
  文件，本轮改动均落在工作区 `/workspace`）。
