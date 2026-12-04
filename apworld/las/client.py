"""PC client: bridges the Archipelago server and the game's exlaunch module (TCP line protocol, see DESIGN.md)."""
import asyncio
import socket
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import Utils
from CommonClient import CommonContext, get_base_parser, gui_enabled, logger, server_loop
from MultiServer import mark_raw
from NetUtils import ClientStatus, HintStatus

from . import LASWorld, checklist, emulators, ghost_relay
from .container import LASContainer
from .ids import LOCATION_BASE, LOCATION_OFFSETS
from .ghosts import DEFAULT_RELAY, GhostLink, clean
from .host_settings import PLAYER_SETTINGS, player_value
from .install import InstallError, builtin_patcher_build, patch_and_install
from .items import GAME, ITEM_GAME_INFO
from .options import ShuffledDungeons
from .tracker import (DOORS_KEY, ENTRANCES_KEY, LEVEL_KEY, SIGN_KEY, LogicTracker, door_pool, found_entrance,
                      tracked_instruments, tracked_seashells)
from .ut_context import (TRACKER_LOADED, TRACKER_MIN_VERSION, UT_VERSION, ClientCommands, ClientContext,
                         TrackerMixin, tracker_version)

GAME_PORT = checklist.GAME_PORT
UNANSWERED_TRIES = 3  # connection attempts to another device without an answer before the status says to check it
PROTOCOL_VERSION = 2
PING_INTERVAL = 2.0
RESEND_INTERVAL = 3.0
HELLO_TIMEOUT = 5.0
# /deathlink: DeathLink on or off for this slot, set during play; absent, the slot's death_link option holds
DEATHLINK_KEY = "las_deathlink_{team}_{player}"
# The release world (scripts/build_release.py): the client leaves out the commands for tests (LASCommandProcessor)
RELEASE = builtin_patcher_build() is not None
# The game takes one client at a time; another client's connection waits without an answer (also for the 10 s the
# game takes to drop a client that went away).
BUSY_STATUS = ("Another client is connected to the game. If another Links Awakening Switch Client window is open, "
               "close it.")
# DUNGEON's level numbers (Lv<nn>)
DUNGEON_NUMBERS = {"1": "tail-cave", "2": "bottle-grotto", "3": "key-cavern", "4": "angler-tunnel", "5": "catfish-maw",
                   "6": "face-shrine", "7": "eagle-tower", "8": "turtle-rock", "10": "color-dungeon"}
OPTION_KEYS = ("platform", "emulator", "game_file", "romfs_folder", "sd_card_folder", "mod_folder", "patcher_command",
               "game_host")


def read_container(path: Optional[str]) -> Optional[LASContainer]:
    if not path:
        return None
    container = LASContainer(path)
    try:
        container.read()
    except Exception:
        return None
    return container


class LASCommandProcessor(ClientCommands):
    ctx: "LASContext"

    if TRACKER_LOADED:
        @mark_raw
        def _cmd_get_logical_path(self, dest_name: str = "") -> None:
            """Finds a logical expected path to a particular location or region by name"""
            self.ctx.start_route(dest_name)
            if not self.ctx.route_from_exit():
                super()._cmd_get_logical_path(dest_name)
            self.ctx.draw_route()

    def _cmd_las(self) -> None:
        """Show the connection state to the game."""
        ctx = self.ctx
        if ctx.game_writer is None:
            logger.info(f"Not connected to the game ({ctx.game_host}:{ctx.game_port}).")
        else:
            logger.info(f"Connected to the game. Seed hash {ctx.game_seed_hash}, "
                        f"{ctx.game_recv} of {len(ctx.items_received)} items applied.")

    def _cmd_ghosts(self, value: str = "") -> None:
        """Show the ghosts' state, or turn them on or off: /ghosts on|off."""
        ctx = self.ctx
        if value:
            if value.lower() not in ("on", "off"):
                logger.error("Usage: /ghosts [on|off]")
                return
            ctx.set_ghosts(value.lower() == "on")
        link = ctx.ghosts
        logger.info(f"{link.status.text or link.waiting_for()} Relay {link.address or '(none)'}, "
                    f"{link.sent_frames} frames sent, {link.received_frames} received, ghost slots {link.ghosts}.")

    def _cmd_ghostnames(self, value: str = "") -> None:
        """Show whether name tags show over the ghosts, or turn them on or off: /ghostnames on|off."""
        ctx = self.ctx
        if value:
            if value.lower() not in ("on", "off"):
                logger.error("Usage: /ghostnames [on|off]")
                return
            ctx.set_ghost_names(value.lower() == "on")
        logger.info(f"Ghost name tags are {'on' if ctx.ghost_names_on() else 'off'}.")

    def _cmd_ghostrelay(self, address: str = "") -> None:
        """Show the ghost relay in use, or set the Ghost relay setting: /ghostrelay <address> (host:port,
        password@host:port or wss://host), /ghostrelay default for the default relay."""
        ctx = self.ctx
        if address:
            if address.lower() == "default":
                address = DEFAULT_RELAY
            else:
                try:
                    ghost_relay.parse_address(address)
                except ValueError:
                    logger.error("Usage: /ghostrelay [host:port | password@host:port | wss://host | default]")
                    return
            ctx.set_option("ghost_relay", address)
        link = ctx.ghosts
        if not link.address:
            logger.info("Ghost relay: none.")
            return
        source = (" (the default relay)" if link.default_relay else
                  " (from the patch file)" if not ctx.option("ghost_relay") and ctx.ghost_relay_arg is None else "")
        logger.info(f"Ghost relay: {ghost_relay.shown_address(link.address)}{source}.")

    def _cmd_deathlink(self, value: str = "") -> None:
        """Show whether DeathLink is on, or turn it on or off for this slot: /deathlink on|off."""
        ctx = self.ctx
        if not ctx.slot:
            logger.error("DeathLink: connect to the slot first.")
            return
        if value:
            if value.lower() not in ("on", "off"):
                logger.error("Usage: /deathlink [on|off]")
                return
            ctx.set_death_link(value.lower() == "on")
        logger.info(f"DeathLink is {'on' if ctx.death_link_on() else 'off'}.")

    def _cmd_resync(self) -> None:
        """Ask the game to resend its received-item count and collected locations."""
        self.ctx.send_game("SYNC")

    if not RELEASE:  # commands for tests (TESTING.md)
        def _cmd_dbg(self, *args: str) -> None:
            """Send a debug command to the game module (testing only), e.g. /dbg state."""
            self.ctx.send_game("DBG " + " ".join(args))

        def _cmd_game(self, *args: str) -> None:
            """Send a raw protocol line to the game module (testing only)."""
            self.ctx.send_game(" ".join(args))


class LASContext(TrackerMixin, ClientContext):
    game = GAME
    # Remote items: the server sends this world's own items too. Starting inventory is granted by the patch.
    items_handling = 0b011
    command_processor = LASCommandProcessor
    tags = CommonContext.tags  # the game's client, not a tracker-only connection (Universal Tracker's "Tracker" tag)

    def __init__(self, server_address: Optional[str], password: Optional[str], game_host: str, game_port: int,
                 patch_file: Optional[str] = None):
        super().__init__(server_address, password)
        self.items_handling = LASContext.items_handling  # Universal Tracker's context sets its own
        self.patch_file = patch_file
        container = self.read_patch_file()
        self.patch_slot = container.player_name if container else ""  # slot name from the patch file
        self.default_game_port = game_port  # the port of a game address without one
        self.game_host, self.game_port, self.game_address_problem = "", game_port, ""
        self.use_game_address(game_host)
        self.game_status = self.waiting_status()
        self.patching = False  # an install runs; the Patch tab's buttons are off
        self.install_steps: List[str] = []  # what Play or an install does, and the one it is at
        self.install_step = 0
        self.last_report: Optional[checklist.Check] = None  # the last line report() wrote, for the Patch tab
        self.notice_sent = False  # the game was told the server connection state
        self.game_writer: Optional[asyncio.StreamWriter] = None
        # The game's port took the connection but the game did not answer: it serves another client
        self.game_busy = False
        self.game_probed = asyncio.Event()  # the game loop tried to connect once
        self.emulator_process: Optional["subprocess.Popen[bytes]"] = None  # the emulator this client started
        self.game_seed_hash: Optional[str] = None
        self.game_recv: Optional[int] = None
        self.slot_seed_hash: Optional[str] = None
        self.death_link_stored: Optional[bool] = None  # DEATHLINK_KEY in data storage, None while it holds none
        self.game_checked: Set[int] = set()
        # In-game hints the game reports as read, (slot, location id), and those sent to the server since connecting
        self.game_hints: Set[Tuple[int, int]] = set()
        self.hints_sent: Set[Tuple[int, int]] = set()
        self.goal_reached = False
        self.game_level: Optional[str] = None  # the level the game shows, from its LOG level lines
        self.game_dungeons: Set[str] = set()  # the dungeons the game reports entered (DUNGEON), LASR names
        self.doors_sent: Set[str] = set()  # the dungeons whose door was put in data storage since connecting
        self.doors_stored: Set[str] = set()  # the doors data storage has as found (DOORS_KEY), from an earlier session
        # overworld doors gone through (DOOR), {door: inside door}; then sent and stored ones, as for dungeon doors
        self.game_entrances: Dict[str, str] = {}
        self.entrances_sent: Set[str] = set()
        self.entrances_stored: Set[str] = set()
        self.last_item_sent = 0.0
        # Local location id -> "<item name>|<owner name, empty for our own items>", from LocationScouts.
        self.scouted_names: Dict[int, str] = {}
        self.logic_tracker: Optional[LogicTracker] = None  # the slot's rules, for the map tracker
        self.in_logic: Optional[Set[int]] = None  # local ids last sent to the game as in logic
        self.doors_open: Optional[Set[int]] = None  # local ids last sent to the game as behind a reachable door
        self.hinted: Optional[Set[int]] = None  # local ids last sent to the game as holding a hint not yet found
        self.slot_data: Dict[str, Any] = {}
        # the instruments and the seashells (None for no hunt) the map tracker's rules take for the egg
        self.logic_tracker_goal: Tuple[int, Optional[int]] = (8, None)
        self.sign_seed: Optional[str] = None  # the seed whose game reported the sign at the egg's stairs read (SIGN)
        self.ghosts = GhostLink(self.send_game, self.refresh_patch_tab)
        self.ghost_relay_arg: Optional[str] = None  # --ghost-relay replaces las_options.ghost_relay
        self.ghost_secret_arg: Optional[str] = None  # --ghost-secret replaces the patch file's (tests)
        self.ghost_offline_arg = False  # --ghost-offline: ghosts without the AP server (tests)

    async def get_username(self) -> None:
        # the slot comes from the patch file, as the server would otherwise ask for it
        if not self.auth and self.patch_slot:
            self.auth = self.patch_slot
        await super().get_username()

    def set_patch_file(self, path: Optional[str]) -> None:
        """Takes the slot, and the server when the patch names one, from the patch file."""
        self.patch_file = path or None
        container = self.read_patch_file()
        self.patch_slot = container.player_name if container else ""
        if container is None or not self.patch_slot:
            return
        if self.input_requests > 0 and not self.slot:  # the server asked for the slot name
            self.input_requests -= 1
            self.input_queue.put_nowait(self.patch_slot)
        elif self.slot and self.auth != self.patch_slot:
            logger.warning(f"Connected as {self.auth}, but the patch file is for {self.patch_slot}.")
        if container.server and not self.server:
            asyncio.create_task(self.connect(container.server))
        self.update_ghosts()

    def read_patch_file(self) -> Optional[LASContainer]:
        return read_container(self.patch_file)

    async def server_auth(self, password_requested: bool = False) -> None:
        if password_requested and not self.password:
            await CommonContext.server_auth(self, password_requested)  # Universal Tracker's would connect itself
        await self.get_username()
        await self.send_connect()

    def on_package(self, cmd: str, args: dict) -> None:
        if cmd == "Connected":  # before Universal Tracker's sweep, which takes its starting items (logic_starting)
            self.slot_data = args["slot_data"]
        if TRACKER_LOADED:
            self.tracker_package(cmd, args)
        if cmd in ("Retrieved", "SetReply"):
            self.send_hints()  # CommonContext keeps the slot's hints in stored_data
        if cmd == "Connected":
            self.hinted = None
            self.slot_seed_hash = args["slot_data"].get("seed_hash")
            self.notice_sent = False
            self.report_seed()
            self.send_notice()
            self.send_server_state()
            self.refresh_patch_tab()
            asyncio.create_task(self.flush_checks())
            self.hints_sent.clear()
            asyncio.create_task(self.flush_hints())
            asyncio.create_task(self.send_msgs([{"cmd": "LocationScouts", "locations": sorted(self.server_locations),
                                                 "create_as_hint": 0}]))
            self.death_link_stored = None  # until Retrieved: the option
            asyncio.create_task(self.update_death_link(self.death_link_on()))
            asyncio.create_task(self.send_level())
            self.send_checked(self.checked_locations)
            self.doors_sent.clear()
            self.doors_stored.clear()
            self.entrances_sent.clear()
            self.entrances_stored.clear()
            asyncio.create_task(self.send_doors())
            asyncio.create_task(self.send_entrances())
            self.make_logic_tracker()
            asyncio.create_task(self.send_sign_read())
            # read or found in an earlier session: the game's save may have lost it (quit without saving)
            asyncio.create_task(self.send_msgs([{"cmd": "Get",
                                                 "keys": [self.sign_key, self.doors_key, self.entrances_key,
                                                          self.deathlink_key]}]))
            self.send_logic()
            self.update_ghosts()
        elif cmd == "RoomUpdate":
            self.send_checked(args.get("checked_locations", []))
            self.send_logic()
        elif cmd == "ReceivedItems":
            self.send_next_item()
            self.send_logic()
        elif cmd == "Retrieved":
            keys = args.get("keys", {})
            if keys.get(self.sign_key) is True:
                self.on_sign_read(self.slot_seed_hash)
            if isinstance(keys.get(self.doors_key), dict):
                self.doors_stored.update(keys[self.doors_key])
                self.send_logic()
                self.refresh_door_pins()
            if isinstance(keys.get(self.entrances_key), dict):
                self.entrances_stored.update(keys[self.entrances_key])
                self.send_logic()
            if isinstance(keys.get(self.deathlink_key), bool):
                self.death_link_stored = keys[self.deathlink_key]
                asyncio.create_task(self.update_death_link(self.death_link_stored))
        elif cmd == "LocationInfo":
            for item in args["locations"]:
                if item.location < LOCATION_BASE:
                    continue
                owner = "" if item.player == self.slot else self.player_names.get(item.player, "")
                name = self.item_names.lookup_in_slot(item.item, item.player)
                self.scouted_names[item.location - LOCATION_BASE] = f"{clean(name)}|{clean(owner)}"
            self.send_location_names()

    @property
    def logic_starting(self) -> List[str]:
        """The slot's starting items (its slot data's logic), which the server does not send."""
        return (self.slot_data.get("logic") or {}).get("starting", [])

    def make_logic_tracker(self) -> None:
        """The slot's rules for the map tracker. A count of instruments or seashells left to chance stays hidden until
        the player has read the sign (tracked_instruments, tracked_seashells)."""
        logic = self.slot_data.get("logic")
        names = {offset: loc for loc, offset in LOCATION_OFFSETS.items()}
        goal = self.tracked_goal(self.sign_read)
        self.logic_tracker = LogicTracker(
            logic["preset"], logic["tokens"], logic["vanilla"],
            [names[loc - LOCATION_BASE] for loc in sorted(self.server_locations)],
            self.slot_data.get("dungeon_entrances"), logic.get("optional", ()), *goal,
            self.slot_data.get("entrances"), self.slot_data.get("start")) if logic else None
        self.logic_tracker_goal = goal
        self.in_logic = self.doors_open = None

    def tracked_goal(self, sign_read: bool) -> Tuple[int, Optional[int]]:
        """The instruments and the seashells (None for no hunt) the map tracker's rules take for the egg."""
        return (tracked_instruments(self.slot_data.get("instruments_required", 8),
                                    self.slot_data.get("instruments_known", True), sign_read),
                tracked_seashells(self.slot_data, sign_read))

    @property
    def sign_read(self) -> bool:
        """Whether the player has read the sign at the egg's stairs in the slot's seed."""
        return self.sign_seed is not None and self.sign_seed == self.slot_seed_hash

    @property
    def sign_key(self) -> str:
        return SIGN_KEY.format(team=self.team, player=self.slot)

    @property
    def doors_key(self) -> str:
        return DOORS_KEY.format(team=self.team, player=self.slot)

    @property
    def entrances_key(self) -> str:
        return ENTRANCES_KEY.format(team=self.team, player=self.slot)

    @property
    def deathlink_key(self) -> str:
        return DEATHLINK_KEY.format(team=self.team, player=self.slot)

    @property
    def found_entrances(self) -> Set[str]:
        """The shuffled overworld doors the player has gone through in the slot's seed: those the game reports, and
        those data storage has."""
        return self.entrances_stored | set(self.game_entrances)

    @property
    def found_doors(self) -> Optional[Set[str]]:
        """The dungeon doors the player has found in the slot's seed, by dungeon_entrances names: those leading into
        the dungeons the game reports entered, and those data storage has; None with dungeons not shuffled among
        themselves (with Shuffled dungeons everything the dungeon doors are doors of the door pool)."""
        entrances = self.slot_data.get("dungeon_entrances") or {}
        shuffled = self.slot_data.get("options", {}).get("shuffled_dungeons",
                                                         any(door != inside for door, inside in entrances.items()))
        if shuffled != ShuffledDungeons.option_dungeons:
            return None
        return self.doors_stored | {door for door, inside in entrances.items() if inside in self.game_dungeons}

    def on_sign_read(self, seed_hash: Optional[str]) -> None:
        """The player has read the sign at the egg's stairs in this seed: the game says so, or data storage does."""
        if seed_hash is None:
            return
        if self.sign_seed != seed_hash:
            logger.info("The sign at the foot of the egg's stairs has been read: trackers show what the egg needs.")
        self.sign_seed = seed_hash
        if self.slot_data and self.sign_read and self.logic_tracker_goal != self.tracked_goal(True):
            self.make_logic_tracker()
            self.send_logic()

    async def send_sign_read(self) -> None:
        if not self.sign_read or self.slot is None:
            return
        await self.set_storage(self.sign_key, False, "replace", True)

    async def set_storage(self, key: str, default: Any, operation: str, value: Any) -> None:
        await self.send_msgs([{"cmd": "Set", "key": key, "default": default, "want_reply": False,
                               "operations": [{"operation": operation, "value": value}]}])

    def on_deathlink(self, data: Dict) -> None:
        super().on_deathlink(data)
        self.send_game(f"DEATH {clean(str(data.get('source', '')))}".rstrip())

    def send_notice(self) -> None:
        """Tells the player in the game, once per connection, whether the client is connected to their slot."""
        if self.game_writer is None or self.game_seed_hash is None or not self.slot or self.notice_sent:
            return
        self.notice_sent = True
        # the popup holds two lines of about 22 characters
        slot = clean(self.player_names.get(self.slot, self.auth or ""))[:16]
        if self.seed_mismatch:
            self.send_game(f"NOTICE Wrong seed for {slot}|Reinstall the patch")
        else:
            self.send_game(f"NOTICE Archipelago connected|as {slot}")

    async def connection_closed(self) -> None:
        if self.slot and self.game_writer is not None:
            self.send_game("NOTICE Archipelago server|disconnected")
        self.notice_sent = False
        await super().connection_closed()
        self.send_server_state()
        self.update_ghosts()
        self.refresh_patch_tab()

    def send_server_state(self) -> None:
        """Tells the game whether the client is logged into the slot of the game's seed; the game reminds the player
        while it is not."""
        online = bool(self.server and self.slot) and not self.seed_mismatch
        self.send_game(f"SERVER {int(online)}")

    @property
    def server_status(self) -> checklist.Check:
        if self.server and self.slot:
            name = self.player_names.get(self.slot, self.auth or "")
            return checklist.Check(checklist.OK, f"Connected to the Archipelago server as {name}.")
        if self.server:
            return checklist.Check(checklist.INFO, "Connecting to the Archipelago server...")
        return checklist.Check(checklist.TODO, "Not connected to the server: enter the room's address at the top and "
                                               "press Connect.")

    @property
    def seed_mismatch(self) -> bool:
        return bool(self.slot_seed_hash and self.game_seed_hash and self.slot_seed_hash != self.game_seed_hash)

    @property
    def seed_matches(self) -> bool:
        return bool(self.slot_seed_hash) and self.slot_seed_hash == self.game_seed_hash

    def report_seed(self) -> None:
        if self.seed_mismatch:
            self.set_game_status(checklist.ERROR, f"The game runs another seed ({self.game_seed_hash}) than slot "
                                 f"{self.auth} ({self.slot_seed_hash}). Press Play, then restart the game.")
            logger.error(f"The game runs another seed ({self.game_seed_hash}) than this slot ({self.slot_seed_hash}). "
                         f"In the Patch tab, choose this slot's patch file and press Play, then restart "
                         f"the game.")

    def send_game(self, line: str) -> None:
        if self.game_writer is not None:
            self.game_writer.write(line.encode() + b"\n")

    def send_checked(self, locations) -> None:
        if not self.slot or self.seed_mismatch:
            return
        self.send_id_lines("CHECKED", {loc - LOCATION_BASE for loc in locations if loc >= LOCATION_BASE}, clear=False)

    def send_logic(self, force: bool = False) -> None:
        """Tells the game which locations are in logic for the items received, when that changed."""
        if self.logic_tracker is None or self.game_writer is None or not self.slot or self.seed_mismatch:
            return
        names = list(self.logic_starting) + [self.item_names.lookup_in_game(item.item, self.game)
                                             for item in self.items_received]
        reachable, doors = self.logic_tracker.sweep(names, self.found_doors, self.found_entrances)
        ids = {LOCATION_OFFSETS[loc] for loc in reachable}
        door_ids = {LOCATION_OFFSETS[loc] for loc in doors}
        if ids == self.in_logic and door_ids == self.doors_open and not force:
            return
        self.in_logic, self.doors_open = ids, door_ids
        self.send_id_lines("DOORS", door_ids)
        self.send_id_lines("INLOGIC", ids)

    def send_hints(self, force: bool = False) -> None:
        """Tells the game which of the slot's locations hold a server hint not yet found, when that changed."""
        if self.game_writer is None or not self.slot or self.seed_mismatch:
            return
        hints = self.stored_data.get(f"_read_hints_{self.team}_{self.slot}") or []
        ids = {hint["location"] - LOCATION_BASE for hint in hints
               if hint["finding_player"] == self.slot and not hint["found"] and hint["location"] >= LOCATION_BASE}
        if ids == self.hinted and not force:
            return
        self.hinted = ids
        self.send_id_lines("HINTED", ids)

    def send_id_lines(self, command: str, ids: Set[int], clear: bool = True) -> None:
        if clear:
            self.send_game(f"{command} CLEAR")
        ordered = sorted(ids)
        for i in range(0, len(ordered), 64):
            self.send_game(f"{command} " + " ".join(str(local_id) for local_id in ordered[i:i + 64]))

    def send_location_names(self) -> None:
        for local_id, names in sorted(self.scouted_names.items()):
            self.send_game(f"NAME {local_id} {names}")

    def send_next_item(self) -> None:
        """Sends the next item the game has not applied yet; the game answers RECV with its new count."""
        if self.game_writer is None or self.game_recv is None or self.seed_mismatch:
            return
        if self.game_recv >= len(self.items_received):
            return
        item = self.items_received[self.game_recv]
        name = self.item_names.lookup_in_game(item.item, self.game)
        key, dungeon = ITEM_GAME_INFO.get(name, ("", -1))
        if not key:
            logger.warning(f"No game item for {name}; skipping it.")
            key = "None"
        # Our own items carry the location they came from; other players' items name the sender.
        own = item.player == self.slot
        location = item.location - LOCATION_BASE if own and item.location >= LOCATION_BASE else -1
        sender = "" if own or item.player == 0 else clean(self.player_names.get(item.player, ""))
        self.send_game(f"ITEM {self.game_recv + 1} {key} 1 {dungeon} {location} {clean(name)}|{sender}")
        self.last_item_sent = asyncio.get_event_loop().time()

    async def flush_checks(self) -> None:
        # only into the slot of the seed the game runs: checks that came before the slot was known wait for it
        if not self.server or not self.slot or not self.seed_matches:
            return
        new = self.game_checked - self.locations_checked
        if new:
            await self.check_locations(new)
        if self.goal_reached and not self.finished_game:
            await self.send_msgs([{"cmd": "StatusUpdate", "status": ClientStatus.CLIENT_GOAL}])
            self.finished_game = True

    async def flush_hints(self) -> None:
        """Makes the in-game hints read in the game server hints, as !hint would (DESIGN.md, In-game hints)."""
        if not self.server or not self.slot or self.seed_mismatch:
            return
        new = sorted(self.game_hints - self.hints_sent)
        if not new:
            return
        self.hints_sent.update(new)
        by_player: Dict[int, List[int]] = {}
        for player, location in new:
            by_player.setdefault(player, []).append(location)
        await self.send_msgs([{"cmd": "CreateHints", "player": player, "locations": locations,
                               "status": HintStatus.HINT_PRIORITY} for player, locations in by_player.items()])

    def on_game_line(self, raw: bytes) -> None:
        """A line from the game; one the client cannot handle is logged and skipped, so it ends neither the game's
        connection nor the loop that connects again."""
        line = raw.decode(errors="replace").strip()
        if not line or line == "PONG":
            return
        try:
            self.handle_game_line(line)
        except Exception:
            logger.exception(f"Ignored a line from the game: {line[:200]}")

    def handle_game_line(self, line: str) -> None:
        parts = line.split()
        if not parts:
            return
        cmd = parts[0]
        if cmd == "HELLO":
            self.game_seed_hash = parts[2] if len(parts) > 2 else None
            # the game sends its checks again (CHECKS) after HELLO, for the seed it runs now
            self.game_hints.clear()
            self.game_checked.clear()
            self.game_dungeons.clear()
            self.game_entrances.clear()
            self.game_exit = None
            self.goal_reached = False
            if len(parts) < 2 or parts[1] != str(PROTOCOL_VERSION):
                logger.error(f"Game protocol {parts[1:2]} does not match the client ({PROTOCOL_VERSION}).")
            logger.info(f"Connected to the game (seed hash {self.game_seed_hash}).")
            self.set_game_status(checklist.OK, f"Connected to the game (seed {self.game_seed_hash}).")
            self.report_seed()
            self.send_notice()
            self.send_server_state()
            self.send_location_names()
            self.send_checked(self.checked_locations)
            self.send_logic(force=True)
            self.send_hints(force=True)
            self.send_game("SYNC")
            self.update_ghosts()
            self.ghosts.on_game_connected()
        elif cmd == "POS":
            self.ghosts.on_pos(parts)
        elif cmd == "GHOSTNAMES" and len(parts) == 2:
            # the player turned the name tags on or off in the game (d-pad up)
            self.set_ghost_names(parts[1] == "1")
            logger.info(f"Ghost name tags are {'on' if self.ghost_names_on() else 'off'}.")
        elif cmd == "RECV":
            self.game_recv = int(parts[1])
            self.send_next_item()
        elif cmd in ("CHECK", "CHECKS"):
            ids = {LOCATION_BASE + int(p) for p in parts[1:]}
            if not self.seed_mismatch:
                self.game_checked |= ids
                asyncio.create_task(self.flush_checks())
        elif cmd == "HINT" and len(parts) == 3:
            # HINT <slot> <location id>: the player read an in-game hint
            self.game_hints.add((int(parts[1]), int(parts[2])))
            asyncio.create_task(self.flush_hints())
        elif cmd == "GOAL":
            self.goal_reached = True
            asyncio.create_task(self.flush_checks())
        elif cmd == "DUNGEON" and len(parts) == 2 and parts[1] in DUNGEON_NUMBERS:
            # the player entered a dungeon: the game showed its name, as on the map
            self.game_dungeons.add(DUNGEON_NUMBERS[parts[1]])
            asyncio.create_task(self.send_doors())
            self.send_logic()
            self.refresh_door_pins()
        elif cmd == "DOOR" and len(parts) == 3:
            # a level jump to the spot of parts[1] that went to that of parts[2]: through a shuffled door, or out. The
            # last one is the latest jump (the route's start, TrackerMixin.route_from_exit)
            self.game_exit = parts[2]
            found = found_entrance(parts[1], parts[2], door_pool(self.slot_data.get("entrances")))
            if found and self.game_entrances.get(found[0]) != found[1]:
                self.game_entrances[found[0]] = found[1]
                asyncio.create_task(self.send_entrances())
                self.send_logic()
        elif cmd == "SIGN":
            # the player read the sign naming the instruments the egg needs
            self.on_sign_read(self.game_seed_hash)
            asyncio.create_task(self.send_sign_read())
        elif cmd == "DIED":
            if "DeathLink" in self.tags:
                asyncio.create_task(self.send_death(f"{self.player_names.get(self.slot, 'Link')} fell on Koholint."))
        elif cmd == "DEATHDROPPED":
            logger.info("DeathLink: ignored, no save is loaded in the game.")
        elif cmd == "LOG":
            if len(parts) == 3 and parts[1] == "level":
                self.game_level = parts[2]
                asyncio.create_task(self.send_level())
            logger.debug("game: " + line[4:])
        elif cmd == "ERR":
            logger.warning("game: " + line)
        else:
            logger.info("game: " + line)

    async def send_level(self) -> None:
        if self.game_level is None or self.slot is None:
            return
        await self.set_storage(LEVEL_KEY.format(team=self.team, player=self.slot), "", "replace", self.game_level)

    async def send_doors(self) -> None:
        """Stores the doors into the dungeons the game reports entered as found (DOORS_KEY)."""
        if self.slot is None or not self.seed_matches:
            return
        entrances = self.slot_data.get("dungeon_entrances") or {}
        doors = {door: inside for door, inside in entrances.items()
                 if inside in self.game_dungeons and inside not in self.doors_sent}
        if not doors:
            return
        self.doors_sent.update(doors.values())
        await self.set_storage(self.doors_key, {}, "update", doors)

    async def send_entrances(self) -> None:
        """Stores the overworld doors the game reports gone through as found (ENTRANCES_KEY)."""
        if self.slot is None or not self.seed_matches:
            return
        doors = {door: inside for door, inside in self.game_entrances.items() if door not in self.entrances_sent}
        if not doors:
            return
        self.entrances_sent.update(doors)
        await self.set_storage(self.entrances_key, {}, "update", doors)

    def set_game_status(self, level: str, text: str) -> None:
        self.game_status = checklist.Check(level, text)
        self.refresh_patch_tab()

    def use_game_address(self, address: str) -> None:
        """Connects to the game at `address` (checklist.parse_game_address) from the next try; an address that is not
        one is not tried, and the game status says what is wrong with it."""
        parsed = checklist.parse_game_address(address)
        self.game_address_problem = checklist.game_address_problem(address)
        if parsed is None:
            self.game_host, self.game_port = address.strip(), self.default_game_port
        else:
            self.game_host, self.game_port = parsed[0] or "127.0.0.1", parsed[1] or self.default_game_port

    def waiting_status(self) -> checklist.Check:
        if self.game_address_problem:
            return checklist.Check(checklist.ERROR, self.game_address_problem)
        where = "" if self.game_host in checklist.LOCAL_HOSTS else f" at {self.game_host}"
        return checklist.Check(checklist.INFO, f"Waiting for the game{where} to start.")

    def connect_failed_status(self, error: BaseException, busy: bool, failures: int) -> checklist.Check:
        """The game status after a failed connection attempt, the `failures`th in a row."""
        host = self.game_host
        if busy:
            return checklist.Check(checklist.TODO, BUSY_STATUS)
        if isinstance(error, socket.gaierror):
            return checklist.Check(checklist.ERROR, f"No device is found at the game address {host}. Check it under "
                                                    f"Advanced settings.")
        # refused: the device answered without the game; another device's timeout can also be a wrong address
        unanswered = not isinstance(error, ConnectionRefusedError) and host not in checklist.LOCAL_HOSTS
        if unanswered and failures >= UNANSWERED_TRIES:
            return checklist.Check(checklist.TODO, f"No answer from {host}. Start the game on the Switch. If it runs, "
                                                   f"check the Switch's IP address (on the Switch: System Settings, "
                                                   f"Internet, Connection Status) and that the Switch and this "
                                                   f"computer are on the same network.")
        return self.waiting_status()

    async def game_loop(self) -> None:
        failures = 0
        while not self.exit_event.is_set():
            if self.game_address_problem:  # nothing to try until the address is fixed
                failures = 0
                waiting = self.waiting_status()
                if self.game_status != waiting:
                    self.set_game_status(waiting.level, waiting.text)
                self.game_probed.set()
                await asyncio.sleep(1)
                continue
            writer = None
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(self.game_host, self.game_port), timeout=HELLO_TIMEOUT)
                ghost_relay.set_nodelay(writer)  # GHOST lines go out as written, not held back for an ACK
                # the game says HELLO right away; while it serves another client, it takes no new one
                first = await asyncio.wait_for(reader.readline(), timeout=HELLO_TIMEOUT)
            except (OSError, asyncio.TimeoutError) as error:
                self.game_busy = writer is not None
                if writer is not None:
                    writer.close()
                failures += 1
                status = self.connect_failed_status(error, self.game_busy, failures)
                if status != self.game_status:
                    self.set_game_status(status.level, status.text)
                self.game_probed.set()
                await asyncio.sleep(2)
                continue
            failures = 0
            self.game_busy = False
            self.game_probed.set()
            self.game_writer = writer
            self.game_recv = None
            self.game_seed_hash = None
            self.notice_sent = False
            ping = asyncio.create_task(self.ping_loop(writer))
            try:
                self.on_game_line(first)
                while not self.exit_event.is_set():
                    try:
                        raw = await reader.readline()
                    except ValueError:  # a line longer than the stream's limit, which the reader dropped
                        logger.warning("Ignored a line from the game that is too long.")
                        continue
                    if not raw:
                        break
                    self.on_game_line(raw)
            except (ConnectionError, OSError):
                pass
            finally:
                ping.cancel()
                self.game_writer = None
                self.ghosts.on_game_lost()
                writer.close()
                logger.info("Lost connection to the game; retrying.")
                waiting = self.waiting_status()
                self.set_game_status(waiting.level, waiting.text)

    async def ping_loop(self, writer: asyncio.StreamWriter) -> None:
        loop = asyncio.get_event_loop()
        while True:
            writer.write(b"PING\n")
            await writer.drain()
            # An ITEM can be dropped while the player is in a cutscene; resend it.
            if self.game_recv is not None and loop.time() - self.last_item_sent > RESEND_INTERVAL:
                self.send_next_item()
            await asyncio.sleep(PING_INTERVAL)

    # Patching: settings live in host.yaml (las_options); the Patch tab shows and edits them.

    @staticmethod
    def option(key: str) -> str:
        return str(getattr(LASWorld.settings, key) or "")

    @staticmethod
    def store(key: str, value: Any) -> None:
        import settings
        setattr(LASWorld.settings, key, value)
        settings.get_settings().save()

    def set_option(self, key: str, value: str, detect: bool = True) -> None:
        value = value.strip().strip('"')
        if self.option(key) == value:
            return
        if key == "platform" and self.platform() not in ("", value):
            for folder in ("sd_card_folder", "mod_folder"):  # the other platform's SD card and mods
                self.set_option(folder, "", detect=False)
        self.store(key, type(getattr(LASWorld.settings, key))(value))
        if key == "game_host":
            self.use_game_address(value)
            if self.game_writer is None:  # the game loop tries the new address within seconds; say so now
                self.game_status = self.waiting_status()
        if key == "platform" and value == checklist.EMULATOR and self.option("game_host") != "127.0.0.1":
            self.set_option("game_host", "127.0.0.1")  # the game runs on this computer, not on the Switch
        if key in ("emulator", "platform") and detect:
            asyncio.create_task(self.detect_from_emulator())
        if key == "ghost_relay":
            self.update_ghosts()
        if key == "romfs_folder" and self.ui:  # the window's event loop runs the build
            self.start_tracker_images()
        self.refresh_patch_tab()

    @staticmethod
    def player_option(key: str) -> Any:
        """A player setting (host_settings.PLAYER_SETTINGS) as the patcher takes it."""
        setting = next(s for s in PLAYER_SETTINGS if s.key == key)
        return player_value(setting, getattr(LASWorld.settings, key))

    def set_player_option(self, key: str, value: Any) -> None:
        if self.player_option(key) == value:
            return
        self.store(key, value)
        self.refresh_patch_tab()

    @staticmethod
    def player_settings() -> Dict[str, Any]:
        return LASWorld.settings.player_settings()

    @staticmethod
    def ghosts_on() -> bool:
        return bool(LASWorld.settings.ghosts)

    def set_ghosts(self, on: bool) -> None:
        if self.ghosts_on() == on:
            return
        self.store("ghosts", on)
        self.update_ghosts()
        self.refresh_patch_tab()

    @staticmethod
    def ghost_names_on() -> bool:
        return bool(LASWorld.settings.ghost_names)

    def set_ghost_names(self, on: bool) -> None:
        if self.ghost_names_on() == on:
            return
        self.store("ghost_names", on)
        self.ghosts.set_names(on)

    def death_link_on(self) -> bool:
        """The slot's death_link option, unless /deathlink changed it (DEATHLINK_KEY)."""
        if self.death_link_stored is not None:
            return self.death_link_stored
        return bool(self.slot_data.get("death_link"))

    def set_death_link(self, on: bool) -> None:
        self.death_link_stored = on
        asyncio.create_task(self.update_death_link(on))
        asyncio.create_task(self.set_storage(self.deathlink_key, on, "replace", on))

    def update_ghosts(self) -> None:
        """Hands the ghost link its settings, secret and slot, and whether the client is logged into the slot; it
        reconnects when they change."""
        options = LASWorld.settings
        slot = self.auth or self.patch_slot or ""
        player = self.player_names.get(self.slot, slot) if self.slot else slot
        container = self.read_patch_file()
        patch = container.patch if container else {}
        address = self.ghost_relay_arg
        if address is None:
            address = (str(options.ghost_relay or "").strip() or str(patch.get("ghost_relay", "")).strip() or
                       DEFAULT_RELAY)
        default_relay = address.strip() == DEFAULT_RELAY
        secret = self.ghost_secret_arg
        if secret is None:
            secret = str(patch.get("ghost_secret", ""))
        self.ghosts.configure(bool(options.ghosts), address, secret, slot, player, default_relay)
        self.ghosts.set_server(self.ghost_offline_arg or bool(self.server and self.slot))
        self.ghosts.set_names(bool(options.ghost_names))

    @property
    def ghost_status(self) -> checklist.Check:
        return self.ghosts.status if self.ghosts.status.text else checklist.Check(checklist.INFO,
                                                                                    self.ghosts.waiting_for())

    def options(self) -> Dict[str, str]:
        return {key: self.option(key) for key in OPTION_KEYS}

    def platform(self) -> str:
        """checklist.EMULATOR, checklist.SWITCH, or "" before the player chose."""
        return checklist.platform_of(self.options())

    def emulator(self) -> str:
        """The emulator program, "" when the game runs on a Switch."""
        return self.option("emulator") if self.platform() == checklist.EMULATOR else ""

    def install_target(self) -> Optional[emulators.Target]:
        return emulators.target(self.emulator(), self.option("sd_card_folder"), self.option("mod_folder"))

    def check_setup(self) -> checklist.Checklist:
        return checklist.check(self.patch_file or "", self.options(), self.player_settings())

    async def detect_from_emulator(self, game: bool = True) -> None:
        """Fills in the game file (unless not `game`) and RomFS dump the emulator knows about, when they are empty.
        The search runs in a thread: the emulator's game folders can be large."""
        exe, target = self.emulator(), self.install_target()
        if not exe or target is None:
            return
        emulator, data_dir = target.emulator, target.data_dir
        want_game, want_romfs = game and not self.option("game_file"), not self.option("romfs_folder")

        def search() -> Tuple[Optional[Path], Optional[Path]]:
            found = None
            if want_game:
                found = emulators.find_game(emulator.game_dirs(data_dir), recent=emulator.recent_games(data_dir))
            return found, emulator.find_romfs(data_dir) if want_romfs else None

        found, romfs = await asyncio.to_thread(search)
        if self.emulator() != exe:
            return  # the player chose another emulator meanwhile
        if found and not self.option("game_file"):
            self.set_option("game_file", str(found), detect=False)
            logger.info(f"Found the game: {found}")
        if romfs and not self.option("romfs_folder"):
            self.set_option("romfs_folder", str(romfs), detect=False)
            logger.info(f"Found the RomFS dump: {romfs}")

    def report(self, level: str, message: str) -> None:
        """Logs a patching step; the Patch tab shows the last one."""
        getattr(logger, level)(message)
        level = {"warning": checklist.TODO, "error": checklist.ERROR}.get(level, checklist.INFO)
        self.last_report = checklist.Check(level, message)
        self.refresh_patch_tab()

    def set_install_step(self, step: int) -> None:
        self.install_step = step
        self.refresh_patch_tab()

    def show_patch_tab(self) -> None:
        if self.ui and hasattr(self.ui, "show_patch_tab"):
            self.ui.show_patch_tab()

    def refresh_patch_tab(self) -> None:
        if self.ui and hasattr(self.ui, "patch_panel"):
            self.ui.patch_panel.refresh()

    async def install_patch(self, force: bool = False, start: bool = False) -> None:
        """Installs the mod for `patch_file` unless the current one is installed (or `force`), then optionally starts
        the emulator (never for a Switch). The Patch tab's buttons are off meanwhile."""
        if self.patching:
            return
        self.patching = True
        self.last_report = None
        self.refresh_patch_tab()
        try:
            await self._install_patch(force, start)
        finally:
            self.patching = False
            self.install_steps = []
            self.refresh_patch_tab()

    async def _install_patch(self, force: bool, start: bool) -> None:
        await self.detect_from_emulator()  # a RomFS dump or game added since the client started
        checks = self.check_setup()
        if not checks.ready or checks.target is None:
            self.report("error", checks.problems())
            self.show_patch_tab()
            return
        if checks.other_mods:
            self.report("error", checks.checks["other_mods"].text)
            self.show_patch_tab()
            return
        target = checks.target
        switch = checks.platform == checklist.SWITCH
        start = start and not switch
        name = target.emulator.name
        install = force or checks.checks["installed"].level != checklist.OK
        if not install and not start:
            self.report("info", f"The mod for this seed is installed already on {target.sd_card}." if switch else
                        "The mod for this seed is installed already.")
            return
        self.install_steps = ((["Patch the game", f"Copy the mod to {target.sd_card}" if switch else
                                f"Install the mod in {name}"] if install else []) +
                              ([f"Start {name}"] if start else []))
        self.set_install_step(0)
        if install:
            loop = asyncio.get_running_loop()

            def log(line: str) -> None:
                loop.call_soon_threadsafe(logger.info, line)

            def copying() -> None:
                loop.call_soon_threadsafe(self.set_install_step, 1)

            open_already = self.game_writer is not None
            logger.info(f"Installing the mod for slot {checks.player_name}, seed {checks.seed_hash}, into "
                        f"{target.mods} and {target.sd_card}.")
            try:
                await asyncio.to_thread(patch_and_install, self.option("patcher_command"), Path(self.patch_file),
                                        checks.seed_hash, emulators.romfs_root(self.option("romfs_folder")),
                                        target.sd_card, target.mods, log, self.player_settings(), copying)
            except (InstallError, OSError) as e:
                self.report("error", f"Patching failed: {e} The Archipelago tab shows the patcher's output.")
                self.show_patch_tab()
                return
            self.set_install_step(2)
            if switch:
                self.report("info", f"Installed on {target.sd_card}. Put the SD card back in the Switch and start "
                                    f"Link's Awakening.")
            elif open_already:
                self.report("warning", "The mod is installed. The game is running: restart it to load the new mod.")
            elif not start:
                self.report("info", "Done: the mod for this seed is installed.")
        if start:
            await self.start_emulator()
            self.set_install_step(len(self.install_steps))

    async def start_emulator(self) -> None:
        exe = self.emulator()
        if self.platform() == checklist.SWITCH:
            self.report("info", "Start Link's Awakening on the Switch: the client connects to it by itself.")
            return
        if not exe:
            self.report("error", "Choose your emulator in the Patch tab first.")
            self.show_patch_tab()
            return
        name = emulators.emulator(exe).name
        try:  # whether the game runs already, from the game loop's first try
            await asyncio.wait_for(self.game_probed.wait(), timeout=10)
        except asyncio.TimeoutError:
            pass
        if self.game_writer is not None:
            self.report("info", "The game is running already.")
            return
        if self.game_busy:
            self.report("warning", "The game is running already. " + BUSY_STATUS)
            return
        if self.emulator_process is not None and self.emulator_process.poll() is None:
            self.report("info", f"{name} is open already. Start Link's Awakening there.")
            return
        target = self.install_target()
        game = self.option("game_file")
        args = emulators.emulator(exe).start_args(game, target.data_dir if target else None)
        import subprocess
        try:
            self.emulator_process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                                     stderr=subprocess.DEVNULL, cwd=str(Path(args[0]).parent))
        except OSError as e:
            self.report("error", f"Could not start {name}: {e}")
            return
        self.report("info", f"Started {name}." + ("" if game else " Start Link's Awakening from its game list."))
        logger.debug("Emulator command: " + " ".join(f'"{a}"' if " " in a else a for a in args))

    def make_gui(self):
        from .client_gui import make_manager
        return make_manager(super().make_gui())


async def prepare_patch(ctx: LASContext, patch: bool) -> None:
    """Once the window shows the log: finds the emulator and its folders, and shows the Patch tab when the client was
    opened with a patch file. Installing and starting wait for Play."""
    for _ in range(100):
        if not ctx.ui or hasattr(ctx.ui, "patch_tab"):
            break
        await asyncio.sleep(0.1)
    if patch:
        ctx.show_patch_tab()
    await ctx.detect_from_emulator()
    ctx.refresh_patch_tab()
    ctx.start_tracker_images()


_fault_log = None  # the file faulthandler writes to, kept open for the client's life


def log_native_crashes() -> None:
    """Has a crash in native code (Kivy, SDL, a driver) write the Python stack of every thread into a file beside the
    client's log, <log name>_crash.txt. Such a crash ends the process at once, with no Python exception and nothing on
    screen. On Windows faulthandler also writes exceptions native code handles itself, so the file is not the log's
    (whose handler would write over them) and its last dump is the one that ended the process."""
    import faulthandler
    import logging
    global _fault_log
    for handler in logging.getLogger().handlers:
        if isinstance(handler, logging.FileHandler):
            log = Path(handler.baseFilename)
            _fault_log = open(log.with_name(log.stem + "_crash.txt"), "w", encoding="utf-8")
            faulthandler.enable(_fault_log, all_threads=True)
            return


def stop_logging_native_crashes() -> None:
    """At a clean exit: the crash file goes again unless something was written to it."""
    import faulthandler
    global _fault_log
    if _fault_log is None:
        return
    faulthandler.disable()
    path = Path(_fault_log.name)
    _fault_log.close()
    _fault_log = None
    try:
        if path.stat().st_size == 0:
            path.unlink()
    except OSError:
        pass


def launch(*launch_args: str) -> None:
    async def main(args) -> None:
        ctx = LASContext(args.connect, args.password, args.game_host, args.game_port, args.patch)
        ctx.auth = args.name
        ctx.ghost_relay_arg, ctx.ghost_secret_arg = args.ghost_relay, args.ghost_secret
        ctx.ghost_offline_arg = args.ghost_offline
        ctx.server_task = asyncio.create_task(server_loop(ctx), name="server loop")
        game_task = asyncio.create_task(ctx.game_loop(), name="game loop")
        ctx.update_ghosts()
        ghost_task = asyncio.create_task(ctx.ghosts.run(ctx.exit_event), name="ghosts")
        if gui_enabled and not args.nogui:
            if TRACKER_LOADED:
                ctx.run_generator()
            ctx.run_gui()
        ctx.run_cli()
        if ctx.ui:
            asyncio.create_task(prepare_patch(ctx, bool(args.patch)), name="patch")
        await ctx.exit_event.wait()
        game_task.cancel()
        ghost_task.cancel()
        ctx.ghosts.drop()
        await ctx.shutdown()

    parser = get_base_parser(description="Link's Awakening (Switch) Archipelago client.")
    parser.add_argument("--name", default=None, help="Slot name to connect as.")
    parser.add_argument("--game-host", default=None,
                        help="Address of the Switch or emulator running the game, host or host:port (default: "
                             "las_options.game_host).")
    parser.add_argument("--game-port", type=int, default=GAME_PORT, help="The game's port when the address has none.")
    parser.add_argument("--ghost-relay", default=None, help="Ghost relay [password@]host:port or [password@]wss://host "
                                                              "(default: las_options.ghost_relay).")
    parser.add_argument("--ghost-secret", default=None,
                        help="The multiworld's ghost secret, for tests (default: the patch file's).")
    parser.add_argument("--ghost-offline", action="store_true",
                        help="Join the ghost relay without logging into the AP server, for tests.")
    if not hasattr(parser.parse_args([]), "nogui"):  # Archipelago adds --nogui only when there is a stdout
        parser.add_argument("--nogui", default=False, action="store_true")
    parser.add_argument("url", nargs="?", help="Archipelago connection url, or an .aplas patch file to install")
    args = parser.parse_args(launch_args)
    args.patch = None
    if args.url and args.url.lower().endswith(LASContainer.patch_file_ending):
        # Opened with a patch file: connect to the server and slot it names; Play installs its mod.
        args.patch, args.url = args.url, None
        container = read_container(args.patch)  # None: check_setup reports it
        if container:
            args.connect = args.connect or container.server or None
            args.name = args.name or container.player_name or None
    if args.url:
        from CommonClient import handle_url_arg
        args = handle_url_arg(args, parser=parser)
    if args.game_host is None:
        args.game_host = LASWorld.settings.game_host

    Utils.init_logging("LASClient", exception_logger="Client")
    log_native_crashes()
    if UT_VERSION and not TRACKER_LOADED:
        logger.info(f"Universal Tracker {UT_VERSION} is older than v{'.'.join(map(str, TRACKER_MIN_VERSION))}, the "
                    f"first that shows its map here. Update it for the map tab.")
    import colorama
    colorama.just_fix_windows_console()
    try:
        asyncio.run(main(args))
    finally:
        stop_logging_native_crashes()
    colorama.deinit()
