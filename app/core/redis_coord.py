"""
V3 生产级分布式协调层（Redis 优先 + 单机内存自动平滑降级）：
1. 分布式会话互斥锁（Redis SET NX PX + Lua 原子校验释放）：多 uvicorn Worker 部署时保障同一 thread_id 对话串行不乱序
2. 分布式滑动窗口限流器（Redis ZSET + 原子 Lua 脚本）：多实例共享每分钟 429 限流额度，杜绝刷爆 LLM Token
3. 零配置兼容：未设置 REDIS_URL 或 Redis 暂不可达时，无感降级至单机 asyncio.Lock 与内存滑动窗口，CI 与本地开箱即用
"""
import asyncio
from collections import OrderedDict
from contextlib import asynccontextmanager
import time
from typing import Any, AsyncIterator
import uuid

from app.core.config import settings
from app.core.exceptions import RateLimitExceededError
from app.core.rate_limit import agent_rate_limiter

try:
    import redis as sync_redis
    import redis.asyncio as async_redis
except ImportError:  # pragma: no cover
    sync_redis = None
    async_redis = None


_RELEASE_LOCK_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
else
    return 0
end
"""

_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local max_req = tonumber(ARGV[3])
local member = ARGV[4]

redis.call("ZREMRANGEBYSCORE", key, 0, now_ms - window_ms)
local count = redis.call("ZCARD", key)
if count >= max_req then
    local oldest = redis.call("ZRANGE", key, 0, 0, "WITHSCORES")
    local retry_ms = window_ms
    if oldest[2] then
        retry_ms = math.max(1000, window_ms - (now_ms - tonumber(oldest[2])))
    end
    return {0, count, retry_ms}
end
redis.call("ZADD", key, now_ms, member)
redis.call("PEXPIRE", key, window_ms + 5000)
return {1, count + 1, 0}
"""


class DistributedCoordinator:
    """统一协调器：支持 Redis 分布式锁/限流与本地内存双模运行"""

    def __init__(self, max_local_locks: int = 512):
        self._local_locks: "OrderedDict[str, asyncio.Lock]" = OrderedDict()
        self._max_local_locks = max_local_locks
        self._sync_client: Any = None
        self._redis_checked_at: float = 0.0
        self._redis_available: bool = False

    def _get_local_lock(self, thread_id: str) -> asyncio.Lock:
        lock = self._local_locks.get(thread_id)
        if lock is not None:
            self._local_locks.move_to_end(thread_id)
            return lock
        lock = asyncio.Lock()
        self._local_locks[thread_id] = lock
        while len(self._local_locks) > self._max_local_locks:
            oldest_key, oldest_lock = next(iter(self._local_locks.items()))
            if not oldest_lock.locked():
                self._local_locks.pop(oldest_key, None)
            else:
                break
        return lock

    def _get_sync_redis(self) -> Any | None:
        if not settings.redis_url or sync_redis is None:
            return None
        now = time.monotonic()
        if self._sync_client is not None and (now - self._redis_checked_at) < 15.0:
            return self._sync_client if self._redis_available else None
        try:
            client = self._sync_client or sync_redis.from_url(
                settings.redis_url,
                decode_responses=True,
                socket_connect_timeout=0.5,
                socket_timeout=0.8,
            )
            client.ping()
            self._sync_client = client
            self._redis_available = True
            self._redis_checked_at = now
            return client
        except Exception:
            self._redis_available = False
            self._redis_checked_at = now
            return None

    def get_backend_status(self) -> dict[str, Any]:
        if not settings.redis_url:
            return {
                "mode": "memory_fallback",
                "redis_configured": False,
                "redis_connected": False,
            }
        client = self._get_sync_redis()
        return {
            "mode": "redis_distributed" if client is not None else "memory_fallback",
            "redis_configured": True,
            "redis_connected": client is not None,
        }

    @asynccontextmanager
    async def acquire_thread_lock(
        self,
        thread_id: str,
        ttl_ms: int = 60_000,
        wait_timeout_s: float = 15.0,
    ) -> AsyncIterator[str]:
        """获取按 thread_id 粒度的会话串行锁（优先 Redis 分布式锁，未连 Redis 自动降级本地 asyncio.Lock）"""
        if settings.redis_url and async_redis is not None:
            r_client = None
            token = uuid.uuid4().hex
            lock_key = f"tutorops:lock:thread:{thread_id}"
            acquired = False
            try:
                r_client = async_redis.from_url(
                    settings.redis_url,
                    decode_responses=True,
                    socket_connect_timeout=0.5,
                    socket_timeout=1.0,
                )
                deadline = time.monotonic() + wait_timeout_s
                while time.monotonic() < deadline:
                    if await r_client.set(lock_key, token, nx=True, px=ttl_ms):
                        acquired = True
                        break
                    await asyncio.sleep(0.05)
                if acquired:
                    try:
                        yield "redis"
                        return
                    finally:
                        try:
                            await r_client.eval(_RELEASE_LOCK_LUA, 1, lock_key, token)
                        except Exception:
                            pass
            except Exception:
                # Redis 不可达时静默降级至本地锁，保障可用性
                pass
            finally:
                if r_client is not None:
                    try:
                        await r_client.aclose()
                    except Exception:
                        pass

        local_lock = self._get_local_lock(thread_id)
        async with local_lock:
            yield "memory"

    def check_rate_limit(self, client_key: str, max_requests: int, window_seconds: int = 60) -> str:
        """滑动窗口限流：优先 Redis ZSET Lua 原子限流，未连 Redis 降级至本地内存滑窗"""
        if max_requests <= 0:
            return "disabled"

        client = self._get_sync_redis()
        if client is not None:
            try:
                now_ms = int(time.time() * 1000)
                window_ms = window_seconds * 1000
                member = f"{now_ms}-{uuid.uuid4().hex[:8]}"
                allowed, _count, retry_ms = client.eval(
                    _SLIDING_WINDOW_LUA,
                    1,
                    f"tutorops:ratelimit:{client_key}",
                    now_ms,
                    window_ms,
                    max_requests,
                    member,
                )
                if int(allowed) == 0:
                    retry_after = max(1, int(int(retry_ms) / 1000) + 1)
                    raise RateLimitExceededError(
                        f"Agent 接口触发分布式防刷限流：每分钟最多允许 {max_requests} 次调用，请 {retry_after} 秒后重试",
                        detail={"retry_after_seconds": retry_after, "limit_per_minute": max_requests, "backend": "redis"},
                    )
                return "redis"
            except RateLimitExceededError:
                raise
            except Exception:
                pass

        agent_rate_limiter.check(client_key, max_requests)
        return "memory"


coordinator = DistributedCoordinator()
