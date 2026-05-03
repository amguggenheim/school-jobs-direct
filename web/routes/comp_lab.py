"""Comp Lab — admin endpoints.

Two endpoints:
  GET  /api/admin/comp-lab/analyses  — dropdown metadata
  POST /api/admin/comp-lab/run       — run a named analysis, return memo HTML
"""
from __future__ import annotations

import logging
from typing import Optional, Union

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from starlette.concurrency import run_in_threadpool

from web.auth import require_admin
from web.services.comp_lab import (
    ANALYSIS_CATALOG, ANALYSIS_RUNNERS, PEER_GROUPS, PEER_GROUP_LABELS,
    run_analysis, run_multi_analysis,
)
from web.services.comp_memo import render_memo
from web.services.comp_summary_llm import generate_exec_summary

logger = logging.getLogger("school_jobs_direct")
router = APIRouter()


def _get_app():
    """Late import to avoid circular deps."""
    import web.app as _app
    return _app


# Aliases that map a deprecated analysis_id to a current one.
_ANALYSIS_ID_ALIASES = {
    "cagr_vs_peers": "salary_growth_vs_peers",
}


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
    # Multi-lane: accept str OR list of str.
    sample_lane: Union[str, list[str]] = Field("MA")
    year: Optional[str] = Field(None, max_length=20)
    real_wage: bool = Field(False)
    # Total-comp-snapshot stipend selector. Defaults to "sped" — the modal role
    # comparison. Other valid keys: bilingual, nbct, hard_to_fill.
    stipend_category: str = Field("sped", max_length=32)
    # Specialist Comparison Table role selector. Independent of stipend_category
    # because the picker covers a different set (sped/bilingual/nbct/esl/math/science).
    # Falls back to stipend_category when not set (backend tolerates either).
    specialist_category: Optional[str] = Field(None, max_length=32)
    # When set, the route runs each analysis_id and produces a single combined memo.
    extra_analysis_ids: Optional[list[str]] = None

    @field_validator("analysis_id")
    @classmethod
    def _valid_id(cls, v: str) -> str:
        valid = set(ANALYSIS_RUNNERS.keys())
        # Resolve alias up-front
        v = _ANALYSIS_ID_ALIASES.get(v, v)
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

    @field_validator("sample_lane")
    @classmethod
    def _bound_lanes(cls, v):
        if isinstance(v, list):
            cleaned = [str(x).strip()[:24] for x in v if str(x).strip()]
            if len(cleaned) > 6:
                raise ValueError("sample_lane list max length is 6")
            return cleaned or "MA"
        return str(v).strip() or "MA"

    @field_validator("extra_analysis_ids")
    @classmethod
    def _bound_extras(cls, v):
        if v is None:
            return v
        if len(v) > 6:
            raise ValueError("extra_analysis_ids max length is 6")
        valid = set(ANALYSIS_RUNNERS.keys())
        out = []
        for x in v:
            x2 = _ANALYSIS_ID_ALIASES.get(x, x)
            if x2 in valid:
                out.append(x2)
        return out


# ---------------------------------------------------------------------------
# GET /api/admin/comp-lab/analyses
# ---------------------------------------------------------------------------

def _load_regions_map() -> dict[str, list[str]]:
    """Group active districts by region for the frontend's region picker.

    Returns {region_label: [district_name, ...]}. Districts with no region land
    in "Other". Falls back to {} on any DB hiccup — frontend has its own
    hardcoded fallback map.
    """
    try:
        db = _get_app().db
        with db._cursor() as cur:
            cur.execute(
                "SELECT name, COALESCE(region, '') FROM districts "
                "WHERE COALESCE(active, TRUE) = TRUE ORDER BY name"
            )
            rows = cur.fetchall()
    except Exception as exc:
        logger.warning("comp_lab._load_regions_map failed: %s", exc)
        return {}
    out: dict[str, list[str]] = {}
    for name, region in rows:
        bucket = (region or "").strip() or "Other"
        out.setdefault(bucket, []).append(name)
    for k in out:
        out[k].sort()
    return out


@router.get("/api/admin/comp-lab/analyses")
async def list_analyses(_: None = Depends(require_admin)):
    """Return the analysis catalog + peer-group catalog for the dropdown.

    Each catalog entry includes `needs: list[str]` (the input fields the
    frontend should ask the user for) and optionally `hr_only: bool` for
    HR-gated analyses (e.g. cost_of_parity). The frontend uses these to
    render input hints and to hide HR-only analyses from union users.
    """
    regions = await run_in_threadpool(_load_regions_map)
    # Pass through `needs` and `hr_only` so the frontend can render input
    # hints. Catalog entries already include these (see comp_lab.ANALYSIS_CATALOG).
    return {
        "analyses": ANALYSIS_CATALOG,
        "peer_groups": [
            {"id": k, "label": PEER_GROUP_LABELS.get(k, k), "districts": v}
            for k, v in PEER_GROUPS.items()
        ],
        "regions": regions,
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

    # Resolve analysis_id alias
    analysis_id = _ANALYSIS_ID_ALIASES.get(body.analysis_id, body.analysis_id)

    # HR-only gate. cost_of_parity is HR-only (per ANALYSIS_CATALOG); the
    # service layer enforces this in run_multi_analysis, but for the
    # single-run endpoint we enforce here to keep behavior consistent.
    hr_only_ids = {c["id"] for c in ANALYSIS_CATALOG if c.get("hr_only")}
    if analysis_id in hr_only_ids and body.view != "district":
        raise HTTPException(
            status_code=403,
            detail=f"{analysis_id} is HR-only; not available for view={body.view!r}",
        )

    # Build the list of analyses to run (primary + any extras)
    ids_to_run = [analysis_id]
    for extra in body.extra_analysis_ids or []:
        if extra and extra not in ids_to_run:
            ids_to_run.append(extra)
    # Drop HR-only extras for non-HR views (don't error — silently skip,
    # batch-friendly).
    if body.view != "district":
        ids_to_run = [aid for aid in ids_to_run if aid not in hr_only_ids]

    def _do_one(aid: str) -> dict:
        return run_analysis(
            db,
            analysis_id=aid,
            district=body.district,
            peer_set=body.peer_set,
            peer_districts=body.peer_districts,
            sample_exp=body.sample_exp,
            sample_lane=body.sample_lane,
            year=body.year,
            real_wage=body.real_wage,
            stipend_category=body.stipend_category,
            specialist_category=body.specialist_category,
        )

    results: list[dict] = []
    try:
        for aid in ids_to_run:
            payload = await run_in_threadpool(_do_one, aid)
            results.append(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("comp_lab.run failed (%s): %s", body.analysis_id, exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Comp Lab analysis failed.")

    # Generate exec summary (Gemini, optional — falls back silently to None)
    try:
        exec_md = await run_in_threadpool(generate_exec_summary, results, body.view)
    except Exception as exc:
        logger.warning("comp_lab: exec-summary failed: %s", exc)
        exec_md = None

    # Render primary memo with exec summary at top
    primary = results[0]
    memo_html = render_memo(primary, view=body.view, exec_summary_md=exec_md, district=body.district)

    return {
        "analysis_id": analysis_id,
        "view": body.view,
        "data": primary,
        "data_all": results,
        "html": memo_html,
        "exec_summary": exec_md or "",
    }


# ---------------------------------------------------------------------------
# POST /api/admin/comp-lab/run-multi  — multi-analysis with year/exp ranges
# ---------------------------------------------------------------------------


class CompLabRunMultiRequest(BaseModel):
    analysis_ids: list[str] = Field(..., min_length=1, max_length=3)
    district: str = Field(..., min_length=1, max_length=200)
    peer_set: str = Field("denver_metro_large", min_length=1, max_length=64)
    peer_districts: Optional[list[str]] = None
    view: str = Field("district", min_length=1, max_length=16)
    # Single experience point. Defaults to 5 to match the rest of the surface.
    sample_exp: Optional[int] = Field(None, ge=0, le=50)
    # Deprecated range aliases — kept so older clients that send start/end
    # don't 400 mid-flight. If set, `start` wins; midpoint is no longer used.
    sample_exp_start: Optional[int] = Field(None, ge=0, le=50)
    sample_exp_end: Optional[int] = Field(None, ge=0, le=50)
    sample_lane: Union[str, list[str]] = Field("MA")
    year_start: Optional[str] = Field(None, max_length=20)
    year_end: Optional[str] = Field(None, max_length=20)
    real_wage: bool = Field(False)
    stipend_category: str = Field("sped", max_length=32)
    specialist_category: Optional[str] = Field(None, max_length=32)

    @field_validator("analysis_ids")
    @classmethod
    def _valid_ids(cls, v: list[str]) -> list[str]:
        if len(v) > 3:
            raise ValueError("analysis_ids max length is 3")
        valid = set(ANALYSIS_RUNNERS.keys())
        out: list[str] = []
        for x in v:
            x2 = _ANALYSIS_ID_ALIASES.get(x, x)
            if x2 not in valid:
                raise ValueError(f"unknown analysis_id: {x!r}")
            out.append(x2)
        return out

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

    @field_validator("sample_lane")
    @classmethod
    def _bound_lanes(cls, v):
        if isinstance(v, list):
            cleaned = [str(x).strip()[:24] for x in v if str(x).strip()]
            if len(cleaned) > 6:
                raise ValueError("sample_lane list max length is 6")
            return cleaned or "MA"
        return str(v).strip() or "MA"


@router.post("/api/admin/comp-lab/run-multi")
async def run_comp_lab_multi(
    body: CompLabRunMultiRequest,
    _: None = Depends(require_admin),
):
    """Run a batch of analyses with optional year + experience ranges.

    Returns {results: [...]} — one entry per analysis_id, in order. Failed
    analyses surface as {error: str, analysis_id, data_sufficient: false}
    rather than aborting the batch.
    """
    db = _get_app().db

    # Default year_start to year_end - 3 if only year_end given. The most
    # reliable salary-history window we have for most districts is the
    # past 3 years.
    if not body.year_start and body.year_end:
        try:
            y = body.year_end.split("-")[0]
            body.year_start = f"{int(y)-3}-{int(y)-2}"
        except (ValueError, IndexError):
            pass

    # Resolve sample_exp from the canonical field or the deprecated range
    # aliases (start wins, then end). Default 5 if nothing set.
    if body.sample_exp is not None:
        eff_exp = int(body.sample_exp)
    elif body.sample_exp_start is not None:
        eff_exp = int(body.sample_exp_start)
    elif body.sample_exp_end is not None:
        eff_exp = int(body.sample_exp_end)
    else:
        eff_exp = 5

    try:
        results = await run_in_threadpool(
            run_multi_analysis,
            db,
            analysis_ids=body.analysis_ids,
            district=body.district,
            peer_set=body.peer_set,
            peer_districts=body.peer_districts,
            sample_exp=eff_exp,
            sample_lane=body.sample_lane,
            year_start=body.year_start,
            year_end=body.year_end,
            real_wage=body.real_wage,
            stipend_category=body.stipend_category,
            specialist_category=body.specialist_category,
            view=body.view,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.error("comp_lab.run-multi failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail="Comp Lab multi-analysis failed.")

    # Render each successful payload to memo HTML so the frontend can drop it
    # straight into the DOM. Failed slots keep their {error, ...} shape and
    # the frontend renders a red-error banner for them.
    def _render_one(payload: dict) -> str:
        try:
            return render_memo(payload, view=body.view, district=body.district)
        except Exception as exc:  # noqa: BLE001 — never let render kill the batch
            logger.warning("comp_lab.run-multi: render failed for %s: %s",
                           payload.get("analysis_id") or payload.get("title"), exc)
            return ""

    rendered: list[dict] = []
    for slot in results:
        if isinstance(slot, dict) and "error" not in slot:
            html = await run_in_threadpool(_render_one, slot)
            slot = dict(slot)
            slot["html"] = html
        rendered.append(slot)
    return {"results": rendered}
