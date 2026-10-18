"""Persona project ledger: its changes, evals and model calls, with one-click revert."""
import os
import sys

from fastapi import APIRouter, HTTPException
from fastapi.responses import RedirectResponse

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "persona"))
import ledger  # noqa: E402

router = APIRouter()


@router.get("/persona")
async def page():
    return RedirectResponse(url="static/persona.html")


@router.get("/persona/changes")
async def changes():
    return ledger.changes()


@router.get("/persona/calls")
async def calls(limit: int = 50):
    return ledger.calls(limit)


@router.get("/persona/shadow")
async def shadow(limit: int = 50):
    import shadow as sh  # lazy: the shadow runner pulls in the whole persona package
    rows = sh.shadowed()
    return {"summary": sh.summary(rows), "rows": rows[-limit:][::-1]}


@router.post("/persona/revert/{change_id}")
async def revert(change_id: str):
    if not any(c["id"] == change_id for c in ledger.changes()):
        raise HTTPException(404, f"No change {change_id}")
    try:
        return {"revert_commit": ledger.revert(change_id, by="dashboard")}
    except RuntimeError as exc:
        raise HTTPException(409, str(exc))
