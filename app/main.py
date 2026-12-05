"""裂缝巡检复盘 FastAPI 应用。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或：
    docker compose up --build
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import services
from .config import API_TITLE, API_VERSION
from .db import connect, get_db, init_db
from .schemas import CorrectRequest, ImportRequest, ReissueRequest, WithdrawRequest


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = connect()
    try:
        init_db(conn)
    finally:
        conn.close()
    yield


app = FastAPI(
    title=API_TITLE,
    version=API_VERSION,
    description=(
        "导入照片批次（编号/路段/点位/新旧两版预测/初审标签）到 SQLite；"
        "按点归并后，对“四项均非未知”的点交叉计算两版预测对两套标签的误判数，"
        "并给出先换模型 / 先改标两种顺序的分步差值。"
    ),
    lifespan=lifespan,
)

# 本地复盘工具，允许任意来源的页面/脚本调用
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(services.ServiceError)
async def service_error_handler(request, exc: services.ServiceError):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": exc.message, "status_code": exc.status_code,
                 "details": exc.details},
    )


@app.get("/", tags=["meta"])
def root():
    return {
        "service": API_TITLE,
        "version": API_VERSION,
        "docs": "/docs",
        "openapi": "/openapi.json",
        "endpoints": [
            "GET  /health",
            "GET  /api/meta",
            "GET  /api/batches",
            "GET  /api/batches/{batch_ref}",
            "POST /api/import",
            "POST /api/batches/{batch_id}/initial-revisions",
            "POST /api/initial-labels/reissue",
            "POST /api/labels/correct",
            "POST /api/labels/withdraw",
            "GET  /api/labels/edits",
            "GET  /api/segments",
            "GET  /api/review/statistics?segment=...",
            "GET  /api/review/points?segment=...",
            "POST /api/admin/reset",
        ],
    }


@app.get("/health", tags=["meta"])
def health():
    conn = connect()
    try:
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()
    return {"status": "ok", "service": API_TITLE, "version": API_VERSION}


@app.get("/api/meta", tags=["data"])
def meta(conn=Depends(get_db)):
    """已提交数据集的规模与 data_version（每次成功写入 +1，失败不变）。"""
    return services.get_meta(conn)


@app.get("/api/segments", tags=["review"])
def segments(conn=Depends(get_db)):
    """路段清单：照片数、点数、纳入/排除点与四个误判数。"""
    return services.list_segments(conn)


@app.post("/api/import", tags=["data"])
def import_batch(req: ImportRequest, conn=Depends(get_db)):
    """导入一批照片。整批校验、整批事务：任何编号重复/取值非法都不写入。

    导入成功后该批初审记为第 0 版（initial_revision=0），导入时的初审值
    原样保存在 initial_label_values(version=0)。
    """
    return services.import_photos(conn, req.model_dump())


@app.get("/api/batches", tags=["batches"])
def list_batches(conn=Depends(get_db)):
    """批次查询：每个导入批次的批号、照片/点数与**现行初审版号** initial_revision
    （原批为 0，每次补发受理 +1）及各版次清单。"""
    return services.list_batches(conn)


@app.get("/api/batches/{batch_ref}", tags=["batches"])
def get_batch(batch_ref: str, conn=Depends(get_db)):
    """单个批次详情：现行初审版号、版次历史，以及每张照片的第 0 版初审值、
    现行初审值、现行标签与最近一次改标流水。batch_ref 可为数字 id、batch_no 或批次名。"""
    return services.get_batch(conn, batch_ref)


@app.post("/api/batches/{batch_id}/initial-revisions", tags=["batches"])
def reissue_batch_initial_revision(
    batch_id: str, req: ReissueRequest, conn=Depends(get_db)
):
    """承包方补发某批全部照片的新初审标签（规范路径）。

    路径中的 batch_id 可以是数字批次 id，也可以是导入批号 batch_no 或批次名
    （服务层统一解析）。请求体必须带 `base_revision`（所见初审版号，原批为 0）
    与覆盖该批全部照片的 `photos: [{photo_code, initial_label}]`。缺号/重号/
    混入其他批/版号过期/取值非法时整批退回（版号过期为 409，其余校验为 400），
    标签、版号与统计照旧。受理后版号 +1：最近一次改标为 correct 的照片保留
    现行标签（同值更正也算），其余照片跟随新初审；只重算该批涉及的点。
    """
    return services.reissue_initial_labels(
        conn, req.model_dump(exclude_none=True), path_batch_ref=batch_id
    )


@app.post("/api/initial-labels/reissue", tags=["batches"])
def reissue_initial_labels(req: ReissueRequest, conn=Depends(get_db)):
    """补发初审标签的另一种入口：批次定位放在请求体（batch_id / batch_no /
    batch_name 任选），其余语义与 POST /api/batches/{batch_id}/initial-revisions 相同。"""
    return services.reissue_initial_labels(conn, req.model_dump(exclude_none=True))


@app.post("/api/labels/correct", tags=["labels"])
def correct_labels(req: CorrectRequest, conn=Depends(get_db)):
    """按照片号成批更正现行标签。

    两种请求形式任选其一：
    1. {"items":[{"photo_code":"P001","label":"有裂缝"}, ...], "note":"..."}
    2. {"photo_codes":["P001","P002"], "label":"无裂缝", "note":"..."}
    失败（编号不存在/取值非法/批次内重复）时整批回滚，标签与统计照旧。
    """
    if req.items:
        items = [{"photo_code": i.photo_code, "label": i.label} for i in req.items]
    elif req.photo_codes is not None and req.label is not None:
        items = [{"photo_code": code, "label": req.label} for code in req.photo_codes]
    else:
        raise services.ServiceError(
            400,
            "请求需要 items=[{photo_code,label}]，或同时提供 photo_codes 与 label",
        )
    return services.correct_labels(conn, items, note=req.note)


@app.post("/api/labels/withdraw", tags=["labels"])
def withdraw_labels(req: WithdrawRequest, conn=Depends(get_db)):
    """按照片号成批撤回更正：这些照片的现行标签恢复为导入时的初审标签。

    （若要直接把某张照片置为“缺报”，请使用 /api/labels/correct 传 label=缺报。）
    """
    return services.withdraw_labels(conn, req.photo_codes, note=req.note)


@app.get("/api/labels/edits", tags=["labels"])
def label_edits(
    photo_code: str | None = Query(default=None, description="只看某张照片"),
    limit: int = Query(default=100, ge=1, le=1000),
    conn=Depends(get_db),
):
    return services.list_edits(conn, photo_code, limit)


@app.get("/api/review/statistics", tags=["review"])
def statistics(
    segment: str | None = Query(
        default=None, description="路段编号；省略则统计全部路段（并返回分段明细）"
    ),
    conn=Depends(get_db),
):
    """按路段复盘：纳入/排除点数、2×2 误判矩阵、两种顺序的分步差值与归因。"""
    return services.get_statistics(conn, segment)


@app.get("/api/review/points", tags=["review"])
def points(
    segment: str | None = Query(default=None),
    eligible_only: bool = Query(default=False, description="只返回四项均非未知的点"),
    conn=Depends(get_db),
):
    """点位级归并明细与四个交叉是否误判，供质检员下钻核对。"""
    return services.get_points(conn, segment, eligible_only=eligible_only)


@app.post("/api/admin/reset", tags=["admin"])
def reset(conn=Depends(get_db)):
    """清空全部已提交数据（仅用于本地演示/自测重复跑）。"""
    return services.reset_all(conn)
