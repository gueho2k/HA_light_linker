"""Tests for v0.7: room groups follow the room, segments count once, moved lamps are seen."""

from __future__ import annotations

from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.light_linker.data import DATA_ENGINE

from .test_v04 import HUE, HUE_TYPES, create, fire, no_debounce, src, ws  # noqa: F401


def _lamp(hass, entry, area_id, ident, segments=0):
    dev = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("mqtt", ident)}, name=ident,
    )
    dr.async_get(hass).async_update_device(dev.id, area_id=area_id)
    ents = er.async_get(hass)
    main = ents.async_get_or_create("light", "mqtt", ident, device_id=dev.id, config_entry=entry, suggested_object_id=ident)
    hass.states.async_set(main.entity_id, "on")
    for n in range(1, segments + 1):
        seg = ents.async_get_or_create(
            "light", "mqtt", f"{ident}_seg{n}", device_id=dev.id, config_entry=entry,
            suggested_object_id=f"{ident}_segment_{n}", original_name=f"Segment {n}",
        )
        hass.states.async_set(seg.entity_id, "on")
    return dev, main.entity_id


async def test_room_group_follows_area(hass, setup_ll, hass_ws_client, no_debounce) -> None:
    """'Wohnzimmer alle' as room group: a lamp moved into the room is switched too."""
    mqtt = MockConfigEntry(domain="mqtt", data={})
    mqtt.add_to_hass(hass)
    areas = ar.async_get(hass)
    wz = areas.async_create("Wohnzimmer").id
    ez = areas.async_create("Esszimmer").id
    _, sofa = _lamp(hass, mqtt, wz, "sofa")
    _, strip = _lamp(hass, mqtt, wz, "strip", segments=3)
    moved_dev, moved = _lamp(hass, mqtt, ez, "esszimmer_035")
    _, steh = _lamp(hass, mqtt, wz, "stehlampe")
    hass.states.async_set(HUE, "unknown", {"event_types": HUE_TYPES})
    calls = async_mock_service(hass, "light", "turn_off")

    _, msg = await ws(hass_ws_client, hass, {"type": "light_linker/groups/save", "group": {
        "name": "Wohnzimmer alle", "area_id": wz, "follow_area": True, "exclude": [steh], "members": [],
    }})
    assert msg["success"], msg
    group_id = msg["result"]["group"]["id"]
    engine = hass.data[DATA_ENGINE]
    assert engine.group_members(group_id) == [sofa, strip]  # no segments, Stehlampe left out

    await create(hass_ws_client, hass, {
        "name": "Alles aus", "profile": "custom", "sources": [src(HUE)],
        "targets": {"entity_id": [], "area_id": [], "group_id": [group_id]},
        "bindings": [{"button": None, "event": "press", "action": "off"}],
    })
    dr.async_get(hass).async_update_device(moved_dev.id, area_id=wz)  # the lamp moves for Christmas
    await hass.async_block_till_done()
    fire(hass, HUE, "press_release", HUE_TYPES)
    await hass.async_block_till_done()
    switched = {e for c in calls for e in (c.data["entity_id"] if isinstance(c.data["entity_id"], list) else [c.data["entity_id"]])}
    assert switched == {sofa, strip, moved}


async def test_fixed_group_reports_lamps_missing_from_room(hass, setup_ll, hass_ws_client) -> None:
    """A fixed group with a room lists lamps that moved into the room later."""
    mqtt = MockConfigEntry(domain="mqtt", data={})
    mqtt.add_to_hass(hass)
    wz = ar.async_get(hass).async_create("Wohnzimmer").id
    _, sofa = _lamp(hass, mqtt, wz, "sofa")
    _, neu = _lamp(hass, mqtt, wz, "neu")
    _, msg = await ws(hass_ws_client, hass, {"type": "light_linker/groups/save", "group": {
        "name": "Sofa", "area_id": wz, "members": [sofa],
    }})
    assert msg["success"], msg
    _, msg = await ws(hass_ws_client, hass, {"type": "light_linker/groups/list"})
    group = msg["result"]["groups"][0]
    assert group["missing"] == [neu]
    assert group["follow_area"] is False


async def test_room_group_needs_room(hass, setup_ll, hass_ws_client) -> None:
    _, msg = await ws(hass_ws_client, hass, {"type": "light_linker/groups/save", "group": {
        "name": "Raum", "follow_area": True, "members": [],
    }})
    assert not msg["success"]


async def test_start_script_and_automation(hass, setup_ll, hass_ws_client, no_debounce) -> None:
    """A key can start a script or an automation (action 'scene' takes any of them)."""
    hass.states.async_set(HUE, "unknown", {"event_types": HUE_TYPES})
    hass.states.async_set("script.gute_nacht", "off")
    hass.states.async_set("automation.kino", "on")
    scripts = async_mock_service(hass, "script", "turn_on")
    autos = async_mock_service(hass, "automation", "trigger")
    await create(hass_ws_client, hass, {
        "name": "Starten", "profile": "custom", "sources": [src(HUE)],
        "targets": {"entity_id": [], "area_id": []},
        "bindings": [
            {"button": None, "event": "press", "action": "scene", "scene": "script.gute_nacht"},
            {"button": None, "event": "hold", "action": "scene", "scene": "automation.kino"},
        ],
    })
    fire(hass, HUE, "press_release", HUE_TYPES)
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in scripts] in (["script.gute_nacht"], [["script.gute_nacht"]])
    assert not autos
    fire(hass, HUE, "hold", HUE_TYPES)
    await hass.async_block_till_done()
    assert len(autos) == 1
