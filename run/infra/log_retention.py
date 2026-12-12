"""Structured log retention policy shared by the runtime and updater."""

DEFAULT_RETENTION_DAYS = 90


def log_retention_from_config(document: object) -> int:
    cron = document.get("cron") if isinstance(document, dict) else None
    days = cron.get("log_retention_days") if isinstance(cron, dict) else None
    return days if type(days) is int and days >= 0 else DEFAULT_RETENTION_DAYS
