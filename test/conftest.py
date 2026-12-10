import pytest
from ovos_bus_client.message import Message
from ovos_utils.fakebus import FakeBus

from ovos_switchboard.core.ports import LLMPort, LLMUnavailable


HA = "skill-homeassistant.oscillatelabsllc"
DATETIME = "ovos-skill-date-time.openvoiceos"
WEATHER = "skill-weather.neongeckocom"
DATA = "skill-data_controls.neongeckocom"

TEMPLATES = {
    (HA, "turn.on"): ["turn on (the|my|) {entity}", "turn (the|my|) {entity} on",
                      "(can|would) you turn on the {entity} please", "I would like the {entity} on"],
    (HA, "turn.off"): ["turn off (the|my|) {entity}", "turn (the|my|) {entity} off",
                       "(can|would) you turn off the {entity} please", "I would like the {entity} off"],
    (DATETIME, "what_time_is_it"): ["what time is it", "what time is it in {location}", "tell me the time",
                                    "I need to check the time"],
    (DATETIME, "what_day_is_it"): ["what day is it", "tell me the current day", "what is today's date"],
    (DATA, "clear_data"): ["clear my {dataset} data", "delete all my {dataset}"],
}
WEATHER_KEYWORD = {"skill_id": WEATHER, "intent_name": "HandleCurrentWeather", "lang": "en-us",
                   "required": [{"name": "Weather", "samples": ["weather", "forecast"]}],
                   "optional": [{"name": "Location", "samples": ["in seattle", "in (paris|london)"]}],
                   "one_of": [], "excluded": []}
DIALOG_LINES = ["I turned the lamp on for you", "Okay, the lights are off now", "It is currently {time}",
                "Sorry, I didn't catch that", "The forecast calls for rain later today"]


def register_all(bus):
    for (skill_id, name), samples in TEMPLATES.items():
        bus.emit(Message("ovos.intent.register.template",
                         {"skill_id": skill_id, "intent_name": name, "lang": "en-us", "samples": samples}))
    bus.emit(Message("ovos.intent.register.keyword", WEATHER_KEYWORD))


def munged(skill_id, vocab_name):
    """A vocabulary name as ovos-workshop sends it to Adapt: prefixed with the skill id's letters."""
    return "".join(c if c.isalnum() else "_" for c in skill_id) + vocab_name


def register_all_legacy(bus):
    """The same intents as register_all, the way ovos-workshop 7 skills announce them to ovos-core 2.x."""
    for (skill_id, name), samples in TEMPLATES.items():
        bus.emit(Message("padatious:register_intent",
                         {"name": f"{skill_id}:{name}.intent", "samples": samples, "lang": "en-US",
                          "file_name": f"/skills/{skill_id}/locale/en-us/{name}.intent", "blacklisted_words": []},
                         {"skill_id": skill_id}))
    for descriptor in WEATHER_KEYWORD["required"] + WEATHER_KEYWORD["optional"]:
        vocab = munged(WEATHER, descriptor["name"])
        for sample in descriptor["samples"]:
            bus.emit(Message("register_vocab", {"entity_value": sample, "entity_type": vocab, "lang": "en-US",
                                                "start": sample, "end": vocab}, {"skill_id": WEATHER}))
    bus.emit(Message("register_intent", legacy_weather_intent(), {"skill_id": WEATHER}))


def legacy_weather_intent():
    """WEATHER_KEYWORD as the serialized Adapt intent ovos-workshop 7 emits."""
    def pairs(descriptors):
        return [[munged(WEATHER, d["name"])] * 2 for d in descriptors]
    return {"name": f"{WEATHER}:{WEATHER_KEYWORD['intent_name']}", "requires": pairs(WEATHER_KEYWORD["required"]),
            "at_least_one": [], "optional": pairs(WEATHER_KEYWORD["optional"]), "excludes": []}


class StubLLM(LLMPort):
    """Stands in for LLMClient: scripted tool choice and gate probability."""

    def __init__(self, tool="ignore", args=None, p_yes=0.99, fail=False, invented=False):
        self.tool, self.args, self.p_yes, self.fail = tool, args or {}, p_yes, fail
        self.invented, self.calls = invented, 0  # invented: answer with a tool that wasn't offered

    def route(self, utterance, tools):
        self.calls += 1
        if self.fail:
            raise LLMUnavailable("stub endpoint down")
        assert self.invented or self.tool in {t["function"]["name"] for t in tools}, f"{self.tool} not shortlisted"
        return {"tool": self.tool, "args": self.args, "ms": 1.0}

    def p_addressed(self, utterance):
        return {"p_yes": self.p_yes, "ms": 1.0}


@pytest.fixture(name="bus")
def bus_fixture():
    return FakeBus()


@pytest.fixture(autouse=True)
def no_installed_workshop(monkeypatch):
    """Tests choose their intent API themselves: `intent_api` "auto" must not depend on the stack under test."""
    monkeypatch.setattr("ovos_switchboard.ovos.runtime.installed_workshop_version", lambda: None)


@pytest.fixture(autouse=True)
def isolated_model_cache(tmp_path, monkeypatch):
    """Trained models go to a per-test directory, never the real ~/.cache."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
