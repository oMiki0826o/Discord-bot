"""tests/test_dmcc_avatar_refresh.py
Avatar refresh prefers a genuine proxy connection over backend hops.

Modification():
- Check Fabric and Velocity avatar refresh source selection.
"""
from __future__ import annotations

import asyncio

from bot.mod.dmcc.events import MinecraftEvent
from bot.mod.dmcc.services.avatar_refresh import AvatarRefreshService, _namemc_face_url


class Probe:
    def __init__(self) -> None:
        self.urls: list[str] = []

    async def image_exists(self, url: str) -> bool:
        self.urls.append(url)
        return "mc-heads.net" in url


def test_velocity_mode_refreshes_only_on_proxy_login() -> None:
    async def check() -> None:
        probe = Probe()
        service = AvatarRefreshService(
            enabled=True, source="velocity", source_server_id="proxy",
            cache_ttl_seconds=600, probe=probe,
        )
        event = MinecraftEvent("proxy_player_login", "proxy", {
            "minecraft_uuid": "123e4567-e89b-12d3-a456-426614174000", "player_name": "Steve",
        })
        await service.observe(event)
        await asyncio.gather(*service._tasks.values())
        assert service.cached_url(event.data["minecraft_uuid"]) == (
            "https://mc-heads.net/avatar/Steve.png"
        )
        assert len(probe.urls) == 1
        await service.observe(MinecraftEvent("player_join", "survival", event.data))
        assert len(probe.urls) == 1
    asyncio.run(check())


def test_fabric_mode_revalidates_on_each_real_player_join() -> None:
    async def check() -> None:
        probe = Probe()
        service = AvatarRefreshService(
            enabled=True, source="fabric", cache_ttl_seconds=86_400, probe=probe,
        )
        event = MinecraftEvent("player_join", "survival", {
            "minecraft_uuid": "123e4567-e89b-12d3-a456-426614174000", "player_name": "Steve",
        })
        await service.observe(event)
        await asyncio.gather(*service._tasks.values())
        await service.observe(event)
        await asyncio.gather(*service._tasks.values())
        assert len(probe.urls) == 2
        await service.observe(MinecraftEvent("proxy_player_login", "proxy", event.data))
        assert len(probe.urls) == 2
    asyncio.run(check())


def test_namemc_refreshes_on_chat_and_keeps_last_success():
    async def check():
        first = "https://render.namemc.com/skin/2d/face.png?skin=aaaaaaaaaaaaaaaa&overlay&scale=8"
        second = first.replace("aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb")
        results = iter([first, None, second])
        calls = []

        async def lookup(player):
            calls.append(player)
            return next(results)

        service = AvatarRefreshService(enabled=True, provider="namemc", namemc_lookup=lookup)
        data = {"minecraft_uuid": "123e4567-e89b-12d3-a456-426614174000", "player_name": "Steve"}
        for kind, expected in (("player_join", first), ("player_chat", first), ("player_chat", second)):
            await service.observe(MinecraftEvent(kind, "survival", data))
            await asyncio.gather(*service._tasks.values())
            assert service.cached_url(data["minecraft_uuid"]) == expected
        assert calls == ["Steve", "Steve", "Steve"]
        await service.close()

    asyncio.run(check())


def test_namemc_profile_extracts_only_fixed_face_render_urls():
    page = '<img src="https://render.namemc.com/skin/2d/face.png?skin=0123456789abcdef&amp;scale=2">'
    assert _namemc_face_url(page) == (
        "https://render.namemc.com/skin/2d/face.png?skin=0123456789abcdef&overlay&scale=8"
    )
    assert _namemc_face_url(page.replace("render.namemc.com", "example.com")) is None
