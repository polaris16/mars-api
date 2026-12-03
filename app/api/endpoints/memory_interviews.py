"""[新增] 访谈生成任务、待答问题和分段回答。"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Path, Query, Response
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.api.dependencies import CurrentUser, PaginateOnly
from app.db.database import get_db
from app.schemas.benefits import BenefitPage
from app.schemas.list_sort import IdSort
from app.schemas.memory import PG_BIGINT_MAX
from app.schemas.memory_interview import (
    InterviewComplete, InterviewFragments, InterviewJobView, InterviewQuestionDetail,
    InterviewQuestionView, InterviewRetry, InterviewStatus,
)
from app.services import memory_interview_service as service

router = APIRouter(tags=["AI 延展访谈"])
Q = "/users/me/memory-interview-questions"
J = "/users/me/memory-interview-jobs"
Id = Annotated[int, Path(gt=0, le=PG_BIGINT_MAX)]
Db = Annotated[Session, Depends(get_db)]
RequestKey = Annotated[UUID | None, Header(alias="Idempotency-Key")]


@router.post("/recording-sessions/{session_id}/interview-jobs", response_model=InterviewJobView,
             status_code=202)
def generate_interview(session_id: Id, body: InterviewFragments, user: CurrentUser, db: Db,
                       request_key: RequestKey = None):
    owner = inspect(user).identity[0]
    with db.begin():
        root = service.story(db, session_id, owner, lock=True)
        job = service.request_generation(db, root, body.fragment_ids,
                                         allow_external=body.allow_external_processing,
                                         request_key=request_key)
        return service.job_view(job)


@router.get(J + "/{job_id}", response_model=InterviewJobView)
def get_interview_job(job_id: Id, user: CurrentUser, db: Db):
    return service.get_job(db, inspect(user).identity[0], job_id)


@router.post(J + "/{job_id}/retry", response_model=InterviewJobView, status_code=202)
def retry_interview_job(job_id: Id, user: CurrentUser, db: Db, body: InterviewRetry | None = None,
                        request_key: RequestKey = None):
    return service.retry(db, inspect(user).identity[0], job_id, body or InterviewRetry(), request_key)


@router.get(Q, response_model=BenefitPage[InterviewQuestionView])
def list_interview_questions(
    user: CurrentUser, db: Db, response: Response,
    root_session_id: Annotated[int | None, Query(gt=0, le=PG_BIGINT_MAX)] = None,
    status: Annotated[list[InterviewStatus] | None, Query()] = None,
    page: Annotated[int, Query(ge=1, le=2**31 - 1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    sort: IdSort = "default", paginate: PaginateOnly = True,
):
    response.headers["Cache-Control"] = "no-store"
    return service.list_questions(db, inspect(user).identity[0], root_session_id,
                                  status, page, page_size, sort)


@router.get(Q + "/{question_id}", response_model=InterviewQuestionDetail)
def get_interview_question(question_id: Id, user: CurrentUser, db: Db, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return service.detail(db, inspect(user).identity[0], question_id)


@router.post(Q + "/{question_id}/start-answer", response_model=InterviewQuestionView, status_code=201)
def start_interview_answer(question_id: Id, user: CurrentUser, db: Db, response: Response):
    row, created = service.start_answer(db, inspect(user).identity[0], question_id)
    response.status_code = 201 if created else 200
    return row


@router.post(Q + "/{question_id}/complete-answer", response_model=InterviewQuestionView,
             status_code=202)
def finish_interview_answer(question_id: Id, body: InterviewComplete, user: CurrentUser, db: Db,
                            request_key: RequestKey = None):
    # 每题仅接受一次最终提交，相同请求即使在换设备后也可重放。
    return service.complete_answer(db, inspect(user).identity[0], question_id, body)


@router.post(Q + "/{question_id}/skip", response_model=InterviewQuestionView)
def skip_interview_question(question_id: Id, user: CurrentUser, db: Db):
    return service.skip(db, inspect(user).identity[0], question_id)
