"""bot/mod/dmcc/services/dashboard.py

Modification():
- Refresh a Minecraft status card for the requester.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
import logging

import discord

LOG = logging.getLogger(__name__)


class DmccDashboardView(discord.ui.View):
    def __init__(
        self, requester_id: int, server_id: str,
        fetch_server: Callable[[str], Awaitable[discord.Embed]],
    ) -> None:
        super().__init__(timeout=180)
        self._requester_id = requester_id
        self._server_id = server_id
        self._fetch_server = fetch_server

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self._requester_id:
            return True
        await interaction.response.send_message(
            "只有查詢者可以重新整理。", ephemeral=True,
        )
        return False

    async def status(self) -> discord.Embed:
        try:
            return await self._fetch_server(self._server_id)
        except (ConnectionError, LookupError, TimeoutError, ValueError):
            description = "伺服器目前未連線，或狀態查詢逾時。"
        except Exception:
            LOG.exception("DMCC dashboard server status failed")
            description = "伺服器狀態無法取得。"
        return discord.Embed(title="暫時無法取得狀態", description=description, color=0xFAA61A)

    @discord.ui.button(label="重新整理", style=discord.ButtonStyle.secondary)
    async def refresh(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await interaction.response.defer()
        await interaction.edit_original_response(embed=await self.status(), view=self)
