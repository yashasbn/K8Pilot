from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, HTTPException, Query
import httpx

from app.core.config import settings

router = APIRouter(prefix="/metrics", tags=["metrics"])


@router.get("/cpu")
async def cluster_cpu():
    """Get cluster-wide CPU usage from Prometheus."""
    query = '1 - avg(rate(node_cpu_seconds_total{mode="idle"}[5m]))'
    return await _query_prometheus(query)


@router.get("/memory")
async def cluster_memory():
    """Get cluster-wide memory usage from Prometheus."""
    query = '1 - (sum(node_memory_MemAvailable_bytes) / sum(node_memory_MemTotal_bytes))'
    return await _query_prometheus(query)


@router.get("/pod-restarts")
async def pod_restarts(namespace: str = "default"):
    """Get pod restart counts."""
    query = f'sum by (pod) (kube_pod_container_status_restarts_total{{namespace="{namespace}"}})'
    return await _query_prometheus(query)


@router.get("/query")
async def custom_query(promql: str):
    """Run a custom PromQL query."""
    return await _query_prometheus(promql)


@router.get("/history")
async def metrics_history(
    metric: str = Query("cpu", description="cpu, memory, restarts, or custom"),
    range: str = Query("1h", description="1h, 6h, 24h"),
    promql: str | None = Query(None),
):
    """Execute a PromQL range query for historical time-series charts."""
    range_map = {
        "1h": (timedelta(hours=1), "60s"),
        "6h": (timedelta(hours=6), "300s"),
        "24h": (timedelta(hours=24), "900s"),
    }
    delta, step = range_map.get(range, (timedelta(hours=1), "60s"))

    query_map = {
        "cpu": '100 * (1 - avg(rate(node_cpu_seconds_total{mode="idle"}[5m])))',
        "memory": '100 * (1 - (sum(node_memory_MemAvailable_bytes) / sum(node_memory_MemTotal_bytes)))',
        "restarts": 'sum(kube_pod_container_status_restarts_total)',
    }
    target_query = promql if (metric == "custom" and promql) else query_map.get(metric, query_map["cpu"])

    end = datetime.now(timezone.utc)
    start = end - delta

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{settings.prometheus_url}/api/v1/query_range",
                params={
                    "query": target_query,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "step": step,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("status") != "success":
                return {"metric": metric, "range": range, "query": target_query, "series": []}

            results = data.get("data", {}).get("result", [])
            series = []
            if results:
                for ts, val in results[0].get("values", []):
                    try:
                        series.append({
                            "timestamp": int(float(ts)),
                            "time": datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%H:%M"),
                            "value": round(float(val), 2),
                        })
                    except (ValueError, TypeError):
                        continue

            return {
                "metric": metric,
                "range": range,
                "query": target_query,
                "series": series,
            }
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Prometheus unreachable: {e}")


async def _query_prometheus(query: str) -> dict:
    """Execute a PromQL instant query."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                f"{settings.prometheus_url}/api/v1/query",
                params={"query": query},
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("status") != "success":
                raise HTTPException(status_code=502, detail="Prometheus query failed")
            return {"query": query, "result": data["data"]["result"]}
    except httpx.HTTPError as e:
        raise HTTPException(status_code=502, detail=f"Prometheus unreachable: {e}")
