"""Runtime coordinator for Aqara U200."""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from aqara_ble import LockEvent

from .bluetooth import AqaraU200BluetoothManager, AqaraU200BluetoothState
from .client import AqaraU200Client, LockSettings
from .const import (
    BATTERY_INITIAL_DELAY_SECONDS,
    CONF_KEYPAD_WAKE_SWITCH,
    CONF_POLL_HOURS,
    DATA_PRESENCE_WINDOW_SECONDS,
    DEFAULT_POLL_HOURS,
    DOMAIN,
    ENROL_TIMEOUT_SECONDS,
    EVENT_ENROL_PROGRESS,
    EVENT_KEYPAD_PRESS_REQUIRED,
    LANGUAGE_PRESENCE_WINDOW_SECONDS,
    MODEL_U50,
    PRESENCE_POLL_SECONDS,
    REALTIME_GAP_SECONDS,
    REALTIME_SESSION_SECONDS,
    REFRESH_GAP_SECONDS,
    ROTATION_FILL_SECONDS,
    ROTATION_POLL_SECONDS,
    entry_model,
)
from .exceptions import (
    AqaraU200AuthenticationError,
    AqaraU200BluetoothUnavailableError,
    AqaraU200Error,
    AqaraU200OperationError,
    AqaraU200PresenceRequiredError,
)

_LOGGER = logging.getLogger(__name__)

#: The four auxiliary-locking toggles, in the order the library's full-mask writer
#: (aqara_ble.build_set_auxiliary_locking) expects. The switches only expose two of
#: them (close_to_lock, resume_lock); the others are preserved by read-modify-write.
_AUXILIARY_TOGGLES = ("touch_to_lock", "close_to_lock", "resume_lock", "any_unlock_lock")

# Reads confirmed live on Aqara U50 (deadbolt) — excludes U200 mortise/front-panel ops.
_U50_READ_TASKS: tuple[str, ...] = (
    "state",
    "battery",
    "auxiliary_locking",
    "auto_lockup_relock_delay",
    "auto_lock_on_close_delay",
    "verify_fail_time",
    "alert_volume",
)

# Each config setting is read in its OWN burst: the lock reliably serves only
# one read per BLE burst, so the old single "config" read dropped all but the last.
_U200_POLL_TASKS: tuple[str, ...] = (
    "state",
    "battery",
    "door_type",
    "assist_turn",
    "pull_spring",
    "auxiliary_locking",
    "auto_lockup_relock_delay",
    "auto_lock_on_close_delay",
    "verify_fail_time",
    "alert_delay",
    "system_volume",
    "language",
    "alert_volume",
    "alarm_volume",
)
_U200_REFRESH_ORDER: tuple[str, ...] = (*_U200_POLL_TASKS, "credentials")


@dataclass(slots=True, frozen=True)
class AqaraU200RuntimeSnapshot:
    """Safe runtime state pushed to Home Assistant entities."""

    reachable: bool
    last_seen: datetime | None
    rssi: int | None
    control_enabled: bool
    operation_in_progress: bool
    last_operation: str | None
    last_error_type: str | None
    #: Optimistic bolt position after the last confirmed actuation (None = unknown).
    is_locked: bool | None = None
    #: Battery charge percentage read over BLE (None until the first read).
    battery_percent: int | None = None
    #: Static feature settings read over BLE (None fields until first read).
    door_type: str | None = None
    assist_turn: bool | None = None
    pull_spring_enabled: bool | None = None
    pull_spring_retraction_s: int | None = None
    #: Auxiliary-locking toggle mask read over BLE (feature 002-switch; None until
    #: first read). Keys: touch_to_lock, close_to_lock, resume_lock, any_unlock_lock.
    auxiliary_locking: dict[str, bool] | None = None
    #: Configuration settings read over BLE (feature 002; None until first read).
    system_volume: int | None = None
    language: str | None = None
    alert_volume: str | None = None
    alarm_volume: str | None = None
    #: Timer settings read over BLE (feature 004-number; None until first read).
    #: The two auto-lock delays are PROVEN read decoders; verify_fail_time is
    #: best-effort (INFERRED) and may stay None indefinitely.
    verify_fail_time: int | None = None
    auto_lockup_relock_delay: int | None = None
    auto_lock_on_close_delay: int | None = None
    #: Alert delay ('Retraso de alerta', seconds) read over BLE (feature
    #: 005-number; None until first read). Front-panel gated, so it usually
    #: stays None while the keypad sleeps (same rationale as verify_fail_time).
    alert_delay: int | None = None
    #: User/credential table read over BLE (feature 003; None until first read).
    #: Count of enrolled credentials and a per-type breakdown (password/finger/
    #: NFC/...). The lock never exposes PIN plaintext, so only counts are held.
    credential_count: int | None = None
    credentials_by_type: tuple[tuple[str, int], ...] | None = None


class AqaraU200Coordinator(DataUpdateCoordinator[AqaraU200RuntimeSnapshot]):
    """Coordinate Bluetooth reachability and serialized HA operations."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        bluetooth_manager: AqaraU200BluetoothManager,
        client: AqaraU200Client,
    ) -> None:
        """Initialize the push coordinator."""
        super().__init__(
            hass,
            logger=_LOGGER,
            name=DOMAIN,
            config_entry=entry,
            always_update=False,
        )
        self.bluetooth_manager = bluetooth_manager
        self.client = client
        self._entry = entry
        self._operation_lock = asyncio.Lock()
        self._operation_in_progress = False
        self._last_operation: str | None = None
        self._last_error_type: str | None = None
        self._is_locked: bool | None = None
        self._battery_percent: int | None = None
        self._settings = LockSettings()
        self._credential_count: int | None = None
        self._credentials_by_type: tuple[tuple[str, int], ...] | None = None
        self._realtime_task: asyncio.Task[None] | None = None
        self._listen_handle: asyncio.Task[None] | None = None
        self._realtime_stop = asyncio.Event()
        self._battery_task: asyncio.Task[None] | None = None
        self._battery_stop = asyncio.Event()
        self.data = self._build_snapshot(bluetooth_manager.state)

    @callback
    def async_start_realtime(self) -> None:
        """Start the opt-in persistent BLE state listener (real-time)."""
        if self._realtime_task is not None:
            return
        self._realtime_stop.clear()
        self._realtime_task = self.config_entry.async_create_background_task(
            self.hass, self._async_realtime_loop(), f"{DOMAIN}_realtime"
        )

    async def async_stop_realtime(self) -> None:
        """Stop the real-time listener (on unload or when the option is off)."""
        self._realtime_stop.set()
        self._preempt_listen()
        task, self._realtime_task = self._realtime_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    @callback
    def _on_realtime_event(self, event: LockEvent) -> None:
        """Consume one live ff62 event: update state/battery and fire an HA event.

        The lock pushes typed events over the held session — lock/unlock (with a
        source: manual/key/keypad/etc.), a periodic status heartbeat, and its own
        battery reports. We apply the state and battery to the coordinator and
        fire ``aqara_u200_event`` on the HA bus so the logbook, automations, and
        the card's own notification badge can react — entirely over Bluetooth
        (no Matter/cloud).

        "unknown" (an ff62 opcode ``decode_event`` doesn't recognize yet) is
        included on purpose, not filtered out: a wrong-code/keypad-failure push
        — if the lock sends one at all — would currently decode as exactly this,
        carrying its ``raw_hex`` but no interpreted meaning. Firing it means a
        live capture immediately shows up as a real HA event (and the card can
        show a generic "something happened" badge) instead of silently
        vanishing until ``decode_event`` is taught the opcode. "status" (the
        periodic heartbeat) is excluded — it is not a notable event, just a
        keepalive with no position.
        """
        changed = False
        if event.locked is not None and event.locked != self._is_locked:
            self._is_locked = event.locked
            changed = True
        if (
            event.battery_percent is not None
            and event.battery_percent != self._battery_percent
        ):
            self._battery_percent = event.battery_percent
            changed = True
        if event.kind in ("locked", "unlocked", "unknown"):
            self.hass.bus.async_fire(
                f"{DOMAIN}_event",
                {
                    "entry_id": self._entry.entry_id,
                    "kind": event.kind,
                    "locked": event.locked,
                    "source": event.source,
                    "timestamp": event.timestamp,
                    "raw_hex": event.raw_hex,
                },
            )
        if changed:
            self.async_set_updated_data(
                self._build_snapshot(self.bluetooth_manager.state)
            )

    def _preempt_listen(self) -> None:
        """Cancel the held listen so an actuation can take the BLE connection."""
        handle = self._listen_handle
        if handle is not None and not handle.done():
            handle.cancel()

    async def _async_realtime_loop(self) -> None:
        """Hold ONE low-power session open, streaming ff62 state, until stopped.

        Shares ``_operation_lock`` with actuations: an actuation preempts the held
        listen (``_preempt_listen``) so it releases the connection instantly, then
        the loop reconnects. No polling, no per-window reconnects.
        """
        while not self._realtime_stop.is_set():
            if not self.bluetooth_manager.state.reachable:
                await asyncio.sleep(REALTIME_GAP_SECONDS)
                continue
            try:
                async with self._operation_lock:
                    self._listen_handle = asyncio.ensure_future(
                        self.client.async_listen_realtime(
                            self._on_realtime_event, REALTIME_SESSION_SECONDS
                        )
                    )
                    try:
                        await self._listen_handle
                    finally:
                        self._listen_handle = None
            except asyncio.CancelledError:
                if self._realtime_stop.is_set():
                    raise
                # Preempted by an actuation; reconnect once it releases the lock.
            except Exception as err:  # noqa: BLE001 - transient BLE/cloud errors
                _LOGGER.debug("real-time listen ended (%s)", type(err).__name__)
            await asyncio.sleep(REALTIME_GAP_SECONDS)

    @callback
    def async_start_initial_sync(self) -> None:
        """Kick off one full BLE read rotation in the background, unconditionally.

        Runs once per config-entry setup — both on a fresh install and on every
        Home Assistant restart — so entities populate on their own within a few
        minutes instead of staying 'unknown' until the user presses the Refresh
        button or opts into background polling. Fire-and-forget: `setup_entry`
        must not block on this (a full rotation takes ~2-3 minutes, see
        `REFRESH_GAP_SECONDS`), so it's scheduled as a background task exactly
        like the real-time listener and the battery poll.
        """
        self.config_entry.async_create_background_task(
            self.hass, self.async_refresh_all(), f"{DOMAIN}_initial_sync"
        )

    @callback
    def async_start_battery(self) -> None:
        """Start the periodic BLE battery poll (once after startup, then hourly-ish)."""
        if self._battery_task is not None:
            return
        self._battery_stop.clear()
        self._battery_task = self.config_entry.async_create_background_task(
            self.hass, self._async_battery_loop(), f"{DOMAIN}_battery"
        )

    async def async_stop_battery(self) -> None:
        """Stop the battery poll (on unload)."""
        self._battery_stop.set()
        task, self._battery_task = self._battery_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _async_battery_loop(self) -> None:
        """Read the battery over BLE on a slow cadence, sharing the operation lock.

        Sleeps a short delay after startup, then reads every ``BATTERY_POLL_SECONDS``.
        Each read preempts any held real-time listen and takes ``_operation_lock`` so
        it never collides with an actuation. Failures keep the last known value.
        """
        try:
            await asyncio.wait_for(
                self._battery_stop.wait(), timeout=BATTERY_INITIAL_DELAY_SECONDS
            )
            return  # stopped during the initial delay
        except TimeoutError:
            pass
        index = 0
        while not self._battery_stop.is_set():
            # HA's Bluetooth proxy reliably serves only ONE connect+read per burst
            # for this lock — a second back-to-back read times out. So read exactly
            # one value per cycle and rotate, giving each read a clean connection.
            tasks = _U50_READ_TASKS if self.is_u50 else _U200_POLL_TASKS
            await self._async_do_read(tasks[index % len(tasks)])
            index += 1
            have_all = self._have_all_required_reads()
            interval = self._poll_seconds if have_all else ROTATION_FILL_SECONDS
            try:
                await asyncio.wait_for(self._battery_stop.wait(), timeout=interval)
                return
            except TimeoutError:
                continue

    @property
    def is_u50(self) -> bool:
        """Return whether the configured or connected lock is an Aqara U50."""
        return (
            entry_model(self._entry) == MODEL_U50
            or bool(getattr(self.client, "is_u50", False))
        )

    def _have_all_required_reads(self) -> bool:
        """Return whether every proven value for the active lock model has landed.

        Excludes INFERRED / front-panel-gated reads (verify_fail_time,
        alert_delay, system_volume, language, alert_volume, alarm_volume) and on
        U50 excludes U200-only hardware settings so the poll settles on the slow
        interval instead of hammering ROTATION_FILL_SECONDS indefinitely.
        """
        common = (
            self._battery_percent is not None
            and self._settings.auxiliary_locking is not None
            and self._settings.auto_lockup_relock_delay is not None
            and self._settings.auto_lock_on_close_delay is not None
        )
        if self.is_u50:
            return common
        return (
            common
            and self._settings.door_type is not None
            and self._settings.assist_turn is not None
            and self._settings.pull_spring_enabled is not None
        )

    def _refresh_order(self) -> tuple[str, ...]:
        """Return the ordered read list for the active lock model."""
        return _U50_READ_TASKS if self.is_u50 else _U200_REFRESH_ORDER

    @property
    def _poll_seconds(self) -> float:
        """Steady background poll interval (per read) from options, in seconds."""
        hours = self._entry.options.get(CONF_POLL_HOURS, DEFAULT_POLL_HOURS)
        try:
            hours = float(hours)
        except (TypeError, ValueError):
            hours = float(DEFAULT_POLL_HOURS)
        return hours * 3600.0 if hours > 0 else ROTATION_POLL_SECONDS

    async def async_refresh_all(self) -> None:
        """Read every supported value once over BLE, retrying whatever didn't land.

        On-demand: rotates through state/battery/settings sequentially so each read
        gets a clean connection (HA's Bluetooth proxy dislikes back-to-back reads).

        Confirmed live 2026-08-31: one full pass can silently drop a read (a
        config read — e.g. language — failed once through a flaky proxy
        connection while every other read succeeded). ``_async_do_read`` already
        swallows failures per-item so one bad read doesn't abort the rotation;
        this adds a single retry pass over just the names still unread after the
        first lap, so a one-off proxy hiccup doesn't leave a value stuck
        'unknown' until the next restart or a manual Refresh press.
        """
        await self._async_refresh_pass(self._refresh_order(), gap_before_first=False)

        missing = [name for name in self._refresh_order() if self._is_unread(name)]
        if missing:
            await self._async_refresh_pass(missing, gap_before_first=True)

    async def _async_refresh_pass(self, names: tuple[str, ...] | list[str], *, gap_before_first: bool) -> None:
        """Read each supported name in order, pacing every read with REFRESH_GAP_SECONDS."""
        slept_index = 0
        for name in names:
            if self._battery_stop.is_set():
                return
            if self.is_u50 and name not in _U50_READ_TASKS:
                continue
            if slept_index > 0 or gap_before_first:
                await asyncio.sleep(REFRESH_GAP_SECONDS)
            slept_index += 1
            await self._async_do_read(name)

    def _is_unread(self, name: str) -> bool:
        """Return whether ``name`` still has no value from a completed read."""
        if name == "state":
            return self._is_locked is None
        if name == "battery":
            return self._battery_percent is None
        if name == "door_type":
            return self._settings.door_type is None
        if name == "assist_turn":
            return self._settings.assist_turn is None
        if name == "pull_spring":
            return self._settings.pull_spring_enabled is None
        if name == "auxiliary_locking":
            return self._settings.auxiliary_locking is None
        if name == "auto_lockup_relock_delay":
            return self._settings.auto_lockup_relock_delay is None
        if name == "auto_lock_on_close_delay":
            return self._settings.auto_lock_on_close_delay is None
        if name == "verify_fail_time":
            # Best-effort read (INFERRED decoder): async_refresh_all's single
            # retry pass may re-attempt it, but the battery loop's steady-poll
            # completeness check (have_all) must never wait on it.
            return self._settings.verify_fail_time is None
        if name == "alert_delay":
            # Front-panel gated: async_refresh_all's retry pass may re-attempt it,
            # but the battery loop's have_all check must never wait on it (it reads
            # None whenever the keypad alarm subsystem sleeps).
            return self._settings.alert_delay is None
        if name == "system_volume":
            return self._settings.system_volume is None
        if name == "language":
            return self._settings.language is None
        if name == "alert_volume":
            return self._settings.alert_volume is None
        if name == "alarm_volume":
            return self._settings.alarm_volume is None
        if name == "credentials":
            return self._credential_count is None
        return False

    async def _async_do_read(self, name: str) -> None:
        """Read ONE value over BLE (guarded), updating the snapshot on change.

        Skipped only when the lock is unreachable. Any held real-time listen is
        preempted so the read gets the connection, then it reconnects.
        """
        if not self.bluetooth_manager.state.reachable:
            return
        # Preempt any held real-time listen so this read gets the connection; the
        # real-time loop reconnects afterwards. (Earlier this skipped state/settings
        # whenever real-time was on — the actual cause of their staying 'unknown'.)
        self._preempt_listen()
        try:
            async with self._operation_lock:
                value = await self._async_read_one(name)
        except asyncio.CancelledError:
            raise
        except AqaraU200AuthenticationError as err:
            self._last_error_type = type(err).__name__
            self._entry.async_start_reauth(self.hass)
            return
        except Exception as err:  # noqa: BLE001 - transient BLE/cloud errors
            _LOGGER.debug("%s read failed (%s)", name, type(err).__name__)
            return
        if value is not None and self._apply_read(name, value):
            self.async_set_updated_data(
                self._build_snapshot(self.bluetooth_manager.state)
            )

    async def _async_read_one(self, name: str) -> object:
        """Dispatch a single named BLE read to the client boundary."""
        if name == "state":
            return await self.client.async_read_lock_status()
        if name == "battery":
            return await self.client.async_read_battery()
        if name == "door_type":
            return await self.client.async_read_door_type()
        if name == "assist_turn":
            return await self.client.async_read_assist_turn()
        if name == "auxiliary_locking":
            return await self.client.async_read_auxiliary_locking()
        if name == "auto_lockup_relock_delay":
            return await self.client.async_read_auto_lockup_delay()
        if name == "auto_lock_on_close_delay":
            return await self.client.async_read_auto_lock_time()
        if name == "verify_fail_time":
            return await self.client.async_read_verify_fail_time()
        if name == "alert_delay":
            return await self.client.async_read_alert_delay()
        if name == "system_volume":
            return await self.client.async_read_system_volume()
        if name == "language":
            return await self.client.async_read_language()
        if name == "alert_volume":
            return await self.client.async_read_alert_volume()
        if name == "alarm_volume":
            return await self.client.async_read_alarm_volume()
        if name == "credentials":
            return await self.client.async_read_user_table()
        return await self.client.async_read_pull_spring()

    @callback
    def _apply_read(self, name: str, value: object) -> bool:
        """Store a read value into local state; return whether it changed."""
        if name == "state":
            if value != self._is_locked:
                self._is_locked = value
                return True
            return False
        if name == "battery":
            if value != self._battery_percent:
                self._battery_percent = value
                return True
            return False
        if name == "credentials":  # list[UserCredential] -> count + per-type tally
            by_type: dict[str, int] = {}
            for cred in value:
                by_type[cred.type_name] = by_type.get(cred.type_name, 0) + 1
            new_by_type = tuple(sorted(by_type.items()))
            if len(value) != self._credential_count or (
                new_by_type != self._credentials_by_type
            ):
                self._credential_count = len(value)
                self._credentials_by_type = new_by_type
                return True
            return False
        if name == "door_type":
            new = replace(self._settings, door_type=value)
        elif name == "assist_turn":
            new = replace(self._settings, assist_turn=value)
        elif name == "auxiliary_locking":  # dict mask of the 4 aux toggles
            new = replace(self._settings, auxiliary_locking=value)
        elif name == "auto_lockup_relock_delay":  # seconds (0xd6)
            new = replace(self._settings, auto_lockup_relock_delay=value)
        elif name == "auto_lock_on_close_delay":  # seconds (0xae)
            new = replace(self._settings, auto_lock_on_close_delay=value)
        elif name == "verify_fail_time":  # seconds (0xb0, best-effort)
            new = replace(self._settings, verify_fail_time=value)
        elif name == "alert_delay":  # seconds (no_close_delay, front-panel gated)
            new = replace(self._settings, alert_delay=value)
        elif name == "system_volume":  # raw level byte (0xc3), own burst
            new = replace(self._settings, system_volume=value)
        elif name == "language":  # language code (0x68), own burst
            new = replace(self._settings, language=value)
        elif name == "alert_volume":  # alert-volume enum (0x1a blob), own burst
            new = replace(self._settings, alert_volume=value)
        elif name == "alarm_volume":  # alarm (siren) volume (0x84), own burst
            new = replace(self._settings, alarm_volume=value)
        else:  # pull_spring -> (enabled, retraction_seconds)
            new = replace(
                self._settings,
                pull_spring_enabled=value[0],
                pull_spring_retraction_s=value[1],
            )
        if new != self._settings:
            self._settings = new
            return True
        return False

    @callback
    def async_handle_bluetooth_state(self, state: AqaraU200BluetoothState) -> None:
        """Push a Home Assistant Bluetooth state change to entities."""
        self.async_set_updated_data(self._build_snapshot(state))

    @property
    def operation_in_progress(self) -> bool:
        """Return whether a Home Assistant action is currently executing."""
        return self._operation_in_progress

    async def async_lock(self) -> None:
        """Serialize and execute a lock request through the client boundary."""
        await self._async_run_operation("lock", self.client.async_lock)

    async def async_unlock(self) -> None:
        """Serialize and execute an unlock request through the client boundary."""
        await self._async_run_operation("unlock", self.client.async_unlock)

    async def async_set_alert_volume(self, level: int) -> None:
        """Serialize an alert-volume SET, then re-read it to confirm the real value."""
        await self._async_run_set_operation(
            "set_alert_volume",
            lambda: self.client.async_set_alert_volume(level),
            post_read="alert_volume",
        )

    async def async_set_alarm_volume(self, *, silent: bool) -> None:
        """Serialize an alarm-volume SET, then re-read it to confirm the real value."""
        await self._async_run_set_operation(
            "set_alarm_volume",
            lambda: self.client.async_set_alarm_volume(silent=silent),
            post_read="alarm_volume",
        )

    async def async_set_alert_delay(self, seconds: int) -> None:
        """Serialize an open-door alarm-delay SET ('Retraso de alerta')."""
        await self._async_run_set_operation(
            "set_alert_delay", lambda: self.client.async_set_alert_delay(seconds)
        )

    async def async_set_verify_fail_time(self, seconds: int) -> None:
        """Serialize a keypad-lockout-duration SET ('Bloqueo de verificación')."""
        await self._async_run_set_operation(
            "set_verify_fail_time", lambda: self.client.async_set_verify_fail_time(seconds)
        )

    async def async_set_auto_lockup_relock_delay(self, seconds: int) -> None:
        """Serialize a 'Re-bloqueo de seguridad' delay SET."""
        await self._async_run_set_operation(
            "set_auto_lockup_relock_delay",
            lambda: self.client.async_set_auto_lockup_relock_delay(seconds),
        )

    async def async_set_auto_lock_on_close_delay(self, seconds: int) -> None:
        """Serialize a 'Bloqueo automático al cerrar' delay SET."""
        await self._async_run_set_operation(
            "set_auto_lock_on_close_delay",
            lambda: self.client.async_set_auto_lock_on_close_delay(seconds),
        )

    async def async_enable_auxiliary_locking_on_close(self) -> None:
        """Serialize enabling 'Bloqueo automático al cerrar'.

        One-directional: no confirmed disable frame exists yet (see client.py).
        """
        await self._async_run_set_operation(
            "enable_auxiliary_locking_on_close",
            lambda: self.client.async_enable_auxiliary_locking_on_close(),
        )

    async def async_enable_auxiliary_locking_relock(self) -> None:
        """Serialize enabling 'Re-bloqueo de seguridad'.

        One-directional: no confirmed disable frame exists yet (see client.py).
        """
        await self._async_run_set_operation(
            "enable_auxiliary_locking_relock",
            lambda: self.client.async_enable_auxiliary_locking_relock(),
        )

    async def async_set_assist_turn(self, enabled: bool) -> None:
        """Serialize a turn-assist ('giro asistido') SET, then re-read to confirm."""
        await self._async_run_set_operation(
            "set_assist_turn",
            lambda: self.client.async_set_assist_turn(enabled=enabled),
            post_read="assist_turn",
        )

    async def async_set_auxiliary_close_to_lock(self, enabled: bool) -> None:
        """Set 'Bloqueo automático al cerrar' (read-modify-write, preserve others)."""
        await self._async_set_auxiliary_toggle("close_to_lock", enabled)

    async def async_set_auxiliary_resume_lock(self, enabled: bool) -> None:
        """Set 'Re-bloqueo de seguridad' (read-modify-write, preserve others)."""
        await self._async_set_auxiliary_toggle("resume_lock", enabled)

    async def _async_set_auxiliary_toggle(self, toggle: str, enabled: bool) -> None:
        """Flip one auxiliary-locking toggle, preserving the other three.

        The library's writer sets the FULL 4-toggle mask (omitted toggles go OFF),
        so this reads the cached mask (all-False if never read), flips only
        ``toggle``, and writes the complete state — then re-reads to confirm.
        """
        cached = self._settings.auxiliary_locking or {}
        mask = {name: bool(cached.get(name, False)) for name in _AUXILIARY_TOGGLES}
        mask[toggle] = enabled
        await self._async_run_set_operation(
            f"set_auxiliary_{toggle}",
            lambda: self.client.async_set_auxiliary_locking(**mask),
            post_read="auxiliary_locking",
        )

    async def async_change_language(self, language: str) -> None:
        """Change the lock's spoken-prompt language (cloud voice-pack OTA, ~10 min).

        The lock only ACKs a language change while the keypad reports presence
        within a short window after the OTA manifest opens. That press is
        external and physical — neither this integration nor the library can
        make it — so we announce the transfer on the HA bus
        (``aqara_u200_keypad_press_required``) and raise a persistent
        notification BEFORE starting: a fingerbot automation (see the bundled
        blueprint) presses the keypad during the window, and a person can press
        it by hand as the fallback. A single press anywhere in the window
        authorises the whole transfer. The re-read afterwards updates the shown
        language once the new pack is applied.
        """
        notification_id = f"{DOMAIN}_keypad_{self._entry.entry_id}"
        self.hass.bus.async_fire(
            EVENT_KEYPAD_PRESS_REQUIRED,
            {
                "entry_id": self._entry.entry_id,
                "language": language,
                "window_seconds": LANGUAGE_PRESENCE_WINDOW_SECONDS,
            },
        )
        persistent_notification.async_create(
            self.hass,
            (
                f"Cambiando el idioma del Aqara U200 a «{language}». Pulsa el "
                f"teclado en los próximos {LANGUAGE_PRESENCE_WINDOW_SECONDS} s "
                "para autorizar el cambio (o deja que lo haga tu automatización "
                "del pulsador). La transferencia tarda unos 10 minutos."
            ),
            title="Aqara U200 — pulsa el teclado",
            notification_id=notification_id,
        )
        try:
            await self._async_run_set_operation(
                f"change_language:{language}",
                lambda: self.client.async_change_language(language),
                post_read="language",
            )
        finally:
            persistent_notification.async_dismiss(self.hass, notification_id)

    async def async_add_visitor_password(self, pin: str, group_id: int = 1) -> None:
        """Serialize a visitor-password enrol over BLE (offline-capable).

        Credential writes are fronted by the sleeping keypad panel, so this
        ensures the keypad is awake first (``_async_ensure_presence``) and re-reads
        the credential table afterwards so the count updates immediately.
        """
        await self._async_run_set_operation(
            f"add_visitor_password:group{group_id}",
            lambda: self.client.async_add_visitor_password(pin, group_id),
            require_presence="añadir una contraseña",
            post_read="credentials",
        )

    async def async_delete_user(self, user_id: int) -> None:
        """Serialize a credential delete over BLE (offline-capable).

        ``user_id`` is the lock's full id (as the credentials sensor / cloud
        report it). Like the add, the keypad must be awake — this ensures presence
        first, then re-reads the credential table so the count drops immediately.
        A delete sent with the keypad asleep silently no-ops (confirmed live), so
        presence is enforced rather than hoped for.
        """
        await self._async_run_set_operation(
            f"delete_user:{user_id}",
            lambda: self.client.async_delete_user(user_id),
            require_presence="borrar una credencial",
            post_read="credentials",
        )

    async def async_enrol_credential(
        self, user_group_id: int, kind: str = "finger"
    ) -> None:
        """Drive a fingerprint/NFC enrol (experimental, interactive/physical).

        Ensures the keypad is awake, then holds one BLE session while the library
        decodes the lock's enrol report loop, firing ``aqara_u200_enrol_progress``
        on the HA bus for each report so a card/automation can show "present finger
        N" and the outcome. Re-reads the credential table afterwards. Raises on a
        failed/timed-out enrol.

        The person must physically present the finger (several times) or tap the
        card at the front-panel sensor. The library driver is not yet live-verified.
        """
        self._preempt_listen()
        async with self._operation_lock:
            state = self.bluetooth_manager.state
            if not state.reachable:
                raise AqaraU200BluetoothUnavailableError(
                    "Aqara U200 is not reachable through a connectable Bluetooth adapter"
                )
            self._operation_in_progress = True
            self._last_operation = f"enrol_credential:{kind}"
            self._last_error_type = None
            self.async_set_updated_data(self._build_snapshot(state))

            def _on_report(report: object) -> None:
                self.hass.bus.async_fire(
                    EVENT_ENROL_PROGRESS,
                    {
                        "entry_id": self._entry.entry_id,
                        "kind": getattr(report, "kind", None),
                        "status": getattr(report, "status", None),
                        "press_count": getattr(report, "press_count", None),
                        "user_group_id": getattr(report, "user_group_id", None),
                        "credential_id": getattr(report, "credential_id", None),
                        "credential_type": getattr(report, "credential_type", None),
                    },
                )

            try:
                await self._async_ensure_presence(
                    "enrolar una credencial", window=DATA_PRESENCE_WINDOW_SECONDS
                )
                result = await self.client.async_enrol_credential(
                    user_group_id, kind, on_report=_on_report,
                    timeout=ENROL_TIMEOUT_SECONDS,
                )
                if result is None or getattr(result, "kind", None) != "success":
                    reason = getattr(result, "kind", "no_completion")
                    raise AqaraU200OperationError(
                        f"Aqara U200 enrol did not complete ({reason})"
                    )
                credentials = await self.client.async_read_user_table()
                if credentials is not None:
                    self._apply_read("credentials", credentials)
            except AqaraU200AuthenticationError as err:
                self._last_error_type = type(err).__name__
                self._entry.async_start_reauth(self.hass)
                raise
            except AqaraU200Error as err:
                self._last_error_type = type(err).__name__
                raise
            except Exception as err:
                self._last_error_type = type(err).__name__
                raise AqaraU200OperationError("Aqara U200 enrol failed") from err
            finally:
                self._operation_in_progress = False
                self.async_set_updated_data(
                    self._build_snapshot(self.bluetooth_manager.state)
                )

    def _keypad_wake_switch(self) -> str | None:
        """Return the configured keypad-wake switch entity id, or None."""
        switch = self._entry.options.get(CONF_KEYPAD_WAKE_SWITCH, "")
        return switch or None

    async def _async_request_keypad_press(
        self, *, reason: str, window: float, text: str
    ) -> str:
        """Ask for a keypad press: fire the event, press the wake switch, notify.

        Fires ``aqara_u200_keypad_press_required`` (the bundled fingerbot blueprint
        listens for it), turns on a configured wake switch directly if one is set,
        and raises a persistent notification for the human fallback. Returns the
        notification id so the caller dismisses it when done.
        """
        self.hass.bus.async_fire(
            EVENT_KEYPAD_PRESS_REQUIRED,
            {
                "entry_id": self._entry.entry_id,
                "reason": reason,
                "window_seconds": int(window),
            },
        )
        switch = self._keypad_wake_switch()
        if switch is not None:
            try:
                await self.hass.services.async_call(
                    "switch", "turn_on", {"entity_id": switch}, blocking=False
                )
            except Exception as err:  # noqa: BLE001 - best-effort auto-wake
                _LOGGER.debug(
                    "keypad wake switch %s failed (%s)", switch, type(err).__name__
                )
        notification_id = f"{DOMAIN}_keypad_{self._entry.entry_id}"
        persistent_notification.async_create(
            self.hass,
            text,
            title="Aqara U200 — pulsa el teclado",
            notification_id=notification_id,
        )
        return notification_id

    async def _async_ensure_presence(
        self, reason: str, *, window: float = DATA_PRESENCE_WINDOW_SECONDS
    ) -> None:
        """Make the front keypad panel awake for a presence-gated op, or raise.

        Least-imposition ladder: (0) if the keypad already reports present, return
        silently — no prompt; (1/2) otherwise ask (event + fingerbot switch +
        notification) and poll ``read_front_connection`` until it wakes; (3) if the
        window elapses still asleep, raise :class:`AqaraU200PresenceRequiredError`
        rather than letting the write silently no-op. Runs inside the operation
        lock (the client reads open their own short BLE sessions).
        """
        if await self.client.async_read_front_connection() is True:
            return
        text = (
            f"El Aqara U200 necesita el teclado despierto para {reason}. Pulsa una "
            f"tecla en los próximos {int(window)} s (o deja que lo haga tu "
            "automatización del pulsador)."
        )
        notification_id = await self._async_request_keypad_press(
            reason=reason, window=window, text=text
        )
        try:
            attempts = max(1, int(window / PRESENCE_POLL_SECONDS))
            for _ in range(attempts):
                await asyncio.sleep(PRESENCE_POLL_SECONDS)
                if await self.client.async_read_front_connection() is True:
                    return
            raise AqaraU200PresenceRequiredError(
                f"Aqara U200 {reason}: the keypad stayed asleep — "
                "press a key on the keypad and try again"
            )
        finally:
            persistent_notification.async_dismiss(self.hass, notification_id)

    async def _async_run_set_operation(
        self,
        operation: str,
        action: Callable[[], Awaitable[None]],
        *,
        require_presence: str | None = None,
        presence_window: float = DATA_PRESENCE_WINDOW_SECONDS,
        post_read: str | None = None,
    ) -> None:
        """Run one settings-write operation, then re-read to confirm.

        Unlike ``_async_run_operation`` (lock/unlock), a SET write has no bolt
        position to observe — it confirms itself by re-reading the value it
        touched (``post_read`` is the individual read name, e.g. ``alert_volume``
        for a volume SET, ``credentials`` for a credential add/delete), so the
        entity ends up showing what the lock actually reports now, not an
        optimistic guess of what the write did. ``post_read=None`` skips the
        re-read (used by the timer/enable SETs, whose own value has no re-read to
        reveal here — the batched "config" read they used to fire never touched
        their field anyway).

        ``require_presence`` (a human-readable reason) gates the write on the front
        keypad panel being awake — ensured before ``action`` runs, and raised as
        :class:`AqaraU200PresenceRequiredError` if it never wakes.
        """
        self._preempt_listen()
        async with self._operation_lock:
            state = self.bluetooth_manager.state
            if not state.reachable:
                raise AqaraU200BluetoothUnavailableError(
                    "Aqara U200 is not reachable through a connectable Bluetooth adapter"
                )

            self._operation_in_progress = True
            self._last_operation = operation
            self._last_error_type = None
            self.async_set_updated_data(self._build_snapshot(state))

            try:
                if require_presence is not None:
                    await self._async_ensure_presence(
                        require_presence, window=presence_window
                    )
                await action()
                if post_read is not None:
                    value = await self._async_read_one(post_read)
                    if value is not None:
                        self._apply_read(post_read, value)
            except AqaraU200AuthenticationError as err:
                self._last_error_type = type(err).__name__
                self._entry.async_start_reauth(self.hass)
                raise
            except AqaraU200Error as err:
                self._last_error_type = type(err).__name__
                raise
            except Exception as err:
                self._last_error_type = type(err).__name__
                raise AqaraU200OperationError(f"Aqara U200 {operation} failed") from err
            finally:
                self._operation_in_progress = False
                self.async_set_updated_data(
                    self._build_snapshot(self.bluetooth_manager.state)
                )

    async def _async_run_operation(
        self,
        operation: str,
        action: Callable[[], Awaitable[bool | None]],
    ) -> None:
        """Run one HA operation at a time for this config entry."""
        # If a real-time listen holds the connection, preempt it so this actuation
        # takes the BLE connection without waiting.
        self._preempt_listen()
        async with self._operation_lock:
            state = self.bluetooth_manager.state
            if not state.reachable:
                raise AqaraU200BluetoothUnavailableError(
                    "Aqara U200 is not reachable through a connectable Bluetooth adapter"
                )

            self._operation_in_progress = True
            self._last_operation = operation
            self._last_error_type = None
            self.async_set_updated_data(self._build_snapshot(state))

            try:
                observed = await action()
                # Prefer the real bolt position read from the lock (ff62 report);
                # fall back to the optimistic commanded position if none arrived.
                self._is_locked = observed if observed is not None else operation == "lock"
            except AqaraU200AuthenticationError as err:
                self._last_error_type = type(err).__name__
                self._entry.async_start_reauth(self.hass)
                raise
            except AqaraU200Error as err:
                self._last_error_type = type(err).__name__
                raise
            except Exception as err:
                self._last_error_type = type(err).__name__
                raise AqaraU200OperationError(
                    f"Aqara U200 {operation} operation failed"
                ) from err
            finally:
                self._operation_in_progress = False
                self.async_set_updated_data(
                    self._build_snapshot(self.bluetooth_manager.state)
                )

    def _build_snapshot(
        self, bluetooth_state: AqaraU200BluetoothState
    ) -> AqaraU200RuntimeSnapshot:
        """Build a sanitized immutable snapshot."""
        return AqaraU200RuntimeSnapshot(
            reachable=bluetooth_state.reachable,
            last_seen=bluetooth_state.last_seen,
            rssi=bluetooth_state.rssi,
            control_enabled=self.client.control_enabled,
            operation_in_progress=self._operation_in_progress,
            last_operation=self._last_operation,
            last_error_type=self._last_error_type,
            is_locked=self._is_locked,
            battery_percent=self._battery_percent,
            door_type=self._settings.door_type,
            assist_turn=self._settings.assist_turn,
            pull_spring_enabled=self._settings.pull_spring_enabled,
            pull_spring_retraction_s=self._settings.pull_spring_retraction_s,
            auxiliary_locking=self._settings.auxiliary_locking,
            system_volume=self._settings.system_volume,
            language=self._settings.language,
            alert_volume=self._settings.alert_volume,
            alarm_volume=self._settings.alarm_volume,
            verify_fail_time=self._settings.verify_fail_time,
            auto_lockup_relock_delay=self._settings.auto_lockup_relock_delay,
            auto_lock_on_close_delay=self._settings.auto_lock_on_close_delay,
            alert_delay=self._settings.alert_delay,
            credential_count=self._credential_count,
            credentials_by_type=self._credentials_by_type,
        )
