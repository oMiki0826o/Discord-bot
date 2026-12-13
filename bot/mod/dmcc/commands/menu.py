"""bot/mod/dmcc/commands/menu.py

Modification():
- Provide requester-scoped components for the /dmcc operation menu.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence

import discord


async def _can_interact(
    interaction: discord.Interaction, requester_id: int, is_active: Callable[[], bool],
) -> bool:
    if interaction.user.id != requester_id:
        await interaction.response.send_message("只有開啟選單的人能操作。", ephemeral=True)
        return False
    if not is_active():
        await interaction.response.send_message("選單已失效，請重新使用 /dmcc。", ephemeral=True)
        return False
    return True


class DmccSelectView(discord.ui.View):
    def __init__(
        self, requester_id: int, is_active: Callable[[], bool], placeholder: str,
        options: Sequence[tuple[str, str]], choose: Callable[..., Awaitable[None]],
    ) -> None:
        super().__init__(timeout=180)
        self._requester_id = requester_id
        self._is_active = is_active
        selector = discord.ui.Select(
            placeholder=placeholder,
            options=[discord.SelectOption(label=label[:100], value=value) for label, value in options],
        )

        async def callback(interaction: discord.Interaction) -> None:
            await choose(interaction, selector.values[0])

        selector.callback = callback
        self.add_item(selector)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _can_interact(interaction, self._requester_id, self._is_active)


class DmccInputModal(discord.ui.Modal):
    def __init__(
        self, requester_id: int, is_active: Callable[[], bool], title: str,
        fields: Sequence[tuple[str, int]], submit: Callable[..., Awaitable[None]],
    ) -> None:
        super().__init__(title=title, timeout=180)
        self._requester_id = requester_id
        self._is_active = is_active
        self._submit = submit
        self._inputs = [discord.ui.TextInput(max_length=limit) for _, limit in fields]
        for (label, _), field in zip(fields, self._inputs, strict=True):
            self.add_item(discord.ui.Label(text=label, component=field))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _can_interact(interaction, self._requester_id, self._is_active)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self._submit(interaction, *(field.value.strip() for field in self._inputs))
