import asyncio
import logging
import time
from functools import wraps

logger = logging.getLogger(__name__)

DEFAULT_LOG_FORMAT = "%(levelname)s  %(message)s"


def setup_logging(level: int = logging.DEBUG, fmt: str = DEFAULT_LOG_FORMAT) -> None:
    logging.basicConfig(level=level, format=fmt)


def clock(method):
    is_async = asyncio.iscoroutinefunction(method)

    if is_async:
        @wraps(method)
        async def async_wrapper(*args, **kwargs):
            start_time = time.perf_counter()
            result = await method(*args, **kwargs)
            end_time = time.perf_counter()
            logger.debug(
                f"[CLOCK] {method.__name__} async mode: {end_time - start_time:.4f} seconds"
            )
            return result
        return async_wrapper

    @wraps(method)
    def wrapper(*args, **kwargs):
        start_time = time.perf_counter()
        result = method(*args, **kwargs)
        end_time = time.perf_counter()
        logger.debug(
            f"[CLOCK] {method.__name__} normal mode: {end_time - start_time:.4f} seconds"
        )
        return result
    return wrapper
