import logging

from fastapi import APIRouter, HTTPException

from app.models.lab import Exercise, LabDefinition
from app.services.clab_manager import clab_manager
from app.services.lab_registry import get_lab, list_labs

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/labs", tags=["labs"])

_SVG_TOPOLOGY_NAME = "svg-topology.tsx"


@router.get("")
def get_labs() -> list[dict]:
    """List all available labs (summary without formula details)."""
    return [lab.model_dump() for lab in list_labs()]


def _lab_workdir(lab: LabDefinition) -> str:
    path = (lab.path or "").strip()
    if not path and lab.formula.clab:
        path = (lab.formula.clab.path or "").strip()
    return path.rstrip("/")


@router.get("/{lab_id}/svg-topology")
def get_lab_svg_topology(lab_id: str) -> dict:
    """Return `{lab.path}/docs/svg-topology.tsx` from the lab host when present."""
    lab = get_lab(lab_id)
    if not lab:
        raise HTTPException(status_code=404, detail="Lab not found")

    workdir = _lab_workdir(lab)
    if not workdir:
        return {"exists": False, "source": None, "path": None}

    remote_path = f"{workdir}/docs/{_SVG_TOPOLOGY_NAME}"
    try:
        source = clab_manager.read_text_file(remote_path)
    except ValueError as exc:
        logger.warning("Rejected svg topology path for %s: %s", lab_id, exc)
        raise HTTPException(status_code=400, detail="Invalid lab path") from exc
    except Exception:
        logger.exception("Failed to read svg topology for %s at %s", lab_id, remote_path)
        return {"exists": False, "source": None, "path": remote_path}

    return {
        "exists": source is not None,
        "source": source,
        "path": remote_path,
    }


@router.get("/{lab_id}")
def get_lab_by_id(lab_id: str) -> LabDefinition:
    """Get a lab definition including its exercise list and container formula."""
    lab = get_lab(lab_id)
    if not lab:
        raise HTTPException(status_code=404, detail="Lab not found")
    return lab


@router.get("/{lab_id}/exercises")
def get_lab_exercises(lab_id: str) -> list[Exercise]:
    """Get the exercise list for a specific lab."""
    lab = get_lab(lab_id)
    if not lab:
        raise HTTPException(status_code=404, detail="Lab not found")
    return lab.exercises
