"""Comp Lab — admin endpoints.

Two endpoints:
  GET  /api/admin/comp-lab/analyses  — dropdown metadata
  POST /api/admin/comp-lab/run       — run a named analysis, return memo HTML
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from starlette.concurrency import run_in_threadpool

from web.auth import require_admin
from web.services.comp_lab import (
    ANALYSIS_CATALOG, PEER_GROUPS, PEER_GROUP_LABELS, run_analysis,
)
from web.services.comp_memo import render_memo

logger = logging.getLogger("school_jobs_direct")
router = APIRouter()


def _get_app():
    """Late import to avoid circular deps."""
    import web.app as _app
    return _app


# ---------------------------------------------------------------------------
# Pydantic request body
# ---------------------------------------------------------------------------

class CompLabRunRequest(BaseModel):
    analysis_id: str = Field(..., min_length=1, max_length=64)
    district: str = Field(..., min_length=1, max_length=200)
    peer_set: str = Field("denver_metro_large", min_length=1, max_length=64)
    peer_districts: Optional[list[str]] = None
    view: str = Field("district", min_length=1, max_length=16)
    sample_exp: int = Field(5, ge=0, le=50)
    sample_lane: str = Field("MA", min_length=1, max_length=16)
    year: Optional[str] = Field(None, max_length=20)

    @field_validator("analysis_id")
    @classmethod
    def _valid_id(cls, v: str) -> str:
        valid = {a["id"] for a in ANALYSIS_CATALOG}
        if v not in valid:
            raise ValueError(f"unknown analysis_id; must be one of {sorted(valid)}")
        return v

    @field_validator("view")
    @classmethod
    def _valid_view(cls, v: str) -> str:
        v = (v or "district").lower()
        if v not in ("district", "union"):
            raise ValueError("view must be 'district' or 'union'")
        return v

    @field_validator("peer_set")
    @classmethod
    def _valid_peer_set(cls, v: str) -> str:
        if v == "custom":
            return v
        if v not in PEER_GROUPS:
            raise ValueError(f"unknown peer_set; must be 'custom' or one of {sorted(PEER_GROUPS)}")
        return v

    @field_validator("peer_districts")
    @classmethod
    def _bound_peers(cls, v):
        if v is None:
            return v
        if len(v) > 25:
            raise ValueError("peer_districts max length is 25")
        return [str(x)[:200] for x in v if x]


# ---------------------------------------------------------------------------
# GET /api/admin/comp-lab/analyses
# ---------------------------------------------------------------------------

@router.get("/api/admin/comp-lab/analyses")
async def list_analyses(_: None = Depends(require_admin)):
    """Return the analysis catalog + peer-group catalog for the dropdown."""
    return {
        "analyses": ANALYSIS_CATALOG,
        "peer_groups": [
            {"id": k, "label": PEER_GROUP_LABELS.get(k, k), "districts": v}
            for k, v in PEER_GROUPS.items()
        ],
    }


# ---------------------------------------------------------------------------
# POST /api/admin/comp-lab/run
# ---------------------------------------------------------------------------

@router.post("/api/admin/comp-lab/run")
async def run_comp_lab(
    body: CompLabRunRequest,
    _: None = Depends(require_admin),
):
    """Run a named comp analysis and return the memo HTML + structured data."""
    db = _get_app().db

    def _do() -> dict:
        return run_analysis(
            db,
            analysis_id=body.analysis_id,
            district=body.district,
            peer_set=body.peer_set,
            peer_districts=body.peer_districts,
            sample_exp=body.sample_exp,
            sample_lane=body.sample_lane,
            year=body.year,
        )

    try:
        payload = await run_in_threadpool(_do)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("comp_lab.run failed (%s): %s", body.analysis_id, exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Comp Lab analysis failed.")

    memo_html = render_memo(payload, view=body.view)
    return {
        "analysis_id": body.analysis_id,
        "view": body.view,
        "data": payload,
        "html": memo_html,
    }
