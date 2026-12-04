"""
What the tests need to pretend a bar is there.

These are integration tests in Home Assistant's sense: a real Home
Assistant instance, the real integration, and a fake bar at the seam
where the library would talk to hardware. That seam is deliberate - the
things worth testing here are the ones a bar cannot be asked to do on
demand, like moving to another address mid-session or having its HTTP
API switched off, and the ones that only go wrong when two bars exist.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from busylib import types
from busylib.devices import BusyBarAddress, BusyBarAddressAffinity, BusyBarDevice
from busylib.exceptions import BusyBarAPIError, BusyBarRequestError
from busylib.features import DeviceSnapshot
from homeassistant.const import CONF_DEVICE_ID, CONF_HOST, CONF_TOKEN
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.busy.const import DOMAIN

# Two bars, because one bar hides every mistake that involves telling
# them apart. The identifiers are the shape the firmware uses: the Wi-Fi
# MAC without separators.
PROD_ID = "0cfa2200f7e4"
PROD_NAME = "tug's Prod Bar"
PROD_HOST = "192.168.50.15"

DEV_ID = "0cfa22201131"
DEV_NAME = "tug's Dev Bar"
DEV_HOST = "192.168.50.20"

# Every bar also answers on its own USB network, and announces it. That
# address is reachable only from the machine the bar is plugged into,
# which Home Assistant usually is not.
USB_HOST = "10.0.4.20"


def make_device(
    device_id: str = PROD_ID,
    name: str = PROD_NAME,
    host: str | None = PROD_HOST,
    *,
    usb_host: str | None = USB_HOST,
) -> BusyBarDevice:
    """
    A bar as discovery hands it over: named, with the addresses it has.
    """
    addresses = set()
    if usb_host:
        addresses.add(
            BusyBarAddress(
                ip_address=usb_host, affinity=BusyBarAddressAffinity.OVER_USB
            )
        )
    if host:
        addresses.add(
            BusyBarAddress(ip_address=host, affinity=BusyBarAddressAffinity.OVER_WIFI)
        )
    return BusyBarDevice(name=name, device_id=device_id, addresses=addresses)


class FakeBar:
    """
    A bar that answers, or refuses in one of the ways a real one does.

    Only the calls the integration makes on the way in: minting a token,
    proving it can be reached, and the handful of readings the first
    poll takes. Everything else is a MagicMock, so a test that reaches
    further fails loudly rather than silently passing.
    """

    def __init__(
        self,
        device_id: str = PROD_ID,
        name: str = PROD_NAME,
        host: str = PROD_HOST,
        *,
        http_api: bool = True,
        password: str | None = None,
        mode: str | None = None,
        usb: bool = False,
    ) -> None:
        self.device_id = device_id
        self.bar_name = name
        self.host = host
        self.base_url = f"http://{host}"
        self.http_api = http_api
        # How the bar's HTTP API is set: off (`disabled`, which still answers
        # but refuses everything), open (`enabled`), or behind a key (`key`).
        # A password means a key.
        self.password = password
        self.mode = mode or ("key" if password is not None else "enabled")
        # Reached over its USB link, where the mode above does not apply:
        # the firmware lets a request without a token through.
        self.usb = usb
        # What the client was built with, the tokens the bar honours (only
        # looked at behind a key), and the ones revoked.
        self.token: str | None = None
        self.valid_tokens = {f"token-for-{device_id}"}
        self.revoked: list[str] = []
        # What the last minted token was called.
        self.minted = ""
        self.closed = False
        self.inputs: list[Any] = []
        self.drawn: list[Any] = []
        # What was cleared, and what each application has up: the ids.
        self.cleared: list[Any] = []
        self.screen: dict[str, set[str]] = {}

    def _refuse_if_off(self) -> None:
        if not self.http_api:
            # What a bar with its HTTP API switched off does: it keeps
            # announcing itself over mDNS and answers nothing.
            raise BusyBarRequestError(
                "All connection attempts failed",
                method="POST",
                path="/api/access/tokens",
            )

    def _refuse(self) -> None:
        raise BusyBarAPIError("Forbidden", status_code=403)

    def _check_token(self) -> None:
        """
        What the bar does with a request: nothing when it is open, a refusal
        when it is behind a key and the token is not one it knows.
        """
        if self.usb and self.token is None:
            return
        if self.mode == "disabled":
            self._refuse()
        if self.mode == "key" and self.token not in {*self.valid_tokens, self.password}:
            self._refuse()

    async def access_token_mint(self, name: str) -> Any:
        self._refuse_if_off()
        if not self.usb or self.token is not None:
            if self.mode == "disabled":
                self._refuse()
            if self.mode == "key" and self.token != self.password:
                self._refuse()
        self.minted = name
        return MagicMock(token=f"token-for-{self.device_id}", short_id="abcd")

    async def access(self) -> Any:
        self._refuse_if_off()
        return types.HttpAccessInfo(mode=self.mode)

    async def transport(self) -> Any:
        self._refuse_if_off()
        return types.NetworkInterfaceInfo(type="usb" if self.usb else "wifi")

    async def access_tokens_list(self) -> Any:
        self._refuse_if_off()
        self._check_token()
        return types.AccessTokensInfo(tokens=[])

    async def access_tokens_revoke(self, short_id: str) -> Any:
        self._refuse_if_off()
        self.revoked.append(short_id)
        return types.SuccessResponse(result="OK")

    async def aclose(self) -> None:
        self.closed = True

    # What the poll asks for, answered with the library's own models
    # rather than mocks: an entity showing a mock is a test that passes
    # while Home Assistant cannot serialise its own state machine.
    async def input(self, key: Any) -> Any:
        """
        A key press, as the bar's HTTP API takes one. Recorded rather than
        acted on: the firmware answers a press with an event on the state
        stream, which the tests feed in themselves when they want one.
        """
        self._refuse_if_off()
        self.inputs.append(key)

    async def display_clear(
        self, *, element_ids: Any = None, application_name: str = "", **_: Any
    ) -> Any:
        """
        Take elements off the screen the way the firmware does: nothing up is
        a 400, and so is naming an element that is not up - the whole request
        refused, not the part that was wrong.
        """
        self._refuse_if_off()
        up = self.screen.setdefault(application_name, set())
        if not up:
            raise BusyBarAPIError(
                "this application_name is currently not displaying anything",
                status_code=400,
            )
        if element_ids is not None and not set(element_ids) <= up:
            raise BusyBarAPIError("one of element_ids is non-existent", status_code=400)
        self.cleared.append(None if element_ids is None else list(element_ids))
        if element_ids is None:
            up.clear()
        else:
            up -= set(element_ids)
        return types.SuccessResponse(result="OK")

    async def display_draw(self, display_data: Any, **_: Any) -> Any:
        """
        Keep what was drawn, as the model the library built for the bar.
        """
        self._refuse_if_off()
        self.drawn.append(display_data)
        self.screen.setdefault(display_data.application_name, set()).update(
            element.id for element in display_data.elements
        )
        return MagicMock()

    # What the bar says its API is: current, so nothing is refused for
    # being too new for it.
    device_api_version = "27.10.0"

    async def name(self) -> types.DeviceNameResponse:
        self._refuse_if_off()
        return types.DeviceNameResponse(name=self.bar_name)

    async def smart_home_switch(self) -> Any:
        self._refuse_if_off()
        return MagicMock(state=False)

    async def display_brightness(self) -> types.DisplayBrightnessInfo:
        self._refuse_if_off()
        return types.DisplayBrightnessInfo(front="50", back="50")

    async def time_timezone_info(self) -> Any:
        self._refuse_if_off()
        return MagicMock(name_="Europe/Belgrade", name="Europe/Belgrade")

    async def update_status(self) -> types.UpdateStatus:
        self._refuse_if_off()
        return types.UpdateStatus(
            install=types.UpdateInstallStatus(action="none", event="none", status="ok"),
            check=types.UpdateCheckStatus(status="not_available", available_version=""),
        )

    async def update_autoupdate(self) -> Any:
        self._refuse_if_off()
        return MagicMock(enabled=False)

    async def busy_profile(self, slot: str) -> types.BusyProfile:
        self._refuse_if_off()
        return types.BusyProfile(
            sort_order=0,
            title=slot.upper(),
            id=f"00000000-0000-0000-0000-00000000000{'0' if slot == 'busy' else '2'}",
            timer_settings=types.BusyTimerSimpleSettings(
                type="SIMPLE", total_time_ms=25 * 60 * 1000
            ),
            busy_bar_settings=types.BusyBarSettings(
                theme="busy", show_work_phase_only=False, trigger_smart_home=True
            ),
            profile_timestamp_ms=1,
        )

    # A few assets, in both places a bar keeps them: what the firmware
    # shipped, and what an application uploaded.
    SHIPPED = {
        "/ext/apps_assets/shared/images": ["clock_5x5.image", "dt_coffee.image"],
        "/ext/apps_assets/shared/sounds": ["volume_change.snd"],
        "/ext/apps_assets/shared/fonts": ["busy_tiny.font"],
        "/ext/apps_assets/busy/animations": ["progress_busy_41x16.anim"],
    }
    THEMES = ["dnd", "meeting"]
    UPLOADS = {"home_assistant": ["logo.png"]}

    async def storage_read(self, path: str) -> bytes:
        """
        A picture, as far as anything reading its header can tell.

        The layout reads the size out of the file - a PNG's IHDR, the
        firmware format's own header - so a fake that answers with
        anything shorter is refused for the right reason and the wrong
        test fails.
        """
        self._refuse_if_off()
        if path.endswith(".png"):
            return (
                b"\x89PNG\r\n\x1a\n"
                + (13).to_bytes(4, "big")
                + b"IHDR"
                + (8).to_bytes(4, "big")
                + (8).to_bytes(4, "big")
                + b"\x08\x02\x00\x00\x00"
            )
        return b"BUSY" + (8).to_bytes(2, "little") + (8).to_bytes(2, "little")

    async def storage_list(self, path: str) -> types.StorageList:
        self._refuse_if_off()
        if path in self.SHIPPED:
            return types.StorageList(
                list=[
                    types.StorageFileElement(type="file", name=name, size=64)
                    for name in self.SHIPPED[path]
                ]
            )
        if path == "/ext/apps_assets/busy/themes":
            return types.StorageList(
                list=[
                    types.StorageDirElement(type="dir", name=name)
                    for name in self.THEMES
                ]
            )
        if path == "/ext/user_assets":
            return types.StorageList(
                list=[
                    types.StorageDirElement(type="dir", name=name)
                    for name in self.UPLOADS
                ]
            )
        application = path.removeprefix("/ext/user_assets/")
        if application in self.UPLOADS:
            return types.StorageList(
                list=[
                    types.StorageFileElement(type="file", name=name, size=64)
                    for name in self.UPLOADS[application]
                ]
            )
        return types.StorageList(list=[])

    async def stream_status_ws(self, **_: Any):
        # A stream that stays open and says nothing, which is what a bar
        # with nothing happening on it does.
        self._refuse_if_off()
        while True:
            await asyncio.sleep(3600)
            yield {}

    def __getattr__(self, item: str) -> Any:
        # Anything else a test happens to reach for.
        return AsyncMock(return_value=MagicMock())


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """
    Load `custom_components.busy` at all. Home Assistant refuses to
    without this.
    """


@pytest.fixture
def bars() -> dict[str, FakeBar]:
    """
    The bars this test has, keyed by the address they answer at.
    """
    return {PROD_HOST: FakeBar()}


@pytest.fixture
def discovered() -> list[BusyBarDevice]:
    """
    What an mDNS scan finds. A test rewrites this to move a bar.
    """
    return [make_device()]


@pytest.fixture
def busy_network(
    bars: dict[str, FakeBar], discovered: list[BusyBarDevice]
) -> Iterator[None]:
    """
    Put the fake bars behind every way the integration reaches for one.

    Both the client the integration builds from a remembered address and
    the one a discovered device builds for itself end up here, so a test
    can say "this address answers and that one does not" and have both
    paths agree.
    """

    def client_for(host: str, **kwargs: Any) -> FakeBar:
        bar = bars.get(str(host))
        if bar is None:
            # Nothing at that address: the same failure a wrong or stale
            # address gives.
            bar = FakeBar(host=str(host), http_api=False)
        bar.token = kwargs.get("token")
        return bar

    def client_from_device(self: BusyBarDevice, affinity=None, **kwargs: Any) -> Any:
        address = self.get_address(affinity)
        return None if address is None else client_for(address, **kwargs)

    with (
        patch("custom_components.busy.connection.AsyncBusyBar", side_effect=client_for),
        patch(
            "custom_components.busy.config_flow.AsyncBusyBar", side_effect=client_for
        ),
        patch("custom_components.busy.AsyncBusyBar", side_effect=client_for),
        patch.object(BusyBarDevice, "to_async_client", client_from_device),
        patch(
            "custom_components.busy.connection.async_discover_busy",
            AsyncMock(side_effect=lambda hass: list(discovered)),
        ),
        patch(
            "custom_components.busy.config_flow.async_discover_busy",
            AsyncMock(side_effect=lambda hass: list(discovered)),
        ),
    ):
        yield


@pytest.fixture
def quiet_snapshot() -> Iterator[None]:
    """
    A bar with nothing happening on it, as the first poll sees it.

    Collecting a real snapshot means two dozen calls whose answers these
    tests do not care about; what they care about is that entities exist
    and can be driven.
    """
    with patch(
        "custom_components.busy.coordinator.collect_device_snapshot",
        AsyncMock(return_value=DeviceSnapshot(name=PROD_NAME)),
    ):
        yield


@pytest.fixture
def no_setup() -> Iterator[AsyncMock]:
    """
    Keep a flow test to the flow.

    Creating an entry otherwise starts the whole integration - poll,
    stream, entities - which is a different subject with its own tests.
    """
    with patch(
        "custom_components.busy.async_setup_entry", AsyncMock(return_value=True)
    ) as setup:
        yield setup


@pytest.fixture
def prod_entry() -> MockConfigEntry:
    """
    A bar already added, the way the flow leaves it.
    """
    return MockConfigEntry(
        domain=DOMAIN,
        title=PROD_NAME,
        unique_id=PROD_ID,
        data={
            CONF_DEVICE_ID: PROD_ID,
            CONF_TOKEN: "token-for-" + PROD_ID,
            CONF_HOST: PROD_HOST,
        },
    )


@pytest.fixture
async def bar(hass, prod_entry, bars, busy_network, quiet_snapshot) -> FakeBar:
    """
    The bar already added and set up, with everything the integration makes
    for it: what most tests want to drive.
    """
    bars[PROD_HOST] = FakeBar()
    prod_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(prod_entry.entry_id)
    await hass.async_block_till_done()
    return bars[PROD_HOST]


@pytest.fixture
def device_id(hass, bar, prod_entry) -> str:
    """The Home Assistant device id of the bar, which is what a target takes."""
    registry = dr.async_get(hass)
    return dr.async_entries_for_config_entry(registry, prod_entry.entry_id)[0].id


@pytest.fixture
def act(hass, device_id):
    """
    Call an action of the integration on the bar, as an automation would.
    """

    async def call(action: str, *, response: bool = False, **data: Any) -> Any:
        return await hass.services.async_call(
            DOMAIN,
            action,
            {"device_id": device_id, **data},
            blocking=True,
            return_response=response,
        )

    return call


@pytest.fixture
def entity_id(hass, bar):
    """The entity id of the bar's entity with a translation key (`switch`...)."""

    def find(domain: str, key: str) -> str:
        entry = er.async_get(hass)
        return next(
            e.entity_id
            for e in entry.entities.values()
            if e.domain == domain and e.translation_key == key
        )

    return find
