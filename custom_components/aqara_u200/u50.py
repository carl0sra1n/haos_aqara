"""Aqara U50 (aqara.lock.aus001) BLE GATT adaptation and frame decoders."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from aqara_ble import LockEvent
from aqara_ble.control_codec import decrypt_control_payload
from aqara_ble.gatt_uuids import (
    AUTH_NOTIFY_UUID,
    AUTH_WRITE_UUID,
    AUX_NOTIFY_UUID,
    CONTROL_NOTIFY_UUID,
)
from aqara_ble.lock_state import (
    LOCK_STATUS_REPLY,
    REPORT_LOCKED,
    REPORT_STATUS,
    STATUS_UNLOCKED_BIT,
)

from .const import (
    AUTH_SERVICE_UUID,
    U50_AUTH_NOTIFY_UUID,
    U50_AUTH_SERVICE_UUID,
    U50_AUTH_WRITE_UUID,
)

_U50_CHAR_MAP: dict[str, str] = {
    AUTH_WRITE_UUID: U50_AUTH_WRITE_UUID,
    AUTH_NOTIFY_UUID: U50_AUTH_NOTIFY_UUID,
}

BATTERY_QUERY_OPCODE = 0x4F


def is_u50_services(connection: object) -> bool:
    """Return True when the connected GATT DB exposes FFA0 (U50) without FCB9 (U200)."""
    services = getattr(connection, "services", None)
    if services is None:
        return False
    try:
        uuids = {str(getattr(svc, "uuid", svc)).lower() for svc in services}
    except TypeError:
        return False
    return U50_AUTH_SERVICE_UUID in uuids and AUTH_SERVICE_UUID not in uuids


class U50GattClient:
    """Wrap a Bleak GATT client to map U200 auth UUIDs (FF07/FF08) to U50 (FFB1/FFB2)."""

    def __init__(self, client: Any) -> None:
        """Initialize the U50 GATT adapter around ``client``."""
        self._client = client
        self.captured_control_frames: list[bytes] = []

    def _map_uuid(self, uuid: str) -> str:
        return _U50_CHAR_MAP.get(uuid.lower(), uuid)

    async def write_gatt_char(
        self, uuid: str, data: bytes | bytearray, response: bool = False
    ) -> None:
        """Forward GATT writes after translating U200 auth UUIDs to U50 UUIDs."""
        await self._client.write_gatt_char(
            self._map_uuid(uuid), data, response=response
        )

    async def start_notify(self, uuid: str, callback: Callable[..., Any]) -> None:
        """Enable notifications on U50 characteristics, skipping absent FF92."""
        if uuid.lower() == AUX_NOTIFY_UUID:
            raise ValueError("ff92 auxiliary notify is absent on Aqara U50")
        mapped = self._map_uuid(uuid)
        if uuid.lower() != CONTROL_NOTIFY_UUID:
            await self._client.start_notify(mapped, callback)
            return

        def _capture_control(sender: object, data: bytearray) -> None:
            self.captured_control_frames.append(bytes(data))
            callback(sender, data)

        await self._client.start_notify(mapped, _capture_control)

    async def stop_notify(self, uuid: str) -> None:
        """Stop notifications on U50 characteristics."""
        if uuid.lower() == AUX_NOTIFY_UUID:
            return
        await self._client.stop_notify(self._map_uuid(uuid))

    def __getattr__(self, name: str) -> Any:
        """Delegate remaining Bleak client methods and attributes transparently."""
        return getattr(self._client, name)


def decode_u50_bolt_frame(raw: bytes | None) -> bool | None:
    """Decode a decrypted U50 control frame (0x07, 0x15, or 0x1d) into bolt state."""
    if not raw:
        return None
    op = raw[0]
    if op == LOCK_STATUS_REPLY and len(raw) >= 3 and raw[1] == 0x00:
        return (raw[2] & STATUS_UNLOCKED_BIT) == 0
    if op == REPORT_STATUS and len(raw) >= 2:
        return (raw[1] & STATUS_UNLOCKED_BIT) == 0
    if op == REPORT_LOCKED and len(raw) >= 2 and (raw[1] & 0xFE) == 0xA0:
        return (raw[1] & 0x01) == 1
    return None


def decode_u50_battery_frame(raw: bytes | None) -> int | None:
    """Decode a U50 battery response (`4f 00 <pct> ...`) into a 0..100 percentage."""
    if not raw or len(raw) < 3 or raw[0] != BATTERY_QUERY_OPCODE or raw[1] != 0x00:
        return None
    pct = raw[2]
    return pct if 0 <= pct <= 100 else None


def extract_u50_observed_locked(
    raw_control_frames: Sequence[bytes], session: object | None
) -> bool | None:
    """Decrypt captured raw ff62 frames on U50 to recover the true post-op bolt state."""
    key_hex = getattr(session, "session_key_hex", None)
    nonce_hex = getattr(session, "nonce_hex", None)
    if not key_hex or not nonce_hex:
        return None

    decrypted: list[bytes] = []
    for frame in raw_control_frames:
        if len(frame) < 2 or frame[0] not in (0x01, 0x81):
            continue
        try:
            decrypted.append(
                decrypt_control_payload(key_hex, nonce_hex, ciphertext=frame[1:])
            )
        except Exception:  # noqa: BLE001 - ignore malformed or non-AES frames
            continue

    # Prefer authoritative 0x15 / 0x07 status reports over 0x1d state transitions.
    for plain in reversed(decrypted):
        if plain and plain[0] in (REPORT_STATUS, LOCK_STATUS_REPLY):
            state = decode_u50_bolt_frame(plain)
            if state is not None:
                return state
    for plain in reversed(decrypted):
        state = decode_u50_bolt_frame(plain)
        if state is not None:
            return state
    return None


def fix_u50_realtime_event(event: LockEvent) -> LockEvent:
    """Translate U50 spontaneous ff62 events without aqara-ble's U200 0x1d assumption."""
    try:
        raw = bytes.fromhex(event.raw_hex)
    except ValueError:
        return event
    if not raw:
        return event

    op = raw[0]
    if op == REPORT_STATUS and len(raw) >= 2:
        locked = (raw[1] & STATUS_UNLOCKED_BIT) == 0
        return LockEvent(
            raw_hex=event.raw_hex,
            kind="locked" if locked else "unlocked",
            locked=locked,
            source=event.source,
            timestamp=event.timestamp,
        )

    if op == REPORT_LOCKED and len(raw) >= 2:
        if (raw[1] & 0xFE) == 0xA0:
            locked = (raw[1] & 0x01) == 1
            return LockEvent(
                raw_hex=event.raw_hex,
                kind="locked" if locked else "unlocked",
                locked=locked,
                source="ble",
                timestamp=event.timestamp,
            )
        if raw[1] in (0x00, 0xFF):
            # 0x1d 0x00 is emitted at the start of an unlock; 0x1d 0xff is manual
            # without guaranteed direction; rely on accompanying 0x15 for final state.
            return LockEvent(
                raw_hex=event.raw_hex,
                kind="status",
                locked=None,
                source="manual" if raw[1] == 0xFF else event.source,
                timestamp=event.timestamp,
            )

    pct = decode_u50_battery_frame(raw)
    if pct is not None:
        return LockEvent(
            raw_hex=event.raw_hex,
            kind="battery",
            battery_percent=pct,
            source=event.source,
            timestamp=event.timestamp,
        )
    return event
