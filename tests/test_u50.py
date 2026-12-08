"""Tests for Aqara U50 (aqara.lock.aus001) BLE compatibility."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from aqara_ble import LockEvent, LockOperation, U200ClientError
from aqara_ble.control_codec import encrypt_control_payload
from aqara_ble.gatt_uuids import (
    AUTH_NOTIFY_UUID,
    AUTH_WRITE_UUID,
    AUX_NOTIFY_UUID,
    CONTROL_NOTIFY_UUID,
    CONTROL_WRITE_UUID,
)
from aqara_ble.kdf import REGION_BASE_URLS
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import SOURCE_BLUETOOTH, SOURCE_USER
from homeassistant.const import CONF_ADDRESS, CONF_PASSWORD
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.aqara_u200.client import (
    AqaraU200BleClientAdapter,
    async_resolve_device_id,
    build_cloud_auth,
)
from custom_components.aqara_u200.config_flow import AqaraU200ConfigFlow
from custom_components.aqara_u200.const import (
    AUTH_SERVICE_UUID,
    CONF_ACCOUNT,
    CONF_DEVICE_ID,
    CONF_DISTRICT,
    CONF_MODEL,
    CONF_POLL_HOURS,
    CONF_REGION,
    DOMAIN,
    LUMI_MANUFACTURER_ID,
    MODEL_U50,
    ROTATION_FILL_SECONDS,
    U50_AUTH_NOTIFY_UUID,
    U50_AUTH_SERVICE_UUID,
    U50_AUTH_WRITE_UUID,
    U50_BLE_NAME,
    US_APP_SERVER,
)
from custom_components.aqara_u200.coordinator import AqaraU200Coordinator
from custom_components.aqara_u200.lock import AqaraU200Lock
from custom_components.aqara_u200.u50 import (
    U50GattClient,
    decode_u50_battery_frame,
    decode_u50_bolt_frame,
    extract_u50_observed_locked,
    fix_u50_realtime_event,
    is_u50_services,
    operate_u50_fast,
)

U50_ADDR = "11:22:33:44:55:66"
SESSION_KEY_HEX = "00112233445566778899aabbccddeeff"
SESSION_NONCE_HEX = "000102030405060708090a0b0c"


def _u50_connection() -> SimpleNamespace:
    return SimpleNamespace(
        services=[SimpleNamespace(uuid=U50_AUTH_SERVICE_UUID)],
        disconnect=AsyncMock(),
        write_gatt_char=AsyncMock(),
        start_notify=AsyncMock(),
        stop_notify=AsyncMock(),
    )


def _u200_connection() -> SimpleNamespace:
    return SimpleNamespace(
        services=[SimpleNamespace(uuid=AUTH_SERVICE_UUID)],
        disconnect=AsyncMock(),
    )


def test_is_u50_services_distinguishes_u50_u200_and_mocks() -> None:
    """Detect FFA0-only locks without touching U200 or mocks without services."""
    assert is_u50_services(_u50_connection()) is True
    assert is_u50_services(_u200_connection()) is False
    assert is_u50_services(SimpleNamespace()) is False


async def test_u50_gatt_client_maps_auth_uuids_and_captures_control() -> None:
    """Map ff07/ff08 -> ffb1/ffb2, skip ff92, and record ff62 notifications."""
    raw_client = _u50_connection()
    proxy = U50GattClient(raw_client)

    await proxy.write_gatt_char(AUTH_WRITE_UUID, b"\x5a\x00", response=False)
    await proxy.write_gatt_char(CONTROL_WRITE_UUID, b"\x01\xab", response=False)
    assert raw_client.write_gatt_char.await_args_list[0].args == (
        U50_AUTH_WRITE_UUID,
        b"\x5a\x00",
    )
    assert raw_client.write_gatt_char.await_args_list[1].args == (
        CONTROL_WRITE_UUID,
        b"\x01\xab",
    )

    try:
        await proxy.start_notify(AUX_NOTIFY_UUID, lambda *_: None)
    except ValueError:
        pass
    else:
        raise AssertionError("Expected ValueError for absent ff92")

    await proxy.stop_notify(AUX_NOTIFY_UUID)
    await proxy.start_notify(AUTH_NOTIFY_UUID, lambda *_: None)
    assert raw_client.start_notify.await_args_list[0].args[0] == U50_AUTH_NOTIFY_UUID

    forwarded: list[bytes] = []
    await proxy.start_notify(
        CONTROL_NOTIFY_UUID, lambda _s, data: forwarded.append(bytes(data))
    )
    control_uuid, wrapped_cb = raw_client.start_notify.await_args_list[1].args
    assert control_uuid == CONTROL_NOTIFY_UUID
    wrapped_cb(object(), bytearray(b"\x01\xaa\xbb"))
    assert proxy.captured_control_frames == [b"\x01\xaa\xbb"]
    assert forwarded == [b"\x01\xaa\xbb"]


def test_decode_u50_frames_and_extract_observed_state() -> None:
    """U50 0x15/0x07/0x1d frames and 0x4f battery decode accurately."""
    assert decode_u50_bolt_frame(bytes.fromhex("0700040000009401ff1721")) is True
    assert decode_u50_bolt_frame(bytes.fromhex("0700060000009401ff97d2")) is False
    assert decode_u50_bolt_frame(bytes.fromhex("1504e446186b45dd")) is True
    assert decode_u50_bolt_frame(bytes.fromhex("15060047186b9dfc")) is False
    assert decode_u50_bolt_frame(bytes.fromhex("1da100000000")) is True
    assert decode_u50_bolt_frame(bytes.fromhex("1da000000000")) is False
    assert decode_u50_bolt_frame(bytes.fromhex("1d0000000000")) is None
    assert decode_u50_battery_frame(bytes.fromhex("4f005d5df54f")) == 93

    session = SimpleNamespace(
        session_key_hex=SESSION_KEY_HEX,
        nonce_hex=SESSION_NONCE_HEX,
    )
    frames = [
        b"\x81" + encrypt_control_payload(
            SESSION_KEY_HEX, SESSION_NONCE_HEX, plaintext=bytes.fromhex("74007706")
        ),
        b"\x01" + encrypt_control_payload(
            SESSION_KEY_HEX, SESSION_NONCE_HEX, plaintext=bytes.fromhex("1d0000000000")
        ),
        b"\x01" + encrypt_control_payload(
            SESSION_KEY_HEX, SESSION_NONCE_HEX, plaintext=bytes.fromhex("15060047186b9dfc")
        ),
        b"\x01" + encrypt_control_payload(
            SESSION_KEY_HEX, SESSION_NONCE_HEX, plaintext=bytes.fromhex("1da000000000")
        ),
    ]
    assert extract_u50_observed_locked(frames, session) is False


def test_fix_u50_realtime_event() -> None:
    """Translate U50 0x15 / 0x1d / 0x4f frames without assuming 0x1d is locked."""
    ev_start_unlock = fix_u50_realtime_event(
        LockEvent("1d0000000000ff46186bcddb", "locked", locked=True, timestamp=10)
    )
    assert ev_start_unlock.locked is None
    assert ev_start_unlock.kind == "status"

    ev_status_open = fix_u50_realtime_event(
        LockEvent("15060047186b9dfc", "status", locked=None, timestamp=20)
    )
    assert ev_status_open.locked is False
    assert ev_status_open.kind == "unlocked"

    ev_status_locked = fix_u50_realtime_event(
        LockEvent("1504e446186b45dd", "status", locked=None, timestamp=30)
    )
    assert ev_status_locked.locked is True
    assert ev_status_locked.kind == "locked"

    ev_ble_unlock = fix_u50_realtime_event(
        LockEvent("1da0000000000047186b65d1", "locked", locked=True, timestamp=40)
    )
    assert ev_ble_unlock.locked is False
    assert ev_ble_unlock.kind == "unlocked"

    ev_batt = fix_u50_realtime_event(LockEvent("4f005d5df54f", "unknown"))
    assert ev_batt.kind == "battery"
    assert ev_batt.battery_percent == 93


async def test_u50_adapter_unlock_decodes_real_state_instead_of_false_locked() -> None:
    """U50 unlock must return False from 0x15/0x1d even if aqara-ble returns observed_locked=True."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = _u50_connection()
    session = SimpleNamespace(
        session_key_hex=SESSION_KEY_HEX,
        nonce_hex=SESSION_NONCE_HEX,
    )
    unlocked_frame = b"\x01" + encrypt_control_payload(
        SESSION_KEY_HEX, SESSION_NONCE_HEX, plaintext=bytes.fromhex("15060047186b9dfc")
    )

    def _from_gatt(*, gatt_client, **kwargs):
        del kwargs
        assert isinstance(gatt_client, U50GattClient)

        async def _operate(op, listen_after=3.0):
            del listen_after
            assert op is LockOperation.UNLOCK
            gatt_client.captured_control_frames.append(unlocked_frame)
            return SimpleNamespace(observed_locked=True, session=session)

        return SimpleNamespace(operate=AsyncMock(side_effect=_operate))

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            side_effect=_from_gatt,
        ),
    ):
        adapter = AqaraU200BleClientAdapter(
            Mock(), manager, None, "matt.u50", "US", ltmk=bytes(32)
        )
        observed = await adapter.async_unlock()

    assert observed is False
    assert adapter.is_u50 is True
    connection.disconnect.assert_awaited_once()


async def test_u50_adapter_falls_back_to_read_lock_status_when_no_push() -> None:
    """When U50 pushes no ff62 status frame after operate, read 0x07 before disconnecting."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = _u50_connection()
    protocol_client = SimpleNamespace(
        operate=AsyncMock(return_value=SimpleNamespace(observed_locked=None, session=None)),
        read_lock_status=AsyncMock(return_value=SimpleNamespace(locked=True)),
    )

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ),
    ):
        adapter = AqaraU200BleClientAdapter(
            Mock(), manager, None, "matt.u50", "US", ltmk=bytes(32)
        )
        observed = await adapter.async_lock()

    assert observed is True
    protocol_client.read_lock_status.assert_awaited_once()


async def test_u50_adapter_reads_battery_via_4f014f() -> None:
    """On U50 connections, battery reads use 4f014f with fallback to 0xde."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = _u50_connection()
    protocol_client = SimpleNamespace(
        read_burst=AsyncMock(return_value=[("4f014f", "4f005d5df54f")]),
        battery=AsyncMock(),
    )

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ),
    ):
        adapter = AqaraU200BleClientAdapter(
            Mock(), manager, None, "matt.u50", "US", ltmk=bytes(32)
        )
        pct = await adapter.async_read_battery()

    assert pct == 93
    protocol_client.read_burst.assert_awaited_once_with(["4f014f"])
    protocol_client.battery.assert_not_awaited()


async def test_u50_listen_realtime_normalizes_events() -> None:
    """Real-time listener converts U50 0x15/0x1d events before handing to HA."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = _u50_connection()
    received: list[LockEvent] = []

    async def _listen(_seconds, *, on_event, low_power):
        assert low_power is True
        on_event(LockEvent("15060047186b9dfc", "status", locked=None, timestamp=100))

    protocol_client = SimpleNamespace(listen=AsyncMock(side_effect=_listen))

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=protocol_client,
        ),
    ):
        adapter = AqaraU200BleClientAdapter(
            Mock(), manager, None, "matt.u50", "US", ltmk=bytes(32)
        )
        await adapter.async_listen_realtime(received.append, 5.0)

    assert len(received) == 1
    assert received[0].locked is False
    assert received[0].kind == "unlocked"


def test_us_region_endpoint_override() -> None:
    """US/MX auth must patch aqara-ble's HTTP-500 rpc-us host to aiot-rpc-usa."""
    auth = build_cloud_auth(
        {
            CONF_ACCOUNT: "user@example.com",
            CONF_PASSWORD: "secret",
            CONF_REGION: "US",
            CONF_DISTRICT: "MX",
        }
    )
    assert auth.region == "US"
    assert auth.district == "MX"
    assert REGION_BASE_URLS["US"] == US_APP_SERVER


async def test_resolve_device_id_falls_back_to_single_lock_in_multi_device_account(hass) -> None:
    """When hub+sensors share an account and Lumi BLE MAC differs, pick the single lock."""
    from aqara_ble import FlowPhase, U200ClientError

    fake_auth = SimpleNamespace(
        resolve_device_id=Mock(
            side_effect=U200ClientError(FlowPhase.LOGIN, "no mac match")
        ),
        list_devices=Mock(
            return_value=[
                {"deviceId": "lumi.hub1", "model": "lumi.gateway.m2"},
                {"deviceId": "matt.u50", "model": "aqara.lock.aus001"},
            ]
        ),
    )
    with patch(
        "custom_components.aqara_u200.client.build_cloud_auth",
        return_value=fake_auth,
    ):
        did = await async_resolve_device_id(
            hass,
            {CONF_ACCOUNT: "a@b.com", CONF_PASSWORD: "pw", CONF_REGION: "US"},
            mac=U50_ADDR,
        )

    assert did == "matt.u50"


async def test_bluetooth_discovery_u50_sets_model_and_device_info(hass) -> None:
    """Bluetooth discovery via Lumi 0x4D4C / DA1L tags the config entry and entities as U50."""
    flow = AqaraU200ConfigFlow()
    flow.hass = hass
    flow.context = {"source": SOURCE_BLUETOOTH}
    discovery = BluetoothServiceInfoBleak(
        name=U50_BLE_NAME,
        address=U50_ADDR,
        rssi=-58,
        manufacturer_data={LUMI_MANUFACTURER_ID: bytes.fromhex("801e5d040041")},
        service_data={},
        service_uuids=[],
        source="universalhub",
        device=None,
        advertisement=None,
        connectable=True,
        time=0.0,
        tx_power=None,
    )

    confirm = await flow.async_step_bluetooth(discovery)
    assert confirm["type"] is FlowResultType.MENU

    with (
        patch("custom_components.aqara_u200.config_flow.async_validate_cloud_auth", new=AsyncMock()),
        patch(
            "custom_components.aqara_u200.config_flow.async_resolve_device_id",
            new=AsyncMock(return_value="matt.u50"),
        ),
        patch(
            "custom_components.aqara_u200.config_flow.async_fetch_ltmk",
            new=AsyncMock(return_value=bytes(32)),
        ),
    ):
        created = await flow.async_step_cloud_cutter(
            {
                CONF_REGION: "US",
                CONF_DISTRICT: "MX",
                CONF_ACCOUNT: "user@example.com",
                CONF_PASSWORD: "password",
            }
        )

    assert created["type"] is FlowResultType.CREATE_ENTRY
    assert created["title"] == "Aqara U50"
    assert created["data"][CONF_MODEL] == MODEL_U50
    assert created["data"][CONF_ADDRESS] == U50_ADDR
    assert created["data"][CONF_DEVICE_ID] == "matt.u50"

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Aqara U50",
        data=created["data"],
    )
    coordinator = AqaraU200Coordinator(
        hass,
        entry,
        SimpleNamespace(state=SimpleNamespace(reachable=True, last_seen=None, rssi=-58)),
        SimpleNamespace(control_enabled=True),
    )
    entry.runtime_data = SimpleNamespace(address=U50_ADDR, coordinator=coordinator)
    entity = AqaraU200Lock(entry, coordinator)
    assert entity.device_info["model"] == MODEL_U50


async def test_manual_cloud_setup_detects_u50_from_bluetooth_cache(hass) -> None:
    """Manual setup checks HA Bluetooth cache so U50 entries still get model U50."""
    cached = BluetoothServiceInfoBleak(
        name=U50_BLE_NAME,
        address=U50_ADDR,
        rssi=-55,
        manufacturer_data={LUMI_MANUFACTURER_ID: bytes.fromhex("801e5d040041")},
        service_data={},
        service_uuids=[],
        source="universalhub",
        device=None,
        advertisement=None,
        connectable=True,
        time=0.0,
        tx_power=None,
    )
    flow = AqaraU200ConfigFlow()
    flow.hass = hass
    flow.context = {"source": SOURCE_USER}

    with (
        patch(
            "custom_components.aqara_u200.config_flow.bluetooth.async_last_service_info",
            return_value=cached,
        ),
        patch("custom_components.aqara_u200.config_flow.async_validate_cloud_auth", new=AsyncMock()),
        patch(
            "custom_components.aqara_u200.config_flow.async_resolve_device_id",
            new=AsyncMock(return_value="matt.u50"),
        ),
        patch(
            "custom_components.aqara_u200.config_flow.async_fetch_ltmk",
            new=AsyncMock(return_value=bytes(32)),
        ),
    ):
        created = await flow.async_step_cloud_cutter(
            {
                CONF_ADDRESS: U50_ADDR.lower(),
                CONF_REGION: "US",
                CONF_DISTRICT: "MX",
                CONF_ACCOUNT: "user@example.com",
                CONF_PASSWORD: "password",
            }
        )

    assert created["type"] is FlowResultType.CREATE_ENTRY
    assert created["title"] == f"Aqara U50 {U50_ADDR.lower()}"
    assert created["data"][CONF_MODEL] == MODEL_U50


class _U50SyncClient:
    """Fake U50 client that detects U50 on state read and records every read method."""

    control_enabled = True

    def __init__(self, *, start_is_u50: bool = False) -> None:
        self.is_u50 = start_is_u50
        self.calls: list[str] = []

    async def async_read_lock_status(self) -> bool:
        self.calls.append("state")
        self.is_u50 = True
        return True

    async def async_read_battery(self) -> int:
        self.calls.append("battery")
        return 93

    async def async_read_auxiliary_locking(self) -> dict[str, bool]:
        self.calls.append("auxiliary_locking")
        return {
            "touch_to_lock": False,
            "close_to_lock": True,
            "resume_lock": False,
            "any_unlock_lock": False,
        }

    async def async_read_auto_lockup_delay(self) -> int:
        self.calls.append("auto_lockup_relock_delay")
        return 0

    async def async_read_auto_lock_time(self) -> int:
        self.calls.append("auto_lock_on_close_delay")
        return 5

    async def async_read_alert_volume(self) -> str:
        self.calls.append("alert_volume")
        return "high"

    async def async_read_verify_fail_time(self) -> int:
        self.calls.append("verify_fail_time")
        return 1800

    async def async_read_door_type(self) -> str | None:
        self.calls.append("door_type")
        return None


async def test_u50_coordinator_refresh_skips_u200_only_reads(hass) -> None:
    """Even when a manual entry detects FFA0 only on first read, skip U200-only opcodes."""
    entry = MockConfigEntry(domain=DOMAIN, title="Aqara U200", data={})
    client = _U50SyncClient(start_is_u50=False)
    coordinator = AqaraU200Coordinator(
        hass,
        entry,
        SimpleNamespace(state=SimpleNamespace(reachable=True, last_seen=None, rssi=-55)),
        client,
    )

    with patch("custom_components.aqara_u200.coordinator.asyncio.sleep"):
        await coordinator.async_refresh_all()

    assert coordinator.is_u50 is True
    assert client.calls == [
        "state",
        "battery",
        "auxiliary_locking",
        "auto_lockup_relock_delay",
        "auto_lock_on_close_delay",
        "verify_fail_time",
        "alert_volume",
    ]
    assert coordinator.data.battery_percent == 93
    assert coordinator.data.auto_lock_on_close_delay == 5
    assert coordinator.data.verify_fail_time == 1800


async def test_u50_battery_loop_settles_without_u200_only_settings(hass) -> None:
    """U50 steady polling must not stay stuck in ROTATION_FILL_SECONDS waiting on U200 fields."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Aqara U50",
        data={CONF_MODEL: MODEL_U50},
        options={CONF_POLL_HOURS: 2},
    )
    client = _U50SyncClient(start_is_u50=True)
    coordinator = AqaraU200Coordinator(
        hass,
        entry,
        SimpleNamespace(state=SimpleNamespace(reachable=True, last_seen=None, rssi=-55)),
        client,
    )

    intervals: list[float] = []
    cycles = {"n": 0}

    async def fake_wait_for(awaitable, timeout):
        awaitable.close()
        intervals.append(timeout)
        cycles["n"] += 1
        if cycles["n"] >= 10:
            coordinator._battery_stop.set()
        raise TimeoutError

    with patch(
        "custom_components.aqara_u200.coordinator.asyncio.wait_for",
        new=fake_wait_for,
    ):
        await coordinator._async_battery_loop()

    assert coordinator._poll_seconds != ROTATION_FILL_SECONDS
    assert intervals[-1] == coordinator._poll_seconds


async def test_u50_platforms_expose_only_supported_entities(hass) -> None:
    """U50 entries register only verified U50 entities across all platforms."""
    from custom_components.aqara_u200 import (
        binary_sensor,
        button,
        lock,
        number,
        select,
        sensor,
        switch,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Aqara U50",
        data={CONF_MODEL: MODEL_U50},
    )
    coordinator = AqaraU200Coordinator(
        hass,
        entry,
        SimpleNamespace(state=SimpleNamespace(reachable=True, last_seen=None, rssi=-55)),
        _U50SyncClient(start_is_u50=True),
    )
    entry.runtime_data = SimpleNamespace(address=U50_ADDR, coordinator=coordinator)

    keys_by_platform: dict[str, set[str | None]] = {}
    for name, platform in (
        ("lock", lock),
        ("binary_sensor", binary_sensor),
        ("sensor", sensor),
        ("switch", switch),
        ("number", number),
        ("select", select),
        ("button", button),
    ):
        added: list[object] = []
        await platform.async_setup_entry(
            hass, entry, lambda new, *a, **k: added.extend(new)
        )
        keys_by_platform[name] = {getattr(e, "translation_key", None) for e in added}

    assert keys_by_platform["lock"] == {None}
    assert keys_by_platform["binary_sensor"] == {"connectivity"}
    assert keys_by_platform["sensor"] == {"battery", "rssi"}
    assert keys_by_platform["switch"] == {
        "auxiliary_close_to_lock",
        "auxiliary_resume_lock",
    }
    assert keys_by_platform["number"] == {
        "verify_fail_time",
        "auto_lockup_relock_delay",
        "auto_lock_on_close_delay",
    }
    assert keys_by_platform["select"] == {"alert_volume"}
    assert keys_by_platform["button"] == {"refresh"}


async def test_operate_u50_fast_returns_immediately_on_push() -> None:
    """Exit post_auth as soon as 0x15 arrives instead of sleeping the full listen window."""
    sent: list[bytes] = []
    frames = iter([bytes.fromhex("74007706"), bytes.fromhex("15060047186b9dfc")])

    class _FakeCtx:
        async def send_control(self, plaintext: bytes, *, write_prefix: int = 0x01) -> None:
            del write_prefix
            sent.append(bytes(plaintext))

        async def read_control(self, *, timeout: float) -> bytes | None:
            del timeout
            return next(frames, None)

    async def _fake_run(**kwargs):
        await kwargs["post_auth"](_FakeCtx())
        return SimpleNamespace(), SimpleNamespace(), None

    with patch(
        "custom_components.aqara_u200.u50.run_authenticated_lock_operation",
        side_effect=_fake_run,
    ):
        observed = await operate_u50_fast(
            gatt_client=U50GattClient(_u50_connection()),
            auth=None,
            device_id="matt.u50",
            region="US",
            ltmk=bytes(32),
            operation=LockOperation.UNLOCK,
            listen_after=3.0,
        )

    assert observed is False
    # Never sent fallback 070107 because 0x15 answered immediately.
    assert len(sent) == 1


async def test_operate_u50_fast_falls_back_in_session_to_070107() -> None:
    """When no 0x15/0x1d arrives before listen timeout, send 070107 in the same session."""
    sent: list[bytes] = []
    frames = iter(
        [
            bytes.fromhex("74007706"),
            None,
            bytes.fromhex("0700040000009401ff1721"),
        ]
    )

    class _FakeCtx:
        async def send_control(self, plaintext: bytes, *, write_prefix: int = 0x01) -> None:
            del write_prefix
            sent.append(bytes(plaintext))

        async def read_control(self, *, timeout: float) -> bytes | None:
            del timeout
            return next(frames, None)

    async def _fake_run(**kwargs):
        await kwargs["post_auth"](_FakeCtx())
        return SimpleNamespace(), SimpleNamespace(), None

    with patch(
        "custom_components.aqara_u200.u50.run_authenticated_lock_operation",
        side_effect=_fake_run,
    ) as run_mock:
        observed = await operate_u50_fast(
            gatt_client=U50GattClient(_u50_connection()),
            auth=None,
            device_id="matt.u50",
            region="US",
            ltmk=bytes(32),
            operation=LockOperation.LOCK,
            listen_after=0.5,
        )

    assert observed is True
    assert run_mock.await_count == 1
    assert len(sent) == 2
    assert sent[1] == bytes.fromhex("070107")


async def test_operate_u50_fast_raises_without_ack() -> None:
    """Raise U200ClientError if U50 neither acknowledges 0x74 nor reports bolt state."""

    class _SilentCtx:
        async def send_control(self, plaintext: bytes, *, write_prefix: int = 0x01) -> None:
            del plaintext, write_prefix

        async def read_control(self, *, timeout: float) -> bytes | None:
            del timeout
            return None

    async def _fake_run(**kwargs):
        await kwargs["post_auth"](_SilentCtx())
        return SimpleNamespace(), SimpleNamespace(), None

    with (
        patch(
            "custom_components.aqara_u200.u50.run_authenticated_lock_operation",
            side_effect=_fake_run,
        ),
        pytest.raises(U200ClientError),
    ):
        await operate_u50_fast(
            gatt_client=U50GattClient(_u50_connection()),
            auth=None,
            device_id="matt.u50",
            region="US",
            ltmk=bytes(32),
            operation=LockOperation.UNLOCK,
            listen_after=0.5,
        )


async def test_offline_adapter_omits_cloud_auth_for_ble_ops() -> None:
    """When LTMK is set, from_gatt skips CloudAuthManager on BLE ops (kept for OTA)."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = _u50_connection()
    cloud_auth = Mock()

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "custom_components.aqara_u200.client.ProtocolU200Client.from_gatt",
            return_value=SimpleNamespace(
                read_lock_status=AsyncMock(return_value=SimpleNamespace(locked=True)),
                change_language=AsyncMock(),
            ),
        ) as from_gatt,
    ):
        adapter = AqaraU200BleClientAdapter(
            Mock(), manager, cloud_auth, "matt.u50", "US", ltmk=bytes(32)
        )
        assert await adapter.async_read_lock_status() is True
        assert from_gatt.call_args.kwargs["auth"] is None
        await adapter.async_change_language("es")
        assert from_gatt.call_args.kwargs["auth"] is cloud_auth


async def test_u50_adapter_uses_operate_u50_fast_with_real_protocol_client() -> None:
    """Real ProtocolU200Client + FFA0 U50 connection routes lock/unlock to operate_u50_fast."""
    manager = Mock()
    manager.async_get_ble_device.return_value = object()
    connection = _u50_connection()

    with (
        patch(
            "custom_components.aqara_u200.client.establish_connection",
            new=AsyncMock(return_value=connection),
        ),
        patch(
            "custom_components.aqara_u200.client.operate_u50_fast",
            new=AsyncMock(return_value=False),
        ) as fast_op,
    ):
        adapter = AqaraU200BleClientAdapter(
            Mock(), manager, Mock(), "matt.u50", "US", ltmk=bytes(32)
        )
        observed = await adapter.async_unlock()

    assert observed is False
    fast_op.assert_awaited_once()
    assert fast_op.call_args.kwargs["operation"] is LockOperation.UNLOCK
    assert fast_op.call_args.kwargs["auth"] is None
    assert isinstance(fast_op.call_args.kwargs["gatt_client"], U50GattClient)
    connection.disconnect.assert_awaited_once()
