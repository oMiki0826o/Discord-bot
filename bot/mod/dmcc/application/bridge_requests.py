"""bot/mod/dmcc/application/bridge_requests.py
Typed Bridge request use cases shared by Discord adapters.

Modification():

- Integrated into the production Discord bot.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol


class RequestPort(Protocol):
    async def request(
        self,
        server_id: str,
        packet_type: str,
        data: dict[str, object],
    ) -> dict[str, object]: ...


class BridgeRequestService:
    def __init__(self, requests: RequestPort, *, final_log_frame_bytes: int = 0) -> None:
        self._requests = requests
        # A raw byte can become a six-byte JSON escape. Reserve room for envelope fields.
        self._final_log_bytes = min(16_384, max(0, (final_log_frame_bytes - 512) // 6))

    async def server_info(self, server_id: str) -> dict[str, object]:
        return await self._requests.request(server_id, "server_info_request", {})

    async def execute(self, server_id: str, command: str, op_level: int) -> str:
        response = await self.execute_result(server_id, command, op_level)
        return str(response.get("output", ""))

    async def execute_result(self, server_id: str, command: str, op_level: int) -> dict[str, object]:
        return await self._requests.request(
            server_id,
            "command_request",
            {"command": command, "op_level": max(0, op_level)},
        )

    async def log(self, server_id: str) -> Mapping[str, object]:
        return await self._requests.request(server_id, "log_request", {"name": "latest.log"})

    async def log_chunk(self, server_id: str, offset: int, file_id: str) -> Mapping[str, object]:
        """Read a bounded append-only log chunk from an authenticated Bridge."""
        if type(offset) is not int or offset < -1:
            raise ValueError("invalid log offset")
        if not isinstance(file_id, str) or len(file_id) > 64:
            raise ValueError("invalid log file id")
        return await self._requests.request(server_id, "log_request", {
            "name": "latest.log", "offset": offset, "file_id": file_id,
            "final_max_bytes": self._final_log_bytes,
        })

    async def stats(
        self,
        server_id: str,
        stat_type: str,
        stat: str,
    ) -> dict[str, object]:
        return await self._requests.request(
            server_id,
            "stats_request",
            {"stat_type": stat_type, "stat": stat},
        )
