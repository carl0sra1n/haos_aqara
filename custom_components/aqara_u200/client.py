"""Protocol-independent client boundary and real Aqara U200 adapter."""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any, Protocol

from aqara_ble import (
    CloudAuthManager,
    CloudServiceError,
    FlowPhase,
    LockEvent,
    LockOperation,
    LockOperationWrite,
    OperationInProgressError,
    U200ClientError,
    UserCredential,
    build_set_alarm_volume,
    build_set_alert_volume,
    build_set_assist_turn,
    build_set_auto_lock_on_close_delay_time,
    build_set_auto_lockup_delay_time,
    build_set_auxiliary_locking,
    build_set_auxiliary_locking_on_close_enabled,
    build_set_auxiliary_locking_relock_enabled,
    build_set_verify_fail_time,
)
from aqara_ble import (
    LockSettings as ProtocolLockSettings,
)
from aqara_ble import (
    U200Client as ProtocolU200Client,
)
from aqara_ble.kdf import REGION_BASE_URLS
from bleak.exc import BleakError
from bleak_retry_connector import (
    BleakClientWithServiceCache,
    BleakConnectionError,
    establish_connection,
)
from homeassistant.const import CONF_PASSWORD
from homeassistant.core import HomeAssistant

from .bluetooth import AqaraU200BluetoothManager
from .const import (
    BLE_READ_ATTEMPTS,
    BLE_READ_GAP_SECONDS,
    CONF_ACCOUNT,
    CONF_DISTRICT,
    CONF_REGION,
    DEFAULT_DISTRICT,
    DEFAULT_REGION,
    US_APP_SERVER,
)
from .exceptions import (
    AqaraU200AuthenticationError,
    AqaraU200BluetoothUnavailableError,
    AqaraU200OperationError,
)
from .u50 import (
    U50GattClient,
    decode_u50_battery_frame,
    extract_u50_observed_locked,
    fix_u50_realtime_event,
    is_u50_services,
    operate_u50_fast,
)

_LOGGER = logging.getLogger(__name__)
_CONNECTION_NAME = "Aqara U200"
_DISCONNECT_TIMEOUT = 10
#: Seconds to keep the session open after an actuation to read the lock's real
#: bolt position from the ff62 report channel.
_STATE_LISTEN_SECONDS = 3.0

AUTH_CONFIG_KEYS = (
    CONF_ACCOUNT,
    CONF_PASSWORD,
)


@dataclass(frozen=True)
class LockSettings:
    """Static feature settings read over BLE (feature 032). None = not read yet."""

    door_type: str | None = None
    assist_turn: bool | None = None
    pull_spring_enabled: bool | None = None
    pull_spring_retraction_s: int | None = None
    #: Auxiliary-locking toggle mask read over BLE (feature 002-switch). Keys:
    #: touch_to_lock, close_to_lock, resume_lock, any_unlock_lock. None until read.
    auxiliary_locking: dict[str, bool] | None = None
    #: Configuration settings read in one burst (feature 002). alert_volume is a
    #: confirmed enum ('high'/'medium'/'low'/'silent'); system_volume is a raw level
    #: byte, language a code ('es' confirmed), alarm_volume the raw value hex.
    system_volume: int | None = None
    language: str | None = None
    alert_volume: str | None = None
    alarm_volume: str | None = None
    #: Timer settings read over BLE (feature 004-number; None until read).
    #: verify_fail_time (keypad-lockout, 0xb0) is best-effort (INFERRED decoder);
    #: the two auto-lock delays (0xd6/0xae) are PROVEN.
    verify_fail_time: int | None = None
    auto_lockup_relock_delay: int | None = None
    auto_lock_on_close_delay: int | None = None
    #: Alert delay ('Retraso de alerta' / no_close_delay) read over BLE, in
    #: seconds (feature 005-number; None until read). Front-panel gated: only
    #: readable while the keypad alarm subsystem is awake.
    alert_delay: int | None = None


async def _read_battery_pct(
    client: ProtocolU200Client, *, is_u50: bool = False
) -> int | None:
    if is_u50:
        results = await client.read_burst(["4f014f"])
        if results and results[0][1]:
            pct = decode_u50_battery_frame(bytes.fromhex(results[0][1]))
            if pct is not None:
                return pct
    return (await client.battery()).battery_percent


async def _read_alert_delay(client: ProtocolU200Client) -> int | None:
    info = await client.read_unlock_alarm_info()
    return info["no_close_delay"] if info is not None else None


async def _read_locked(client: ProtocolU200Client) -> bool | None:
    return (await client.read_lock_status()).locked


class AqaraU200Client(Protocol):
    """Contract consumed by the Home Assistant runtime.

    Real protocol/session/KDF details stay behind an adapter implementing this
    contract. Entities must never depend directly on aqara-ble internals.
    """

    @property
    def control_enabled(self) -> bool:
        """Return whether real lock control is safe and enabled."""
        ...

    @property
    def offline_enabled(self) -> bool:
        """Return whether the offline (cloud-cut) session is active."""
        ...

    async def async_enable_offline(self) -> bool:
        """Fetch the LTMK once and switch to offline sessions; False on failure."""
        ...

    async def async_read_user_table(self) -> list[UserCredential] | None:
        """Read the user/credential table over BLE; None if unavailable."""
        ...

    async def async_add_visitor_password(self, pin: str, group_id: int = 1) -> str | None:
        """Enrol a visitor PIN over BLE; return the lock's reply hex or None."""
        ...

    async def async_delete_user(self, user_id: int) -> str | None:
        """Delete a user + all their credentials over BLE; reply hex or None."""
        ...

    async def async_read_front_connection(self) -> bool | None:
        """Read whether the front keypad panel is awake (True/False), None if unreadable."""
        ...

    async def async_enrol_credential(
        self,
        user_group_id: int,
        kind: str,
        *,
        on_report: Callable[[object], None] | None = None,
        timeout: float = 60.0,
    ) -> object | None:
        """Drive a fingerprint/NFC enrol over BLE; return the terminal report or None."""
        ...

    async def async_lock(self) -> bool | None:
        """Lock the device; return the real bolt position if observed."""
        ...

    async def async_unlock(self) -> bool | None:
        """Unlock the device; return the real bolt position if observed."""
        ...

    async def async_read_state(self, listen_after: float) -> bool | None:
        """Read the real bolt position over BLE without actuating."""
        ...

    async def async_listen_realtime(
        self, on_state: Callable[[bool], None], seconds: float
    ) -> None:
        """Hold a low-power session open, streaming real-time state changes."""
        ...

    async def async_read_battery(self) -> int | None:
        """Read the battery percentage over BLE; None if unavailable."""
        ...

    async def async_read_lock_status(self) -> bool | None:
        """Read the real bolt position on demand over BLE (True locked / None)."""
        ...

    async def async_read_door_type(self) -> str | None:
        """Read the door-lock type over BLE ('eu'/'uk'/'us'); None if unavailable."""
        ...

    async def async_read_assist_turn(self) -> bool | None:
        """Read whether turn-assist is enabled over BLE; None if unavailable."""
        ...

    async def async_read_pull_spring(self) -> tuple[bool, int] | None:
        """Read the pull-spring setting over BLE → (enabled, retraction_s) or None."""
        ...

    async def async_read_auxiliary_locking(self) -> dict[str, bool] | None:
        """Read the auxiliary-locking toggle mask over BLE; None if unavailable.

        Keys: ``touch_to_lock``, ``close_to_lock``, ``resume_lock``,
        ``any_unlock_lock``.
        """
        ...

    async def async_read_settings(self) -> ProtocolLockSettings | None:
        """Read volume/language/alert/alarm over BLE in one burst; None if unavailable."""
        ...

    async def async_read_system_volume(self) -> int | None:
        """Read the system-volume level over BLE (0xc3), in its own burst; None if unavailable."""
        ...

    async def async_read_language(self) -> str | None:
        """Read the spoken-prompt language code over BLE (0x68), in its own burst; None if unavailable."""
        ...

    async def async_read_alarm_volume(self) -> str | None:
        """Read the alarm (siren) volume over BLE (0x84), in its own burst; None if unavailable."""
        ...

    async def async_read_alert_volume(self) -> str | None:
        """Read the alert volume over BLE (0x1a blob), in its own burst; None if unavailable."""
        ...

    async def async_read_auto_lockup_delay(self) -> int | None:
        """Read the 'Re-bloqueo de seguridad' delay (seconds, 0xd6); None if unavailable."""
        ...

    async def async_read_auto_lock_time(self) -> int | None:
        """Read the 'Bloqueo automático al cerrar' delay (seconds, 0xae); None if unavailable."""
        ...

    async def async_read_verify_fail_time(self) -> int | None:
        """Read the keypad-lockout duration (seconds, 0xb0); None if unavailable.

        Best-effort: the read-side decoder is INFERRED, not yet live-confirmed, so
        this may return ``None`` on every attempt until verified.
        """
        ...

    async def async_read_alert_delay(self) -> int | None:
        """Read the alert delay ('Retraso de alerta', seconds); None if unavailable.

        Front-panel gated: the alarm struct is only readable while the keypad
        alarm subsystem is awake, so this returns ``None`` while it sleeps.
        """
        ...

    async def async_set_assist_turn(self, *, enabled: bool) -> None:
        """Set turn-assist ('giro asistido') on/off over BLE; raises if unacked."""
        ...

    async def async_set_auxiliary_locking(
        self,
        *,
        touch_to_lock: bool,
        close_to_lock: bool,
        resume_lock: bool,
        any_unlock_lock: bool,
    ) -> None:
        """Write the FULL 4-toggle auxiliary-locking mask over BLE; raises if unacked.

        Omitted toggles are turned OFF, so callers must pass the complete desired
        state (read-modify-write is the coordinator's job).
        """
        ...

    async def async_set_alert_volume(self, level: int) -> None:
        """Set the alert-volume level over BLE (1=Alto..4=Silencio); raises if unacked."""
        ...

    async def async_set_alarm_volume(self, *, silent: bool) -> None:
        """Set the alarm (siren) volume over BLE; raises if unacked."""
        ...

    async def async_set_alert_delay(self, seconds: int) -> None:
        """Set the open-door alarm delay ('Retraso de alerta') over BLE; raises if unacked."""
        ...

    async def async_set_verify_fail_time(self, seconds: int) -> None:
        """Set the keypad-lockout duration ('Bloqueo de verificación') over BLE; raises if unacked."""
        ...

    async def async_set_auto_lockup_relock_delay(self, seconds: int) -> None:
        """Set the 'Re-bloqueo de seguridad' auto re-lock delay over BLE; raises if unacked."""
        ...

    async def async_set_auto_lock_on_close_delay(self, seconds: int) -> None:
        """Set the 'Bloqueo automático al cerrar' delay over BLE; raises if unacked."""
        ...

    async def async_enable_auxiliary_locking_on_close(self) -> None:
        """Enable 'Bloqueo automático al cerrar' over BLE; raises if unacked.

        Only the ENABLE frame has been captured live — there is no confirmed
        disable frame yet, so this is one-directional (see aqara_ble.lock_ops).
        """
        ...

    async def async_enable_auxiliary_locking_relock(self) -> None:
        """Enable 'Re-bloqueo de seguridad' over BLE; raises if unacked.

        Only the ENABLE frame has been captured live — there is no confirmed
        disable frame yet, so this is one-directional (see aqara_ble.lock_ops).
        """
        ...

    async def async_change_language(self, language: str) -> None:
        """Change the spoken-prompt language via the cloud voice-pack OTA (long).

        Requires a physical keypad-presence press during the transfer; the
        coordinator arranges the press (event + notification). Raises if the OTA
        is not acknowledged.
        """
        ...


def configure_aqara_cloud_urls() -> None:
    """Replace aqara-ble's non-working US endpoint placeholder with aiot-rpc-usa."""
    if REGION_BASE_URLS.get("US", "").startswith("https://rpc-us.aqara.com"):
        REGION_BASE_URLS["US"] = US_APP_SERVER


configure_aqara_cloud_urls()


def _resolve_device_id_sync(auth: CloudAuthManager, mac: str | None) -> str:
    try:
        return auth.resolve_device_id(mac=mac)
    except U200ClientError:
        devices = auth.list_devices()
        lock_ids = [
            str(d["deviceId"])
            for d in devices
            if d.get("deviceId")
            and "lock" in str(d.get("model") or "").lower()
        ]
        if len(lock_ids) == 1:
            return lock_ids[0]
        raise


def build_cloud_auth(config: Mapping[str, Any]) -> CloudAuthManager:
    """Build library-owned cloud auth from Home Assistant config-entry data.

    Aqara separates cloud region (for example EU) from the account's actual
    country/district. New entries persist the district explicitly; old entries
    keep the historical ES fallback for backward compatibility.
    """
    configure_aqara_cloud_urls()
    return CloudAuthManager(
        account=config[CONF_ACCOUNT],
        password=config[CONF_PASSWORD],
        region=config.get(CONF_REGION, DEFAULT_REGION),
        district=config.get(CONF_DISTRICT, DEFAULT_DISTRICT),
    )


def parse_ltmk(value: str) -> bytes:
    """Parse a user-supplied LTMK hex string into 32 bytes.

    Accepts optional whitespace/`0x`/colons. Raises ``ValueError`` if it is not
    exactly 32 bytes of hex — used by the local setup path to validate input.
    """
    cleaned = value.strip().lower().removeprefix("0x").replace(":", "").replace(" ", "")
    raw = bytes.fromhex(cleaned)  # raises ValueError on non-hex
    if len(raw) != 32:
        raise ValueError(f"LTMK must be 32 bytes (64 hex chars), got {len(raw)}")
    return raw


def is_invalid_auth_error(err: BaseException) -> bool:
    """Return whether an exception chain contains Aqara invalid-auth code 810."""
    current: BaseException | None = err
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, CloudServiceError) and current.is_code(810):
            return True
        current = current.__cause__ or current.__context__
    return False


async def async_validate_cloud_auth(
    hass: HomeAssistant, config: Mapping[str, Any]
) -> None:
    """Validate credentials without blocking Home Assistant's event loop."""
    auth = build_cloud_auth(config)
    await hass.async_add_executor_job(auth.build_signer)


async def async_resolve_device_id(
    hass: HomeAssistant, config: Mapping[str, Any], *, mac: str | None = None
) -> str:
    """Resolve the lock's device id from the account (off the event loop).

    Lets the config flow avoid asking the user for a device id: it lists the
    account's devices and, when there is more than one, matches ``mac``.
    """
    auth = build_cloud_auth(config)
    return await hass.async_add_executor_job(_resolve_device_id_sync, auth, mac)


async def async_fetch_ltmk(
    hass: HomeAssistant, config: Mapping[str, Any], device_id: str
) -> bytes:
    """Fetch the account LTMK once from the cloud (cloud-cutter setup path).

    Runs off the event loop. Returns the 32-byte key so the entry can operate
    fully local afterwards. Raises on auth/network failure.
    """
    auth = build_cloud_auth(config)
    return await hass.async_add_executor_job(auth.fetch_ltmk, device_id)


class AqaraU200BleClientAdapter:
    """Adapt HA-managed Bluetooth connections to ``aqara-ble``."""

    def __init__(
        self,
        hass: HomeAssistant,
        bluetooth_manager: AqaraU200BluetoothManager,
        auth: CloudAuthManager | None,
        device_id: str,
        region: str,
        ltmk: bytes | None = None,
        *,
        is_u50: bool = False,
    ) -> None:
        """Initialize an adapter for one config entry.

        ``auth`` is the cloud credential manager, or ``None`` in the pure-local
        setup (no Aqara account). ``ltmk`` seeds the offline session master key:
        when provided (local / cloud-cutter setup) BLE sessions derive locally
        from the start; when ``None`` the adapter uses the cloud path until
        ``async_enable_offline()`` fetches the key (opt-in). ``auth=None`` and
        ``ltmk=None`` together is invalid — the caller must supply at least one.
        """
        if auth is None and ltmk is None:
            raise ValueError("adapter needs cloud auth or a local LTMK")
        self._hass = hass
        self._bluetooth_manager = bluetooth_manager
        self._auth = auth
        self._device_id = device_id
        self._region = region
        self._ltmk: bytes | None = ltmk
        self._detected_u50 = is_u50
        configure_aqara_cloud_urls()

    def _create_protocol_client(
        self,
        bleak_client: BleakClientWithServiceCache,
        *,
        require_cloud_auth: bool = False,
    ) -> tuple[ProtocolU200Client, U50GattClient | None]:
        """Wrap U50 GATT characteristics when FFA0 is present without FCB9."""
        if is_u50_services(bleak_client):
            self._detected_u50 = True
            u50_gatt = U50GattClient(bleak_client)
            gatt_client: Any = u50_gatt
        else:
            u50_gatt = None
            gatt_client = bleak_client
        auth = self._auth if require_cloud_auth or self._ltmk is None else None
        protocol_client = ProtocolU200Client.from_gatt(
            auth=auth,
            gatt_client=gatt_client,
            device_id=self._device_id,
            region=self._region,
            ltmk=self._ltmk,
        )
        return protocol_client, u50_gatt

    @property
    def control_enabled(self) -> bool:
        """Confirmed lock and unlock operations are enabled."""
        return True

    @property
    def is_u50(self) -> bool:
        """Return whether the connected or configured lock is an Aqara U50."""
        return self._detected_u50

    @property
    def offline_enabled(self) -> bool:
        """Return whether the offline (cloud-cut) session is active."""
        return self._ltmk is not None

    async def async_enable_offline(self) -> bool:
        """Fetch the LTMK from the cloud once and switch to offline sessions.

        Best-effort: on any failure the adapter stays on the cloud path (returns
        ``False``) so enabling offline can never break control. The key is kept
        only in memory (never persisted).
        """
        if self._ltmk is not None:
            return True  # already offline (local / cloud-cutter setup seeded it)
        if self._auth is None:
            return False  # no cloud auth to fetch the key with
        try:
            ltmk = await self._hass.async_add_executor_job(
                self._auth.fetch_ltmk, self._device_id
            )
        except Exception as err:  # noqa: BLE001 - fall back to cloud on any failure
            _LOGGER.warning(
                "Offline mode: LTMK fetch failed (%s); staying on the cloud path",
                type(err).__name__,
            )
            return False
        self._ltmk = ltmk
        _LOGGER.info(
            "Offline mode enabled: BLE sessions derive locally (no per-operation cloud call)"
        )
        return True

    async def async_read_user_table(self) -> list[UserCredential] | None:
        """Read the user/credential table over BLE (MIOT SYNC_USER_ID, 0x1f).

        Returns the credential rows (type/user id/index/created-at — the lock
        never returns PIN plaintext), or ``None`` if the table could not be read
        (e.g. the front panel was asleep, which yields an empty reassembly).
        """
        creds = await self._async_read_retry(
            lambda c: c.read_user_table(), is_useful=lambda value: bool(value)
        )
        return creds or None

    async def async_add_visitor_password(self, pin: str, group_id: int = 1) -> str | None:
        """Enrol a visitor PIN over BLE (offline-capable).

        Opens one session and sends the USER-family enrol frame via the library's
        ``add_visitor_password``. Returns the lock's reply hex (a non-empty reply
        with status ``0x00`` means success; the reply may be ``None`` even when the
        write lands, since the lock's state events share the notify channel). The
        credential store lives in the sleeping front panel, so it must be awake.
        """
        return await self._async_one_read(
            lambda c: c.add_visitor_password(pin, group_id)
        )

    async def async_delete_user(self, user_id: int) -> str | None:
        """Delete a user + all their credentials over BLE (offline-capable).

        Sends the USER-family ``DEL_USER`` frame (``delete_user``); ``user_id`` is
        the lock's full 32-bit id (as ``read_user_table`` / the cloud report it).
        Returns the lock's reply hex, which is often ``None`` even on success (the
        reply is not opcode-correlated — verify by re-reading the table). Like the
        add, the credential store is fronted by the sleeping keypad panel, so it
        must be awake — a delete sent asleep silently no-ops (confirmed live).
        """
        return await self._async_one_read(lambda c: c.delete_user(user_id))

    async def async_read_front_connection(self) -> bool | None:
        """Read whether the front keypad panel is awake (GET_FRONT_CONNECTION 0xdd).

        Returns ``True`` (present/awake), ``False`` (asleep), or ``None`` if the
        lock didn't answer. Served by the always-on back panel, so it reads with
        the keypad asleep — this is what lets the coordinator confirm a wake before
        running a presence-gated op instead of firing blindly.
        """
        return await self._async_one_read(lambda c: c.read_front_connection())

    async def async_lock(self) -> bool | None:
        """Run one confirmed lock operation without actuation retries."""
        return await self._async_operate("lock")

    async def async_unlock(self) -> bool | None:
        """Run one confirmed unlock operation without actuation retries."""
        return await self._async_operate("unlock")

    async def async_read_state(self, listen_after: float) -> bool | None:
        """Non-actuating: open a session and read the real ff62 bolt position.

        Sends only the read-only keepalive and listens ``listen_after`` seconds
        for a spontaneous ff62 report (a change made from anywhere). Returns the
        observed position, or None if nothing was pushed in the window.
        """
        return await self._async_operate("listen", listen_after=listen_after)

    async def async_listen_realtime(
        self, on_event: Callable[[LockEvent], None], seconds: float
    ) -> None:
        """Hold ONE low-power session open, streaming real ff62 events.

        Connects once, requests low-power connection parameters, and keeps the
        session open up to ``seconds`` — firing ``on_event(LockEvent)`` in real
        time for every ff62 report (any source: Matter/key/keypad/manual), which
        carries lock/unlock, source, pushed battery and timestamp. The underlying
        session sends periodic keepalives so the lock keeps pushing past ~30 s.
        Returns when the window ends or the connection drops; raises on auth/BLE
        errors. Cancel the awaiting task to release the connection.
        """
        ble_device = self._bluetooth_manager.async_get_ble_device()
        if ble_device is None:
            raise AqaraU200BluetoothUnavailableError(
                "Aqara U200 is not reachable through Home Assistant Bluetooth"
            )
        bleak_client: BleakClientWithServiceCache | None = None
        try:
            bleak_client = await establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                _CONNECTION_NAME,
                ble_device_callback=lambda: (
                    self._bluetooth_manager.async_get_ble_device() or ble_device
                ),
            )
            protocol_client, u50_gatt = self._create_protocol_client(bleak_client)
            event_callback = (
                (lambda event: on_event(fix_u50_realtime_event(event)))
                if u50_gatt is not None
                else on_event
            )
            await protocol_client.listen(seconds, on_event=event_callback, low_power=True)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            if is_invalid_auth_error(err) or (
                isinstance(err, U200ClientError) and err.phase is FlowPhase.LOGIN
            ):
                raise AqaraU200AuthenticationError(
                    "Aqara rejected the configured credentials"
                ) from err
            raise AqaraU200OperationError("Aqara U200 real-time listen failed") from err
        finally:
            if bleak_client is not None:
                try:
                    async with asyncio.timeout(_DISCONNECT_TIMEOUT):
                        await bleak_client.disconnect()
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass

    async def async_read_battery(self) -> int | None:
        """Read the battery percentage over BLE (GET_BATTERY_INFO, 0xde).

        Opens one session, sends the confirmed read frame, and returns the decoded
        percentage (or None if the lock does not answer). Auth failures propagate
        so the coordinator can trigger reauth; other failures raise
        ``AqaraU200*Error`` so the caller can log and keep the last value.
        """
        return await self._async_read_retry(
            lambda c: _read_battery_pct(
                c,
                is_u50=self._detected_u50
                or isinstance(getattr(c, "_gatt", None), U50GattClient),
            )
        )

    async def async_read_lock_status(self) -> bool | None:
        """Read the real bolt position on demand over BLE (LOCK_STATUS, 0x07).

        Returns True (locked), False (unlocked), or None if the lock does not
        answer within the retries. Auth failures propagate for reauth.
        """
        return await self._async_read_retry(_read_locked)

    async def _async_read_retry(
        self,
        reader: Callable[[ProtocolU200Client], Awaitable[Any]],
        *,
        is_useful: Callable[[Any], bool] = lambda value: value is not None,
    ) -> Any:
        """Run one read, retrying while the result isn't useful.

        HA's Bluetooth proxy occasionally drops the lock's notify response, so a
        read times out and returns None even though the next attempt succeeds.
        Retry up to ``BLE_READ_ATTEMPTS`` times, spacing attempts by the reconnect
        gap. Auth failures propagate immediately (no point retrying bad creds).

        ``is_useful`` lets a caller define "worth keeping" beyond "not None" —
        needed for ``async_read_settings`` below, whose underlying read never
        returns None itself (see that method's docstring for why the default
        check silently let a completely empty burst through as "success").
        """
        value = None
        for attempt in range(BLE_READ_ATTEMPTS):
            value = await self._async_one_read(reader)
            if is_useful(value):
                return value
            if attempt < BLE_READ_ATTEMPTS - 1:
                await asyncio.sleep(BLE_READ_GAP_SECONDS)
        return value

    async def _async_one_read(
        self, reader: Callable[[ProtocolU200Client], Awaitable[Any]]
    ) -> Any:
        """Open one BLE session, run ``reader(protocol_client)``, release.

        Best-effort: returns None on connect/read failure; auth failures propagate
        so the coordinator can trigger reauth.
        """
        ble_device = self._bluetooth_manager.async_get_ble_device()
        if ble_device is None:
            return None
        bleak_client: BleakClientWithServiceCache | None = None
        try:
            bleak_client = await establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                _CONNECTION_NAME,
                ble_device_callback=lambda: (
                    self._bluetooth_manager.async_get_ble_device() or ble_device
                ),
            )
            protocol_client, _ = self._create_protocol_client(bleak_client)
            return await reader(protocol_client)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            if is_invalid_auth_error(err) or (
                isinstance(err, U200ClientError) and err.phase is FlowPhase.LOGIN
            ):
                raise AqaraU200AuthenticationError(
                    "Aqara rejected the configured credentials"
                ) from err
            # The exception message is safe to log in full here: at this point
            # it can only come from establish_connection() (bleak/BlueZ-level
            # connect failure — e.g. "not found", "timed out", a D-Bus error
            # string) or ProtocolU200Client.from_gatt()'s own setup, never from
            # inside an authenticated protocol exchange — no session material,
            # no BLE payload bytes are in scope yet. Logging only the class
            # name (as before) made every live failure indistinguishable from
            # every other one; confirmed live 2026-08-31 the class name alone
            # gave no way to tell "lock unreachable" from "GATT connect timed
            # out" from anything else.
            _LOGGER.debug("Aqara U200 read failed (%s): %s", type(err).__name__, err)
            return None
        finally:
            if bleak_client is not None:
                try:
                    async with asyncio.timeout(_DISCONNECT_TIMEOUT):
                        await bleak_client.disconnect()
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass

    async def async_read_door_type(self) -> str | None:
        """Read the door-lock type over BLE ('eu'/'uk'/'us'; None on failure)."""
        return await self._async_read_retry(lambda c: c.read_door_type())

    async def async_read_assist_turn(self) -> bool | None:
        """Read whether turn-assist is enabled over BLE (None on failure)."""
        return await self._async_read_retry(lambda c: c.read_assist_turn())

    async def async_read_pull_spring(self) -> tuple[bool, int] | None:
        """Read the pull-spring setting over BLE → (enabled, retraction_s) or None."""
        return await self._async_read_retry(lambda c: c.read_pull_spring())

    async def async_read_auxiliary_locking(self) -> dict[str, bool] | None:
        """Read the auxiliary-locking toggle mask over BLE (None on failure)."""
        return await self._async_read_retry(lambda c: c.read_auxiliary_locking())

    async def async_read_settings(self) -> ProtocolLockSettings | None:
        """Read volume/language/alert/alarm over BLE in one burst.

        ``aqara_ble``'s ``read_settings()`` never returns ``None`` itself — it
        always returns a ``LockSettings``, with individual fields left ``None``
        for whichever opcode frame in the burst didn't get a real answer. That
        means the generic "retry on None" in ``_async_read_retry`` never
        actually retried this call even when EVERY field came back empty —
        confirmed live 2026-08-31: across multiple HA restarts and manual
        Refresh presses, the whole settings burst silently returned a
        technically-non-None-but-useless ``LockSettings`` every single time,
        so this never got a second attempt (and the coordinator's own
        rotation-level retry, added right after to fix what looked like the
        same symptom, couldn't help either — it only re-triggers a read that
        already came back with nothing, it doesn't change what "came back with
        nothing" means at this layer). Retry here on "no field came back", not
        just on an outright None.
        """

        def _has_any_field(settings: ProtocolLockSettings | None) -> bool:
            return settings is not None and (
                settings.system_volume is not None
                or settings.language is not None
                or settings.alert_volume is not None
                or settings.alarm_volume is not None
            )

        return await self._async_read_retry(
            lambda c: c.read_settings(), is_useful=_has_any_field
        )

    async def async_read_system_volume(self) -> int | None:
        """Read the system-volume level over BLE in its own burst (0xc3; None on failure).

        One value per connection: the lock reliably serves only one read per BLE
        burst, so system_volume/language/alarm/alert are each read in a separate
        session (the batched ``async_read_settings`` above dropped all but the last).
        """
        return await self._async_read_retry(lambda c: c.read_system_volume())

    async def async_read_language(self) -> str | None:
        """Read the spoken-prompt language code over BLE in its own burst (0x68; None on failure)."""
        return await self._async_read_retry(lambda c: c.read_language())

    async def async_read_alarm_volume(self) -> str | None:
        """Read the alarm (siren) volume over BLE in its own burst (0x84; None on failure)."""
        return await self._async_read_retry(lambda c: c.read_alarm_volume())

    async def async_read_alert_volume(self) -> str | None:
        """Read the alert volume over BLE in its own burst (0x1a blob; None on failure)."""
        return await self._async_read_retry(lambda c: c.read_alert_volume())

    async def async_read_auto_lockup_delay(self) -> int | None:
        """Read the 'Re-bloqueo de seguridad' delay over BLE (0xd6; None on failure)."""
        return await self._async_read_retry(lambda c: c.read_auto_lockup_delay())

    async def async_read_auto_lock_time(self) -> int | None:
        """Read the 'Bloqueo automático al cerrar' delay over BLE (0xae; None on failure)."""
        return await self._async_read_retry(lambda c: c.read_auto_lock_time())

    async def async_read_verify_fail_time(self) -> int | None:
        """Read the keypad-lockout duration over BLE (0xb0; None on failure).

        Best-effort: the decoder is INFERRED, so this may return ``None`` every
        time until it is live-confirmed — the coordinator must never gate its
        steady-poll completeness check on this value (see ``_async_battery_loop``).
        """
        return await self._async_read_retry(lambda c: c.read_verify_fail_time())

    async def async_read_alert_delay(self) -> int | None:
        """Read the alert delay ('Retraso de alerta') over BLE; None if unavailable.

        Reads the full unlock-alarm struct and returns its ``no_close_delay``
        field (seconds). Front-panel gated (stricter than the front-connection
        read): ``read_unlock_alarm_info`` returns ``None`` while the keypad alarm
        subsystem is asleep, so this returns ``None`` then too — the coordinator
        must never gate its steady-poll completeness check on it.
        """
        return await self._async_read_retry(_read_alert_delay)

    async def async_set_assist_turn(self, *, enabled: bool) -> None:
        """Set turn-assist ('giro asistido') on/off over BLE (0xe8, byte-confirmed).

        Raises :class:`AqaraU200OperationError` if the lock didn't answer.
        """
        await self._async_send_write(build_set_assist_turn(enabled=enabled))

    async def async_set_auxiliary_locking(
        self,
        *,
        touch_to_lock: bool,
        close_to_lock: bool,
        resume_lock: bool,
        any_unlock_lock: bool,
    ) -> None:
        """Write the FULL 4-toggle auxiliary-locking mask over BLE (0xc4, byte-confirmed).

        Omitted toggles are turned OFF; callers pass the complete desired state.
        Raises :class:`AqaraU200OperationError` if the lock didn't answer.
        """
        await self._async_send_write(
            build_set_auxiliary_locking(
                touch_to_lock=touch_to_lock,
                close_to_lock=close_to_lock,
                resume_lock=resume_lock,
                any_unlock_lock=any_unlock_lock,
            )
        )

    async def async_set_alert_volume(self, level: int) -> None:
        """Set the alert-volume level over BLE (0x02/kind=0x04, byte-confirmed).

        Raises :class:`AqaraU200OperationError` if the lock didn't answer.
        """
        await self._async_send_write(build_set_alert_volume(level))

    async def async_set_alarm_volume(self, *, silent: bool) -> None:
        """Set the alarm (siren) volume over BLE (0x83, byte-confirmed).

        Raises :class:`AqaraU200OperationError` if the lock didn't answer.
        """
        await self._async_send_write(build_set_alarm_volume(silent=silent))

    async def async_set_alert_delay(self, seconds: int) -> None:
        """Set the alert delay ('Retraso de alerta') over BLE (read-modify-write).

        The alert delay is ``no_close_delay``, one of four fields packed into the
        0x18 unlock-alarm struct, so ``aqara_ble.U200Client.set_alert_delay``
        reads the whole struct, changes only that field, and rewrites it — it will
        not clobber the three sibling alarm settings. It RAISES ``U200ClientError``
        (front panel asleep) rather than write a half-known struct, which the
        single-session helper surfaces as ``None``; a ``None`` reply likewise means
        the write did not land. Either way raise :class:`AqaraU200OperationError`.
        """

        async def _writer(client: ProtocolU200Client) -> str | None:
            return await client.set_alert_delay(seconds)

        response = await self._async_one_read(_writer)
        if response is None:
            raise AqaraU200OperationError(
                "Aqara U200 could not set the alert delay: the lock's alarm "
                "settings need the front keypad awake"
            )

    async def async_set_verify_fail_time(self, seconds: int) -> None:
        """Set the keypad-lockout duration over BLE (0xaf, byte-confirmed).

        Raises :class:`AqaraU200OperationError` if the lock didn't answer.
        """
        await self._async_send_write(build_set_verify_fail_time(seconds))

    async def async_set_auto_lockup_relock_delay(self, seconds: int) -> None:
        """Set the 'Re-bloqueo de seguridad' delay over BLE (0xd5, byte-confirmed).

        Raises :class:`AqaraU200OperationError` if the lock didn't answer.
        """
        await self._async_send_write(build_set_auto_lockup_delay_time(seconds))

    async def async_set_auto_lock_on_close_delay(self, seconds: int) -> None:
        """Set the 'Bloqueo automático al cerrar' delay over BLE (0xd5, byte-confirmed).

        Raises :class:`AqaraU200OperationError` if the lock didn't answer.
        """
        await self._async_send_write(build_set_auto_lock_on_close_delay_time(seconds))

    async def async_enable_auxiliary_locking_on_close(self) -> None:
        """Enable 'Bloqueo automático al cerrar' over BLE (0xc4, byte-confirmed).

        Raises :class:`AqaraU200OperationError` if the lock didn't answer.
        """
        await self._async_send_write(build_set_auxiliary_locking_on_close_enabled())

    async def async_enable_auxiliary_locking_relock(self) -> None:
        """Enable 'Re-bloqueo de seguridad' over BLE (0xc4, byte-confirmed).

        Raises :class:`AqaraU200OperationError` if the lock didn't answer.
        """
        await self._async_send_write(build_set_auxiliary_locking_relock_enabled())

    async def _async_send_write(self, write: LockOperationWrite) -> None:
        """Open one session, send a confirmed SET frame, and require an ACK.

        Reuses ``read_burst`` — built for reads — as a generic "send one frame,
        get its opcode-correlated reply" primitive: a SET write is answered the
        same way a read is (docs/devices/u200/operations.md), so no separate
        aqara-ble send method is needed. Any non-empty response counts as
        acknowledged; this deliberately doesn't guess at the exact ACK byte
        layout (only LANGUAGE's happens to be documented) — "did it answer at
        all" is the honest signal actually available for the others. A single
        attempt, like ``async_lock``/``async_unlock`` — retrying a SET blind
        risks masking a real failure as a stale success.
        """
        frame_spec = f"{write.write_prefix:02x}:{write.payload.hex()}"

        async def _writer(client: ProtocolU200Client) -> str | None:
            results = await client.read_burst([frame_spec])
            return results[0][1]

        response = await self._async_one_read(_writer)
        if response is None:
            raise AqaraU200OperationError(f"Aqara U200 did not acknowledge {write.operation}")

    async def async_change_language(self, language: str) -> None:
        """Change the lock's spoken-prompt language via the cloud voice-pack OTA.

        Long-running (~10 min): opens one BLE session, looks the pack up in the
        cloud voice list, downloads it from the CDN, and streams it FROM SCRATCH
        (``aqara_ble.U200Client.change_language``). The lock gates the change
        behind a keypad-presence press within a short window after the manifest
        opens; making that press happen is the coordinator's job (it fires an HA
        event + notification so a fingerbot automation presses the keypad). This
        boundary just runs the transfer and normalizes errors. Raises
        :class:`AqaraU200OperationError` if the OTA is not acknowledged.
        """
        ble_device = self._bluetooth_manager.async_get_ble_device()
        if ble_device is None:
            raise AqaraU200BluetoothUnavailableError(
                "Aqara U200 is not reachable through Home Assistant Bluetooth"
            )

        bleak_client: BleakClientWithServiceCache | None = None
        started = False
        try:
            bleak_client = await establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                _CONNECTION_NAME,
                ble_device_callback=lambda: (
                    self._bluetooth_manager.async_get_ble_device() or ble_device
                ),
            )
            protocol_client, _ = self._create_protocol_client(
                bleak_client, require_cloud_auth=True
            )
            started = True
            await protocol_client.change_language(language)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            if is_invalid_auth_error(err) or (
                isinstance(err, U200ClientError) and err.phase is FlowPhase.LOGIN
            ):
                raise AqaraU200AuthenticationError(
                    "Aqara rejected the configured credentials"
                ) from err
            if not started and isinstance(
                err, (BleakConnectionError, BleakError, TimeoutError)
            ):
                raise AqaraU200BluetoothUnavailableError(
                    "Could not connect to Aqara U200 through Home Assistant Bluetooth"
                ) from err
            raise AqaraU200OperationError(
                f"Aqara U200 language change to {language} failed"
            ) from err
        finally:
            if bleak_client is not None:
                try:
                    async with asyncio.timeout(_DISCONNECT_TIMEOUT):
                        await bleak_client.disconnect()
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001 - best-effort disconnect
                    _LOGGER.debug(
                        "Aqara U200 BLE disconnect failed (%s)", type(err).__name__
                    )

    async def async_enrol_credential(
        self,
        user_group_id: int,
        kind: str,
        *,
        on_report: Callable[[object], None] | None = None,
        timeout: float = 60.0,
    ) -> object | None:
        """Drive a fingerprint/NFC enrol over BLE (holds one session for the flow).

        Opens one BLE session and runs the library's ``enrol_credential`` — sends
        the ADD_USER start frame and decodes the lock's interactive report loop,
        forwarding each report to ``on_report``. Returns the terminal report
        (``kind`` ``"success"``/``"failed"``/``"timeout"``) or ``None`` if nothing
        terminal arrived in ``timeout``. The front-panel sensor must be awake and
        the person presents the finger/card. Experimental — the library driver is
        not yet live-verified.
        """
        ble_device = self._bluetooth_manager.async_get_ble_device()
        if ble_device is None:
            raise AqaraU200BluetoothUnavailableError(
                "Aqara U200 is not reachable through Home Assistant Bluetooth"
            )
        bleak_client: BleakClientWithServiceCache | None = None
        started = False
        try:
            bleak_client = await establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                _CONNECTION_NAME,
                ble_device_callback=lambda: (
                    self._bluetooth_manager.async_get_ble_device() or ble_device
                ),
            )
            protocol_client, _ = self._create_protocol_client(bleak_client)
            started = True
            return await protocol_client.enrol_credential(
                user_group_id, kind, on_report=on_report, timeout=timeout
            )
        except asyncio.CancelledError:
            raise
        except Exception as err:
            if is_invalid_auth_error(err) or (
                isinstance(err, U200ClientError) and err.phase is FlowPhase.LOGIN
            ):
                raise AqaraU200AuthenticationError(
                    "Aqara rejected the configured credentials"
                ) from err
            if not started and isinstance(
                err, (BleakConnectionError, BleakError, TimeoutError)
            ):
                raise AqaraU200BluetoothUnavailableError(
                    "Could not connect to Aqara U200 through Home Assistant Bluetooth"
                ) from err
            raise AqaraU200OperationError(
                f"Aqara U200 {kind} enrol failed"
            ) from err
        finally:
            if bleak_client is not None:
                try:
                    async with asyncio.timeout(_DISCONNECT_TIMEOUT):
                        await bleak_client.disconnect()
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001 - best-effort disconnect
                    _LOGGER.debug(
                        "Aqara U200 BLE disconnect failed (%s)", type(err).__name__
                    )

    async def _async_operate(
        self, operation: str, *, listen_after: float = _STATE_LISTEN_SECONDS
    ) -> bool | None:
        """Connect, execute once, read the real state, and release the client.

        Returns the bolt position read from the ff62 report channel during the
        post-command listen window (True locked / False unlocked / None if the
        lock pushed nothing in time).
        """
        ble_device = self._bluetooth_manager.async_get_ble_device()
        if ble_device is None:
            raise AqaraU200BluetoothUnavailableError(
                "Aqara U200 is not reachable through Home Assistant Bluetooth"
            )

        bleak_client: BleakClientWithServiceCache | None = None
        operation_started = False
        observed_locked: bool | None = None
        try:
            bleak_client = await establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                _CONNECTION_NAME,
                ble_device_callback=lambda: (
                    self._bluetooth_manager.async_get_ble_device() or ble_device
                ),
            )
            protocol_client, u50_gatt = self._create_protocol_client(bleak_client)
            operation_started = True
            op = {
                "lock": LockOperation.LOCK,
                "unlock": LockOperation.UNLOCK,
            }.get(operation, LockOperation.KEEPALIVE)
            if (
                u50_gatt is not None
                and op in (LockOperation.LOCK, LockOperation.UNLOCK)
                and isinstance(protocol_client, ProtocolU200Client)
            ):
                observed_locked = await operate_u50_fast(
                    gatt_client=u50_gatt,
                    auth=None if self._ltmk is not None else self._auth,
                    device_id=self._device_id,
                    region=self._region,
                    ltmk=self._ltmk,
                    operation=op,
                    listen_after=listen_after,
                )
            else:
                result = await protocol_client.operate(op, listen_after=listen_after)
                if u50_gatt is not None:
                    observed_locked = extract_u50_observed_locked(
                        u50_gatt.captured_control_frames,
                        getattr(result, "session", None),
                    )
                    if observed_locked is None:
                        with contextlib.suppress(Exception):
                            observed_locked = (
                                await protocol_client.read_lock_status()
                            ).locked
                else:
                    observed_locked = result.observed_locked
        except asyncio.CancelledError:
            raise
        except Exception as err:
            if is_invalid_auth_error(err) or (
                isinstance(err, U200ClientError) and err.phase is FlowPhase.LOGIN
            ):
                raise AqaraU200AuthenticationError(
                    "Aqara rejected the configured credentials"
                ) from err
            if not operation_started and isinstance(
                err, (BleakConnectionError, BleakError, TimeoutError)
            ):
                raise AqaraU200BluetoothUnavailableError(
                    "Could not connect to Aqara U200 through Home Assistant Bluetooth"
                ) from err
            if (
                isinstance(
                    err,
                    (CloudServiceError, OperationInProgressError, U200ClientError),
                )
                or operation_started
            ):
                raise AqaraU200OperationError(
                    f"Aqara U200 {operation} operation failed"
                ) from err
            raise AqaraU200OperationError(
                f"Aqara U200 {operation} operation failed"
            ) from err
        finally:
            if bleak_client is not None:
                try:
                    async with asyncio.timeout(_DISCONNECT_TIMEOUT):
                        await bleak_client.disconnect()
                except asyncio.CancelledError:
                    raise
                except Exception as err:  # noqa: BLE001 - best-effort disconnect
                    _LOGGER.debug(
                        "Aqara U200 BLE disconnect failed (%s)", type(err).__name__
                    )

        return observed_locked
