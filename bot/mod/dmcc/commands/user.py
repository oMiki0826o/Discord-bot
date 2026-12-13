"""bot/mod/dmcc/commands/user.py
User-facing slash commands and Discord message relay listeners.

Modification():

- Integrated into the production Discord bot.
"""

from __future__ import annotations

from collections.abc import Mapping
from functools import partial
from typing import Any

import discord
from discord import AllowedMentions, app_commands
from discord.ext import commands

from ..application.bridge_requests import BridgeRequestService
from ..services.autocomplete import AutocompleteService
from ..services.command_catalog import CommandCatalog
from ..services.discord_relay import DiscordRelayService
from ..services.info import InfoService
from ..services.linking import LinkingService
from ..services.nickname_sync import NicknameSyncService
from ..services.mentions import MinecraftMentionService, collect_role_mention_users
from ..services.private_messages import DmPrivateMessageService
from ..services.console_stream import ConsoleStreamConfig, redact_console_line
from ..services.dashboard import DmccDashboardView
from ..services.rich_text import _safe_click_url
from ..services.op_levels import OpLevelResolver
from ..services.whitelist import whitelist_add_command
from ..services.proxy_whitelist import ProxyWhitelistService
from .menu import DmccInputModal, DmccSelectView


_REQUEST_ERRORS = (ConnectionError, LookupError, TimeoutError, ValueError)
_CONSOLE_PERMISSION = 4


def render_server_info(server_id: str, response: dict[str, object]) -> str:
    """Render the shared Java/Python server-info protocol without hiding missing fields."""

    def value(name: str) -> object:
        return response[name] if name in response else "unavailable"

    failure = value("last_sender_failure")
    if failure == "":
        failure = "none"
    names = response.get("player_names")
    online = ", ".join(str(item) for item in names) if isinstance(names, list) and names else "none"
    return "\n".join((
        f"Server: `{server_id}`",
        f"Players: {response.get('online_players', '?')}/{response.get('max_players', '?')}",
        f"Online: {online}",
        f"Minecraft: {response.get('minecraft_version', '?')}",
        f"MOTD: {response.get('motd', '')}",
        (
            "Outbound queues: "
            f"required {value('required_queue_depth')}/{value('required_queue_capacity')}, "
            f"events {value('event_queue_depth')}/{value('event_queue_capacity')}"
        ),
        f"Dropped events: {value('dropped_events')}",
        f"Last sender failure: {failure}",
    ))


class DmccUserCog(commands.Cog):
    def __init__(
        self,
        bot: Any,
        *,
        relay: DiscordRelayService,
        linking: LinkingService,
        info: InfoService,
        catalog: CommandCatalog,
        op_levels: OpLevelResolver,
        bridge: BridgeRequestService,
        autocomplete: AutocompleteService,
        nicknames: NicknameSyncService | None = None,
        mentions: MinecraftMentionService | None = None,
        private_messages: DmPrivateMessageService | None = None,
        console_config: ConsoleStreamConfig | None = None,
        proxy_whitelist: ProxyWhitelistService | None = None,
        server_labels: Mapping[str, str] | None = None,
        account_commands: bool = False,
    ) -> None:
        self.bot = bot
        self._relay = relay
        self._linking = linking
        self._info = info
        self._catalog = catalog
        self._op_levels = op_levels
        self._bridge = bridge
        self._nicknames = nicknames
        self._mentions = mentions
        self._private_messages = private_messages
        self._console_config = console_config or ConsoleStreamConfig()
        self._proxy_whitelist = proxy_whitelist
        self._server_labels = dict(server_labels or {})
        self._account_commands = account_commands or private_messages is not None

    @app_commands.command(name="dmcc", description="開啟 Minecraft 伺服器操作選單")
    async def slash_dmcc(self, interaction: discord.Interaction) -> None:
        actions = [
            ("查詢伺服器狀態", "info"), ("執行控制台指令", "console"),
            ("加入白名單", "whitelist"), ("重新載入橋接設定", "reload"),
        ]
        if self._account_commands:
            actions.extend([
                ("綁定 Minecraft 帳號", "link"), ("解除帳號綁定", "unlink"),
                ("查看使用者綁定", "links"),
            ])
        if self._private_messages is not None:
            actions.extend([
                ("傳送 Minecraft 私訊", "whisper"), ("開啟接收私訊", "dm-on"),
                ("關閉接收私訊", "dm-off"),
            ])
        view = DmccSelectView(
            interaction.user.id, self._menu_is_active, "選擇 DMCC 操作",
            actions, self._choose_operation,
        )
        await interaction.response.send_message("請選擇 DMCC 操作。", view=view)

    def _menu_is_active(self) -> bool:
        return self.bot.get_cog(self.qualified_name) is self

    async def _open_modal(self, interaction, title, fields, submit) -> None:
        await interaction.response.send_modal(DmccInputModal(
            interaction.user.id, self._menu_is_active, title, fields, submit,
        ))

    async def _choose_operation(self, interaction, action: str) -> None:
        if action == "reload":
            await self.slash_reload(interaction)
        elif action == "link" and self._account_commands:
            await self._open_modal(interaction, "綁定 Minecraft 帳號", [("驗證碼", 32)], self.slash_link)
        elif action == "unlink" and self._account_commands:
            await self.slash_unlink(interaction)
        elif action == "links" and self._account_commands:
            await self._open_modal(interaction, "查看使用者綁定", [("Discord 使用者 ID", 20)], self.slash_links)
        elif action in {"dm-on", "dm-off"} and self._private_messages is not None:
            await self.slash_dm_consent(interaction, action == "dm-on")
        elif action in {"info", "console", "whitelist", "whisper"}:
            if action == "whitelist" and self._proxy_whitelist is not None and self._proxy_whitelist.enabled:
                await self._choose_server(interaction, self._proxy_whitelist.server_id, action=action)
                return
            servers = sorted(self._servers().items(), key=lambda item: item[0] != "survival")[:25]
            if not servers:
                await interaction.response.send_message("目前沒有設定可選擇的伺服器。", ephemeral=True)
                return
            view = DmccSelectView(
                interaction.user.id, self._menu_is_active, "選擇伺服器",
                [(label, server_id) for server_id, label in servers],
                partial(self._choose_server, action=action),
            )
            await interaction.response.send_message("請選擇目標伺服器。", view=view, ephemeral=True)

    async def _choose_server(self, interaction, server_id: str, *, action: str) -> None:
        if action == "info":
            await self.slash_info(interaction, server_id)
        elif action == "console":
            async def console(submission, command):
                await self.slash_console(submission, server_id, command)

            await self._open_modal(interaction, "執行控制台指令", [("Minecraft 指令", 1024)], console)
        elif action == "whitelist":
            async def whitelist(submission, player_name):
                await self.slash_whitelist(submission, server_id, player_name)

            await self._open_modal(interaction, "加入白名單", [("Minecraft 玩家名稱", 16)], whitelist)
        elif action == "whisper" and self._private_messages is not None:
            async def whisper(submission, player_name, message):
                await self.slash_whisper(submission, server_id, player_name, message)

            await self._open_modal(
                interaction, "傳送 Minecraft 私訊", [("Minecraft 玩家名稱", 16), ("私訊內容", 1000)], whisper,
            )

    async def slash_dm_consent(self, interaction, enabled: bool) -> None:
        if self._private_messages is None:
            await interaction.response.send_message("目前未啟用 Minecraft 私訊。", ephemeral=True)
            return
        try:
            self._private_messages.opt_in(str(interaction.user.id), enabled)
        except (ValueError, OSError) as exc:
            await interaction.response.send_message(f"DMCC consent rejected: {exc}", ephemeral=True)
            return
        await interaction.response.send_message(
            "已開啟 Minecraft 私訊。"
            if enabled else "已關閉 Minecraft 私訊。",
            ephemeral=True,
        )

    async def slash_whisper(
        self, interaction, server_id: str, player_name: str, message: str,
    ) -> None:
        if self._private_messages is None:
            await interaction.response.send_message("目前未啟用 Minecraft 私訊。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        delivered = await self._private_messages.from_discord(
            str(interaction.user.id), server_id, player_name, message,
        )
        await interaction.followup.send(
            "已送出 Minecraft 私訊。" if delivered
            else "無法送出私訊。請確認玩家在線、已綁定且同意接收。",
            ephemeral=True,
        )

    def _servers(self) -> dict[str, str]:
        return {
            **self._server_labels,
            **{server: self._server_labels.get(server, server)
               for server in self._info.report().online_server_ids},
        }

    async def _server_card(self, server_id: str) -> discord.Embed:
        response = await self._bridge.server_info(server_id)
        embed = discord.Embed(
            title=f"{self._servers().get(server_id, server_id)} · 執行狀態"[:256],
            description="🟢 已連線",
            color=0x57F287,
        )
        online = response.get("online_players", "—")
        capacity = response.get("max_players", "—")
        embed.add_field(
            name=f"在線玩家（{online}/{capacity}）",
            value=self._status_players(response), inline=False,
        )
        for key, label in (("tps", "伺服器 TPS"), ("mspt", "伺服器 MSPT")):
            metric = response.get(key)
            value = f"{metric:.2f}" if type(metric) in (int, float) and 0 <= metric <= 1e9 else "—"
            embed.add_field(name=label, value=value)
        used = response.get("memory_used_bytes")
        maximum = response.get("memory_max_bytes")
        memory = (
            f"{used // 2**20} MB / {maximum // 2**20} MB"
            if type(used) is int and type(maximum) is int and 0 <= used <= maximum
            else "—"
        )
        embed.add_field(name="伺服器已用記憶體", value=memory)
        if version := response.get("minecraft_version"):
            embed.set_footer(text=f"Minecraft {version}"[:100])
        return embed

    @staticmethod
    def _status_players(response: dict[str, object]) -> str:
        players = response.get("players")
        if not isinstance(players, list):
            names = response.get("player_names")
            players = [{"name": name} for name in names] if isinstance(names, list) else []
        lines = []
        remaining = 1000
        for player in players:
            name = player.get("name") if isinstance(player, dict) else None
            if not isinstance(name, str) or not name.strip():
                continue
            latency = player.get("latency_ms")
            ping = f"[{latency}ms] " if type(latency) is int and 0 <= latency <= 2**31 - 1 else ""
            fake = "[假人] " if player.get("fake") is True else ""
            line = f"{ping}{fake}{discord.utils.escape_markdown(name[:64])}"
            remaining -= len(line) + 1
            if remaining < 0:
                break
            lines.append(line)
        total = response.get("online_players")
        if type(total) is int and total > len(lines) and lines:
            lines.append(f"另有 {total - len(lines)} 位玩家")
        return "\n".join(lines) or ("目前無人在線" if total == 0 else "暫無玩家名單")

    async def slash_info(self, interaction, server_id: str) -> None:
        if server_id not in self._servers():
            await interaction.response.send_message(
                "請從清單選擇要查詢的伺服器。", ephemeral=False,
            )
            return
        await interaction.response.defer(ephemeral=False, thinking=True)
        view = DmccDashboardView(interaction.user.id, server_id, self._server_card)
        await interaction.followup.send(
            embed=await view.status(), view=view, ephemeral=False,
        )

    async def slash_reload(self, interaction) -> None:
        if not await self._can_manage(interaction):
            await interaction.response.send_message("只有全域管理員可以重新載入。", ephemeral=False)
            return
        loader = getattr(self.bot, "module_loader", None)
        if loader is None:
            await interaction.response.send_message("目前無法重新載入橋接設定。", ephemeral=False)
            return
        await interaction.response.defer(ephemeral=False, thinking=True)
        reloaded = await loader.reload("dmcc")
        await interaction.followup.send(
            "已重新載入橋接設定。" if reloaded else "重新載入失敗，請查看機器人日誌。",
            ephemeral=False,
        )

    async def slash_console(self, interaction, server_id: str, command: str) -> None:
        if (
            not await self._can_manage(interaction, server_id)
            or self._catalog.validate("console", _CONSOLE_PERMISSION, (command,)) is not None
        ):
            await interaction.response.send_message(
                "此帳號沒有這台伺服器的控制台權限。", ephemeral=False
            )
            return
        await self._execute(interaction, server_id, command, "console")

    async def slash_whitelist(self, interaction, server_id: str, player_name: str) -> None:
        permission_server_id = (
            self._proxy_whitelist.server_id
            if self._proxy_whitelist is not None and self._proxy_whitelist.enabled
            else server_id
        )
        if (
            not await self._can_manage(interaction, permission_server_id)
            or self._catalog.validate("whitelist", _CONSOLE_PERMISSION, (player_name,)) is not None
        ):
            await interaction.response.send_message(
                "此帳號沒有管理白名單的權限。", ephemeral=False
            )
            return
        try:
            if self._proxy_whitelist is not None and self._proxy_whitelist.enabled:
                await interaction.response.defer(ephemeral=False, thinking=True)
                await self._proxy_whitelist.add(player_name)
                await interaction.followup.send(
                    f"已向代理伺服器送出 `{player_name.strip()}` 的白名單新增請求。",
                )
                return
            command = whitelist_add_command(player_name)
        except (ConnectionError, LookupError, TimeoutError, ValueError, RuntimeError):
            if getattr(interaction.response, "is_done", lambda: False)():
                await interaction.followup.send("無法更新白名單。請確認玩家名稱與伺服器連線。", ephemeral=False)
                return
            await interaction.response.send_message("無法更新白名單。請確認玩家名稱與伺服器連線。", ephemeral=False)
            return
        await self._execute(interaction, server_id, command, "whitelist")

    async def slash_link(self, interaction, code: str) -> None:
        if self._catalog.validate("link", self._op_level(interaction), (code,)) is not None:
            await interaction.response.send_message(
                "此帳號無法綁定 Minecraft 帳號。", ephemeral=True
            )
            return
        try:
            account = self._linking.confirm_discord_link(code, str(interaction.user.id))
        except ValueError as exc:
            await interaction.response.send_message(f"DMCC link failed: {exc}", ephemeral=True)
            return
        if account is None:
            await interaction.response.send_message(
                "驗證碼無效或已逾期。", ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"已綁定 Minecraft 帳號 `{account.minecraft_name}`.", ephemeral=True
        )
        if self._nicknames is not None:
            await self._nicknames.sync_user(str(interaction.user.id))

    async def slash_unlink(self, interaction) -> None:
        removed = self._linking.unlink_discord(str(interaction.user.id))
        message = "找不到已綁定的 Minecraft 帳號。"
        if removed:
            message = f"已解除 {removed} 個 Minecraft 帳號的綁定。"
        await interaction.response.send_message(message, ephemeral=True)
        if removed and self._nicknames is not None:
            await self._nicknames.sync_user(str(interaction.user.id))

    async def slash_links(self, interaction, discord_user_id: str) -> None:
        if (
            not await self._can_manage(interaction)
            or self._catalog.validate("links", _CONSOLE_PERMISSION, ()) is not None
        ):
            await interaction.response.send_message(
                "此帳號沒有查看他人綁定資料的權限。", ephemeral=True
            )
            return
        accounts = self._linking.links_for_discord(discord_user_id)
        if not accounts:
            await interaction.response.send_message(
                "找不到已綁定的 Minecraft 帳號。", ephemeral=True
            )
            return
        lines = "\n".join(
            f"- `{account.minecraft_name}` (`{account.minecraft_uuid}`)"
            for account in accounts
        )
        await interaction.response.send_message(
            f"`{discord_user_id}` 已綁定的 Minecraft 帳號\n{lines}", ephemeral=True
        )

    @commands.Cog.listener()
    async def on_member_join(self, member: Any) -> None:
        if self._nicknames is not None:
            await self._nicknames.sync_user(str(member.id), member=member)

    @commands.Cog.listener()
    async def on_member_update(self, before: Any, after: Any) -> None:
        if self._nicknames is not None and before.nick != after.nick:
            await self._nicknames.sync_user(str(after.id), member=after)

    @commands.Cog.listener()
    async def on_message(self, message: Any) -> None:
        channel_id = getattr(getattr(message, "channel", None), "id", None)
        author = getattr(message, "author", None)
        if getattr(message, "webhook_id", None) is not None or getattr(author, "bot", False):
            return
        system_checker = getattr(message, "is_system", None)
        if channel_id is not None and callable(system_checker) and system_checker():
            text = getattr(message, "system_content", None)
            await self._relay.forward_system_message(
                str(channel_id), text if isinstance(text, str) else "",
            )
            return
        if channel_id is None or author is None:
            return
        if (
            self._console_config.enabled and self._console_config.execute_from_channel
            and str(channel_id) in self._console_config.servers.values()
            and not self._relay.is_chat_channel(str(channel_id))
        ):
            await self._handle_console_channel(message, str(channel_id), author)
            return
        poll = getattr(message, "poll", None)
        question = getattr(getattr(poll, "question", None), "text", None)
        answers = getattr(poll, "answers", ()) if poll is not None else ()
        poll_summary = (
            (str(question), tuple(str(getattr(answer, "text", "")) for answer in answers))
            if isinstance(question, str) and question.strip() else None
        )
        mentioned_names = {}
        for collection in ("mentions", "role_mentions", "channel_mentions"):
            for target in tuple(getattr(message, collection, ()) or ()):
                target_id = getattr(target, "id", None)
                if target_id is not None:
                    mentioned_names[str(target_id)] = str(
                        getattr(target, "display_name", getattr(target, "name", ""))
                    )[:48]
        forwarded = await self._relay.forward_message(
            str(getattr(message, "id", "")),
            str(channel_id),
            str(getattr(author, "display_name", author)),
            str(getattr(message, "content", "")),
            reply_preview=self._reply_preview(message),
            attachment_urls=tuple(
                str(getattr(item, "url", ""))
                for item in tuple(getattr(message, "attachments", ()) or ())
            ),
            sticker_names=tuple(
                str(getattr(sticker, "name", "")) for sticker in tuple(
                    getattr(message, "stickers", ()) or ()
                )
            ),
            embed_summaries=tuple(
                (str(getattr(embed, "title", "") or ""),
                 str(getattr(embed, "url", "") or ""))
                for embed in tuple(getattr(message, "embeds", ()) or ())
            ),
            poll_summary=poll_summary,
            component_summaries=self._component_summaries(message),
            mention_names=mentioned_names,
            author_color=self._discord_role_color(author),
        )
        if forwarded and self._mentions is not None:
            mentioned = tuple(
                str(user.id) for user in tuple(getattr(message, "mentions", ()) or ())
            )
            if self._mentions.config.role_mentions:
                from_roles = collect_role_mention_users(
                    getattr(message, "guild", None),
                    tuple(getattr(message, "role_mentions", ()) or ()),
                    max_targets=self._mentions.config.max_targets,
                )
                mentioned = tuple(dict.fromkeys((*mentioned, *from_roles)))
            await self._mentions.notify(
                str(channel_id), str(getattr(author, "display_name", author)),
                str(getattr(message, "content", "")), mentioned,
            )

    async def _handle_console_channel(self, message: Any, channel_id: str, author: Any) -> None:
        """Only explicit, high-privilege console channels may execute commands."""
        if not self._console_config.execute_from_channel:
            return
        import re
        command = getattr(message, "content", None)
        if not isinstance(command, str) or not command.strip() or len(command) > 1024:
            return
        if re.search(r"[\x00-\x1f\x7f]", command):
            return
        from types import SimpleNamespace
        for server_id, configured_id in self._console_config.servers.items():
            if configured_id != channel_id:
                continue
            context = SimpleNamespace(user=author, guild=getattr(message, "guild", None))
            if (
                not await self._can_manage(context, server_id)
                or self._catalog.validate("console", _CONSOLE_PERMISSION, (command,)) is not None
            ):
                continue
            try:
                output = await self._bridge.execute(server_id, command.strip(), _CONSOLE_PERMISSION)
            except _REQUEST_ERRORS as exc:
                output = "Console request failed: " + type(exc).__name__
            if isinstance(output, str):
                safe = redact_console_line(output)[:1650]
                channel = getattr(message, "channel", None)
                if channel is not None and hasattr(channel, "send"):
                    await channel.send(safe or "Command completed.", allowed_mentions=AllowedMentions.none())
            return

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: Any) -> None:
        member = getattr(payload, "member", None)
        user_id = getattr(payload, "user_id", None)
        if user_id is None or user_id == getattr(getattr(self.bot, "user", None), "id", None):
            return
        if member is not None and bool(getattr(member, "bot", False)):
            return
        if member is None:
            user = self.bot.get_user(user_id) if hasattr(self.bot, "get_user") else None
            if user is None or bool(getattr(user, "bot", False)):
                return
            member = user
        name = str(getattr(member, "display_name", member)).strip()
        if name:
            await self._relay.forward_reaction(
                str(getattr(payload, "message_id", "")),
                name,
                str(getattr(payload, "emoji", "")),
            )

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: Any) -> None:
        user_id = getattr(payload, "user_id", None)
        if user_id is None or user_id == getattr(getattr(self.bot, "user", None), "id", None):
            return
        user = self.bot.get_user(user_id) if hasattr(self.bot, "get_user") else None
        if user is None or bool(getattr(user, "bot", False)):
            return
        name = str(getattr(user, "display_name", user)).strip()
        if name:
            await self._relay.forward_reaction(
                str(getattr(payload, "message_id", "")), name,
                str(getattr(payload, "emoji", "")), removed=True,
            )

    @commands.Cog.listener()
    async def on_message_edit(self, before: Any, after: Any) -> None:
        if getattr(after, "webhook_id", None) is not None or getattr(getattr(after, "author", None), "bot", False):
            return
        before_text = getattr(before, "content", None)
        after_text = getattr(after, "content", None)
        if isinstance(after_text, str) and after_text != before_text:
            await self._relay.forward_edit(str(getattr(after, "id", "")), after_text)

    @commands.Cog.listener()
    async def on_message_delete(self, message: Any) -> None:
        if getattr(message, "webhook_id", None) is None and not getattr(getattr(message, "author", None), "bot", False):
            await self._relay.forward_delete(str(getattr(message, "id", "")))

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: Any) -> None:
        data = getattr(payload, "data", {})
        content = data.get("content") if isinstance(data, dict) else None
        if isinstance(content, str):
            await self._relay.forward_edit(str(getattr(payload, "message_id", "")), content)

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: Any) -> None:
        await self._relay.forward_delete(str(getattr(payload, "message_id", "")))

    async def send_discord_message(self, channel_id: str, content: str) -> None:
        try:
            channel = self.bot.get_channel(int(channel_id))
        except ValueError:
            return
        if channel is not None and hasattr(channel, "send"):
            await channel.send(content, allowed_mentions=AllowedMentions.none())

    async def _execute(
        self,
        interaction: Any,
        server_id: str,
        command: str,
        operation: str,
    ) -> None:
        command = command.strip().removeprefix("/").lstrip()
        if not command:
            await interaction.response.send_message("請輸入 Minecraft 指令，例如 `list`。")
            return
        await interaction.response.defer(thinking=True)
        try:
            response = await self._bridge.execute_result(server_id, command, _CONSOLE_PERMISSION)
        except _REQUEST_ERRORS:
            await interaction.followup.send("指令執行失敗。請確認伺服器已連線後再試。")
            return
        result = response.get("result")
        output = str(response.get("output") or "")
        if operation == "whitelist":
            player = command.rsplit(" ", 1)[-1]
            label = discord.utils.escape_markdown(self._server_labels.get(server_id, server_id))
            if type(result) is int and result > 0 and response.get("ok") is not False:
                message = f"已將 `{player}` 加入「{label}」的 Minecraft 白名單。"
            elif "already whitelisted" in output.casefold():
                message = f"`{player}` 已在「{label}」的 Minecraft 白名單。"
            else:
                message = f"未確認 `{player}` 已加入「{label}」的白名單。請確認玩家名稱。"
        elif output.startswith("No entity was found"):
            message = "指令未完成，Minecraft 找不到指定的實體。"
        elif response.get("ok") is False or output.startswith("Unknown or incomplete command"):
            message = "指令未完成，請檢查指令和參數。"
        elif type(result) is not int:
            message = "Minecraft 已回覆，但無法確認指令結果。"
        else:
            prefix = "issued server command: "
            safe = redact_console_line(prefix + "/" + command).removeprefix(prefix).removeprefix("/")
            safe = discord.utils.escape_markdown(safe[:512])
            message = f"已執行「{safe}」指令。"
        await interaction.followup.send(message, allowed_mentions=AllowedMentions.none())

    async def _can_manage(self, interaction: Any, server_id: str | None = None) -> bool:
        user = interaction.user
        if await self.bot.is_owner(user):
            return True
        guild_id = getattr(getattr(interaction, "guild", None), "id", None)
        return self._op_levels.can_manage(
            str(user.id), (str(role.id) for role in getattr(user, "roles", ()) if role.id != guild_id),
            server_id,
        )

    def _op_level(self, interaction: Any, server_id: str | None = None) -> int:
        user = interaction.user
        roles = tuple(getattr(user, "roles", ()))
        return self._op_levels.resolve(
            str(user.id),
            (str(role.id) for role in roles),
            server_id,
            discord_user_name=getattr(user, "name", None),
            role_names=(str(getattr(role, "name", "")) for role in roles),
        )

    @staticmethod
    def _component_summaries(message: Any) -> tuple[str, ...]:
        """Only text labels are mirrored; custom IDs, URLs and interaction tokens never are."""
        result: list[str] = []
        for row in tuple(getattr(message, "components", ()) or ())[:5]:
            nested = getattr(row, "children", None)
            components = tuple(nested or (row,))
            for item in components[:5]:
                label = getattr(item, "label", None)
                if not isinstance(label, str) or not label.strip():
                    label = getattr(item, "placeholder", None)
                if isinstance(label, str) and label.strip():
                    safe_label = label.strip()[:70].replace("[", "").replace("]", "")
                    # Only Discord link buttons may become Minecraft OpenUrl
                    # components. Never forward arbitrary custom_id interactions.
                    url = getattr(item, "url", None)
                    if isinstance(url, str) and _safe_click_url(url):
                        result.append(f"[{safe_label}]({url})")
                    else:
                        result.append(safe_label)
                    if len(result) >= 8:
                        return tuple(result)
        return tuple(result)

    @staticmethod
    def _discord_role_color(author: Any) -> str | None:
        raw = getattr(getattr(author, "color", None), "value", None)
        if type(raw) is int and 1 <= raw <= 0xFFFFFF:
            return f"#{raw:06X}"
        return None

    @staticmethod
    def _reply_preview(message: Any) -> str | None:
        reference = getattr(message, "reference", None)
        resolved = None if reference is None else getattr(reference, "resolved", None)
        if resolved is None:
            return None
        author = getattr(resolved, "author", None)
        content = str(getattr(resolved, "content", "")).strip()
        if (
            author is None or not content or getattr(author, "bot", False)
            or getattr(resolved, "webhook_id", None) is not None
        ):
            return None
        return f"{getattr(author, 'display_name', author)}: {content}"

    @staticmethod
    def _player_names(raw: object) -> str:
        if not isinstance(raw, list):
            return "none"
        names = [name for name in raw if isinstance(name, str) and name]
        return ", ".join(names) if names else "none"
