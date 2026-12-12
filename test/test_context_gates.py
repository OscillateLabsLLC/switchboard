"""OVOS-CONTEXT-1 §6 / §6.1: an intent that declares requires_context / excludes_context is dispatched only while its
gate is open in the session's intent_context, whichever step picked it (issue #33)."""
import pytest
from ovos_bus_client.message import Message

from conftest import HA, WEATHER, WEATHER_KEYWORD, StubLLM, legacy_weather_intent, register_all, register_all_legacy
from ovos_switchboard.core.gates import ContextGates, intent_context_of
from ovos_switchboard.core.tools import short_skill
from ovos_switchboard.core.verdict import Outcome, Verdict
from ovos_switchboard.ovos.runtime import Settings, SwitchboardRuntime
from ovos_switchboard.ovos.steps import ClassifierStep, DeciderStep, ExactStep, LLMStep, PrefixStep
from test_steps import LLM_CONFIG, ScriptedStage, records


WIKI = "ovos-skill-wikipedia.openvoiceos"
WIKI_MORE = f"{WIKI}:wiki_more"
QUIZ = "ovos-skill-quiz.openvoiceos"
QUIZ_START = f"{QUIZ}:start_quiz"
PREV_ARTICLE = {"key": "prev_wiki_article", "scope": "shared"}
LIVE = {"value": "Ada Lovelace"}


def register_gated(bus):
    """Wikipedia's real declaration, and a quiz that must not restart while one is running (private scope)."""
    bus.emit(Message("ovos.intent.register.template",
                     {"skill_id": WIKI, "intent_name": "wiki_more", "lang": "en-us",
                      "samples": ["tell me more", "more about that"], "requires_context": [PREV_ARTICLE]}))
    bus.emit(Message("ovos.intent.register.template",
                     {"skill_id": QUIZ, "intent_name": "start_quiz", "lang": "en-us",
                      "samples": ["start a quiz", "quiz me"],
                      "excludes_context": [{"key": "quiz_active", "scope": "private"}]}))


def message(intent_context=None):
    session = {"session_id": "default"}
    if intent_context is not None:
        session["intent_context"] = intent_context
    return Message("recognizer_loop:utterance", {}, {"session": session})


def match(step, utterance, intent_context=None):
    return step.match([utterance], "en-us", message(intent_context))


@pytest.fixture(name="runtime")
def runtime_fixture(bus, tmp_path):
    rt = SwitchboardRuntime(bus, Settings(mode="active", retrain_debounce_s=3600,
                                          decision_log_path=str(tmp_path / "decisions.jsonl")), start=False)
    register_all(bus)
    register_gated(bus)
    yield rt
    rt.shutdown()


def test_exact_cold_session_does_not_match_a_follow_up(runtime):
    exact = ExactStep(runtime.bus, {}, runtime=runtime)
    runtime.rebuild()
    assert match(exact, "tell me more") is None
    assert match(exact, "tell me more", {}) is None


def test_exact_matches_the_follow_up_while_its_shared_context_is_live(runtime):
    exact = ExactStep(runtime.bus, {}, runtime=runtime)
    runtime.rebuild()
    assert match(exact, "tell me more", {"prev_wiki_article": LIVE}).match_type == WIKI_MORE


def test_an_expired_or_privately_scoped_entry_does_not_open_a_shared_gate(runtime):
    exact = ExactStep(runtime.bus, {}, runtime=runtime)
    runtime.rebuild()
    assert match(exact, "tell me more", {"prev_wiki_article": {"value": "x", "turns_remaining": 0}}) is None
    assert match(exact, "tell me more", {f"{WIKI}:prev_wiki_article": LIVE}) is None


def test_llm_cold_session_does_not_match_a_follow_up(runtime):
    llm = LLMStep(runtime.bus, LLM_CONFIG, runtime=runtime)
    runtime.rebuild()
    runtime.stage("llm").llm = StubLLM(f"{short_skill(WIKI)}__wiki_more")
    assert match(llm, "tell me more") is None


def test_llm_matches_the_follow_up_while_its_shared_context_is_live(runtime):
    llm = LLMStep(runtime.bus, LLM_CONFIG, runtime=runtime)
    runtime.rebuild()
    runtime.stage("llm").llm = StubLLM(f"{short_skill(WIKI)}__wiki_more")
    assert match(llm, "tell me more", {"prev_wiki_article": LIVE}).match_type == WIKI_MORE


def test_a_live_excluded_key_blocks_the_intent(runtime):
    exact = ExactStep(runtime.bus, {}, runtime=runtime)
    runtime.rebuild()
    assert match(exact, "start a quiz").match_type == QUIZ_START
    assert match(exact, "start a quiz", {f"{QUIZ}:quiz_active": LIVE}) is None
    assert match(exact, "start a quiz", {"quiz_active": LIVE}).match_type == QUIZ_START, "private, not shared"


def test_ungated_intents_are_unaffected(runtime):
    exact = ExactStep(runtime.bus, {}, runtime=runtime)
    runtime.rebuild()
    assert match(exact, "turn on the desk lamp").match_type == f"{HA}:turn.on"


STEPS = [(ExactStep, {}), (PrefixStep, {}), (ClassifierStep, {}), (LLMStep, LLM_CONFIG), (DeciderStep, {})]


@pytest.mark.parametrize("step_class, config", STEPS, ids=[s.name for s, _ in STEPS])
def test_every_dispatching_step_honours_the_gate(runtime, monkeypatch, step_class, config):
    from test_decider import StubDecider
    monkeypatch.setattr("ovos_switchboard.adapters.decider_model.TasksourceDecider", lambda spec: StubDecider("x"))
    with monkeypatch.context() as m:
        m.setattr("importlib.util.find_spec", lambda name: True)  # the "decider" extra, simulated
        step = step_class(runtime.bus, config, runtime=runtime)
    runtime.rebuild()
    runtime.stages[step.name] = ScriptedStage(Verdict(step.name, Outcome.DISPATCH, "wiki.more", WIKI_MORE))
    assert match(step, "tell me more") is None
    assert match(step, "tell me more", {"prev_wiki_article": LIVE}).match_type == WIKI_MORE


def test_a_closed_gate_passes_on_instead_of_holding_a_high_risk_intent(runtime):
    """Gating comes first: an intent that cannot run now is no candidate, so nothing is held for confirmation."""
    exact = ExactStep(runtime.bus, {}, runtime=runtime)
    runtime.rebuild()
    runtime.schema.risk = lambda intent: "high"
    msg = message()
    assert exact.match(["tell me more"], "en-us", msg) is None
    assert not runtime.record(msg, "tell me more").held


def test_keyword_intents_keep_their_gate(runtime):
    runtime.bus.emit(Message("ovos.intent.register.keyword",
                             {"skill_id": WIKI, "intent_name": "wiki_more_kw", "lang": "en-us",
                              "required": [{"name": "More", "samples": ["more"]}],
                              "requires_context": [PREV_ARTICLE]}))
    classifier = ClassifierStep(runtime.bus, {}, runtime=runtime)
    runtime.rebuild()
    runtime.stages["classifier"] = ScriptedStage(Verdict("classifier", Outcome.DISPATCH, "x", f"{WIKI}:wiki_more_kw"))
    assert match(classifier, "more") is None


def test_legacy_registrations_keep_their_gate(bus, tmp_path):
    rt = SwitchboardRuntime(bus, Settings(mode="active", retrain_debounce_s=3600, intent_api="legacy",
                                          decision_log_path=str(tmp_path / "decisions.jsonl")), start=False)
    register_all_legacy(bus)
    bus.emit(Message("padatious:register_intent",
                     {"name": f"{WIKI}:wiki_more.intent", "samples": ["tell me more"], "lang": "en-US",
                      "requires_context": [PREV_ARTICLE]}, {"skill_id": WIKI}))
    exact = ExactStep(bus, {}, runtime=rt)
    rt.rebuild()
    assert match(exact, "tell me more") is None
    assert match(exact, "tell me more", {"prev_wiki_article": LIVE}).match_type == f"{WIKI_MORE}.intent"
    rt.shutdown()


def test_shadow_mode_logs_a_closed_gate_as_a_pass(runtime, tmp_path):
    exact = ExactStep(runtime.bus, {"mode": "shadow"}, runtime=runtime)
    runtime.rebuild()
    msg = message()
    assert exact.match(["tell me more"], "en-us", msg) is None
    row = records(tmp_path)[-1]
    assert (row["outcome"], row["reason"], row["gated"]) == ("pass", "context gate closed", WIKI_MORE)
    assert not runtime.record(msg, "tell me more").settled_by, "a closed gate settles nothing"


def test_a_malformed_session_carrier_reads_as_no_context():
    assert intent_context_of(None) == {}
    assert intent_context_of({"session_id": "default", "intent_context": ["prev_wiki_article"]}) == {}
    assert intent_context_of({"intent_context": {"prev_wiki_article": LIVE}}) == {"prev_wiki_article": LIVE}


def test_a_closed_gate_keeps_what_the_stage_decided_for_the_record():
    gates = ContextGates({WIKI: [{"intent_name": "wiki_more", "requires_context": [PREV_ARTICLE]}]})
    verdict = Verdict("llm", Outcome.DISPATCH, "wiki.more", WIKI_MORE, {"q": "x"}, {"topic": "x"},
                      details={"llm_tool": "wiki__wiki_more"})
    gated = gates.apply(verdict, {})
    assert (gated.stage, gated.outcome, gated.intent, gated.slots, gated.reason) == (
        "llm", Outcome.PASS, "wiki.more", {"topic": "x"}, "context gate closed")
    assert gated.details == {"llm_tool": "wiki__wiki_more", "gated": WIKI_MORE}
    assert gates.apply(verdict, {"prev_wiki_article": LIVE}) is verdict


def test_legacy_keyword_intents_keep_their_gate(bus, tmp_path):
    rt = SwitchboardRuntime(bus, Settings(mode="active", retrain_debounce_s=3600, intent_api="legacy",
                                          decision_log_path=str(tmp_path / "decisions.jsonl")), start=False)
    register_all_legacy(bus)
    bus.emit(Message("register_intent", {**legacy_weather_intent(), "excludes_context": ["mid_forecast"]},
                     {"skill_id": WEATHER}))
    ExactStep(bus, {}, runtime=rt)  # a runtime builds (gates included) only for the steps it serves
    rt.rebuild()
    label = f"{WEATHER}:{WEATHER_KEYWORD['intent_name']}"
    assert not rt.gates.is_open(label, {f"{WEATHER}:mid_forecast": LIVE})
    assert rt.gates.is_open(label, {})
    rt.shutdown()
