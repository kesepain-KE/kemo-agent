"""Execution budgets for one Shell job, not for its submission or status call."""

SHELL_DEFAULT_CAP = 3600
SHELL_BACKGROUND_CAP = 24 * 3600
SHELL_HEARTBEAT_INTERVAL = 3600


def shell_run_timeout(
    timeout: int | None, default: float, *, background: bool, no_timeout: bool,
) -> float | None:
    if no_timeout:
        if timeout is not None:
            raise ValueError("timeout 和 no_timeout 不能同时指定")
        if not background:
            raise ValueError("no_timeout 只适用于后台作业")
        return None
    if timeout is None:
        return max(1.0, min(float(default), SHELL_DEFAULT_CAP))
    upper = SHELL_BACKGROUND_CAP if background else SHELL_DEFAULT_CAP
    if type(timeout) is not int or not 1 <= timeout <= upper:
        raise ValueError(f"timeout 必须是 1..{upper} 秒的整数；超过一小时须用后台作业")
    return float(timeout)


def long_shell_job(timeout: float | None) -> bool:
    return timeout is None or timeout > SHELL_DEFAULT_CAP
