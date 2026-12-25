from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.kubernetes import ClusterReadOnlyError, require_cluster_write
from app.core.monitor import (
    ClusterHealConflict,
    ClusterScanError,
    auto_heal_enabled,
    effective_incident_details,
    execute_self_healing,
    monitor_settings,
    scan_cluster_for_anomalies,
    send_webhook_notification,
)
from app.models.audit import ClusterIncident

router = APIRouter(prefix="/incidents", tags=["incidents"])


class HealRequest(BaseModel):
    initiated_by: str = "user"


class MonitorSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    auto_heal_enabled: bool | None = None
    scan_interval_seconds: int | None = None


@router.get("")
async def list_incidents(
    status: str | None = Query("open", description="open, resolved, dismissed, or all"),
    severity: str | None = Query(None, description="critical, warning, info"),
    namespace: str | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    """List cluster incidents sorted by newest first."""
    stmt = select(ClusterIncident).order_by(ClusterIncident.created_at.desc())

    if status and status != "all":
        stmt = stmt.where(ClusterIncident.status == status)

    if severity:
        stmt = stmt.where(ClusterIncident.severity == severity)

    if namespace:
        stmt = stmt.where(ClusterIncident.namespace == namespace)

    stmt = stmt.limit(limit)
    result = await db.execute(stmt)
    incidents = result.scalars().all()

    return [
        {
            "id": inc.id,
            "title": inc.title,
            "namespace": inc.namespace,
            "severity": inc.severity,
            "source": inc.source,
            "details": effective_incident_details(inc),
            "status": inc.status,
            "created_at": inc.created_at.isoformat() if inc.created_at else None,
        }
        for inc in incidents
    ]


@router.get("/stats")
async def get_incident_stats(db: AsyncSession = Depends(get_db)):
    """Summary counts of incidents across cluster."""
    # Count open, critical, warning, resolved
    open_count = await db.scalar(select(func.count(ClusterIncident.id)).where(ClusterIncident.status == "open")) or 0

    critical_count = (
        await db.scalar(
            select(func.count(ClusterIncident.id)).where(
                ClusterIncident.status == "open",
                ClusterIncident.severity == "critical",
            )
        )
        or 0
    )

    warning_count = (
        await db.scalar(
            select(func.count(ClusterIncident.id)).where(
                ClusterIncident.status == "open",
                ClusterIncident.severity == "warning",
            )
        )
        or 0
    )

    resolved_count = (
        await db.scalar(
            select(func.count(ClusterIncident.id)).where(ClusterIncident.status.in_(["resolved", "dismissed"]))
        )
        or 0
    )

    return {
        "open": open_count,
        "critical": critical_count,
        "warning": warning_count,
        "resolved": resolved_count,
        "auto_heal_enabled": auto_heal_enabled(),
    }


@router.post("/scan")
async def trigger_scan(db: AsyncSession = Depends(get_db)):
    """Trigger an immediate scan for cluster anomalies."""
    try:
        anomalies = await scan_cluster_for_anomalies(db)
    except ClusterScanError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return {
        "status": "success",
        "anomalies_detected": len(anomalies),
        "anomalies": anomalies,
    }


@router.post("/{incident_id}/heal")
async def heal_incident_endpoint(
    incident_id: int,
    req: HealRequest = HealRequest(),
    db: AsyncSession = Depends(get_db),
):
    """Trigger self-healing action for a specific incident."""
    try:
        result = await execute_self_healing(
            db=db,
            incident_id=incident_id,
            initiated_by=req.initiated_by,
        )
        return result
    except ClusterReadOnlyError:
        raise
    except ClusterHealConflict as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{incident_id}/dismiss")
async def dismiss_incident(
    incident_id: int,
    db: AsyncSession = Depends(get_db),
):
    """Mark an incident as dismissed/resolved without remediation."""
    stmt = select(ClusterIncident).where(ClusterIncident.id == incident_id)
    result = await db.execute(stmt)
    incident = result.scalar_one_or_none()

    if not incident:
        raise HTTPException(status_code=404, detail="Incident not found")

    incident.status = "dismissed"
    details = dict(incident.details or {})
    details["dismissed_at"] = datetime.now(UTC).isoformat()
    details["resolution_note"] = "Dismissed by user"
    incident.details = details

    await db.commit()
    return {"status": "success", "message": f"Incident {incident_id} dismissed"}


@router.get("/settings")
async def get_monitor_settings():
    """Get background monitor and auto-heal configuration."""
    return {
        **monitor_settings,
        "auto_heal_enabled": auto_heal_enabled(),
        "webhook_configured": bool(settings.incident_webhook_url),
    }


@router.post("/settings")
async def update_monitor_settings(update_data: MonitorSettingsUpdate):
    """Update background monitor and auto-heal configuration."""
    if update_data.auto_heal_enabled:
        require_cluster_write()
    if update_data.auto_heal_enabled is not None:
        monitor_settings["auto_heal_enabled"] = update_data.auto_heal_enabled
    if update_data.scan_interval_seconds is not None:
        monitor_settings["scan_interval_seconds"] = max(5, update_data.scan_interval_seconds)
    return await get_monitor_settings()


@router.post("/test-webhook")
async def test_webhook():
    """Send a test notification to the configured webhook URL."""
    if not settings.incident_webhook_url:
        raise HTTPException(status_code=400, detail="No incident webhook configured on the backend")
    ok = await send_webhook_notification(
        title="K8Pilot Test Alert",
        message="This is a test notification from K8Pilot Incident Command Center.",
        severity="warning",
        namespace="default",
    )
    if not ok:
        raise HTTPException(status_code=502, detail="Failed to deliver test webhook")
    return {"status": "success", "message": "Test webhook delivered"}
