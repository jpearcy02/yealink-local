"""YealinkClient against the fake phone (no Home Assistant needed)."""

from __future__ import annotations

from collections.abc import AsyncIterator

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from custom_components.yealink_local.pyyealink import (
    Command,
    ForwardMode,
    TransportType,
    YealinkAuthError,
    YealinkBlockedError,
    YealinkClient,
    YealinkNotConfirmedError,
)
from tests.fake_phone import PhoneSim


@pytest.fixture
async def phone() -> AsyncIterator[tuple[PhoneSim, TestServer]]:
    sim = PhoneSim()
    server = TestServer(sim.app())
    await server.start_server()
    yield sim, server
    await server.close()


@pytest.fixture
async def session() -> AsyncIterator[aiohttp.ClientSession]:
    async with aiohttp.ClientSession() as s:
        yield s


def make(session, server, password="secret") -> YealinkClient:
    return YealinkClient(session, f"{server.host}:{server.port}", "admin", password,
                         use_https=False)


async def test_detect_servlet(phone, session):
    sim, server = phone
    det = await make(session, server).detect()
    assert det.transport is TransportType.SERVLET
    assert det.model == "AX86R"
    assert det.firmware == "180.87.0.15"
    assert det.supports_status
    assert not sim.keys, "detection must never send an action key"


async def test_detect_blocked_404_without_challenge(phone, session):
    sim, server = phone
    sim.blocked = True
    with pytest.raises(YealinkBlockedError):
        await make(session, server).detect()


async def test_detect_bad_password(phone, session):
    _, server = phone
    with pytest.raises(YealinkAuthError):
        await make(session, server, password="wrong").detect()


@pytest.mark.parametrize("legacy", ["configmanapp", "cgiserver"])
async def test_detect_legacy(phone, session, legacy):
    sim, server = phone
    sim.legacy, sim.title = legacy, "Yealink T21P"
    det = await make(session, server).detect()
    assert det.transport == TransportType(legacy)
    assert not det.supports_status


async def test_status_parsing(phone, session):
    _, server = phone
    client = make(session, server)
    await client.detect()
    status = await client.get_status()
    assert status.dnd is False
    assert status.forwards[ForwardMode.NO_ANSWER].ring_times == 12
    assert status.accounts[0].user == "127"


async def test_set_config_uses_brackets_one_per_request(phone, session):
    sim, server = phone
    client = make(session, server)
    await client.detect()
    await client.set_config_verified({"features.dnd.allow": "1", "features.fwd.allow": "1"})
    assert sim.config["features.dnd.allow"] == "1"
    assert sim.config["features.fwd.allow"] == "1"
    sets = [r for r in sim.requests if "phonecfg=set" in r]
    assert len(sets) == 2 and all(r.endswith("]") and "phonecfg=set[&" in r for r in sets)


async def test_set_config_value_with_ampersand(phone, session):
    sim, server = phone
    client = make(session, server)
    await client.detect()
    url = "http://ha:8123/api/webhook/abc?e=dnd_on&mac=$mac&cid=$call_id"
    assert await client.provision_action_urls({"dnd_on": url}) == []
    assert sim.config["action_url.dnd_on"] == url


async def test_set_config_empty_value_rejected(phone, session):
    _, server = phone
    client = make(session, server)
    await client.detect()
    with pytest.raises(ValueError):
        await client.set_config("forward.always.target", "")


async def test_remote_control_prompt_pending(phone, session):
    sim, server = phone
    sim.prompt_accepted = False
    client = make(session, server)
    await client.detect()
    assert await client.verify_remote_control(settle=0.01, attempts=2) is False
    sim.prompt_accepted = True
    assert await client.verify_remote_control(settle=0.01, attempts=2) is True
    assert sim.config["features.dnd.enable"] == "0", "DND must be restored"
    assert sim.keys[-2:] == ["DNDOn", "DNDOff"]


async def test_forward_and_dial_paths(phone, session):
    sim, server = phone
    client = make(session, server)
    await client.detect()
    await client.set_forward(ForwardMode.ALWAYS, True, "125")
    assert sim.config["forward.always.enable"] == "1"
    await client.set_forward(ForwardMode.ALWAYS, False)
    assert sim.config["forward.always.enable"] == "0"
    await client.dial("+15551234")
    assert any("key=number=%2B15551234" in r for r in sim.requests)
    with pytest.raises(ValueError):
        await client.dial("12;reboot")


async def test_commands(phone, session):
    sim, server = phone
    client = make(session, server)
    await client.detect()
    await client.send_command(Command.DND_ON)
    await client.send_command(Command.HANGUP)
    assert sim.keys == ["DNDOn", "CALLEND"]


async def test_set_config_verified_detects_silent_ignore(phone, session):
    sim, server = phone
    client = make(session, server)
    await client.detect()
    sim.config["features.dnd.allow"] = "0"
    original = client.set_config

    async def broken(key, value):  # simulate the plain-form bug: phone ignores it
        await client._get_ok(f"/servlet?phonecfg=set&{key}={value}")

    client.set_config = broken  # type: ignore[method-assign]
    with pytest.raises(YealinkNotConfirmedError):
        await client.set_config_verified({"features.dnd.allow": "1"})
    client.set_config = original  # type: ignore[method-assign]


async def test_detect_follows_script_redirect_for_model(phone, session):
    """T21P E2 52.84.0.125 serves "/" as a JS redirect with no <title>."""
    sim, server = phone
    sim.js_root, sim.title, sim.firmware = True, "Yealink T21P_E2 Phone", "52.84.0.125"
    det = await make(session, server).detect()
    assert det.model == "T21P_E2"
    assert det.firmware == "52.84.0.125"
    assert not sim.keys


def test_model_regex():
    from custom_components.yealink_local.pyyealink.client import MODEL_RE
    for title, model in [("Yealink T21P_E2 Phone", "T21P_E2"), ("Yealink T46S", "T46S"),
                         ("Yealink AX83H Phone", "AX83H"), ("SIP-T46G", "T46G")]:
        assert MODEL_RE.search(title).group(1) == model
