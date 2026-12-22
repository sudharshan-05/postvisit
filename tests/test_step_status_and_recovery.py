"""Steps show 'running' while they run; every interrupted run is recovered at startup."""
import uuid

import pytest

from api.repositories.consultation_repository import ConsultationRepository
from api.repositories.workflow_repository import WorkflowRepository
from src.workflow.orchestrator import WorkflowOrchestrator


@pytest.fixture
def repos(monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "")
    wf, cons = WorkflowRepository(), ConsultationRepository()
    return wf, cons, WorkflowOrchestrator(workflow_repo=wf, consultation_repo=cons)


def _run(wf, cons, status):
    cid = str(uuid.uuid4())
    cons.create(cid, "visit.wav", "audio/wav")
    wid = wf.create_workflow_run(consultation_id=cid)["id"]
    wf.update_workflow_run_status(workflow_run_id=wid, status=status, current_step=status)
    return cid, wid


def test_new_step_is_running_with_start_time(repos):
    wf, cons, _ = repos
    _, wid = _run(wf, cons, "TRANSCRIBING")
    step = wf.create_workflow_step(wid, "TRANSCRIBING", "service")
    assert step["status"] == "running"
    assert step["started_at"]


@pytest.mark.parametrize("last_step_status", ["running", "completed"])
def test_interrupted_run_is_recovered(repos, last_step_status):
    # "running": stopped mid-step. "completed": stopped between two steps,
    # which the old check (last step failed/running) never recovered.
    wf, cons, orch = repos
    cid, wid = _run(wf, cons, "EXTRACTING_MEDICAL_DATA")
    step = wf.create_workflow_step(wid, "TRANSCRIBING", "service")
    if last_step_status == "completed":
        wf.update_workflow_step(step["id"], "completed")

    assert orch.recover_pending_workflows() >= 1
    assert wf.get_workflow_run(wid)["status"] == "NEEDS_REVIEW"
    assert cons.get_by_id(cid)["status"] == "failed"
    final_step = wf.get_workflow_steps(wid)[-1]
    assert final_step["status"] == ("failed" if last_step_status == "running" else "completed")
