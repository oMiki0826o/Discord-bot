"""bot/mod/dmcc/config.py
Validated DMCC settings and environment-backed secret resolution.

Modification():

- Integrated into the production Discord bot.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from .domain.models import ManagedServer
from .services.presentation import PresentationError, PresentationSettings
from .services.monitoring import MonitoringConfig
from .services.mod_updates import ModUpdateConfig
from .services.console_stream import ConsoleStreamConfig
from .services.nickname_sync import NicknameSyncConfig
from .services.release_updates import ReleaseCheckConfig
from .services.mentions import MentionConfig
from .services.op_sync import OpSyncConfig
from .services.v3_features import V3FeatureConfig


SETTINGS_NAME = "dmcc"

DEFAULT_SETTINGS: dict[str, object] = {
    "gateway": {"host": "127.0.0.1", "port": 8765},
    "frame_max_bytes": 262_144,
    "heartbeat_interval_seconds": 15.0,
    "heartbeat_timeout_seconds": 45.0,
    "request_timeout_seconds": 15.0,
    "mode": "standalone",
    "cross_server_relay": True,
    "cross_server_events": ["player_chat", "player_join", "player_quit", "player_death"],
    "providers": {"control": [], "backup": []},
    "servers": [],
    "presentation": {"servers": {}},
    "monitoring": {"enabled": False, "servers": {}},
    "mod_updates": {"enabled": False, "servers": {}},
    "console_stream": {"enabled": False, "servers": {}},
    "account_linking": {"max_accounts": 0, "discord_commands": False},
    "nickname_sync": {"enabled": False},
    "release_check": {"enabled": False},
    "mentions": {"enabled": False},
    "rich_chat": False,
    "op_sync": {"enabled": False},
    "proxy_whitelist": {"enabled": False},
    "avatar_refresh": {"enabled": False},
    "private_messages": {"enabled": False},
    "v3_features": {"enabled": False},
    "permissions": {"user_mappings": [], "role_mappings": []},
}


def build_settings_schema(rule_type):
    """Return the Core Settings schema without importing Core at module import."""

    return {
        "gateway": rule_type(dict),
        "frame_max_bytes": rule_type(int, minimum=1, maximum=262_144),
        "heartbeat_interval_seconds": rule_type((int, float), minimum=0.01, maximum=3_600),
        "heartbeat_timeout_seconds": rule_type((int, float), minimum=0.02, maximum=7_200),
        "request_timeout_seconds": rule_type((int, float), minimum=0.01, maximum=600),
        "mode": rule_type(str),
        "cross_server_relay": rule_type(bool),
        "cross_server_events": rule_type(list),
        "providers": rule_type(dict),
        "servers": rule_type(list),
        "presentation": rule_type(dict),
        "monitoring": rule_type(dict),
        "mod_updates": rule_type(dict),
        "console_stream": rule_type(dict),
        "account_linking": rule_type(dict),
        "nickname_sync": rule_type(dict),
        "release_check": rule_type(dict),
        "mentions": rule_type(dict),
        "rich_chat": rule_type(bool),
        "op_sync": rule_type(dict),
        "proxy_whitelist": rule_type(dict),
        "avatar_refresh": rule_type(dict),
        "private_messages": rule_type(dict),
        "v3_features": rule_type(dict),
        "permissions": rule_type(dict),
    }


class SettingsError(ValueError):
    """DMCC settings violate a type, identity, or safety constraint."""


@dataclass(frozen=True, slots=True)
class ControlProviderDefinition:
    provider_id: str
    provider_type: str
    options: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class BackupProviderDefinition:
    provider_id: str
    provider_type: str
    options: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class ProxyWhitelistConfig:
    """Optional Velocity global-whitelist relay target."""

    enabled: bool = False
    server_id: str | None = None

    @classmethod
    def from_mapping(
        cls, raw: object, servers: tuple[ManagedServer, ...], bridge_kinds: Mapping[str, str],
    ) -> "ProxyWhitelistConfig":
        if not isinstance(raw, Mapping) or set(raw) - {"enabled", "server_id"}:
            raise SettingsError("proxy_whitelist settings invalid")
        enabled = raw.get("enabled", False)
        if type(enabled) is not bool:
            raise SettingsError("proxy_whitelist.enabled must be a boolean")
        server_id = raw.get("server_id")
        if not enabled:
            if server_id is not None:
                _require_text(server_id, "proxy_whitelist.server_id")
            return cls(False, str(server_id) if isinstance(server_id, str) else None)
        server_id = _require_text(server_id, "proxy_whitelist.server_id")
        target = next((item for item in servers if item.server_id == server_id), None)
        if target is None or not target.bridge_enabled or bridge_kinds.get(server_id) != "velocity":
            raise SettingsError("proxy_whitelist.server_id must name a velocity bridge peer")
        return cls(True, server_id)


@dataclass(frozen=True, slots=True)
class AvatarRefreshConfig:
    """Bounded avatar probe policy for webhook player-chat messages."""

    enabled: bool = False
    source: str = "fabric"
    source_server_id: str | None = None
    cache_ttl_seconds: int = 21_600
    provider: str = "mc_heads"

    @classmethod
    def from_mapping(cls, raw: object) -> "AvatarRefreshConfig":
        allowed = {"enabled", "source", "source_server_id", "cache_ttl_seconds", "provider"}
        if not isinstance(raw, Mapping) or set(raw) - allowed:
            raise SettingsError("avatar_refresh settings invalid")
        enabled = raw.get("enabled", False)
        source = raw.get("source", "fabric")
        source_server_id = raw.get("source_server_id")
        ttl = raw.get("cache_ttl_seconds", 21_600)
        provider = raw.get("provider", "mc_heads")
        if provider not in ("mc_heads", "namemc"):
            raise SettingsError("avatar_refresh.provider must be mc_heads or namemc")
        if type(enabled) is not bool or source not in {"fabric", "velocity"}:
            raise SettingsError("avatar_refresh.enabled must be boolean and source must be fabric or velocity")
        if type(ttl) is not int or not 60 <= ttl <= 604_800:
            raise SettingsError("avatar_refresh.cache_ttl_seconds must be between 60 and 604800")
        if source == "velocity":
            source_server_id = _require_text(source_server_id, "avatar_refresh.source_server_id")
        elif source_server_id is not None:
            raise SettingsError("avatar_refresh.source_server_id requires source velocity")
        return cls(enabled, str(source), str(source_server_id) if source_server_id else None, ttl, str(provider))


@dataclass(frozen=True, slots=True)
class PrivateMessagesConfig:
    enabled: bool = False

    @classmethod
    def from_mapping(cls, raw: object) -> "PrivateMessagesConfig":
        if not isinstance(raw, Mapping) or set(raw) - {"enabled"} or type(raw.get("enabled", False)) is not bool:
            raise SettingsError("private_messages settings invalid")
        return cls(bool(raw.get("enabled", False)))


@dataclass(frozen=True, slots=True)
class DmccSettings:
    host: str
    port: int
    frame_max_bytes: int
    heartbeat_interval_seconds: float
    heartbeat_timeout_seconds: float
    request_timeout_seconds: float
    mode: str
    cross_server_relay: bool
    cross_server_events: frozenset[str]
    servers: tuple[ManagedServer, ...]
    control_providers: tuple[ControlProviderDefinition, ...] = ()
    backup_providers: tuple[BackupProviderDefinition, ...] = ()
    presentation: PresentationSettings = field(default_factory=PresentationSettings.empty)
    monitoring: MonitoringConfig = field(default_factory=MonitoringConfig)
    mod_updates: ModUpdateConfig = field(default_factory=ModUpdateConfig)
    console_stream: ConsoleStreamConfig = field(default_factory=ConsoleStreamConfig)
    max_linked_accounts: int = 0
    account_discord_commands: bool = False
    nickname_sync: NicknameSyncConfig = field(default_factory=NicknameSyncConfig)
    release_check: ReleaseCheckConfig = field(default_factory=ReleaseCheckConfig)
    mentions: MentionConfig = field(default_factory=MentionConfig)
    rich_chat: bool = False
    op_sync: OpSyncConfig = field(default_factory=OpSyncConfig)
    proxy_whitelist: ProxyWhitelistConfig = field(default_factory=ProxyWhitelistConfig)
    avatar_refresh: AvatarRefreshConfig = field(default_factory=AvatarRefreshConfig)
    private_messages: PrivateMessagesConfig = field(default_factory=PrivateMessagesConfig)
    v3_features: V3FeatureConfig = field(default_factory=V3FeatureConfig)
    _bridge_secrets: Mapping[str, str] = field(
        default_factory=dict,
        repr=False,
        compare=False,
    )
    _bridge_kinds: Mapping[str, str] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, object],
        environ: Mapping[str, str] | None = None,
    ) -> "DmccSettings":
        if not isinstance(raw, Mapping):
            raise SettingsError("dmcc settings must be an object")
        environment = os.environ if environ is None else environ
        gateway = _mapping(raw.get("gateway"), "gateway")
        host, port = _gateway(gateway)
        frame_max_bytes, interval, timeout, request_timeout = _limits(raw)
        mode = raw.get("mode", DEFAULT_SETTINGS["mode"])
        if mode not in {"single_server", "standalone", "multi_server_client"}:
            raise SettingsError("mode must be single_server, standalone, or multi_server_client")
        cross_server_relay = raw.get("cross_server_relay", DEFAULT_SETTINGS["cross_server_relay"])
        if type(cross_server_relay) is not bool:
            raise SettingsError("cross_server_relay must be a boolean")
        cross_events = raw.get("cross_server_events", DEFAULT_SETTINGS["cross_server_events"])
        allowed_events = {
            "player_chat", "player_join", "player_quit", "player_death",
            "player_gamemode", "player_advancement", "server_started", "server_stopping",
            "server_broadcast",
        }
        if (
            not isinstance(cross_events, list)
            or not all(isinstance(name, str) and name in allowed_events for name in cross_events)
        ):
            raise SettingsError("cross_server_events contains invalid or private event types")

        providers = _mapping(raw.get("providers", {"control": [], "backup": []}), "providers")
        controls = _control_providers(providers.get("control", []), environment)
        backups = _backup_providers(providers.get("backup", []))
        servers, bridge_secrets, bridge_kinds = _servers(raw.get("servers"), controls, backups, environment)
        try:
            presentation = PresentationSettings.from_mapping(raw.get("presentation", {}), environment)
        except PresentationError as exc:
            raise SettingsError(str(exc)) from exc
        unknown = set(presentation.servers) - {server.server_id for server in servers}
        if unknown:
            raise SettingsError("presentation references an unknown server_id")
        try:
            monitoring = MonitoringConfig.from_mapping(
                raw.get("monitoring", {}), {server.server_id for server in servers}
            )
        except ValueError as exc:
            raise SettingsError(str(exc)) from exc
        try:
            mod_updates = ModUpdateConfig.from_mapping(
                raw.get("mod_updates", {}), {server.server_id for server in servers}
            )
        except ValueError as exc:
            raise SettingsError(str(exc)) from exc
        try:
            console_stream = ConsoleStreamConfig.from_mapping(
                raw.get("console_stream", {}), {server.server_id for server in servers}
            )
        except ValueError as exc:
            raise SettingsError(str(exc)) from exc
        link_options = raw.get("account_linking", {"max_accounts": 0})
        if not isinstance(link_options, Mapping) or set(link_options) - {"max_accounts", "discord_commands"}:
            raise SettingsError("account_linking settings invalid")
        max_links = link_options.get("max_accounts", 0)
        if type(max_links) is not int or not 0 <= max_links <= 100:
            raise SettingsError("account_linking.max_accounts must be an integer between 0 and 100")
        try:
            nickname_sync = NicknameSyncConfig.from_mapping(raw.get("nickname_sync", {}))
        except ValueError as exc:
            raise SettingsError(str(exc)) from exc
        try:
            release_check = ReleaseCheckConfig.from_mapping(raw.get("release_check", {}))
        except ValueError as exc:
            raise SettingsError(str(exc)) from exc
        try:
            mentions = MentionConfig.from_mapping(raw.get("mentions", {}))
        except ValueError as exc:
            raise SettingsError(str(exc)) from exc
        rich_chat = raw.get("rich_chat", False)
        if type(rich_chat) is not bool:
            raise SettingsError("rich_chat must be a boolean")
        try:
            op_sync = OpSyncConfig.from_mapping(raw.get("op_sync", {}))
        except ValueError as exc:
            raise SettingsError(str(exc)) from exc
        proxy_whitelist = ProxyWhitelistConfig.from_mapping(
            raw.get("proxy_whitelist", {}), servers, bridge_kinds,
        )
        avatar_refresh = AvatarRefreshConfig.from_mapping(raw.get("avatar_refresh", {}))
        if (
            avatar_refresh.source == "velocity"
            and bridge_kinds.get(avatar_refresh.source_server_id) != "velocity"
        ):
            raise SettingsError("avatar_refresh.source_server_id must name a velocity bridge peer")
        private_messages = PrivateMessagesConfig.from_mapping(raw.get("private_messages", {}))
        try:
            v3_features = V3FeatureConfig.from_mapping(raw.get("v3_features", {}))
        except ValueError as exc:
            raise SettingsError(str(exc)) from exc
        _validate_local_paths(servers, controls, backups)
        return cls(
            host=host,
            port=port,
            frame_max_bytes=frame_max_bytes,
            heartbeat_interval_seconds=interval,
            heartbeat_timeout_seconds=timeout,
            request_timeout_seconds=request_timeout,
            mode=str(mode),
            cross_server_relay=cross_server_relay,
            cross_server_events=frozenset(cross_events),
            servers=servers,
            control_providers=controls,
            backup_providers=backups,
            presentation=presentation,
            monitoring=monitoring,
            mod_updates=mod_updates,
            console_stream=console_stream,
            max_linked_accounts=max_links,
            account_discord_commands=_strict_bool(
                link_options.get("discord_commands", False), "account_linking.discord_commands"
            ),
            nickname_sync=nickname_sync,
            release_check=release_check,
            mentions=mentions,
            rich_chat=rich_chat,
            op_sync=op_sync,
            proxy_whitelist=proxy_whitelist,
            avatar_refresh=avatar_refresh,
            private_messages=private_messages,
            v3_features=v3_features,
            _bridge_secrets=MappingProxyType(bridge_secrets),
            _bridge_kinds=MappingProxyType(bridge_kinds),
        )

    def server_secret(self, server_id: str) -> str | None:
        return self._bridge_secrets.get(server_id)

    def server_bridge_kind(self, server_id: str) -> str | None:
        return self._bridge_kinds.get(server_id)

    @property
    def recommended_bridge_read_timeout_millis(self) -> int:
        """Minimum Java read timeout with two heartbeat intervals of safety margin."""

        return int(self.heartbeat_interval_seconds * 3_000)


def _mapping(value: object, name: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise SettingsError(f"{name} must be an object")
    return value


def _gateway(raw: Mapping[str, object]) -> tuple[str, int]:
    host = raw.get("host")
    port = raw.get("port")
    if host != "127.0.0.1":
        raise SettingsError("gateway host must be 127.0.0.1")
    if type(port) is not int or not 1 <= port <= 65535:
        raise SettingsError("gateway port must be between 1 and 65535")
    return str(host), port


def _limits(raw: Mapping[str, object]) -> tuple[int, float, float, float]:
    frame = raw.get("frame_max_bytes", DEFAULT_SETTINGS["frame_max_bytes"])
    interval = raw.get("heartbeat_interval_seconds", DEFAULT_SETTINGS["heartbeat_interval_seconds"])
    timeout = raw.get("heartbeat_timeout_seconds", DEFAULT_SETTINGS["heartbeat_timeout_seconds"])
    request = raw.get("request_timeout_seconds", DEFAULT_SETTINGS["request_timeout_seconds"])
    if type(frame) is not int or not 1 <= frame <= 262_144:
        raise SettingsError("frame_max_bytes must be between 1 and 262144")
    if type(interval) not in {int, float} or float(interval) <= 0:
        raise SettingsError("heartbeat_interval_seconds must be positive")
    if type(timeout) not in {int, float} or float(timeout) <= float(interval):
        raise SettingsError("heartbeat_timeout_seconds must exceed interval")
    if type(request) not in {int, float} or float(request) <= 0:
        raise SettingsError("request_timeout_seconds must be positive")
    return frame, float(interval), float(timeout), float(request)


def _provider_list(value: object, kind: str) -> list[Mapping[str, object]]:
    if not isinstance(value, list):
        raise SettingsError(f"{kind} providers must be a list")
    if any(not isinstance(item, Mapping) for item in value):
        raise SettingsError(f"{kind} provider must be an object")
    return list(value)


def _control_providers(
    value: object,
    environ: Mapping[str, str],
) -> tuple[ControlProviderDefinition, ...]:
    definitions: list[ControlProviderDefinition] = []
    seen: set[str] = set()
    for raw in _provider_list(value, "control"):
        provider_id, provider_type, options = _provider_header(raw, "control", seen)
        if provider_type not in {"local_tmux", "pterodactyl", "mcsm"}:
            raise SettingsError(f"unsupported control provider type: {provider_type}")
        if provider_type == "local_tmux":
            _require_absolute_path(options.get("server_dir"), "server_dir")
            _require_text(options.get("session_name"), "session_name")
            argv = options.get("start_argv")
            if not isinstance(argv, list) or not argv or any(not isinstance(item, str) or not item for item in argv):
                raise SettingsError("start_argv must be a non-empty string list")
        else:
            _require_text(options.get("base_url"), "base_url")
            secret_name = _require_text(options.get("api_key_env"), "api_key_env")
            _require_environment(secret_name, environ)
            if provider_type == "mcsm":
                _require_text(options.get("daemon_id"), "daemon_id")
                _require_text(options.get("instance_id"), "instance_id")
        definitions.append(ControlProviderDefinition(provider_id, provider_type, options))
    return tuple(definitions)


def _backup_providers(value: object) -> tuple[BackupProviderDefinition, ...]:
    definitions: list[BackupProviderDefinition] = []
    seen: set[str] = set()
    for raw in _provider_list(value, "backup"):
        provider_id, provider_type, options = _provider_header(raw, "backup", seen)
        if provider_type != "local_tar":
            raise SettingsError(f"unsupported backup provider type: {provider_type}")
        _require_absolute_path(options.get("backup_dir"), "backup_dir")
        definitions.append(BackupProviderDefinition(provider_id, provider_type, options))
    return tuple(definitions)


def _provider_header(
    raw: Mapping[str, object],
    kind: str,
    seen: set[str],
) -> tuple[str, str, Mapping[str, object]]:
    provider_id = _require_text(raw.get("provider_id"), "provider_id")
    if provider_id in seen:
        raise SettingsError(f"duplicate {kind} provider_id: {provider_id}")
    seen.add(provider_id)
    provider_type = _require_text(raw.get("type"), "type")
    options = MappingProxyType(dict(_mapping(raw.get("options"), "options")))
    return provider_id, provider_type, options


def _servers(
    value: object,
    controls: tuple[ControlProviderDefinition, ...],
    backups: tuple[BackupProviderDefinition, ...],
    environ: Mapping[str, str],
) -> tuple[tuple[ManagedServer, ...], dict[str, str], dict[str, str]]:
    if not isinstance(value, list):
        raise SettingsError("servers must be a list")
    control_ids = {item.provider_id for item in controls}
    backup_ids = {item.provider_id for item in backups}
    servers: list[ManagedServer] = []
    secrets: dict[str, str] = {}
    bridge_kinds: dict[str, str] = {}
    seen: set[str] = set()
    for raw_value in value:
        raw = _mapping(raw_value, "server")
        server_id = _require_text(raw.get("server_id"), "server_id")
        if server_id in seen:
            raise SettingsError(f"duplicate server_id: {server_id}")
        seen.add(server_id)
        if "secret" in raw:
            raise SettingsError("servers[].secret is not supported; use bridge.secret_env")
        bridge = _mapping(raw.get("bridge", {"enabled": False}), "bridge")
        if set(bridge) - {"enabled", "secret_env", "peer_kind"}:
            raise SettingsError("unknown bridge option")
        bridge_enabled = bridge.get("enabled", False)
        if type(bridge_enabled) is not bool:
            raise SettingsError("bridge.enabled must be a boolean")
        if bridge_enabled:
            secret_name = _require_text(bridge.get("secret_env"), "bridge.secret_env")
            secrets[server_id] = _require_environment(secret_name, environ)
            peer_kind = bridge.get("peer_kind", "fabric")
            if peer_kind not in {"fabric", "velocity"}:
                raise SettingsError("bridge.peer_kind must be fabric or velocity")
            bridge_kinds[server_id] = str(peer_kind)
        control_id = _optional_text(raw.get("control_provider"), "control_provider")
        backup_id = _optional_text(raw.get("backup_provider"), "backup_provider")
        if control_id is not None and control_id not in control_ids:
            raise SettingsError(f"unknown control provider: {control_id}")
        if backup_id is not None and backup_id not in backup_ids:
            raise SettingsError(f"unknown backup provider: {backup_id}")
        control_target = _optional_text(raw.get("control_target"), "control_target")
        if control_id is not None:
            definition = next(item for item in controls if item.provider_id == control_id)
            if definition.provider_type == "local_tmux":
                session_name = str(definition.options["session_name"])
                if control_target is not None and control_target != session_name:
                    raise SettingsError("local_tmux control_target must match session_name")
        servers.append(
            ManagedServer(
                server_id=server_id,
                bridge_enabled=bridge_enabled,
                control_provider_id=control_id,
                control_target=control_target,
                backup_provider_id=backup_id,
                identity_enabled=_strict_bool(raw.get("identity_enabled", True), "identity_enabled"),
                allow_kill=_strict_bool(raw.get("allow_kill", False), "allow_kill"),
            )
        )
    return tuple(servers), secrets, bridge_kinds


def _validate_local_paths(
    servers: tuple[ManagedServer, ...],
    controls: tuple[ControlProviderDefinition, ...],
    backups: tuple[BackupProviderDefinition, ...],
) -> None:
    control_by_id = {item.provider_id: item for item in controls}
    backup_by_id = {item.provider_id: item for item in backups}
    for server in servers:
        control = control_by_id.get(server.control_provider_id)
        backup = backup_by_id.get(server.backup_provider_id)
        if control is None or backup is None:
            continue
        if control.provider_type != "local_tmux" or backup.provider_type != "local_tar":
            continue
        server_dir = Path(str(control.options["server_dir"])).resolve(strict=False)
        backup_dir = Path(str(backup.options["backup_dir"])).resolve(strict=False)
        if backup_dir == server_dir or server_dir in backup_dir.parents:
            raise SettingsError("backup_dir must not be inside server_dir")


def _strict_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise SettingsError(f"{name} must be a boolean")
    return value


def _require_text(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SettingsError(f"{name} must be a non-empty string")
    return value


def _optional_text(value: object, name: str) -> str | None:
    if value is None:
        return None
    return _require_text(value, name)


def _require_absolute_path(value: object, name: str) -> Path:
    path = Path(_require_text(value, name))
    if not path.is_absolute():
        raise SettingsError(f"{name} must be an absolute path")
    return path


def _require_environment(name: str, environ: Mapping[str, str]) -> str:
    value = environ.get(name)
    if not value:
        raise SettingsError(f"missing required environment variable: {name}")
    return value
