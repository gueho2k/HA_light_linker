"""Effects: what the lamp or its integration offers is used, what is missing is made here.

- effect:      a named effect of the lamp (light effect_list) or a scene of the
               device (a select entity such as Govee "Scene").
- color loop:  the lamp's own colour loop if it has one, otherwise Light Linker
               sends the next colour every few seconds with a transition of the
               same length, so the lamp fades smoothly by itself.
- segments:    LED strips with one light entity per segment get a pattern
               (rainbow, gradient, one colour) spread over their segments.
- daylight:    the white tone follows the sun (warm at night, cool at noon).
"""

from __future__ import annotations

import asyncio
import colorsys
import logging
import re
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_ON
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

if TYPE_CHECKING:
    from .engine import Engine
    from .models import Link

_LOGGER = logging.getLogger(__name__)

COLOR_MODES = {"hs", "xy", "rgb", "rgbw", "rgbww"}
TEMP_MODES = {"color_temp"}
NATIVE_LOOP = re.compile(r"colou?r\s*_?loop|rainbow|regenbogen", re.I)
STOP_EFFECTS = ("stop_effect", "stop_hue_effect", "none", "None", "off", "Off", "finish_effect")
LOOP_STEPS = 12
FOLLOW_EVERY_S = 300
FOLLOW_TRANSITION_S = 60
MANUAL_TOLERANCE_K = 150
_NUMBER = re.compile(r"(\d+)\s*$")


def can_color(state: Any) -> bool:
    """The lamp can show colours."""
    modes = set((state.attributes.get("supported_color_modes") or []) if state else [])
    return bool(modes & COLOR_MODES)


def can_white(state: Any) -> bool:
    """The lamp can change its white tone."""
    modes = set((state.attributes.get("supported_color_modes") or []) if state else [])
    return bool(modes & (TEMP_MODES | COLOR_MODES))


def pattern_colors(pattern: str, colors: list[list[int]], count: int) -> list[list[int]]:
    """Colours for count segments."""
    if count <= 0:
        return []
    if pattern == "rainbow":
        return [_hsv(i / count) for i in range(count)]
    stops = [c for c in colors if isinstance(c, (list, tuple)) and len(c) == 3] or [[255, 147, 41]]
    if pattern == "solid" or len(stops) == 1:
        return [list(stops[0]) for _ in range(count)]
    result = []
    for i in range(count):
        pos = i / max(count - 1, 1) * (len(stops) - 1)
        low = int(pos)
        high = min(low + 1, len(stops) - 1)
        frac = pos - low
        result.append([round(stops[low][k] + (stops[high][k] - stops[low][k]) * frac) for k in range(3)])
    return result


def _hsv(hue: float) -> list[int]:
    r, g, b = colorsys.hsv_to_rgb(hue % 1.0, 1.0, 1.0)
    return [round(r * 255), round(g * 255), round(b * 255)]


def daylight_kelvin(hass: HomeAssistant, warm_k: int, cold_k: int) -> int:
    """White tone for now: warm below the horizon, coolest from 30° sun elevation."""
    sun = hass.states.get("sun.sun")
    elevation = None
    if sun is not None:
        try:
            elevation = float(sun.attributes.get("elevation"))
        except (TypeError, ValueError):
            elevation = None
    if elevation is None:
        # no sun integration: a simple day curve by the clock
        from homeassistant.util import dt as dt_util  # noqa: PLC0415

        hour = dt_util.now().hour + dt_util.now().minute / 60
        frac = max(0.0, 1 - abs(hour - 13) / 6)
    else:
        frac = min(1.0, max(0.0, (elevation + 6) / 36))
    return round(warm_k + (cold_k - warm_k) * frac)


class Effects:
    """Running colour loops and daylight following."""

    def __init__(self, engine: Engine) -> None:
        """Initialize."""
        self.engine = engine
        self.hass = engine.hass
        self._loops: dict[tuple[str, str], tuple[asyncio.Task | None, list[str], list[str]]] = {}
        self._own: set[str] = set()
        # entity -> kelvin last set by daylight
        self.daylight_sent: dict[str, int] = {}

    # ------------------------------------------------------------ effect / scene

    def options_for(self, entity_id: str) -> list[dict[str, str]]:
        """Effects of a lamp and scenes of its device, for the panel."""
        result: list[dict[str, str]] = []
        state = self.hass.states.get(entity_id)
        for name in (state.attributes.get("effect_list") or []) if state else []:
            if name in STOP_EFFECTS:
                continue
            result.append({"value": str(name), "kind": "Effekt"})
        for select in self._scene_selects(entity_id):
            sel = self.hass.states.get(select)
            for option in (sel.attributes.get("options") or []) if sel else []:
                if not any(r["value"] == option for r in result):
                    result.append({"value": str(option), "kind": "Szene"})
        return result

    def _scene_selects(self, entity_id: str) -> list[str]:
        """Select entities of the same device that choose a scene or effect."""
        ent_reg = er.async_get(self.hass)
        entry = ent_reg.async_get(entity_id)
        if entry is None or not entry.device_id:
            return []
        found = []
        for item in er.async_entries_for_device(ent_reg, entry.device_id):
            if item.domain != "select" or item.disabled_by:
                continue
            text = " ".join(str(v) for v in (item.translation_key, item.original_name, item.name, item.entity_id) if v)
            if re.search(r"scene|szene|effect|effekt", text, re.I) and not re.search(r"music|musik", text, re.I):
                found.append(item.entity_id)
        return found

    async def async_effect(self, link: Link, lights: list[str], effect: str, context: Context) -> None:
        """Start an effect or scene on every lamp that offers it."""
        if not effect:
            return
        wanted = effect.lower()
        for entity_id in lights:
            state = self.hass.states.get(entity_id)
            names = [str(n) for n in (state.attributes.get("effect_list") or [])] if state else []
            match = next((n for n in names if n.lower() == wanted), None)
            if match:
                await self.engine.async_light_on(link, [entity_id], {"effect": match}, context)
                continue
            for select in self._scene_selects(entity_id):
                sel = self.hass.states.get(select)
                options = [str(o) for o in (sel.attributes.get("options") or [])] if sel else []
                option = next((o for o in options if o.lower() == wanted), None)
                if option:
                    if state is not None and state.state != STATE_ON:
                        await self.engine.async_light_on(link, [entity_id], {}, context)
                    await self.engine.call("select", "select_option", [select], {"option": option}, context)
                    break

    # ---------------------------------------------------------------- colour loop

    def loop_running(self, link_id: str, binding_id: str) -> bool:
        """A loop of this binding is running."""
        return (link_id, binding_id) in self._loops

    async def async_toggle_loop(
        self, link: Link, binding: dict[str, Any], lights: list[str], context: Context
    ) -> None:
        """First press starts the loop, the next one stops it."""
        key = (link.id, binding["id"])
        if key in self._loops:
            await self.async_stop_loop(key, context)
            return
        settings = binding.get("loop") or {}
        step_s = float(settings.get("step_s", 5))
        colors = [c for c in (settings.get("colors") or []) if len(c) == 3]
        lights = [e for e in lights if can_color(self.hass.states.get(e))]
        if not lights:
            return
        native, made = [], []
        for entity_id in lights:
            state = self.hass.states.get(entity_id)
            names = [str(n) for n in (state.attributes.get("effect_list") or [])]
            loop = next((n for n in names if NATIVE_LOOP.search(n)), None) if not colors else None
            if loop:
                native.append(entity_id)
                await self.engine.async_light_on(link, [entity_id], {"effect": loop}, context)
            else:
                made.append(entity_id)
        task = None
        if made:
            task = self.engine.entry.async_create_background_task(
                self.hass, self._run_loop(key, link, made, step_s, colors), f"light_linker loop {link.name}"
            )
        self._loops[key] = (task, native, made)

    async def async_stop_loop(self, key: tuple[str, str], context: Context | None = None) -> None:
        """Stop one loop; the lamps stay on in their current colour."""
        task, native, _made = self._loops.pop(key, (None, [], []))
        if task:
            task.cancel()
        for entity_id in native:
            state = self.hass.states.get(entity_id)
            names = [str(n) for n in (state.attributes.get("effect_list") or [])] if state else []
            stop = next((s for s in STOP_EFFECTS if s in names), None)
            if stop and state is not None and state.state == STATE_ON:
                await self.engine.call("light", "turn_on", [entity_id], {"effect": stop}, context or Context())

    @callback
    def stop_link(self, link_id: str) -> None:
        """A link is changed or removed: its loops end."""
        for key in [k for k in self._loops if k[0] == link_id]:
            task, _native, _made = self._loops.pop(key)
            if task:
                task.cancel()

    @callback
    def stop_all(self) -> None:
        """Shutdown."""
        for task, _native, _made in self._loops.values():
            if task:
                task.cancel()
        self._loops.clear()

    async def _run_loop(self, key, link: Link, lights: list[str], step_s: float, colors: list[list[int]]) -> None:
        sequence = colors or [_hsv(i / LOOP_STEPS) for i in range(LOOP_STEPS)]
        index = 0
        try:
            while True:
                alive = [e for e in lights if (st := self.hass.states.get(e)) is not None and st.state == STATE_ON]
                if index and not alive:
                    break  # switched off: the loop ends
                targets = alive if index else lights
                context = Context()
                await self.engine.call(
                    "light", "turn_on", targets,
                    {"rgb_color": sequence[index % len(sequence)], "transition": step_s}, context,
                )
                index += 1
                await asyncio.sleep(step_s)
        except asyncio.CancelledError:
            raise
        finally:
            current = self._loops.get(key)
            if current and current[0] is asyncio.current_task():
                self._loops.pop(key, None)

    # ------------------------------------------------------------------ segments

    def segments_of(self, entity_id: str) -> list[str]:
        """Segment entities of a strip, in order (empty for normal lamps)."""
        ent_reg = er.async_get(self.hass)
        entry = ent_reg.async_get(entity_id)
        if entry is None or not entry.device_id:
            return []
        items = [
            e for e in er.async_entries_for_device(ent_reg, entry.device_id)
            if e.domain == "light" and e.disabled_by is None and e.entity_id != entity_id
        ]
        named = [e for e in items if (e.name or e.original_name)]
        if not named or (entry.name or entry.original_name):
            return []

        def order(item: er.RegistryEntry) -> tuple[int, str]:
            match = _NUMBER.search(item.name or item.original_name or "")
            return (int(match.group(1)) if match else 9999, item.entity_id)

        return [e.entity_id for e in sorted(named, key=order)]

    async def async_segments(self, link: Link, lights: list[str], settings: dict[str, Any], context: Context) -> None:
        """Spread a pattern over the segments of each strip."""
        pattern = settings.get("pattern", "rainbow")
        colors = settings.get("colors") or []
        for entity_id in lights:
            segments = self.segments_of(entity_id)
            if not segments:
                first = pattern_colors(pattern, colors, 1)[0]
                await self.engine.async_light_on(link, [entity_id], {"rgb_color": first}, context)
                continue
            state = self.hass.states.get(entity_id)
            if state is None or state.state != STATE_ON:
                await self.engine.async_light_on(link, [entity_id], {}, context)
            for segment, rgb in zip(segments, pattern_colors(pattern, colors, len(segments)), strict=False):
                await self.engine.call("light", "turn_on", [segment], {"rgb_color": rgb}, context)

    # ------------------------------------------------------------------ daylight

    def daylight_data(self, link: Link) -> dict[str, Any] | None:
        """color_temp_kelvin for switching on now, if the link follows the sun."""
        day = link.options.get("daylight") or {}
        if not day.get("enabled"):
            return None
        return {"color_temp_kelvin": daylight_kelvin(self.hass, day["warm_k"], day["cold_k"])}

    @callback
    def remember_daylight(self, lights: list[str], kelvin: int) -> None:
        """These lamps were switched on with the daylight tone."""
        for entity_id in lights:
            if can_white(self.hass.states.get(entity_id)):
                self.daylight_sent[entity_id] = kelvin

    async def async_follow(self) -> None:
        """Move lamps that are still on in the daylight tone to the tone of now."""
        for link in list(self.engine.links.values()):
            day = link.options.get("daylight") or {}
            if not (link.enabled and day.get("enabled") and day.get("follow")):
                continue
            kelvin = daylight_kelvin(self.hass, day["warm_k"], day["cold_k"])
            move = []
            for entity_id in self.engine.resolve_targets(link):
                sent = self.daylight_sent.get(entity_id)
                if sent is None:
                    continue
                state = self.hass.states.get(entity_id)
                if state is None or state.state != STATE_ON:
                    self.daylight_sent.pop(entity_id, None)
                    continue
                now_k = state.attributes.get("color_temp_kelvin")
                if not isinstance(now_k, (int, float)) or abs(now_k - sent) > MANUAL_TOLERANCE_K:
                    self.daylight_sent.pop(entity_id, None)  # changed by hand: leave it alone
                    continue
                if abs(kelvin - sent) >= 50:
                    move.append(entity_id)
            if move:
                await self.engine.call(
                    "light", "turn_on", move,
                    {"color_temp_kelvin": kelvin, "transition": FOLLOW_TRANSITION_S}, Context(),
                )
                for entity_id in move:
                    self.daylight_sent[entity_id] = kelvin
