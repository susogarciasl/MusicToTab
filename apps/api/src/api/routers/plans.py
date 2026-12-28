"""«Ahora quiero…»: pedir un resultado y que se hagan solos los pasos que faltan."""

from fastapi import APIRouter, Request, status

from api.deps import SessionDep
from api.plans import create_plan, describe_plan
from api.routers.jobs import job_response, wake_plans
from api.routers.projects import OwnedProject
from api.schemas import PlanResponse, WantRequest, WantResponse

router = APIRouter(prefix="/v1", tags=["plans"])


@router.post("/projects/{project_id}/plan", response_model=PlanResponse)
async def preview_plan(body: WantRequest, project: OwnedProject, session: SessionDep):
    """Qué falta para conseguirlo, cuánto tardará y qué se sustituye. No cambia nada."""
    return await describe_plan(session, project, body)


@router.post(
    "/projects/{project_id}/requests",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=WantResponse,
)
async def request_result(
    body: WantRequest, project: OwnedProject, session: SessionDep, request: Request
):
    """Apunta los pasos que faltan; empiezan solos, detrás de lo que ya esté en marcha."""
    plan_id, jobs = await create_plan(session, project, body)
    response = WantResponse(plan_id=plan_id, jobs=[job_response(job) for job in jobs])
    wake_plans(request.app)
    return response
