"""Intent source adapter for skills on ovos-workshop before 9 (stable ovos-core 2.x), which do not send INTENT-4.

There, skills announce intents to the matching engines: `padatious:register_intent` for templates, and for Adapt
`register_vocab` (one message per phrase or regex) plus `register_intent` (the serialized intent). This adapter
records them in the IntentRegistry in INTENT-4 shape, so everything after the registry is the same on both stacks.

Two things differ from INTENT-4 and stay inside this adapter:
  - A template handler listens on `skill_id:name.intent`. The registry holds the canonical `name` (what the schema
    maps), and `dispatch_label` gives the topic back.
  - Adapt vocabulary names carry the skill id's letters ("skill_idWeather"). They are stripped, also from regex
    group names, so match data has the keys the skill reads.

ovos-workshop 9 still emits these topics next to the INTENT-4 ones, but leaves out vocabulary that INTENT-4 already
carries: use this adapter instead of the registry's own registration listeners, never with them, and never on
ovos-workshop 9. Nothing here asks ovos-core what is already registered, so the adapter must be listening before
skills load (ovos-core loads pipeline plugins first).
"""
import logging
import re
import threading
from importlib.metadata import PackageNotFoundError, version

from ovos_switchboard.adapters.bus_registry import skill_of
from ovos_switchboard.core.device import vkey
from ovos_switchboard.core.gates import gate_fields


LOG = logging.getLogger(__name__)
INTENT_APIS = ("auto", "intent4", "legacy")
INTENT_API_WORKSHOP_MAJOR = 9  # first ovos-workshop whose skills send ovos.intent.register.*
INTENT_FILE_SUFFIX = ".intent"
REGEX_GROUP = re.compile(r"\(\?P<(\w+)>")
LOADED_SKILLS_REQUEST, LOADED_SKILLS_REPLY = "skillmanager.list", "mycroft.skills.list"


def installed_version(package):
    """The release of `package` in this environment, or None. Pipeline plugins run inside ovos-core's process."""
    try:
        return version(package)
    except PackageNotFoundError:
        return None


def installed_core_version():
    """The installed ovos-core release, or None."""
    return installed_version("ovos-core")


def installed_workshop_version():
    """The installed ovos-workshop release, or None."""
    return installed_version("ovos-workshop")


def workshop_lacks_intent_api(workshop_version):
    """Whether skills on that ovos-workshop release send only the legacy topics. No release (None) counts as
    current."""
    major = re.match(r"\d+", workshop_version or "")
    return bool(major) and int(major.group()) < INTENT_API_WORKSHOP_MAJOR


def uses_legacy_topics(intent_api, workshop_version):
    """Whether the `intent_api` setting means the legacy topics, given the installed ovos-workshop."""
    return intent_api == "legacy" or (intent_api == "auto" and workshop_lacks_intent_api(workshop_version))


def to_alnum(skill_id):
    """The prefix ovos-workshop puts on a skill's Adapt vocabulary names (ovos_workshop.intents.to_alnum)."""
    return "".join(c if c.isalnum() else "_" for c in str(skill_id))


def loaded_skills(bus, timeout_s):
    """The skill ids ovos-core's skill manager has loaded, or None when it does not answer. Its reply also lists
    the skills that failed to load or were deactivated, with "active" False."""
    from ovos_bus_client.message import Message
    reply = bus.wait_for_response(Message(LOADED_SKILLS_REQUEST), LOADED_SKILLS_REPLY, timeout=timeout_s)
    if not reply:
        return None
    return {skill_id for skill_id, state in reply.data.items() if isinstance(state, dict) and state.get("active")}


class LegacyIntentSource:
    """Feeds an IntentRegistry from the Adapt and Padatious registration topics."""
    def __init__(self, bus, registry, default_lang="en-us"):
        self.bus, self.registry, self.default_lang = bus, registry, default_lang
        self.lock = threading.RLock()
        # vkey(prefixed vocabulary name) -> {lang: {phrase or regex: the skill that registered it}}, in the order
        # registered. vkey, because a .voc file registers as "...Helloworldkeyword" and the intent names it
        # "...HelloWorldKeyword".
        self.vocab = {}
        self.parsers = {}  # (skill_id, intent_name) -> the serialized Adapt intent
        self.topics = {}   # canonical label -> the topic the skill's handler listens on, where they differ
        for topic, handler in self.handlers.items():
            bus.on(topic, handler)

    @property
    def handlers(self):
        """The registration topics this adapter listens to."""
        return {
            "padatious:register_intent": self._on_template,
            "register_vocab": self._on_vocab,
            "register_intent": self._on_keyword_intent,
            "detach_intent": self._on_detach_intent,
            "detach_skill": self._on_detach_skill,
        }

    def shutdown(self):
        """Stop listening to registration topics."""
        for topic, handler in self.handlers.items():
            self.bus.remove(topic, handler)

    def dispatch_label(self, label):
        """The bus topic that reaches the handler of the intent the router calls `label`."""
        return self.topics.get(label, label)

    def _on_template(self, message):
        skill_id, _, topic_name = (message.data.get("name") or "").rpartition(":")
        skill_id, samples = skill_id or skill_of(message), message.data.get("samples")
        if not (skill_id and topic_name and samples):
            return
        name, lang = topic_name.removesuffix(INTENT_FILE_SUFFIX), message.data.get("lang") or self.default_lang
        if name != topic_name:
            self.topics[f"{skill_id}:{name}"] = f"{skill_id}:{topic_name}"
        self.registry.add(skill_id, name, lang, "template",
                          {"skill_id": skill_id, "intent_name": name, "lang": lang, "samples": list(samples),
                           **gate_fields(message.data)})

    def _on_vocab(self, message):
        data, lang = message.data, message.data.get("lang") or self.default_lang
        entries = ({vkey(name): data["regex"] for name in REGEX_GROUP.findall(data["regex"])} if data.get("regex")
                   else {vkey(data.get("entity_type") or ""): data.get("entity_value")})
        with self.lock:
            for name, sample in entries.items():
                if name and sample:
                    self.vocab.setdefault(name, {}).setdefault(lang, {})[sample] = skill_of(message)
            waiting = [key for key, parser in self.parsers.items() if entries.keys() & vocab_keys(parser, key[0])]
        for key in waiting:
            self._register(key)

    def _on_keyword_intent(self, message):
        skill_id, _, name = (message.data.get("name") or "").rpartition(":")
        skill_id = skill_id or skill_of(message)
        if not (skill_id and name):
            return
        field = malformed_field(message.data)
        if field:  # every later register_vocab reads every stored intent: a bad one would stop them all
            LOG.warning("ignoring the Adapt intent %s:%s: its '%s' is malformed", skill_id, name, field)
            return
        with self.lock:
            self.parsers[(skill_id, name)] = dict(message.data)
        self._register((skill_id, name))

    def _register(self, key):
        """(Re)register a keyword intent in every language that has samples for all its vocabulary: without one
        the intent would be weaker than the skill declared (the rule ovos-workshop 9 applies for INTENT-4)."""
        skill_id, name = key
        with self.lock:
            parser = self.parsers.get(key)
            if parser is None:
                return
            payloads = {lang: self._keyword_payload(skill_id, name, lang, parser)
                        for lang in self._complete_langs(vocab_keys(parser, skill_id))}
        for lang, payload in payloads.items():
            self.registry.add(skill_id, name, lang, "keyword", payload)

    def _complete_langs(self, names):
        """The languages that have samples for every vocabulary key in `names`."""
        langs = {lang for n in names for lang in self.vocab.get(n, {})}
        return [lang for lang in langs if all(self.vocab.get(n, {}).get(lang) for n in names)]

    def unrouted(self):
        """{"skill_id:intent_name": [vocabulary names without samples]} for the keyword intents that no language
        completes. Meaningful once skills have loaded: vocabulary may arrive after its intent."""
        with self.lock:
            return {f"{skill_id}:{name}": sorted(n.removeprefix(to_alnum(skill_id))
                                                 for n in vocab_names(parser, skill_id) if not self.vocab.get(vkey(n)))
                    for (skill_id, name), parser in self.parsers.items()
                    if not self._complete_langs(vocab_keys(parser, skill_id))}

    def _keyword_payload(self, skill_id, name, lang, parser):
        prefix = to_alnum(skill_id)

        def descriptor(vocab_name):
            samples = [s.replace(f"(?P<{prefix}", "(?P<") for s in self.vocab[vkey(vocab_name)][lang]]
            return {"name": vocab_name.removeprefix(prefix), "samples": samples}

        return {"skill_id": skill_id, "intent_name": name, "lang": lang,
                "required": [descriptor(n) for n, *_ in parser.get("requires") or []],
                "optional": [descriptor(n) for n, *_ in parser.get("optional") or []],
                "one_of": [[descriptor(n) for n in group] for group in parser.get("at_least_one") or []],
                "excluded": [descriptor(n) for n in sorted(excluded_names(parser, skill_id))],
                **gate_fields(parser)}

    def _on_detach_intent(self, message):
        skill_id, _, topic_name = (message.data.get("intent_name") or "").rpartition(":")
        skill_id = skill_id or skill_of(message)
        if not (skill_id and topic_name):
            return
        name = topic_name.removesuffix(INTENT_FILE_SUFFIX)
        with self.lock:
            self.parsers.pop((skill_id, name), None)
            self.topics.pop(f"{skill_id}:{name}", None)
        self.registry.remove(skill_id, name)

    def _on_detach_skill(self, message):
        skill_id = skill_of(message)
        if not skill_id:
            return
        try:
            with self.lock:
                for label in [label for label in self.topics if label.startswith(f"{skill_id}:")]:
                    del self.topics[label]
                parsers = [self.parsers.pop(key) for key in [k for k in self.parsers if k[0] == skill_id]]
                # A reloaded skill registers its vocabulary again. What its intents name goes too: a
                # register_vocab without a skill id in its context has no owner.
                self.vocab = without_samples_of(self.vocab, skill_id)
                for name in set().union(*(vocab_keys(p, skill_id) for p in parsers)):
                    self.vocab.pop(name, None)
        finally:
            self.registry.remove(skill_id)


def without_samples_of(vocab, skill_id):
    """The vocabulary table without what `skill_id` registered, and without the names and languages that empties."""
    kept = {name: {lang: {sample: owner for sample, owner in samples.items() if owner != skill_id}
                   for lang, samples in langs.items()} for name, langs in vocab.items()}
    return {name: {lang: samples for lang, samples in langs.items() if samples}
            for name, langs in kept.items() if any(langs.values())}


def malformed_field(parser):
    """The first field of a serialized Adapt intent that is not the shape Adapt serializes, or None."""
    def names(value):
        return isinstance(value, (list, tuple)) and all(isinstance(n, str) and n for n in value)

    def name_pairs(value):  # [[name, attribute], ...]: only the name is read
        return isinstance(value, (list, tuple)) and all(
            isinstance(pair, (list, tuple)) and pair and names(pair[:1]) for pair in value)

    def name_groups(value):
        return isinstance(value, (list, tuple)) and all(names(group) for group in value)

    shapes = {"requires": name_pairs, "optional": name_pairs, "at_least_one": name_groups, "excludes": names}
    return next((field for field, well_formed in shapes.items() if not well_formed(parser.get(field) or [])), None)


def excluded_names(parser, skill_id):
    """The vocabulary names a serialized Adapt intent excludes, as registered: ovos-workshop 7 prefixes every
    name with the skill id's letters except these."""
    prefix = to_alnum(skill_id)
    return {n if n.startswith(prefix) else prefix + n for n in parser.get("excludes") or []}


def vocab_names(parser, skill_id):
    """Every vocabulary name a serialized Adapt intent refers to, as registered."""
    return ({n for n, *_ in [*(parser.get("requires") or []), *(parser.get("optional") or [])]}
            | {n for group in parser.get("at_least_one") or [] for n in group}
            | excluded_names(parser, skill_id))


def vocab_keys(parser, skill_id):
    """The vocabulary table key of every name a serialized Adapt intent refers to."""
    return {vkey(n) for n in vocab_names(parser, skill_id)}
