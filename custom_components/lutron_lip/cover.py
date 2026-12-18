"""Support for Lutron shades and covers."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import time
import logging
from typing import Any


import voluptuous as vol

from homeassistant.components.cover import (
    ATTR_CURRENT_POSITION,
    ATTR_POSITION,
    ATTR_TILT_POSITION,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    SERVICE_CLOSE_COVER,
    SERVICE_OPEN_COVER,
    SERVICE_STOP_COVER,
    ATTR_ENTITY_ID
)

from homeassistant.components.cover import DOMAIN as COVER_DOMAIN

from homeassistant.core import HomeAssistant, callback, ServiceCall
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback, async_get_current_platform
import homeassistant.helpers.config_validation as cv
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.helpers.service import async_extract_entity_ids


from . import DOMAIN, LutronData
from .aiolip import TILT, Device, LutronController, Output
from .entity import LutronOutput
from .travelcalculator import TravelCalculator, TravelStatus

_LOGGER = logging.getLogger(__name__)

CONF_TRAVELLING_TIME_DOWN = "travelling_time_down"
CONF_TRAVELLING_TIME_UP = "travelling_time_up"
CONF_SEND_STOP_AT_ENDS = "send_stop_at_ends"
CONF_ALWAYS_CONFIDENT = "always_confident"

# Cover constants
ATTR_CONFIDENT = "confident"
ATTR_ACTION = "action"
ATTR_POSITION = "position"
ATTR_POSITION_TYPE = "position_type"
ATTR_POSITION_TYPE_CURRENT = "current"
ATTR_POSITION_TYPE_TARGET = "target"
ATTR_UNCONFIRMED_STATE = "unconfirmed_state"
SERVICE_SET_KNOWN_POSITION = "set_known_position"
SERVICE_SET_KNOWN_ACTION = "set_known_action"
SERVICE_SET_TRAVEL_SPEED = "set_travel_speed"
ATTR_SECONDS = "seconds"


POSITION_SCHEMA = cv.make_entity_service_schema(
    {
        vol.Required(ATTR_ENTITY_ID): cv.entity_ids,
        vol.Required(ATTR_POSITION): cv.positive_int,
        vol.Optional(ATTR_CONFIDENT, default=False): cv.boolean,
        vol.Optional(ATTR_POSITION_TYPE, default=ATTR_POSITION_TYPE_TARGET): cv.string,
    }
)


ACTION_SCHEMA = cv.make_entity_service_schema(
    {vol.Required(ATTR_ENTITY_ID): cv.entity_ids, vol.Required(ATTR_ACTION): cv.string}
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the Lutron cover platform.

    Adds shades from the Main Repeater associated with the config_entry as
    cover entities.
    Motors can use set_level only for closing (0) or opening(100), so we use Cover Time Based entity.
    """
    entry_data: LutronData = hass.data[DOMAIN][config_entry.entry_id]
    entities: list[CoverEntity] = []

    for device in entry_data.covers:
        if device.is_motor:
            entities.append(
                LutronCoverTimeBased(device, entry_data.controller, config_entry)
            )
        elif device.is_shade:
            entities.append(LutronCover(device, entry_data.controller, config_entry))
        elif device.is_venetian:
            entities.append(LutronVenetian(device, entry_data.controller, config_entry))

    async_add_entities(entities, True)

    # create services
    platform = async_get_current_platform()

    platform.async_register_entity_service(
        SERVICE_SET_KNOWN_POSITION, POSITION_SCHEMA, "set_known_position"
    )

    platform.async_register_entity_service(
        SERVICE_SET_KNOWN_ACTION, ACTION_SCHEMA, "set_known_action"
    )

    # A shade's travel speed set by hand, from how long a full open or close takes (Lutron shades only)
    platform.async_register_entity_service(
        SERVICE_SET_TRAVEL_SPEED,
        {vol.Required(ATTR_SECONDS): vol.All(vol.Coerce(float), vol.Range(min=2.5, max=100))},
        "async_set_travel_speed",
    )

    # Forwarder services under this integration domain to allow calling on groups
    # and have them applied to member Lutron cover entities.
    ent_reg = er.async_get(hass)

    def _expand_cover_groups(entity_ids: list[str]) -> list[str]:
        expanded: list[str] = []
        for eid in entity_ids:
            state = hass.states.get(eid)
            # Cover group entities (platform: group) expose a list of member entity_ids
            # in their state attributes under 'entity_id'.
            members = state.attributes.get("entity_id") if state else None
            if isinstance(members, (list, tuple)):
                expanded.extend(members)
            else:
                expanded.append(eid)
        # De-duplicate while preserving order
        seen = set()
        result: list[str] = []
        for eid in expanded:
            if eid not in seen:
                seen.add(eid)
                result.append(eid)
        return result

    def _filter_lutron_covers(entity_ids: list[str]) -> list[str]:
        filtered: list[str] = []
        for eid in entity_ids:
            ent = ent_reg.async_get(eid)
            if ent and ent.domain == COVER_DOMAIN and ent.platform == DOMAIN:
                filtered.append(eid)
        return filtered

    async def _prepare_forward(call: ServiceCall, debug_service_name: str) -> tuple[list[str] | None, dict | None]:
        # Start with any entities provided (will expand HA "group.*" via helper)
        base_ids = list(await async_extract_entity_ids(hass, call))
        if not base_ids and ATTR_ENTITY_ID in call.data:
            data_eids = call.data.get(ATTR_ENTITY_ID)
            if isinstance(data_eids, str):
                base_ids = [data_eids]
            elif isinstance(data_eids, (list, tuple)):
                base_ids = list(data_eids)

        # Expand cover group entities into their members
        expanded = _expand_cover_groups(base_ids)

        # Keep only this integration's cover entities
        targets = _filter_lutron_covers(expanded)
        if not targets:
            _LOGGER.debug(
                "No Lutron cover entities to forward %s to (input: %s)",
                debug_service_name, base_ids
            )
            return None, None

        payload = {k: v for k, v in call.data.items() if k != ATTR_ENTITY_ID}
        payload[ATTR_ENTITY_ID] = targets
        return targets, payload

    async def _forward_known_position(call: ServiceCall) -> None:
        targets, payload = await _prepare_forward(call, "set_known_position")
        if not targets:
            return

        component = (hass.data.get(DATA_INSTANCES) or {}).get(COVER_DOMAIN)
        if component is None:
            _LOGGER.debug("EntityComponent for domain %s not available", COVER_DOMAIN)
            return

        kwargs = {k: v for k, v in payload.items() if k != ATTR_ENTITY_ID}

        for eid in targets:
            ent = component.get_entity(eid)
            if not ent:
                _LOGGER.debug("Entity %s not found in %s component", eid, COVER_DOMAIN)
                continue
            method = getattr(ent, "set_known_position", None)
            if not method:
                _LOGGER.debug("Entity %s has no set_known_position method; skipping", eid)
                continue
            try:
                await method(**kwargs)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Failed set_known_position on %s", eid)

    async def _forward_known_action(call: ServiceCall) -> None:
        targets, payload = await _prepare_forward(call, "set_known_action")
        if not targets:
            return

        component = (hass.data.get(DATA_INSTANCES) or {}).get(COVER_DOMAIN)
        if component is None:
            _LOGGER.debug("EntityComponent for domain %s not available", COVER_DOMAIN)
            return

        kwargs = {k: v for k, v in payload.items() if k != ATTR_ENTITY_ID}

        for eid in targets:
            ent = component.get_entity(eid)
            if not ent:
                _LOGGER.debug("Entity %s not found in %s component", eid, COVER_DOMAIN)
                continue
            method = getattr(ent, "set_known_action", None)
            if not method:
                _LOGGER.debug("Entity %s has no set_known_action method; skipping", eid)
                continue
            try:
                await method(**kwargs)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Failed set_known_action on %s", eid)

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_KNOWN_POSITION,
        _forward_known_position,
        schema=POSITION_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_KNOWN_ACTION,
        _forward_known_action,
        schema=ACTION_SCHEMA,
    )


class LutronCoverTimeBased(LutronOutput, CoverEntity, RestoreEntity):
    """Representation of a Lutron motor.

    Code from the custom component https://github.com/Sdahl1234/home-assistant-custom-components-cover-rf-time-based/tree/master.
    MOTOR doesn't support level. We are using travel time to get the current state and to travel to a specific level.
    We don't use the callback with the level, because it's only 0 or 100, and we always get 100 when it stops.
    Motor should report action_numer = 17 for the travel_time, but it doesn't.
    """

    _attr_supported_features = (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.STOP
        | CoverEntityFeature.OPEN_TILT
        | CoverEntityFeature.CLOSE_TILT
        | CoverEntityFeature.SET_POSITION
    )
    _attr_is_closed = None
    _attr_current_cover_position = None
    _attr_assumed_state = True

    _target_position = 0

    def __init__(
        self,
        lutron_device: Device,
        controller: LutronController,
        config_entry: ConfigEntry,
    ) -> None:
        """Initialize the device."""
        super().__init__(lutron_device, controller)
        self._config_entry = config_entry
        self._always_confident = False
        self._send_stop_at_ends = True
        self._assume_uncertain_position = not self._always_confident
        self._processing_known_position = False
        self._unsubscribe_auto_updater = None
        self._travel_time_down = 5
        self._travel_time_up = 5
        self._state = None

        self.tc = TravelCalculator(self._travel_time_down, self._travel_time_up)

    async def async_added_to_hass(self) -> None:  # pylint: disable=hass-missing-super-call
        """Only cover position and confidence in that matters. The rest is calculated from this attribute."""
        old_state = await self.async_get_last_state()
        _LOGGER.debug(
            "%s async_added_to_hass :: oldState %s", self._attr_name, old_state
        )
        if (
            old_state is not None
            and self.tc is not None
            and (position := old_state.attributes.get(ATTR_CURRENT_POSITION))
            is not None
        ):
            self.tc.set_position(int(position))
        if (
            old_state is not None
            and (state := old_state.attributes.get(ATTR_UNCONFIRMED_STATE)) is not None
            and not self._always_confident
        ):
            if isinstance(state, bool):
                self._assume_uncertain_position = state
            else:
                self._assume_uncertain_position = str(state) == str(True)

        travel_time_key = f"cover.{self.device_name}_travel_time"
        travel_time_value = self._config_entry.options.get(travel_time_key, 5)
        # Assign the values
        self._travel_time_up = int(travel_time_value)
        self._travel_time_down = int(travel_time_value)
        self.tc = TravelCalculator(self._travel_time_down, self._travel_time_up)
        self.async_write_ha_state()

    def _handle_stop(self):
        """Handle stop button press."""
        if self.tc.is_traveling():
            _LOGGER.debug("%s: _handle_stop :: button stops cover", self._attr_name)
            self.tc.stop()
            self.stop_auto_updater()

    @property
    def unconfirmed_state(self):
        """Return the assume state as a string to persist through restarts."""
        return str(self._assume_uncertain_position)

    @property
    def extra_state_attributes(self):
        """Return the device state attributes."""

        attr = {"lutron_integration_id": self._lutron_device.integration_id}
        if self._travel_time_down is not None:
            attr[CONF_TRAVELLING_TIME_DOWN] = self._travel_time_down
        if self._travel_time_up is not None:
            attr[CONF_TRAVELLING_TIME_UP] = self._travel_time_up
        attr[ATTR_UNCONFIRMED_STATE] = str(self._assume_uncertain_position)
        return attr

    @property
    def current_cover_position(self):
        """Return the current position of the cover."""
        return self.tc.current_position()

    @property
    def is_opening(self):
        """Return if the cover is opening or not."""
        return (
            self.tc.is_traveling()
            and self.tc.travel_direction == TravelStatus.DIRECTION_UP
        )

    @property
    def is_closing(self):
        """Return if the cover is closing or not."""
        return (
            self.tc.is_traveling()
            and self.tc.travel_direction == TravelStatus.DIRECTION_DOWN
        )

    @property
    def is_closed(self):
        """Return if the cover is closed."""
        return self.tc.is_closed()

    @property
    def assumed_state(self) -> bool:
        """Return True unless we have set position with confidence through send_know_position service."""
        return self._assume_uncertain_position

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Move the cover to a specific position."""
        if ATTR_POSITION in kwargs:
            self._target_position = kwargs[ATTR_POSITION]
            _LOGGER.debug(
                "%s: async_set_cover_position: %d",
                self._attr_name,
                self._target_position,
            )
            await self.set_position(self._target_position)

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Turn the device close."""
        _LOGGER.debug("%s async_close_cover", self._attr_name)
        self.tc.start_travel_down()
        self._target_position = 0

        self.start_auto_updater()
        await self._execute_device_command(self._lutron_device.start_lowering)

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Turn the device open."""
        _LOGGER.debug(
            "%s: async_open_cover time: %s", self._attr_name, self._travel_time_down
        )
        self.tc.start_travel_up()
        self._target_position = 100

        self.start_auto_updater()
        await self._execute_device_command(self._lutron_device.start_raising)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        """Turn the device stop."""
        _LOGGER.debug("%s: async_stop_cover", self._attr_name)
        self._handle_stop()
        await self._execute_device_command(self._lutron_device.stop)

    async def set_position(self, position):
        """Move the cover to a specific position."""
        _LOGGER.debug("%s set_position", self._attr_name)
        current_position = self.tc.current_position()
        _LOGGER.debug(
            "%s set_position :: current_position: %d, new_position: %d",
            self._attr_name,
            current_position,
            position,
        )
        command = None
        if position < current_position:
            command = SERVICE_CLOSE_COVER
        elif position > current_position:
            command = SERVICE_OPEN_COVER
        if command is not None:
            self.start_auto_updater()
            self.tc.start_travel(position)
            _LOGGER.debug("%s: set_position :: command %s", self._attr_name, command)
            await self._async_handle_command(command)

    def start_auto_updater(self):
        """Start the autoupdater to update HASS while cover is moving."""
        _LOGGER.debug("%s: start_auto_updater", self._attr_name)
        if self._unsubscribe_auto_updater is None:
            _LOGGER.debug("%s: init _unsubscribe_auto_updater", self._attr_name)
            interval = timedelta(seconds=0.1)
            self._unsubscribe_auto_updater = async_track_time_interval(
                self.hass, self.auto_updater_hook, interval
            )

    @callback
    def auto_updater_hook(self, now):
        """Call for the autoupdater."""
        _LOGGER.debug("%s: auto_updater_hook", self._attr_name)
        self.async_schedule_update_ha_state()
        if self.position_reached():
            _LOGGER.debug("%s auto_updater_hook :: position_reached", self._attr_name)
            self.stop_auto_updater()
        self.hass.async_create_task(self.auto_stop_if_necessary())

    def stop_auto_updater(self):
        """Stop the autoupdater."""
        _LOGGER.debug("%s: stop_auto_updater", self._attr_name)
        if self._unsubscribe_auto_updater is not None:
            self._unsubscribe_auto_updater()
            self._unsubscribe_auto_updater = None

    def position_reached(self):
        """Return if cover has reached its final position."""
        return self.tc.position_reached()

    async def set_known_action(self, **kwargs):
        """This mimics cover movement without actually sending out commands to the covers."""
        action = kwargs[ATTR_ACTION]
        if action not in ["open", "close", "stop"]:
            raise ValueError("action must be one of open, close or stop.")
        if action == "stop":
            self._handle_stop()
            return
        if action == "open":
            self.tc.start_travel_up()
            self._target_position = 100
        if action == "close":
            self.tc.start_travel_down()
            self._target_position = 0
        self.start_auto_updater()

    async def set_known_position(self, **kwargs):
        """This lets you specify the position of the cover.

        confident: default false

        position_type
        1. target (default): cover will transition to position without triggering any start or stop action
        2. current: the current position is moved immediately to position and stops there
                (provided cover is not moving, otherwise will continue moving to original target)

        """
        position = kwargs[ATTR_POSITION]
        confident = kwargs[ATTR_CONFIDENT] if ATTR_CONFIDENT in kwargs else False
        position_type = (
            kwargs[ATTR_POSITION_TYPE]
            if ATTR_POSITION_TYPE in kwargs
            else ATTR_POSITION_TYPE_TARGET
        )
        if position_type not in [ATTR_POSITION_TYPE_TARGET, ATTR_POSITION_TYPE_CURRENT]:
            raise ValueError(
                ATTR_POSITION_TYPE + " must be one of %s, %s",
                ATTR_POSITION_TYPE_TARGET,
                ATTR_POSITION_TYPE_CURRENT,
            )
        _LOGGER.debug(
            "%s: set_known_position :: position  %d, confident %s, position_type %s, self.tc.is_traveling%s",
            self._attr_name,
            position,
            str(confident),
            position_type,
            str(self.tc.is_traveling()),
        )
        self._assume_uncertain_position = (
            not confident if not self._always_confident else False
        )
        self._processing_known_position = True
        if position_type == ATTR_POSITION_TYPE_TARGET:
            self._target_position = position
            position = self.current_cover_position

        if self.tc.is_traveling():
            self.tc.set_position(position)
            self.tc.start_travel(self._target_position)
            self.start_auto_updater()
        else:
            if position_type == ATTR_POSITION_TYPE_TARGET:
                self.tc.set_position(self._target_position)
                self.tc.start_travel(self._target_position)
                self.start_auto_updater()
            else:
                _LOGGER.debug(
                    "%s:set_known_position :: non_traveling position  %d, confident %s, position_type %s",
                    self._attr_name,
                    position,
                    str(confident),
                    position_type,
                )
                self.tc.set_position(position)

    async def auto_stop_if_necessary(self):
        """Do auto stop if necessary."""
        current_position = self.tc.current_position()
        if self.position_reached() and not self._processing_known_position:
            self.tc.stop()
            if 0 < current_position < 100:
                _LOGGER.debug(
                    "%s: auto_stop_if_necessary :: current_position between 1 and 99 :: calling stop command",
                    self._attr_name,
                )
                await self._async_handle_command(SERVICE_STOP_COVER)
            elif self._send_stop_at_ends:
                _LOGGER.debug(
                    "%s: auto_stop_if_necessary :: send_stop_at_ends :: calling stop command",
                    self._attr_name,
                )
                await self._async_handle_command(SERVICE_STOP_COVER)

    async def _async_handle_command(self, command, *args):
        """Manage cover.* triggered command. Reset assumed state and known_position processing and execute."""
        self._assume_uncertain_position = not self._always_confident
        self._processing_known_position = False
        cmd = "UNKNOWN"
        if command == "close_cover":
            cmd = "DOWN"
            self._state = False
            await self._execute_device_command(self._lutron_device.start_lowering)
        elif command == "open_cover":
            cmd = "UP"
            self._state = True
            await self._execute_device_command(self._lutron_device.start_raising)
        elif command == "stop_cover":
            cmd = "STOP"
            self._state = True
            await self._execute_device_command(self._lutron_device.stop)

        _LOGGER.debug("%s: _async_handle_command :: %s", self._attr_name, cmd)

        # Update state of entity
        self.async_write_ha_state()


# Travel speeds (% of the full travel per second) used until a shade's own speed has been learnt from an open /
# close that ends with a reported position, or a move HA stopped. Measured: a window shade ~10 %/s, a patio door's
# ~5 %/s, a venetian's lift ~2.8 %/s.
SHADE_SPEED = 10.0
VENETIAN_SPEED = 2.8
ATTR_TRAVEL_SPEED = "travel_speed"
# Timing around a move (measured on four shades, 13 Dec 2026: full, partial and stopped moves all fit): a shade starts
# moving about MOTOR_DELAY after the command (or after the processor reports a move to a level), its end-of-travel
# report comes about REPORT_LAG after it gets there, and after a stop command it runs on for about STOP_RUN_ON.
MOTOR_DELAY = 0.8
REPORT_LAG = 0.65
STOP_RUN_ON = 0.15
# Until a shade has learnt its speed, wait for its end-of-travel report as if it were this slow (the slowest seen,
# kitchen roof glass, take ~50 s); a report that comes after HA stopped waiting still teaches the speed.
SLOWEST_SPEED = 1.5
LATE_REPORT_WINDOW = 180
# HA asks for the level when it gives up waiting; that answer (within QUERY_ANSWER s) isn't an end report. Nothing
# real is slower than MIN_SPEED (the slowest venetian ~3 %/s), so a slower "speed" is a misreading and is dropped.
QUERY_ANSWER = 3
MIN_SPEED = 1.0
# Nothing is faster than MAX_SPEED, so an end-of-travel report sooner than that allows is the shade reporting its
# target at once (a nursery curtain does, 18 Dec 2026): its end can't be timed, so the estimate ends the move.
MAX_SPEED = 40.0
# Speeds learnt before 0.2.16 counted the delays as travel; they're converted once (as if from a full move).
SPEED_MODEL = 2


class _SpeedData(ExtraStoredData):
    """The learnt travel speed, kept by HA's restore state (not shown as an attribute)."""

    def __init__(self, speed: float) -> None:
        self.speed = speed

    def as_dict(self) -> dict[str, Any]:
        return {"travel_speed": self.speed, "model": SPEED_MODEL}
# While a shade moves its estimated position goes up / down 1% at a time (a tick every 1 / speed seconds),
# at most every 0.15 s and at least every 0.5 s; the state is written only when the rounded position changes.
MIN_TICK = 0.15
MAX_TICK = 0.5


class LutronCover(LutronOutput, CoverEntity, RestoreEntity):
    """A Lutron shade.

    The processor reports a shade's level when a move to a level starts (its target, straight away) and when a
    raise / lower stops or reaches the end (where it is), never during a move. So while a shade moves its
    position is estimated from its travel speed (after the motor's start delay), and the state is opening /
    closing.

    Open / close start the motor (OUTPUT actions 2 / 3) rather than sending it to 100 / 0 (action 1): only a
    raise / lower can be stopped (4). A move to a level (slider, scenes, keypads) is stopped by first turning it
    into a raise / lower the same way.
    """

    _attr_supported_features = (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.STOP
        | CoverEntityFeature.SET_POSITION
    )

    _attr_is_closed: bool | None = None
    _attr_current_cover_position: int | None = None
    _attr_is_opening = False
    _attr_is_closing = False
    _attr_assumed_state = True
    _default_speed = SHADE_SPEED

    def __init__(
        self,
        lutron_device: Output,
        controller: LutronController,
        config_entry: ConfigEntry,
    ) -> None:
        """Initialize the device."""
        super().__init__(lutron_device, controller)
        self._config_entry = config_entry
        self._pos: float | None = None
        self._speed = self._default_speed
        self._speed_learnt = False
        # the move in progress: start level, target level, start time, and whether it's a raise / lower
        self._move: dict[str, Any] | None = None
        # a raise / lower that HA stopped, until its stop report comes (to learn the speed from)
        self._stopped_move: tuple[float, float, float] | None = None
        self._settle_until = 0.0
        self._unsub_tick = None
        # a raise / lower HA stopped waiting for (start, target, time it started moving, when HA gave up)
        self._late: tuple[float, float, float, float] | None = None
        # reports a raise / lower's target at once (seen since the last restart), so its reports can't be timed
        self._reports_at_once = False

    async def async_added_to_hass(self) -> None:
        """Subscribe, and restore the learnt travel speed."""
        await super().async_added_to_hass()
        extra = await self.async_get_last_extra_data()
        data = extra.as_dict() if extra is not None else {}
        try:
            if data.get("model") == SPEED_MODEL:
                if float(data["travel_speed"]) >= MIN_SPEED:  # else a misreading (0.2.17): learn it again
                    self._speed = float(data["travel_speed"])
                    self._speed_learnt = True
                return
            last = await self.async_get_last_state()
            old = last.attributes.get(ATTR_TRAVEL_SPEED) if last is not None else None
            if old is not None:  # learnt before 0.2.16: take its delays out, as from a full move
                full = 100 / float(old) - MOTOR_DELAY - REPORT_LAG
                if full > 1:
                    self._speed = min(MAX_SPEED, 100 / full)
                    self._speed_learnt = True
        except (TypeError, ValueError, KeyError):
            pass

    @property
    def extra_restore_state_data(self) -> ExtraStoredData | None:
        """Keep the learnt speed across restarts."""
        return _SpeedData(self._speed) if self._speed_learnt else None

    async def async_will_remove_from_hass(self) -> None:
        """Stop the move ticks."""
        self._cancel_tick()
        await super().async_will_remove_from_hass()

    @property
    def extra_state_attributes(self):
        """Add the learnt travel speed (% per second)."""
        attrs = dict(super().extra_state_attributes or {})
        if self._speed_learnt:
            attrs[ATTR_TRAVEL_SPEED] = round(self._speed, 2)
        return attrs

    def _motor_commands(self):
        """The device's raise, lower and stop commands."""
        device = self._lutron_device
        return device.start_raising, device.start_lowering, device.stop

    async def async_open_cover(self, **kwargs: Any) -> None:
        """Open the cover."""
        await self._run_motor(100)

    async def async_close_cover(self, **kwargs: Any) -> None:
        """Close the cover."""
        await self._run_motor(0)

    async def _run_motor(self, target: int) -> None:
        raise_cmd, lower_cmd, _ = self._motor_commands()
        await self._execute_device_command(raise_cmd if target else lower_cmd)
        start = self._estimate()
        if start is not None and abs(start - target) >= 1:
            self._begin_move(start, target, motor=True)

    async def async_stop_cover(self, **kwargs: Any) -> None:
        """Stop the shade."""
        raise_cmd, lower_cmd, stop_cmd = self._motor_commands()
        move = self._move
        if move is not None:
            now = time.monotonic()
            # where it will stop (it runs on a little); the stop report then gives the real position
            self._end_move(self._estimate(now + STOP_RUN_ON))
            self._settle_until = now + 3
            # Where it stopped, reported next, gives a speed (a move to a level reports where it got to as soon
            # as the raise / lower below takes over): it travelled from the start delay to the stop's run-on
            self._stopped_move = (move["start"], move["t0"] + move["delay"], now + STOP_RUN_ON)
            if not move["motor"]:
                await self._execute_device_command(
                    raise_cmd if move["target"] > move["start"] else lower_cmd
                )
                await asyncio.sleep(0.4)
        await self._execute_device_command(stop_cmd)

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        """Move the shade to a specific position (its report starts the move)."""
        if ATTR_POSITION in kwargs:
            position = kwargs[ATTR_POSITION]
            await self._execute_device_command(self._lutron_device.set_level, position)

    async def _request_state(self) -> None:
        """Request the state of the cover."""
        await self._execute_device_command(self._lutron_device.get_level)

    def _update_callback(self, value: float):
        """A level report: a move to a level starting, or where a raise / lower ended."""
        _LOGGER.debug(
            "Lutron ID: %d updated to %f", self._lutron_device.integration_id, value
        )
        now = time.monotonic()
        move = self._move
        if self._pos is None:
            self._end_move(value)
            return
        if move is not None and move["motor"]:
            earliest = move["delay"] + REPORT_LAG + abs(move["target"] - move["start"]) / MAX_SPEED
            if abs(value - move["target"]) < 1 and now - move["t0"] < earliest:
                # its target, reported at once: the estimate (set or default speed) ends the move, and its
                # reports can't teach a speed
                move["motor"] = False
                self._reports_at_once = True
                return
            if abs(value - move["target"]) < 1:  # reached the end (reported a little after it got there)
                self._learn_speed(move["start"], value, now - move["t0"] - move["delay"] - REPORT_LAG)
                self._end_move(value)
                return
            if abs(value - move["start"]) < 0.5:  # a query answered with the level before the move
                return
            if now - move["t0"] < 1.5:  # a raise / lower taking over a move to a level: where it was
                move["start"], move["t0"], move["delay"] = value, now, 0.0  # already moving
                self._show(value)
                return
        late = self._late
        if move is None and late is not None:  # the end of a raise / lower HA had stopped waiting for
            self._late = None
            start, target, t_moving, gave_up = late
            if QUERY_ANSWER < now - gave_up < LATE_REPORT_WINDOW and abs(value - target) < 1:
                self._learn_speed(start, value, now - t_moving - REPORT_LAG)
                self._end_move(value)
                return
        if now < self._settle_until:  # after a stop: where it stopped
            if self._stopped_move is not None and not self._reports_at_once:
                start, t0, t_stop = self._stopped_move
                self._learn_speed(start, value, t_stop - t0)
                self._stopped_move = None
            self._end_move(value)
            return
        start = self._estimate()
        if abs(value - start) < 1:
            self._end_move(value)
        else:
            self._begin_move(start, value, motor=False)

    def _estimate(self, at: float | None = None) -> float | None:
        """Where the shade is now, or at monotonic time `at` (estimated while it moves: still for the motor's start
        delay, then at the travel speed)."""
        move = self._move
        if move is None:
            return self._pos
        moving = (time.monotonic() if at is None else at) - move["t0"] - move["delay"]
        travelled = self._speed * max(0.0, moving)
        if move["target"] > move["start"]:
            return min(move["target"], move["start"] + travelled)
        return max(move["target"], move["start"] - travelled)

    def _begin_move(self, start: float, target: float, motor: bool) -> None:
        # a new command while it's already moving: no start delay (it's in motion)
        delay = 0.0 if self._move is not None else MOTOR_DELAY
        self._late = None
        self._move = {"start": start, "target": target, "t0": time.monotonic(), "motor": motor, "delay": delay}
        self._attr_is_opening = target > start
        self._attr_is_closing = target < start
        if self._unsub_tick is None:
            tick = min(MAX_TICK, max(MIN_TICK, 1 / self._speed))
            self._unsub_tick = async_track_time_interval(self.hass, self._tick, timedelta(seconds=tick))
        self._show(start)

    def _end_move(self, position: float | None) -> None:
        self._move = None
        self._attr_is_opening = self._attr_is_closing = False
        self._cancel_tick()
        if position is not None:
            self._show(position)

    def _cancel_tick(self) -> None:
        if self._unsub_tick is not None:
            self._unsub_tick()
            self._unsub_tick = None

    def _show(self, position: float) -> None:
        self._pos = position
        self._attr_current_cover_position = round(position)
        self._attr_is_closed = round(position) == 0
        self.async_write_ha_state()

    @callback
    def _tick(self, _now) -> None:
        """Move the estimated position on; a move to a level ends when the estimate gets there, a raise /
        lower when the processor reports the end (or after twice the expected time, then ask)."""
        move = self._move
        if move is None:
            self._cancel_tick()
            return
        position = self._estimate()
        if position == move["target"]:
            if not move["motor"]:
                self._end_move(position)
                return
            speed = self._speed if self._speed_learnt else min(self._speed, SLOWEST_SPEED)
            expected = abs(move["target"] - move["start"]) / speed + move["delay"] + REPORT_LAG
            now = time.monotonic()
            if now - move["t0"] > 2 * expected + 10:
                self._late = (move["start"], move["target"], move["t0"] + move["delay"], now)
                self._end_move(position)
                self.hass.async_create_task(self._request_state())
                return
        if round(position) != self._attr_current_cover_position:
            self._show(position)
        else:
            self._pos = position

    async def async_set_travel_speed(self, seconds: float) -> None:
        """Set the travel speed by hand from how long a full open or close takes (for a shade whose end can't be
        timed, as it reports its target at once); kept like a learnt one, and later moves can still refine it."""
        self._speed = min(MAX_SPEED, 100 / seconds)
        self._speed_learnt = True
        self.async_write_ha_state()

    def _learn_speed(self, start: float, end: float, seconds: float) -> None:
        """Learn the travel speed from a move (raise / lower to the end, or any move stopped) of at least 5% over
        at least 1 s of travel (`seconds`: the time it was moving, delays taken out)."""
        if seconds < 1 or abs(end - start) < 5:
            return
        speed = abs(end - start) / seconds
        if not MIN_SPEED <= speed <= MAX_SPEED:
            return
        self._speed = speed if not self._speed_learnt else (self._speed + speed) / 2
        self._speed_learnt = True
        _LOGGER.debug("%s: travel speed %.2f %%/s", self.entity_id, self._speed)


class LutronVenetian(LutronCover):
    """A Lutron venetian blind: lift (OUTPUT action 1; start raising / lowering 14 / 15, stop 16) and tilt
    (action 9). Lutron's tilt runs 0-100 with 50 the slats level (open) and 0 / 100 closed either way, so
    open tilt goes to 50 and close tilt to 0."""

    _attr_supported_features = (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.STOP
        | CoverEntityFeature.SET_POSITION
        | CoverEntityFeature.OPEN_TILT
        | CoverEntityFeature.CLOSE_TILT
        | CoverEntityFeature.SET_TILT_POSITION
    )
    _attr_current_cover_tilt_position: int | None = None
    _default_speed = VENETIAN_SPEED

    async def async_added_to_hass(self) -> None:
        """Subscribe to lift (plain output) and tilt levels."""
        await super().async_added_to_hass()
        self._controller.subscribe(
            self._lutron_device.integration_id, TILT, self._tilt_callback
        )

    def _motor_commands(self):
        """The lift's raise, lower and stop commands."""
        device = self._lutron_device
        return device.raise_lift, device.lower_lift, device.stop_lift

    async def async_open_cover_tilt(self, **kwargs: Any) -> None:
        """Open the slats (level)."""
        await self._execute_device_command(self._lutron_device.set_tilt, 50)

    async def async_close_cover_tilt(self, **kwargs: Any) -> None:
        """Close the slats."""
        await self._execute_device_command(self._lutron_device.set_tilt, 0)

    async def async_set_cover_tilt_position(self, **kwargs: Any) -> None:
        """Move the slats to a tilt level."""
        if ATTR_TILT_POSITION in kwargs:
            await self._execute_device_command(
                self._lutron_device.set_tilt, kwargs[ATTR_TILT_POSITION]
            )

    async def _request_state(self) -> None:
        """Request lift and tilt."""
        await super()._request_state()
        await self._execute_device_command(self._lutron_device.get_tilt)

    def _tilt_callback(self, value: float) -> None:
        """Update the tilt level."""
        self._attr_current_cover_tilt_position = round(value)
        self.async_write_ha_state()
