"""A real skill for the legacy-stack tests: one template intent, one Adapt intent with a regex entity and one with
a one-of group and an excluded vocabulary."""
from ovos_workshop.decorators import intent_handler
from ovos_workshop.intents import IntentBuilder
from ovos_workshop.skills.ovos import OVOSSkill


class LampSkill(OVOSSkill):
    handled = ()

    @intent_handler("turn.on.intent")
    def handle_turn_on(self, message):
        self.handled += (("turn.on", message.data.get("entity")),)

    @intent_handler(IntentBuilder("CurrentWeather").require("WeatherKeyword").optionally("Location")
                    .optionally("City"))
    def handle_weather(self, message):
        self.handled += (("CurrentWeather", message.data.get("Location")),)

    @intent_handler(IntentBuilder("Dim").one_of("Brighter", "Dimmer").exclude("Ceiling"))
    def handle_dim(self, message):
        self.handled += (("Dim", message.data.get("Dimmer")),)
