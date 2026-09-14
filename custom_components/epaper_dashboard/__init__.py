"""e-Paper Dashboard Integration.

Rendert ein Layout-Template (gleiches JSON-Schema wie die C#-App unter
epaper_dashboard/EpaperDashboard) mit Live-Werten aus Home Assistant und
publiziert das Ergebnis retained per MQTT -- unabhaengig davon, ob die
C#-App gerade laeuft. Eine Config-Entry = ein e-Paper-Geraet; fuer mehrere
Geraete (42, 43, ...) einfach die Integration mehrfach hinzufuegen.

Zwei getrennte Takte fuer zwei getrennte Anliegen:

- CONF_STATE_REFRESH_INTERVAL: wie oft das Plugin neu rendert + an das
  state-Topic sendet. Typischerweise kurz (Default 30s), damit die
  retained Nachricht bei JEDEM Aufwachen des Geraets frisch ist -- auch
  bei einem spontanen Sofort-Refresh (z.B. Taster), nicht nur beim
  naechsten regulaeren Schlafzyklus.
- CONF_DAY_INTERVAL / CONF_NIGHT_INTERVAL (zwischen CONF_NIGHT_START und
  CONF_DAY_START): das eigentliche Schlafintervall des Geraets, gesendet
  ans config-Topic bei jedem State-Refresh-Zyklus. Viel laenger als
  CONF_STATE_REFRESH_INTERVAL (Akkulaufzeit), voellig unabhaengig davon,
  wie oft das state-Topic aktualisiert wird.
"""
from __future__ import annotations

import json
import logging
from datetime import time

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from . import ha_mqtt
from .const import (
    CONF_DAY_INTERVAL,
    CONF_DAY_START,
    CONF_NIGHT_INTERVAL,
    CONF_NIGHT_START,
    CONF_RETAIN,
    CONF_STATE_REFRESH_INTERVAL,
    CONF_TEMPLATE_JSON,
    CONF_TEMPLATE_JSON_KEY1,
    CONF_TEMPLATE_JSON_KEY2,
    CONF_TEMPLATE_JSON_KEY3,
    CONF_TOPIC_PREFIX,
    DEFAULT_DAY_INTERVAL,
    DEFAULT_DAY_START,
    DEFAULT_NIGHT_INTERVAL,
    DEFAULT_NIGHT_START,
    DEFAULT_RETAIN,
    DEFAULT_STATE_REFRESH_INTERVAL_S,
    DOMAIN,
)
from .render import render

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["button", "number", "sensor"]

# Vier State-Topics je Geraet: "default" (immer, Pflichtfeld im Config-Flow)
# + drei optionale Taster-Templates (main_button.cpp Key1/2/3 -> state1/2/3).
# (Anzeigename fuers Log, Options-Key, Fallback-Topic-Suffix wenn das
# Template selbst kein "MqttTopic" setzt.)
_STATE_SLOTS: tuple[tuple[str, str, str], ...] = (
    ("default", CONF_TEMPLATE_JSON, "state"),
    ("key1", CONF_TEMPLATE_JSON_KEY1, "state1"),
    ("key2", CONF_TEMPLATE_JSON_KEY2, "state2"),
    ("key3", CONF_TEMPLATE_JSON_KEY3, "state3"),
)


def _parse_time(value: str, fallback: str) -> time:
    return dt_util.parse_time(value) or dt_util.parse_time(fallback)


def _is_night(now: time, night_start: time, day_start: time) -> bool:
    """True, wenn `now` im Fenster [night_start, day_start) liegt. Deckt
    den ueblichen Fall ab, dass das Fenster ueber Mitternacht hinweggeht
    (night_start > day_start, z.B. 22:00 - 06:00)."""
    if night_start == day_start:
        return False  # Nacht-Fenster deaktiviert (kein Unterschied)
    if night_start < day_start:
        return night_start <= now < day_start
    return now >= night_start or now < day_start


class EpaperRuntimeData:
    """Laufzeitdaten + Publish-Scheduling je Config-Entry (Geraet)."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.last_success: bool | None = None
        self.last_message: str = "Noch nicht ausgefuehrt"
        self.last_updated = None
        self._unsub_timer = None

    @property
    def _options(self) -> dict:
        # Optionen (spaeter via "Konfigurieren" geaendert) ueberschreiben die
        # urspruenglichen Einrichtungsdaten.
        return {**self.entry.data, **self.entry.options}

    @property
    def _prefix(self) -> str:
        return self._options.get(CONF_TOPIC_PREFIX, "").rstrip("/")

    @property
    def _config_topic(self) -> str:
        return f"{self._prefix}/config"

    def _effective_interval_s(self) -> int:
        """Schlafintervall des GERAETS (Tag/Nacht) -- wird nur an das
        config-Topic gesendet, steuert NICHT den eigenen Sende-Takt (siehe
        _state_refresh_interval_s())."""
        opts = self._options
        now = dt_util.now().time()
        night_start = _parse_time(opts.get(CONF_NIGHT_START, DEFAULT_NIGHT_START), DEFAULT_NIGHT_START)
        day_start = _parse_time(opts.get(CONF_DAY_START, DEFAULT_DAY_START), DEFAULT_DAY_START)
        if _is_night(now, night_start, day_start):
            return max(10, int(opts.get(CONF_NIGHT_INTERVAL, DEFAULT_NIGHT_INTERVAL)))
        return max(10, int(opts.get(CONF_DAY_INTERVAL, DEFAULT_DAY_INTERVAL)))

    def _state_refresh_interval_s(self) -> int:
        """Wie oft das PLUGIN neu rendert + ans state-Topic sendet --
        unabhaengig vom (meist viel laengeren) Geraete-Schlafintervall, damit
        der Inhalt bei jedem Aufwachen (regulaer oder spontan) frisch ist."""
        return max(5, int(self._options.get(CONF_STATE_REFRESH_INTERVAL, DEFAULT_STATE_REFRESH_INTERVAL_S)))

    async def _publish_slot(self, slot_name: str, raw_json: str, fallback_suffix: str, retain: bool) -> tuple[bool, str]:
        """Rendert + sendet EIN Template-Slot. Liefert (erfolg, meldung) --
        wird vom "default"-Slot fuer den Status der Config-Entry genutzt,
        fuer key1/2/3 nur geloggt (ein kaputtes Taster-Template soll nicht
        den Status des ganzen Geraets auf "Fehler" setzen)."""
        try:
            template = json.loads(raw_json)
        except json.JSONDecodeError as err:
            msg = f"Ungueltiges Template-JSON ({slot_name}): {err}"
            _LOGGER.error(msg)
            return False, msg

        try:
            payload = await render(self.hass, template)
        except Exception as err:  # noqa: BLE001 - jeder Render-Fehler soll sichtbar werden, nicht die Integration abschiessen
            _LOGGER.exception("Fehler beim Rendern des e-Paper-Templates (%s, %s)", self.entry.title, slot_name)
            return False, f"Render-Fehler ({slot_name}): {err}"

        topic = template.get("MqttTopic") or f"{self._prefix}/{fallback_suffix}"
        try:
            await ha_mqtt.async_publish(self.hass, topic, payload, retain)
        except Exception as err:  # noqa: BLE001
            _LOGGER.exception("Fehler beim MQTT-Publish (%s, %s)", self.entry.title, slot_name)
            return False, f"MQTT-Fehler ({slot_name}): {err}"

        return True, f"OK -> {topic} ({len(payload)} Bytes)"

    async def publish_now(self, *_) -> None:
        opts = self._options
        retain = bool(opts.get(CONF_RETAIN, DEFAULT_RETAIN))

        for slot_name, opt_key, fallback_suffix in _STATE_SLOTS:
            raw = (opts.get(opt_key) or "").strip()
            if not raw:
                if slot_name == "default":
                    # Sollte durch das Required-Feld im Config-Flow eigentlich
                    # nie vorkommen -- Status trotzdem klar setzen statt still
                    # zu ueberspringen.
                    self.last_success = False
                    self.last_message = "Kein Default-Template konfiguriert"
                    _LOGGER.error(self.last_message)
                    continue
                # Taster-Template nicht gesetzt -> ganz uebersprungen, NICHTS
                # gesendet. Wuerde hier trotzdem ein (leeres/Default-)Ergebnis
                # ans state{n}-Topic gehen, bliebe dessen retained Nachricht
                # staendig belegt und main_button.cpp's Fallback-auf-Default
                # (leeres/fehlendes Topic) wuerde nie greifen.
                continue

            success, message = await self._publish_slot(slot_name, raw, fallback_suffix, retain)
            if slot_name == "default":
                self.last_success = success
                self.last_message = message
                if success:
                    self.last_updated = dt_util.utcnow()
                    _LOGGER.debug("e-Paper-Payload gesendet (%s): %s", self.entry.title, message)

        # Schlafintervall des Geraets an Tag/Nacht anpassen (gleiche
        # Semantik wie die "Schlafintervall"-Number-Entity in number.py) --
        # haelt Geraet und Plugin synchron, sonst wuerde das Geraet nachts
        # weiterhin im Tages-Takt aufwachen, ohne echten Akku-Vorteil. Ein
        # Fehler hier soll den bereits erfolgreichen State-Publish nicht
        # als Fehlschlag melden. Laeuft unabhaengig davon, wie viele der
        # obigen Slots tatsaechlich gesendet haben.
        effective_interval = self._effective_interval_s()
        try:
            await ha_mqtt.async_publish(self.hass, self._config_topic, str(effective_interval), True)
            async_dispatcher_send(
                self.hass, f"{DOMAIN}_{self.entry.entry_id}_interval_pushed", effective_interval
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Fehler beim Senden des Schlafintervalls (%s)", self.entry.title)

        async_dispatcher_send(self.hass, f"{DOMAIN}_{self.entry.entry_id}_updated")

    def _schedule_next(self) -> None:
        if self._unsub_timer is not None:
            self._unsub_timer()
        # Fester, kurzer Takt (CONF_STATE_REFRESH_INTERVAL) -- unabhaengig
        # vom (viel laengeren) Geraete-Schlafintervall, damit die retained
        # State-Nachricht bei JEDEM Aufwachen (regulaer oder spontan per
        # Taster) hoechstens diesen Wert alt ist.
        delay = float(self._state_refresh_interval_s())
        self._unsub_timer = async_call_later(self.hass, delay, self._fire_scheduled)

    async def _fire_scheduled(self, _now) -> None:
        self._unsub_timer = None
        await self.publish_now()
        self._schedule_next()

    def async_start(self) -> None:
        self._schedule_next()

    def async_stop(self) -> None:
        if self._unsub_timer is not None:
            self._unsub_timer()
            self._unsub_timer = None


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data.setdefault(DOMAIN, {})
    runtime = EpaperRuntimeData(hass, entry)
    hass.data[DOMAIN][entry.entry_id] = runtime

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    runtime.async_start()
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    # Einmal gleich beim Start senden, nicht erst das erste Intervall
    # abwarten (nicht blockierend fuer den HA-Start).
    hass.async_create_task(runtime.publish_now())

    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Nach Aenderungen ueber "Konfigurieren" (z.B. neues Template
    eingefuegt, Intervalle/Zeiten geaendert): Zeitplan neu starten + sofort
    einmal senden, damit die Aenderung nicht erst spaeter wirkt."""
    runtime: EpaperRuntimeData = hass.data[DOMAIN][entry.entry_id]
    runtime.async_stop()
    runtime.async_start()
    hass.async_create_task(runtime.publish_now())


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        runtime: EpaperRuntimeData = hass.data[DOMAIN].pop(entry.entry_id)
        runtime.async_stop()
    return unload_ok
