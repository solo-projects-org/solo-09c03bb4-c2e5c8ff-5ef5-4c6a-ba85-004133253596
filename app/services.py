"""业务服务层：所有写操作都是单事务，失败回滚；点级快照增量维护。"""

from __future__ import annotations

import sqlite3
import uuid
from typing import Any, Sequence

from .analytics import build_point_details, build_statistics, summarize_segments
from .labels import LABEL_ZH, LabelValueError, merge_point, normalize_label, zh


class ServiceError(Exception):
    def __init__(self, status_code: int, message: str, details: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.details = details


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _label_obj(code: str | None) -> dict[str, str] | None:
    if code is None:
        return None
    return {"code": code, "label": zh(code)}


def _bump_version(conn) -> int:
    conn.execute(
        "UPDATE app_meta SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) "
        "WHERE key = 'data_version'"
    )
    row = conn.execute("SELECT value FROM app_meta WHERE key = 'data_version'").fetchone()
    return int(row["value"]) if row else 0


def _get_version(conn) -> int:
    row = conn.execute("SELECT value FROM app_meta WHERE key = 'data_version'").fetchone()
    return int(row["value"]) if row else 0


def _merge_column(conn, segment: str, point_id: str, column: str) -> str:
    # column 只允许来自下面的白名单，杜绝 SQL 拼接风险
    allowed = {"old_pred", "new_pred", "initial_label", "current_label"}
    if column not in allowed:  # pragma: no cover - 防御
        raise ValueError(f"非法归并列 {column}")
    rows = conn.execute(
        f"SELECT {column} AS v FROM photos WHERE segment = ? AND point_id = ?",
        (segment, point_id),
    ).fetchall()
    return merge_point(r["v"] for r in rows)


def _upsert_point_all(conn, segment: str, point_id: str) -> dict[str, Any]:
    """导入后重算一个点的全部四个归并项并写入 point_summary。"""
    count_row = conn.execute(
        "SELECT COUNT(*) AS c FROM photos WHERE segment = ? AND point_id = ?",
        (segment, point_id),
    ).fetchone()
    photo_count = int(count_row["c"])
    old_m = _merge_column(conn, segment, point_id, "old_pred")
    new_m = _merge_column(conn, segment, point_id, "new_pred")
    init_m = _merge_column(conn, segment, point_id, "initial_label")
    curr_m = _merge_column(conn, segment, point_id, "current_label")
    conn.execute(
        """
        INSERT INTO point_summary
            (segment, point_id, photo_count, old_merged, new_merged,
             initial_merged, current_merged, rev)
        VALUES (?, ?, ?, ?, ?, ?, ?, 1)
        ON CONFLICT(segment, point_id) DO UPDATE SET
            photo_count    = excluded.photo_count,
            old_merged     = excluded.old_merged,
            new_merged     = excluded.new_merged,
            initial_merged = excluded.initial_merged,
            current_merged = excluded.current_merged,
            rev            = point_summary.rev + 1,
            updated_at     = datetime('now')
        """,
        (segment, point_id, photo_count, old_m, new_m, init_m, curr_m),
    )
    row = conn.execute(
        "SELECT rev FROM point_summary WHERE segment = ? AND point_id = ?",
        (segment, point_id),
    ).fetchone()
    return {
        "segment": segment,
        "point_id": point_id,
        "photo_count": photo_count,
        "old_prediction": _label_obj(old_m),
        "new_prediction": _label_obj(new_m),
        "initial_label": _label_obj(init_m),
        "current_label": _label_obj(curr_m),
        "rev": int(row["rev"]),
        "recomputed_series": ["old_prediction", "new_prediction",
                              "initial_label", "current_label"],
    }


def _recompute_current_only(conn, segment: str, point_id: str) -> dict[str, Any]:
    """改标后只重算受影响点的“现行标签”归并，不碰其它点、不碰其它三列。"""
    curr_m = _merge_column(conn, segment, point_id, "current_label")
    cur = conn.execute(
        """
        UPDATE point_summary
           SET current_merged = ?, rev = rev + 1, updated_at = datetime('now')
         WHERE segment = ? AND point_id = ?
        """,
        (curr_m, segment, point_id),
    )
    if cur.rowcount == 0:
        # 防御：理论上导入时已建快照
        return _upsert_point_all(conn, segment, point_id)
    row = conn.execute(
        "SELECT rev, photo_count FROM point_summary WHERE segment = ? AND point_id = ?",
        (segment, point_id),
    ).fetchone()
    return {
        "segment": segment,
        "point_id": point_id,
        "photo_count": int(row["photo_count"]),
        "current_label": _label_obj(curr_m),
        "rev": int(row["rev"]),
        "recomputed_series": ["current_label"],
    }


# ---------------------------------------------------------------------------
# 导入
# ---------------------------------------------------------------------------

def import_photos(conn, payload: dict[str, Any]) -> dict[str, Any]:
    batch_name = (str(payload.get("batch_name") or "导入批次")).strip() or "导入批次"
    batch_no = str(payload.get("batch_no") or "").strip() or None
    raw_photos: Sequence[dict[str, Any]] = payload.get("photos") or []

    prepared: list[tuple[str, str, str, str, str, str, str]] = []
    seen_codes: set[str] = set()
    errors: list[dict[str, Any]] = []

    for i, p in enumerate(raw_photos):
        code = str(p.get("photo_code") or "").strip()
        segment = str(p.get("segment") or "").strip()
        point_id = str(p.get("point_id") or "").strip()
        location = {"index": i, "photo_code": code or None}
        if not code:
            errors.append({**location, "message": "photo_code（编号）不能为空"})
        if not segment:
            errors.append({**location, "message": "segment（路段）不能为空"})
        if not point_id:
            errors.append({**location, "message": "point_id（点位）不能为空"})
        try:
            old_pred = normalize_label(p.get("old_pred"), f"photos[{i}].old_pred")
            new_pred = normalize_label(p.get("new_pred"), f"photos[{i}].new_pred")
            initial_label = normalize_label(
                p.get("initial_label"), f"photos[{i}].initial_label"
            )
        except LabelValueError as e:
            errors.append({**location, "message": str(e)})
            continue
        if code and code in seen_codes:
            errors.append({**location, "message": f"批次内照片编号重复：{code}"})
        if code:
            seen_codes.add(code)
        if code and segment and point_id and not any(
            e.get("index") == i for e in errors
        ):
            prepared.append(
                (code, segment, point_id, old_pred, new_pred, initial_label, initial_label)
            )

    if errors:
        raise ServiceError(
            400, "导入数据校验失败：整批未写入，数据库保持照旧",
            details={"errors": errors},
        )
    if not prepared:  # pragma: no cover - Pydantic min_length 已挡
        raise ServiceError(400, "没有可导入的照片")

    codes = [p[0] for p in prepared]
    placeholders = ",".join("?" * len(codes))

    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = [
            r["photo_code"]
            for r in conn.execute(
                f"SELECT photo_code FROM photos WHERE photo_code IN ({placeholders})",
                codes,
            ).fetchall()
        ]
        if existing:
            raise ServiceError(
                409, "部分照片编号已存在：整批导入被拒绝，数据库保持照旧",
                details={"existing_photo_codes": sorted(existing)},
            )

        if batch_no is not None:
            dup_batch = conn.execute(
                "SELECT id FROM batches WHERE batch_no = ?", (batch_no,)
            ).fetchone()
            if dup_batch is not None:
                raise ServiceError(
                    409, f"导入批号 {batch_no!r} 已存在：整批导入被拒绝，数据库保持照旧",
                    details={"existing_batch_no": batch_no, "existing_batch_id": dup_batch["id"]},
                )

        cur = conn.execute(
            "INSERT INTO batches(name, batch_no, photo_count) VALUES (?, ?, ?)",
            (batch_name, batch_no, len(prepared)),
        )
        batch_id = int(cur.lastrowid)
        if batch_no is None:
            # 缺省批号：B + 6 位批次 id，保证可凭批号定位
            batch_no = f"B{batch_id:06d}"
            conn.execute("UPDATE batches SET batch_no = ? WHERE id = ?",
                         (batch_no, batch_id))
        # prepared 元组顺序：(photo_code, segment, point_id,
        #                     old_pred, new_pred, initial_label, current_label)
        conn.executemany(
            """
            INSERT INTO photos
                (photo_code, batch_id, segment, point_id,
                 old_pred, new_pred, initial_label, current_label)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [(p[0], batch_id, p[1], p[2], p[3], p[4], p[5], p[6])
             for p in prepared],
        )

        # 原批记为初审第 0 版，并留存导入时保存的初审值（之后补发也不覆盖此快照）
        conn.execute(
            """
            INSERT INTO batch_initial_versions(batch_id, version, source, note, item_count)
            VALUES (?, 0, 'import', ?, ?)
            """,
            (batch_id, batch_name, len(prepared)),
        )
        conn.executemany(
            """
            INSERT INTO initial_label_values(batch_id, version, photo_code, label)
            VALUES (?, 0, ?, ?)
            """,
            [(batch_id, p[0], p[5]) for p in prepared],
        )

        affected_points = sorted({(p[1], p[2]) for p in prepared})
        recomputed = [
            _upsert_point_all(conn, segment, point_id)
            for segment, point_id in affected_points
        ]
        version = _bump_version(conn)
        conn.execute("COMMIT")
    except ServiceError:
        conn.execute("ROLLBACK")
        raise
    except Exception as e:  # noqa: BLE001 - 任何失败都回滚并对外报告
        conn.execute("ROLLBACK")
        raise ServiceError(500, f"导入失败，事务已回滚：{e}") from e

    return {
        "batch_id": batch_id,
        "batch_no": batch_no,
        "batch_name": batch_name,
        "initial_revision": 0,
        "photos_inserted": len(prepared),
        "points_upserted": len(affected_points),
        "segments": sorted({s for s, _ in affected_points}),
        "affected_points": [
            {"segment": s, "point_id": pid} for s, pid in affected_points
        ],
        "point_summary": recomputed,
        "data_version": version,
    }


# ---------------------------------------------------------------------------
# 成批更正 / 撤回
# ---------------------------------------------------------------------------

def _prepare_label_items(items: Sequence[dict[str, Any]]) -> list[tuple[str, str]]:
    if not items:
        raise ServiceError(400, "更正条目不能为空")
    prepared: list[tuple[str, str]] = []
    seen: set[str] = set()
    errors: list[dict[str, Any]] = []
    for i, it in enumerate(items):
        code = str(it.get("photo_code") or "").strip()
        try:
            label = normalize_label(it.get("label"), f"items[{i}].label")
        except LabelValueError as e:
            errors.append({"index": i, "photo_code": code or None, "message": str(e)})
            continue
        if not code:
            errors.append({"index": i, "message": "photo_code 不能为空"})
            continue
        if code in seen:
            errors.append({"index": i, "photo_code": code,
                           "message": "同一批更正中照片编号重复"})
            continue
        seen.add(code)
        prepared.append((code, label))
    if errors:
        raise ServiceError(
            400, "更正请求校验失败：整批未生效，标签与统计保持照旧",
            details={"errors": errors},
        )
    return prepared


def _apply_label_batch(conn, *, action: str, entries: Sequence[tuple[str, str | None]],
                       note: str | None) -> dict[str, Any]:
    """entries: [(photo_code, new_label or None)]；withdraw 时 new_label=None。"""
    codes = [c for c, _ in entries]
    placeholders = ",".join("?" * len(codes))
    edit_batch_id = ("EB-" if action == "correct" else "WB-") + uuid.uuid4().hex[:16]

    conn.execute("BEGIN IMMEDIATE")
    try:
        rows = conn.execute(
            f"""SELECT photo_code, segment, point_id, current_label, initial_label
                  FROM photos WHERE photo_code IN ({placeholders})""",
            codes,
        ).fetchall()
        found = {r["photo_code"]: r for r in rows}
        missing = [c for c in codes if c not in found]
        if missing:
            raise ServiceError(
                400,
                f"部分照片编号不存在，整批{('更正' if action == 'correct' else '撤回')}未生效："
                "标签与统计保持照旧",
                details={"missing_photo_codes": missing},
            )

        conn.execute(
            "INSERT INTO label_edit_batches(edit_batch_id, action, note, item_count) "
            "VALUES (?, ?, ?, ?)",
            (edit_batch_id, action, note, len(entries)),
        )

        changes: list[dict[str, Any]] = []
        affected: dict[tuple[str, str], None] = {}
        for code, new_label in entries:
            r = found[code]
            before = r["current_label"]
            if action == "correct":
                after = new_label  # 已归一化的三值之一
            else:
                # 撤回 = 撤销该照片上的更正，现行标签恢复为导入时的初审标签
                after = r["initial_label"]
            conn.execute(
                "UPDATE photos SET current_label = ? WHERE photo_code = ?",
                (after, code),
            )
            conn.execute(
                """INSERT INTO label_edits
                       (edit_batch_id, photo_code, action, new_label,
                        label_before, label_after)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (edit_batch_id, code, action,
                 new_label if action == "correct" else None, before, after),
            )
            changes.append({
                "photo_code": code,
                "before": _label_obj(before),
                "after": _label_obj(after),
                "changed": before != after,
            })
            affected[(r["segment"], r["point_id"])] = None

        recomputed = [
            _recompute_current_only(conn, segment, point_id)
            for segment, point_id in sorted(affected)
        ]
        version = _bump_version(conn)
        conn.execute("COMMIT")
    except ServiceError:
        conn.execute("ROLLBACK")
        raise
    except Exception as e:  # noqa: BLE001
        conn.execute("ROLLBACK")
        raise ServiceError(
            500, f"批次{action}失败，事务已回滚，标签与统计保持照旧：{e}"
        ) from e

    return {
        "edit_batch_id": edit_batch_id,
        "action": action,
        "note": note,
        "applied": len(entries),
        "changed_count": sum(1 for c in changes if c["changed"]),
        "changes": changes,
        "recomputed_points": recomputed,
        "affected_point_count": len(recomputed),
        "data_version": version,
    }


def correct_labels(conn, items: Sequence[dict[str, Any]], note: str | None = None) -> dict[str, Any]:
    prepared = _prepare_label_items(items)
    return _apply_label_batch(
        conn, action="correct",
        entries=[(code, label) for code, label in prepared], note=note,
    )


def withdraw_labels(conn, photo_codes: Sequence[str], note: str | None = None) -> dict[str, Any]:
    codes: list[str] = []
    seen: set[str] = set()
    errors: list[dict[str, Any]] = []
    for i, raw in enumerate(photo_codes or []):
        code = str(raw or "").strip()
        if not code:
            errors.append({"index": i, "message": "photo_code 不能为空"})
        elif code in seen:
            errors.append({"index": i, "photo_code": code,
                           "message": "同一批撤回中照片编号重复"})
        else:
            seen.add(code)
            codes.append(code)
    if errors:
        raise ServiceError(
            400, "撤回请求校验失败：整批未生效，标签与统计保持照旧",
            details={"errors": errors},
        )
    if not codes:
        raise ServiceError(400, "photo_codes 不能为空")
    return _apply_label_batch(
        conn, action="withdraw", entries=[(c, None) for c in codes], note=note
    )


# ---------------------------------------------------------------------------
# 承包方补发初审标签：批次初审版号（第 0 版 = 导入初版）
# ---------------------------------------------------------------------------

_REVISION_KEYS = (
    "base_revision", "seen_revision", "seen_version", "expected_revision",
    "base_version", "revision", "version",
)


def _pick_base_revision(payload: dict[str, Any]) -> int | None:
    """从请求体的多种版号字段别名中取“所见初审版号”。"""
    for key in _REVISION_KEYS:
        value = payload.get(key)
        if value is None:
            continue
        if isinstance(value, bool):
            raise ServiceError(400, f"所见初审版号字段 {key} 必须是非负整数")
        try:
            return int(value)
        except (TypeError, ValueError) as e:
            raise ServiceError(
                400, f"所见初审版号字段 {key}={value!r} 不是整数"
            ) from e
    return None


def _extract_reissue_entries(
    payload: dict[str, Any],
) -> tuple[list[tuple[str, str]], list[dict[str, Any]], list[str]]:
    """解析补发列表并归一化标签；返回 (条目, 逐条错误, 重号)。"""
    raw_items = payload.get("photos") or payload.get("items")
    labels_map = payload.get("labels")
    if raw_items is None and labels_map is not None:
        if isinstance(labels_map, dict):
            raw_items = [
                {"photo_code": code, "label": label} for code, label in labels_map.items()
            ]
        elif isinstance(labels_map, list):
            raw_items = labels_map
    if raw_items is None:
        raw_items = []

    entries: list[tuple[str, str]] = []
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()
    duplicates: list[str] = []

    for i, item in enumerate(raw_items):
        if not isinstance(item, dict):
            errors.append({"index": i, "message": "补发条目必须是对象，如 {\"photo_code\": \"R1\", \"label\": \"有裂缝\"}"})
            continue
        code = str(item.get("photo_code") or item.get("code") or "").strip()
        raw_label = item.get("label")
        if raw_label is None:
            for key in ("initial_label", "new_initial_label", "new_label"):
                if item.get(key) is not None:
                    raw_label = item[key]
                    break
        try:
            label = normalize_label(raw_label, f"photos[{i}].initial_label")
        except LabelValueError as e:
            errors.append({"index": i, "photo_code": code or None, "message": str(e)})
            continue
        if not code:
            errors.append({"index": i, "message": "photo_code（照片编号）不能为空"})
            continue
        if code in seen:
            if code not in duplicates:
                duplicates.append(code)
            errors.append({
                "index": i, "photo_code": code,
                "message": f"补发列表中照片编号重复（重号）：{code}",
            })
            continue
        seen.add(code)
        entries.append((code, label))

    return entries, errors, duplicates


def _resolve_batch_row(conn, *, batch_id: int | None = None,
                       batch_no: Any = None, batch_name: str | None = None):
    """按 批次 id / 导入批号 / 批次名 定位 batches 行。"""
    if batch_id is not None:
        return conn.execute("SELECT * FROM batches WHERE id = ?", (int(batch_id),)).fetchone()
    if batch_no is not None and str(batch_no).strip():
        raw = str(batch_no).strip()
        if raw.isdigit():
            row = conn.execute(
                "SELECT * FROM batches WHERE id = ? OR batch_no = ? ORDER BY id LIMIT 1",
                (int(raw), raw),
            ).fetchone()
            if row is not None:
                return row
        return conn.execute("SELECT * FROM batches WHERE batch_no = ?", (raw,)).fetchone()
    if batch_name is not None and str(batch_name).strip():
        return conn.execute(
            "SELECT * FROM batches WHERE name = ? ORDER BY id LIMIT 1",
            (str(batch_name).strip(),),
        ).fetchone()
    return None


def _latest_edit_map(conn, codes: Sequence[str]) -> dict[str, sqlite3.Row]:
    """每张照片最近一条改标流水（按自增 id 最大；同 id 单调即提交先后）。"""
    if not codes:
        return {}
    placeholders = ",".join("?" * len(codes))
    rows = conn.execute(
        f"""
        SELECT e.photo_code, e.action, e.edit_batch_id,
               e.label_before, e.label_after, e.created_at, e.id
          FROM label_edits e
          JOIN (SELECT photo_code, MAX(id) AS max_id
                  FROM label_edits
                 WHERE photo_code IN ({placeholders})
                 GROUP BY photo_code) m
            ON m.max_id = e.id
        """,
        list(codes),
    ).fetchall()
    return {r["photo_code"]: r for r in rows}


def reissue_initial_labels(conn, payload: dict[str, Any],
                           path_batch_ref: str | int | None = None) -> dict[str, Any]:
    """受理一批“补发的新初审标签”。

    规则（任一不满足则整批退回，标签/版号/统计照旧）：
    - 列表不得有非法取值、空编号、重号；
    - 必须携带所见初审版号 base_revision，且等于服务端现行版号（防过期）；
    - 必须恰好覆盖目标批次全部照片（缺号），不得含不存在编号或其他批次照片
      （混入其他批）。

    批次定位：路径参数 path_batch_ref 优先（数字按 id，否则按 batch_no/名称）；
    别名入口则从 payload 的 batch_id / batch_no / batch_name 解析。

    受理后：
    - 初审版号 +1 并留存该版全量初审值（第 0 版导入值永久保留）；
    - 最近一次改标流水为 correct 的照片保留现行标签（同值更正也算）；
      其余照片（无流水 / 最近为 withdraw）跟随新初审；
    - 只重算该批涉及的 (路段, 点位) 快照；同点其他批照片照常参与归并；
    - 全局 data_version +1，统计只读已提交快照。
    """
    entries, parse_errors, duplicates = _extract_reissue_entries(payload)
    base_revision = _pick_base_revision(payload)
    note = str(payload.get("note") or "").strip() or None

    if parse_errors:
        raise ServiceError(
            400, "补发初审标签校验失败：整批未受理，标签、版号与统计保持照旧",
            details={"errors": parse_errors, "duplicate_photo_codes": duplicates},
        )
    if base_revision is None:
        raise ServiceError(
            400,
            "缺少“所见初审版号”：请在请求体提供 base_revision（原批为 0，"
            "可先 GET /api/batches 查询现行 initial_revision）",
            details={"missing_field": "base_revision"},
        )
    if base_revision < 0:
        raise ServiceError(400, "base_revision 必须是非负整数")
    if not entries:
        raise ServiceError(400, "补发标签列表不能为空，且必须覆盖该批全部照片")

    conn.execute("BEGIN IMMEDIATE")
    try:
        if path_batch_ref is not None and str(path_batch_ref).strip():
            ref = str(path_batch_ref).strip()
            if ref.isdigit():
                batch = _resolve_batch_row(conn, batch_id=int(ref))
            else:
                batch = _resolve_batch_row(conn, batch_no=ref)
                if batch is None:
                    batch = conn.execute(
                        "SELECT * FROM batches WHERE name = ? ORDER BY id LIMIT 1",
                        (ref,),
                    ).fetchone()
        else:
            batch = _resolve_batch_row(
                conn,
                batch_id=payload.get("batch_id"),
                batch_no=payload.get("batch_no"),
                batch_name=payload.get("batch_name"),
            )
        if batch is None:
            raise ServiceError(
                404, "找不到指定的导入批次：请用 GET /api/batches 核对 batch_id / batch_no",
                details={"path_batch_ref": path_batch_ref,
                         "batch_id": payload.get("batch_id"),
                         "batch_no": payload.get("batch_no"),
                         "batch_name": payload.get("batch_name")},
            )
        batch_id = int(batch["id"])
        batch_no = batch["batch_no"]

        cur_rev_row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v "
            "FROM batch_initial_versions WHERE batch_id = ?",
            (batch_id,),
        ).fetchone()
        current_revision = int(cur_rev_row["v"])
        if base_revision != current_revision:
            raise ServiceError(
                409,
                f"所见初审版号 {base_revision} 已过期（现行版号为 {current_revision}）："
                "整批退回，标签、版号与统计保持照旧；请按现行版号重新提交",
                details={
                    "reason": "initial_revision_stale",
                    "batch_id": batch_id,
                    "batch_no": batch_no,
                    "base_revision": base_revision,
                    "current_revision": current_revision,
                },
            )

        batch_photos = conn.execute(
            "SELECT photo_code, segment, point_id, initial_label, current_label "
            "FROM photos WHERE batch_id = ?",
            (batch_id,),
        ).fetchall()
        photo_map = {r["photo_code"]: r for r in batch_photos}
        batch_codes = set(photo_map)
        submitted_codes = [code for code, _ in entries]
        submitted_set = set(submitted_codes)

        # 一次性查清提交编号在 photos 表中的归属，区分“不存在”与“混入其他批”
        global_rows = conn.execute(
            f"SELECT photo_code, batch_id FROM photos "
            f"WHERE photo_code IN ({','.join('?' * len(submitted_codes))})",
            submitted_codes,
        ).fetchall()
        global_map = {r["photo_code"]: int(r["batch_id"]) for r in global_rows}

        missing_codes = sorted(batch_codes - submitted_set)          # 该批照片未提交（缺号）
        unknown_codes = sorted(c for c in submitted_set if c not in global_map)  # 编号不存在
        foreign_codes = sorted(
            c for c in submitted_set
            if c in global_map and global_map[c] != batch_id
        )                                                        # 其他批照片混入
        if missing_codes or unknown_codes or foreign_codes:
            raise ServiceError(
                400,
                "补发批次与导入批号不匹配：整批退回，标签、版号与统计保持照旧",
                details={
                    "reason": "batch_photo_mismatch",
                    "batch_id": batch_id,
                    "batch_no": batch_no,
                    "expected_photo_count": len(batch_codes),
                    "submitted_photo_count": len(submitted_set),
                    "missing_photo_codes": missing_codes,
                    "unknown_photo_codes": unknown_codes,
                    "foreign_photo_codes": foreign_codes,
                },
            )

        latest_edit = _latest_edit_map(conn, sorted(batch_codes))
        v0_labels = {
            r["photo_code"]: r["label"]
            for r in conn.execute(
                "SELECT photo_code, label FROM initial_label_values "
                "WHERE batch_id = ? AND version = 0",
                (batch_id,),
            ).fetchall()
        }

        new_revision = current_revision + 1
        conn.execute(
            """
            INSERT INTO batch_initial_versions(batch_id, version, source, note, item_count)
            VALUES (?, ?, 'reissue', ?, ?)
            """,
            (batch_id, new_revision, note, len(entries)),
        )
        conn.executemany(
            """
            INSERT INTO initial_label_values(batch_id, version, photo_code, label)
            VALUES (?, ?, ?, ?)
            """,
            [(batch_id, new_revision, code, label) for code, label in entries],
        )

        changes: list[dict[str, Any]] = []
        kept_codes: list[str] = []
        followed_codes: list[str] = []
        affected: dict[tuple[str, str], None] = {}

        for code, new_initial in entries:
            r = photo_map[code]
            previous_initial = r["initial_label"]
            current_before = r["current_label"]
            last = latest_edit.get(code)

            # 最近一次改标是“更正” -> 保留现行标签；同值更正（before==after）也算。
            # 最近一次是 withdraw，或从无改标流水 -> 跟随新初审。
            if last is not None and last["action"] == "correct":
                current_after = current_before
                retained = True
                decision = "keep_current_after_latest_correct"
                kept_codes.append(code)
                latest_action = "correct"
            else:
                current_after = new_initial
                retained = False
                decision = (
                    "follow_new_initial_after_withdraw"
                    if last is not None and last["action"] == "withdraw"
                    else "follow_new_initial_no_edit"
                )
                followed_codes.append(code)
                latest_action = last["action"] if last is not None else None

            conn.execute(
                "UPDATE photos SET initial_label = ?, current_label = ? "
                "WHERE photo_code = ?",
                (new_initial, current_after, code),
            )
            changes.append({
                "photo_code": code,
                "segment": r["segment"],
                "point_id": r["point_id"],
                "import_initial_label": _label_obj(v0_labels.get(code)),
                "previous_initial_label": _label_obj(previous_initial),
                "new_initial_label": _label_obj(new_initial),
                "current_before": _label_obj(current_before),
                "current_after": _label_obj(current_after),
                "retained_manual_correction": retained,
                "latest_edit_action": latest_action,
                "decision": decision,
            })
            affected[(r["segment"], r["point_id"])] = None

        recomputed = [
            _upsert_point_all(conn, segment, point_id)
            for segment, point_id in sorted(affected)
        ]
        data_version = _bump_version(conn)
        conn.execute("COMMIT")
    except ServiceError:
        conn.execute("ROLLBACK")
        raise
    except Exception as e:  # noqa: BLE001
        conn.execute("ROLLBACK")
        raise ServiceError(500, f"补发初审失败，事务已回滚，标签与统计保持照旧：{e}") from e

    return {
        "accepted": True,
        "batch_id": batch_id,
        "batch_no": batch_no,
        "batch_name": batch["name"],
        "base_revision": base_revision,
        "initial_revision": new_revision,
        "source": "reissue",
        "note": note,
        "photos_submitted": len(entries),
        "kept_photo_codes": kept_codes,
        "followed_photo_codes": followed_codes,
        "kept_count": len(kept_codes),
        "followed_count": len(followed_codes),
        "changes": changes,
        "recomputed_points": recomputed,
        "affected_point_count": len(recomputed),
        "data_version": data_version,
    }


# ---------------------------------------------------------------------------
# 批次查询（现行初审版号）
# ---------------------------------------------------------------------------

def _batch_version_rows(conn, batch_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT version, source, note, item_count, created_at "
        "FROM batch_initial_versions WHERE batch_id = ? ORDER BY version",
        (batch_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def list_batches(conn) -> dict[str, Any]:
    conn.execute("BEGIN")
    try:
        rows = conn.execute(
            """
            SELECT b.id, b.batch_no, b.name, b.photo_count, b.created_at,
                   (SELECT COALESCE(MAX(v.version), 0)
                      FROM batch_initial_versions v WHERE v.batch_id = b.id) AS initial_revision,
                   (SELECT COUNT(DISTINCT p.segment) FROM photos p WHERE p.batch_id = b.id) AS segment_count,
                   (SELECT COUNT(*) FROM (
                        SELECT 1 FROM photos p WHERE p.batch_id = b.id
                        GROUP BY p.segment, p.point_id)) AS point_count
              FROM batches b
             ORDER BY b.id
            """
        ).fetchall()
        version = _get_version(conn)
        batches = []
        for r in rows:
            d = dict(r)
            d["initial_versions"] = _batch_version_rows(conn, r["id"])
            batches.append(d)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"data_version": version, "count": len(batches), "batches": batches}


def get_batch(conn, batch_ref: str | int) -> dict[str, Any]:
    conn.execute("BEGIN")
    try:
        row = _resolve_batch_row(
            conn,
            batch_id=int(batch_ref) if str(batch_ref).isdigit() else None,
            batch_no=None if str(batch_ref).isdigit() else batch_ref,
        )
        if row is None and not str(batch_ref).isdigit():
            # 再按批次名精确匹配一次
            row = conn.execute(
                "SELECT * FROM batches WHERE name = ? ORDER BY id LIMIT 1",
                (str(batch_ref).strip(),),
            ).fetchone()
        if row is None:
            raise ServiceError(404, f"找不到导入批次：{batch_ref!r}")
        batch_id = int(row["id"])
        versions = _batch_version_rows(conn, batch_id)
        latest_edit = _latest_edit_map(
            conn,
            [r["photo_code"] for r in conn.execute(
                "SELECT photo_code FROM photos WHERE batch_id = ?", (batch_id,)
            ).fetchall()],
        )
        v0_labels = {
            r["photo_code"]: r["label"]
            for r in conn.execute(
                "SELECT photo_code, label FROM initial_label_values "
                "WHERE batch_id = ? AND version = 0",
                (batch_id,),
            ).fetchall()
        }
        photo_rows = conn.execute(
            "SELECT photo_code, segment, point_id, old_pred, new_pred, "
            "initial_label, current_label, created_at FROM photos "
            "WHERE batch_id = ? ORDER BY photo_code",
            (batch_id,),
        ).fetchall()
        photos = []
        for p in photo_rows:
            last = latest_edit.get(p["photo_code"])
            photos.append({
                "photo_code": p["photo_code"],
                "segment": p["segment"],
                "point_id": p["point_id"],
                "old_prediction": _label_obj(p["old_pred"]),
                "new_prediction": _label_obj(p["new_pred"]),
                "import_initial_label": _label_obj(v0_labels.get(p["photo_code"])),
                "initial_label": _label_obj(p["initial_label"]),
                "current_label": _label_obj(p["current_label"]),
                "latest_edit": (
                    {"action": last["action"],
                     "edit_batch_id": last["edit_batch_id"],
                     "label_before": _label_obj(last["label_before"]),
                     "label_after": _label_obj(last["label_after"]),
                     "created_at": last["created_at"]}
                    if last is not None else None
                ),
            })
        version = _get_version(conn)
        conn.execute("COMMIT")
    except ServiceError:
        conn.execute("ROLLBACK")
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {
        "data_version": version,
        "batch": {
            "id": batch_id,
            "batch_no": row["batch_no"],
            "name": row["name"],
            "photo_count": row["photo_count"],
            "created_at": row["created_at"],
            "initial_revision": max((v["version"] for v in versions), default=0),
            "initial_versions": versions,
        },
        "photos": photos,
    }


# ---------------------------------------------------------------------------
# 查询（只读 point_summary 快照，不扫 photos 明细）
# ---------------------------------------------------------------------------

def _read_point_rows(conn, segment: str | None):
    conn.execute("BEGIN")
    try:
        if segment:
            rows = conn.execute(
                """SELECT segment, point_id, photo_count,
                          old_merged, new_merged, initial_merged, current_merged,
                          rev, updated_at
                     FROM point_summary WHERE segment = ?
                    ORDER BY point_id""",
                (segment,),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT segment, point_id, photo_count,
                          old_merged, new_merged, initial_merged, current_merged,
                          rev, updated_at
                     FROM point_summary
                    ORDER BY segment, point_id"""
            ).fetchall()
        version = _get_version(conn)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return rows, version


def get_statistics(conn, segment: str | None = None) -> dict[str, Any]:
    rows, version = _read_point_rows(conn, segment)
    if segment and not rows:
        raise ServiceError(404, f"路段 {segment!r} 没有已提交的点位数据")
    result = build_statistics([dict(r) for r in rows], segment=segment,
                              data_version=version)
    if segment is None:
        result["segment_breakdown"] = summarize_segments([dict(r) for r in rows])
    else:
        result["segment_breakdown"] = None
    return result


def get_points(conn, segment: str | None = None,
               eligible_only: bool = False) -> dict[str, Any]:
    rows, version = _read_point_rows(conn, segment)
    details = build_point_details([dict(r) for r in rows], segment=segment)
    if eligible_only:
        details = [d for d in details if d["eligible"]]
    return {"segment": segment, "data_version": version,
            "count": len(details), "points": details}


def list_segments(conn) -> dict[str, Any]:
    rows, version = _read_point_rows(conn, None)
    return {"data_version": version, "segments": summarize_segments(
        [dict(r) for r in rows])}


def get_meta(conn) -> dict[str, Any]:
    conn.execute("BEGIN")
    try:
        counts = conn.execute(
            """SELECT
                 (SELECT COUNT(*) FROM photos)            AS photo_count,
                 (SELECT COUNT(*) FROM batches)          AS batch_count,
                 (SELECT COUNT(*) FROM point_summary)    AS point_count,
                 (SELECT COUNT(DISTINCT segment) FROM point_summary) AS segment_count,
                 (SELECT COUNT(*) FROM label_edit_batches) AS edit_batch_count,
                 (SELECT COUNT(*) FROM label_edits)      AS edit_count,
                 (SELECT COUNT(*) FROM batch_initial_versions) AS initial_version_count,
                 (SELECT COUNT(*) FROM initial_label_values)  AS initial_value_count"""
        ).fetchone()
        version = _get_version(conn)
        batches = [dict(r) for r in conn.execute(
            """
            SELECT b.id, b.batch_no, b.name, b.photo_count, b.created_at,
                   (SELECT COALESCE(MAX(v.version), 0)
                      FROM batch_initial_versions v WHERE v.batch_id = b.id)
                       AS initial_revision
              FROM batches b ORDER BY b.id
            """
        ).fetchall()]
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {
        "data_version": version,
        "photo_count": counts["photo_count"],
        "batch_count": counts["batch_count"],
        "point_count": counts["point_count"],
        "segment_count": counts["segment_count"],
        "edit_batch_count": counts["edit_batch_count"],
        "edit_count": counts["edit_count"],
        "initial_version_count": counts["initial_version_count"],
        "initial_value_count": counts["initial_value_count"],
        "label_values": {code: LABEL_ZH[code] for code in
                         ("crack", "no_crack", "missing", "unknown")},
        "batches": batches,
    }


def list_edits(conn, photo_code: str | None, limit: int) -> dict[str, Any]:
    conn.execute("BEGIN")
    try:
        if photo_code:
            rows = conn.execute(
                """SELECT e.id, e.edit_batch_id, e.photo_code, e.action,
                          e.new_label, e.label_before, e.label_after,
                          e.created_at, b.note
                     FROM label_edits e
                     JOIN label_edit_batches b ON b.edit_batch_id = e.edit_batch_id
                    WHERE e.photo_code = ?
                    ORDER BY e.id DESC LIMIT ?""",
                (photo_code, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """SELECT e.id, e.edit_batch_id, e.photo_code, e.action,
                          e.new_label, e.label_before, e.label_after,
                          e.created_at, b.note
                     FROM label_edits e
                     JOIN label_edit_batches b ON b.edit_batch_id = e.edit_batch_id
                    ORDER BY e.id DESC LIMIT ?""",
                (limit,),
            ).fetchall()
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    edits = []
    for r in rows:
        d = dict(r)
        d["new_label_zh"] = zh(d["new_label"]) if d["new_label"] else None
        d["label_before_zh"] = zh(d["label_before"])
        d["label_after_zh"] = zh(d["label_after"])
        edits.append(d)
    return {"photo_code": photo_code, "count": len(edits), "edits": edits}


def reset_all(conn) -> dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        # 按外键依赖顺序清空（新初审版号表先于 batches/photos）
        for table in ("label_edits", "label_edit_batches",
                      "initial_label_values", "batch_initial_versions",
                      "point_summary", "photos", "batches"):
            conn.execute(f"DELETE FROM {table}")
        # 让自增 id 与全新库一致，便于重复试跑时批次 id 稳定
        conn.execute(
            "DELETE FROM sqlite_sequence WHERE name IN "
            "('batches', 'photos', 'label_edits', 'point_summary')"
        )
        conn.execute(
            "UPDATE app_meta SET value = '0' WHERE key = 'data_version'"
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"reset": True, "data_version": 0}
