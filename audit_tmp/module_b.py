"""Temporary QA audit module 2."""


def format_report_row(name: str, status: str, latency_ms: int) -> str:
    return f"| {name} | {status} | {latency_ms}ms |"
