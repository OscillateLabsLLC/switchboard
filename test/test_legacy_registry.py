"""ovos-workshop before 9 (stable ovos-core 2.x): intents arrive on the Adapt and Padatious topics, not INTENT-4."""
import importlib.util
import os
import sys
import time
from pathlib import Path

import pytest
from ovos_bus_client.message import Message
from ovos_utils.fakebus import FakeBus

from conftest import (
    DATA,
    DATETIME,
    DIALOG_LINES,
    HA,
    WEATHER,
    legacy_weather_intent,
    munged,
    register_all,
    register_all_legacy,
)
from ovos_switchboard.adapters.bus_registry import IntentRegistry
from ovos_switchboard.adapters.legacy_registry import (
    LegacyIntentSource,
    installed_core_version,
    installed_workshop_version,
    loaded_skills,
    workshop_lacks_intent_api,
)
from ovos_switchboard.ovos.runtime import Settings, SwitchboardRuntime
from ovos_switchboard.ovos.steps import ExactStep
from test_steps import DOUBLECHECK, HANGUP, run_pipeline


LEGACY_LOGGER = "ovos_switchboard.adapters.legacy_registry"
LAMP_SKILL = HA  # the schema maps this skill's turn.on, so its slot is extracted
LAMP_SKILL_FILE = Path(__file__).parent / "fixtures" / "lamp_skill" / "skill.py"
# Set by the CI job that installs a particular ovos-core. Without them, a detection that finds nothing would skip
# the real-skill tests below and leave that job green.
EXPECTED_CORE = os.environ.get("SWITCHBOARD_EXPECT_CORE")
EXPECTED_INTENT_API = os.environ.get("SWITCHBOARD_EXPECT_INTENT_API")
on_legacy_stack = pytest.mark.skipif(
    EXPECTED_INTENT_API != "legacy" and not workshop_lacks_intent_api(installed_workshop_version()),
    reason="needs an installed ovos-workshop older than 9 (the stable 2.x stack)")
with_workshop = pytest.mark.skipif(installed_workshop_version() is None, reason="needs an installed ovos-workshop")


@pytest.fixture(name="legacy")
def legacy_fixture(bus):
    source = LegacyIntentSource(bus, IntentRegistry(bus, subscribe=False))
    yield source
    source.shutdown()


def legacy_runtime(bus, tmp_path, **settings):
    return SwitchboardRuntime(bus, Settings(**{"mode": "active", "intent_api": "legacy", "retrain_debounce_s": 3600,
                                               "decision_log_path": str(tmp_path / "decisions.jsonl"), **settings}),
                              dialog_lines=lambda lang, exclude=(): DIALOG_LINES, start=False)


class LogSpy:
    """Stands in for the runtime's LOG: the formatted lines, per level."""
    def __init__(self):
        self.lines = {"info": [], "warning": [], "error": []}

    def __getattr__(self, level):
        return lambda text, *args: self.lines.setdefault(level, []).append(text % args)


@pytest.fixture(name="log")
def log_fixture(monkeypatch):
    spy = LogSpy()
    monkeypatch.setattr("ovos_switchboard.ovos.runtime.LOG", spy)
    return spy.lines


def comparable(definitions):
    """Definitions without the raw registration payload, whose envelope differs between the two APIs."""
    return {skill_id: [(d["intent_name"], d["lang"], d["method"],
                        d["definition"]["samples"] if d["method"] == "template" else d["definition"])
                       for d in defs]
            for skill_id, defs in definitions.items()}


def weather_vocab(bus, name, sample, lang="en-US"):
    bus.emit(Message("register_vocab", {"entity_value": sample, "entity_type": munged(WEATHER, name), "lang": lang}))


def test_legacy_topics_give_the_router_what_intent4_gives_it(bus, legacy):
    intent4_bus = FakeBus()
    intent4 = IntentRegistry(intent4_bus)
    register_all(intent4_bus)
    register_all_legacy(bus)
    assert comparable(legacy.registry.definitions()) == comparable(intent4.definitions())


def test_template_is_dispatched_on_the_topic_its_skill_listens_to(bus, legacy):
    """Workshop 7 handlers listen on `skill:name.intent`; the router knows the intent as `skill:name`."""
    register_all_legacy(bus)
    assert legacy.dispatch_label(f"{HA}:turn.on") == f"{HA}:turn.on.intent"
    assert legacy.dispatch_label(f"{WEATHER}:HandleCurrentWeather") == f"{WEATHER}:HandleCurrentWeather"


def test_vocabulary_registered_after_its_intent_completes_it(bus, legacy):
    bus.emit(Message("register_intent", legacy_weather_intent()))
    weather_vocab(bus, "Weather", "weather")
    assert WEATHER not in legacy.registry.definitions(), "Location has no samples yet"
    weather_vocab(bus, "Location", "in seattle")
    rule = legacy.registry.definitions()[WEATHER][0]["definition"]
    assert rule["steps"] == [["require", ["Weather"]], ["optionally", ["Location"]]]
    assert rule["vocab"] == {"weather": ["weather"], "location": ["in seattle"]}


def test_vocabulary_is_found_whatever_the_case_of_its_file_name(bus, legacy):
    """Live: ovos-skill-hello-world requires "HelloWorldKeyword"; its .voc file registers as "...Helloworldkeyword"."""
    weather_vocab(bus, "weather", "weather")
    weather_vocab(bus, "LOCATION", "in seattle")
    bus.emit(Message("register_intent", legacy_weather_intent()))
    rule = legacy.registry.definitions()[WEATHER][0]["definition"]
    assert rule["steps"] == [["require", ["Weather"]], ["optionally", ["Location"]]], "the names the skill reads"
    assert rule["vocab"] == {"weather": ["weather"], "location": ["in seattle"]}


def test_regex_entity_fills_the_group_name_the_skill_reads(bus, legacy):
    weather_vocab(bus, "Weather", "weather")
    bus.emit(Message("register_vocab", {"regex": f"for (?P<{munged(WEATHER, 'Location')}>.+)", "lang": "en-US"}))
    bus.emit(Message("register_intent", legacy_weather_intent()))
    rule = legacy.registry.definitions()[WEATHER][0]["definition"]
    assert rule["regex"] == {"location": ["for (?P<Location>.+)"]}


def test_keyword_intent_is_registered_only_in_languages_with_all_its_vocabulary(bus, legacy):
    """As ovos-workshop 9 does for INTENT-4: without a vocabulary's samples the intent is weaker than declared."""
    for lang in ("en-US", "de-DE"):
        weather_vocab(bus, "Weather", "weather", lang)
    weather_vocab(bus, "Location", "in seattle", "en-US")
    bus.emit(Message("register_intent", legacy_weather_intent()))
    assert [d["lang"] for d in legacy.registry.definitions()[WEATHER]] == ["en-us"]


def test_detached_intents_and_skills_stop_training_the_router(bus, legacy):
    register_all_legacy(bus)
    bus.emit(Message("detach_intent", {"intent_name": f"{HA}:turn.off.intent"}))
    assert [d["intent_name"] for d in legacy.registry.definitions()[HA]] == ["turn.on"]
    bus.emit(Message("detach_intent", {"intent_name": f"{WEATHER}:HandleCurrentWeather"}))
    weather_vocab(bus, "Weather", "climate")
    assert WEATHER not in legacy.registry.definitions(), "late vocabulary does not bring a detached intent back"
    bus.emit(Message("detach_skill", {"skill_id": DATETIME}))
    assert DATETIME not in legacy.registry.definitions()
    assert legacy.dispatch_label(f"{DATETIME}:what_time_is_it") == f"{DATETIME}:what_time_is_it"


def test_unloading_one_skill_leaves_the_others(bus, legacy):
    register_all_legacy(bus)
    bus.emit(Message("detach_skill", {"skill_id": DATETIME}))
    assert sorted(legacy.registry.definitions()) == sorted([HA, WEATHER, DATA])


def test_unloaded_skills_intent_does_not_return_with_its_vocabulary(bus, legacy):
    register_all_legacy(bus)
    bus.emit(Message("detach_skill", {"skill_id": WEATHER}))
    weather_vocab(bus, "Weather", "weather")
    weather_vocab(bus, "Location", "in seattle")
    assert WEATHER not in legacy.registry.definitions()


def test_unloading_a_skill_keeps_the_topics_of_a_skill_whose_id_starts_the_same(bus, legacy):
    for skill_id in ("skill-a", "skill-a.x"):
        bus.emit(Message("padatious:register_intent",
                         {"name": f"{skill_id}:go.intent", "samples": ["go"], "lang": "en-US"}))
    bus.emit(Message("detach_skill", {"skill_id": "skill-a"}))
    assert legacy.dispatch_label("skill-a.x:go") == "skill-a.x:go.intent"
    assert legacy.dispatch_label("skill-a:go") == "skill-a:go"


def test_runtime_that_shut_down_no_longer_hears_legacy_registrations(bus, tmp_path):
    rt = legacy_runtime(bus, tmp_path)
    rt.shutdown()
    register_all_legacy(bus)
    assert HA not in rt.registry.definitions()


def test_reloaded_skill_drops_vocabulary_it_no_longer_ships(bus, legacy):
    register_all_legacy(bus)
    bus.emit(Message("detach_skill", {"skill_id": WEATHER}))
    weather_vocab(bus, "Weather", "climate")
    weather_vocab(bus, "Location", "in seattle")
    bus.emit(Message("register_intent", legacy_weather_intent()))
    assert legacy.registry.definitions()[WEATHER][0]["definition"]["vocab"]["weather"] == ["climate"]


def test_reloaded_skill_drops_vocabulary_that_no_intent_names_any_more(bus, legacy):
    register_all_legacy(bus)
    bus.emit(Message("detach_intent", {"intent_name": f"{WEATHER}:HandleCurrentWeather"}))
    bus.emit(Message("detach_skill", {"skill_id": WEATHER}))
    weather_vocab(bus, "Weather", "climate")
    weather_vocab(bus, "Location", "in seattle")
    bus.emit(Message("register_intent", legacy_weather_intent()))
    assert legacy.registry.definitions()[WEATHER][0]["definition"]["vocab"]["weather"] == ["climate"]


@pytest.mark.parametrize("field, value", [
    ("requires", "Weather"), ("requires", [[None, None]]), ("requires", [[]]), ("optional", [[""]]),
    ("optional", {"Location": 1}), ("at_least_one", "Weather"), ("at_least_one", [None]),
    ("at_least_one", [["Weather", None]]), ("excludes", 5), ("excludes", [None])])
def test_malformed_adapt_intent_is_refused_and_does_not_break_the_others(bus, legacy, caplog, field, value):
    """Every later register_vocab looks at every stored intent, so one bad one would stop them all."""
    bus.emit(Message("register_intent", {**legacy_weather_intent(), "name": f"{WEATHER}:Broken", field: value}))
    bus.emit(Message("register_intent", legacy_weather_intent()))
    weather_vocab(bus, "Weather", "weather")
    weather_vocab(bus, "Location", "in seattle")
    assert [d["intent_name"] for d in legacy.registry.definitions()[WEATHER]] == ["HandleCurrentWeather"]
    assert [r.getMessage() for r in caplog.records if r.name == LEGACY_LOGGER] == [
        f"ignoring the Adapt intent {WEATHER}:Broken: its '{field}' is malformed"]


def test_detach_skill_cleans_up_even_when_a_stored_intent_is_unusable(bus, legacy):
    register_all_legacy(bus)
    legacy.parsers[(HA, "Broken")] = {"requires": 5}
    bus.emit(Message("detach_skill", {"skill_id": HA}))
    assert HA not in legacy.registry.definitions()
    assert legacy.dispatch_label(f"{HA}:turn.on") == f"{HA}:turn.on"
    assert not [key for key in legacy.parsers if key[0] == HA]


@pytest.mark.parametrize("workshop_version, lacks", [("7.0.6", True), ("8.0.0", True), ("0.1.7", True),
                                                     ("9.0.0", False), ("9.10.20a1", False), ("10.0.0", False),
                                                     (None, False)])
def test_workshop_before_9_lacks_the_intent_api(workshop_version, lacks):
    assert workshop_lacks_intent_api(workshop_version) is lacks


@pytest.mark.parametrize("core_version, workshop_version, legacy", [
    ("2.1.1", "7.0.6", True),
    ("3.6.0", "9.10.20a1", False),  # an alpha core before the INTENT-4 manifest still gets ovos-workshop 9
    ("3.7.27a1", "9.10.20a1", False),
    (None, None, False)])
def test_auto_picks_the_intent_api_from_the_installed_workshop(bus, tmp_path, monkeypatch, core_version,
                                                               workshop_version, legacy):
    """ovos-workshop decides which topics skills send; ovos-core's version says nothing about it."""
    monkeypatch.setattr("ovos_switchboard.ovos.runtime.installed_core_version", lambda: core_version)
    monkeypatch.setattr("ovos_switchboard.ovos.runtime.installed_workshop_version", lambda: workshop_version)
    rt = legacy_runtime(bus, tmp_path, intent_api="auto")
    (register_all_legacy if legacy else register_all)(bus)
    rt.shutdown()
    assert HA in rt.registry.definitions()


def test_startup_log_says_which_intent_api_was_chosen_and_why(bus, tmp_path, monkeypatch, log):
    monkeypatch.setattr("ovos_switchboard.ovos.runtime.installed_core_version", lambda: "2.1.1")
    monkeypatch.setattr("ovos_switchboard.ovos.runtime.installed_workshop_version", lambda: "7.0.6")
    legacy_runtime(bus, tmp_path, intent_api="auto").shutdown()
    assert log["info"] == ["switchboard hears intents on the legacy Adapt and Padatious topics "
                           "(intent_api auto; ovos-core 2.1.1, ovos-workshop 7.0.6)"]


def test_unknown_intent_api_is_rejected():
    with pytest.raises(ValueError):
        Settings(intent_api="legasy")


@pytest.mark.parametrize("intent_api, other_api", [("legacy", register_all), ("intent4", register_all_legacy)])
def test_only_the_chosen_intent_api_feeds_the_registry(bus, tmp_path, intent_api, other_api):
    """ovos-workshop 9 emits both families: listening to both would register every intent twice."""
    rt = legacy_runtime(bus, tmp_path, intent_api=intent_api)
    other_api(bus)
    rt.shutdown()
    assert HA not in rt.registry.definitions()


@pytest.fixture(name="runtime")
def runtime_fixture(bus, tmp_path):
    rt = legacy_runtime(bus, tmp_path)
    register_all_legacy(bus)
    yield rt
    rt.shutdown()


def test_exact_step_dispatches_a_legacy_template(runtime):
    exact = ExactStep(runtime.bus, {}, runtime=runtime)
    runtime.rebuild()
    _, match = run_pipeline([exact], "turn on the desk lamp", lang="en-US")
    assert (match.match_type, match.skill_id, match.match_data) == (f"{HA}:turn.on.intent", HA,
                                                                    {"entity": "desk lamp"})


def test_high_risk_hold_names_the_legacy_topic_to_replay(runtime):
    """The schema still maps the intent (so its risk applies), and Doublecheck would replay the skill's own topic."""
    exact = ExactStep(runtime.bus, {}, runtime=runtime)
    runtime.rebuild()
    _, match = run_pipeline([exact], "clear my browsing data")
    assert (match.match_type, match.match_data["held_intent"], match.match_data["held_label"]) == (
        HANGUP, "data.clear", f"{DATA}:clear_data.intent")


@pytest.mark.parametrize("skills, loaded", [([DOUBLECHECK], True), ([], False)])
def test_startup_check_asks_the_skill_manager_which_skills_are_loaded(bus, tmp_path, skills, loaded):
    rt = legacy_runtime(bus, tmp_path, high_risk="confirm", bus_timeout_s=1)
    bus.on("skillmanager.list", lambda _m: bus.emit(
        Message("mycroft.skills.list", {s: {"active": True, "id": s} for s in skills})))
    rt._check_skills()  # pylint: disable=protected-access
    rt.shutdown()
    assert rt.confirm_loaded is loaded


def test_skill_that_failed_to_load_does_not_count_as_loaded(bus):
    """ovos-core 2.1.1's send_skill_list keeps failed and deactivated loaders, with "active" False."""
    bus.on("skillmanager.list", lambda _m: bus.emit(Message("mycroft.skills.list", {
        WEATHER: {"active": True, "id": WEATHER}, DOUBLECHECK: {"active": False, "id": DOUBLECHECK}})))
    assert loaded_skills(bus, timeout_s=1) == {WEATHER}


def test_startup_does_not_wait_on_an_intent_listing_the_core_cannot_answer(bus, tmp_path):
    asked = []
    bus.on("ovos.intent.list", asked.append)
    rt = legacy_runtime(bus, tmp_path, bus_timeout_s=0.05)
    rt._startup()  # pylint: disable=protected-access
    rt.shutdown()
    assert not asked


def test_skills_ready_names_the_adapt_intents_that_cannot_be_routed(bus, tmp_path, log):
    rt = legacy_runtime(bus, tmp_path, bus_timeout_s=0.05)
    register_all_legacy(bus)
    needs_context = [[munged(WEATHER, name)] * 2 for name in ("Weather", "PreviousLocation")]
    bus.emit(Message("register_intent", {**legacy_weather_intent(), "name": f"{WEATHER}:FollowUp",
                                         "requires": needs_context, "excludes": ["Never"]}))
    rt._skills_loaded()  # pylint: disable=protected-access
    rt.shutdown()
    assert log["warning"] == [
        "1 Adapt intent(s) are not routed. Each names vocabulary that has no phrases or regex (a context keyword, "
        "required or optional, or an excluded vocabulary without a .voc file): "
        f"{WEATHER}:FollowUp (Never, PreviousLocation)"]


def test_skills_ready_is_quiet_when_every_adapt_intent_is_routed(bus, tmp_path, log):
    rt = legacy_runtime(bus, tmp_path, bus_timeout_s=0.05)
    register_all_legacy(bus)
    rt._skills_loaded()  # pylint: disable=protected-access
    rt.shutdown()
    assert not log["warning"]


@pytest.mark.parametrize("intent_api, warned", [("legacy", True), ("intent4", False)])
def test_starting_after_skills_loaded_says_to_restart_core(bus, tmp_path, log, intent_api, warned):
    """The legacy registrations are not repeated, and nothing lists them (a pipeline plugin reload)."""
    bus.on("mycroft.skills.is_ready", lambda m: bus.emit(m.response({"status": True})))
    rt = legacy_runtime(bus, tmp_path, intent_api=intent_api, bus_timeout_s=0.05)
    rt._startup()  # pylint: disable=protected-access
    rt.shutdown()
    assert [line for line in log["warning"] if "Restart ovos-core" in line] == ([
        "ovos-core had loaded its skills before Switchboard started. Skills do not repeat their legacy "
        "registrations, so Switchboard knows none of their intents. Restart ovos-core."] if warned else [])


# ---- against the real stable stack (the CI job that installs ovos-core 2.1.1) ----

@pytest.mark.skipif(not EXPECTED_CORE, reason="SWITCHBOARD_EXPECT_CORE is not set: no particular stack is promised")
def test_the_promised_stack_is_installed_and_detected(bus, tmp_path, monkeypatch):
    assert installed_core_version() == EXPECTED_CORE
    monkeypatch.setattr("ovos_switchboard.ovos.runtime.installed_workshop_version", installed_workshop_version)
    rt = legacy_runtime(bus, tmp_path, intent_api="auto")
    rt.shutdown()
    assert ("legacy" if rt.legacy else "intent4") == EXPECTED_INTENT_API


@pytest.fixture(name="lamp_skill")
def lamp_skill_fixture(bus, tmp_path, monkeypatch):
    """Starts the runtime first, as ovos-core loads pipeline plugins before skills."""
    for var in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(var, str(tmp_path / "xdg"))
    monkeypatch.setattr("ovos_switchboard.ovos.runtime.installed_workshop_version", installed_workshop_version)
    rt = SwitchboardRuntime(bus, Settings(mode="active", retrain_debounce_s=3600, decision_log=False), start=False)
    spec = importlib.util.spec_from_file_location("lamp_skill", LAMP_SKILL_FILE)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)  # OVOSSkill finds its locale folder through its module
    spec.loader.exec_module(module)
    skill = module.LampSkill(bus=bus, skill_id=LAMP_SKILL)
    yield rt, skill
    skill.default_shutdown()
    rt.shutdown()


@on_legacy_stack
def test_real_skill_registrations_reach_the_registry(lamp_skill):
    rt, _ = lamp_skill
    by_name = {d["intent_name"]: d for d in rt.registry.definitions()[LAMP_SKILL]}
    template, keyword = by_name["turn.on"], by_name["CurrentWeather"]
    assert (template["intent_name"], template["lang"]) == ("turn.on", "en-us")
    assert template["definition"]["samples"] == ["turn on (the|my|) {entity}", "switch {entity} on"]
    rule = keyword["definition"]
    assert (keyword["intent_name"], rule["steps"]) == (
        "CurrentWeather", [["require", ["WeatherKeyword"]], ["optionally", ["Location"]], ["optionally", ["City"]]])
    assert rule["vocab"]["weatherkeyword"] == ["weather", "forecast"], "registered as ...Weatherkeyword"
    assert sorted(rule["vocab"]["location"]) == ["in london", "in paris", "in seattle"]
    assert rule["regex"] == {"city": ["for (?P<City>.+)"]}


@on_legacy_stack
def test_real_skill_one_of_and_excluded_vocabulary_reach_the_registry(lamp_skill):
    """ovos-workshop 7 sends the excluded name without the skill's prefix, and its vocabulary with it."""
    rt, _ = lamp_skill
    rule = {d["intent_name"]: d["definition"] for d in rt.registry.definitions()[LAMP_SKILL]}["Dim"]
    assert rule["steps"] == [["one_of", ["Brighter", "Dimmer"]]]
    assert rule["vocab"] == {"brighter": ["brighter"], "dimmer": ["dimmer"]}
    registered = rt.registry.entries[(LAMP_SKILL, "Dim", "en-us", "keyword")]["definition"]
    assert registered["excluded"] == [{"name": "Ceiling", "samples": ["ceiling"]}]


@on_legacy_stack
def test_real_skill_handles_what_the_exact_step_dispatches(lamp_skill):
    rt, skill = lamp_skill
    exact = ExactStep(rt.bus, {}, runtime=rt)
    rt.rebuild()
    utterance = Message("recognizer_loop:utterance", {"utterances": ["turn on the desk lamp"]},
                        {"session": {"session_id": "default"}})
    match = exact.match(["turn on the desk lamp"], "en-US", utterance)
    # as ovos-core 2.1.1's IntentService._emit_match_message does
    rt.bus.emit(utterance.reply(match.match_type, {**utterance.data, **match.match_data}))
    deadline = time.monotonic() + 5
    while not skill.handled and time.monotonic() < deadline:
        time.sleep(0.02)
    assert match.match_type == f"{LAMP_SKILL}:turn.on.intent"
    assert skill.handled == (("turn.on", "desk lamp"),)


@with_workshop
def test_real_skill_shutdown_removes_its_intents(lamp_skill):
    """Also on ovos-workshop 9 without ovos-core's manifest: nothing there turns detach_skill into
    ovos.skill.deregister."""
    rt, skill = lamp_skill
    assert LAMP_SKILL in rt.registry.definitions()
    skill.default_shutdown()
    assert LAMP_SKILL not in rt.registry.definitions()
