"""tests/test_dmcc_discord_menu.py

Modification():
- Cover DMCC interactions and per-server authorization.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord.ext import commands

from bot.mod.basic.help.command import _collect_commands
from bot.mod.dmcc.commands.user import DmccUserCog
from bot.mod.dmcc.repositories.links import JsonLinkRepository
from bot.mod.dmcc.services.command_catalog import CommandCatalog, DmccMode
from bot.mod.dmcc.services.console_stream import ConsoleStreamConfig
from bot.mod.dmcc.services.op_levels import OpLevelResolver
from tools.cleanup_legacy_dmcc_commands import remove_legacy_group


def test_discord_menu_registers_shortcuts_and_selects_servers_without_typing():
    async def scenario():
        bridge = SimpleNamespace(server_info=AsyncMock(return_value={
            "online_players": 2, "max_players": 20,
            "players": [
                {"name": "Steve", "latency_ms": 23, "fake": False},
                {"name": "Bot", "latency_ms": 0, "fake": True},
            ],
            "tps": 20.0, "mspt": 4.19,
            "memory_used_bytes": 784 * 2**20, "memory_max_bytes": 1024 * 2**20,
            "minecraft_version": "1.21.8", "required_queue_depth": 0,
        }))
        async with commands.Bot(command_prefix="!", intents=discord.Intents.none()) as bot:
            cog = DmccUserCog(
                bot, relay=None, linking=None, catalog=None, op_levels=None,
                bridge=bridge, autocomplete=None,
                info=SimpleNamespace(report=lambda: SimpleNamespace(online_server_ids=("survival",))),
                server_labels={"mirror": "鏡像服", "survival": "生存服"},
            )
            await bot.add_cog(cog)
            assert {command.name for command in bot.tree.get_commands()} == {"dmcc"}
            help_entries = _collect_commands(bot)["dmcc"]
            assert len(help_entries) == 1
            assert all(entry.description for entry in help_entries)
            dmcc = bot.tree.get_command("dmcc")
            assert dmcc.parameters == []
            interaction = SimpleNamespace(
                user=SimpleNamespace(id=123),
                response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            await dmcc.callback(cog, interaction)
            menu = interaction.response.send_message.await_args.kwargs["view"]
            actions = menu.children[0]
            assert [option.value for option in actions.options] == ["info", "console", "whitelist", "reload"]
            assert await menu.interaction_check(interaction)
            interaction.user.id = 456
            assert not await menu.interaction_check(interaction)
            interaction.user.id = 123
            actions._values = ["info"]
            await actions.callback(interaction)
            selector = interaction.response.send_message.await_args.kwargs["view"].children[0]
            choices = selector.options
            assert [(choice.label, choice.value) for choice in choices] == [
                ("生存服", "survival"), ("鏡像服", "mirror"),
            ]
            selector._values = ["survival"]
            await selector.callback(interaction)
            kwargs = interaction.followup.send.await_args.kwargs
            assert not kwargs["ephemeral"]
            assert [button.label for button in kwargs["view"].children] == ["重新整理"]
            card = kwargs["embed"]
            assert card.title == "生存服 · 執行狀態"
            assert card.footer.text == "Minecraft 1.21.8"
            assert {field.name: field.value for field in card.fields} == {
                "在線玩家（2/20）": "[23ms] Steve\n[0ms] [假人] Bot",
                "伺服器 TPS": "20.00", "伺服器 MSPT": "4.19",
                "伺服器已用記憶體": "784 MB / 1024 MB",
            }
            bridge.server_info.return_value = {"player_names": ["Steve"], "online_players": 1, "max_players": 20}
            legacy_card = await cog._server_card("survival")
            assert legacy_card.fields[0].value == "Steve"
            assert legacy_card.fields[1].value == "—"
            await bot.remove_cog(cog.qualified_name)
            assert not await menu.interaction_check(interaction)

    asyncio.run(scenario())


def test_management_uses_discord_id_allowlist_and_server_scope(tmp_path):
    async def scenario():
        resolver = OpLevelResolver.from_mapping({
            "management": {
                "users": ["321"], "roles": ["999"],
                "servers": {"survival": {"roles": ["456"]}},
            },
            "user_mappings": [{"user": "123", "op_level": 4}],
        }, JsonLinkRepository(tmp_path / "links.json"))
        bridge = SimpleNamespace(execute_result=AsyncMock(return_value={"ok": True, "result": 0}))
        cog = DmccUserCog(
            SimpleNamespace(is_owner=AsyncMock(return_value=False)),
            relay=None, linking=None, catalog=CommandCatalog(DmccMode.STANDALONE),
            op_levels=resolver, info=None, bridge=bridge, autocomplete=None,
        )
        cog.bot.get_cog = lambda _: cog
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=999),
            user=SimpleNamespace(id=123, roles=[
                SimpleNamespace(id=456, name="moderator"),
                SimpleNamespace(id=999, name="@everyone"),
            ]),
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock(), send_modal=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await cog.slash_console(interaction, "creative", "list")
        bridge.execute_result.assert_not_awaited()
        await cog._choose_server(interaction, "survival", action="console")
        modal = interaction.response.send_modal.await_args.args[0]
        modal.children[0].component._value = "/list"
        assert await modal.interaction_check(interaction)
        await modal.on_submit(interaction)
        bridge.execute_result.assert_awaited_once_with("survival", "list", 4)
        assert interaction.followup.send.await_args.args == ("已執行「list」指令。",)
        assert not interaction.followup.send.await_args.kwargs.get("ephemeral", False)
        assert not await cog._can_manage(interaction)
        interaction.user.id = 321
        assert await cog._can_manage(interaction)

    asyncio.run(scenario())


def test_legacy_low_levels_do_not_become_full_console_access(tmp_path):
    resolver = OpLevelResolver.from_mapping({
        "user_mappings": [{"user": "123", "op_level": 2}, {"user": "456", "op_level": 4}],
    }, JsonLinkRepository(tmp_path / "links.json"))
    assert not resolver.can_manage("123", (), "survival")
    assert resolver.can_manage("456", (), "survival")


def test_shared_log_channel_forwards_humans_and_ignores_bots_and_webhooks():
    async def scenario():
        relay = SimpleNamespace(
            is_chat_channel=lambda channel: channel == "123",
            forward_message=AsyncMock(return_value=True),
            forward_system_message=AsyncMock(),
        )
        bridge = SimpleNamespace(execute=AsyncMock())
        cog = DmccUserCog(
            None, relay=relay, linking=None, catalog=None, op_levels=None,
            info=None, bridge=bridge, autocomplete=None,
            console_config=ConsoleStreamConfig(
                enabled=True, execute_from_channel=True, servers={"survival": "123"},
            ),
        )
        message = SimpleNamespace(
            channel=SimpleNamespace(id=123), author=SimpleNamespace(bot=False, display_name="Steve"),
            id=100, content="hello",
        )
        await cog.on_message(message)
        assert relay.forward_message.await_count == 1
        message.author.bot = True
        message.is_system = lambda: True
        await cog.on_message(message)
        message.author.bot = False
        message.webhook_id = 12345
        await cog.on_message(message)
        assert relay.forward_message.await_count == 1
        relay.forward_system_message.assert_not_awaited()
        bridge.execute.assert_not_awaited()

    asyncio.run(scenario())


def test_legacy_discord_cleanup_touches_only_target_guild_slash_group():
    async def scenario():
        slash = discord.AppCommandType.chat_input
        old, unrelated, context_menu, global_group, current = [
            SimpleNamespace(name=name, type=kind, guild_id=scope, delete=AsyncMock(), options=[])
            for name, kind, scope in (
                ("dmcc", slash, 12345), ("help", slash, 12345),
                ("dmcc", discord.AppCommandType.user, 12345), ("dmcc", slash, None),
                ("dmcc", slash, 12345),
            )
        ]
        for group in (old, global_group):
            group.options = [SimpleNamespace(type=discord.AppCommandOptionType.subcommand)]
        tree = SimpleNamespace(fetch_commands=AsyncMock(return_value=[old, unrelated, context_menu, global_group, current]))
        assert await remove_legacy_group(tree, 12345) == 1
        assert tree.fetch_commands.await_args.kwargs["guild"].id == 12345
        old.delete.assert_awaited_once()
        unrelated.delete.assert_not_awaited()
        context_menu.delete.assert_not_awaited()
        global_group.delete.assert_not_awaited()
        current.delete.assert_not_awaited()

    asyncio.run(scenario())


def test_standalone_whitelist_and_first_link_reach_their_backends():
    async def scenario():
        bridge = SimpleNamespace(execute_result=AsyncMock(return_value={"ok": True, "result": 1}))
        linked = []
        def confirm(code, discord_id):
            linked.append((code, discord_id))
            return SimpleNamespace(minecraft_name="Steve")

        cog = DmccUserCog(
            SimpleNamespace(is_owner=AsyncMock(return_value=True)),
            relay=None, linking=SimpleNamespace(confirm_discord_link=confirm),
            catalog=CommandCatalog(DmccMode.STANDALONE), info=None,
            op_levels=SimpleNamespace(resolve=lambda *args, **kwargs: -1),
            bridge=bridge, autocomplete=None, account_commands=True,
        )
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=123),
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await cog.slash_whitelist(interaction, "survival", "Steve")
        bridge.execute_result.assert_awaited_once_with("survival", "whitelist add Steve", 4)
        assert interaction.followup.send.await_args.args[0].startswith("已將 `Steve` 加入")
        bridge.execute_result.return_value = {"ok": False, "result": 0, "output": "No player was found"}
        await cog.slash_whitelist(interaction, "survival", "Steve")
        assert interaction.followup.send.await_args.args[0].startswith("未確認 `Steve` 已加入")
        await cog.slash_link(interaction, "sample-code")
        assert linked == [("sample-code", "123")]

    asyncio.run(scenario())


def test_reply_preview_does_not_quote_bot_or_webhook_messages():
    author = SimpleNamespace(bot=True, display_name="log")
    quoted = SimpleNamespace(author=author, content="server output")
    message = SimpleNamespace(reference=SimpleNamespace(resolved=quoted))
    assert DmccUserCog._reply_preview(message) is None
    author.bot = False
    quoted.webhook_id = 123
    assert DmccUserCog._reply_preview(message) is None
    quoted.webhook_id = None
    assert DmccUserCog._reply_preview(message) == "log: server output"
