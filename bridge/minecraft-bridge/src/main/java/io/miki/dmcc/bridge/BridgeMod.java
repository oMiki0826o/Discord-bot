package io.miki.dmcc.bridge;

import com.google.gson.JsonElement;
import com.google.gson.JsonObject;
import com.google.gson.JsonParseException;
import com.google.gson.JsonParser;
import com.mojang.brigadier.exceptions.CommandSyntaxException;
import com.mojang.brigadier.arguments.StringArgumentType;
import com.mojang.authlib.GameProfile;
import net.minecraft.network.Connection;
import net.minecraft.server.network.ServerLoginPacketListenerImpl;
import net.fabricmc.api.ModInitializer;
import net.fabricmc.fabric.api.event.lifecycle.v1.ServerLifecycleEvents;
import net.fabricmc.fabric.api.event.lifecycle.v1.ServerTickEvents;
import net.fabricmc.fabric.api.command.v2.CommandRegistrationCallback;
import net.fabricmc.fabric.api.message.v1.ServerMessageEvents;
import net.fabricmc.fabric.api.networking.v1.ServerPlayConnectionEvents;
import net.fabricmc.loader.api.FabricLoader;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;
import net.minecraft.network.chat.Component;
import net.minecraft.network.protocol.game.ClientboundSetTitleTextPacket;
import net.minecraft.network.protocol.game.ClientboundSetTitlesAnimationPacket;
import net.minecraft.sounds.SoundEvents;
import net.minecraft.sounds.SoundSource;
import net.minecraft.advancements.AdvancementHolder;
import net.minecraft.advancements.AdvancementProgress;
import net.minecraft.advancements.DisplayInfo;
import net.minecraft.world.level.GameRules;
import net.minecraft.world.level.GameType;
import net.minecraft.world.level.storage.LevelResource;
import net.minecraft.commands.CommandSourceStack;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.io.IOException;
import java.time.Duration;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Map;
import java.util.LinkedHashMap;
import java.util.UUID;
import java.util.ArrayList;
import java.util.List;
import java.util.stream.Stream;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.RejectedExecutionException;
import java.util.concurrent.ThreadPoolExecutor;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicBoolean;

import static net.minecraft.commands.Commands.literal;
import static net.minecraft.commands.Commands.argument;

/**
 * Fabric server entrypoint for the staged DMCC Bridge.
 *
 * <p>The network client is deliberately added after the protocol handshake and Bridge configuration
 * layers have tests. Keeping this entrypoint small means the first generated JAR can safely load
 * without opening a connection to a Bot.</p>
 */
public final class BridgeMod implements ModInitializer {
    /** Stable logger name for server operators. */
    public static final Logger LOGGER = LoggerFactory.getLogger("minecraft_bridge");
    private static volatile BridgeMod activeInstance;
    private volatile BridgeRuntime runtime;
    private volatile BridgeSettings appliedSettings;
    private volatile String serverId;
    private long metricTickCounter;
    private long metricWindowStart;
    private int metricWindowTicks;
    private double measuredTps = Double.NaN;
    private final AtomicBoolean startupAnnouncementQueued = new AtomicBoolean();
    private final Map<String, PendingPlayer> pendingLinkPlayers = new ConcurrentHashMap<>();
    private final CommandEchoSuppressor commandEchoes = new CommandEchoSuppressor();
    private final SourceCommandTracker sourceCommands = new SourceCommandTracker();
    private final LinkGateRegistry loginGate = new LinkGateRegistry(
        System::nanoTime, TimeUnit.SECONDS.toNanos(5)
    );
    private volatile boolean requireLinking;
    private volatile String unlinkedPlayerAction = "kick";
    private volatile boolean opSyncEnabled;
    private volatile boolean relayPlayerCommands;
    private volatile boolean overwriteNativeMessages;
    private volatile boolean echoPlayerCommands;
    private volatile boolean echoGameMode;
    private volatile MinecraftTranslations translations = MinecraftTranslations.empty();
    private volatile Path translationDirectory;
    private volatile String translationLocale = "en_us";
    private volatile String translationVersion;
    private volatile List<Path> translationRoots = List.of();
    private volatile MinecraftPackTranslations.Snapshot selectedPackTranslations =
        MinecraftPackTranslations.Snapshot.empty();
    private final OpSyncApplier opSyncApplier = new OpSyncApplier();
    private final FreezeRegistry frozenPlayers = new FreezeRegistry(
        System::nanoTime, TimeUnit.MINUTES.toNanos(5)
    );
    private final LinkGateRegistry freezeChecks = new LinkGateRegistry(
        System::nanoTime, TimeUnit.SECONDS.toNanos(5)
    );
    private final Map<UUID, FreezeSession> freezeSessions = new ConcurrentHashMap<>();
    private final Map<UUID, Long> freezeCorrectedAt = new ConcurrentHashMap<>();
    private final Map<String, PendingPlayer> pendingUnlinkPlayers = new ConcurrentHashMap<>();
    private volatile long pendingRequestTtlMillis = 120_000;
    private volatile int gracefulShutdownTimeoutMillis = 1_500;
    private ScheduledExecutorService statsWorker = createStatsWorker();
    private ExecutorService logWorker = createLogWorker();

    private static ExecutorService createLogWorker() {
        return new ThreadPoolExecutor(1, 1, 0, TimeUnit.SECONDS, new ArrayBlockingQueue<>(8), task -> {
            Thread thread = new Thread(task, "dmcc-console-log");
            thread.setDaemon(true);
            return thread;
        });
    }
    private record LogCursor(BridgeClient peer, String fileId, long offset, int finalBytes) { }
    private volatile LogCursor lastLogCursor;
    private java.util.concurrent.ScheduledFuture<?> officialLanguageTask;

    private static ScheduledExecutorService createStatsWorker() {
        return Executors.newSingleThreadScheduledExecutor(runnable -> {
            Thread thread = new Thread(runnable, "dmcc-bridge-stats");
            thread.setDaemon(true);
            return thread;
        });
    }

    @Override
    public void onInitialize() {
        activeInstance = this;
        ServerLifecycleEvents.SERVER_STARTED.register(this::startRuntime);
        ServerLifecycleEvents.END_DATA_PACK_RELOAD.register((server, manager, success) -> {
            if (success) {
                selectedPackTranslations = MinecraftPackTranslations.snapshot(
                    server, translationLocale
                );
                refreshTranslations();
            }
        });
        ServerLifecycleEvents.SERVER_STOPPED.register(this::stopRuntime);
        ServerTickEvents.END_SERVER_TICK.register(server -> {
            checkFrozenPlayers(server);
            publishMetricsOnTick(server);
        });
        ServerMessageEvents.ALLOW_CHAT_MESSAGE.register((message, sender, params) -> {
            if (!overwriteNativeMessages) return true;
            if (sender.level().getServer() == null) return true;
            sender.level().getServer().getPlayerList().broadcastSystemMessage(
                NativeMessageFormatter.playerChat(sender.getName().getString(), message.signedContent()),
                false
            );
            relayPlayerChat(sender, message.signedContent());
            return false;
        });
        // Fabric API calls COMMAND_MESSAGE only for broadcasts addressed to
        // all players (e.g. /say and /me); recipient-scoped /msg is excluded.
        ServerMessageEvents.ALLOW_COMMAND_MESSAGE.register((message, source, params) -> {
            if (!overwriteNativeMessages) return true;
            source.getServer().getPlayerList().broadcastSystemMessage(
                NativeMessageFormatter.publicCommand(source.getTextName(), message.signedContent()),
                false
            );
            relayPublicCommand(source.getTextName(), message.signedContent());
            return false;
        });
        ServerMessageEvents.COMMAND_MESSAGE.register((message, source, params) ->
            relayPublicCommand(source.getTextName(), message.signedContent())
        );
        ServerMessageEvents.CHAT_MESSAGE.register((message, sender, params) ->
            relayPlayerChat(sender, message.signedContent())
        );
        ServerPlayConnectionEvents.JOIN.register((handler, sender, server) -> {
            freezeOnJoin(handler.getPlayer());
            relayPlayerEvent("player_join", handler.getPlayer());
        });
        CommandRegistrationCallback.EVENT.register((dispatcher, registryAccess, environment) -> dispatcher.register(
            literal("dmcc")
                .then(literal("link").executes(context -> requestLink(
                    context.getSource().getServer(), context.getSource().getEntity())))
                .then(literal("unlink").executes(context -> requestUnlink(
                    context.getSource().getServer(), context.getSource().getEntity())))
                .then(literal("refresh").requires(source -> source.hasPermission(3))
                    .executes(context -> refreshLocalPresentation(context.getSource().getServer())))
                .then(literal("reload").requires(source -> source.hasPermission(4))
                    .executes(context -> reloadLocalConfiguration(context.getSource())))
                .then(literal("help").executes(context -> localHelp(context.getSource())))
                .then(literal("info").executes(context -> localInfo(context.getSource())))
                .then(literal("stats")
                    .then(argument("type", StringArgumentType.word())
                        .then(argument("stat", StringArgumentType.word())
                            .executes(context -> localStats(context.getSource(),
                                StringArgumentType.getString(context, "type"),
                                StringArgumentType.getString(context, "stat"))))))
                .then(literal("update").executes(context -> localUpdate(context.getSource())))
                .then(literal("pm")
                    .then(argument("player", StringArgumentType.word())
                        .then(argument("message", StringArgumentType.greedyString())
                            .executes(context -> sendPrivateFromMinecraft(
                                context.getSource(),
                                StringArgumentType.getString(context, "player"),
                                StringArgumentType.getString(context, "message")
                            )))))
        ));
        LOGGER.info("Minecraft Bridge initialized; waiting for server lifecycle.");
    }

    /** Called only by the game-mode Mixin; no Discord API enters the Java process. */
    public static void relayGameModeChange(ServerPlayer player, GameType gameType) {
        BridgeMod active = activeInstance;
        if (active != null) active.sendGameModeChange(player, gameType);
    }

    /** Called only by the advancement Mixin after Minecraft has granted its reward. */
    public static void relayAdvancement(
        ServerPlayer player,
        AdvancementHolder advancement,
        AdvancementProgress progress
    ) {
        BridgeMod active = activeInstance;
        if (active != null) active.sendAdvancement(player, advancement, progress);
    }

    /** A strict public-command allowlist is checked before publishing any command. */
    public static void relayPlayerCommand(ServerPlayer player, String command) {
        BridgeMod mod = activeInstance;
        if (mod == null || !mod.relayPlayerCommands || player == null) return;
        String visible = PublicPlayerCommandPolicy.sanitize(command);
        if (visible.isEmpty() || mod.runtime == null || mod.serverId == null) return;
        mod.sourceCommands.observe(player.getName().getString(), command);
        boolean emitted = mod.runtime.publishEvent(new ProtocolEnvelope(
            1, "player_command", mod.serverId, null,
            Map.of("minecraft_uuid", player.getStringUUID(),
                "player_name", player.getName().getString(), "message", visible)
        ));
        if (emitted && mod.echoPlayerCommands) {
            player.sendSystemMessage(Component.literal("[DMCC command] " + visible));
        }
    }

    /** Called only by the player-death Mixin while the original death message remains available. */
    public static void relayDeath(ServerPlayer player) {
        BridgeMod active = activeInstance;
        if (active != null) active.sendDeath(player);
    }

    private void startRuntime(MinecraftServer server) {
        if (statsWorker.isShutdown()) {
            statsWorker = createStatsWorker();
        }
        if (logWorker.isShutdown()) logWorker = createLogWorker();
        Path configPath = FabricLoader.getInstance().getConfigDir().resolve("minecraft-bridge.properties");
        try (var reader = Files.newBufferedReader(configPath)) {
            BridgeSettings settings = BridgeSettings.fromReader(reader);
            if (!"fabric".equals(settings.bridgeKind())) {
                throw new ProtocolException("Fabric bridge requires bridge_kind=fabric");
            }
            serverId = settings.serverId();
            pendingRequestTtlMillis = settings.pendingRequestTtlMillis();
            gracefulShutdownTimeoutMillis = settings.gracefulShutdownTimeoutMillis();
            requireLinking = settings.requireLinking();
            unlinkedPlayerAction = settings.unlinkedPlayerAction();
            opSyncEnabled = settings.opSyncEnabled();
            relayPlayerCommands = settings.relayPlayerCommands();
            overwriteNativeMessages = settings.overwriteNativeMessages();
            NativeFormatPolicy nativePreview = NativeFormatPolicy.load(configPath);
            NativeMessageFormatter.configure(nativePreview);
            echoPlayerCommands = nativePreview.echoPlayerCommands();
            echoGameMode = nativePreview.echoGameMode();
            translationLocale = settings.translationLocale();
            translationVersion = server.getServerVersion();
            translationDirectory = configPath.resolveSibling("minecraft-bridge").resolve("lang");
            translationRoots = FabricLoader.getInstance().getAllMods().stream()
                .flatMap(mod -> mod.getRootPaths().stream())
                .limit(256).toList();
            selectedPackTranslations = MinecraftPackTranslations.snapshot(server, translationLocale);
            refreshTranslations();
            statsWorker.scheduleAtFixedRate(this::refreshTranslations, 300, 300, TimeUnit.SECONDS);
            configureOfficialLanguageTask(configPath);
            if (opSyncEnabled) {
                try {
                    opSyncApplier.configure(configPath.resolveSibling("minecraft-bridge-managed-ops.properties"));
                } catch (IOException badLedger) {
                    opSyncEnabled = false;
                    LOGGER.error("DMCC OP sync disabled: ownership ledger unavailable", badLedger);
                }
            }
            appliedSettings = settings;
            runtime = new BridgeRuntime(
                () -> new BridgeClient(settings, (client, envelope) -> handleGatewayPacket(server, client, envelope)),
                1_000,
                30_000,
                () -> sendServerStarted(server)
            );
            runtime.start();
            statsWorker.scheduleAtFixedRate(this::cleanupExpiredPending, 60, 60, TimeUnit.SECONDS);
            LOGGER.info("Minecraft Bridge connecting as server_id={}", settings.serverId());
        } catch (IOException | ProtocolException exception) {
            LOGGER.error("Minecraft Bridge disabled: unable to read {}", configPath, exception);
        }
    }

    /** Called from the login-thread mixin; never waits for Discord or another thread. */
    public static boolean shouldHoldLogin(
        ServerLoginPacketListenerImpl listener, Connection connection, GameProfile profile
    ) {
        BridgeMod mod = activeInstance;
        if (mod == null || !mod.requireLinking || !"kick".equals(mod.unlinkedPlayerAction)) return false;
        if (!connection.isConnected()) return false;
        UUID uuid = profileIdentifier(profile);
        String name = profileName(profile);
        if (uuid == null || name == null || !name.matches("[A-Za-z0-9_]{3,16}")) return false;
        BridgeRuntime active = mod.runtime;
        LinkGateRegistry.Decision decision = mod.loginGate.poll(
            uuid, connection, active != null && active.isAuthenticated(),
            requestId -> mod.sendLinkCheck(uuid, name, requestId)
        );
        if (decision.verdict() == LinkGateRegistry.Verdict.WAIT) return true;
        if (decision.verdict() == LinkGateRegistry.Verdict.DENY) {
            listener.disconnect(Component.literal(
                "Discord account linking required. In Discord use /dmcc link " + decision.code()
            ));
            return true;
        }
        return false;
    }

    private static UUID profileIdentifier(GameProfile profile) {
        Object value = profileAccessor(profile, "id", "getId");
        return value instanceof UUID uuid ? uuid : null;
    }

    private static String profileName(GameProfile profile) {
        Object value = profileAccessor(profile, "name", "getName");
        return value instanceof String name ? name : null;
    }

    private static Object profileAccessor(GameProfile profile, String first, String second) {
        for (String accessor : new String[]{first, second}) {
            try {
                return profile.getClass().getMethod(accessor).invoke(profile);
            } catch (ReflectiveOperationException | SecurityException ignored) {
                // Authlib has used both property and JavaBean names across MC versions.
            }
        }
        return null;
    }

    private boolean sendLinkCheck(UUID uuid, String name, String requestId) {
        BridgeRuntime active = runtime;
        if (active == null || !active.isAuthenticated() || serverId == null) return false;
        var sent = active.sendRequired(new ProtocolEnvelope(
            1, "link_status_request", serverId, requestId,
            Map.of("minecraft_uuid", uuid.toString(), "minecraft_name", name)
        ));
        return !sent.isCompletedExceptionally();
    }

    private void handleLinkStatusResponse(ProtocolEnvelope envelope) {
        Object uuid = envelope.data().get("minecraft_uuid");
        Object linked = envelope.data().get("linked");
        if (!(uuid instanceof String identifier) || !(linked instanceof Boolean result)
            || envelope.requestId() == null) return;
        try {
            UUID parsed = UUID.fromString(identifier);
            Object code = envelope.data().get("code");
            loginGate.respond(parsed, envelope.requestId(), result,
                code instanceof String text ? text : null);
            freezeChecks.respond(parsed, envelope.requestId(), result,
                code instanceof String text ? text : null);
        } catch (IllegalArgumentException ignored) {
            // Invalid or stale responses cannot prevent a vanilla login.
        }
    }

    /** Can be used by mixins on the server thread to gate frozen movement and actions. */
    public static boolean isFrozenPlayer(ServerPlayer player) {
        BridgeMod mod = activeInstance;
        if (mod == null || player == null) return false;
        BridgeRuntime active = mod.runtime;
        return mod.frozenPlayers.isFrozen(
            player.getUUID(), active != null && active.isAuthenticated()
        );
    }

    public static void correctFrozenPlayer(ServerPlayer player) {
        BridgeMod mod = activeInstance;
        if (mod == null || !isFrozenPlayer(player)) return;
        UUID uuid = player.getUUID();
        long now = System.nanoTime();
        Long last = mod.freezeCorrectedAt.get(uuid);
        if (last != null && now - last < TimeUnit.SECONDS.toNanos(1)) return;
        FreezeRegistry.Anchor anchor = mod.frozenPlayers.anchor(uuid);
        if (anchor == null) return;
        mod.freezeCorrectedAt.put(uuid, now);
        player.connection.teleport(anchor.x(), anchor.y(), anchor.z(), anchor.yaw(), anchor.pitch());
    }

    private void freezeOnJoin(ServerPlayer player) {
        BridgeRuntime active = runtime;
        if (!requireLinking || !"freeze".equals(unlinkedPlayerAction)
            || active == null || !active.isAuthenticated()) return;
        UUID uuid = player.getUUID();
        frozenPlayers.freeze(uuid, new FreezeRegistry.Anchor(
            player.getX(), player.getY(), player.getZ(), player.getYRot(), player.getXRot()
        ));
        freezeSessions.put(uuid, new FreezeSession());
        player.sendSystemMessage(Component.literal(
            "DMCC: Checking your Discord account link. You can still use chat and commands."
        ));
    }

    private void checkFrozenPlayers(MinecraftServer server) {
        if (freezeSessions.isEmpty()) return;
        BridgeRuntime active = runtime;
        boolean available = active != null && active.isAuthenticated();
        long now = System.nanoTime();
        for (var item : new ArrayList<>(freezeSessions.entrySet())) {
            UUID uuid = item.getKey();
            FreezeSession session = item.getValue();
            ServerPlayer player = server.getPlayerList().getPlayer(uuid);
            if (player == null || !frozenPlayers.isFrozen(uuid, available)) {
                releaseFreeze(uuid);
                continue;
            }
            if (now < session.nextRequestAtNanos) continue;
            LinkGateRegistry.Decision decision = freezeChecks.poll(
                uuid, player, available,
                requestId -> sendLinkCheck(uuid, player.getName().getString(), requestId)
            );
            if (decision.verdict() == LinkGateRegistry.Verdict.WAIT) continue;
            if (decision.verdict() == LinkGateRegistry.Verdict.ALLOW) {
                releaseFreeze(uuid);
                player.sendSystemMessage(Component.literal(
                    "DMCC: Account linking verified or service unavailable. You may play."
                ));
                continue;
            }
            String code = decision.code();
            if (!code.equals(session.lastCode)) {
                session.lastCode = code;
                player.sendSystemMessage(LinkPromptComponents.linkCode(code));
            }
            freezeChecks.clear(uuid);
            session.nextRequestAtNanos = now + TimeUnit.SECONDS.toNanos(15);
        }
    }

    private void releaseFreeze(UUID uuid) {
        frozenPlayers.release(uuid);
        freezeChecks.clear(uuid);
        freezeSessions.remove(uuid);
        freezeCorrectedAt.remove(uuid);
    }

    private static final class FreezeSession {
        long nextRequestAtNanos;
        String lastCode = "";
    }

    private void handleGatewayPacket(MinecraftServer server, BridgeClient client, ProtocolEnvelope envelope) {
        BridgeRuntime active = runtime;
        if (active == null || !active.isCurrentConnection(client)) return;
        if (envelope.type().equals("command_request")) {
            handleCommandRequest(server, client, envelope);
            return;
        }
        if (envelope.type().equals("link_response")) {
            handleLinkResponse(server, client, envelope);
            return;
        }
        if (envelope.type().equals("unlink_response")) {
            handleUnlinkResponse(server, client, envelope);
            return;
        }
        if (envelope.type().equals("link_status_response")) {
            handleLinkStatusResponse(envelope);
            return;
        }
        if (envelope.type().equals("op_sync_apply")) {
            if (!opSyncEnabled) return;
            var validated = OpSyncPolicy.parse(envelope.data());
            if (validated.isEmpty()) return;
            server.execute(() -> {
                BridgeRuntime live = runtime;
                if (live == null || !live.isCurrentConnection(client)) return;
                OpSyncApplier.ApplyReport result = opSyncApplier.applyWithReport(server, validated.get());
                if (result.updated() > 0) LOGGER.info(
                    "DMCC synchronized {} managed linked-player operator records", result.updated()
                );
                if (envelope.requestId() != null) {
                    sendRequired(client, new ProtocolEnvelope(
                        1, "op_sync_response", envelope.serverId(), envelope.requestId(),
                        Map.of("ok", result.failed() == 0,
                            "updated", result.updated(), "failed", result.failed())
                    ), "operator sync confirmation");
                }
            });
            return;
        }
        if (envelope.type().equals("minecraft_private_message")) {
            handlePrivateFromDiscord(server, client, envelope);
            return;
        }
        if (envelope.type().equals("server_info_request")) {
            handleServerInfoRequest(server, client, envelope);
            return;
        }
        if (envelope.type().equals("autocomplete_request")) {
            handleAutocompleteRequest(server, client, envelope);
            return;
        }
        if (envelope.type().equals("log_request")) {
            handleLogRequest(server, client, envelope);
            return;
        }
        if (envelope.type().equals("stats_request")) {
            handleStatsRequest(server, client, envelope);
            return;
        }
        if (envelope.type().equals("player_mention")) {
            var request = PlayerMentionRequest.parse(envelope.data());
            if (request.isEmpty()) return;
            server.execute(() -> {
                BridgeRuntime live = runtime;
                if (live == null || !live.isCurrentConnection(client)) return;
                for (UUID uuid : request.get().players()) {
                    ServerPlayer target = server.getPlayerList().getPlayer(uuid);
                    if (target != null) {
                        PlayerMentionRequest mention = request.get();
                        Component notice = Component.literal(mention.message());
                        if (mention.style().equals("title")) {
                            target.connection.send(new ClientboundSetTitlesAnimationPacket(10, 70, 20));
                            target.connection.send(new ClientboundSetTitleTextPacket(notice));
                        } else {
                            target.displayClientMessage(notice, mention.actionBar());
                        }
                        if (mention.sound()) {
                            target.playNotifySound(SoundEvents.NOTE_BLOCK_PLING.value(), SoundSource.MASTER, 1.0F, 2.0F);
                        }
                    }
                }
            });
            return;
        }
        if (envelope.type().equals("minecraft_components")) {
            var decoded = RichTextComponents.parse(envelope.data());
            if (decoded.isEmpty()) return;
            server.execute(() -> {
                BridgeRuntime live = runtime;
                if (live == null || !live.isCurrentConnection(client)) return;
                server.getPlayerList().broadcastSystemMessage(decoded.get(), false);
            });
            return;
        }
        if (!envelope.type().equals("minecraft_message")) return;
        Object rawMessage = envelope.data().get("message");
        if (!(rawMessage instanceof String message) || message.isBlank()) return;
        server.execute(() -> {
            BridgeRuntime live = runtime;
            if (live == null || !live.isCurrentConnection(client)) return;
            server.getPlayerList().broadcastSystemMessage(Component.literal(message), false);
        });
    }

    /**
     * Reload local display, message and language settings without disconnecting
     * the authenticated transport or changing OP ownership.
     */
    private void configureOfficialLanguageTask(Path configPath) {
        java.util.concurrent.ScheduledFuture<?> prior = officialLanguageTask;
        if (prior != null) prior.cancel(false);
        officialLanguageTask = null;
        if (!OfficialLanguageUpdater.enabled(configPath) || statsWorker.isShutdown()) return;
        OfficialLanguageUpdater updater = new OfficialLanguageUpdater();
        officialLanguageTask = statsWorker.scheduleWithFixedDelay(() -> {
            Path directory = translationDirectory;
            String version = translationVersion;
            String locale = translationLocale;
            if (directory == null || version == null || locale == null) return;
            try {
                if (updater.update(directory, version, locale)) {
                    refreshTranslations();
                    LOGGER.info("DMCC official Minecraft language cache refreshed");
                }
            } catch (IOException invalid) {
                LOGGER.warn("DMCC official language update skipped: {}", invalid.toString());
            }
        }, 5, 43_200, TimeUnit.SECONDS);
    }

    /** Reload the entire Fabric bridge config, keeping the live runtime on parse failure.
     * Network connections are rebuilt only if the peer/auth settings changed.
     * The command runs on the Minecraft thread, while reconnects remain on the
     * existing BridgeRuntime worker thread.
     */
    private int reloadLocalConfiguration(CommandSourceStack source) {
        MinecraftServer server = source.getServer();
        Path file = FabricLoader.getInstance().getConfigDir().resolve("minecraft-bridge.properties");
        try {
            final BridgeSettings next;
            try (var reader = Files.newBufferedReader(file)) {
                next = BridgeSettings.fromReader(reader);
            }
            if (!"fabric".equals(next.bridgeKind())) {
                throw new ProtocolException("Fabric bridge requires bridge_kind=fabric");
            }
            // Parse every local format option before changing the active runtime.
            NativeFormatPolicy format = NativeFormatPolicy.load(file);
            MinecraftPackTranslations.Snapshot packSnapshot =
                MinecraftPackTranslations.snapshot(server, next.translationLocale());

            BridgeRuntime active = runtime;
            if (active == null) {
                // Recover after an invalid/missing configuration at initial startup.
                startRuntime(server);
                if (runtime == null) {
                    source.sendFailure(Component.literal("DMCC reload failed; check server logs."));
                    return 0;
                }
                source.sendSuccess(() -> Component.literal(
                    "DMCC configuration loaded; connecting to Gateway."), false);
                return 1;
            }

            BridgeSettings previous = appliedSettings;
            boolean reconnect = previous == null || BridgeReloadPlan.requiresReconnect(previous, next);
            // Failed ownership-ledger reads reject the reload without changing
            // login privileges or abandoning the old connection.
            if (next.opSyncEnabled()) {
                opSyncApplier.configure(file.resolveSibling("minecraft-bridge-managed-ops.properties"));
            }

            // Commit validated local settings. Network teardown is deferred to
            // BridgeRuntime, never a blocking join on Minecraft's tick thread.
            appliedSettings = next;
            serverId = next.serverId();
            pendingRequestTtlMillis = next.pendingRequestTtlMillis();
            gracefulShutdownTimeoutMillis = next.gracefulShutdownTimeoutMillis();
            requireLinking = next.requireLinking();
            unlinkedPlayerAction = next.unlinkedPlayerAction();
            opSyncEnabled = next.opSyncEnabled();
            relayPlayerCommands = next.relayPlayerCommands();
            overwriteNativeMessages = next.overwriteNativeMessages();
            NativeMessageFormatter.configure(format);
            echoPlayerCommands = format.echoPlayerCommands();
            echoGameMode = format.echoGameMode();
            translationLocale = next.translationLocale();
            selectedPackTranslations = packSnapshot;
            if (!next.opSyncEnabled()) opSyncApplier.clear();
            if (reconnect || !next.requireLinking()
                || (previous != null && (previous.requireLinking() != next.requireLinking()
                    || !previous.unlinkedPlayerAction().equals(next.unlinkedPlayerAction())))) {
                loginGate.clearAll();
                freezeChecks.clearAll();
                frozenPlayers.clearAll();
                freezeSessions.clear();
                freezeCorrectedAt.clear();
                pendingLinkPlayers.clear();
                pendingUnlinkPlayers.clear();
            }
            statsWorker.execute(this::refreshTranslations);
            configureOfficialLanguageTask(file);
            if (reconnect) {
                active.reconfigure(() -> new BridgeClient(next,
                    (client, envelope) -> handleGatewayPacket(server, client, envelope)));
            }
            final String status = reconnect
                ? "DMCC configuration reloaded; reconnecting to Gateway."
                : "DMCC configuration reloaded; Gateway connection retained.";
            source.sendSuccess(() -> Component.literal(status), false);
            LOGGER.info("DMCC full configuration reload completed (reconnect={})", reconnect);
            return 1;
        } catch (IOException | RuntimeException invalid) {
            LOGGER.warn("DMCC configuration reload rejected; active settings retained ({})",
                invalid.getClass().getSimpleName());
            source.sendFailure(Component.literal(
                "DMCC reload failed; correct minecraft-bridge.properties and check server logs."));
            return 0;
        }
    }

    private int localHelp(CommandSourceStack source) {
        String available = source.hasPermission(4)
            ? "help, info, stats <type> <stat>, update, link, unlink, pm, refresh, reload"
            : source.hasPermission(3)
                ? "help, info, stats <type> <stat>, update, link, unlink, pm, refresh"
                : "help, info, stats <type> <stat>, update, link, unlink, pm";
        source.sendSuccess(() -> Component.literal("DMCC commands: " + available), false);
        return 1;
    }

    private int localInfo(CommandSourceStack source) {
        MinecraftServer server = source.getServer();
        BridgeRuntime current = runtime;
        String status = current != null && current.isAuthenticated() ? "online" : "offline";
        source.sendSuccess(() -> Component.literal("DMCC: " + status
            + ", server=" + (serverId == null ? "unconfigured" : serverId)
            + ", Minecraft=" + server.getServerVersion()
            + ", players=" + server.getPlayerCount() + "/" + server.getMaxPlayers()), false);
        return 1;
    }

    private int localStats(CommandSourceStack source, String type, String stat) {
        try {
            BridgeLocalStats.identifier(type);
            BridgeLocalStats.identifier(stat);
        } catch (IllegalArgumentException invalid) {
            source.sendFailure(Component.literal("DMCC: invalid statistic identifier."));
            return 0;
        }
        MinecraftServer server = source.getServer();
        Path directory = server.getWorldPath(LevelResource.PLAYER_STATS_DIR);
        Map<UUID, String> known = server.getPlayerList().getPlayers().stream().collect(
            java.util.stream.Collectors.toUnmodifiableMap(
                ServerPlayer::getUUID, player -> player.getName().getString()));
        if (statsWorker.isShutdown()) return 0;
        statsWorker.execute(() -> {
            final String result;
            try { result = BridgeLocalStats.read(directory, known, type, stat); }
            catch (IOException error) {
                server.execute(() -> source.sendFailure(Component.literal("DMCC: statistics unavailable.")));
                return;
            }
            server.execute(() -> source.sendSuccess(() -> Component.literal(result), false));
        });
        source.sendSuccess(() -> Component.literal("DMCC: reading player statistics..."), false);
        return 1;
    }

    private int localUpdate(CommandSourceStack source) {
        MinecraftServer server = source.getServer();
        if (statsWorker.isShutdown()) return 0;
        statsWorker.execute(() -> {
            try {
                String result = BridgeUpdateChecker.latestRelease();
                server.execute(() -> source.sendSuccess(() -> Component.literal(result), false));
            } catch (IOException problem) {
                server.execute(() -> source.sendFailure(Component.literal(
                    "DMCC: release lookup unavailable; check GitHub Releases manually.")));
            }
        });
        source.sendSuccess(() -> Component.literal("DMCC: checking releases..."), false);
        return 1;
    }

    private int refreshLocalPresentation(MinecraftServer server) {
        Path file = FabricLoader.getInstance().getConfigDir().resolve("minecraft-bridge.properties");
        try (var reader = Files.newBufferedReader(file)) {
            BridgeSettings snapshot = BridgeSettings.fromReader(reader);
            NativeFormatPolicy nativePolicy = NativeFormatPolicy.load(file);
            if (!snapshot.serverId().equals(serverId)) {
                LOGGER.warn("DMCC display refresh rejected: server_id changed");
                return 0;
            }
            NativeMessageFormatter.configure(nativePolicy);
            echoPlayerCommands = nativePolicy.echoPlayerCommands();
            echoGameMode = nativePolicy.echoGameMode();
            overwriteNativeMessages = snapshot.overwriteNativeMessages();
            relayPlayerCommands = snapshot.relayPlayerCommands();
            translationLocale = snapshot.translationLocale();
            selectedPackTranslations = MinecraftPackTranslations.snapshot(server, translationLocale);
            statsWorker.execute(this::refreshTranslations);
            configureOfficialLanguageTask(file);
            LOGGER.info("DMCC native presentation and language update scheduling refreshed");
            return 1;
        } catch (IOException | ProtocolException invalid) {
            LOGGER.warn("DMCC presentation refresh rejected: {}", invalid.toString());
            return 0;
        }
    }

    private static String normalizePrivateText(Object raw) {
        if (!(raw instanceof String text) || text.isBlank() || text.length() > 750) return null;
        if (text.chars().anyMatch(ch -> ch < 32 || ch == 127)) return null;
        return text.strip().replaceAll("(?i)@everyone", "[everyone]")
            .replaceAll("(?i)@here", "[here]");
    }

    /**
     * Minecraft's own /dmcc pm is explicit and recipient scoped. Never publish
     * this event to general Minecraft chat or the public Discord relay.
     */
    private int sendPrivateFromMinecraft(
        CommandSourceStack source, String targetName, String raw
    ) throws CommandSyntaxException {
        ServerPlayer sender = source.getPlayerOrException();
        if (targetName == null || !targetName.matches("[A-Za-z0-9_]{3,16}")) return 0;
        String message = normalizePrivateText(raw);
        if (message == null) return 0;
        ServerPlayer recipient = source.getServer().getPlayerList().getPlayerByName(targetName);
        if (recipient == null) {
            sender.sendSystemMessage(Component.literal("DMCC private: player is offline."));
            return 0;
        }
        recipient.sendSystemMessage(Component.literal(
            "[DMCC private] <" + sender.getName().getString() + "> " + message
        ));
        sender.sendSystemMessage(Component.literal(
            "[DMCC private → " + recipient.getName().getString() + "] " + message
        ));
        BridgeRuntime active = runtime;
        if (active != null && serverId != null) {
            active.publishEvent(new ProtocolEnvelope(
                1, "player_private_message", serverId, null, Map.of(
                    "sender_uuid", sender.getStringUUID(),
                    "sender_name", sender.getName().getString(),
                    "recipient_uuid", recipient.getStringUUID(),
                    "message", message
                )
            ));
        }
        return 1;
    }

    private void handlePrivateFromDiscord(MinecraftServer server, BridgeClient client, ProtocolEnvelope envelope) {
        Object rawUuid = envelope.data().get("recipient_uuid");
        Object rawSender = envelope.data().get("sender_name");
        String message = normalizePrivateText(envelope.data().get("message"));
        if (!(rawUuid instanceof String uuidText)
            || !uuidText.matches("[a-fA-F0-9-]{36}")
            || !(rawSender instanceof String senderName)
            || !senderName.matches("[A-Za-z0-9_]{3,16}")
            || message == null) {
            sendPrivateResult(client, envelope, false);
            return;
        }
        final UUID uuid;
        try {
            uuid = UUID.fromString(uuidText);
        } catch (IllegalArgumentException invalid) {
            sendPrivateResult(client, envelope, false);
            return;
        }
        server.execute(() -> {
            BridgeRuntime live = runtime;
            if (live == null || !live.isCurrentConnection(client)) return;
            ServerPlayer recipient = server.getPlayerList().getPlayer(uuid);
            boolean delivered = recipient != null;
            if (delivered) {
                recipient.sendSystemMessage(Component.literal(
                    "[DMCC private Discord] <" + senderName + "> " + message
                ));
            }
            sendPrivateResult(client, envelope, delivered);
        });
    }

    private void sendPrivateResult(BridgeClient client, ProtocolEnvelope request, boolean ok) {
        if (request.requestId() == null) return;
        sendRequired(client, new ProtocolEnvelope(
            1, "minecraft_private_response", request.serverId(), request.requestId(),
            Map.of("ok", ok)
        ), "private message delivery status");
    }

    /**
     * Public source /msg @a: the exact selector is required before this method
     * can be called. Never use this method for private recipient variants.
     */
    public static void relayVanillaAllPlayersMessage(
        CommandSourceStack source, String content
    ) {
        BridgeMod mod = activeInstance;
        if (mod == null || source == null || content == null) return;
        BridgeRuntime active = mod.runtime;
        if (active == null || mod.serverId == null) return;
        String safe = PublicTellrawPolicy.sanitize(content);
        if (safe.isBlank()) return;
        active.publishEvent(new ProtocolEnvelope(
            1, "server_broadcast", mod.serverId, null,
            Map.of("player_name", source.getTextName(), "message", safe,
                "source_event", "msg", "public_broadcast", true)
        ));
    }

    /**
     * Vanilla /msg, /tell, /w with one direct recipient. The Gateway delivers
     * privately, only when BOTH linked users have explicitly consented.
     */
    public static void relayVanillaPrivate(
        ServerPlayer sender, ServerPlayer recipient, String raw
    ) {
        BridgeMod mod = activeInstance;
        if (mod == null || sender == null || recipient == null) return;
        BridgeRuntime active = mod.runtime;
        if (active == null || mod.serverId == null || !active.isAuthenticated()) return;
        String message = normalizePrivateText(raw);
        if (message == null) return;
        active.publishEvent(new ProtocolEnvelope(
            1, "player_private_message", mod.serverId, null,
            Map.of("sender_uuid", sender.getStringUUID(),
                "sender_name", sender.getName().getString(),
                "recipient_uuid", recipient.getStringUUID(), "message", message)
        ));
    }

    /** Sample elapsed time over 20 ticks and publish telemetry once per 300 ticks. */
    private void publishMetricsOnTick(MinecraftServer server) {
        if (metricWindowStart == 0L || ++metricWindowTicks == 20) {
            long now = System.nanoTime();
            if (metricWindowStart != 0L && now > metricWindowStart) {
                measuredTps = metricWindowTicks * 1_000_000_000.0 / (now - metricWindowStart);
            }
            metricWindowStart = now;
            metricWindowTicks = 0;
        }
        BridgeRuntime active = runtime;
        if (active == null || serverId == null || ++metricTickCounter < 300) return;
        metricTickCounter = 0L;
        try {
            active.publishEvent(new ProtocolEnvelope(
                1, "server_metrics", serverId, null,
                MetricSnapshot.from(server.getAverageTickTimeNanos() / 1_000_000.0,
                    server.getPlayerCount(), server.getMaxPlayers(), statusTps(server))
            ));
        } catch (IllegalArgumentException invalid) {
            LOGGER.debug("Unable to capture Minecraft server timing: {}", invalid.getMessage());
        }
    }

    private double statusTps(MinecraftServer server) {
        var tickRate = server.tickRateManager();
        if (tickRate.isFrozen() || server.isPaused()) return 0;
        double target = Math.min(20.0, tickRate.tickrate());
        return Double.isNaN(measuredTps) ? target : Math.min(target, measuredTps);
    }

    /** Observe an explicitly public /tellraw command without changing vanilla delivery. */
    public static boolean isPublicTellrawCommand(String command) {
        return PublicTellrawPolicy.isPublicBroadcast(command);
    }

    public static void relayTellrawCommand(String sender, Component content) {
        BridgeMod mod = activeInstance;
        if (mod == null || content == null) return;
        String sanitized = PublicTellrawPolicy.sanitize(mod.translations.translate(content));
        if (!sanitized.isBlank()) mod.relayPublicCommand(sender, sanitized, "tell_raw");
    }

    private void relayPublicCommand(String sender, String content) {
        relayPublicCommand(sender, content, sourceCommands.consume(sender, content));
    }

    private void relayPublicCommand(String sender, String content, String eventSource) {
        BridgeRuntime active = runtime;
        if (active == null || serverId == null || content == null || content.isBlank()) return;
        String safe = PublicTellrawPolicy.sanitize(content);
        if (safe.isBlank()) return;
        String senderName = sender == null || sender.isBlank() ? "Server" : sender;
        if (active.publishEvent(new ProtocolEnvelope(1, "server_broadcast", serverId, null, Map.of(
            "player_name", senderName,
            "message", safe,
            "source_event", eventSource
        )))) {
            commandEchoes.mark(senderName, content);
        }
    }

    private void relayPlayerChat(ServerPlayer player, String content) {
        if (content.isBlank() || runtime == null || serverId == null) return;
        if (commandEchoes.consume(player.getName().getString(), content)) return;
        if (!runtime.publishEvent(new ProtocolEnvelope(1, "player_chat", serverId, null,
                Map.of("minecraft_uuid", player.getStringUUID(), "player_name", player.getName().getString(), "message", content)))) {
            LOGGER.debug("DMCC player chat skipped because the Bridge is offline");
        }
    }

    private void relayPlayerEvent(String type, ServerPlayer player) {
        if (runtime == null || serverId == null) return;
        if (!runtime.publishEvent(new ProtocolEnvelope(1, type, serverId, null,
                Map.of("minecraft_uuid", player.getStringUUID(), "player_name", player.getName().getString(),
                    "fake", isCarpetFakePlayer(player))))) {
            LOGGER.debug("DMCC {} skipped because the Bridge is offline", type);
        }
    }

    private static boolean isCarpetFakePlayer(ServerPlayer player) {
        return player.getClass().getName().equals("carpet.patches.EntityPlayerMPFake");
    }

    /**
     * Immutable snapshots permit asynchronous reloads without exposing partial locale maps
     * to callbacks on the Minecraft tick thread.
     */
    private void refreshTranslations() {
        Path directory = translationDirectory;
        if (directory == null) return;
        try {
            translations = MinecraftTranslations.load(
                directory, translationLocale, translationRoots, translationVersion,
                selectedPackTranslations
            );
        } catch (IOException | IllegalArgumentException invalid) {
            LOGGER.warn("DMCC language catalogs unavailable; preserving previous snapshot: {}",
                invalid.toString());
        }
    }

    private void sendGameModeChange(ServerPlayer player, GameType gameType) {
        BridgeRuntime active = runtime;
        if (active == null || serverId == null) return;
        if (!active.publishEvent(new ProtocolEnvelope(1, "player_gamemode", serverId, null, Map.of(
                "minecraft_uuid", player.getStringUUID(),
                "player_name", player.getName().getString(),
                "game_mode", translations.translate(gameType.getLongDisplayName())
            )))) {
            LOGGER.debug("DMCC game mode event skipped because the Bridge is offline");
        } else if (echoGameMode) {
            player.sendSystemMessage(Component.literal(
                "[DMCC] Your game mode is now " + translations.translate(gameType.getLongDisplayName())
            ));
        }
    }

    private void sendDeath(ServerPlayer player) {
        BridgeRuntime active = runtime;
        if (active == null || serverId == null) return;
        if (!active.publishEvent(new ProtocolEnvelope(1, "player_death", serverId, null, Map.of(
                "minecraft_uuid", player.getStringUUID(),
                "player_name", player.getName().getString(),
                "death_message", translations.translate(player.getCombatTracker().getDeathMessage())
            )))) {
            LOGGER.debug("DMCC death event skipped because the Bridge is offline");
        }
    }

    private void sendAdvancement(
        ServerPlayer player,
        AdvancementHolder advancement,
        AdvancementProgress progress
    ) {
        DisplayInfo display = advancement.value().display().orElse(null);
        if (display == null || !display.shouldAnnounceChat() || !progress.isDone()
            || !player.level().getGameRules().getBoolean(GameRules.RULE_ANNOUNCE_ADVANCEMENTS)) return;
        String type = switch (display.getType()) {
            case TASK -> "task";
            case GOAL -> "goal";
            case CHALLENGE -> "challenge";
        };
        BridgeRuntime active = runtime;
        if (active == null || serverId == null) return;
        if (!active.publishEvent(new ProtocolEnvelope(1, "player_advancement", serverId, null, Map.of(
                "minecraft_uuid", player.getStringUUID(),
                "player_name", player.getName().getString(),
                "title", translations.translate(display.getTitle()),
                "description", translations.translate(display.getDescription()),
                "advancement_type", type
            )))) {
            LOGGER.debug("DMCC advancement event skipped because the Bridge is offline");
        }
    }


    private int requestLink(MinecraftServer server, net.minecraft.world.entity.Entity entity) {
        if (!(entity instanceof ServerPlayer player)) {
            return 0;
        }
        BridgeRuntime active = runtime;
        if (active == null) {
            player.sendSystemMessage(Component.literal("DMCC Bridge is not connected."));
            return 0;
        }
        String requestId = UUID.randomUUID().toString();
        cleanupExpiredPending();
        pendingLinkPlayers.put(requestId, new PendingPlayer(player.getUUID(), pendingDeadline()));
        active.sendRequired(new ProtocolEnvelope(1, "link_request", serverId, requestId,
            Map.of("minecraft_uuid", player.getStringUUID(), "minecraft_name", player.getName().getString())))
            .whenComplete((ignored, failure) -> {
                if (failure != null && pendingLinkPlayers.remove(requestId) != null) {
                    notifyPlayerFailure(server, player.getUUID(), "DMCC link request could not be sent.");
                }
            });
        player.sendSystemMessage(Component.literal("DMCC: requesting a link code..."));
        return 1;
    }

    private void handleLinkResponse(MinecraftServer server, BridgeClient client, ProtocolEnvelope envelope) {
        if (envelope.requestId() == null) return;
        PendingPlayer pending = pendingLinkPlayers.remove(envelope.requestId());
        Object rawCode = envelope.data().get("code");
        if (pending == null || pending.expired() || !(rawCode instanceof String code) || code.isBlank()) return;
        server.execute(() -> {
            BridgeRuntime live = runtime;
            if (live == null || !live.isCurrentConnection(client)) return;
            ServerPlayer player = server.getPlayerList().getPlayer(pending.playerId());
            if (player != null) {
                player.sendSystemMessage(LinkPromptComponents.linkCode(code));
            }
        });
    }

    private int requestUnlink(MinecraftServer server, net.minecraft.world.entity.Entity entity) {
        if (!(entity instanceof ServerPlayer player)) return 0;
        BridgeRuntime active = runtime;
        if (active == null) {
            player.sendSystemMessage(Component.literal("DMCC Bridge is not connected."));
            return 0;
        }
        String requestId = UUID.randomUUID().toString();
        cleanupExpiredPending();
        pendingUnlinkPlayers.put(requestId, new PendingPlayer(player.getUUID(), pendingDeadline()));
        active.sendRequired(new ProtocolEnvelope(1, "unlink_request", serverId, requestId,
            Map.of("minecraft_uuid", player.getStringUUID())))
            .whenComplete((ignored, failure) -> {
                if (failure != null && pendingUnlinkPlayers.remove(requestId) != null) {
                    notifyPlayerFailure(server, player.getUUID(), "DMCC unlink request could not be sent.");
                }
            });
        return 1;
    }

    private void handleUnlinkResponse(MinecraftServer server, BridgeClient client, ProtocolEnvelope envelope) {
        if (envelope.requestId() == null) return;
        PendingPlayer pending = pendingUnlinkPlayers.remove(envelope.requestId());
        Object rawRemoved = envelope.data().get("removed");
        if (pending == null || pending.expired() || !(rawRemoved instanceof Boolean removed)) return;
        server.execute(() -> {
            BridgeRuntime live = runtime;
            if (live == null || !live.isCurrentConnection(client)) return;
            ServerPlayer player = server.getPlayerList().getPlayer(pending.playerId());
            if (player != null) {
                player.sendSystemMessage(Component.literal(removed ? "DMCC account unlinked." : "No DMCC account link found."));
            }
        });
    }

    private void handleCommandRequest(MinecraftServer server, BridgeClient client, ProtocolEnvelope envelope) {
        Object rawCommand = envelope.data().get("command");
        if (!(rawCommand instanceof String command) || command.isBlank() || envelope.requestId() == null) return;
        int opLevel = boundedOpLevel(envelope.data().get("op_level"));
        server.execute(() -> {
            BridgeRuntime live = runtime;
            if (live == null || !live.isCurrentConnection(client)) return;
            DmccRconConsoleSource source = new DmccRconConsoleSource(server);
            int result;
            boolean ok = true;
            try {
                String normalized = command.startsWith("/") ? command.substring(1) : command;
                result = server.getCommands().getDispatcher().execute(
                    normalized,
                    buildCommandSource(server, source, opLevel)
                );
            } catch (CommandSyntaxException exception) {
                ok = false;
                result = 0;
                source.sendSystemMessage(Component.literal(exception.getMessage()));
            }
            sendRequired(client, new ProtocolEnvelope(1, "command_response", envelope.serverId(), envelope.requestId(),
                Map.of("output", source.getCommandResponse(), "result", result, "ok", ok)), "command response");
        });
    }

    private static int boundedOpLevel(Object rawLevel) {
        if (!(rawLevel instanceof Number number)) return 0;
        return Math.max(0, Math.min(4, number.intValue()));
    }

    private long pendingDeadline() {
        return System.currentTimeMillis() + pendingRequestTtlMillis;
    }

    private void cleanupExpiredPending() {
        pendingLinkPlayers.values().removeIf(PendingPlayer::expired);
        pendingUnlinkPlayers.values().removeIf(PendingPlayer::expired);
    }

    private record PendingPlayer(UUID playerId, long expiresAtMillis) {
        boolean expired() {
            return expiresAtMillis <= System.currentTimeMillis();
        }
    }

    private static CommandSourceStack buildCommandSource(
        MinecraftServer server,
        DmccRconConsoleSource source,
        int opLevel
    ) {
        return server.createCommandSourceStack()
            .withSource(source)
            .withPermission(opLevel)
            .withSuppressedOutput();
    }

    private void handleServerInfoRequest(MinecraftServer server, BridgeClient client, ProtocolEnvelope envelope) {
        if (envelope.requestId() == null) return;
        server.execute(() -> {
            BridgeRuntime active = runtime;
            if (active == null || !active.isCurrentConnection(client)) return;
            Map<String, Object> response = new LinkedHashMap<>();
            response.put("online_players", server.getPlayerCount());
            response.put("max_players", server.getMaxPlayers());
            var players = server.getPlayerList().getPlayers();
            response.put("player_names", players.stream()
                .map(player -> player.getName().getString()).toList());
            response.put("players", players.stream().limit(100).map(player -> {
                boolean fake = isCarpetFakePlayer(player);
                return Map.of(
                    "name", player.getName().getString(),
                    "latency_ms", fake ? 0 : Math.max(0, player.connection.latency()),
                    "fake", fake
                );
            }).toList());
            double mspt = server.getAverageTickTimeNanos() / 1_000_000.0;
            response.put("mspt", mspt);
            response.put("tps", statusTps(server));
            Runtime jvm = Runtime.getRuntime();
            response.put("memory_used_bytes", jvm.totalMemory() - jvm.freeMemory());
            response.put("memory_max_bytes", jvm.maxMemory());
            response.put("minecraft_version", server.getServerVersion());
            response.put("motd", server.getMotd());
            response.putAll(ServerInfoDiagnostics.from(active));
            sendRequired(client, new ProtocolEnvelope(
                1, "server_info_response", envelope.serverId(), envelope.requestId(), Map.copyOf(response)
            ), "server info response");
        });
    }

    private void handleAutocompleteRequest(MinecraftServer server, BridgeClient client, ProtocolEnvelope envelope) {
        Object rawInput = envelope.data().get("input");
        if (!(rawInput instanceof String input) || envelope.requestId() == null) return;
        int opLevel = boundedOpLevel(envelope.data().get("op_level"));
        server.execute(() -> {
            var commandSource = buildCommandSource(server, new DmccRconConsoleSource(server), opLevel);
            var parsed = server.getCommands().getDispatcher().parse(input, commandSource);
            server.getCommands().getDispatcher().getCompletionSuggestions(parsed).thenAccept(suggestions -> {
                sendRequired(client, new ProtocolEnvelope(1, "autocomplete_response", envelope.serverId(), envelope.requestId(),
                    Map.of("suggestions", suggestions.getList().stream().map(suggestion -> suggestion.getText()).toList())),
                    "autocomplete response");
            });
        });
    }

    private void handleLogRequest(MinecraftServer server, BridgeClient client, ProtocolEnvelope envelope) {
        if (envelope.requestId() == null || !"latest.log".equals(envelope.data().get("name"))) return;
        Path logPath = server.getServerDirectory().resolve("logs").resolve("latest.log").normalize();
        try {
            logWorker.execute(() -> readAndSendLog(client, envelope, logPath));
        } catch (RejectedExecutionException exception) {
            sendRequired(client, new ProtocolEnvelope(1, "log_response", envelope.serverId(), envelope.requestId(),
                Map.of("error", "console log worker is busy")), "log busy response");
        }
    }

    private void readAndSendLog(BridgeClient client, ProtocolEnvelope envelope, Path logPath) {
        BridgeRuntime active = runtime;
        if (active == null || !active.isCurrentConnection(client)) return;
        try {
            if (envelope.data().containsKey("offset")) {
                Object rawOffset = envelope.data().get("offset");
                Object rawFileId = envelope.data().get("file_id");
                if (!(rawOffset instanceof Number number) || !(rawFileId instanceof String fileId)
                    || fileId.length() > 64) return;
                long offset = number.longValue();
                if (offset < -1L || number.doubleValue() != (double) offset) return;
                var chunk = LogTailReader.readChunk(logPath, offset, fileId, 1024);
                Object rawFinalBytes = envelope.data().get("final_max_bytes");
                int finalBytes = rawFinalBytes instanceof Number limit
                    ? Math.clamp(limit.longValue(), 0, 16_384) : 0;
                lastLogCursor = new LogCursor(client, chunk.fileId(), chunk.startOffset(), finalBytes);
                sendRequired(client, new ProtocolEnvelope(1, "log_response", envelope.serverId(), envelope.requestId(),
                    Map.of("content", chunk.content(), "file_id", chunk.fileId(),
                        "next_offset", chunk.nextOffset())), "log cursor response");
            } else {
                String content = LogTailReader.read(logPath, 131_072);
                if (content.length() > 32_768) content = content.substring(content.length() - 32_768);
                sendRequired(client, new ProtocolEnvelope(1, "log_response", envelope.serverId(), envelope.requestId(),
                    Map.of("content", content)), "log response");
            }
        } catch (IOException exception) {
            sendRequired(client, new ProtocolEnvelope(1, "log_response", envelope.serverId(), envelope.requestId(),
                Map.of("error", "latest.log is unavailable")), "log error response");
        }
    }

    /**
     * Implements the upstream stats command at the Minecraft boundary.  Python receives
     * only a compact leaderboard and never receives a path or reads a world file itself.
     */
    private void handleStatsRequest(MinecraftServer server, BridgeClient client, ProtocolEnvelope envelope) {
        if (envelope.requestId() == null) return;
        Object rawType = envelope.data().get("stat_type");
        Object rawStat = envelope.data().get("stat");
        if (!(rawType instanceof String requestedType) || !(rawStat instanceof String requestedStat)
            || requestedType.isBlank() || requestedStat.isBlank()) return;
        String statType = normalizeMinecraftIdentifier(requestedType);
        String stat = normalizeMinecraftIdentifier(requestedStat);
        server.execute(() -> {
            Path statsDirectory = server.getWorldPath(LevelResource.PLAYER_STATS_DIR);
            Map<UUID, String> onlineNames = server.getPlayerList().getPlayers().stream().collect(
                java.util.stream.Collectors.toUnmodifiableMap(ServerPlayer::getUUID, player -> player.getName().getString())
            );
            statsWorker.execute(() -> readAndSendStats(
                client, envelope, statType, stat, statsDirectory, onlineNames
            ));
        });
    }

    private void readAndSendStats(
        BridgeClient client,
        ProtocolEnvelope envelope,
        String statType,
        String stat,
        Path statsDirectory,
        Map<UUID, String> onlineNames
    ) {
        List<Map<String, Object>> entries = new ArrayList<>();
        try {
                if (Files.isDirectory(statsDirectory)) {
                    try (Stream<Path> stream = Files.list(statsDirectory)) {
                        for (Path path : stream.filter(Files::isRegularFile)
                            .filter(item -> item.getFileName().toString().endsWith(".json")).toList()) {
                            String fileName = path.getFileName().toString();
                            String uuidText = fileName.substring(0, fileName.length() - ".json".length());
                            try {
                                UUID uuid = UUID.fromString(uuidText);
                                int value = readStatValue(path, statType, stat);
                                if (value > 0) {
                                    String name = onlineNames.getOrDefault(uuid, uuidText);
                                    entries.add(Map.of("player_name", name, "value", value));
                                }
                            } catch (IOException | JsonParseException | IllegalStateException
                                     | IllegalArgumentException exception) {
                                LOGGER.warn("Skipping malformed Minecraft statistics file {}: {}",
                                    path.getFileName(), exception.getClass().getSimpleName());
                            }
                        }
                    }
                }
                sendRequired(client, new ProtocolEnvelope(1, "stats_response", envelope.serverId(), envelope.requestId(), Map.of(
                    "stat_type", statType,
                    "stat", stat,
                    "entries", entries
                )), "stats response");
        } catch (IOException exception) {
                sendRequired(client, new ProtocolEnvelope(1, "stats_response", envelope.serverId(), envelope.requestId(), Map.of(
                        "stat_type", statType,
                        "stat", stat,
                        "entries", List.of(),
                        "error", "minecraft statistics are unavailable"
                    )), "stats error response");
        }
    }

    private static String normalizeMinecraftIdentifier(String value) {
        return value.contains(":") ? value : "minecraft:" + value;
    }

    private static int readStatValue(Path statsPath, String statType, String stat) throws IOException {
        JsonElement root = JsonParser.parseString(Files.readString(statsPath));
        if (!root.isJsonObject()) return 0;
        JsonObject statistics = root.getAsJsonObject().getAsJsonObject("stats");
        if (statistics == null) return 0;
        JsonObject typeEntries = statistics.getAsJsonObject(statType);
        if (typeEntries == null) return 0;
        JsonElement value = typeEntries.get(stat);
        return value != null && value.isJsonPrimitive() && value.getAsJsonPrimitive().isNumber()
            ? value.getAsInt() : 0;
    }

    private Map<String, Object> finalLog(MinecraftServer server, LogCursor cursor) {
        try {
            Path logPath = server.getServerDirectory().resolve("logs").resolve("latest.log");
            var chunk = LogTailReader.readFinalChunk(logPath, cursor.offset(), cursor.fileId(), cursor.finalBytes());
            if (!chunk.content().isEmpty()) {
                return Map.of("console_tail", Map.of(
                    "content", chunk.content(), "file_id", chunk.fileId(),
                    "start_offset", chunk.startOffset(), "next_offset", chunk.nextOffset()
                ));
            }
        } catch (IOException exception) {
            LOGGER.warn("DMCC could not read the final console log", exception);
        }
        return Map.of();
    }

    private void stopRuntime(MinecraftServer server) {
        if (runtime != null) {
            LogCursor cursor = lastLogCursor;
            lastLogCursor = null;
            boolean includeTail = cursor != null && cursor.finalBytes() != 0
                && runtime.isCurrentConnection(cursor.peer());
            ProtocolEnvelope stopping = new ProtocolEnvelope(
                1, "server_stopping", serverId, null, includeTail ? finalLog(server, cursor) : Map.of()
            );
            if (!runtime.closeGracefully(stopping, Duration.ofMillis(gracefulShutdownTimeoutMillis),
                includeTail ? cursor.peer() : null)) {
                LOGGER.warn("DMCC server_stopping was not delivered before shutdown");
            }
            runtime = null;
        }
        metricTickCounter = 0L;
        metricWindowStart = 0L;
        metricWindowTicks = 0;
        measuredTps = Double.NaN;
        startupAnnouncementQueued.set(false);
        appliedSettings = null;
        requireLinking = false;
        opSyncEnabled = false;
        relayPlayerCommands = false;
        overwriteNativeMessages = false;
        echoPlayerCommands = false;
        echoGameMode = false;
        NativeMessageFormatter.configure(NativeFormatPolicy.defaults());
        opSyncApplier.clear();
        translations = MinecraftTranslations.empty();
        translationDirectory = null;
        translationVersion = null;
        translationRoots = List.of();
        selectedPackTranslations = MinecraftPackTranslations.Snapshot.empty();
        loginGate.clearAll();
        freezeChecks.clearAll();
        frozenPlayers.clearAll();
        freezeSessions.clear();
        freezeCorrectedAt.clear();
        pendingLinkPlayers.clear();
        pendingUnlinkPlayers.clear();
        sourceCommands.clear();
        if (officialLanguageTask != null) officialLanguageTask.cancel(true);
        officialLanguageTask = null;
        statsWorker.shutdownNow();
        logWorker.shutdownNow();
    }

    private List<Map<String, String>> fabricModInventory() {
        return FabricLoader.getInstance().getAllMods().stream().limit(512).map(container -> Map.of(
            "mod_id", container.getMetadata().getId(),
            "version", container.getMetadata().getVersion().getFriendlyString()
        )).toList();
    }

    private void sendServerStarted(MinecraftServer server) {
        BridgeRuntime active = runtime;
        if (active == null || serverId == null || !startupAnnouncementQueued.compareAndSet(false, true)) return;
        active.sendRequired(new ProtocolEnvelope(1, "server_started", serverId, null, Map.of(
                "motd", server.getMotd(),
                "minecraft_version", server.getServerVersion(),
                "mods", fabricModInventory()
            ))).whenComplete((ignored, failure) -> {
                if (failure != null) {
                    startupAnnouncementQueued.set(false);
                    LOGGER.debug("DMCC server_started skipped because the Bridge is offline", failure);
                }
            });
    }

    private void sendRequired(BridgeClient client, ProtocolEnvelope envelope, String description) {
        BridgeRuntime active = runtime;
        if (active == null || !active.isCurrentConnection(client)) return;
        active.sendRequired(envelope, client).whenComplete((ignored, failure) -> {
            if (failure != null) LOGGER.warn("Unable to return DMCC {}", description, failure);
        });
    }

    /** Called after Minecraft removes a real or simulated player from its player list. */
    public static void onPlayerRemoved(ServerPlayer player) {
        BridgeMod active = activeInstance;
        if (active != null) active.handlePlayerDisconnect(player);
    }

    private void handlePlayerDisconnect(ServerPlayer player) {
        UUID playerId = player.getUUID();
        releaseFreeze(playerId);
        pendingLinkPlayers.values().removeIf(item -> item.playerId().equals(playerId));
        pendingUnlinkPlayers.values().removeIf(item -> item.playerId().equals(playerId));
        relayPlayerEvent("player_quit", player);
    }

    private static void notifyPlayerFailure(MinecraftServer server, UUID playerId, String message) {
        server.execute(() -> {
            ServerPlayer player = server.getPlayerList().getPlayer(playerId);
            if (player != null) player.sendSystemMessage(Component.literal(message));
        });
    }
}
