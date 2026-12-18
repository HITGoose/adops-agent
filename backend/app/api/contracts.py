from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.models.schema import VerdictValue

ResourceId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
Category = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{1,63}$")]
CreativeText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12000)]


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AskRequest(RequestModel):
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    category: Category | None = None


class PrecheckRequest(RequestModel):
    creative_text: CreativeText | None = None
    image_description: CreativeText | None = None
    category: Category | None = None

    @model_validator(mode="after")
    def require_one(self):
        if (self.creative_text is None) == (self.image_description is None):
            raise ValueError("请提交素材文本或图片文字描述")
        return self

    @property
    def content(self) -> str:
        return self.creative_text or self.image_description


class BatchRequest(RequestModel):
    items: list[PrecheckRequest] = Field(min_length=1, max_length=100)


class AppealRequest(RequestModel):
    session_id: ResourceId


class DecideRequest(RequestModel):
    human_decision: VerdictValue | None = None
    status: Literal["处理中", "已裁决", "已关闭"] = "已裁决"
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] | None = None

    @model_validator(mode="after")
    def require_decision(self):
        if (self.status == "已裁决") != (self.human_decision is not None):
            raise ValueError("已裁决状态需要人工结论")
        return self


class VersionRequest(RequestModel):
    source_path: str = Field(min_length=3, max_length=220)
    confirmation_token: str | None = Field(default=None, max_length=2048)
