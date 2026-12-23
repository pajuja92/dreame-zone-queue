"""Queue manager & orchestrator for Dreame Zone Queue."""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store

from .const import (
    DEFAULT_PRESET_ICON,
    CANCEL_AREA_RATIO,
    CANCEL_REVERT_WINDOW_S,
    CONF_DELAY_BETWEEN_S,
    CONF_FINISHED_STATES,
    CONF_GRACE_S,
    CONF_ROOMS,
    CONF_MODE_SELECT,
    CONF_NOTIFY_SERVICE,
    CONF_SUCTION_SELECT,
    CONF_TASK_SENSOR,
    CONF_VACUUM_ENTITY,
    CONF_DIRECT_MIN_BATTERY,
    CONF_DIRECT_NEXT,
    CONF_WAIT_WASH,
    DEFAULT_DIRECT_MIN_BATTERY,
    DIRECT_MIN_AREA_RATIO,
    CONF_WATER_SELECT,
    CUSTOM_HISTORY_DAYS,
    DEFAULT_DELAY_BETWEEN_S,
    DISPATCH_RETRIES,
    DISPATCH_RETRY_S,
    DOMAIN,
    FEEDBACK_ARCHIVES_KEEP,
    INTERRUPT_WARN_S,
    RESUME_AFTER_RESTART_S,
    RESUME_BATTERY_PCT,
    RESUME_TRIES,
    DEFAULT_FINISHED_STATES,
    DEFAULT_GRACE_S,
    ERROR_ESCALATE_S,
    FEEDBACK_BACKUPS,
    FEEDBACK_KEYFRAME_EVERY,
    FEEDBACK_LOG,
    FEEDBACK_MAX_BYTES,
    HISTORY_MAX_RUNS,
    INCIDENTS_MAX,
    MIN_ZONE_MM,
    FEEDBACK_LOGGER,
    SIGNAL_QUEUE_UPDATED,
    ABANDON_S,
    STALL_WARN_S,
    STATUS_ACTIVE,
    STATUS_DONE,
    STATUS_ERROR,
    STATUS_PENDING,
    STATUS_SKIPPED,
    STORAGE_KEY,
    STUCK_MOVE_MM,
    STUCK_WINDOW_S,
    STORAGE_VERSION,
    SUCTION_TO_INT,
    UNREACHABLE_AREA_RATIO,
    WASH_WAIT_TIMEOUT_S,
    DOCK_WAIT_TIMEOUT_S,
    WATCHDOG_S,
    WATER_TO_INT,
)
from .insights import find_detours, is_stuck

_LOGGER = logging.getLogger(__name__)


class QueueManager:
    """Holds the queue, persists it and orchestrates zone-by-zone cleaning."""

    def __init__(self, hass: HomeAssistant, entry) -> None:
        self.hass = hass
        self.entry = entry
        self._store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.queue: list[dict[str, Any]] = []
        self.running: bool = False
        self._next_id: int = 1
        self._dispatched_at: float = 0.0
        self._revision: int = 0
        self.presets: dict[str, list] = {}
        self.preset_icons: dict[str, str] = {}  # nazwa presetu -> emoji
        self.stats: dict[str, dict] = {}
        # historia przebiegów per pokoj (karta statystyk)
        self.history: dict[str, list] = {}
        # kalibracja mapy px->mm (panel Zone Queue), wspolna dla instancji
        self.map_calib: dict | None = None
        # sesje kolejki: kazdy start->koniec/clear/stop jako jeden raport
        self.sessions: list[dict] = []
        # incydenty z pozycja robota (bledy, utkniecia, anulowania) — mapa
        # problemow w karcie diagnostyki
        self.incidents: list[dict] = []
        # tor biezacego pokoju [[x, y], ...] (tylko w pamieci) -> objazdy
        # przeszkod przy zapisie przebiegu; restart w polowie pokoju = brak toru
        self._path: list = []
        self._path_item: int | None = None
        self._unsub_map: Callable | None = None
        self._unsub_state: Callable | None = None
        self._unsub_timer: Callable | None = None
        self._unsub_task_sensor: Callable | None = None
        self._unsub_bus: Callable | None = None
        self._unsub_watchdog: Callable | None = None
        self._unsub_resume: Callable | None = None
        self._unsub_verify: Callable | None = None
        self._dispatch_tries: int = 0
        self._resume_tries: int = 0
        self._fb_listener = None  # QueueListener: zapis pliku poza petla HA
        # between-rooms mop-wash wait: {"since": monotonic, "seen": bool}
        self._wait_wash: dict | None = None
        # mop jest SUCHY: ostatnia wyslana strefa byla bez wody i stacja nie
        # myla/namaczala mopa od tamtej pory. Kazde wyslanie strefy z woda
        # (start, skip, kontynuuj) najpierw wymaga wizyty w bazie.
        self._pad_dry: bool = False
        # reczne "Umyj mopy": robot jedzie do bazy, tam naciskamy przycisk
        # samooczyszczania ({"since": monotonic, "pressed_at": monotonic|None})
        self._wash_pending: dict | None = None
        # suppress cancel-detection for stops WE initiated
        self._expect_stop_until: float = 0.0
        # (item_id, monotonic) of the most recent "done" — cancel events
        # arriving right after may revert it (robot stopped by the user)
        self._last_done: tuple[int | None, float] = (None, 0.0)
        # dlaczego kolejka stoi — pokazywane na karcie przy stanie "paused"
        self.paused_reason: str | None = None
        # feedback mode: full state dumps + user notes into a dedicated log
        self.feedback: bool = False
        self._fb_logger = logging.getLogger(FEEDBACK_LOGGER)
        self._fb_handler: logging.Handler | None = None
        self._fb_mirror: logging.Handler | None = None
        # poprzedni zrzut atrybutow w DZQ_DIAG (log pisze tylko zmiany)
        self._fb_prev_attrs: dict | None = None
        self._fb_diag_n: int = 0

    # ------------------------------------------------------------------
    # options helpers
    # ------------------------------------------------------------------
    @property
    def _opts(self) -> dict:
        return {**self.entry.data, **self.entry.options}

    @property
    def vacuum_entity(self) -> str:
        return self._opts.get(CONF_VACUUM_ENTITY, "")

    @property
    def rooms(self) -> dict[str, dict]:
        return self._opts.get(CONF_ROOMS, {})

    @property
    def grace_s(self) -> int:
        return int(self._opts.get(CONF_GRACE_S, DEFAULT_GRACE_S))

    @property
    def delay_between_s(self) -> int:
        return int(self._opts.get(CONF_DELAY_BETWEEN_S, DEFAULT_DELAY_BETWEEN_S))

    @property
    def finished_states(self) -> list[str]:
        return self._opts.get(CONF_FINISHED_STATES, DEFAULT_FINISHED_STATES)

    @property
    def wait_wash(self) -> bool:
        return bool(self._opts.get(CONF_WAIT_WASH, False))

    @property
    def direct_next(self) -> bool:
        return bool(self._opts.get(CONF_DIRECT_NEXT, False))

    @property
    def direct_min_battery(self) -> int:
        return int(self._opts.get(CONF_DIRECT_MIN_BATTERY, DEFAULT_DIRECT_MIN_BATTERY))

    @property
    def task_sensor_entity(self) -> str:
        ent = self._opts.get(CONF_TASK_SENSOR)
        if ent:
            return ent
        if "." not in self.vacuum_entity:
            return ""
        return f"sensor.{self.vacuum_entity.split('.', 1)[1]}_task_status"

    def _task_status_value(self) -> str | None:
        """Current value of the dreame task_status sensor, or None."""
        ent = self.task_sensor_entity
        st = self.hass.states.get(ent) if ent else None
        if st is None or st.state in ("unknown", "unavailable"):
            return None
        return st.state.lower()

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    @callback
    def async_options_changed(self) -> None:
        """Zmiana pokoi/ustawien bez przeladowania (kolejka jedzie dalej)."""
        _LOGGER.info("DZQ_ACTION | OPTIONS_UPDATED (bez przeładowania)")
        self._notify()

    async def async_setup(self) -> None:
        # encje sledzone listenerami — ich zmiana w opcjach wymaga przeladowania
        self.listen_keys = (self.vacuum_entity, self.task_sensor_entity)
        data = await self._store.async_load() or {}
        self.queue = data.get("queue", [])
        self._next_id = data.get("next_id", 1)
        self.presets = data.get("presets", {})
        self.preset_icons = data.get("preset_icons", {})
        self.stats = data.get("stats", {})
        self.history = data.get("history", {})
        self.map_calib = data.get("map_calib")
        self.sessions = data.get("sessions", [])
        self.incidents = data.get("incidents", [])
        self.feedback = bool(data.get("feedback", False))
        was_running = bool(data.get("running", False))
        self._prune_history()
        if self.feedback:
            # RotatingFileHandler otwiera plik przy tworzeniu — poza petla
            await self.hass.async_add_executor_job(self._fb_attach)
        # After a restart the robot state is unknown -> never resume blindly.
        self.running = False
        if was_running or any(i["status"] in (STATUS_ACTIVE, STATUS_DONE,
                                              STATUS_SKIPPED) for i in self.queue):
            self.paused_reason = "restart Home Assistant"
        # Aktywny pokoj ZOSTAJE aktywny — robot ma zadanie we wlasnej
        # pamieci i restart HA go nie zatrzymuje (log 24.07 11:41: robot
        # mopowal Salon 45 min "bezpansko"). Flaga restored: watchdog
        # przejmie zadanie z powrotem, a gdy robot okaze sie bez zadania,
        # cofnie pokoj do oczekujacych zamiast redispatchowac w ciemno.
        kept = None
        for item in self.queue:
            if item.get("status") == STATUS_ACTIVE:
                kept = item["room"]
                item["restored"] = True
                for key in ("seen_running", "redispatched", "stall_warned", "long_warned"):
                    item.pop(key, None)
        # restart/reload musi byc widoczny w feedback logu — bez tego
        # znikajacy aktywny pokoj wyglada jak samoistny blad (log 23.07 10:52)
        self._fb("RESTART | integracja (prze)ładowana | items=%d | "
                 "aktywny zachowany: %s" % (len(self.queue), kept or "—"))
        if kept:
            self._schedule_watchdog()
        elif was_running and any(i["status"] == STATUS_PENDING for i in self.queue):
            # restart w przerwie miedzy pokojami: nie w ciemno — za chwile
            # sprawdz robota i wznow kolejke (_resume_after_restart)
            self._unsub_resume = async_call_later(
                self.hass, RESUME_AFTER_RESTART_S, self._resume_after_restart)
        if self.vacuum_entity:
            self._unsub_state = async_track_state_change_event(
                self.hass, [self.vacuum_entity], self._on_vacuum_state
            )
        if self.vacuum_entity:
            self._unsub_map = async_track_state_change_event(
                self.hass, [self._map_entity()], self._on_map_update
            )
        if self.task_sensor_entity:
            self._unsub_task_sensor = async_track_state_change_event(
                self.hass, [self.task_sensor_entity], self._on_task_sensor
            )
        # cancel-vs-complete detection: dreame fires this with job.completed
        self._unsub_bus = self.hass.bus.async_listen(
            "dreame_vacuum_task_status", self._on_task_event
        )
        self._notify()

    async def async_unload(self) -> None:
        for attr in ("_unsub_state", "_unsub_timer", "_unsub_task_sensor",
                     "_unsub_bus", "_unsub_watchdog", "_unsub_map",
                     "_unsub_resume", "_unsub_verify"):
            unsub = getattr(self, attr)
            if unsub:
                unsub()
                setattr(self, attr, None)
        self._fb_detach()
        await self._save()

    async def _save(self) -> None:
        await self._store.async_save(self._data())

    def _data(self) -> dict:
        return (
            {
                "running": self.running,
                "queue": self.queue,
                "next_id": self._next_id,
                "presets": self.presets,
                "preset_icons": self.preset_icons,
                "stats": self.stats,
                "history": self.history,
                "map_calib": self.map_calib,
                "sessions": self.sessions,
                "incidents": self.incidents,
                "feedback": self.feedback,
            }
        )

    def _prune_history(self) -> None:
        """Wlasne strefy dostaja osobny klucz historii/statystyk — usun te,
        ktorych nie ma w pokojach i nie sprzatano ich od CUSTOM_HISTORY_DAYS."""
        cutoff = time.time() - CUSTOM_HISTORY_DAYS * 86400
        for name in [n for n in self.history if n not in self.rooms]:
            if all(r.get("ts", 0) < cutoff for r in self.history[name]):
                del self.history[name]
        for name in [n for n in self.stats
                     if n not in self.rooms and n not in self.history]:
            del self.stats[name]

    # ------------------------------------------------------------------
    # feedback / diagnostics log
    # ------------------------------------------------------------------
    def _fb_attach(self) -> None:
        """Route feedback entries to a dedicated rotating file in /config
        and mirror every DZQ_* warning from this module there too."""
        if self._fb_handler:
            return
        import queue
        from logging.handlers import (QueueHandler, QueueListener,
                                      RotatingFileHandler)
        path = self.hass.config.path(FEEDBACK_LOG)
        fh = RotatingFileHandler(path, maxBytes=FEEDBACK_MAX_BYTES,
                                 backupCount=FEEDBACK_BACKUPS, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
        # zapis i rotacja pliku w watku listenera — nie w petli zdarzen HA
        q: queue.SimpleQueue = queue.SimpleQueue()
        self._fb_listener = QueueListener(q, fh)
        self._fb_listener.start()
        h = QueueHandler(q)
        self._fb_logger.addHandler(h)
        self._fb_logger.setLevel(logging.INFO)
        self._fb_logger.propagate = False  # DZQ_DIAG tylko w pliku
        if _LOGGER.getEffectiveLevel() > logging.INFO:
            _LOGGER.setLevel(logging.INFO)  # DZQ_ACTION/DECISION (info) do pliku
            self._fb_raised_level = True
        self._fb_handler = h
        self._fb_prev_attrs = None  # nowy plik zaczyna sie od pelnego zrzutu

        mgr = self

        class _Mirror(logging.Handler):
            def emit(self, record):
                if mgr.feedback and mgr._fb_handler:
                    mgr._fb_handler.emit(record)

        self._fb_mirror = _Mirror()
        _LOGGER.addHandler(self._fb_mirror)

    def _fb_detach(self) -> None:
        if self._fb_mirror:
            _LOGGER.removeHandler(self._fb_mirror)
            self._fb_mirror = None
        if self._fb_handler:
            self._fb_logger.removeHandler(self._fb_handler)
            self._fb_handler = None
        if self._fb_listener:
            self._fb_listener.stop()  # dopisuje kolejke i zamyka plik
            for h in self._fb_listener.handlers:
                h.close()
            self._fb_listener = None
        if getattr(self, "_fb_raised_level", False):
            _LOGGER.setLevel(logging.NOTSET)  # oddaj poziom z konfiguracji logger:
            self._fb_raised_level = False

    def _fb(self, msg: str) -> None:
        """Feedback entry: dedicated file + HA log (own logger name)."""
        if self.feedback:
            self._fb_logger.info(msg)

    async def async_set_map_calib(self, calib: dict | None) -> None:
        """Kalibracja mapy px->mm z panelu Zone Queue (None = wyczysc)."""
        if calib is not None:
            try:
                calib = {k: float(calib[k])
                         for k in ("ax", "bx", "ay", "by", "iw", "ih")}
            except (KeyError, TypeError, ValueError) as err:
                raise ValueError(f"invalid calibration: {err}") from err
        self.map_calib = calib
        _LOGGER.info("DZQ_ACTION | MAP_CALIB | %s",
                        "saved" if calib else "cleared")
        self._notify()

    async def async_archive_feedback(self) -> str:
        """Przenies biezacy dziennik (+ pliki rotacji) do *_archived_<data>*
        i zacznij glowny plik od nowa — pierwszy nowy wpis bedzie pelnym
        zrzutem, wiec widok diff nie liczy zmian wzgledem archiwum."""
        import os
        stamp = time.strftime("%Y%m%d-%H%M%S")
        base = self.hass.config.path(FEEDBACK_LOG)
        dest = self.hass.config.path(
            FEEDBACK_LOG.replace(".log", f"_archived_{stamp}.log"))

        def _move() -> None:
            self._fb_detach()
            if os.path.exists(base):
                os.replace(base, dest)
            for i in range(1, FEEDBACK_BACKUPS + 1):
                if os.path.exists(f"{base}.{i}"):
                    os.replace(f"{base}.{i}", f"{dest}.{i}")
            if self.feedback:
                self._fb_attach()
            import glob
            pattern = base.replace(".log", "_archived_*.log")
            for old in sorted(glob.glob(pattern))[:-FEEDBACK_ARCHIVES_KEEP]:
                for f in glob.glob(old + "*"):
                    os.remove(f)

        await self.hass.async_add_executor_job(_move)
        name = os.path.basename(dest)
        _LOGGER.info("DZQ_ACTION | ARCHIVE | feedback log -> %s", name)
        return name

    @staticmethod
    def _attrs_json(attrs: dict) -> str:
        skip = ("rooms", "maps", "schedule", "ap", "capabilities",
                "cleaning_sequence")
        return json.dumps({k: v for k, v in attrs.items() if k not in skip},
                          default=str, ensure_ascii=False)

    def _attrs_delta(self, attrs: dict) -> str:
        """Atrybuty do DZQ_DIAG: pelny zrzut (attrs=) na poczatku pliku i co
        FEEDBACK_KEYFRAME_EVERY wpisow, pomiedzy tylko zmienione pola
        (attrs_diff=). Panel Zone Queue sklada z nich pelny stan."""
        cur = json.loads(self._attrs_json(attrs))
        prev, self._fb_prev_attrs = self._fb_prev_attrs, cur
        self._fb_diag_n += 1
        if prev is None or self._fb_diag_n % FEEDBACK_KEYFRAME_EVERY == 0:
            return "attrs=" + json.dumps(cur, ensure_ascii=False)
        delta = {k: v for k, v in cur.items() if prev.get(k) != v}
        gone = [k for k in prev if k not in cur]
        if gone:
            delta["_removed"] = gone
        return "attrs_diff=" + json.dumps(delta, ensure_ascii=False)

    async def async_set_feedback(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if enabled == self.feedback:
            return
        self.feedback = enabled
        if enabled:
            await self.hass.async_add_executor_job(self._fb_attach)
            self._fb("FEEDBACK ENABLED | version-aware full state logging on; "
                     f"file: {self.hass.config.path(FEEDBACK_LOG)}")
            st = self.hass.states.get(self.vacuum_entity)
            if st is not None:
                self._fb(f"SNAPSHOT | state={st.state} | "
                         f"attrs={self._attrs_json(dict(st.attributes))}")
        else:
            self._fb_logger.info("FEEDBACK DISABLED")
            self._fb_detach()
        self._notify()

    async def async_note(self, text: str) -> None:
        """User note: what ACTUALLY happened — anchored in the feedback log."""
        st = self.hass.states.get(self.vacuum_entity)
        snap = self.snapshot
        queue_brief = [
            {"room": i["room"], "status": i["status"],
             "interrupted": i.get("interrupted", False)}
            for i in snap["items"]
        ]
        self._fb_logger.info(
            "NOTE | %s | queue_state=%s running=%s | queue=%s | "
            "vacuum_state=%s | attrs=%s",
            text, snap["state"], self.running,
            json.dumps(queue_brief, ensure_ascii=False),
            st.state if st else None,
            self._attrs_json(dict(st.attributes)) if st else "{}",
        )

    @callback
    def _notify(self) -> None:
        self._revision += 1
        async_dispatcher_send(self.hass, SIGNAL_QUEUE_UPDATED)
        # zbiorczy zapis po 2 s zamiast pelnego JSON-a przy kazdej zmianie
        self._store.async_delay_save(self._data, 2)

    def _find(self, item_id: int | None, position: int | None):
        if item_id is not None:
            return next((i for i in self.queue if i["id"] == int(item_id)), None)
        if position is not None:
            idx = int(position) - 1
            if 0 <= idx < len(self.queue):
                return self.queue[idx]
        return None

    def _active(self):
        return next((i for i in self.queue if i["status"] == STATUS_ACTIVE), None)


    # ------------------------------------------------------------------
    # select-entity helpers
    # ------------------------------------------------------------------
    _ALIASES = {
        "quiet": ("quiet", "silent"),
        "silent": ("silent", "quiet"),
    }

    def _resolve_option(self, entity_id: str, value: str) -> str:
        """Match our level name against the select's real options
        (case-insensitive, with known aliases like quiet<->silent)."""
        st = self.hass.states.get(entity_id)
        options = (st.attributes.get("options") if st else None) or []
        for cand in self._ALIASES.get(value, (value,)):
            for opt in options:
                if str(opt).lower() == cand.lower():
                    return opt
        return value

    def _derived_select(self, opt_key: str, suffix: str) -> str:
        ent = self._opts.get(opt_key)
        if ent:
            return ent
        return f"select.{self.vacuum_entity.split('.', 1)[1]}{suffix}"

    async def _push_level(self, opt_key: str, suffix: str, value: str) -> None:
        """Set a level on the robot right now (used for the active room)."""
        ent = self._derived_select(opt_key, suffix)
        try:
            await self.hass.services.async_call(
                "select", "select_option",
                {"entity_id": ent, "option": self._resolve_option(ent, value)},
                blocking=True,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Live level change via %s failed: %s", ent, err)

    # ------------------------------------------------------------------
    # public queue operations (services / buttons / card)
    # ------------------------------------------------------------------
    async def async_add(self, room: str, suction=None, water=None,
                        repeats=None, zone=None) -> None:
        _LOGGER.info("DZQ_ACTION | ADD | room=%s suction=%s water=%s repeats=%s zone=%s", room, suction, water, repeats, zone)
        if zone is not None:
            # strefa niestandardowa (narysowana na mapie) — zyje tylko jako
            # element TEJ kolejki, nie zapisuje sie do pokojow w opcjach
            try:
                x1, y1, x2, y2 = (int(round(float(v))) for v in zone)
            except (TypeError, ValueError) as err:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="invalid_zone",
                    translation_placeholders={"zone": str(zone)}) from err
            zone = [min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)]
            if (zone[2] - zone[0] < MIN_ZONE_MM
                    or zone[3] - zone[1] < MIN_ZONE_MM):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="zone_too_small",
                    translation_placeholders={"min": str(MIN_ZONE_MM)})
            self.queue.append(
                {
                    "id": self._next_id,
                    "room": (room or "").strip() or f"Strefa {self._next_id}",
                    "icon": "mdi:selection-drag",
                    "zone": zone,
                    "custom": True,
                    "suction": suction or "standard",
                    "water": water or "off",
                    "repeats": int(repeats or 1),
                    "status": STATUS_PENDING,
                }
            )
            self._next_id += 1
            self._notify()
            return
        base = self.rooms.get(room)
        if base is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="unknown_room",
                translation_placeholders={"room": str(room)})
        self.queue.append(
            {
                "id": self._next_id,
                "room": room,
                "icon": base.get("icon", ""),
                "zone": base["zone"],
                "suction": suction or base.get("suction", "standard"),
                "water": water or base.get("water", "moist"),
                "repeats": int(repeats or base.get("repeats", 1)),
                "status": STATUS_PENDING,
            }
        )
        self._next_id += 1
        self._notify()

    async def async_remove(self, item_id=None, position=None) -> None:
        _LOGGER.info("DZQ_ACTION | REMOVE | item_id=%s position=%s", item_id, position)
        item = self._find(item_id, position)
        if item is None:
            return
        if item["status"] == STATUS_ACTIVE:
            # removing the item being cleaned = stop that room, move on —
            # ale tylko gdy robot FAKTYCZNIE sprzata. Usuwanie pokoi przy
            # robocie stojacym w doku nie moze go budzic (log 24.07 09:21:
            # "przy usuwaniu kolejka sie nagle obudzila")
            vac = self.hass.states.get(self.vacuum_entity)
            was_cleaning = vac is not None and self._task_running(vac)
            self.queue.remove(item)
            self._expect_stop_until = time.monotonic() + 15
            self._notify()
            _LOGGER.info("Active room '%s' removed — stopping it", item["room"])
            try:
                await self.hass.services.async_call(
                    "vacuum", "stop", {"entity_id": self.vacuum_entity}, blocking=True
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("vacuum.stop failed on active remove: %s", err)
            if self.running and was_cleaning:
                self._schedule_dispatch(4)
            elif self.running:
                self.running = False
                self.paused_reason = "aktywny pokój usunięty — kolejka wstrzymana"
                self._notify()
            return
        self.queue.remove(item)
        self._notify()

    async def async_move(self, item_id=None, position=None, new_position=None) -> None:
        _LOGGER.info("DZQ_ACTION | MOVE | item_id=%s position=%s new_position=%s", item_id, position, new_position)
        item = self._find(item_id, position)
        if item is None or item["status"] != STATUS_PENDING or new_position is None:
            return
        j = max(0, min(len(self.queue) - 1, int(new_position) - 1))
        if self.queue[j]["status"] != STATUS_PENDING:
            _LOGGER.warning("Target position is not a pending item — move rejected")
            return
        self.queue.remove(item)
        self.queue.insert(j, item)
        self._notify()

    async def async_set_params(self, item_id=None, position=None,
                               suction=None, water=None, repeats=None) -> None:
        _LOGGER.info("DZQ_ACTION | SET_PARAMS | item_id=%s position=%s suction=%s water=%s repeats=%s", item_id, position, suction, water, repeats)
        item = self._find(item_id, position)
        if item is None:
            return
        if item["status"] == STATUS_ACTIVE:
            # live change while the room is being cleaned
            new_s = suction or item["suction"]
            new_w = water or item["water"]
            if new_s == "off" and new_w == "off":
                _LOGGER.warning("Suction and mop cannot both be off — change rejected")
                self._notify()
                return
            if suction:
                item["suction"] = suction
            if water:
                item["water"] = water
            # switch cleaning mode FIRST — robot ignores level changes
            # for components not active in the current mode (e.g. setting
            # suction while in mopping mode does nothing)
            if suction or water:
                mode = (
                    "sweeping" if item["water"] == "off"
                    else "mopping" if item["suction"] == "off"
                    else "sweeping_and_mopping"
                )
                opts = self._opts
                mode_select = opts.get(CONF_MODE_SELECT) or (
                    f"select.{self.vacuum_entity.split('.', 1)[1]}_cleaning_mode"
                )
                try:
                    await self.hass.services.async_call(
                        "select", "select_option",
                        {"entity_id": mode_select, "option": mode}, blocking=True,
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("Live cleaning mode switch failed: %s", err)
            # THEN push levels for components that are not off
            if suction and suction != "off":
                await self._push_level(CONF_SUCTION_SELECT, "_suction_level", suction)
            if water and water != "off":
                await self._push_level(CONF_WATER_SELECT, "_mop_pad_humidity", water)
            self._notify()
            return
        if item["status"] != STATUS_PENDING:
            return
        new_s = suction or item["suction"]
        new_w = water or item["water"]
        if new_s == "off" and new_w == "off":
            _LOGGER.warning("Suction and mop cannot both be off — change rejected")
            self._notify()
            return
        if suction:
            item["suction"] = suction
        if water:
            item["water"] = water
        if repeats:
            item["repeats"] = int(repeats)
        self._notify()

    async def async_start(self) -> None:
        """Start a fresh queue OR resume a paused one."""
        _LOGGER.info("DZQ_ACTION | START | running=%s queue_len=%s pending=%s", self.running, len(self.queue), sum(1 for i in self.queue if i['status'] == STATUS_PENDING))
        self._wash_pending = None  # Kontynuuj/Start przebija oczekujace mycie
        if self.running:
            # kolejka "pracuje", ale robot stoi (np. laduje sie w trakcie pokoju)
            # -> reczne wznowienie "z reki", bez czekania na samoczynny start
            if self._active() is not None:
                vac = self.hass.states.get(self.vacuum_entity)
                if vac is not None and self._robot_waiting(vac):
                    _LOGGER.info("DZQ_ACTION | MANUAL_RESUME | robot stoi/ładuje się")
                    try:
                        await self.hass.services.async_call(
                            "vacuum", "start",
                            {"entity_id": self.vacuum_entity}, blocking=False,
                        )
                    except Exception as err:  # noqa: BLE001
                        _LOGGER.warning("Manual resume failed: %s", err)
            return
        self._dispatch_tries = 0  # swiezy start = pelna pula ponowien
        active = self._active()
        if active is not None:
            # kontynuacja: aktywny pokoj wciaz "w grze" — pogodz stan kolejki
            # z FAKTYCZNYM stanem robota zamiast slepo czekac na event
            self.running = True
            self.paused_reason = None
            self._wait_wash = None
            self._notify()
            self._schedule_watchdog()
            vac = self.hass.states.get(self.vacuum_entity)
            if vac is None:
                return
            a = vac.attributes
            b = self._to_bool
            if vac.state == "paused" or b(a.get("paused")) or b(a.get("cleaning_paused")):
                # robot stoi zapauzowany -> kuksaniec do wznowienia
                try:
                    await self.hass.services.async_call(
                        "vacuum", "start",
                        {"entity_id": self.vacuum_entity}, blocking=False,
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("Resume nudge failed: %s", err)
            elif (not b(a.get("zone_cleaning")) and not b(a.get("started"))
                  and not self._task_running(vac)):
                # robot nie ma juz ZADNEGO zadania (anulowane / zgubione)
                # -> wyslij aktywny pokoj od nowa
                _LOGGER.info(
                    "DZQ_DECISION | REDISPATCH_ON_RESUME | room=%s — robot has "
                    "no task, restarting the active room", active["room"],
                )
                active["status"] = STATUS_PENDING
                await self._dispatch_next()
            return
        if not any(i["status"] == STATUS_PENDING for i in self.queue):
            _LOGGER.info("Queue start requested but no pending items")
            return
        self.running = True
        self.paused_reason = None
        await self._dispatch_next()

    async def async_stop(self) -> None:
        """End the session: stop the robot, send it home, keep the list."""
        _LOGGER.info("DZQ_ACTION | STOP")
        self._cancel_timer()
        self.running = False
        self.paused_reason = "zakończona przyciskiem Stop"
        self._wait_wash = None
        self._expect_stop_until = time.monotonic() + 15
        active = self._active()
        if active is not None:
            self._record_run(active, "skipped")
            active["status"] = STATUS_SKIPPED
        self._session_close()
        self._notify()
        try:
            await self.hass.services.async_call(
                "vacuum", "stop", {"entity_id": self.vacuum_entity}, blocking=True
            )
            await self.hass.services.async_call(
                "vacuum", "return_to_base",
                {"entity_id": self.vacuum_entity}, blocking=False,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Stop failed: %s", err)

    async def async_dock(self) -> None:
        """Send the robot home WITHOUT ending the session: the active room
        goes back to pending, the queue pauses and can be continued later."""
        _LOGGER.info("DZQ_ACTION | DOCK")
        self.running = False
        self.paused_reason = "robot odesłany do bazy"
        self._wait_wash = None
        self._cancel_timer()
        self._expect_stop_until = time.monotonic() + 15
        item = self._active()
        if item is not None:
            item["status"] = STATUS_PENDING
            for key in ("interrupted", "reason", "started_at", "seen_running",
                        "interrupted_since", "stall_warned", "long_warned", "redispatched",
                        "dock_returns", "events", *self._RUN_SCRATCH):
                item.pop(key, None)
        self._notify()
        try:
            await self.hass.services.async_call(
                "vacuum", "return_to_base",
                {"entity_id": self.vacuum_entity}, blocking=False,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("return_to_base failed: %s", err)

    async def async_wash_mops(self) -> None:
        """Reczne mycie mopow: robot wraca do bazy (pokoj wraca do
        oczekujacych, kolejka sie wstrzymuje), tam naciskamy przycisk
        samooczyszczania. Kolejke wznawia sie przyciskiem Kontynuuj."""
        _LOGGER.info("DZQ_ACTION | WASH_MOPS")
        await self.async_dock()
        self.paused_reason = "robot jedzie umyć mopy"
        self._wash_pending = {"since": time.monotonic(), "pressed_at": None}
        self._notify()
        self._schedule_watchdog()
        await self._drive_wash_pending()

    def _self_clean_button(self) -> str:
        base = self.vacuum_entity.split(".", 1)[1] if "." in self.vacuum_entity else ""
        return f"button.{base}_self_clean"

    async def _drive_wash_pending(self) -> None:
        """Gdy robot stoi w bazie, a stacja jeszcze nie myje — przycisk
        samooczyszczania. Wolane z eventu stanu i z watchdoga."""
        w = self._wash_pending
        if w is None:
            return
        now = time.monotonic()
        vac = self.hass.states.get(self.vacuum_entity)
        if vac is None:
            return
        a = vac.attributes
        b = self._to_bool
        if (b(a.get("washing")) or b(a.get("drying"))
                or str(a.get("vacuum_state", "")).lower()
                in ("washing", "drying")):
            self._wash_pending = None  # stacja myje (sama albo po przycisku)
            self.paused_reason = "stacja myje mopy — potem Kontynuuj"
            self._notify()
            return
        if now - w["since"] > DOCK_WAIT_TIMEOUT_S:
            self._wash_pending = None
            self.paused_reason = "mycie mopów nie ruszyło"
            _LOGGER.warning("DZQ_DECISION | WASH_MOPS_TIMEOUT — stacja nie "
                            "zaczęła myć mopów")
            self._user_notify(
                "Robot nie umył mopów: stacja nie zaczęła cyklu mycia. "
                "Sprawdź robota i spróbuj ponownie.", kind="wash")
            self._notify()
            return
        at_base = (vac.state in ("docked", "charging")
                   or b(a.get("charging")))
        last = w.get("pressed_at")
        if at_base and (last is None or now - last > 45):
            w["pressed_at"] = now
            _LOGGER.info("DZQ_DECISION | WASH_MOPS_PRESS | robot w bazie — "
                         "%s", self._self_clean_button())
            try:
                await self.hass.services.async_call(
                    "button", "press",
                    {"entity_id": self._self_clean_button()}, blocking=False,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("self_clean press failed: %s", err)

    async def async_pause(self) -> None:
        """Natychmiastowa pauza: robot staje w miejscu i czeka na decyzję
        (Kontynuuj / Do bazy). Zadanie strefy zostaje w pamięci robota."""
        _LOGGER.info("DZQ_ACTION | PAUSE")
        self.running = False
        self.paused_reason = "wstrzymana — robot stoi w miejscu"
        self._wait_wash = None
        self._cancel_timer()
        self._notify()
        try:
            await self.hass.services.async_call(
                "vacuum", "pause", {"entity_id": self.vacuum_entity},
                blocking=True,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("vacuum.pause failed: %s", err)

        # komenda pauzy potrafi zginac bez bledu (log 23.07 12:29 — robot
        # sprzatal dalej 3 min) -> po 10 s weryfikacja i jedna ponowka
        async def _verify(_now):
            self._unsub_verify = None
            if self.running or self.paused_reason != "wstrzymana — robot stoi w miejscu":
                return  # user juz wznowil / zmienil stan
            st = self.hass.states.get(self.vacuum_entity)
            if st is None or not self._task_running(st):
                return
            _LOGGER.warning("DZQ_DECISION | PAUSE_RETRY — robot nadal sprząta")
            try:
                await self.hass.services.async_call(
                    "vacuum", "pause", {"entity_id": self.vacuum_entity},
                    blocking=True,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("vacuum.pause retry failed: %s", err)

        if self._unsub_verify:
            self._unsub_verify()
        self._unsub_verify = async_call_later(self.hass, 10, _verify)

    async def async_finish_room(self) -> None:
        """Robot dokończy bieżący pokój; kolejka nie wyśle następnego."""
        _LOGGER.info("DZQ_ACTION | FINISH_ROOM")
        self.running = False
        self.paused_reason = "dokończy bieżący pokój i się zatrzyma"
        self._wait_wash = None
        self._cancel_timer()
        self._notify()

    async def async_skip(self) -> None:
        item = self._active()
        _LOGGER.info("DZQ_ACTION | SKIP | active_room=%s", item.get('room') if item else None)
        if item is None:
            return
        self._record_run(item, "skipped")
        item["status"] = STATUS_SKIPPED
        self._expect_stop_until = time.monotonic() + 15
        self._notify()
        try:
            await self.hass.services.async_call(
                "vacuum", "stop", {"entity_id": self.vacuum_entity}, blocking=True
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("vacuum.stop failed during skip: %s", err)
        if self.running:
            self._schedule_dispatch(4)

    async def async_clear(self) -> None:
        _LOGGER.info("DZQ_ACTION | CLEAR | running=%s queue_len=%s", self.running, len(self.queue))
        # robot moze fizycznie sprzatac takze przy SPAUZOWANEJ kolejce
        # (konczy biezacy pokoj) — czyszczenie z aktywnym pokojem musi
        # go zatrzymac i odeslac, nie tylko przy running=True
        had_active = self._active() is not None
        was_running = self.running
        self._cancel_timer()
        self._session_close()
        self.running = False
        self.paused_reason = None
        self._wait_wash = None
        self._expect_stop_until = time.monotonic() + 15
        self.queue.clear()
        self._notify()
        if was_running or had_active:
            try:
                await self.hass.services.async_call(
                    "vacuum", "stop", {"entity_id": self.vacuum_entity},
                    blocking=True,
                )
                await self.hass.services.async_call(
                    "vacuum", "return_to_base",
                    {"entity_id": self.vacuum_entity}, blocking=False,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("stop/return_to_base failed: %s", err)


    async def async_import_rooms(self, rooms: dict, mode: str = "merge") -> None:
        """Bulk-set room definitions (triggers a config entry reload)."""
        from .const import CONF_ROOMS
        current = dict(self.rooms) if mode == "merge" else {}
        current.update(rooms)
        self.hass.config_entries.async_update_entry(
            self.entry,
            options={**self.entry.options, CONF_ROOMS: current},
        )


    async def async_import_from_dreame(self, camera_entity: str | None = None,
                                        mode: str = "merge") -> int:
        """Copy room definitions from dreame-vacuum entity attributes."""
        from .rooms import rooms_from_dreame_attrs
        base = self.vacuum_entity.split(".", 1)[1] if self.vacuum_entity else ""
        candidates = [c for c in (
            camera_entity, f"camera.{base}_map" if base else None,
            self.vacuum_entity or None,
        ) if c]
        for ent in candidates:
            st = self.hass.states.get(ent)
            if st is None:
                continue
            rooms = rooms_from_dreame_attrs(st.attributes)
            if rooms:
                _LOGGER.info("Imported %d rooms from %s", len(rooms), ent)
                await self.async_import_rooms(rooms, mode)
                return len(rooms)
        _LOGGER.warning(
            "No rooms found in dreame entities (checked: %s)", candidates
        )
        return 0


    async def async_detect_rooms(self, mode: str = "merge",
                                 camera_entity: str | None = None) -> int:
        """Import rooms from the dreame integration's 'rooms' attribute."""
        from .rooms import rooms_from_attribute
        name = self.vacuum_entity.split(".", 1)[1] if "." in self.vacuum_entity else ""
        candidates = [camera_entity, f"camera.{name}_map", self.vacuum_entity]
        found: dict = {}
        for ent in candidates:
            if not ent:
                continue
            st = self.hass.states.get(ent)
            if st is None:
                continue
            found = rooms_from_attribute(st.attributes.get("rooms"))
            if found:
                _LOGGER.info("Detected %d rooms from %s", len(found), ent)
                break
        if not found:
            _LOGGER.warning("Room detection found nothing (checked: %s)",
                            [c for c in candidates if c])
            return 0
        await self.async_import_rooms(found, mode)
        return len(found)

    async def async_set_all(self, suction=None, water=None, repeats=None,
                            item_ids=None) -> None:
        """Bulk-apply parameters to pending items (all, or only item_ids)."""
        ids = {int(i) for i in item_ids} if item_ids else None
        for item in self.queue:
            if item["status"] != STATUS_PENDING:
                continue
            if ids is not None and item["id"] not in ids:
                continue
            new_s = suction or item["suction"]
            new_w = water or item["water"]
            if new_s == "off" and new_w == "off":
                _LOGGER.warning(
                    "set_all: '%s' skipped — suction and mop cannot both be off",
                    item["room"],
                )
                continue
            if suction:
                item["suction"] = suction
            if water:
                item["water"] = water
            if repeats:
                item["repeats"] = int(repeats)
        self._notify()

    # ------------------------------------------------------------------
    # presets
    # ------------------------------------------------------------------
    async def async_save_preset(self, name: str, icon: str | None = None) -> None:
        name = (name or "").strip()
        if not name:
            _LOGGER.error("Preset name is required")
            return
        if not self.queue:
            _LOGGER.warning("Queue is empty — nothing to save as preset '%s'", name)
            return
        self.presets[name] = [
            {"room": i["room"], "suction": i["suction"],
             "water": i["water"], "repeats": i["repeats"]}
            for i in self.queue
        ]
        icon = (icon or "").strip()
        if icon:
            self.preset_icons[name] = icon
        elif name not in self.preset_icons:
            self.preset_icons[name] = DEFAULT_PRESET_ICON
        _LOGGER.info("Preset '%s' saved (%d rooms)", name, len(self.queue))
        self._notify()

    async def async_set_preset_icon(self, name: str, icon: str) -> None:
        if name not in self.presets:
            _LOGGER.error("Unknown preset '%s'", name)
            return
        icon = (icon or "").strip() or DEFAULT_PRESET_ICON
        self.preset_icons[name] = icon
        self._notify()

    async def async_load_preset(self, name: str, mode: str = "replace") -> None:
        preset = self.presets.get(name)
        if preset is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="unknown_preset",
                translation_placeholders={"preset": str(name)})
        if mode == "replace":
            self.queue = [i for i in self.queue if i["status"] == STATUS_ACTIVE]
        for it in preset:
            base = self.rooms.get(it["room"])
            if base is None:
                _LOGGER.warning(
                    "Preset '%s': room '%s' no longer defined — skipped",
                    name, it["room"],
                )
                continue
            self.queue.append(
                {
                    "id": self._next_id,
                    "room": it["room"],
                    "icon": base.get("icon", ""),
                    "zone": base["zone"],
                    "suction": it.get("suction", base.get("suction", "standard")),
                    "water": it.get("water", base.get("water", "moist")),
                    "repeats": int(it.get("repeats", base.get("repeats", 1))),
                    "status": STATUS_PENDING,
                }
            )
            self._next_id += 1
        self._notify()

    async def async_delete_preset(self, name: str) -> None:
        self.preset_icons.pop(name, None)
        if self.presets.pop(name, None) is not None:
            self._notify()


    async def async_run(self, preset: str | None = None, rooms=None,
                        mode: str = "replace", start: bool = True) -> None:
        """One-shot for automations: fill the queue and (optionally) start it."""
        # walidacja PRZED czyszczeniem kolejki — literowka nie zostawi pustej
        if preset and preset not in self.presets:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="unknown_preset",
                translation_placeholders={"preset": str(preset)})
        for r in rooms or []:
            name = r if isinstance(r, str) else (r.get("room") if isinstance(r, dict) else None)
            if name and name not in self.rooms:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="unknown_room",
                    translation_placeholders={"room": str(name)})
        if mode == "replace" and (preset or rooms):
            self.queue = [i for i in self.queue if i["status"] == STATUS_ACTIVE]
            self._notify()
        if preset:
            await self.async_load_preset(preset, mode="append")
        for r in rooms or []:
            if isinstance(r, str):
                await self.async_add(r)
            elif isinstance(r, dict) and r.get("room"):
                await self.async_add(
                    r["room"], r.get("suction"), r.get("water"), r.get("repeats")
                )
            else:
                _LOGGER.warning("run: ignoring invalid rooms entry: %s", r)
        if start:
            await self.async_start()

    # ------------------------------------------------------------------
    # orchestration
    # ------------------------------------------------------------------
    def _cancel_timer(self) -> None:
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None

    def _schedule_dispatch(self, delay: int) -> None:
        self._cancel_timer()

        async def _fire(_now):
            self._unsub_timer = None
            if not self.running:
                return  # Stop/Wyczysc/Pauza w miedzyczasie
            await self._dispatch_next()

        self._unsub_timer = async_call_later(self.hass, delay, _fire)

    async def _dispatch_next(self) -> None:
        # Wyscig skip/watchdog (log 23.07 13:56): reconcile wyslal pokoj
        # natychmiast, a 4-sekundowy timer ze skipa odpalil DRUGI dispatch
        # — dwa pokoje "w trakcie" naraz. Kasujemy zawisly timer i nigdy
        # nie wysylamy nastepnego, gdy jakis pokoj wciaz jest aktywny.
        self._cancel_timer()
        if self._active() is not None:
            _LOGGER.info("DZQ_DECISION | DISPATCH_BLOCKED — pokój wciąż "
                            "aktywny: %s", self._active().get("room"))
            return
        nxt = next((i for i in self.queue if i["status"] == STATUS_PENDING), None)
        _LOGGER.info("DZQ_ACTION | DISPATCH_NEXT | next_room=%s pending=%s", nxt.get("room") if nxt else None, sum(1 for i in self.queue if i["status"] == STATUS_PENDING))
        if nxt is None:
            self.running = False
            self.paused_reason = None
            self._notify()
            self._session_close()
            _LOGGER.info("Queue finished — sending the robot back to the dock")
            try:
                await self.hass.services.async_call(
                    "vacuum", "return_to_base",
                    {"entity_id": self.vacuum_entity}, blocking=False,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("return_to_base after queue finish failed: %s", err)
            return

        # log 23.12 12:12: skip odkurzania wysylal mopowanie po 4 s z suchym
        # mopem — kazda sciezka wysylki przechodzi przez te kontrole
        if self._pad_dry and nxt.get("water") != "off":
            await self._go_wet_pad(nxt)
            return

        # po restarcie HA integracja dreame moze jeszcze nie byc zaladowana
        # (log 24.07 10:44: kazde "Kontynuuj" paliło kolejny pokoj na ERROR)
        # — pauza z czytelnym powodem, pokoj zostaje w oczekujacych
        if not self.hass.services.has_service("dreame_vacuum", "vacuum_clean_zone"):
            if self._retry_dispatch("brak usługi dreame_vacuum.vacuum_clean_zone"):
                return
            ir.async_create_issue(
                self.hass, DOMAIN, "dreame_unavailable", is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="dreame_unavailable")
            self.running = False
            self.paused_reason = ("integracja dreame_vacuum niedostępna "
                                  "(po restarcie HA?) — spróbuj za chwilę")
            _LOGGER.warning("DZQ_DECISION | DISPATCH_UNAVAILABLE — brak "
                            "usługi dreame_vacuum.vacuum_clean_zone")
            self._notify()
            self._user_notify(
                "Nie mogę wysłać strefy: integracja dreame_vacuum nie jest "
                "załadowana. Sprawdź integrację Dreame i kliknij Kontynuuj.",
                kind="dispatch",
            )
            return

        self._session_open()
        nxt["status"] = STATUS_ACTIVE
        nxt["started_at"] = time.time()
        # reset per-run flags from any previous attempt
        # (NOT "redispatched" — it caps the watchdog's lost-command retry
        # and must survive the retry dispatch itself)
        for key in ("interrupted", "was_interrupted", "interrupted_since",
                    "reason", "seen_running", "stall_warned", "long_warned", "dock_returns",
                    "events", *self._RUN_SCRATCH):
            nxt.pop(key, None)
        nxt["bat_start"] = self._battery()
        self._dispatched_at = time.monotonic()
        self._wait_wash = None
        self._notify()
        self._schedule_watchdog()

        opts = self._opts
        suction_off = nxt["suction"] == "off"
        water_off = nxt["water"] == "off"
        if suction_off and water_off:
            _LOGGER.error("Room '%s': suction and mop both off — skipping", nxt["room"])
            nxt["status"] = STATUS_ERROR
            self.running = False
            self.paused_reason = "błąd: ssanie i mop wyłączone"
            self._notify()
            return
        data: dict[str, Any] = {
            "entity_id": self.vacuum_entity,
            "zone": [nxt["zone"]],
            "repeats": nxt["repeats"],
        }

        try:
            # cleaning mode: off na ssaniu -> mopping, off na mopie -> sweeping
            mode = (
                "sweeping" if water_off
                else "mopping" if suction_off
                else "sweeping_and_mopping"
            )
            mode_select = opts.get(CONF_MODE_SELECT) or (
                f"select.{self.vacuum_entity.split('.', 1)[1]}_cleaning_mode"
            )
            try:
                await self.hass.services.async_call(
                    "select", "select_option",
                    {"entity_id": mode_select, "option": mode}, blocking=True,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Could not set cleaning mode via %s: %s", mode_select, err)

            # levels go as integer service params (supported by dreame
            # master & dev) — no select round-trips at dispatch time
            if not suction_off:
                data["suction_level"] = SUCTION_TO_INT.get(nxt["suction"], 1)
            if not water_off:
                data["water_volume"] = WATER_TO_INT.get(nxt["water"], 2)

            _LOGGER.info("Dispatching zone for room '%s': %s", nxt["room"], data)
            await self.hass.services.async_call(
                "dreame_vacuum", "vacuum_clean_zone", data, blocking=True
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.error("Failed to start zone for '%s': %s", nxt["room"], err)
            # pokoj WRACA do oczekujacych — Kontynuuj ponowi TEN pokoj,
            # zamiast palic kolejne na ERROR przy kazdym kliknieciu
            nxt["status"] = STATUS_PENDING
            nxt.pop("started_at", None)
            if self._retry_dispatch(f"błąd wysyłki: {err}"):
                self._notify()
                return
            self.running = False
            self.paused_reason = "błąd wysyłki strefy do robota"
            self._notify()
            self._user_notify(
                f"Nie udało się wysłać strefy „{nxt['room']}”: {err}. "
                "Kolejka wstrzymana — Kontynuuj ponowi ten pokój.",
                kind="dispatch",
            )
        else:
            self._dispatch_tries = 0
            self._pad_dry = water_off
            ir.async_delete_issue(self.hass, DOMAIN, "dreame_unavailable")

    async def _go_wet_pad(self, nxt: dict) -> None:
        """Mop jest suchy, a nastepny pokoj jest mopowany: najpierw do bazy
        (stacja myje/namacza mop), dopiero potem wysylamy strefe."""
        _LOGGER.info("DZQ_DECISION | WAIT_DOCK | room=%s — mop suchy, jade po "
                     "namoczenie przed mopowaniem", nxt.get("room"))
        self._wait_wash = {"since": time.monotonic(), "seen": False,
                           "dock": True}
        vac = self.hass.states.get(self.vacuum_entity)
        at_base = vac is not None and (
            vac.state in ("docked", "charging")
            or self._to_bool(vac.attributes.get("charging")))
        if not at_base:
            self._expect_stop_until = time.monotonic() + 30
            try:
                await self.hass.services.async_call(
                    "vacuum", "return_to_base",
                    {"entity_id": self.vacuum_entity}, blocking=False,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("return_to_base (suchy mop) failed: %s", err)
        self._notify()
        self._schedule_watchdog()

    def _note_pad_state(self, attrs: dict) -> None:
        """Mycie/suszenie w stacji = mop jest mokry (po umyciu)."""
        b = self._to_bool
        if (b(attrs.get("washing")) or b(attrs.get("drying"))
                or b(attrs.get("returning_to_wash"))
                or str(attrs.get("vacuum_state", "")).lower()
                in ("washing", "returning_to_wash", "drying")):
            self._pad_dry = False

    def _retry_dispatch(self, why: str) -> bool:
        """Chwilowy problem z wysylka (dreame laduje sie po restarcie, robot
        offline): ponow za DISPATCH_RETRY_S, pauza dopiero po wyczerpaniu."""
        if self._dispatch_tries >= DISPATCH_RETRIES:
            self._dispatch_tries = 0
            return False
        self._dispatch_tries += 1
        _LOGGER.warning("DZQ_DECISION | DISPATCH_RETRY %d/%d za %ds — %s",
                        self._dispatch_tries, DISPATCH_RETRIES,
                        DISPATCH_RETRY_S, why)
        self._schedule_dispatch(DISPATCH_RETRY_S)
        return True

    async def _resume_after_restart(self, _now=None) -> None:
        """Restart HA w przerwie miedzy pokojami: wznow kolejke, gdy robot
        jest wolny. Zajety innym zadaniem -> czekaj na uzytkownika."""
        self._unsub_resume = None
        if self.running or self.paused_reason != "restart Home Assistant":
            return  # uzytkownik juz cos zrobil
        st = self.hass.states.get(self.vacuum_entity)
        if st is None or st.state in ("unavailable", "unknown"):
            self._resume_tries += 1
            if self._resume_tries < RESUME_TRIES:
                self._unsub_resume = async_call_later(
                    self.hass, RESUME_AFTER_RESTART_S, self._resume_after_restart)
            return
        a = st.attributes
        b = self._to_bool
        if (self._task_running(st) or b(a.get("zone_cleaning"))
                or b(a.get("started")) or self._foreign_task(a)):
            self.paused_reason = "po restarcie HA robot zajęty innym zadaniem"
            self._notify()
            self._user_notify(
                "Po restarcie Home Assistant robot jest zajęty innym zadaniem "
                "— kolejka czeka. Naciśnij Kontynuuj, gdy skończy.")
            return
        _LOGGER.info("DZQ_DECISION | RESUME_AFTER_RESTART")
        await self.async_start()

    @staticmethod
    def _to_bool(v) -> bool:
        if isinstance(v, bool):
            return v
        return str(v).strip().lower() in ("true", "on", "1", "yes")

    def _task_interrupted(self, new_state) -> bool:
        """True, gdy robot przerwal pokoj i pojechal do bazy, ale zadanie
        NIE jest ukonczone (ladowanie z wznowieniem, mycie/suszenie mopa,
        recznie wstrzymane zadanie). Oparte na polach boolean integracji
        dreame — patrz atrybuty encji vacuum.

        Kluczowe: 'washing_available' / 'drying_available' to tylko
        informacja o mozliwosciach stacji, a NIE 'robi to teraz' —
        czytamy wylacznie flagi biezacego stanu.
        """
        a = new_state.attributes
        b = self._to_bool

        # Nadrzedny sygnal: jesli robot nie ma juz zadania strefowego,
        # pokoj jest SKONCZONY.  Mycie/ladowanie po skonczonym pokoju
        # to serwis post-clean, nie przerwanie mid-room.
        if not b(a.get("zone_cleaning")) and not b(a.get("started")):
            return False

        # 0) sensor task_status integracji dreame — autorytatywna faza
        #    zadania (zone_cleaning_paused / docking_paused / ...)
        ts = self._task_status_value()
        if ts and "paused" in ts:
            return True

        # 1) vacuum_state — wartosci wg realnego enuma dreame (StateOld
        #    dla L10 Prime); *_available to zdolnosci doku, nie stan
        vs = str(a.get("vacuum_state", "")).lower()
        if vs in (
            "returning_to_wash", "washing", "washing_paused", "drying",
            "charging", "smart_charging", "clean_add_water", "paused",
        ):
            return True

        # 2) faktycznie trwajace / wstrzymane czynnosci serwisowe
        if b(a.get("washing")) or b(a.get("washing_paused")):
            return True
        if b(a.get("drying")) or b(a.get("auto_emptying")):
            return True

        # 3) zadanie wstrzymane (recznie, w drodze do bazy, albo przez
        #    niski akumulator — cleaning_paused to dedykowana flaga)
        if b(a.get("paused")) or b(a.get("returning_paused")):
            return True
        if b(a.get("cleaning_paused")):
            return True

        # 4) powrot do bazy / ladowanie, ale z wlaczonym wznawianiem —
        #    robot sam dokonczy pokoj, wiec czekamy
        resume = b(a.get("resume_cleaning"))
        if resume and b(a.get("charging")):
            return True
        # L10 Prime reports returning=true AND running=true simultaneously
        # when going back to wash — don't require not-running
        if resume and b(a.get("returning")):
            return True

        return False

    def _maybe_reclaim(self, item: dict, attrs: dict) -> None:
        """Po restarcie HA robot nadal wykonuje nasza strefe -> przejmujemy
        zadanie z powrotem (sledzenie przerw, DONE, dalsza kolejka)."""
        if not item.get("restored"):
            return
        if not self._to_bool(attrs.get("zone_cleaning")):
            return  # robot bez zadania — rozstrzygnie watchdog (task_gone)
        item.pop("restored", None)
        if not self.running and self.paused_reason == "restart Home Assistant":
            self.running = True
            self.paused_reason = None
        _LOGGER.info("DZQ_DECISION | RECLAIMED | room=%s — robot "
                        "kontynuuje zadanie po restarcie HA", item["room"])
        self._schedule_watchdog()
        self._notify()

    def _foreign_task(self, attrs: dict) -> bool:
        """Robot wykonuje zadanie, ktore NIE jest nasza strefa — np. power
        na podniesionym robocie startuje pelne sprzatanie domu (log 24.07
        08:31: task_status 'cleaning', cleaned_area zresetowane, a kolejka
        przez 10 min myslala, ze to nadal jej pokoj)."""
        b = self._to_bool
        if b(attrs.get("zone_cleaning")):
            return False
        if (b(attrs.get("segment_cleaning")) or b(attrs.get("spot_cleaning"))
                or b(attrs.get("cruising"))):
            return True
        return self._task_status_value() in (
            "cleaning", "segment_cleaning", "spot_cleaning", "cruising",
            "fast_mapping",
        )

    def _robot_waiting(self, state) -> bool:
        """Robot ma zadanie, ale stoi (pauza / ladowanie w trakcie pokoju)."""
        a = state.attributes
        b = self._to_bool
        return (state.state in ("paused", "charging")
                and (b(a.get("paused")) or b(a.get("cleaning_paused"))
                     or b(a.get("charging"))))

    def _task_running(self, state) -> bool:
        """Czy robot faktycznie sprzata (nie stoi, nie wstrzymany).

        Powrot do bazy raportuje running=True — to NIE jest sprzatanie:
        traktowanie go jako "wznowil" kasowalo flage przerwania w polowie
        drogi do doku (log 23.07 10:10, domek po 2h pauzy -> falszywe done).
        """
        a = state.attributes
        b = self._to_bool
        return (b(a.get("running")) and not b(a.get("paused"))
                and not b(a.get("returning")))

    # ------------------------------------------------------------------
    # diagnostyka: bateria, pozycja, incydenty
    # ------------------------------------------------------------------
    # pola jednego przebiegu pokoju — czyszczone przy kazdym (re)starcie
    _RUN_SCRATCH = ("bat_start", "bat_used", "track", "stuck_pos",
                    "err_escalated")

    def _battery(self) -> float | None:
        st = self.hass.states.get(self.vacuum_entity)
        try:
            return float(st.attributes.get("battery"))
        except (AttributeError, TypeError, ValueError):
            return None

    def _track_battery(self, item: dict, old_a, new_a) -> None:
        """Zuzycie baterii przez pokoj = suma spadkow poza ladowaniem, wiec
        ladowanie w srodku pokoju nie zaniza wyniku."""
        try:
            drop = float(old_a.get("battery")) - float(new_a.get("battery"))
        except (TypeError, ValueError):
            return
        if drop > 0 and not self._to_bool(new_a.get("charging")):
            item["bat_used"] = item.get("bat_used", 0) + drop

    def _map_entity(self) -> str:
        return f"camera.{self.vacuum_entity.split('.', 1)[-1]}_map"

    def _position(self) -> list | None:
        """Pozycja robota [x, y] w mm (uklad stref) z kamery mapy dreame."""
        st = self.hass.states.get(self._map_entity())
        try:
            pos = st.attributes.get("vacuum_position")
            # dreame daje obiekt Point (x, y, a); dict tylko po serializacji
            x, y = (pos["x"], pos["y"]) if isinstance(pos, dict) else (pos.x, pos.y)
            return [round(float(x)), round(float(y))]
        except (AttributeError, KeyError, TypeError, ValueError):
            return None

    @staticmethod
    def _run_mode(item: dict) -> str:
        if item.get("water") == "off":
            return "sweeping"
        return "mopping" if item.get("suction") == "off" else "sweeping_and_mopping"

    @callback
    def _on_map_update(self, event: Event) -> None:
        """Kamera mapy odswieza sie co ~3 s — zapis toru, gdy robot sprzata
        aktywny pokoj (bez dojazdow do doku i postojow)."""
        item = self._active()
        st = self.hass.states.get(self.vacuum_entity)
        if item is None or st is None or not self._task_running(st):
            return
        pos = self._position()
        if pos is None:
            return
        if self._path_item != item["id"]:
            self._path, self._path_item = [], item["id"]
        if not self._path or abs(self._path[-1][0] - pos[0]) + abs(self._path[-1][1] - pos[1]) >= 100:
            self._path.append(pos)
            del self._path[:-4000]

    def _record_incident(self, item: dict | None, kind: str, reason: str) -> None:
        """kind: error | stuck | cancel — z pozycja robota (mapa problemow)."""
        inc = {
            "ts": round(time.time()),
            "kind": kind,
            "reason": reason,
            "room": item.get("room") if item else None,
            "mode": self._run_mode(item) if item else None,
            "suction": item.get("suction") if item else None,
            "pos": self._position(),
        }
        self.incidents.append(inc)
        del self.incidents[:-INCIDENTS_MAX]
        _LOGGER.warning("DZQ_DECISION | INCIDENT | kind=%s room=%s reason=%s "
                        "pos=%s", kind, inc["room"], reason, inc["pos"])

    def _check_stuck(self, item: dict) -> None:
        """Watchdog co ~60 s: robot sprzata, a od STUCK_WINDOW_S stoi w
        promieniu STUCK_MOVE_MM -> incydent + push (raz na miejsce)."""
        pos = self._position()
        if pos is None:
            return
        now = round(time.time())
        track = item.setdefault("track", [])
        if track and now - track[-1][0] > 150:
            track.clear()  # przerwa (dok, mycie) — nie porownuj z pozycja sprzed niej
        track.append([now, *pos])
        del track[:-10]
        if not is_stuck(track, STUCK_WINDOW_S, STUCK_MOVE_MM):
            return
        last = item.get("stuck_pos")
        if last and abs(last[0] - pos[0]) + abs(last[1] - pos[1]) < 1000:
            return
        item["stuck_pos"] = pos
        mins = STUCK_WINDOW_S // 60
        self._record_incident(item, "stuck", f"brak ruchu {mins} min")
        self._user_notify(
            f"Robot chyba utknął w pokoju „{item['room']}” — od {mins} min "
            "nie zmienia pozycji.", push=True, kind="stuck")
        self._notify()

    # ------------------------------------------------------------------
    # shared decision helpers
    # ------------------------------------------------------------------
    def _user_notify(self, message: str, push: bool = False,
                     kind: str = "status") -> None:
        """Persistent notification w HA; push=True dodatkowo przez usluge
        notify z opcji (telefon) — tylko gdy robot potrzebuje pomocy."""
        try:
            from homeassistant.components.persistent_notification import (
                async_create,
            )
            # osobne id per rodzaj — blad nie nadpisuje np. ostrzezenia
            async_create(self.hass, message, title="Dreame Zone Queue",
                         notification_id=f"dreame_zone_queue_{kind}")
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("persistent_notification failed: %s", err)
        svc = (self._opts.get(CONF_NOTIFY_SERVICE) or "").strip()
        if push and svc:
            self.hass.async_create_task(self._push(svc, message))

    async def _push(self, svc: str, message: str) -> None:
        """Push na telefon; blad (literowka w usludze, telefon wylogowany)
        trafia do Napraw zamiast ginac w tle."""
        try:
            await self.hass.services.async_call(
                "notify", svc.removeprefix("notify."),
                {"title": "Robot sprzątający", "message": message},
                blocking=True)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Push przez %s nieudany: %s", svc, err)
            ir.async_create_issue(
                self.hass, DOMAIN, "notify_failed", is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key="notify_failed",
                translation_placeholders={"service": svc, "error": str(err)})
            return
        ir.async_delete_issue(self.hass, DOMAIN, "notify_failed")

    @staticmethod
    def _interrupt_reason(attrs: dict) -> str:
        """Human-readable (PL) reason for an interruption, for the card."""
        b = QueueManager._to_bool
        if b(attrs.get("has_error")):
            return f"błąd: {attrs.get('error') or '?'}"
        if b(attrs.get("washing")) or b(attrs.get("washing_paused")):
            return "mycie mopa"
        if str(attrs.get("vacuum_state", "")).lower() == "returning_to_wash":
            return "jedzie myć mopa"
        if b(attrs.get("drying")):
            return "suszenie mopa"
        if b(attrs.get("returning")) and not b(attrs.get("charging")):
            return "wraca do bazy"
        if b(attrs.get("cleaning_paused")) or b(attrs.get("charging")):
            return "ładowanie"
        if b(attrs.get("auto_emptying")):
            return "opróżnianie kurzu"
        if b(attrs.get("paused")) or b(attrs.get("returning_paused")):
            return "wstrzymany"
        return "przerwane"

    def _abandoned(self, item: dict) -> bool:
        """'Ukonczone' przychodzace, gdy pokoj wisi jako przerwany dluzej
        niz okno firmware (~30 min) = porzucenie zadania, nie sukces."""
        if not item.get("interrupted"):
            return False
        since = item.get("interrupted_since")
        return bool(since) and time.time() - since > ABANDON_S

    def _mark_interrupted(self, item: dict, reason: str,
                          notify_user: bool = False) -> None:
        item["interrupted"] = True
        # kazde normalne zakonczenie pokoju przechodzi przez dojazd do
        # bazy — gdyby ustawial was_interrupted, statystyki ETA nie
        # zapisalyby sie NIGDY (guard w _finish_item je pomija)
        if reason != "wraca do bazy":
            item["was_interrupted"] = True
        if reason in self._DOCK_REASONS:
            # przerwy serwisowe w doku — "ile powrotow do bazy" w historii
            item["dock_returns"] = item.get("dock_returns", 0) + 1
        # epizod poboczny do kolumny "Uwagi" w historii (zamykany po RESUMED)
        item.setdefault("events", []).append(
            {"reason": reason, "since": time.time()})
        item["interrupted_since"] = time.time()
        item["reason"] = reason
        _LOGGER.info("DZQ_DECISION | INTERRUPTED | room=%s reason=%s",
                        item["room"], reason)
        if reason.startswith("błąd"):
            self._record_incident(item, "error", reason)
        if notify_user:
            self._user_notify(
                f"Pokój „{item['room']}”: {reason}. Kolejka czeka.",
                push=reason.startswith("błąd"),
            )
        self._notify()

    @staticmethod
    def _close_event(item: dict) -> None:
        """Zamknij trwajacy epizod poboczny (przy wznowieniu sprzatania)."""
        evs = item.get("events")
        if evs and evs[-1].get("end") is None:
            evs[-1]["end"] = time.time()

    @staticmethod
    def _events_summary(item: dict) -> list:
        """Epizody poboczne przebiegu: [{reason, dur}] — scalone kolejne
        o tym samym powodzie, bez szumu (<10 s) i bez koncowego dojazdu."""
        out = []
        for e in item.get("events", []):
            dur = round((e.get("end") or time.time()) - e["since"])
            reason = e["reason"]
            if reason == "wraca do bazy" or dur < 10:
                continue
            if out and out[-1]["reason"] == reason:
                out[-1]["dur"] += dur
            else:
                out.append({"reason": reason, "dur": dur})
        return out

    def _session(self) -> dict | None:
        """Otwarta sesja kolejki (ended=None) albo None."""
        if self.sessions and self.sessions[-1].get("ended") is None:
            return self.sessions[-1]
        return None

    def _session_open(self) -> dict:
        s = self._session()
        if s is None:
            s = {"id": self._next_id, "started": round(time.time()),
                 "ended": None, "runs": []}
            self._next_id += 1
            self.sessions.append(s)
            del self.sessions[:-50]
            _LOGGER.info("DZQ_DECISION | SESSION_OPEN | id=%s", s["id"])
        return s

    def _session_close(self) -> None:
        s = self._session()
        if s is not None:
            s["ended"] = round(time.time())
            _LOGGER.info("DZQ_DECISION | SESSION_CLOSE | id=%s runs=%s",
                            s["id"], len(s["runs"]))

    def _record_run(self, item: dict, outcome: str) -> None:
        """Wpis do historii pokoju (karta statystyk). Zapis na dysk robi
        _notify() wolane przez kazda sciezke konczaca przebieg."""
        started = item.get("started_at")
        if not started:
            return
        pct = cleaned = None
        st = self.hass.states.get(self.vacuum_entity)
        try:
            x1, y1, x2, y2 = item["zone"]
            zone_m2 = abs(x2 - x1) * abs(y2 - y1) / 1_000_000
            cleaned = float(st.attributes.get("cleaned_area"))
            if zone_m2 > 0:
                pct = min(100, round(100 * cleaned / zone_m2))
        except (TypeError, ValueError, KeyError, AttributeError):
            pass
        runs = self.history.setdefault(item["room"], [])
        entry = {
            "ts": round(started),
            "dur": round(time.time() - started),
            "custom": bool(item.get("custom")),  # wycinek (strefa), nie zdefiniowany pokoj
            "pct": pct,
            "suction": item.get("suction"),
            "water": item.get("water"),
            "repeats": item.get("repeats", 1),
            "mode": self._run_mode(item),
            "outcome": outcome,
            "returns": item.get("dock_returns", 0),
            "events": self._events_summary(item),
            # diagnostyka (od 2.0.0-beta.23): m² wg robota i zuzyta bateria
            "area": cleaned,
            "bat_start": item.get("bat_start"),
            "bat_end": self._battery(),
            "bat_used": (round(item.get("bat_used", 0))
                         if item.get("bat_start") is not None else None),
            # objazdy przeszkod (od 2.0.0-beta.25) — heatmapa „zbacza z toru"
            "detours": self._take_detours(item),
        }
        runs.append(entry)
        del runs[:-HISTORY_MAX_RUNS]
        # kopia do raportu biezacej sesji kolejki (z pokojem i strefa
        # — mapka w widgecie historii kolejek)
        sess = self._session()
        if sess is not None:
            sess["runs"].append(
                {"room": item["room"], "zone": list(item["zone"]), **entry})
            del sess["runs"][:-200]

    def _take_detours(self, item: dict) -> list:
        if self._path_item != item["id"]:
            return []
        path, self._path, self._path_item = self._path, [], None
        # surowy tor do strojenia progow find_detours
        if self.feedback:
            self._fb("PATH | %s | %s" % (item["room"], path))
        return find_detours(path, item["zone"])[:30]

    def _area_ratio(self, item: dict) -> float | None:
        """Sprzatnieta czesc strefy (0..1); None gdy brak danych lub strefa
        za mala (cleaned_area zaokragla sie do pelnych m²)."""
        st = self.hass.states.get(self.vacuum_entity)
        if st is None:
            return None
        try:
            x1, y1, x2, y2 = item["zone"]
            zone_m2 = abs(x2 - x1) * abs(y2 - y1) / 1_000_000
            cleaned = float(st.attributes.get("cleaned_area"))
        except (TypeError, ValueError, KeyError):
            return None
        if zone_m2 < 3:
            return None
        return max(0.0, cleaned / zone_m2)

    def current_run(self) -> dict | None:
        """Trwajacy przebieg aktywnego pokoju w formacie wpisu historii
        (outcome='active') — do widokow historii, na zywo."""
        item = self._active()
        if item is None or not item.get("started_at"):
            return None
        ratio = self._area_ratio(item)
        return {
            "room": item["room"],
            "ts": round(item["started_at"]),
            "dur": round(time.time() - item["started_at"]),
            "pct": None if ratio is None else min(100, round(ratio * 100)),
            "suction": item.get("suction"),
            "water": item.get("water"),
            "repeats": item.get("repeats", 1),
            "mode": self._run_mode(item),
            "outcome": "active",
            "returns": item.get("dock_returns", 0),
            "events": self._events_summary(item),
        }

    def _next_needs_wet_pad(self, item: dict) -> bool:
        """Skonczony pokoj byl BEZ wody, a nastepny oczekujacy jest mopowany:
        robot musi dojechac do bazy i namoczyc mop, zanim dostanie strefe."""
        if item.get("water") != "off":
            return False
        nxt = next((i for i in self.queue if i["status"] == STATUS_PENDING), None)
        return nxt is not None and nxt.get("water") != "off"

    def _after_finish_dispatch(self, item: dict, direct: bool = False) -> None:
        """Wspolny ogon po zamknieciu pokoju: wash-wait albo kolejny."""
        if not self.running:
            return
        if direct:
            # robot jest w drodze do bazy — nowa strefa przerywa powrot;
            # anulowanie starego zadania przez firmware to nie "stop usera"
            self._expect_stop_until = time.monotonic() + 30
            self._schedule_dispatch(0)
        elif self.wait_wash and item.get("water") != "off":
            # nie wysylaj kolejnego pokoju, dopoki stacja nie umyje mopa
            self._wait_wash = {"since": time.monotonic(), "seen": False}
            _LOGGER.info("DZQ_DECISION | WAIT_WASH | room=%s", item["room"])
            self._schedule_watchdog()
        elif self._next_needs_wet_pad(item):
            # odkurzanie -> mopowanie: nie przerywaj powrotu do bazy, poczekaj
            # az robot dojedzie (namoczy mop), dopiero potem wyslij strefe
            self._wait_wash = {"since": time.monotonic(), "seen": False,
                               "dock": True}
            _LOGGER.info("DZQ_DECISION | WAIT_DOCK | room=%s — nastepny "
                         "pokoj mopowany, czekam na baze", item["room"])
            self._schedule_watchdog()
        else:
            self._schedule_dispatch(self.delay_between_s)

    _DOCK_REASONS = ("mycie mopa", "jedzie myć mopa", "suszenie mopa",
                     "ładowanie", "opróżnianie kurzu")

    def _refresh_interrupt_reason(self, item: dict, attrs: dict) -> None:
        """Przyczyna przerwania zmienia sie w trakcie (log 11.08: powrot
        do bazy przeszedl w 19 min ladowania, a etykieta zostala "wraca
        do bazy" — ladowanie zniknelo z Uwag, powrotow i nie wykluczylo
        czasu ze statystyk). Zamykamy stary epizod i otwieramy nowy."""
        if not item.get("interrupted"):
            return
        new_reason = self._interrupt_reason(attrs)
        old_reason = item.get("reason")
        if new_reason == old_reason:
            return
        self._close_event(item)
        item["reason"] = new_reason
        if new_reason != "wraca do bazy":
            # realna przerwa serwisowa/reczna: czas pokoju nie moze
            # trafic do sredniej ETA
            item["was_interrupted"] = True
        if (new_reason in self._DOCK_REASONS
                and old_reason not in self._DOCK_REASONS):
            item["dock_returns"] = item.get("dock_returns", 0) + 1
        item.setdefault("events", []).append(
            {"reason": new_reason, "since": time.time()})
        if new_reason.startswith("błąd"):
            self._record_incident(item, "error", new_reason)
        _LOGGER.info("DZQ_DECISION | REASON_CHANGE | room=%s %s → %s",
                        item["room"], old_reason, new_reason)
        self._notify()

    def _direct_next_ok(self, item: dict, new) -> bool:
        """Robot skonczyl pokoj BEZ mopa (samo odkurzanie) i rusza do bazy ->
        zaliczamy pokoj od razu i wysylamy nastepny (bez dojazdu do bazy).
        Po mopowaniu powrot zostaje — stacja myje mop przed kolejna strefa.
        Powrot zostaje tez, gdy NASTEPNY pokoj jest mopowany — mop musi
        zostac namoczony w bazie (log 21.11: jazda na sucho). L10 Prime raportuje powrot na koniec pokoju i na
        ladowanie identycznie (returning, resume_cleaning=True) — rozroznia
        je bateria i sprzatnieta czesc strefy."""
        if not (self.direct_next and self.running) or new.state != "returning":
            return False
        a = new.attributes
        b = self._to_bool
        if (str(a.get("vacuum_state", "returning")).lower() != "returning"
                or b(a.get("returning_to_wash")) or b(a.get("charging"))):
            return False
        if item.get("water") != "off":
            return False  # mop pracowal -> baza (mycie mopa)
        if not any(i["status"] == STATUS_PENDING for i in self.queue):
            return False  # koniec kolejki -> baza
        if self._next_needs_wet_pad(item):
            return False  # nastepny pokoj mopowany -> baza (namoczenie mopa)
        bat = self._battery()
        if bat is None or bat < self.direct_min_battery:
            return False
        ratio = self._area_ratio(item)
        return ratio is not None and ratio >= DIRECT_MIN_AREA_RATIO

    def _finish_item(self, item: dict, why: str, state_str: str,
                     direct: bool = False) -> None:
        """Mark the active item done and (if running) line up the next one."""
        # porzucone / anulowane / niedostepne zadanie tez przychodzi jako
        # "completed" — centralny guard dla wszystkich sciezek DONE.
        # Firmware L10 Prime nie emituje eventu dreame_vacuum_task_status,
        # wiec rozrozniamy po sprzatnietej powierzchni (log 23-24.07):
        # realne zakonczenia 57-82%, domek/stop w trakcie 1-39%,
        # zamkniete drzwi (robot nie wjechal) <5%.
        if self._abandoned(item):
            self._cancel_active(item, "robot porzucił wstrzymane zadanie")
            return
        ratio = self._area_ratio(item)
        if ratio is not None and ratio < UNREACHABLE_AREA_RATIO:
            # pokoj niedostepny (zamkniete/uchylone drzwi) -> pomin, jedz dalej
            self._record_run(item, "skipped")
            item["interrupted"] = False
            item.pop("reason", None)
            item["status"] = STATUS_SKIPPED
            _LOGGER.info(
                "DZQ_DECISION | UNREACHABLE | room=%s cleaned=%.0f%% — "
                "pokój pominięty, kolejka jedzie dalej",
                item["room"], ratio * 100)
            self._user_notify(
                f"Pokój „{item['room']}”: robot nie wjechał do strefy "
                f"(sprzątnięte {ratio:.0%}) — zamknięte drzwi? "
                "Pokój pominięty, kolejka jedzie dalej."
            )
            self._notify()
            self._after_finish_dispatch(item)
            return
        if ratio is not None and ratio < CANCEL_AREA_RATIO:
            self._cancel_active(
                item,
                "zatrzymano na robocie — sprzątnięte %.0f%% strefy"
                % (ratio * 100))
            return
        started = item.get("started_at") or 0
        duration = time.time() - started if started else 0
        item["interrupted"] = False
        item.pop("reason", None)
        item["status"] = STATUS_DONE
        self._record_run(item, "done")
        # przerwane przebiegi (ladowanie/mycie w srodku) psuja srednia — pomijamy
        if 30 < duration < 4 * 3600 and not item.get("was_interrupted"):
            per_pass = duration / max(1, item.get("repeats", 1))
            s = self.stats.setdefault(item["room"], {"avg_s": per_pass, "n": 0})
            n = min(s.get("n", 0), 9)
            s["avg_s"] = (s["avg_s"] * n + per_pass) / (n + 1)
            s["n"] = n + 1
        self._last_done = (item["id"], time.monotonic())
        _LOGGER.info("DZQ_DECISION | %s | room=%s state=%s duration=%.0fs",
                        why, item["room"], state_str, duration)
        if not self.running and self.paused_reason and "dokończy" in self.paused_reason:
            self.paused_reason = "pokój dokończony — kolejka wstrzymana"
        self._notify()
        self._after_finish_dispatch(item, direct)

    @callback
    def _cancel_active(self, item: dict, reason: str) -> None:
        """User cancelled the task on the robot/app — pause, don't advance."""
        self._cancel_timer()
        self.running = False
        self.paused_reason = reason
        self._wait_wash = None
        self._record_run(item, "cancelled")
        self._record_incident(item, "cancel", reason)
        item["status"] = STATUS_PENDING
        for key in ("interrupted", "reason", "started_at", "seen_running",
                    "interrupted_since", "stall_warned", "long_warned", "redispatched",
                    "dock_returns", "events", *self._RUN_SCRATCH):
            item.pop(key, None)
        _LOGGER.warning("DZQ_DECISION | CANCELLED | room=%s reason=%s",
                        item["room"], reason)
        self._user_notify(
            f"Sprzątanie anulowane ({reason}) — kolejka wstrzymana na pokoju "
            f"„{item['room']}”. Naciśnij Kontynuuj, aby wznowić."
        )
        self._notify()

    # ------------------------------------------------------------------
    # wash-wait (between rooms)
    # ------------------------------------------------------------------
    def _advance_wash_wait(self, attrs: dict) -> None:
        """Progress the between-rooms mop-wash wait; dispatch when done."""
        if self._wait_wash is None:
            return
        b = self._to_bool
        vs = str(attrs.get("vacuum_state", "")).lower()
        busy = (b(attrs.get("washing")) or b(attrs.get("washing_paused"))
                or b(attrs.get("returning_to_wash"))
                or vs in ("returning_to_wash", "washing", "washing_paused",
                          "clean_add_water"))
        dock_wait = bool(self._wait_wash.get("dock"))
        if dock_wait and (b(attrs.get("charging"))
                          or vs in ("charging", "smart_charging", "docked")):
            busy = True  # dojechal do bazy
        if busy:
            self._wait_wash["seen"] = True
            if not dock_wait:
                return
        elif b(attrs.get("drying")):
            # suszenie = mycie skonczone; trwa godzinami i mozna je
            # bezpiecznie przerwac — bez tego wait ZAWSZE konczyl sie
            # 3-minutowym timeoutem (log 23.07 10:44)
            self._wait_wash["seen"] = True
        # dojazd do bazy trwa dluzej niz samo mycie
        limit = DOCK_WAIT_TIMEOUT_S if dock_wait else WASH_WAIT_TIMEOUT_S
        timed_out = time.monotonic() - self._wait_wash["since"] > limit
        if self._wait_wash["seen"] or timed_out:
            if timed_out and not self._wait_wash["seen"]:
                _LOGGER.warning(
                    "DZQ_DECISION | WASH_WAIT_TIMEOUT — dispatching anyway")
            self._wait_wash = None
            self._pad_dry = False
            if self.running:
                self._schedule_dispatch(self.delay_between_s)

    # ------------------------------------------------------------------
    # watchdog / reconciliation (event-loss safety net)
    # ------------------------------------------------------------------
    def _schedule_watchdog(self) -> None:
        if self._unsub_watchdog:
            return

        async def _fire(_now):
            self._unsub_watchdog = None
            try:
                await self._async_reconcile()
            finally:
                if self.running or self._active() or self._wait_wash:
                    self._schedule_watchdog()

        self._unsub_watchdog = async_call_later(self.hass, WATCHDOG_S, _fire)

    async def _async_reconcile(self) -> None:
        """Level-based check of queue vs robot — recovers from lost events."""
        st = self.hass.states.get(self.vacuum_entity)
        if st is None:
            return
        a = st.attributes
        b = self._to_bool
        item = self._active()

        self._note_pad_state(a)
        if self._wash_pending is not None:
            self.hass.async_create_task(self._drive_wash_pending())
        if item is None:
            self._advance_wash_wait(a)
            if (self.running and self._wait_wash is None
                    and self._unsub_timer is None
                    and any(i["status"] == STATUS_PENDING for i in self.queue)):
                _LOGGER.info("DZQ_DECISION | WATCHDOG_DISPATCH — queue "
                                "running but nothing scheduled")
                await self._dispatch_next()
            return

        if time.monotonic() - self._dispatched_at < self.grace_s:
            return

        self._maybe_reclaim(item, a)

        # power/aplikacja uruchomily INNE zadanie -> nie sledz go jako
        # naszego pokoju; pauza i czytelny powod
        if self._foreign_task(a):
            self._cancel_active(
                item,
                "robot wykonuje inne zadanie (uruchomione przyciskiem "
                "lub aplikacją)")
            return

        if self._task_running(st):
            item["seen_running"] = True
            self._check_stuck(item)
            if item.get("interrupted"):
                item["interrupted"] = False
                for key in ("reason", "interrupted_since", "stall_warned", "long_warned"):
                    item.pop(key, None)
                self._close_event(item)
                _LOGGER.info("DZQ_DECISION | RESUMED (watchdog) | room=%s",
                                item["room"])
                self._notify()
            return

        if st.state == "error" or b(a.get("has_error")):
            if not item.get("interrupted"):
                self._mark_interrupted(item, self._interrupt_reason(a),
                                       notify_user=True)
            last = self.incidents[-1] if self.incidents else None
            if (last and last["pos"] is None and last["kind"] == "error"
                    and last["room"] == item["room"]):
                # robot stoi z bledem w miejscu incydentu — dopisz pozycje,
                # gdy kamera mapy nie miala jej w chwili bledu
                last["pos"] = self._position()
            waited = time.time() - item.get("interrupted_since", time.time())
            if waited > ERROR_ESCALATE_S and not item.get("err_escalated"):
                # pierwsze powiadomienie latwo przeoczyc (log 23.09: robot
                # stal z bledem Restricted 72 h)
                item["err_escalated"] = True
                self._user_notify(
                    f"Robot nadal stoi z błędem ({item.get('reason')}) w pokoju "
                    f"„{item['room']}” — od {int(waited // 60)} min.", push=True,
                    kind="error")
                self._notify()
            return

        if self._task_interrupted(st):
            if not item.get("interrupted"):
                self._mark_interrupted(item, self._interrupt_reason(a))
            else:
                self._refresh_interrupt_reason(item, a)
                # Ostrzezenie PRZED porzuceniem zadania przez firmware
                # (~30 min RECZNEJ pauzy). Mycie / suszenie / auto-pauza
                # przy niskiej baterii (cleaning_paused) to legalne przerwy
                # — firmware sam je wznowi. Ale paused=True w doku podczas
                # ladowania NIE wznowi sie samo (log 24.07: 38 min zombie
                # bez ostrzezenia), wiec ladowanie juz nie wylacza alarmu.
                manual_pause = (
                    b(a.get("paused"))
                    and not b(a.get("cleaning_paused"))
                    and not b(a.get("washing"))
                    and not b(a.get("washing_paused"))
                    and not b(a.get("drying"))
                )
                waited = time.time() - item.get("interrupted_since",
                                                time.time())
                if (manual_pause and waited > STALL_WARN_S
                        and not item.get("stall_warned")):
                    item["stall_warned"] = True
                    self._user_notify(
                        f"Robot stoi wstrzymany na pokoju „{item['room']}” "
                        f"od {int(waited // 60)} min. Wznów go w ciągu ok. "
                        "5 min — inaczej firmware porzuci zadanie i pokój "
                        "zacznie się od nowa.",
                        push=True, kind="stall",
                    )
                    self._notify()
                if waited > INTERRUPT_WARN_S and not item.get("long_warned"):
                    item["long_warned"] = True
                    self._user_notify(
                        f"Pokój „{item['room']}”: przerwa trwa już "
                        f"{waited / 3600:.1f} h ({item.get('reason')}) — robot "
                        "nie wrócił do sprzątania.", push=True, kind="long_break")
                    self._notify()
            return

        # zadanie znikniete + robot odstawiony -> przegapiony koniec
        task_gone = not b(a.get("zone_cleaning")) and not b(a.get("started"))
        if task_gone and st.state in ("docked", "idle", "charging"):
            if not b(a.get("located", True)):
                self._cancel_active(item, "robot zgubił pozycję")
                return
            if self._abandoned(item):
                self._cancel_active(
                    item, "robot porzucił wstrzymane zadanie")
                return
            if item.get("restored") and not item.get("seen_running"):
                # restart w trakcie, a robot nie ma juz zadania — nie wiemy,
                # czy pokoj skonczony; wraca do oczekujacych BEZ redispatchu
                item["status"] = STATUS_PENDING
                for key in ("restored", "interrupted", "reason", "started_at",
                            "seen_running", "interrupted_since",
                            "stall_warned", "long_warned", "redispatched", "dock_returns",
                            "events", *self._RUN_SCRATCH):
                    item.pop(key, None)
                _LOGGER.warning("DZQ_DECISION | RESTORED_NO_TASK | room=%s — "
                                "pokój wraca do oczekujących", item["room"])
                self._notify()
                self._user_notify(
                    f"Po restarcie Home Assistant robot nie ma już zadania dla "
                    f"„{item['room']}” — nie wiem, czy pokój został skończony. "
                    "Kolejka czeka: Kontynuuj sprzątnie go od nowa, albo usuń "
                    "go z kolejki.")
                return
            if item.get("seen_running"):
                self._finish_item(item, "DONE_WATCHDOG", st.state)
            elif item.get("redispatched"):
                self._record_run(item, "error")
                item["status"] = STATUS_ERROR
                self.running = False
                self.paused_reason = "robot dwukrotnie nie podjął strefy"
                self._notify()
                self._user_notify(
                    f"Pokój „{item['room']}”: robot dwukrotnie nie podjął "
                    "strefy — kolejka wstrzymana."
                )
            else:
                # komenda przepadla zanim robot ruszyl — jedna ponowka
                _LOGGER.info("DZQ_DECISION | REDISPATCH (watchdog) | "
                                "room=%s — robot never started", item["room"])
                item["status"] = STATUS_PENDING
                item["redispatched"] = True
                await self._dispatch_next()

    # ------------------------------------------------------------------
    # dreame event & task-sensor hooks
    # ------------------------------------------------------------------
    @callback
    def _on_task_sensor(self, event: Event) -> None:
        if self.feedback:
            o, n = event.data.get("old_state"), event.data.get("new_state")
            self._fb("TASK_SENSOR | %s→%s" % (
                o.state if o else None, n.state if n else None))
        if self.running or self._active() or self._wait_wash:
            self.hass.async_create_task(self._async_reconcile())

    @callback
    def _on_task_event(self, event: Event) -> None:
        """dreame_vacuum_task_status: job.completed=False == user cancel."""
        data = event.data or {}
        ent = data.get("entity_id")
        if ent and ent != self.vacuum_entity:
            return
        job = data.get("job") if isinstance(data.get("job"), dict) else data
        completed = job.get("completed")
        _LOGGER.info("DZQ_EVENT | task_status | completed=%s", completed)
        if completed is not False:
            return
        now = time.monotonic()
        if now < self._expect_stop_until:
            return  # stop, ktory sami zlecilismy (skip/stop/clear/remove)
        if now - self._dispatched_at < self.grace_s:
            return  # spurious completed at task start (dreame #419)
        item = self._active()
        if item is not None:
            self._cancel_active(item, "zatrzymano na robocie")
            return
        # pokoj przed chwila oznaczony done, a to byl cancel -> cofnij
        last_id, last_ts = self._last_done
        if last_id is not None and now - last_ts < CANCEL_REVERT_WINDOW_S:
            it = next((i for i in self.queue
                       if i["id"] == last_id and i["status"] == STATUS_DONE),
                      None)
            if it is not None:
                self._cancel_active(it, "zatrzymano na robocie")

    @callback
    def _on_vacuum_state(self, event: Event) -> None:
        old = event.data.get("old_state")
        new = event.data.get("new_state")
        if old is None or new is None:
            return

        # ── diagnostic dump — fires on EVERY state change ────────────
        # zwykly log: debug (bez spamu); tryb feedback: pelny zrzut atrybutow
        na = new.attributes
        self._note_pad_state(na)  # mycie/suszenie w stacji = mop mokry
        if self._wash_pending is not None:
            self.hass.async_create_task(self._drive_wash_pending())
        item = self._active()
        diag = (
            "DZQ_DIAG | room=%s | %s→%s | vacuum_state=%s task_status=%s | "
            "zone_cleaning=%s started=%s running=%s paused=%s "
            "returning=%s returning_paused=%s charging=%s "
            "washing=%s washing_paused=%s drying=%s "
            "resume_cleaning=%s located=%s has_error=%s | "
            "queue_running=%s interrupted=%s wait_wash=%s active_item=%s"
        ) % (
            item.get("room") if item else "—",
            old.state, new.state,
            na.get("vacuum_state"), self._task_status_value(),
            na.get("zone_cleaning"), na.get("started"),
            na.get("running"), na.get("paused"),
            na.get("returning"), na.get("returning_paused"),
            na.get("charging"),
            na.get("washing"), na.get("washing_paused"),
            na.get("drying"),
            na.get("resume_cleaning"), na.get("located"), na.get("has_error"),
            self.running,
            item.get("interrupted") if item else "—",
            self._wait_wash is not None,
            item.get("room") if item else None,
        )
        _LOGGER.debug("%s", diag)
        if self.feedback:
            self._fb(f"{diag} | {self._attrs_delta(dict(na))}")
        # ── /diagnostic dump ─────────────────────────────────────────
        if item is not None:
            self._track_battery(item, old.attributes, na)

        # UWAGA: przetwarzamy takze przy spauzowanej kolejce (running=False)
        # — pokoj konczony "w tle" musi zostac zapisany jako done, inaczej
        # wznowienie nie ma od czego ruszyc. Dispatch jest odpalany tylko
        # gdy self.running (guard w _finish_item / _advance_wash_wait).
        if item is None:
            self._advance_wash_wait(na)
            return
        if time.monotonic() - self._dispatched_at < self.grace_s:
            return

        self._maybe_reclaim(item, na)

        if self._task_running(new):
            item["seen_running"] = True

        # Robot w bledzie (utkniecie, szczotka, kosz...) -> czekamy na
        # ratunek, pokazujemy powod, nie ruszamy kolejki.
        if new.state == "error" or self._to_bool(na.get("has_error")):
            if not item.get("interrupted"):
                self._mark_interrupted(item, self._interrupt_reason(na),
                                       notify_user=True)
            return

        # Przyczyna przerwania mogla sie zmienic (powrot -> ladowanie).
        if item.get("interrupted") and self._task_interrupted(new):
            self._refresh_interrupt_reason(item, na)

        # Robot znow sprzata po serwisowej przerwie -> zdejmij flage.
        if item.get("interrupted") and self._task_running(new):
            item["interrupted"] = False
            for key in ("reason", "interrupted_since", "stall_warned", "long_warned"):
                item.pop(key, None)
            self._close_event(item)
            _LOGGER.info("DZQ_DECISION | RESUMED | room=%s — robot resumed cleaning, clearing interrupted", item["room"])
            self._notify()
            return

        # Robot zakonczyl serwis (mycie/ladowanie) i jest idle/docked
        # BEZ powrotu do cleaning — pokoj byl skonczony przed przerwa.
        # Bez tego pokoje z self_clean=true tkwia w interrupted na zawsze,
        # bo robot ZAWSZE jedzie myc mopa po kazdym pokoju.
        if item.get("interrupted") and not self._task_interrupted(new) and not self._task_running(new):
            if new.state in ("docked", "idle", "charging"):
                if self._abandoned(item):
                    self._cancel_active(
                        item, "robot porzucił wstrzymane zadanie")
                    return
                self._finish_item(item, "DONE_AFTER_SERVICE", new.state)
                return

        # Przejscie z aktywnego sprzatania w stan "przy bazie" LUB "paused".
        # Normalnie robot przechodzi cleaning → returning (w finished_states),
        # ale HA moze przeskoczyc event i dac cleaning → paused bezposrednio.
        was_cleaning = old.state == "cleaning" or self._to_bool(
            old.attributes.get("running")
        )
        entered_service = new.state in self.finished_states or new.state == "paused"
        if was_cleaning and entered_service:
            if self._direct_next_ok(item, new):
                self._finish_item(item, "DONE_DIRECT", new.state, direct=True)
                return
            if self._task_interrupted(new):
                if not item.get("interrupted"):
                    self._mark_interrupted(item, self._interrupt_reason(na))
                return
            if not self._to_bool(na.get("located", True)):
                # relokacja nieudana — task porzucony przez firmware
                self._cancel_active(item, "robot zgubił pozycję")
                return
            self._finish_item(item, "DONE", new.state)

    # ------------------------------------------------------------------
    # state exposed to the sensor / card
    # ------------------------------------------------------------------
    def _eta_seconds(self) -> int | None:
        avgs = [s["avg_s"] for s in self.stats.values() if s.get("avg_s")]
        global_avg = sum(avgs) / len(avgs) if avgs else None
        total = 0.0
        for item in self.queue:
            avg = self.stats.get(item["room"], {}).get("avg_s") or global_avg
            if avg is None:
                return None
            if item["status"] == STATUS_PENDING:
                total += avg * item.get("repeats", 1)
            elif item["status"] == STATUS_ACTIVE:
                elapsed = time.time() - (item.get("started_at") or time.time())
                total += max(avg * item.get("repeats", 1) - elapsed, 0)
        return int(total) if total > 0 else None

    @property
    def snapshot(self) -> dict[str, Any]:
        finished = sum(1 for i in self.queue
                       if i["status"] in ("done", "skipped"))
        has_pending = any(i["status"] == STATUS_PENDING for i in self.queue)
        started = any(i["status"] in (STATUS_ACTIVE, STATUS_DONE, STATUS_SKIPPED,
                                      STATUS_ERROR) for i in self.queue)
        if self.running:
            state = "running"
        elif self._active() is not None or (has_pending and started):
            state = "paused"
        else:
            state = "idle"
        avgs = [s["avg_s"] for s in self.stats.values() if s.get("avg_s")]
        global_avg = sum(avgs) / len(avgs) if avgs else None

        def _est(i: dict) -> int | None:
            avg = self.stats.get(i["room"], {}).get("avg_s") or global_avg
            if avg is None:
                return None
            planned = avg * i.get("repeats", 1)
            if i["status"] == STATUS_PENDING:
                return int(planned)
            if i["status"] == STATUS_ACTIVE:
                elapsed = time.time() - (i.get("started_at") or time.time())
                return int(max(planned - elapsed, 0))
            return None

        return {
            "state": state,
            "revision": self._revision,
            "progress": {"done": finished, "total": len(self.queue)},
            "eta_s": self._eta_seconds(),
            "presets": sorted(self.presets.keys()),
            "preset_icons": {n: self.preset_icons.get(n, DEFAULT_PRESET_ICON)
                             for n in self.presets},
            "preset_items": {n: [dict(i) for i in items]
                             for n, items in self.presets.items()},
            "items": [{**i, "zone": list(i["zone"]), "est_s": _est(i)}
                      for i in self.queue],
            "rooms": sorted(self.rooms.keys()),
            "room_icons": {n: r.get("icon", "") for n, r in self.rooms.items()},
            # strefy pokojow — kalibracja mapy w oknie "Wlasna strefa"
            "room_zones": {n: list(r["zone"]) for n, r in self.rooms.items()
                           if r.get("zone")},
            "map_calib": self.map_calib,
            "count_pending": sum(1 for i in self.queue if i["status"] == STATUS_PENDING),
            "vacuum_entity": self.vacuum_entity,
            "feedback": self.feedback,
            "paused_reason": self.paused_reason if state == "paused" else None,
            "resume_battery_pct": RESUME_BATTERY_PCT,
        }
