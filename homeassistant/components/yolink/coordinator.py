"""YoLink DataUpdateCoordinator."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Any, override

from yolink.client_request import ClientRequest
from yolink.device import YoLinkDevice
from yolink.exception import YoLinkAuthFailError, YoLinkClientError
from yolink.home_manager import YoLinkHome
from yolink.model import BRDP

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_DEVICE_STATE,
    ATTR_LORA_INFO,
    DEV_MODEL_TH_SENSOR_YS8014_EC,
    DEV_MODEL_TH_SENSOR_YS8014_UC,
    DOMAIN,
    YOLINK_OFFLINE_TIME,
)

_LOGGER = logging.getLogger(__name__)

# YS8014 thermometers report hourly even when the temperature is stable.
YS8014_REPORT_MAX_AGE = timedelta(hours=2)


@dataclass
class YoLinkHomeStore:
    """YoLink home store."""

    home_instance: YoLinkHome
    device_coordinators: dict[str, YoLinkCoordinator]


type YoLinkConfigEntry = ConfigEntry[YoLinkHomeStore]


class YoLinkCoordinator(DataUpdateCoordinator[dict]):
    """YoLink DataUpdateCoordinator."""

    config_entry: YoLinkConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: YoLinkConfigEntry,
        device: YoLinkDevice,
        paired_device: YoLinkDevice | None = None,
    ) -> None:
        """Initialize the YoLink data coordinator."""
        self.requires_fresh_report = device.device_model_name in (
            DEV_MODEL_TH_SENSOR_YS8014_UC,
            DEV_MODEL_TH_SENSOR_YS8014_EC,
        )
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=10 if self.requires_fresh_report else 30),
        )
        self.device = device
        self.paired_device = paired_device
        self.dev_online = True
        self.dev_net_type = None
        self._last_report_at: datetime | None = None

    @override
    async def _async_update_data(self) -> dict:
        """Fetch device state."""
        try:
            async with asyncio.timeout(10):
                device_state_resp = await self.device.fetch_state()
                device_state = device_state_resp.data.get(ATTR_DEVICE_STATE)
                device_reporttime = device_state_resp.data.get("reportAt")
                if self.requires_fresh_report:
                    self.dev_online = self._has_fresh_temperature(
                        device_state_resp.data, device_state
                    )
                elif device_reporttime is not None:
                    rpt_time_delta = (
                        dt_util.utcnow().replace(tzinfo=None)
                        - datetime.strptime(device_reporttime, "%Y-%m-%dT%H:%M:%S.%fZ")
                    ).total_seconds()
                    self.dev_online = rpt_time_delta < YOLINK_OFFLINE_TIME
                if self.paired_device is not None and device_state is not None:
                    paried_device_state_resp = await self.paired_device.fetch_state()
                    paried_device_state = paried_device_state_resp.data.get(
                        ATTR_DEVICE_STATE
                    )
                    if (
                        paried_device_state is not None
                        and ATTR_DEVICE_STATE in paried_device_state
                    ):
                        device_state[ATTR_DEVICE_STATE] = paried_device_state[
                            ATTR_DEVICE_STATE
                        ]
        except YoLinkAuthFailError as yl_auth_err:
            raise ConfigEntryAuthFailed from yl_auth_err
        except YoLinkClientError as yl_client_err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="device_status_failed",
                translation_placeholders={"device_id": self.device.device_id},
            ) from yl_client_err
        if device_state is not None:
            dev_lora_info = device_state.get(ATTR_LORA_INFO)
            if dev_lora_info is not None:
                self.dev_net_type = dev_lora_info.get("devNetType")
            return device_state
        return {}

    def _has_fresh_temperature(
        self, response: dict[str, Any], device_state: dict[str, Any] | None
    ) -> bool:
        """Check availability against the source report time."""
        report_at = response.get("reportAt")
        if not isinstance(report_at, str):
            return False
        try:
            reported = datetime.fromisoformat(report_at)
        except ValueError:
            return False

        now = dt_util.utcnow()
        if (
            reported.tzinfo is None
            or reported > now
            or (self._last_report_at is not None and reported < self._last_report_at)
        ):
            return False

        self._last_report_at = reported
        if response.get("online") is False or now - reported >= YS8014_REPORT_MAX_AGE:
            return False

        temperature = device_state.get("temperature") if device_state else None
        return (
            isinstance(temperature, (int, float))
            and not isinstance(temperature, bool)
            and -100 <= temperature <= 150
        )

    async def call_device(self, request: ClientRequest) -> dict[str, Any]:
        """Call device api."""
        try:
            # call_device will check result, fail by raise YoLinkClientError
            resp: BRDP = await self.device.call_device(request)
        except YoLinkAuthFailError as yl_auth_err:
            self.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(yl_auth_err) from yl_auth_err
        except YoLinkClientError as yl_client_err:
            raise HomeAssistantError(yl_client_err) from yl_client_err
        else:
            return resp.data
