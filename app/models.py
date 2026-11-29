"""Pydantic request / response models.

Blank prop states are represented by JSON ``null``.  A blank means "not in
frame" and is treated as a value of its own by the continuity checker: a cut
between blank and a non-blank state is a mismatch.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _clean_state(value: Optional[str], field_name: str) -> Optional[str]:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} 不能是空字符串；未入镜请留空（null）")
    return cleaned


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# --------------------------------------------------------------------------
# Request bodies
# --------------------------------------------------------------------------
class SceneUpdate(RequestModel):
    name: str = Field(min_length=1, max_length=120, description="场次名称")


class PropCreate(RequestModel):
    name: str = Field(min_length=1, max_length=80, description="道具名称，整场唯一")


class PropUpdate(RequestModel):
    name: str = Field(min_length=1, max_length=80, description="新的道具名称")


class ShotCreate(RequestModel):
    label: Optional[str] = Field(
        default=None,
        max_length=80,
        description="镜头标签；留空自动生成为「镜头 N」",
    )


class ShotUpdate(RequestModel):
    label: Optional[str] = Field(
        default=None,
        max_length=80,
        description="镜头标签；传 null 或空串恢复自动标签",
    )


class TakeCreate(RequestModel):
    label: Optional[str] = Field(
        default=None,
        max_length=80,
        description="素材标签；留空自动生成为「N + 字母」，如 1A",
    )
    props: list["TakePropInput"] = Field(
        default_factory=list,
        description="可选的初始道具记录；也可创建后再逐条更正",
    )

    @model_validator(mode="after")
    def _unique_props(self) -> "TakeCreate":
        ids = [item.prop_id for item in self.props]
        if len(ids) != len(set(ids)):
            raise ValueError("同一条素材里同一件道具只能有一条记录")
        return self


class TakeUpdate(RequestModel):
    label: Optional[str] = Field(default=None, max_length=80)


class TakePropInput(RequestModel):
    prop_id: int = Field(gt=0, description="道具 id")
    head: Optional[str] = Field(default=None, max_length=120, description="片头状态；未入镜留空")
    tail: Optional[str] = Field(default=None, max_length=120, description="片尾状态；未入镜留空")
    changeable: bool = Field(
        default=False,
        description="本条内该道具是否允许变化；未标记时片头片尾必须一致",
    )

    @field_validator("head")
    @classmethod
    def _head(cls, value: Optional[str]) -> Optional[str]:
        return _clean_state(value, "head")

    @field_validator("tail")
    @classmethod
    def _tail(cls, value: Optional[str]) -> Optional[str]:
        return _clean_state(value, "tail")


class TakePropUpdate(RequestModel):
    head: Optional[str] = Field(default=None, max_length=120, description="片头状态；未入镜留空")
    tail: Optional[str] = Field(default=None, max_length=120, description="片尾状态；未入镜留空")
    changeable: bool = Field(
        default=False,
        description="本条内该道具是否允许变化",
    )

    @field_validator("head")
    @classmethod
    def _head(cls, value: Optional[str]) -> Optional[str]:
        return _clean_state(value, "head")

    @field_validator("tail")
    @classmethod
    def _tail(cls, value: Optional[str]) -> Optional[str]:
        return _clean_state(value, "tail")


class LockRequest(RequestModel):
    take_id: int = Field(gt=0, description="要锁定（或改选）的素材 id")


TakeCreate.model_rebuild()


# --------------------------------------------------------------------------
# Response bodies
# --------------------------------------------------------------------------
class LimitsOut(BaseModel):
    max_props: int = 3
    max_shots: int = 8
    max_takes_per_shot: int = 3


class PropOut(BaseModel):
    id: int
    position: int
    name: str


class PropRecordOut(BaseModel):
    prop_id: int
    prop_name: str
    head: Optional[str] = Field(description="片头状态；null = 未入镜")
    tail: Optional[str] = Field(description="片尾状态；null = 未入镜")
    changeable: bool
    recorded: bool = Field(description="是否在库中存有该道具的记录行")
    within_take_consistent: bool = Field(description="未标可变时片头片尾是否一致")


class TakeOut(BaseModel):
    id: int
    position: int
    label: str
    locked: bool
    consistent: bool = Field(description="本条自身是否通过首尾一致检查")
    prop_records: list[PropRecordOut]


class ShotOut(BaseModel):
    id: int
    position: int
    label: str
    locked_take_id: Optional[int]
    takes: list[TakeOut]


class LockOut(BaseModel):
    shot_id: int
    shot_position: int
    shot_label: str
    take_id: int
    take_position: int
    take_label: str
    locked_at: str


class SelectionItemOut(BaseModel):
    shot_id: int
    shot_position: int
    shot_label: str
    take_id: int
    take_position: int
    take_label: str
    locked: bool
    head_states: dict[str, Optional[str]] = Field(description="按道具名列出片头状态")
    tail_states: dict[str, Optional[str]] = Field(description="按道具名列出片尾状态")


class PlanReasonOut(BaseModel):
    code: str
    message: str
    shot_id: Optional[int] = None
    shot_position: Optional[int] = None
    take_id: Optional[int] = None
    take_label: Optional[str] = None
    cut_position: Optional[int] = Field(
        default=None,
        description="失败接点左侧镜头的位置（右侧为 cut_position + 1）",
    )
    prop_name: Optional[str] = None
    left_state: Optional[str] = None
    right_state: Optional[str] = None
    segment_witness: Optional["SegmentWitnessOut"] = Field(
        default=None,
        description="NO_GLOBAL_SELECTION 时给出的冲突连续镜头与中间镜头两侧选法见证",
    )


class WitnessTakeOptionOut(BaseModel):
    middle_take: SelectionItemOut = Field(description="中间镜头上本条候选素材")
    selection: list[SelectionItemOut] = Field(
        description="用该中间素材接完该侧（左段或右段）的一整套选法，含中间镜头"
    )


class SegmentWitnessOut(BaseModel):
    start_position: int = Field(description="最短冲突连续镜头的首镜位置")
    end_position: int = Field(description="最短冲突连续镜头的末镜位置")
    middle_shot_id: int
    middle_shot_position: int
    middle_shot_label: str
    left_finishing_takes: list[WitnessTakeOptionOut] = Field(
        description="中间镜头上能接完左段的全部素材，每条附一套左段选法"
    )
    right_finishing_takes: list[WitnessTakeOptionOut] = Field(
        description="中间镜头上能接完右段的全部素材，每条附一套右段选法"
    )


PlanReasonOut.model_rebuild()


class PlanOut(BaseModel):
    feasible: bool = Field(description="是否存在包含全部已锁素材的一整套选法")
    locked_takes: list[LockOut]
    selection: Optional[list[SelectionItemOut]] = Field(
        description="一套包含已锁素材的完整选法；无解时为 null"
    )
    reasons: list[PlanReasonOut]


class SceneOut(BaseModel):
    id: int
    name: str
    created_at: str
    updated_at: str
    limits: LimitsOut
    props: list[PropOut]
    shots: list[ShotOut]
    locks: list[LockOut]
    plan: PlanOut


class SceneUpdateOut(BaseModel):
    id: int
    name: str
    created_at: str
    updated_at: str


class LockResultOut(BaseModel):
    changed: bool
    lock: Optional[LockOut]
    plan: PlanOut


class UnlockResultOut(BaseModel):
    changed: bool
    plan: PlanOut


class CorrectionResultOut(BaseModel):
    saved: bool
    shot_id: int
    shot_position: int
    take_id: int
    take_label: str
    record: PropRecordOut
    lock: Optional[LockOut] = Field(description="该镜原有锁片；更正后仍保留")
    plan: PlanOut


class RecordDeleteResultOut(BaseModel):
    deleted: bool
    shot_id: int
    take_id: int
    prop_id: int
    lock: Optional[LockOut]
    plan: PlanOut


class ResetResultOut(BaseModel):
    reset: bool
    scene: SceneOut


class HealthOut(BaseModel):
    status: str
    database: str
