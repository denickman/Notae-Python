"""
Sliding window counter rate limiter on top of Redis.

Алгоритм (почему не fixed window): fixed window имеет проблему burst на
границе окон. При лимите 60/min клиент может сделать 60 запросов в 59-ю
секунду окна N и ещё 60 в 1-ю секунду окна N+1 — суммарно 120 за 2 секунды.
Для /auth/* endpoints это дыра: атакующий специально бьёт в момент сброса.

Sliding window counter решает это, храня счётчики ДВУХ соседних окон
(текущее и предыдущее). При проверке:

    effective = current_count + previous_count * weight_prev
    weight_prev = (window_size - elapsed_in_current) / window_size

То есть если прошло 30% текущей минуты, учитываем 70% предыдущей.
Impossible to burst 2× on the window boundary.

Почему без Lua: token bucket и "честный" sliding window log требуют Lua
для атомарности. Counter-вариант допускает маленький race между GET и INCR
(теоретически юзер проскочит на 1-2 запроса сверх лимита при высокой
конкурентности), но для DoS-защиты это приемлемо и собесабельно: "знаю,
что race есть, допустил его сознательно, выгода — не тянуть Lua".
"""

import math
import time
from dataclasses import dataclass

from redis.asyncio import Redis


@dataclass(frozen=True, slots=True)
class RateLimitResult:
    allowed: bool
    # Сколько запросов ещё можно сделать в этом окне (0 если не allowed).
    remaining: int
    # Секунды до конца текущего окна (для X-RateLimit-Reset и Retry-After).
    reset_in: int


class RateLimiter:
    """Thin wrapper around Redis implementing the sliding window counter
    algorithm.

    Stateless: single instance can be shared across requests. The Redis
    client itself is already a pool, so this is safe under concurrency.
    """

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def check(self, key: str, limit: int, window_seconds: int) -> RateLimitResult:
        """Check whether one more request is allowed under the given limit.

        Args:
            key: scope identifier, e.g. "anonymous:ip:1.2.3.4" or
                 "transcribe:device:abc...". Caller composes it.
            limit: max requests allowed per window.
            window_seconds: window size in seconds.

        Side effect: if allowed, increments the current-window counter.
        If not allowed, no write happens — we don't want a rejected request
        to count against the quota of legitimate ones.
        """
        now = time.time()
        # Floor now to the start of the current window.
        window_start = int(now // window_seconds) * window_seconds
        elapsed_in_window = now - window_start
        # Weight of the previous window: how much of it still "covers" us.
        # At the very start of a new window, weight ≈ 1 (previous almost fully
        # counts). Near the end of the current window, weight ≈ 0.
        prev_weight = max(0.0, (window_seconds - elapsed_in_window) / window_seconds)

        current_key = f"rl:{key}:{window_start}"
        previous_key = f"rl:{key}:{window_start - window_seconds}"

        # Step 1: read both counters in one round-trip.
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.get(current_key)
            pipe.get(previous_key)
            raw_current, raw_previous = await pipe.execute()

        current_count = int(raw_current or 0)
        previous_count = int(raw_previous or 0)

        effective = current_count + previous_count * prev_weight
        reset_in = max(1, int(math.ceil(window_seconds - elapsed_in_window)))

        # Would this request push us over?
        if effective + 1 > limit:
            return RateLimitResult(allowed=False, remaining=0, reset_in=reset_in)

        # Step 2: commit the request — increment current window, (re)set TTL.
        # TTL = 2 × window so the previous-window key survives long enough
        # for the next window's lookups to still see it.
        async with self._redis.pipeline(transaction=False) as pipe:
            pipe.incr(current_key)
            pipe.expire(current_key, window_seconds * 2)
            await pipe.execute()

        # remaining counts from the updated effective total.
        remaining = max(0, limit - int(math.floor(effective + 1)))
        return RateLimitResult(allowed=True, remaining=remaining, reset_in=reset_in)
