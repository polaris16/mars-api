"""[新增] AI 访谈的作答、续录和任务契约。"""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StrictBool, field_validator, computed_field

from app.schemas.memory import PG_BIGINT_MAX

InterviewStatus = Literal["pending", "in_progress", "answered", "skipped", "superseded"]
FragmentId = Annotated[int, Field(strict=True, gt=0, le=PG_BIGINT_MAX)]


class InterviewConsent(BaseModel):
    allow_external_processing: StrictBool = False


class InterviewFragments(InterviewConsent):
    fragment_ids: list[FragmentId] = Field(min_length=1, max_length=20)

    @field_validator("fragment_ids")
    @classmethod
    def unique_fragments(cls, values: list[int]) -> list[int]:
        if len(set(values)) != len(values):
            raise ValueError("片段 ID 不可重复")
        return values


class InterviewComplete(InterviewFragments):
    continue_interview: StrictBool = True


class InterviewRetry(InterviewConsent):
    fragment_ids: list[FragmentId] | None = Field(default=None, min_length=1, max_length=20)

    @field_validator("fragment_ids")
    @classmethod
    def unique_fragments(cls, values: list[int] | None) -> list[int] | None:
        return InterviewFragments.unique_fragments(values) if values is not None else None


class FamilyInterviewOptions(InterviewConsent):
    generate_interview: StrictBool = True


class InterviewJobView(BaseModel):
    id: int
    job_type: str
    status: str
    phase: str | None = None
    attempt_count: int
    max_attempts: int
    question_id: int | None = None
    next_job_id: int | None = None
    outcome: str | None = None
    error_code: str | None = None


class InterviewQuestionView(BaseModel):
    topic_id: int
    media_count: int
    id: int
    root_session_id: int
    parent_question_id: int | None
    round_no: int
    question_text: str
    status: InterviewStatus
    answer_session_id: int | None
    answer_summary: str | None
    summary_status: str
    summary_job_id: int | None
    created_at: datetime
    answered_at: datetime | None

    @computed_field
    @property
    def interview_question_id(self) -> int:
        return self.id


class InterviewReferenceView(BaseModel):
    role: str
    fragment_id: int
    source_revision_id: int | None
    draft_version_id: int | None
    draft_ranges: list[dict]


class InterviewQuestionDetail(InterviewQuestionView):
    references: list[InterviewReferenceView]
