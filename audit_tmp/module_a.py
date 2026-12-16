"""Temporary QA audit module 1."""

AUDIT_MARKER = "MCP_QA_AUDIT_20261216_PATCHED"


def compute_metrics(values: list[float]) -> dict[str, float]:
    if not values:
        return {"count": 0.0, "sum": 0.0, "avg": 0.0}
    total = sum(values)
    return {"count": float(len(values)), "sum": total, "avg": total / len(values)}
