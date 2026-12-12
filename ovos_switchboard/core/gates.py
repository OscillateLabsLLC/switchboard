"""OVOS-CONTEXT-1 §6 / §6.1 gating: an intent that declares requires_context / excludes_context is a candidate only
while its gate is open in the session's intent_context. Scope and liveness are ovos-spec-tools' `gate_satisfied`, the
helper the other OVOS matchers (Padatious, Adapt, Padacioso, m2v) call, so every matcher agrees."""
from ovos_spec_tools.context import INTENT_CONTEXT_FIELD, gate_satisfied

from ovos_switchboard.core.verdict import Outcome, passed


GATE_FIELDS = ("requires_context", "excludes_context")
CLOSED = "context gate closed"


def gate_fields(payload):
    """The gate declarations of a registration payload, empty ones left out."""
    return {k: payload[k] for k in GATE_FIELDS if payload.get(k)}


def intent_context_of(session):
    """The intent_context map of a serialized session (ovos-core stamps its pruned snapshot there before matching)."""
    ctx = session.get(INTENT_CONTEXT_FIELD) if isinstance(session, dict) else None
    return ctx if isinstance(ctx, dict) else {}


class ContextGates:
    """The gated intents of one registry snapshot: "skill_id:intent_name" -> (requires, excludes)."""

    def __init__(self, definitions=None):
        self.gates = {}
        for skill_id, defs in (definitions or {}).items():
            for d in defs:
                if gate_fields(d):
                    self.gates.setdefault(f"{skill_id}:{d['intent_name']}",
                                          (d.get("requires_context"), d.get("excludes_context")))

    def is_open(self, label, intent_context):
        """Whether `label` may be dispatched now. The private scope belongs to the intent's skill."""
        gate = self.gates.get(label)
        return gate is None or gate_satisfied(intent_context, *gate, owner_id=label.split(":", 1)[0])

    def apply(self, verdict, intent_context):
        """The verdict, or a PASS when it would dispatch an intent whose gate is closed, so later steps may answer."""
        if verdict.outcome is not Outcome.DISPATCH or self.is_open(verdict.label, intent_context):
            return verdict
        return passed(verdict.stage, CLOSED, intent=verdict.intent, slots=verdict.slots,
                      details={**verdict.details, "gated": verdict.label})
