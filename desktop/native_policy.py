"""Dedicated-host policy only; model selection remains the caller's pinned VoicePlan."""


class PinnedVoiceRuns:
    def _create_agent(self, *args, **kwargs):
        # Use the native adapter's existing fail-closed lock path. Never change a
        # global Hermes configuration or allow an implicit fallback behind a pinned role.
        if kwargs.get("requested_model") and kwargs.get("requested_provider"):
            kwargs["confirmed_runtime_lock"] = True
        return super()._create_agent(*args, **kwargs)


class NoGatewayStatus:
    """The API-only host is not the profile's gateway: never write its runtime status.

    APIServerAdapter publishes connected/heartbeat/disconnected/fatal records into
    ``$HERMES_HOME/gateway_state.json``. That file belongs to the profile's real gateway;
    a host writing it shows up there as a live gateway that `hermes update` can't classify.
    """

    def _write_runtime_status_safe(self, context, **kwargs):
        return None
