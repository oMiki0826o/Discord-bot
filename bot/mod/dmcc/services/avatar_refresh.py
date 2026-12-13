"""bot/mod/dmcc/services/avatar_refresh.py
Bounded, opt-in Minecraft avatar URL verification with stable fallbacks.

Modification():
- Bounded opt-in Minecraft avatar checks for configured login sources.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import re
import time
import uuid
from dataclasses import dataclass
from collections.abc import Awaitable, Callable
from typing import Protocol

from ..events import MinecraftEvent

_PLAYER_NAME = re.compile(r"[A-Za-z0-9_]{1,16}")


def mc_heads_player_url(player: str) -> str:
    return f"https://mc-heads.net/avatar/{player}.png"


_NAMEMC_FACE = re.compile(
    r"https://(?:render|s)\.namemc\.com/(?:skin/2d|2d/skin)/face\.png\?skin=([0-9a-f]{16})(?=[&\"'\s])",
    re.IGNORECASE,
)


def _namemc_face_url(profile_html: str) -> str | None:
    if match := _NAMEMC_FACE.search(profile_html):
        return f"https://render.namemc.com/skin/2d/face.png?skin={match[1].lower()}&overlay&scale=8"
    return None


async def _look_up_namemc(player: str) -> str | None:
    import aiohttp

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as session:
            async with session.get(f"https://namemc.com/profile/{player}.1", allow_redirects=False) as reply:
                if reply.status != 200:
                    return None
                try:
                    page = await reply.content.readexactly(262_144)
                except asyncio.IncompleteReadError as incomplete:
                    page = incomplete.partial
            image = _namemc_face_url(page.decode("utf-8", errors="replace"))
            if image is not None:
                async with session.get(image, allow_redirects=False) as reply:
                    if reply.status == 200 and reply.headers.get("Content-Type", "").startswith("image/"):
                        return image
    except (aiohttp.ClientError, TimeoutError):
        return None
    return None


class AvatarProbe(Protocol):
    async def image_exists(self, url: str) -> bool: ...


class AiohttpAvatarProbe:
    """Probe only fixed HTTPS avatar endpoints; never accepts user-provided URLs."""

    async def image_exists(self, url: str) -> bool:
        import aiohttp

        timeout = aiohttp.ClientTimeout(total=5)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url, headers={"Range": "bytes=0-0"}) as response:
                    return response.status in (200, 206) and response.headers.get("Content-Type", "").startswith("image/")
        except (aiohttp.ClientError, TimeoutError):
            return False


@dataclass(frozen=True, slots=True)
class _Entry:
    url: str | None
    expires_at: float


class AvatarRefreshService:
    """Use exactly one configured event source, never a priority race."""

    def __init__(
        self, *, enabled: bool, source: str = "fabric", source_server_id: str | None = None,
        cache_ttl_seconds: int = 21_600,
        probe: AvatarProbe | None = None, clock=time.monotonic,
        provider: str = "mc_heads",
        namemc_lookup: Callable[[str], Awaitable[str | None]] = _look_up_namemc,
    ) -> None:
        self._enabled = enabled
        if source not in {"fabric", "velocity"}:
            raise ValueError("avatar source must be fabric or velocity")
        if source == "velocity" and (not isinstance(source_server_id, str) or not source_server_id.strip()):
            raise ValueError("velocity avatar source requires a server ID")
        self._source = source
        self._source_server_id = source_server_id
        self._ttl = cache_ttl_seconds
        self._probe = probe or AiohttpAvatarProbe()
        self._clock = clock
        self._provider = provider
        self._namemc_lookup = namemc_lookup
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._entries: OrderedDict[str, _Entry] = OrderedDict()

    async def observe(self, event: MinecraftEvent) -> None:
        if not self._enabled:
            return
        raw_uuid = event.data.get("minecraft_uuid")
        if not isinstance(raw_uuid, str):
            return
        try:
            player_uuid = str(uuid.UUID(raw_uuid))
        except ValueError:
            return
        on_login = (
            event.type == "proxy_player_login" and self._source == "velocity"
            and event.server_id == self._source_server_id
        ) or (event.type == "player_join" and self._source == "fabric")
        player = event.data.get("player_name")
        name = player if isinstance(player, str) and _PLAYER_NAME.fullmatch(player) else None
        if self._provider == "namemc" and name is None:
            return
        cached = self._entries.get(player_uuid)
        on_chat = event.type == "player_chat" and (
            self._provider == "namemc" or cached is None or cached.expires_at <= self._clock()
        )
        if (on_login or on_chat) and player_uuid not in self._tasks and len(self._tasks) < 16:
            self._tasks[player_uuid] = asyncio.create_task(self._refresh(player_uuid, name))

    async def _refresh(self, player_uuid: str, player: str | None) -> None:
        try:
            if self._provider == "namemc" and player is not None:
                url = await self._namemc_lookup(player)
            else:
                url = await self._probe_mc_heads(player_uuid, player)
            previous = self._entries.get(player_uuid)
            self._entries[player_uuid] = _Entry(
                url or (previous.url if previous is not None else None),
                self._clock() + (self._ttl if url else min(self._ttl, 60)),
            )
            self._entries.move_to_end(player_uuid)
            if len(self._entries) > 2048:
                self._entries.popitem(last=False)
        finally:
            self._tasks.pop(player_uuid, None)

    async def close(self) -> None:
        tasks = tuple(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def cached_url(self, raw_uuid: object) -> str | None:
        if not isinstance(raw_uuid, str):
            return None
        try:
            key = str(uuid.UUID(raw_uuid))
        except ValueError:
            return None
        entry = self._entries.get(key)
        return entry.url if entry is not None else None

    async def _probe_mc_heads(self, player_uuid: str, player: str | None) -> str | None:
        candidates = (
            mc_heads_player_url(player) if player is not None else f"https://mc-heads.net/avatar/{player_uuid}/64",
            f"https://crafatar.com/avatars/{player_uuid}?overlay",
        )
        for url in candidates:
            if await self._probe.image_exists(url):
                return url
        return None
