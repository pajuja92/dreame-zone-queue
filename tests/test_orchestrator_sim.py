# Standalone orchestration simulation for QueueManager (no Home Assistant
# needed): stubs homeassistant.* modules, feeds fake vacuum states/events and
# asserts the interrupted / done / cancel / watchdog decisions.
#
# Run:  python3 tests/test_orchestrator_sim.py
import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace

CC = Path(__file__).resolve().parent.parent / "custom_components" / "dreame_zone_queue"

# ---------------------------------------------------------------- HA stubs
NOTIFICATIONS: list[str] = []


class FakeEvent:
    def __init__(self, data):
        self.data = data


def _stub_module(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    sys.modules[name] = m
    return m


def _async_call_later(hass, delay, action):
    entry = [delay, action]
    hass.timers.append(entry)
    return lambda: entry in hass.timers and hass.timers.remove(entry)


class FakeStore:
    last = None  # wspoldzielone "na dysku" — resetowane w mk()

    def __init__(self, *a, **k):
        pass

    async def async_load(self):
        import copy
        return copy.deepcopy(FakeStore.last) if FakeStore.last else {}

    async def async_save(self, data):
        import copy
        FakeStore.last = copy.deepcopy(data)

    def async_delay_save(self, data_func, delay=0):
        import copy
        FakeStore.last = copy.deepcopy(data_func())


_stub_module("homeassistant")
_stub_module("homeassistant.core", Event=FakeEvent, HomeAssistant=object,
             callback=lambda f: f)
_stub_module("homeassistant.helpers")
_stub_module("homeassistant.helpers.dispatcher",
             async_dispatcher_send=lambda *a, **k: None)
_stub_module("homeassistant.helpers.event",
             async_call_later=_async_call_later,
             async_track_state_change_event=lambda hass, ents, cb: (lambda: None))
_stub_module("homeassistant.helpers.storage", Store=FakeStore)
ISSUES: dict[str, dict] = {}
_stub_module(
    "homeassistant.helpers.issue_registry",
    IssueSeverity=SimpleNamespace(WARNING="warning", ERROR="error"),
    async_create_issue=lambda hass, domain, issue_id, **kw: ISSUES.__setitem__(issue_id, kw),
    async_delete_issue=lambda hass, domain, issue_id: ISSUES.pop(issue_id, None),
)


class ServiceValidationError(Exception):
    def __init__(self, *args, translation_domain=None, translation_key=None,
                 translation_placeholders=None):
        super().__init__(*args)
        self.translation_key = translation_key


_stub_module("homeassistant.exceptions", ServiceValidationError=ServiceValidationError)
_stub_module("homeassistant.components")
_stub_module(
    "homeassistant.components.persistent_notification",
    async_create=lambda hass, msg, title=None, notification_id=None:
        NOTIFICATIONS.append(msg),
)

# import the integration as a lightweight package so relative imports work
pkg = types.ModuleType("dzq")
pkg.__path__ = [str(CC)]
sys.modules["dzq"] = pkg
for mod in ("const", "insights", "manager"):
    spec = importlib.util.spec_from_file_location(f"dzq.{mod}", CC / f"{mod}.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules[f"dzq.{mod}"] = m
    spec.loader.exec_module(m)

const = sys.modules["dzq.const"]
QueueManager = sys.modules["dzq.manager"].QueueManager

# ---------------------------------------------------------------- fake hass


class FakeBus:
    def __init__(self):
        self.listeners = {}

    def async_listen(self, event_type, cb):
        self.listeners[event_type] = cb
        return lambda: None


class FakeServices:
    def __init__(self):
        self.calls = []
        self.available = True  # dreame_vacuum service present?

    def has_service(self, domain, service):
        return self.available

    async def async_call(self, domain, service, data, blocking=False):
        self.calls.append((domain, service, data))


class FakeStates(dict):
    def get(self, k):  # noqa: A003
        return dict.get(self, k)


class FakeHass:
    def __init__(self):
        self.states = FakeStates()
        self.services = FakeServices()
        self.bus = FakeBus()
        self.timers = []

    def async_create_task(self, coro):
        return asyncio.get_event_loop().create_task(coro)


VAC = "vacuum.l10"
ROOMS = {
    "Salon": {"icon": "", "zone": [0, 0, 2000, 2000],
              "suction": "standard", "water": "moist", "repeats": 1},
    "Kuchnia": {"icon": "", "zone": [3000, 0, 5000, 2000],
                "suction": "turbo", "water": "wet", "repeats": 1},
}


def st(state, **attrs):
    attrs.setdefault("located", True)
    return SimpleNamespace(state=state, attributes=attrs)


CLEANING = dict(running=True, zone_cleaning=True, started=True)
TASK_DONE = dict(running=False, zone_cleaning=False, started=False)
WASH_MID = dict(running=True, zone_cleaning=True, started=True,
                returning=True, resume_cleaning=True,
                vacuum_state="returning_to_wash")


def mk(extra_opts=None):
    FakeStore.last = None
    hass = FakeHass()
    entry = SimpleNamespace(
        data={const.CONF_VACUUM_ENTITY: VAC},
        options={const.CONF_ROOMS: ROOMS, const.CONF_GRACE_S: 0,
                 const.CONF_DELAY_BETWEEN_S: 0, **(extra_opts or {})},
    )
    return hass, QueueManager(hass, entry)


def send(m, old, new):
    m.hass.states[VAC] = new
    m._on_vacuum_state(FakeEvent({"old_state": old, "new_state": new}))


async def drain(n=4):
    for _ in range(n):
        await asyncio.sleep(0)


async def fire_timers(hass):
    """Fire the callbacks scheduled so far (watchdog reschedules itself, so
    snapshot-and-clear instead of looping until empty)."""
    pending = list(hass.timers)
    hass.timers.clear()
    for _, action in pending:
        await action(None)
        await drain()


def zone_calls(hass):
    return [c for c in hass.services.calls if c[1] == "vacuum_clean_zone"]


# ---------------------------------------------------------------- scenarios


async def test_happy_path_and_int_params():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    calls = zone_calls(hass)
    assert len(calls) == 1 and calls[0][2]["zone"] == [[0, 0, 2000, 2000]]
    assert calls[0][2]["suction_level"] == 1 and calls[0][2]["water_volume"] == 2
    send(m, st("cleaning", **CLEANING), st("returning", **TASK_DONE))
    await drain()
    assert m.queue[0]["status"] == "done"
    await fire_timers(hass)  # delay-between-zones -> dispatch Kuchnia
    calls = zone_calls(hass)
    assert len(calls) == 2 and calls[1][2]["suction_level"] == 3
    assert calls[1][2]["water_volume"] == 3


async def test_wash_interrupt_resume_and_stats_excluded():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    item = m.queue[0]
    item["started_at"] -= 100  # pretend it ran 100 s
    send(m, st("cleaning", **CLEANING), st("returning", **WASH_MID))
    assert item["interrupted"] and item["reason"] == "jedzie myć mopa"
    send(m, st("returning", **WASH_MID), st("cleaning", **CLEANING))
    assert not item["interrupted"] and item["was_interrupted"]
    send(m, st("cleaning", **CLEANING), st("returning", **TASK_DONE))
    assert item["status"] == "done"
    assert "Salon" not in m.stats  # interrupted run excluded from ETA stats


async def test_pause_then_finish_then_resume():  # B1 case A
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    await m.async_pause()
    # robot finishes the room WHILE the queue is paused
    send(m, st("cleaning", **CLEANING), st("docked", **TASK_DONE))
    await drain()
    assert m.queue[0]["status"] == "done" and not m.running
    assert not zone_calls(hass)[1:]  # paused -> no dispatch
    await m.async_start()
    assert len(zone_calls(hass)) == 2  # Kuchnia dispatched on resume


async def test_resume_with_no_task_redispatches():  # B1 case B
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    await m.async_pause()
    hass.states[VAC] = st("docked", **TASK_DONE)  # robot has no task at all
    await m.async_start()
    assert len(zone_calls(hass)) == 2  # Salon re-dispatched
    assert m.queue[0]["status"] == "active"


async def test_cancel_event_pauses_queue():  # B2
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    handler = hass.bus.listeners["dreame_vacuum_task_status"]
    handler(FakeEvent({"entity_id": VAC, "job": {"completed": False}}))
    await drain()
    assert not m.running and m.queue[0]["status"] == "pending"
    assert any("anulowane" in n for n in NOTIFICATIONS)


async def test_own_skip_does_not_trigger_cancel():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    await m.async_skip()  # our own vacuum.stop fires completed=False too
    handler = hass.bus.listeners["dreame_vacuum_task_status"]
    handler(FakeEvent({"entity_id": VAC, "job": {"completed": False}}))
    await drain()
    assert m.running  # NOT treated as user cancel
    assert m.queue[0]["status"] == "skipped"


async def test_cancel_reverts_fresh_done():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    send(m, st("cleaning", **CLEANING), st("docked", **TASK_DONE))
    assert m.queue[0]["status"] == "done"
    handler = hass.bus.listeners["dreame_vacuum_task_status"]
    handler(FakeEvent({"entity_id": VAC, "job": {"completed": False}}))
    await drain()
    assert m.queue[0]["status"] == "pending" and not m.running


async def test_error_state_marks_interrupted():  # B3
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    send(m, st("cleaning", **CLEANING),
         st("error", has_error=True, error="Robot stuck",
            zone_cleaning=True, started=True, running=False))
    item = m.queue[0]
    assert item["interrupted"] and "Robot stuck" in item["reason"]
    assert any("Robot stuck" in n for n in NOTIFICATIONS)
    # rescue: robot cleans again, then finishes
    send(m, st("error", **CLEANING), st("cleaning", **CLEANING))
    assert not item["interrupted"]
    send(m, st("cleaning", **CLEANING), st("docked", **TASK_DONE))
    assert item["status"] == "done"


async def test_watchdog_recovers_missed_done():  # P1
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    m.queue[0]["seen_running"] = True  # robot was seen cleaning
    hass.states[VAC] = st("docked", **TASK_DONE)  # ...but HA lost the event
    await m._async_reconcile()
    await drain()
    assert m.queue[0]["status"] == "done"
    await fire_timers(hass)
    assert len(zone_calls(hass)) == 2  # Kuchnia dispatched


async def test_watchdog_redispatches_lost_command():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    # robot never started (no seen_running), task gone -> one retry
    hass.timers.clear()
    await m._async_reconcile()
    assert len(zone_calls(hass)) == 2 and m.queue[0].get("redispatched")


async def test_wait_wash_between_rooms():  # P4
    hass, m = mk({const.CONF_WAIT_WASH: True})
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    send(m, st("cleaning", **CLEANING), st("returning", **TASK_DONE))
    assert m.queue[0]["status"] == "done"
    assert len(zone_calls(hass)) == 1  # waiting for the wash, not dispatching
    send(m, st("returning", **TASK_DONE), st("docked", washing=True, **TASK_DONE))
    assert len(zone_calls(hass)) == 1
    send(m, st("docked", washing=True, **TASK_DONE),
         st("docked", washing=False, drying=True, **TASK_DONE))
    await fire_timers(hass)
    assert len(zone_calls(hass)) == 2  # wash finished -> Kuchnia goes out


async def test_task_sensor_paused_wins():  # P2
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    hass.states["sensor.l10_task_status"] = st("zone_cleaning_paused")
    send(m, st("cleaning", **CLEANING),
         st("docked", zone_cleaning=True, started=True, running=False))
    assert m.queue[0]["interrupted"]


async def test_abandoned_pause_reverts_to_pending():
    # >28 min recznej pauzy, potem firmware porzuca task ("completed")
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    item = m.queue[0]
    send(m, st("cleaning", **CLEANING),
         st("paused", zone_cleaning=True, started=True, running=False,
            paused=True))
    assert item["interrupted"]
    item["interrupted_since"] = __import__("time").time() - 29 * 60
    send(m, st("paused", zone_cleaning=True, started=True, paused=True),
         st("docked", **TASK_DONE))  # firmware gave up -> looks "completed"
    await drain()
    assert item["status"] == "pending" and not m.running
    assert any("porzucił" in n for n in NOTIFICATIONS)


async def test_long_charging_no_false_alarm():
    # ladowanie z resume trwa 45 min — zadnego timeoutu ani ostrzezenia
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    item = m.queue[0]
    charging = st("docked", zone_cleaning=True, started=True, running=False,
                  charging=True, resume_cleaning=True)
    send(m, st("cleaning", **CLEANING), charging)
    assert item["interrupted"]
    item["interrupted_since"] = __import__("time").time() - 45 * 60
    hass.states[VAC] = charging
    await m._async_reconcile()
    assert m.running and not NOTIFICATIONS  # queue keeps waiting quietly
    # robot resumes and finishes normally
    send(m, charging, st("cleaning", **CLEANING))
    assert not item["interrupted"]
    send(m, st("cleaning", **CLEANING), st("docked", **TASK_DONE))
    assert item["status"] == "done"


async def test_stall_warning_on_manual_pause():
    # 26 min recznej pauzy -> jednorazowe ostrzezenie, kolejka dalej czeka
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    item = m.queue[0]
    paused = st("paused", zone_cleaning=True, started=True, running=False,
                paused=True)
    send(m, st("cleaning", **CLEANING), paused)
    item["interrupted_since"] = __import__("time").time() - 26 * 60
    hass.states[VAC] = paused
    await m._async_reconcile()
    assert m.running and item["stall_warned"]
    assert any("Wznów" in n for n in NOTIFICATIONS)
    await m._async_reconcile()
    assert sum("Wznów" in n for n in NOTIFICATIONS) == 1  # warned once


async def test_dock_keeps_room_pending():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    await m.async_dock()
    assert not m.running and m.queue[0]["status"] == "pending"
    assert ("vacuum", "return_to_base") in [(c[0], c[1])
                                            for c in hass.services.calls]
    # completed=False po naszym docku NIE jest anulowaniem uzytkownika
    handler = hass.bus.listeners["dreame_vacuum_task_status"]
    handler(FakeEvent({"entity_id": VAC, "job": {"completed": False}}))
    await drain()
    assert not any("anulowane" in n for n in NOTIFICATIONS)


async def test_clear_with_active_while_paused_stops_robot():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    await m.async_pause()  # kolejka spauzowana, robot wciaz sprzata pokoj
    await m.async_clear()
    calls = [(c[0], c[1]) for c in hass.services.calls]
    assert ("vacuum", "stop") in calls and ("vacuum", "return_to_base") in calls
    assert not m.queue


async def test_pause_is_immediate():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    await m.async_pause()
    assert ("vacuum", "pause") in [(c[0], c[1]) for c in hass.services.calls]
    assert not m.running and "stoi w miejscu" in m.paused_reason


async def test_finish_room_defers_and_updates_reason():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    before = len(hass.services.calls)
    await m.async_finish_room()
    assert not any(c[1] == "pause" for c in hass.services.calls[before:])
    assert not m.running
    send(m, st("cleaning", **CLEANING), st("docked", **TASK_DONE))
    await drain()
    assert m.queue[0]["status"] == "done"
    assert m.paused_reason == "pokój dokończony — kolejka wstrzymana"


async def test_area_cancel_on_home_press():
    """Domek na robocie: task 'completed' przy ulamku strefy = anulowano."""
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")  # 4 m² bbox
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    send(m, st("cleaning", **CLEANING),
         st("returning", cleaned_area=1, **TASK_DONE))  # 25% strefy
    await drain()
    assert m.queue[0]["status"] == "pending" and not m.running
    assert "zatrzymano na robocie" in m.paused_reason
    assert len(zone_calls(hass)) == 1  # nie wysyla nastepnego


async def test_unreachable_room_skipped_queue_continues():
    """<5% strefy = zamkniete drzwi: pokoj pominiety, kolejka jedzie dalej."""
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    send(m, st("cleaning", **CLEANING),
         st("returning", cleaned_area=0, **TASK_DONE))
    await drain()
    assert m.queue[0]["status"] == "skipped" and m.running
    assert m.history["Salon"][-1]["outcome"] == "skipped"
    assert any("zamknięte drzwi" in n for n in NOTIFICATIONS)
    await fire_timers(hass)  # delay-between-zones
    assert len(zone_calls(hass)) == 2  # Kuchnia poszla


async def test_foreign_task_pauses_queue():
    """Power na robocie = pelne sprzatanie domu, nie nasza strefa."""
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    hass.states[VAC] = st("cleaning", running=True, started=True,
                          zone_cleaning=False)
    hass.states["sensor.l10_task_status"] = st("cleaning")
    await m._async_reconcile()
    await drain()
    assert not m.running and m.queue[0]["status"] == "pending"
    assert "inne zadanie" in m.paused_reason


async def test_stall_warning_paused_in_dock_while_charging():
    """Pauza w doku + ladowanie tez musi ostrzegac (zombie z logu 24.07)."""
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    item = m.queue[0]
    paused = st("paused", zone_cleaning=True, started=True, running=False,
                paused=True, charging=True)
    send(m, st("cleaning", **CLEANING), paused)
    item["interrupted_since"] = __import__("time").time() - 26 * 60
    hass.states[VAC] = paused
    await m._async_reconcile()
    assert item["stall_warned"]
    assert any("Wznów" in n for n in NOTIFICATIONS)


async def test_remove_active_while_robot_idle_pauses_queue():
    """Usuwanie pokoi przy stojacym robocie nie moze go budzic."""
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    item_id = m.queue[0]["id"]
    hass.states[VAC] = st("paused", zone_cleaning=True, started=True,
                          running=False, paused=True, charging=True)
    await m.async_remove(item_id=item_id)
    assert not m.running and "usunięty" in m.paused_reason
    await fire_timers(hass)
    assert len(zone_calls(hass)) == 1  # zaden nowy pokoj nie poszedl


async def test_remove_active_while_cleaning_moves_on():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    item_id = m.queue[0]["id"]
    hass.states[VAC] = st("cleaning", **CLEANING)
    await m.async_remove(item_id=item_id)
    assert m.running
    await fire_timers(hass)  # dispatch za 4 s
    assert len(zone_calls(hass)) == 2  # Kuchnia poszla


async def test_area_done_when_zone_mostly_cleaned():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    send(m, st("cleaning", **CLEANING),
         st("returning", cleaned_area=3, **TASK_DONE))  # 3 z 4 m²
    await drain()
    assert m.queue[0]["status"] == "done"


async def test_dispatch_blocked_while_room_active():
    """Wyscig skip/watchdog nie moze wyslac drugiego pokoju naraz."""
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    assert m.queue[0]["status"] == "active"
    await m._dispatch_next()  # zabladzony drugi dispatch (timer/watchdog)
    assert len(zone_calls(hass)) == 1
    assert m.queue[1]["status"] == "pending"


async def test_returning_does_not_clear_interrupted():
    """Powrot do bazy (running=True) nie jest 'wznowil sprzatanie'."""
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    item = m.queue[0]
    paused = dict(running=False, paused=True, zone_cleaning=True, started=True)
    send(m, st("cleaning", **CLEANING), st("paused", **paused))
    assert item["interrupted"]
    going_home = dict(running=True, returning=True, zone_cleaning=True,
                      started=True)
    send(m, st("paused", **paused), st("returning", **going_home))
    assert item["interrupted"]  # flaga zostaje az do rozstrzygniecia


async def test_pause_retry_when_command_lost():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("cleaning", **CLEANING)
    await m.async_start()
    await m.async_pause()
    # robot zignorowal pauze — wciaz sprzata przy weryfikacji po 10 s
    hass.states[VAC] = st("cleaning", **CLEANING)
    await fire_timers(hass)
    pauses = [c for c in hass.services.calls if c[1] == "pause"]
    assert len(pauses) == 2  # oryginal + ponowka


async def test_wash_wait_drying_dispatches_immediately():
    hass, m = mk({const.CONF_WAIT_WASH: True})
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    # pokoj z mopem konczy sie, gdy stacja juz suszy (mycie skonczone)
    send(m, st("cleaning", **CLEANING),
         st("docked", drying=True, **TASK_DONE))
    await drain()
    assert m.queue[0]["status"] == "done" and m._wait_wash is not None
    send(m, st("docked", drying=True, **TASK_DONE),
         st("docked", drying=True, charging=True, **TASK_DONE))
    await drain()
    await fire_timers(hass)  # delay-between-zones
    assert len(zone_calls(hass)) == 2  # Kuchnia bez 3-min timeoutu


async def test_history_records_done_run():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")  # zone 2000x2000 mm = 4 m²
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    m.queue[0]["started_at"] -= 300
    send(m, st("cleaning", **CLEANING),
         st("returning", cleaned_area=3, **TASK_DONE))
    await drain()
    runs = m.history["Salon"]
    assert len(runs) == 1
    r = runs[0]
    assert r["outcome"] == "done" and r["pct"] == 75
    assert 295 <= r["dur"] <= 310
    assert r["mode"] == "sweeping_and_mopping"  # standard + moist
    assert r["suction"] == "standard" and r["water"] == "moist"


async def test_history_records_cancel_skip_and_dock_returns():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    # przerwa serwisowa (mycie mopa) -> licznik powrotow do bazy
    send(m, st("cleaning", **CLEANING), st("returning", **WASH_MID))
    assert m.queue[0]["dock_returns"] == 1
    send(m, st("returning", **WASH_MID), st("cleaning", **CLEANING))
    # anulowanie na robocie (1 z 4 m² = 25%)
    send(m, st("cleaning", **CLEANING),
         st("returning", cleaned_area=1, **TASK_DONE))
    await drain()
    runs = m.history["Salon"]
    assert runs[-1]["outcome"] == "cancelled" and runs[-1]["returns"] == 1
    assert runs[-1]["pct"] == 25
    # skip aktywnego pokoju -> wpis "skipped"
    await m.async_start()
    await drain()
    active = m._active()
    assert active is not None
    await m.async_skip()
    room = active["room"]
    assert m.history[room][-1]["outcome"] == "skipped"


async def test_dispatch_service_missing_keeps_room_pending():
    """dreame_vacuum niezaladowane po restarcie: pauza, pokoj nietkniety."""
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    hass.services.available = False
    await m.async_start()
    assert m.running and not zone_calls(hass)  # ponowienie zaplanowane
    for _ in range(const.DISPATCH_RETRIES):
        await fire_timers(hass)
    assert not m.running
    assert "dreame_vacuum" in m.paused_reason
    assert "dreame_unavailable" in ISSUES
    assert [i["status"] for i in m.queue] == ["pending", "pending"]
    assert not zone_calls(hass)
    # integracja wrocila -> Kontynuuj rusza od TEGO SAMEGO pokoju
    hass.services.available = True
    await m.async_start()
    assert m.running and m.queue[0]["status"] == "active"
    assert len(zone_calls(hass)) == 1
    assert "dreame_unavailable" not in ISSUES  # naprawa znika po udanej wysylce


async def test_dispatch_failure_reverts_room_to_pending():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    orig = hass.services.async_call

    async def failing(domain, service, data, blocking=False):
        if service == "vacuum_clean_zone":
            raise RuntimeError("Action dreame_vacuum.vacuum_clean_zone not found")
        return await orig(domain, service, data, blocking)

    hass.services.async_call = failing
    await m.async_start()
    for _ in range(const.DISPATCH_RETRIES):
        await fire_timers(hass)
    assert not m.running and "błąd wysyłki" in m.paused_reason
    assert [i["status"] for i in m.queue] == ["pending", "pending"]
    assert "Salon" not in m.history  # nieudana wysylka nie zapisuje przebiegu
    # usluga wraca -> ponawiamy ten sam pokoj
    hass.services.async_call = orig
    await m.async_start()
    assert m.queue[0]["status"] == "active" and m.queue[0]["room"] == "Salon"


async def test_history_records_side_events_with_duration():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    item = m.queue[0]
    # misja poboczna: wyjazd do mycia mopa trwajacy ~2 min
    send(m, st("cleaning", **CLEANING), st("returning", **WASH_MID))
    assert item["events"][-1]["reason"] == "jedzie myć mopa"
    item["events"][-1]["since"] -= 120
    send(m, st("returning", **WASH_MID), st("cleaning", **CLEANING))
    assert item["events"][-1]["end"] is not None  # RESUMED zamyka epizod
    send(m, st("cleaning", **CLEANING),
         st("returning", cleaned_area=3, **TASK_DONE))
    await drain()
    ev = m.history["Salon"][-1]["events"]
    assert len(ev) == 1 and ev[0]["reason"] == "jedzie myć mopa"
    assert 115 <= ev[0]["dur"] <= 125


async def test_reason_updates_when_return_becomes_charging():
    """Log 11.08: powrot do bazy przeszedl w ladowanie — powod, licznik
    powrotow, Uwagi i wykluczenie ze statystyk musza to odnotowac."""
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    item = m.queue[0]
    # robot przerywa pokoj i jedzie do bazy (ladowanie w polowie zadania)
    going = dict(running=True, returning=True, zone_cleaning=True,
                 started=True, resume_cleaning=True)
    send(m, st("cleaning", **CLEANING), st("returning", **going))
    assert item["reason"] == "wraca do bazy"
    assert item.get("dock_returns", 0) == 0
    # dokowanie + ladowanie -> powod MUSI sie zaktualizowac
    charging = dict(running=False, paused=True, charging=True,
                    zone_cleaning=True, started=True, resume_cleaning=True)
    send(m, st("returning", **going), st("paused", **charging))
    assert item["reason"] == "ładowanie"
    assert item["dock_returns"] == 1 and item["was_interrupted"]
    item["events"][-1]["since"] -= 19 * 60  # ladowal sie ~19 min
    # wznowienie i normalne zakonczenie
    send(m, st("paused", **charging), st("cleaning", **CLEANING))
    assert not item["interrupted"]
    send(m, st("cleaning", **CLEANING),
         st("returning", cleaned_area=3, **TASK_DONE))
    await drain()
    run = m.history["Salon"][-1]
    assert run["outcome"] == "done" and run["returns"] == 1
    assert any(e["reason"] == "ładowanie" and e["dur"] >= 18 * 60
               for e in run["events"])
    assert "Salon" not in m.stats  # czas z ladowaniem nie zatruwa ETA


async def test_session_report_lifecycle():
    """Kolejka start->koniec = jedna sesja z przebiegami i strefami."""
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    assert len(m.sessions) == 1 and m.sessions[0]["ended"] is None
    send(m, st("cleaning", **CLEANING),
         st("returning", cleaned_area=3, **TASK_DONE))
    await drain()
    await fire_timers(hass)  # dispatch Kuchnia
    send(m, st("cleaning", **CLEANING),
         st("returning", cleaned_area=3, **TASK_DONE))
    await drain()
    await fire_timers(hass)  # brak pending -> koniec kolejki
    s = m.sessions[0]
    assert s["ended"] is not None
    assert [r["room"] for r in s["runs"]] == ["Salon", "Kuchnia"]
    assert all(r["outcome"] == "done" and r["zone"] for r in s["runs"])
    # nowy start = NOWA sesja
    await m.async_add("Salon")
    await m.async_start()
    assert len(m.sessions) == 2 and m.sessions[1]["ended"] is None


async def test_session_closed_on_stop_includes_skipped():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    await m.async_stop()
    s = m.sessions[0]
    assert s["ended"] is not None
    assert s["runs"][-1]["outcome"] == "skipped"  # przerwany pokoj w raporcie


async def test_map_calib_persisted():
    hass, m = mk()
    await m.async_setup()
    calib = {"ax": 12.5, "bx": -6000, "ay": -12.5, "by": 5000,
             "iw": 800, "ih": 600}
    await m.async_set_map_calib(calib)
    assert m.snapshot["map_calib"]["ax"] == 12.5
    hass2, m2 = await _restart(m)
    await m2.async_setup()
    assert m2.map_calib == calib  # przezywa restart (Store)
    await m2.async_set_map_calib(None)
    assert m2.map_calib is None
    try:
        await m2.async_set_map_calib({"ax": 1})  # brak kluczy
        raise AssertionError("should have raised")
    except ValueError:
        pass


async def test_add_custom_zone():
    hass, m = mk()
    await m.async_setup()
    # wspolrzedne w dowolnej kolejnosci -> normalizacja do min/max
    await m.async_add("Pod stołem", zone=[2300, -600, -400, -3500],
                      water="wet", repeats=2)
    item = m.queue[0]
    assert item["custom"] and item["zone"] == [-400, -3500, 2300, -600]
    assert item["room"] == "Pod stołem" and item["water"] == "wet"
    assert item["repeats"] == 2 and item["suction"] == "standard"
    # za mala strefa -> blad walidacji (karta/automatyzacja go widzi)
    try:
        await m.async_add("Mini", zone=[0, 0, 100, 100])
        raise AssertionError("expected ServiceValidationError")
    except ServiceValidationError as err:
        assert err.translation_key == "zone_too_small"
    assert len(m.queue) == 1
    # dispatch uzywa strefy z itemu
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    assert zone_calls(hass)[0][2]["zone"] == [[-400, -3500, 2300, -600]]


async def test_current_run_reflects_active_room():
    hass, m = mk()
    await m.async_setup()
    assert m.current_run() is None
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    hass.states[VAC] = st("cleaning", cleaned_area=1, **CLEANING)
    cur = m.current_run()
    assert cur["room"] == "Salon" and cur["outcome"] == "active"
    assert cur["pct"] == 25 and cur["mode"] == "sweeping_and_mopping"


async def _restart(m):
    """Symulacja restartu HA: zapis Store -> nowy manager na nowym hass."""
    await m._save()
    hass2 = FakeHass()
    m2 = QueueManager(m.hass, m.entry).__class__(hass2, m.entry)
    return hass2, m2


async def test_restart_reclaims_running_room():
    """Restart HA w trakcie: robot dalej mopuje -> kolejka przejmuje zadanie."""
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    hass2, m2 = await _restart(m)
    hass2.states[VAC] = st("cleaning", **CLEANING)
    await m2.async_setup()
    # aktywny pokoj ZOSTAJE aktywny, kolejka wstrzymana do potwierdzenia
    assert m2.queue[0]["status"] == "active" and not m2.running
    # robot raportuje trwajace zadanie strefowe -> RECLAIM
    send(m2, st("cleaning", **CLEANING), st("cleaning", **CLEANING))
    assert m2.running and m2.paused_reason is None
    # pokoj konczy sie normalnie -> done + nastepny z kolejki
    send(m2, st("cleaning", **CLEANING),
         st("returning", cleaned_area=3, **TASK_DONE))
    await drain()
    assert m2.queue[0]["status"] == "done"
    await fire_timers(hass2)
    assert len(zone_calls(hass2)) == 1  # Kuchnia wyslana po przejeciu


async def test_restart_with_no_robot_task_reverts_to_pending():
    """Restart HA, robot bez zadania -> pokoj do oczekujacych, bez redispatchu."""
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    hass2, m2 = await _restart(m)
    hass2.states[VAC] = st("docked", **TASK_DONE)
    await m2.async_setup()
    assert m2.queue[0]["status"] == "active"  # do rozstrzygniecia
    await m2._async_reconcile()
    assert m2.queue[0]["status"] == "pending" and not m2.running
    assert not zone_calls(hass2)  # zero sprzatania w ciemno


async def test_battery_used_recorded_without_charging():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", battery=80, **TASK_DONE)
    await m.async_start()
    send(m, st("cleaning", battery=80, **CLEANING), st("cleaning", battery=70, **CLEANING))
    # ladowanie w srodku pokoju nie liczy sie jako zuzycie (wzrost)
    send(m, st("cleaning", battery=70, **CLEANING),
         st("returning", battery=90, charging=True, resume_cleaning=True, **CLEANING))
    send(m, st("cleaning", battery=90, **CLEANING), st("cleaning", battery=85, **CLEANING))
    send(m, st("cleaning", battery=85, **CLEANING),
         st("returning", battery=85, cleaned_area=3, **TASK_DONE))
    run = m.history["Salon"][-1]
    assert run["bat_start"] == 80 and run["bat_used"] == 15, run
    assert run["area"] == 3.0


def point(x, y):
    """vacuum_position z dreame to obiekt Point (x, y, a), NIE dict — REST API
    pokazuje go jako dict tylko dzieki as_dict() (bug beta.23-25: pos zawsze None)."""
    return SimpleNamespace(x=x, y=y, a=90, as_dict=lambda: {"x": x, "y": y, "a": 90})


async def test_path_detours_recorded_with_run():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    hass.states[VAC] = st("cleaning", **CLEANING)
    cam = "camera.l10_map"
    path = []
    for k in range(6):  # zygzak po strefie Salonu, objazd na 3. pasie
        y = 100 + 300 * k
        xs = [0, 500, 1000, 1500, 2000][:: 1 if k % 2 == 0 else -1]
        for x in xs:
            path += [[800, y + 250], [1200, y + 250]] if (k, x) == (2, 1000) else [[x, y]]
        path.append([xs[-1], y + 150])
    for x, y in path:
        hass.states[cam] = st("idle", vacuum_position=point(x, y))
        m._on_map_update(None)
    # powrot do doku nie jest torem pokoju
    hass.states[VAC] = st("returning", **TASK_DONE)
    hass.states[cam] = st("idle", vacuum_position={"x": -3000, "y": 900})
    m._on_map_update(None)
    send(m, st("cleaning", **CLEANING), st("returning", **TASK_DONE))
    d = m.history["Salon"][-1]["detours"]
    assert len(d) == 1 and abs(d[0][0] - 1000) < 300, d
    assert m._path == []


async def test_error_incident_with_position_and_push():
    hass, m = mk({const.CONF_NOTIFY_SERVICE: "notify.mobile_app_tel"})
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    hass.states["camera.l10_map"] = st("idle", vacuum_position=point(1200, -340))
    await m.async_start()
    send(m, st("cleaning", **CLEANING),
         st("error", has_error=True, error="Brush", zone_cleaning=True,
            started=True, running=False))
    await drain()
    inc = m.incidents[-1]
    assert inc["kind"] == "error" and inc["pos"] == [1200, -340]
    assert inc["room"] == "Salon" and "Brush" in inc["reason"]
    pushes = [c for c in hass.services.calls if c[0] == "notify"]
    assert pushes and pushes[0][1] == "mobile_app_tel"


async def test_error_position_backfilled_while_robot_stands():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    send(m, st("cleaning", **CLEANING),
         st("error", has_error=True, error="Brush", zone_cleaning=True,
            started=True, running=False))
    assert m.incidents[-1]["pos"] is None  # kamera mapy jeszcze bez pozycji
    hass.states["camera.l10_map"] = st("idle", vacuum_position=point(700, 300))
    await m._async_reconcile()
    assert m.incidents[-1]["pos"] == [700, 300]


async def test_long_error_escalates_once():
    hass, m = mk({const.CONF_NOTIFY_SERVICE: "mobile_app_tel"})
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    err = st("error", has_error=True, error="Restricted", zone_cleaning=True,
             started=True, running=False)
    send(m, st("cleaning", **CLEANING), err)
    m.queue[0]["interrupted_since"] -= const.ERROR_ESCALATE_S + 5
    await m._async_reconcile()
    await m._async_reconcile()
    await drain()
    pushes = [c for c in hass.services.calls if c[0] == "notify"]
    assert len(pushes) == 2 and "nadal stoi" in pushes[1][2]["message"]


async def test_stuck_detected_from_position_track():
    mgr_mod = sys.modules["dzq.manager"]
    real = mgr_mod.time
    now = [1_000_000.0]
    mgr_mod.time = SimpleNamespace(time=lambda: now[0], monotonic=real.monotonic,
                                   strftime=real.strftime)
    try:
        hass, m = mk({const.CONF_NOTIFY_SERVICE: "mobile_app_tel"})
        await m.async_setup()
        await m.async_add("Salon")
        hass.states[VAC] = st("docked", **TASK_DONE)
        await m.async_start()
        hass.states[VAC] = st("cleaning", **CLEANING)
        cam = "camera.l10_map"
        # jedzie: bez alarmu
        for x in (0, 800, 1600):
            hass.states[cam] = st("idle", vacuum_position={"x": x, "y": 0})
            await m._async_reconcile()
            now[0] += 60
        assert not any(i["kind"] == "stuck" for i in m.incidents)
        # stoi 4 probki (3 min) w promieniu 10 cm -> jeden alarm
        for dx in (0, 50, 20, 60, 30):
            hass.states[cam] = st("idle", vacuum_position={"x": 2000 + dx, "y": 0})
            await m._async_reconcile()
            now[0] += 60
        await drain()
        stuck = [i for i in m.incidents if i["kind"] == "stuck"]
        assert len(stuck) == 1 and stuck[0]["pos"][0] >= 2000, m.incidents
        assert any(c[0] == "notify" for c in hass.services.calls)
    finally:
        mgr_mod.time = real


async def test_feedback_diag_logs_only_changes():
    hass, m = mk()
    await m.async_setup()
    m.feedback = True
    lines = []
    m._fb = lines.append
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    send(m, st("docked", battery=50, **TASK_DONE), st("cleaning", battery=50, **CLEANING))
    send(m, st("cleaning", battery=50, **CLEANING), st("cleaning", battery=49, **CLEANING))
    diag = [ln for ln in lines if ln.startswith("DZQ_DIAG")]
    assert "| attrs={" in diag[0] and '"running": true' in diag[0]
    assert diag[1].endswith('attrs_diff={"battery": 49}'), diag[1]


async def test_stop_cancels_scheduled_dispatch():
    """Pomin -> Stop w ciagu 4 s: zaplanowana wysylka NIE moze ruszyc robota."""
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    await m.async_skip()  # wysylka Kuchni za 4 s
    await m.async_stop()
    await fire_timers(hass)
    assert len(zone_calls(hass)) == 1 and not m.running
    assert m.queue[1]["status"] == "pending"


async def test_clear_cancels_scheduled_dispatch():
    hass, m = mk({const.CONF_DELAY_BETWEEN_S: 30})
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    send(m, st("cleaning", **CLEANING), st("returning", **TASK_DONE))
    await drain()  # Salon done, Kuchnia za 30 s
    await m.async_clear()
    await m.async_add("Salon")  # nowa kolejka, jeszcze nie uruchomiona
    await fire_timers(hass)
    assert len(zone_calls(hass)) == 1 and not m.running


async def test_restart_between_rooms_resumes_queue():
    """Restart HA w przerwie miedzy pokojami: kolejka wraca sama."""
    hass, m = mk({const.CONF_DELAY_BETWEEN_S: 30})
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    send(m, st("cleaning", **CLEANING), st("returning", **TASK_DONE))
    await drain()
    hass2, m2 = await _restart(m)
    hass2.states[VAC] = st("docked", **TASK_DONE)
    await m2.async_setup()
    assert not m2.running  # nie w ciemno — najpierw sprawdzenie robota
    await fire_timers(hass2)
    assert m2.running and m2.queue[1]["status"] == "active"
    assert len(zone_calls(hass2)) == 1


async def test_restart_resume_waits_when_robot_busy():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    send(m, st("cleaning", **CLEANING), st("returning", **TASK_DONE))
    await drain()
    hass2, m2 = await _restart(m)
    # robot sprzata cos innego (przycisk / aplikacja)
    hass2.states[VAC] = st("cleaning", running=True, segment_cleaning=True)
    await m2.async_setup()
    await fire_timers(hass2)
    assert not m2.running and not zone_calls(hass2)
    assert any("zajęty" in n for n in NOTIFICATIONS)


async def test_restart_after_stop_stays_stopped():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    await m.async_add("Kuchnia")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    await m.async_stop()
    hass2, m2 = await _restart(m)
    hass2.states[VAC] = st("docked", **TASK_DONE)
    await m2.async_setup()
    await fire_timers(hass2)
    assert not m2.running and not zone_calls(hass2)


async def test_restored_no_task_tells_the_user():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    hass2, m2 = await _restart(m)
    hass2.states[VAC] = st("docked", **TASK_DONE)
    await m2.async_setup()
    await m2._async_reconcile()
    assert m2.queue[0]["status"] == "pending"
    assert any("Kontynuuj" in n for n in NOTIFICATIONS)


async def test_dispatch_retry_recovers_without_user():
    """dreame_vacuum laduje sie dluzej po restarcie — ponowienie wysyla sama."""
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    hass.services.available = False
    await m.async_start()
    await fire_timers(hass)
    hass.services.available = True
    await fire_timers(hass)
    assert m.running and m.queue[0]["status"] == "active"
    assert len(zone_calls(hass)) == 1


async def test_long_interruption_alert_once():
    """Przerwa (np. ladowanie z wznowieniem) dluzsza niz 2 h -> jeden push."""
    hass, m = mk({const.CONF_NOTIFY_SERVICE: "mobile_app_tel"})
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    charging = st("docked", zone_cleaning=True, started=True, running=False,
                  charging=True, resume_cleaning=True)
    send(m, st("cleaning", **CLEANING), charging)
    m.queue[0]["interrupted_since"] -= const.INTERRUPT_WARN_S + 5
    await m._async_reconcile()
    await m._async_reconcile()
    await drain()
    pushes = [c for c in hass.services.calls if c[0] == "notify"]
    assert len(pushes) == 1 and "przerwa" in pushes[0][2]["message"]


async def test_push_failure_is_caught_and_reported():
    hass, m = mk({const.CONF_NOTIFY_SERVICE: "notify.literowka"})
    await m.async_setup()
    orig = hass.services.async_call

    async def failing(domain, service, data, blocking=False):
        if domain == "notify":
            raise RuntimeError("Action notify.literowka not found")
        return await orig(domain, service, data, blocking)

    hass.services.async_call = failing
    m._user_notify("test", push=True)
    await drain()
    assert "notify_failed" in ISSUES


async def test_unknown_room_raises_validation_error():
    hass, m = mk()
    await m.async_setup()
    try:
        await m.async_add("Nieistniejacy")
    except ServiceValidationError as err:
        assert err.translation_key == "unknown_room"
    else:
        raise AssertionError("expected ServiceValidationError")


async def test_custom_zone_history_pruned_after_restart():
    hass, m = mk()
    await m.async_setup()
    old = __import__("time").time() - (const.CUSTOM_HISTORY_DAYS + 1) * 86400
    m.history["Salon · strefa"] = [{"ts": old, "outcome": "done"}]
    m.history["Salon"] = [{"ts": old, "outcome": "done"}]
    m.stats["Salon · strefa"] = {"avg_s": 60, "n": 1}
    hass2, m2 = await _restart(m)
    await m2.async_setup()
    assert "Salon · strefa" not in m2.history and "Salon · strefa" not in m2.stats
    assert "Salon" in m2.history  # pokoje z konfiguracji zostaja


# ---- jazda prosto do nastepnego pokoju (bez dojazdu do bazy) ----
END_RETURN = dict(running=True, returning=True, zone_cleaning=True,
                  started=True, resume_cleaning=True, vacuum_state="returning")


async def _two_rooms(opts, battery=60, water1="off", water2="off"):
    hass, m = mk({const.CONF_DIRECT_NEXT: True, const.CONF_WAIT_WASH: True,
                  **opts})
    await m.async_setup()
    await m.async_add("Salon", water=water1)       # strefa 4 m2
    await m.async_add("Kuchnia", water=water2)
    hass.states[VAC] = st("docked", battery=battery, **TASK_DONE)
    await m.async_start()
    send(m, st("cleaning", battery=battery, **CLEANING),
         st("returning", battery=battery, cleaned_area=3, **END_RETURN))
    await fire_timers(hass)
    return hass, m


def _went_direct(hass, m):
    return m.queue[0]["status"] == "done" and m.queue[1]["status"] == "active" \
        and len(zone_calls(hass)) == 2 and m._wait_wash is None


async def test_direct_after_sweep_to_sweep():
    hass, m = await _two_rooms({})
    assert _went_direct(hass, m)


async def test_sweep_to_mop_goes_to_dock_not_direct():
    # log 21.11: po odkurzaniu skrot "prosto" wysylal mopowanie w trakcie
    # powrotu — mop nie byl namoczony w bazie. Teraz: baza, potem mop.
    hass, m = await _two_rooms({}, water2="moist")
    assert not _went_direct(hass, m)
    assert m.queue[0]["status"] == "active" and len(zone_calls(hass)) == 1


async def test_sweep_to_mop_waits_for_dock():
    hass, m = mk({const.CONF_DIRECT_NEXT: False})
    await m.async_setup()
    await m.async_add("Salon", water="off")
    await m.async_add("Kuchnia", water="moist")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    send(m, st("cleaning", **CLEANING), st("returning", **TASK_DONE))
    assert m.queue[0]["status"] == "done"
    assert m._wait_wash and m._wait_wash.get("dock")
    await fire_timers(hass)
    assert len(zone_calls(hass)) == 1          # jedzie do bazy, nie wysylamy mopa
    send(m, st("returning", **TASK_DONE),
         st("docked", charging=True, vacuum_state="charging", **TASK_DONE))
    await fire_timers(hass)
    assert m._wait_wash is None and len(zone_calls(hass)) == 2  # w bazie -> mop rusza


async def test_sweep_to_sweep_does_not_wait_for_dock():
    hass, m = mk({const.CONF_DIRECT_NEXT: False})
    await m.async_setup()
    await m.async_add("Salon", water="off")
    await m.async_add("Kuchnia", water="off")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    send(m, st("cleaning", **CLEANING), st("returning", **TASK_DONE))
    assert not m._wait_wash


async def test_mop_room_returns_to_wash():
    hass, m = await _two_rooms({}, water1="moist", water2="moist")
    assert m.queue[0]["status"] == "active" and m.queue[0]["interrupted"]
    assert len(zone_calls(hass)) == 1


async def test_direct_low_battery_goes_to_dock():
    hass, m = await _two_rooms({}, battery=20)
    assert m.queue[0]["status"] == "active" and len(zone_calls(hass)) == 1


async def test_direct_mid_room_return_not_done():
    # powrot w polowie pokoju (mala sprzatnieta powierzchnia) to nie koniec
    hass, m = mk({const.CONF_DIRECT_NEXT: True})
    await m.async_setup()
    await m.async_add("Salon", water="off")
    await m.async_add("Kuchnia", water="off")
    hass.states[VAC] = st("docked", battery=60, **TASK_DONE)
    await m.async_start()
    send(m, st("cleaning", battery=60, **CLEANING),
         st("returning", battery=60, cleaned_area=1, **END_RETURN))
    await fire_timers(hass)
    assert m.queue[0]["status"] == "active" and len(zone_calls(hass)) == 1


async def test_direct_off_keeps_dock_return():
    hass, m = await _two_rooms({const.CONF_DIRECT_NEXT: False})
    assert m.queue[0]["status"] == "active" and len(zone_calls(hass)) == 1


async def test_preset_icons_save_set_delete_and_snapshot():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon", "standard", "off", 1)
    await m.async_add("Kuchnia", "off", "wet", 2)
    await m.async_save_preset("Piatek", "\U0001F9F9")
    snap = m.snapshot
    assert snap["preset_icons"]["Piatek"] == "\U0001F9F9"
    assert [i["room"] for i in snap["preset_items"]["Piatek"]] == ["Salon", "Kuchnia"]
    assert snap["preset_items"]["Piatek"][1] == {"room": "Kuchnia", "suction": "off",
                                                   "water": "wet", "repeats": 2}
    # ponowny zapis bez ikony zachowuje dotychczasowa; nowy preset dostaje domyslna
    await m.async_save_preset("Piatek")
    assert m.snapshot["preset_icons"]["Piatek"] == "\U0001F9F9"
    await m.async_save_preset("Inny")
    assert m.snapshot["preset_icons"]["Inny"] == const.DEFAULT_PRESET_ICON
    # zmiana ikony nie rusza zawartosci; nieznany preset jest ignorowany
    before = m.snapshot["preset_items"]["Piatek"]
    await m.async_set_preset_icon("Piatek", "\U0001F319")
    await m.async_set_preset_icon("Nie ma", "x")
    assert m.snapshot["preset_icons"]["Piatek"] == "\U0001F319"
    assert m.snapshot["preset_items"]["Piatek"] == before
    assert "Nie ma" not in m.snapshot["preset_icons"]
    # stary preset zapisany bez ikon (sprzed zmiany) dostaje domyslna w snapshocie
    m.presets["Stary"] = [{"room": "Salon", "suction": "standard", "water": "off", "repeats": 1}]
    assert m.snapshot["preset_icons"]["Stary"] == const.DEFAULT_PRESET_ICON
    await m.async_delete_preset("Piatek")
    assert "Piatek" not in m.snapshot["preset_icons"] and "Piatek" not in m.presets


# ---- suchy mop: kazda sciezka wysylki (skip / kontynuuj) idzie przez baze ----
async def _sweep_then_mop(extra=None):
    hass, m = mk(extra or {const.CONF_DIRECT_NEXT: False})
    await m.async_setup()
    await m.async_add("Salon", water="off")
    await m.async_add("Kuchnia", water="moist")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    assert len(zone_calls(hass)) == 1 and m._pad_dry
    return hass, m


def _return_calls(hass):
    return [c for c in hass.services.calls if c[1] == "return_to_base"]


async def test_skip_sweep_then_mop_goes_to_dock_first():
    # log 23.12 12:12: "Pomin" odkurzanie -> mopowanie ruszylo po 4 s z suchym mopem
    hass, m = await _sweep_then_mop()
    hass.states[VAC] = st("cleaning", **CLEANING)   # robot w polu, nie w bazie
    await m.async_skip()
    await fire_timers(hass)
    assert m.queue[0]["status"] == "skipped"
    assert len(zone_calls(hass)) == 1            # mopowanie NIE wyjechalo na sucho
    assert m._wait_wash and m._wait_wash.get("dock")
    assert len(_return_calls(hass)) >= 1          # robot jedzie do bazy
    send(m, st("cleaning", **CLEANING),
         st("docked", charging=True, vacuum_state="charging", **TASK_DONE))
    await fire_timers(hass)
    assert m._wait_wash is None and len(zone_calls(hass)) == 2  # po bazie: mop rusza
    assert not m._pad_dry


async def test_skip_mop_to_mop_dispatches_directly():
    hass, m = mk({const.CONF_DIRECT_NEXT: False})
    await m.async_setup()
    await m.async_add("Salon", water="moist")
    await m.async_add("Kuchnia", water="moist")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    assert not m._pad_dry
    await m.async_skip()
    await fire_timers(hass)
    assert len(zone_calls(hass)) == 2 and m._wait_wash is None


async def test_wash_clears_dry_pad_flag():
    hass, m = await _sweep_then_mop()
    # robot w trakcie zadania jedzie umyc mop (stacja myje = mop mokry)
    send(m, st("cleaning", **CLEANING), st("cleaning", washing=True, **CLEANING))
    assert not m._pad_dry and m.queue[0]["status"] == "active"
    await m.async_skip()
    await fire_timers(hass)
    assert len(zone_calls(hass)) == 2             # mop byl myty -> bez objazdu


async def test_resume_after_pause_with_dry_pad_goes_to_dock():
    hass, m = await _sweep_then_mop()
    m.queue[0]["status"] = "done"                 # odkurzanie skonczone w tle
    m.running = False
    hass.states[VAC] = st("returning", **TASK_DONE)
    await m.async_start()
    await fire_timers(hass)
    assert len(zone_calls(hass)) == 1 and m._wait_wash and m._wait_wash.get("dock")


# ---- reczne "Umyj mopy": do bazy, tam przycisk samooczyszczania ----
def _press_calls(hass):
    return [c for c in hass.services.calls if c[0] == "button" and c[1] == "press"]


async def test_wash_mops_goes_to_base_then_presses_self_clean():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("docked", **TASK_DONE)
    await m.async_start()
    send(m, st("docked", **TASK_DONE), st("cleaning", **CLEANING))
    await m.async_wash_mops()
    assert m.queue[0]["status"] == "pending" and not m.running   # kolejka wstrzymana
    assert len(_return_calls(hass)) >= 1
    assert _press_calls(hass) == []                               # jeszcze w drodze
    send(m, st("returning", **TASK_DONE),
         st("docked", charging=True, vacuum_state="charging", **TASK_DONE))
    await drain()
    assert [c[2]["entity_id"] for c in _press_calls(hass)] == ["button.l10_self_clean"]
    send(m, st("docked", charging=True, **TASK_DONE),
         st("cleaning", washing=True, **CLEANING))
    await drain()
    assert m._wash_pending is None and not m._pad_dry             # stacja myje


async def test_wash_mops_when_already_docked_presses_immediately():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon", water="off")
    hass.states[VAC] = st("docked", charging=True, vacuum_state="charging", **TASK_DONE)
    await m.async_wash_mops()
    assert len(_press_calls(hass)) == 1


async def test_wash_mops_does_not_press_while_station_already_washing():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("cleaning", **CLEANING)
    await m.async_wash_mops()
    send(m, st("cleaning", **CLEANING),
         st("docked", washing=True, charging=True, **TASK_DONE))
    await drain()
    assert _press_calls(hass) == [] and m._wash_pending is None   # sama myje


async def test_continue_cancels_pending_wash():
    hass, m = mk()
    await m.async_setup()
    await m.async_add("Salon")
    hass.states[VAC] = st("cleaning", **CLEANING)
    await m.async_wash_mops()
    assert m._wash_pending is not None
    await m.async_start()
    assert m._wash_pending is None


SCENARIOS = [v for k, v in sorted(globals().items()) if k.startswith("test_")]


async def main():
    for fn in SCENARIOS:
        NOTIFICATIONS.clear()
        ISSUES.clear()
        await fn()
        print(f"OK  {fn.__name__}")
    print(f"\n{len(SCENARIOS)} scenarios passed")


if __name__ == "__main__":
    asyncio.run(main())
