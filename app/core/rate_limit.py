from collections import deque
import threading
import time
from fastapi import Request

from app.core.config import settings
from app.core.exceptions import RateLimitExceededError


class SlidingWindowRateLimiter:
    """
    线程安全的内存滑动时间窗限流器（保护高成本 LLM 对话接口免受高频并发刷爆额度）：
    按客户端 IP 统计最近 window_seconds 秒内的请求时间戳队列。
    """

    def __init__(self, window_seconds: float = 60.0):
        self.window_seconds = window_seconds
        self._buckets: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def check(self, client_key: str, max_requests: int) -> None:
        if max_requests <= 0:
            return
        now = time.monotonic()
        cutoff = now - self.window_seconds

        with self._lock:
            q = self._buckets.setdefault(client_key, deque())
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= max_requests:
                retry_after = max(1, int(self.window_seconds - (now - q[0])) + 1)
                raise RateLimitExceededError(
                    f"Agent 接口触发防刷限流：每分钟最多允许 {max_requests} 次调用，请 {retry_after} 秒后重试",
                    detail={"retry_after_seconds": retry_after, "limit_per_minute": max_requests},
                )
            q.append(now)

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


agent_rate_limiter = SlidingWindowRateLimiter(window_seconds=60.0)


def enforce_agent_rate_limit(request: Request) -> None:
    from app.core.redis_coord import coordinator

    client_host = request.client.host if request.client else "local"
    coordinator.check_rate_limit(client_host, settings.agent_rate_limit_per_minute)
