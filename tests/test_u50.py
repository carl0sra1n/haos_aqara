"""Tests for Aqara cloud US endpoint override and U50 BLE compatibility."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

from aqara_ble import FlowPhase, U200ClientError
from aqara_ble.kdf import REGION_BASE_URLS
from homeassistant.const import CONF_PASSWORD

from custom_components.aqara_u200.client import (
    async_resolve_device_id,
    build_cloud_auth,
)
from custom_components.aqara_u200.const import (
    CONF_ACCOUNT,
    CONF_DISTRICT,
    CONF_REGION,
    US_APP_SERVER,
)

U50_ADDR = "11:22:33:44:55:66"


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


async def test_resolve_device_id_falls_back_to_single_lock_in_multi_device_account(
    hass,
) -> None:
    """When hub+sensors share an account and Lumi BLE MAC differs, pick the single lock."""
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
