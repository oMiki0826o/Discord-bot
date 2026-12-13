"""tools/cleanup_legacy_dmcc_commands.py

Modification():
- Remove the obsolete guild-local DMCC slash group without starting a Bot.
"""

from __future__ import annotations

import argparse
import asyncio
import os

import discord
from discord import app_commands


async def remove_legacy_group(tree: app_commands.CommandTree, guild_id: int) -> int:
    commands = await tree.fetch_commands(guild=discord.Object(id=guild_id))
    removed = 0
    for command in commands:
        if (
            command.guild_id == guild_id and command.name == "dmcc"
            and command.type is discord.AppCommandType.chat_input
            and any(option.type in (
                discord.AppCommandOptionType.subcommand,
                discord.AppCommandOptionType.subcommand_group,
            ) for option in command.options)
        ):
            await command.delete()
            removed += 1
    return removed


async def run(guild_id: int, token: str) -> int:
    async with discord.Client(intents=discord.Intents.none()) as client:
        tree = app_commands.CommandTree(client)
        await client.login(token)
        return await remove_legacy_group(tree, guild_id)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--guild", required=True, type=int, help="測試群組的 Discord ID")
    args = parser.parse_args()
    token = os.environ.get("DMCC_TEST_BOT_TOKEN")
    if not token or args.guild <= 0:
        parser.error("請提供有效的群組 ID 及環境變數 DMCC_TEST_BOT_TOKEN。")
    print(f"已移除 {asyncio.run(run(args.guild, token))} 組舊 DMCC 指令。")


if __name__ == "__main__":
    main()
