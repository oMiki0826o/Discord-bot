"""tests/test_dmcc_module.py

Modification():

- Verifies the formal DMCC module lifecycle without a Discord connection.
"""

from __future__ import annotations

import asyncio
import socket
from pathlib import Path


class _Settings:
    def register(self, _name, defaults, *_schema):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        return {**defaults, "gateway": {"host": "127.0.0.1", "port": port}}


class _Bot:
    def __init__(self) -> None:
        self.cogs: dict[str, object] = {}

    async def add_cog(self, cog) -> None:
        self.cogs[cog.qualified_name] = cog

    def get_cog(self, name: str):
        return self.cogs.get(name)

    async def remove_cog(self, name: str) -> None:
        self.cogs.pop(name, None)

    def get_channel(self, _channel_id: int):
        return None


def test_formal_dmcc_module_loads_and_tears_down(tmp_path: Path) -> None:
    from bot.mod.dmcc.extension import setup, teardown

    async def scenario() -> None:
        bot = _Bot()
        await setup(bot, settings_registry=_Settings(), state_path=tmp_path / "state.json")
        assert set(bot.cogs) == {"DmccUserCog", "DmccOwnerCog"}
        await teardown(bot)
        assert bot.cogs == {}

    asyncio.run(scenario())


def test_formal_dmcc_relay_only_sends_to_online_shared_group_members(tmp_path, monkeypatch):
    from bot.mod.dmcc.events import MinecraftEvent
    from bot.mod.dmcc.extension import _loaded_modules, setup, teardown
    from bot.mod.dmcc.repositories.state import JsonStateRepository

    async def scenario():
        bot = _Bot()
        path = tmp_path / "state.json"
        state = JsonStateRepository(path)
        state.set_channel_group("123456789012345678", ("survival", "creative", "mirror"))
        state.set_channel_group("223456789012345678", ("other", "other2"))
        state.set_channel_mapping("single", "323456789012345678")
        await setup(bot, settings_registry=_Settings(), state_path=path)
        gateway = _loaded_modules[bot].gateway
        online = {"survival", "creative", "other", "other2", "single", "unmapped"}
        sent = []

        async def capture(server_id, message):
            sent.append(server_id)

        try:
            monkeypatch.setattr(gateway.manager, "get", lambda sid: object() if sid in online else None)
            monkeypatch.setattr(gateway, "send_minecraft_message", capture)
            for source in ("survival", "other", "single", "unmapped"):
                await gateway.relay.publish(MinecraftEvent(
                    "player_chat", source, {"player_name": "Steve", "message": "scope check"},
                ))
            assert sent == ["creative", "other2"]
        finally:
            await teardown(bot)

    asyncio.run(scenario())
