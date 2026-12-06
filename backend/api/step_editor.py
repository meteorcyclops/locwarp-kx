"""StepEditor signing: show the cached app's expiry and force a renewal."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core.step_editor_renewal import StepEditorRenewal, StepEditorRenewalError

router = APIRouter(prefix="/api/step-editor", tags=["step-editor"])

step_editor_renewal = StepEditorRenewal()


class StepEditorRenewRequest(BaseModel):
    """Renewal reinstalls the app on the phone, so the UI must confirm."""

    confirmed: bool = False


@router.get("/renewal")
async def step_editor_renewal_status():
    return step_editor_renewal.status()


@router.post("/renewal/renew")
async def step_editor_renew(request: StepEditorRenewRequest):
    if not request.confirmed:
        raise HTTPException(status_code=428, detail={"code": "confirmation_required"})
    try:
        return await step_editor_renewal.start()
    except StepEditorRenewalError as error:
        raise HTTPException(status_code=error.status_code, detail={"code": error.code}) from error
