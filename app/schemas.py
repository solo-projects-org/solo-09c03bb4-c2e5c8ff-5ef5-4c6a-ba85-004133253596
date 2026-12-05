"""Pydantic 请求模型。标签取值在服务层做中英文归一化，故这里先按字符串接收。"""

from __future__ import annotations

from pydantic import BaseModel, Field, model_validator


class PhotoIn(BaseModel):
    photo_code: str = Field(min_length=1, max_length=64, description="照片编号")
    segment: str = Field(min_length=1, max_length=128, description="路段")
    point_id: str = Field(min_length=1, max_length=128, description="巡检点位")
    old_pred: str = Field(min_length=1, max_length=32,
                          description="旧版预测：有裂缝/无裂缝/缺报（或 crack/no_crack/missing）")
    new_pred: str = Field(min_length=1, max_length=32, description="新版预测，取值同上")
    initial_label: str = Field(min_length=1, max_length=32, description="初审标签，取值同上")


class ImportRequest(BaseModel):
    batch_name: str = Field(default="导入批次", max_length=128)
    batch_no: str | None = Field(
        default=None, max_length=64,
        description="导入批号（可选；缺省由服务生成 B000001 形式。补发接口凭它或批次 id 定位批次）",
    )
    photos: list[PhotoIn] = Field(min_length=1)


class LabelItemIn(BaseModel):
    photo_code: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=32,
                       description="更正后的现行标签：有裂缝/无裂缝/缺报")


class CorrectRequest(BaseModel):
    # 方式一：逐照片指定标签
    items: list[LabelItemIn] | None = None
    # 方式二：对一批照片统一更正为同一标签
    photo_codes: list[str] | None = None
    label: str | None = None
    note: str | None = Field(default=None, max_length=500)


class WithdrawRequest(BaseModel):
    photo_codes: list[str] = Field(min_length=1, description="要撤回更正的照片编号")
    note: str | None = Field(default=None, max_length=500)


class ReissuePhotoIn(BaseModel):
    """补发初审标签中的单张照片。

    规范写法用 photo_code + initial_label（也接受 label / new_initial_label
    作为标签键、code 作为照片号键）；标签支持中英文与别名，服务层归一化。
    """

    photo_code: str = Field(default="", max_length=64)
    label: str | None = Field(default=None, max_length=32)
    initial_label: str | None = Field(default=None, max_length=32)
    new_initial_label: str | None = Field(default=None, max_length=32)

    @model_validator(mode="before")
    @classmethod
    def _accept_aliases(cls, data: object) -> object:
        if isinstance(data, dict):
            data = dict(data)
            if not data.get("photo_code") and data.get("code") is not None:
                data["photo_code"] = data["code"]
            if data.get("label") is None:
                for key in ("initial_label", "new_initial_label", "new_label"):
                    if data.get(key) is not None:
                        data["label"] = data[key]
                        break
        return data


class ReissueRequest(BaseModel):
    """承包方补发某导入批次的全新初审标签（该批全部照片）。

    定位批次（路径参数 batch_id 优先；body 中可再用 batch_id / batch_no /
    batch_name）与“所见初审版号” base_revision（原批为 0，每次受理 +1）。
    标签列表放在 photos（或 items）中；也兼容 labels={照片号: 标签} 的写法。
    """

    batch_id: int | None = Field(default=None, description="导入批次数字 id（/api/batches 可查）")
    batch_no: str | int | None = Field(default=None, description="导入批号（字符串或数字）")
    batch_name: str | None = Field(default=None, max_length=128, description="批次名称（精确匹配）")
    base_revision: int | None = Field(
        default=None, description="提交者所见的现行初审版号；与服务端现行版号不一致则整批 409 退回")
    # 以下为版号字段的兼容别名
    seen_revision: int | None = None
    seen_version: int | None = None
    expected_revision: int | None = None
    base_version: int | None = None
    revision: int | None = None
    version: int | None = None
    note: str | None = Field(default=None, max_length=500)
    photos: list[ReissuePhotoIn] | None = None
    items: list[ReissuePhotoIn] | None = None
    labels: dict[str, str] | list[ReissuePhotoIn] | None = None
