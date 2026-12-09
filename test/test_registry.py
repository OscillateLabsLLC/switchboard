import importlib.util
import sys
from importlib.metadata import version

import pytest
from ovos_bus_client.message import Message

from conftest import DATA, DATETIME, HA, WEATHER, register_all
from ovos_switchboard.adapters.bus_registry import IntentRegistry


LAMP = "skill-lamp.test"
WORKSHOP_WITH_INTENT4 = 9
LAMP_SKILL_SOURCE = '''
from ovos_workshop.decorators import intent_handler
from ovos_workshop.skills.ovos import OVOSSkill


class LampSkill(OVOSSkill):
    @intent_handler("turn.on.intent")
    def handle_turn_on(self, message):
        """Never dispatched: the tests only register, disable and enable it."""
'''


def test_registrations_become_router_definitions(bus):
    changes = []
    reg = IntentRegistry(bus, on_change=lambda: changes.append(1))
    register_all(bus)
    defs = reg.definitions()
    assert {d["intent_name"] for d in defs[HA]} == {"turn.on", "turn.off"}
    assert defs[DATETIME][0]["definition"]["samples"]
    assert changes


def test_keyword_registration_becomes_an_adapt_rule(bus):
    reg = IntentRegistry(bus)
    register_all(bus)
    weather = reg.definitions()[WEATHER][0]
    assert weather["method"] == "adapt"
    rule = weather["definition"]
    assert rule["steps"] == [["require", ["Weather"]], ["optionally", ["Location"]]]
    assert rule["vocab"]["location"] == ["in seattle", "in paris", "in london"]
    assert "weather" in rule["keyword_examples"]


def test_deregistration_and_disable_remove_intents(bus):
    reg = IntentRegistry(bus)
    register_all(bus)
    bus.emit(Message("ovos.intent.deregister", {"skill_id": HA, "intent_name": "turn.off"}))
    assert [d["intent_name"] for d in reg.definitions()[HA]] == ["turn.on"]
    bus.emit(Message("ovos.intent.disable", {"skill_id": HA, "intent_name": "turn.on"}))
    assert HA not in reg.definitions()
    bus.emit(Message("ovos.intent.enable", {"skill_id": HA, "intent_name": "turn.on"}))
    assert HA in reg.definitions()
    bus.emit(Message("ovos.skill.deregister", {"skill_id": DATETIME}))
    assert DATETIME not in reg.definitions()


def test_detach_skill_removes_a_skills_intents(bus):
    """A core without the INTENT-4 manifest never sends ovos.skill.deregister: ovos-workshop 9's shutdown sends
    only detach_skill. A core with it sends both, so the second one must find nothing to do."""
    registry = IntentRegistry(bus)
    register_all(bus)
    bus.emit(Message("detach_skill", {"skill_id": DATETIME}, {"skill_id": DATETIME}))
    assert sorted(registry.definitions()) == sorted({HA, WEATHER, DATA})
    changes = []
    registry.on_change = lambda: changes.append(1)
    bus.emit(Message("ovos.skill.deregister", {"skill_id": DATETIME}))
    assert not changes


def test_deregistration_naming_the_intent_with_its_skill_prefix_removes_it(bus):
    """As ovos-workshop 9.10's disable_intent sends it: `skill_id:name`, then once more per language."""
    changes = []
    reg = IntentRegistry(bus, on_change=lambda: changes.append(1))
    register_all(bus)
    changes.clear()
    bus.emit(Message("ovos.intent.deregister", {"skill_id": HA, "intent_name": f"{HA}:turn.off"}))
    bus.emit(Message("ovos.intent.deregister", {"skill_id": HA, "intent_name": f"{HA}:turn.off_en-US"}))
    assert [d["intent_name"] for d in reg.definitions()[HA]] == ["turn.on"]
    assert len(changes) == 1, "the per-language name matches nothing"


def test_disable_and_enable_naming_the_intent_with_its_skill_prefix_toggle_it(bus):
    reg = IntentRegistry(bus)
    register_all(bus)
    bus.emit(Message("ovos.intent.disable", {"skill_id": HA, "intent_name": f"{HA}:turn.on"}))
    assert [d["intent_name"] for d in reg.definitions()[HA]] == ["turn.off"]
    bus.emit(Message("ovos.intent.enable", {"skill_id": HA, "intent_name": f"{HA}:turn.on"}))
    assert [d["intent_name"] for d in reg.definitions()[HA]] == ["turn.off", "turn.on"]


@pytest.mark.parametrize("topic", ["ovos.intent.deregister", "ovos.intent.disable"])
def test_only_the_intents_own_skill_prefix_is_stripped(bus, topic):
    reg = IntentRegistry(bus)
    register_all(bus)
    bus.emit(Message(topic, {"skill_id": HA, "intent_name": f"{DATETIME}:turn.on"}))
    bus.emit(Message(topic, {"skill_id": HA, "intent_name": f"x{HA}:turn.on"}))
    assert [d["intent_name"] for d in reg.definitions()[HA]] == ["turn.off", "turn.on"]


@pytest.fixture(name="lamp")
def lamp_fixture(bus, tmp_path, monkeypatch):
    """A registry, then a real skill on it: needs an ovos-workshop that broadcasts INTENT-4 registrations (9+)."""
    pytest.importorskip("ovos_workshop")
    if int(version("ovos-workshop").split(".")[0]) < WORKSHOP_WITH_INTENT4:
        pytest.skip("the installed ovos-workshop registers on the legacy topics only")
    for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(var, str(tmp_path / "xdg"))
    locale = tmp_path / "lamp_skill" / "locale" / "en-us"
    locale.mkdir(parents=True)
    (locale / "turn.on.intent").write_text("turn on (the|my|) {entity}\n", encoding="utf-8")
    skill_file = tmp_path / "lamp_skill" / "skill.py"
    skill_file.write_text(LAMP_SKILL_SOURCE, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("lamp_skill", skill_file)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)  # OVOSSkill finds its locale folder through its module
    spec.loader.exec_module(module)
    reg = IntentRegistry(bus)
    skill = module.LampSkill(bus=bus, skill_id=LAMP)
    yield reg, skill
    skill.default_shutdown()


def test_real_skill_disabling_its_intent_removes_it_until_enabled_again(lamp):
    reg, skill = lamp
    assert [d["intent_name"] for d in reg.definitions()[LAMP]] == ["turn.on"]
    assert skill.disable_intent("turn.on.intent")
    assert LAMP not in reg.definitions()
    assert skill.enable_intent("turn.on.intent")
    assert [d["intent_name"] for d in reg.definitions()[LAMP]] == ["turn.on"]


def test_other_sessions_do_not_train_the_router(bus):
    reg = IntentRegistry(bus)
    bus.emit(Message("ovos.intent.register.template",
                     {"skill_id": HA, "intent_name": "turn.on", "lang": "en-us", "samples": ["turn on {entity}"]},
                     {"session": {"session_id": "remote-client"}}))
    assert not reg.definitions()


def test_sync_pulls_what_core_already_holds(bus):
    def answer_list(message):
        bus.emit(message.response({"ok": True, "intents": [{"skill_id": HA, "intent_name": "turn.on"}]}))

    def answer_describe(message):
        bus.emit(message.response({"ok": True, "definitions": [
            {"skill_id": HA, "intent_name": "turn.on", "lang": "en-US", "method": "template",
             "session_id": "default", "definition": {"samples": ["turn on {entity}"]}}]}))
    bus.on("ovos.intent.list", answer_list)
    bus.on("ovos.intent.describe", answer_describe)
    reg = IntentRegistry(bus)
    assert reg.sync(timeout_s=1) == 1
    assert reg.definitions()[HA][0]["lang"] == "en-us"
