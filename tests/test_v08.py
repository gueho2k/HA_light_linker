"""Tests for v0.8: room lists, device effects and scenes, colour loop, segments, daylight."""

from __future__ import annotations

import asyncio

from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from pytest_homeassistant_custom_component.common import MockConfigEntry, async_mock_service

from custom_components.light_linker import effects as fx
from custom_components.light_linker.data import DATA_ENGINE

from .test_v04 import HUE, HUE_TYPES, create, fire, no_debounce, src, ws  # noqa: F401
from .test_v07 import _lamp

COLOR = {"supported_color_modes": ["xy", "color_temp"]}


def _ids(calls):
    out = []
    for c in calls:
        e = c.data["entity_id"]
        out.extend(e if isinstance(e, list) else [e])
    return out


async def _press(hass, kind="press_release"):
    fire(hass, HUE, kind, HUE_TYPES)
    await hass.async_block_till_done()


async def _link(hass_ws_client, hass, targets, binding):
    hass.states.async_set(HUE, "unknown", {"event_types": HUE_TYPES})
    await create(hass_ws_client, hass, {
        "name": "Test", "profile": "custom", "sources": [src(HUE)],
        "targets": {"entity_id": [], "area_id": [], **targets},
        "bindings": [{"button": None, "event": "press", **binding}],
    })


async def test_room_with_exceptions(hass, setup_ll, hass_ws_client, no_debounce) -> None:
    """Room target: all lamps of the room, minus the ones unticked; a lamp moved in counts."""
    mqtt = MockConfigEntry(domain="mqtt", data={})
    mqtt.add_to_hass(hass)
    areas = ar.async_get(hass)
    wz, ez = areas.async_create("Wohnzimmer").id, areas.async_create("Esszimmer").id
    _, sofa = _lamp(hass, mqtt, wz, "sofa")
    _, steh = _lamp(hass, mqtt, wz, "steh")
    dev, neu = _lamp(hass, mqtt, ez, "neu")
    off = async_mock_service(hass, "light", "turn_off")
    await _link(hass_ws_client, hass, {"room_id": [wz], "exclude": [steh]}, {"action": "off"})
    dr.async_get(hass).async_update_device(dev.id, area_id=wz)
    await _press(hass)
    assert set(_ids(off)) == {sofa, neu}


async def test_effect_and_device_scene(hass, setup_ll, hass_ws_client, no_debounce) -> None:
    """A lamp's own effect is used; else a scene of its device (select entity)."""
    mqtt = MockConfigEntry(domain="govee", data={})
    mqtt.add_to_hass(hass)
    dev = dr.async_get(hass).async_get_or_create(config_entry_id=mqtt.entry_id, identifiers={("govee", "x")})
    ents = er.async_get(hass)
    strip = ents.async_get_or_create("light", "govee", "strip", device_id=dev.id, config_entry=mqtt, suggested_object_id="strip").entity_id
    scene = ents.async_get_or_create("select", "govee", "scene", device_id=dev.id, config_entry=mqtt, suggested_object_id="strip_scene", translation_key="govee_scene_select").entity_id
    hass.states.async_set(strip, "off", COLOR)
    hass.states.async_set(scene, "unknown", {"options": ["Aurora", "Weihnachten"]})
    hass.states.async_set("light.hue", "off", {**COLOR, "effect_list": ["candle", "colorloop", "stop_effect"]})
    on = async_mock_service(hass, "light", "turn_on")
    sel = async_mock_service(hass, "select", "select_option")
    await _link(hass_ws_client, hass, {"entity_id": [strip, "light.hue"]}, {"action": "effect", "effect": "weihnachten"})
    await _press(hass)
    assert [c.data["option"] for c in sel] == ["Weihnachten"]
    assert strip in _ids(on)  # switched on first
    _, msg = await ws(hass_ws_client, hass, {"type": "light_linker/lights/features", "entity_ids": [strip, "light.hue"]})
    feats = msg["result"]["lights"]
    assert {o["value"] for o in feats[strip]["effects"]} == {"Aurora", "Weihnachten"}
    assert [o["value"] for o in feats["light.hue"]["effects"]] == ["candle", "colorloop"]


async def test_color_loop_native_and_made(hass, setup_ll, hass_ws_client, no_debounce, monkeypatch) -> None:
    """Lamps with a colour loop get it in one command; others get colour steps; second press stops."""
    hass.states.async_set("light.hue", "on", {**COLOR, "effect_list": ["colorloop", "stop_effect"]})
    hass.states.async_set("light.plain", "on", COLOR)
    hass.states.async_set("light.white", "on", {"supported_color_modes": ["brightness"]})
    on = async_mock_service(hass, "light", "turn_on")
    await _link(hass_ws_client, hass, {"entity_id": ["light.hue", "light.plain", "light.white"]}, {"action": "color_loop", "loop": {"step_s": 1}})
    await _press(hass)
    await asyncio.sleep(0)
    await hass.async_block_till_done()
    data = [(c.data["entity_id"], dict(c.data)) for c in on]
    assert any(d.get("effect") == "colorloop" for _, d in data)
    assert any("rgb_color" in d and d.get("transition") == 1 for _, d in data)
    assert "light.white" not in _ids(on)
    engine = hass.data[DATA_ENGINE]
    assert engine.effects._loops
    await _press(hass)  # stop
    assert not engine.effects._loops
    assert any(c.data.get("effect") == "stop_effect" for c in on)


def test_pattern_colors() -> None:
    assert fx.pattern_colors("solid", [[1, 2, 3]], 3) == [[1, 2, 3]] * 3
    grad = fx.pattern_colors("gradient", [[0, 0, 0], [200, 100, 0]], 3)
    assert grad == [[0, 0, 0], [100, 50, 0], [200, 100, 0]]
    rainbow = fx.pattern_colors("rainbow", [], 6)
    assert rainbow[0] == [255, 0, 0] and len(rainbow) == 6


async def test_segments_spread(hass, setup_ll, hass_ws_client, no_debounce) -> None:
    """A strip with segment entities gets one colour per segment, in segment order."""
    mqtt = MockConfigEntry(domain="govee", data={})
    mqtt.add_to_hass(hass)
    wz = ar.async_get(hass).async_create("Wohnzimmer").id
    _, strip = _lamp(hass, mqtt, wz, "strip", segments=3)
    on = async_mock_service(hass, "light", "turn_on")
    await _link(hass_ws_client, hass, {"entity_id": [strip]}, {"action": "segments", "segments": {"pattern": "gradient", "colors": [[255, 0, 0], [0, 0, 255]]}})
    await _press(hass)
    segs = [(c.data["entity_id"], c.data.get("rgb_color")) for c in on if c.data.get("rgb_color")]
    assert [s[1] for s in segs] == [[255, 0, 0], [128, 0, 128], [0, 0, 255]]
    assert [s[0] for s in segs] == [[f"light.strip_segment_{n}"] for n in (1, 2, 3)] or [s[0] for s in segs] == [f"light.strip_segment_{n}" for n in (1, 2, 3)]


async def test_daylight_on_and_follow(hass, setup_ll, hass_ws_client, no_debounce) -> None:
    """Switched on: tone from the sun; while on it follows, until someone changes it by hand."""
    hass.states.async_set("sun.sun", "above_horizon", {"elevation": 30})
    hass.states.async_set("light.a", "off", COLOR)
    on = async_mock_service(hass, "light", "turn_on")
    hass.states.async_set(HUE, "unknown", {"event_types": HUE_TYPES})
    await create(hass_ws_client, hass, {
        "name": "Tag", "profile": "custom", "sources": [src(HUE)],
        "targets": {"entity_id": ["light.a"], "area_id": []},
        "options": {"daylight": {"enabled": True, "warm_k": 2200, "cold_k": 4500, "follow": True}},
        "bindings": [{"button": None, "event": "press", "action": "on"}],
    })
    await _press(hass)
    assert on[-1].data["color_temp_kelvin"] == 4500
    # evening: the lamp is still at the noon tone and follows
    hass.states.async_set("light.a", "on", {**COLOR, "color_temp_kelvin": 4500})
    hass.states.async_set("sun.sun", "below_horizon", {"elevation": -10})
    engine = hass.data[DATA_ENGINE]
    await engine.effects.async_follow()
    assert on[-1].data["color_temp_kelvin"] == 2200 and on[-1].data["transition"] == fx.FOLLOW_TRANSITION_S
    # changed by hand: no more following
    hass.states.async_set("light.a", "on", {**COLOR, "color_temp_kelvin": 6000})
    count = len(on)
    hass.states.async_set("sun.sun", "above_horizon", {"elevation": 30})
    await engine.effects.async_follow()
    assert len(on) == count


async def test_drawn_remote_maps_raw_events(hass, setup_ll, hass_ws_client, no_debounce) -> None:
    """Tastereditor: a remote with unknown event names gets keys; its raw events map to them."""
    ent = "event.unbekannt_action"
    types = ["button_1_click", "button_2_click", "button_2_hold", "button_2_release", "wheel_cw"]
    hass.states.async_set(ent, "unknown", {"event_types": types})
    hass.states.async_set("light.a", "off")
    hass.states.async_set("light.b", "off")
    on = async_mock_service(hass, "light", "turn_on")
    tog = async_mock_service(hass, "light", "toggle")
    key = f"event_entity:{ent}"
    _, msg = await ws(hass_ws_client, hass, {"type": "light_linker/devices/save", "device": {
        "name": "Mein Taster", "sources": [key],
        "frame": {"shape": "tall", "w": 64, "h": 140},
        "buttons": [
            {"id": "oben", "label": "▲", "x": 6, "y": 6, "w": 52, "h": 40, "slots": ["oben:press"]},
            {"id": "rad_r", "label": "↻", "kind": "wheel_right", "x": 6, "y": 50, "w": 52, "h": 40, "slots": ["rad_r:press"]},
        ],
        "events": {"button_1_click": "oben:press", "wheel_cw": "rad_r:press"},
    }})
    assert msg["success"], msg
    _, msg = await ws(hass_ws_client, hass, {"type": "light_linker/sources/list"})
    layout = next(s for s in msg["result"]["sources"] if s["key"] == key)["layout"]
    assert layout["custom"] and [b["id"] for b in layout["buttons"]][:2] == ["oben", "rad_r"]
    await create(hass_ws_client, hass, {
        "name": "Rad", "profile": "custom", "sources": [src(ent)],
        "targets": {"entity_id": ["light.a"], "area_id": []},
        "bindings": [
            {"button": "oben", "event": "press", "action": "on"},
            {"button": "rad_r", "event": "press", "action": "ramp_up", "targets": {"entity_id": ["light.b"]}},
        ],
    })
    fire(hass, ent, "button_1_click", types)
    await hass.async_block_till_done()
    assert "light.a" in _ids(on)
