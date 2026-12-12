import time


def sleep(seconds: float) -> None:
    time.sleep(seconds)


def timestamp() -> float:
    return time.time()


def to_str(dt: float | int) -> str:
    minutes, millis = divmod(round(dt * 1000), 60_000)
    hours, minutes = divmod(minutes, 60)
    seconds = millis / 1000
    if hours:
        return f'{hours}:{minutes:02}:{seconds:06.3f}'
    if minutes:
        return f'{minutes}:{seconds:06.3f}'
    return f'{seconds:.3f}'
