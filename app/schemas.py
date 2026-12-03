"""API 请求/响应模型。"""
from datetime import date
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class UrlImportRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2000)


class JobCreateRequest(BaseModel):
    question: str = Field(min_length=4, max_length=2000)
    dimensions: str | None = Field(default=None, max_length=2000)
    cutoff_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    source_ids: list[str] = Field(default_factory=list, max_length=50)
    mode: Literal['research', 'materials'] = 'materials'
    subjects: list[str] = Field(default_factory=list, max_length=10)
    period_start: str | None = None
    period_end: str | None = None
    autostart: bool = True

    @field_validator('question')
    @classmethod
    def meaningful_question(cls, value):
        value = value.strip()
        if len(value) < 4:
            raise ValueError('研究问题至少四个有效字符')
        return value

    @field_validator('cutoff_date', 'period_start', 'period_end')
    @classmethod
    def real_date(cls, value):
        if value is not None:
            try:
                date.fromisoformat(value)
            except (TypeError, ValueError):
                raise ValueError('日期必须为有效的 YYYY-MM-DD')
            if len(value) != 10:
                raise ValueError('日期必须为有效的 YYYY-MM-DD')
        return value

    @field_validator('subjects')
    @classmethod
    def clean_subjects(cls, values):
        result = []
        for value in values:
            cleaned = value.strip()
            if not cleaned or len(cleaned) > 200:
                raise ValueError('研究对象必须为 1-200 字符')
            if cleaned not in result:
                result.append(cleaned)
        return result

    @model_validator(mode='after')
    def coherent_request(self):
        if self.mode == 'materials' and not self.source_ids:
            raise ValueError('材料模式至少选择一份材料；主动获取来源请使用研究模式')
        if self.period_start and self.period_end and self.period_start > self.period_end:
            raise ValueError('研究期间开始日期不能晚于结束日期')
        self.source_ids = list(dict.fromkeys(self.source_ids))
        return self


class SourceUploaded(BaseModel):
    filename: str
    source_id: str | None = None
    status: str = "error"
    message: str = ""
    deduplicated: bool = False


class WorkspaceOpenRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    preferred_conversation_id: str | None = Field(default=None, min_length=1, max_length=100)


class ConversationMessageRequest(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    source_ids: list[str] | None = Field(default=None, max_length=50)
    request_id: str | None = Field(default=None, min_length=8, max_length=80, pattern=r'^[A-Za-z0-9_-]+$')

    @field_validator('content')
    @classmethod
    def nonempty_message(cls, value):
        value = value.strip()
        if not value:
            raise ValueError('请输入消息')
        return value

    @field_validator('source_ids')
    @classmethod
    def unique_sources(cls, value):
        if value is None:
            return None
        if any(not source.strip() for source in value):
            raise ValueError('材料ID不能为空')
        return list(dict.fromkeys(value))


class InvestorProfileUpdateRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    fields: dict = Field(min_length=1, max_length=12)
    source_message_id: int | None = Field(default=None, gt=0, strict=True)
