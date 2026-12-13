"""bot/mod/dmcc/services/discord_relay.py

bot/mod/dmcc/dmcc/services/discord_relay.py

Modification():

- 實作 Discord 訊息轉送到已映射 Minecraft Server 的獨立業務邏輯。

本檔不依賴 discord.py；Discord Cog 只負責提供 channel、author 與 content。
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Protocol, Mapping, Sequence
import re
import unicodedata

from ..repositories.state import JsonStateRepository
from .message_format import format_discord_content, render_extras
from .rich_text import parse_discord_markdown, colorize_author_prefix
from .v3_features import V3FeatureConfig
from .v3_templates import render_segments

_GLYPH = re.compile(r"(?<![A-Za-z0-9_]):([A-Za-z0-9_]{1,32}):(?![A-Za-z0-9_])")


# ── Gateway Contract ──────────────────────


class MinecraftMessageSender(Protocol):
    """Relay Service 所需的最小 Gateway 傳送介面。"""

    async def send_minecraft_message(self, server_id: str, message: str) -> None:
        """向一台已認證 Minecraft Bridge 傳送純文字訊息。"""


@dataclass(frozen=True, slots=True)
class _RelayedMessage:
    """Minimal transient state needed to make edit/delete retain original routing."""

    channel_id: str
    server_ids: tuple[str, ...]
    author_name: str
    content: str
    options: dict[str, object]


# ── Relay Service ──────────────────────


class DiscordRelayService:
    """將 Discord 訊息安全地路由到唯一映射的 Minecraft Server。"""

    def __init__(
        self,
        repository: JsonStateRepository,
        gateway: MinecraftMessageSender,
        *,
        history_limit: int = 1_000,
        rich_chat: bool = False,
        features: V3FeatureConfig | None = None,
    ) -> None:
        if history_limit < 1:
            raise ValueError("history_limit must be positive")
        self._repository = repository
        self._gateway = gateway
        self._history_limit = history_limit
        self._features = features or V3FeatureConfig()
        self._base_rich_chat = rich_chat
        self._rich_chat = rich_chat or self._features.enabled
        self._messages: OrderedDict[str, _RelayedMessage] = OrderedDict()

    def apply_preview_features(self, features: V3FeatureConfig) -> None:
        """Atomically replace only the optional display/parser feature snapshot."""
        self._features = features
        self._rich_chat = self._base_rich_chat or features.enabled

    async def forward_system_message(self, channel_id: str, content: str) -> bool:
        """Mirror Discord-generated system notices without forwarding raw component IDs."""
        if not isinstance(content, str) or not content.strip():
            return False
        safe = re.sub(r"[\x00-\x1f\x7f]", " ", content.strip())[:900]
        return await self._forward(
            channel_id, "* " + safe,
            template_kind="system_message", template_body=safe,
        )

    async def forward_command(
        self, server_id: str, actor: str, content: str,
    ) -> bool:
        """Explicit authorized slash broadcast, not a Minecraft command executor."""
        if not isinstance(content, str) or not content.strip() or len(content) > 1000:
            return False
        if re.search(r"[\x00-\x1f\x7f]", content):
            return False
        safe = re.sub(r"@(everyone|here)\b", r"[\1]", content, flags=re.I)
        return await self._send_to_server(
            server_id,
            f"[Discord] {actor[:48]}: {safe}",
            template_kind="command", template_body=safe,
            template_values={"effective_name": actor[:48]},
        )

    async def forward_discord_message(
        self,
        channel_id: str,
        author_name: str,
        content: str,
    ) -> bool:
        """轉送一則映射頻道文字；未映射或離線時安全地略過。"""

        return await self._forward(channel_id, f"<{author_name.strip()}> {content.strip()}")

    async def forward_message(
        self,
        message_id: str,
        channel_id: str,
        author_name: str,
        content: str,
        *,
        reply_preview: str | None = None,
        attachment_urls: tuple[str, ...] = (),
        sticker_names: tuple[str, ...] = (),
        embed_summaries: tuple[tuple[str, str], ...] = (),
        poll_summary: tuple[str, Sequence[str]] | None = None,
        component_summaries: tuple[str, ...] = (),
        mention_names: Mapping[str, str] | None = None,
        author_color: str | None = None,
    ) -> bool:
        """Forward a Discord create event and retain only transient edit/delete metadata."""

        if not isinstance(message_id, str) or not message_id.strip():
            return False
        if not isinstance(author_name, str) or not author_name.strip():
            return False
        route = self._route(channel_id)
        if route is None:
            return False
        server_ids, options = route
        normalized_content = content.strip() if isinstance(content, str) else ""
        attachments = tuple(
            (url.split("?", 1)[0].split("#", 1)[0].rsplit("/", 1)[-1], url)
            for url in attachment_urls if isinstance(url, str)
        ) if options.get("attachments", True) else ()
        flags = self._features.parsing["discord_to_minecraft"]
        rendered = format_discord_content(
            normalized_content,
            mentions=mention_names if not self._features.enabled or flags["mentions"] else {},
            custom_emojis=options.get("custom_emojis", True) and (not self._features.enabled or flags["custom_emojis"]),
            timestamps=not self._features.enabled or flags["timestamps"],
        )
        extras = render_extras(
            attachments=attachments if not self._features.enabled or flags["attachments"] else (),
            stickers=sticker_names if options.get("stickers", True) and (not self._features.enabled or flags["stickers"]) else (),
            embeds=embed_summaries if options.get("embeds", False) and (not self._features.enabled or flags["embeds"]) else (),
            poll=poll_summary if options.get("polls", False) and (not self._features.enabled or flags["polls"]) else None,
            components=component_summaries if options.get("components", False) and self._features.enabled and flags["components"] else (),
        )
        if not rendered and not extras:
            return False
        lines: list[str] = []
        is_reply = bool(isinstance(reply_preview, str) and reply_preview.strip() and options.get("replies", True))
        if is_reply:
            lines.append("↪ " + format_discord_content(
                reply_preview, mentions=mention_names if not self._features.enabled or flags["mentions"] else {},
                limit=300,
            ))
        template_lines = list(lines)
        if rendered:
            lines.append(f"<{author_name.strip()[:64]}> {rendered}")
            template_lines.append(rendered)
        if extras:
            lines.append(extras)
            template_lines.append(extras)
        delivered = await self._send_many(
            server_ids, "\n".join(lines),
            author_prefix=f"<{author_name.strip()[:64]}> " if rendered else None,
            author_color=author_color,
            template_kind="response" if is_reply and self._features.template("response") else "user_message",
            template_body="\n".join(template_lines),
            template_values={"effective_name": author_name.strip()[:64], "role_color": author_color or "white"},
        )
        if delivered:
            self._remember(message_id, _RelayedMessage(
                channel_id,
                delivered,
                author_name.strip(),
                normalized_content,
                options,
            ))
        return bool(delivered)

    async def forward_reaction(
        self, message_id: str, reactor_name: str, emoji: str,
        *, removed: bool = False,
    ) -> bool:
        """Relay only reactions for messages originally forwarded by this bridge."""
        previous = self._messages.get(message_id)
        if previous is None or not reactor_name or not emoji:
            return False
        rendered = format_discord_content(emoji, limit=60)
        if not rendered:
            return False
        return bool(await self._send_followup(
            previous, "reactions",
            f"* {reactor_name.strip()[:64]} {'removed' if removed else 'reacted'} {rendered} {'from' if removed else 'to'} {previous.author_name[:64]}'s message",
            template_kind="reaction", template_body=rendered,
            template_values={"effective_name": reactor_name.strip()[:64]},
        ))

    async def forward_edit(self, message_id: str, updated_content: str) -> bool:
        """Emit a bounded edit notice only to the server that received the original message."""

        previous = self._messages.get(message_id)
        normalized = updated_content.strip() if isinstance(updated_content, str) else ""
        if previous is None or not normalized or normalized == previous.content:
            return False
        delivered = await self._send_followup(
            previous, "edits",
            f"* {previous.author_name} edited: {previous.content[:500]} → {normalized[:500]}",
            template_kind=(
                "edited_message" if self._features.template("edited_message") else "edit"
            ), template_body=normalized,
            template_values={"effective_name": previous.author_name[:64]},
        )
        if delivered and self._messages.get(message_id) is previous:
            self._remember(message_id, _RelayedMessage(
                previous.channel_id, delivered, previous.author_name, normalized, previous.options,
            ))
        return bool(delivered)

    async def forward_delete(self, message_id: str) -> bool:
        """Emit a deletion notice only when the original relayed record still exists."""

        previous = self._messages.pop(message_id, None)
        if previous is None:
            return False
        return bool(await self._send_followup(
            previous, "deletes", f"* {previous.author_name} deleted a Discord message",
            template_kind="delete", template_body="",
            template_values={"effective_name": previous.author_name[:64]},
        ))

    async def _send_followup(
        self, previous: _RelayedMessage, option: str, message: str, **kwargs,
    ) -> tuple[str, ...]:
        if not previous.options.get(option, False):
            return ()
        sent = []
        for server_id in previous.server_ids:
            # Routing may change while an earlier peer send is awaiting I/O.
            route = self._route(previous.channel_id)
            if route is None or not route[1].get(option, False):
                break
            if server_id in route[0] and await self._send_to_server(server_id, message, **kwargs):
                sent.append(server_id)
        return tuple(sent)

    async def _forward(
        self, channel_id: str, message: str, *,
        author_prefix: str | None = None, author_color: str | None = None,
        template_kind: str | None = None, template_body: str | None = None,
        template_values: Mapping[str, str] | None = None,
    ) -> bool:
        if not isinstance(message, str) or not message.strip():
            return False
        route = self._route(channel_id)
        if route is None:
            return False
        server_ids, _ = route
        return bool(await self._send_many(
            server_ids, message, author_prefix=author_prefix, author_color=author_color,
            template_kind=template_kind, template_body=template_body,
            template_values=template_values,
        ))

    def is_chat_channel(self, channel_id: str) -> bool:
        return self._route(channel_id) is not None

    def _route(self, channel_id: str) -> tuple[tuple[str, ...], dict[str, object]] | None:
        group = self._repository.channel_group_for_channel(channel_id)
        if group is not None:
            server_ids = group.get("server_ids")
            if isinstance(server_ids, list) and all(isinstance(value, str) for value in server_ids):
                return tuple(server_ids), group
            return None
        server_id = self._repository.server_for_channel(channel_id)
        return ((server_id,), {"replies": True, "attachments": True, "stickers": True, "custom_emojis": True, "embeds": True, "polls": True, "components": False, "edits": True, "deletes": True, "reactions": True}) if server_id else None

    async def _send_many(self, server_ids: tuple[str, ...], message: str, **kwargs) -> tuple[str, ...]:
        sent = []
        for server_id in server_ids:
            if await self._send_to_server(server_id, message, **kwargs):
                sent.append(server_id)
        return tuple(sent)

    async def _send_to_server(
        self, server_id: str, message: str, *,
        author_prefix: str | None = None, author_color: str | None = None,
        template_kind: str | None = None, template_body: str | None = None,
        template_values: Mapping[str, str] | None = None,
    ) -> bool:
        if not server_id:
            return False
        try:
            if self._rich_chat and hasattr(self._gateway, "send_minecraft_segments"):
                flags = self._features.parsing["discord_to_minecraft"]
                def parse(text: str) -> list[dict[str, object]]:
                    if self._features.enabled and flags["custom_emojis"]:
                        text = _GLYPH.sub(
                            lambda match: self._features.minecraft_glyph_aliases.get(
                                match.group(1).casefold(), match.group(0)
                            ), text,
                        )
                    if self._features.enabled and not flags["unicode_emojis"]:
                        text = "".join(
                            "[emoji]" if unicodedata.category(ch) == "So" and ord(ch) >= 0x2600
                            else ch for ch in text
                        )
                    if self._features.enabled and not flags["markdown"]:
                        clean = re.sub(r"[\x00-\x1f\x7f]", " ", text)
                        return [{"text": clean[:1800], "color": "white"}]
                    if self._features.enabled and not flags["ansi_code_blocks"]:
                        text = re.sub(r"```ansi[^\n]*\n", "```text\n", text, flags=re.I)
                    return parse_discord_markdown(text)
                segments = parse(message)
                if self._features.enabled and template_kind:
                    template = self._features.template(template_kind)
                    if template:
                        values = {
                            "server": server_id, "server_color": "white",
                            **(template_values or {}),
                        }
                        segments = render_segments(template, values, parse(template_body or ""))
                if self._features.enabled and not flags["hyperlinks"]:
                    segments = [
                        {key: val for key, val in item.items()
                         if key not in {"click_url", "hover_text"}}
                        if "click_url" in item else item
                        for item in segments
                    ]
                if author_prefix and author_color and not (template_kind and self._features.template(template_kind)):
                    segments = colorize_author_prefix(segments, author_prefix, author_color)
                await self._gateway.send_minecraft_segments(server_id, segments)
            else:
                await self._gateway.send_minecraft_message(server_id, message)
        except (LookupError, OSError):
            # A peer can disconnect between routing and write; continue
            # delivering the shared-channel event to its healthy siblings.
            return False
        return True

    def _remember(self, message_id: str, record: _RelayedMessage) -> None:
        self._messages.pop(message_id, None)
        self._messages[message_id] = record
        while len(self._messages) > self._history_limit:
            self._messages.popitem(last=False)
