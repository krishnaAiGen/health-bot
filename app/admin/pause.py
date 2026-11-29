"""Bot pause per thread while a helpdesk agent is talking to the patient (PRD 9.4).

`bot:paused:{thread_id}` (string, TTL = handoff_pause_s). Each helpdesk reply restarts the
timer. While it exists the agent runner logs inbound messages but does not run the graph, so
the patient and the human are not talked over by the bot; emergencies still get the
emergency reply."""

from __future__ import annotations

from redis.asyncio import Redis


def pause_key(thread_id: str) -> str:
    return f"bot:paused:{thread_id}"


async def pause_bot(redis: Redis, thread_id: str, seconds: int, *, by: str) -> None:
    await redis.set(pause_key(thread_id), by, ex=seconds)


async def resume_bot(redis: Redis, thread_id: str) -> None:
    await redis.delete(pause_key(thread_id))


async def is_bot_paused(redis: Redis, thread_id: str) -> bool:
    return bool(await redis.exists(pause_key(thread_id)))


async def paused_for_s(redis: Redis, thread_id: str) -> int:
    """Seconds left on the pause, 0 if not paused."""
    ttl = int(await redis.ttl(pause_key(thread_id)))
    return max(ttl, 0)
