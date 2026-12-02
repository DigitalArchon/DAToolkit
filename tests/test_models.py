"""Model capabilities (vision, reasoning), generation settings, the vision helper, and retry."""

import asyncio
import base64
from io import BytesIO

import httpx
import pytest
from PIL import Image

from datoolkit.config import Provider
from datoolkit.engine import UserError
from datoolkit.llm import capabilities, params
from datoolkit.llm.private_mode import shape_body

from test_engine import env, sse, wait_turn  # noqa: F401

DETAILED = [
    {"id": "moonshotai/kimi-k3", "capabilities": {"vision": True, "reasoning": True, "tool_calling": True},
     "reasoning_efforts": ["low", "high", "max"], "context_length": 1048576, "max_output_tokens": None},
    {"id": "TEE/kimi-k3", "capabilities": {"vision": True, "reasoning": True}, "reasoning_efforts": ["low", "high", "max"]},
    {"id": "z-ai/glm-5.3", "capabilities": {"vision": False, "reasoning": True}, "reasoning_efforts": ["low", "high", "max"]},
    {"id": "anthropic/claude-opus-5.5", "capabilities": {"vision": True, "reasoning": True},
     "reasoning_efforts": ["low", "medium", "high", "xhigh", "max"], "max_output_tokens": 128000},
]


def _png() -> str:
    buf = BytesIO()
    Image.new("RGB", (20, 10), (255, 255, 255)).save(buf, "PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


# ---------------------------------------------------------------- capabilities & params

def test_private_models_borrow_their_public_twins_capabilities():
    caps = capabilities.parse(DETAILED)
    assert capabilities.lookup(caps, "private/kimi-k3")["vision"] is True
    assert capabilities.lookup(caps, "private/glm-5-3")["vision"] is False         # 5-3 matches 5.3
    assert capabilities.lookup(caps, "private/glm-5-3")["efforts"] == ["low", "high", "max"]
    assert capabilities.lookup(caps, "some/unknown") is None


def test_generation_settings_validate_and_shape_per_model():
    assert params.validate({"temperature": "0.3", "top_p": "", "max_tokens": "4000", "reasoning_effort": "low"}) == \
        {"temperature": 0.3, "max_tokens": 4000, "reasoning_effort": "low"}
    for bad in ({"temperature": 3}, {"reasoning_effort": "turbo"}, {"seed": "x"}):
        with pytest.raises(ValueError):
            params.validate(bad)
    assert params.nearest_effort("medium", ["low", "high", "max"]) == "high"    # tie: the higher one
    assert params.nearest_effort("xhigh", ["low", "high", "max"]) == "max"
    kimi = capabilities.lookup(capabilities.parse(DETAILED), "private/kimi-k3")
    assert params.for_model({"temperature": 0.3, "reasoning_effort": "medium"}, kimi) == {"temperature": 0.3, "reasoning_effort": "high"}
    # unknown capabilities: sampling only, never an effort a model might reject
    assert params.for_model({"temperature": 0.3, "reasoning_effort": "low"}, None) == {"temperature": 0.3}
    opus = capabilities.lookup(capabilities.parse(DETAILED), "anthropic/claude-opus-5.5")
    assert params.for_model({"max_tokens": 500000}, opus) == {"max_tokens": 128000}


def test_the_nearest_effort_never_turns_reasoning_off_and_refusals_name_what_a_model_takes():
    # ties go to the higher level (until Dec 2026 the cheaper), and never to "none": low on a
    # model listing none, high and max (NanoGPT's deepseek/deepseek-v4-pro) went as none
    assert params.nearest_effort("low", ["none", "high", "max"]) == "high"
    assert params.nearest_effort("medium", ["none", "low", "high"]) == "high"
    assert params.nearest_effort("low", ["none", "medium"]) == "medium"
    assert params.nearest_effort("minimal", ["none", "low", "high"]) == "low"
    assert params.nearest_effort("none", ["none", "low"]) == "none"
    assert params.nearest_effort("medium", ["none"]) == "medium"          # nothing else listed: as asked
    kimi = ('Private Mode request failed (HTTP 400): {"error":{"message":"Kimi K3 supports thinking_effort values: '
            'low, high, max (parameter=thinking_effort, value=medium)"}}')
    deepseek = "DeepSeek V4.1 reasoning_effort must be low, high, xhigh, max, or an integer within [1, 100]"
    assert params.efforts_named(kimi, "medium") == ("low", "high", "max")
    assert params.efforts_named(deepseek, "medium") == ("low", "high", "xhigh", "max")
    assert params.efforts_named("HTTP 400: max_tokens is too high", "low") == ()
    assert params.efforts_named("reasoning effort is too high for this model", "max") == ()
    assert params.effort_unsupported("Unsupported parameter: 'reasoning_effort' is not supported with this model.")
    assert not params.effort_unsupported("reasoning_effort must be low, high, xhigh, max")


PRIVATE_TWIN = [{"id": "TEE/deepseek-v4.1-flash", "capabilities": {"vision": True, "reasoning": True},
                 "reasoning_efforts": ["none", "low", "medium", "high", "max"]}]


async def test_a_private_model_is_sent_the_level_as_chosen_for_its_shaper(env):  # noqa: F811
    """Every private model was held to low, high and max, the nearest and cheaper: "none" and the default
    "medium" both went as low. The level goes as chosen and private_mode.shape_body puts it where the family
    reads it (private DeepSeek V4.1 Flash refused medium at the top level: it is sent in its template now)."""
    engine, _, _ = env
    engine._caps["Fake"] = capabilities.parse(PRIVATE_TWIN)
    prov = engine.cfg.provider("Fake")
    for effort in ("none", "minimal", "low", "medium", "high", "xhigh", "max"):
        engine.cfg.settings.generation = {"reasoning_effort": effort}
        assert engine._params(prov, "private/deepseek-v4-1-flash")["reasoning_effort"] == effort
        assert engine._params(prov, "private/glm-5-3")["reasoning_effort"] == effort      # capabilities not known
    engine.cfg.settings.generation = {"reasoning_effort": "medium"}
    assert engine._params(prov, "TEE/deepseek-v4.1-flash")["reasoning_effort"] == "medium"   # its listing holds there
    engine._caps["Fake"] = capabilities.parse([{**PRIVATE_TWIN[0], "id": "TEE/gemma4-31b", "capabilities": {}}])
    assert "reasoning_effort" not in engine._params(prov, "private/gemma4-31b")             # a model that doesn't reason
    engine.cfg.settings.generation = {}
    assert "reasoning_effort" not in engine._params(prov, "private/glm-5-3")                  # "model default"


async def test_a_model_that_refuses_an_effort_and_names_those_it_takes_is_sent_the_nearest(env):  # noqa: F811
    engine, fake, _ = env
    model = "deepseek/deepseek-v4.1-flash"
    engine._caps["Fake"] = capabilities.parse([{**PRIVATE_TWIN[0], "id": model}])
    engine.new_case("e", "open")
    engine.select_model("Fake", model)
    engine.cfg.settings.generation = {"temperature": 0.3, "reasoning_effort": "medium"}
    fake.refuse[model] = "reasoning_effort=medium"
    fake.refusal[model] = "DeepSeek V4.1 reasoning_effort must be low, high, xhigh, max, or an integer within [1, 100]"
    fake.responses += [sse(({"role": "assistant", "content": "Hello."}, "stop")),
                       sse(({"role": "assistant", "content": "Again."}, "stop"))]
    engine.send("hi")
    await wait_turn(engine)
    assert [r.get("reasoning_effort") for r in fake.requests] == ["medium", "high"]     # asked once more
    assert engine.chat[-1]["text"] == "Hello." and not engine._last_turn_error
    assert any("doesn't take the medium reasoning effort (it takes low, high, xhigh, max), so it is sent high"
               in e.get("text", "") for e in engine.chat if e["kind"] == "note")
    engine.send("and now?")
    await wait_turn(engine)
    assert [r.get("reasoning_effort") for r in fake.requests] == ["medium", "high", "high"]   # from then on
    prov = engine.cfg.provider("Fake")
    # a refusal naming only the level sent, or no levels, isn't one to learn from
    assert engine._learn_unsupported(prov, "m", {"reasoning_effort": "low"}, RuntimeError("effort low is too low")) is None
    assert engine._learn_unsupported(prov, "m", {"reasoning_effort": "low"},
                                     RuntimeError("reasoning_effort: extra inputs are not permitted")) == "reasoning_effort"
    assert "reasoning_effort" not in engine._params(prov, "m")


class Listing:
    """NanoGPT's detailed model list, out of reach (HTTP 503) while `down`."""

    def __init__(self):
        self.down, self.asked = True, 0

    def handler(self, request):
        self.asked += 1
        if self.down:
            return httpx.Response(503, text="down for maintenance")
        return httpx.Response(200, json={"data": DETAILED})


async def test_a_model_list_that_couldnt_be_read_is_asked_for_again_not_kept(env):  # noqa: F811
    """It was kept, empty, for the session: no effort sent, vision and prices unknown, until the
    model list was refreshed by hand."""
    from datoolkit import creds
    from datoolkit.engine import CAPS_RETRY_SECONDS

    engine, fake, events = env
    listing = Listing()
    engine._caps_http = httpx.AsyncClient(transport=httpx.MockTransport(listing.handler))
    prov = Provider("NanoGPT", "https://nano-gpt.com/api/v1")
    engine.cfg.providers.append(prov)
    creds.set_secret("provider", "NanoGPT", "sk-test")
    assert await engine._load_caps(prov) is False and "NanoGPT" not in engine._caps
    assert any("Could not read model capabilities from NanoGPT" in e.get("text", "") for e in events)
    assert await engine._load_caps(prov) is False and listing.asked == 1      # not again at once
    engine.new_case("l", "open")
    engine.cfg.settings.generation = {"temperature": 0.3, "reasoning_effort": "medium"}
    engine.select_model("NanoGPT", "z-ai/glm-5.3")
    fake.responses += [sse(({"role": "assistant", "content": "one"}, "stop")),
                       sse(({"role": "assistant", "content": "two"}, "stop"))]
    engine.send("hi")
    await wait_turn(engine)
    assert listing.asked == 1 and "reasoning_effort" not in fake.requests[-1]
    listing.down = False
    engine._caps_failed["NanoGPT"] -= CAPS_RETRY_SECONDS + 1                 # half a minute on
    engine.send("again")
    await wait_turn(engine)
    assert listing.asked == 2 and engine.caps_for(prov, "z-ai/glm-5.3")["efforts"] == ["low", "high", "max"]
    assert fake.requests[-1]["reasoning_effort"] == "high"                     # this very request: medium, rounded up
    # a list read once is kept when a later read fails
    listing.down = True
    assert await engine._load_caps(prov) is True and engine.caps_for(prov, "z-ai/glm-5.3")
    await engine._caps_http.aclose()


def test_private_mode_body_carries_settings_and_glm_always_thinks():
    """GLM-5.3 sent thinking false and "none" reasoned at its default, max (live, Dec 2026): it always thinks,
    at low for "none" (tests/test_private_shaping.py has every family and level)."""
    body = shape_body("private/glm-5-3", "glm-5-3", [{"role": "user", "content": "x"}], None, "s",
                      {"temperature": 0.3, "reasoning_effort": "none", "seed": 7})
    assert body["temperature"] == 0.3 and body["seed"] == 7 and body["chat_template_kwargs"] == {"thinking": True}
    assert body["reasoning_effort"] == "low"
    body = shape_body("private/glm-5-3", "glm-5-3", [], None, "s", {"reasoning_effort": "low"})
    assert body["chat_template_kwargs"] == {"thinking": True} and body["reasoning_effort"] == "low"


async def test_requests_carry_the_generation_settings(env):  # noqa: F811
    engine, fake, _ = env
    engine.new_case("g", "open")
    engine.select_model("Fake", "anthropic/claude-opus-5.5")
    engine._caps["Fake"] = capabilities.parse(DETAILED)
    engine.save_settings({"generation": {"temperature": 0.3, "reasoning_effort": "medium", "max_tokens": ""}})
    assert engine.cfg.settings.generation == {"temperature": 0.3, "reasoning_effort": "medium"}
    fake.responses.append(sse(({"role": "assistant", "content": "ok"}, "stop")))
    engine.send("hi")
    await wait_turn(engine)
    req = fake.requests[-1]
    assert req["temperature"] == 0.3 and req["reasoning_effort"] == "medium"
    with pytest.raises(UserError):
        engine.save_settings({"generation": {"temperature": 9}})


# ---------------------------------------------------------------- vision

def _text_model_with_helper(engine):
    """Chat with a text-only model; a second provider's model is the vision helper."""
    engine.cfg.providers[0].vision_overrides = {"text/model": "no", "anthropic/claude-opus-5.5": "yes"}
    engine.new_case("v", "open")
    engine.select_model("Fake", "text/model")


async def test_no_vision_and_no_helper_refuses_images(env):  # noqa: F811
    engine, fake, _ = env
    _text_model_with_helper(engine)
    v = engine.vision_status()
    assert v["mode"] == "none" and "can't read images" in v["why"] and "No vision helper" in v["why"]
    with pytest.raises(UserError, match="Images can't be sent"):
        engine.send("look", images=[_png()])
    engine.cfg.providers[0].vision_overrides.pop("text/model")
    assert "isn't known" in engine.vision_status()["why"]            # unknown is treated as no


async def test_vision_helper_describes_images_once_for_a_text_model(env):  # noqa: F811
    engine, fake, events = env
    _text_model_with_helper(engine)
    engine.save_settings({"vision_model": "Fake|anthropic/claude-opus-5.5"})
    v = engine.vision_status()
    assert v["mode"] == "helper" and v["helper"] == "anthropic/claude-opus-5.5"
    fake.completions.append("Menu: 0) Logout  8) Shell. Prompt: 'Enter an option:'")
    fake.responses.append(sse(({"role": "assistant", "content": "Press 8."}, "stop")))
    engine.send("what is this", images=[_png()])
    await wait_turn(engine)

    helper_req, chat_req = fake.requests[-2], fake.requests[-1]
    assert helper_req["model"] == "anthropic/claude-opus-5.5" and not helper_req.get("stream")
    assert helper_req["messages"][1]["content"][1]["type"] == "image_url"          # the helper sees the image
    user = chat_req["messages"][-1]["content"]
    assert chat_req["model"] == "text/model"
    assert all(p["type"] == "text" for p in user)                                  # the text model never gets it
    assert "8) Shell" in user[1]["text"] and "vision model (anthropic/claude-opus-5.5)" in user[1]["text"]
    assert engine.chat[-2]["image_notes"]["img-1.png"]["model"] == "anthropic/claude-opus-5.5"
    assert any(e["type"] == "delta" and e.get("name") == "describe_image" for e in events)
    # next turn: the description is reused, no second helper request
    n = len(fake.requests)
    fake.responses.append(sse(({"role": "assistant", "content": "ok"}, "stop")))
    engine.send("thanks")
    await wait_turn(engine)
    assert len(fake.requests) == n + 1
    assert "image_described" in (engine.case.dir / "events.jsonl").read_text()
    assert (engine.case.dir / "image-descriptions.json").exists()


async def test_helper_must_be_allowed_by_the_case(env):  # noqa: F811
    engine, fake, _ = env
    engine.cfg.providers.append(Provider("Local", "http://localhost:11434/v1", vision_overrides={"llama": "no"}))
    engine.cfg.settings.vision_model = "Fake|anthropic/claude-opus-5.5"      # a standard-tier helper
    engine.new_case("secret", "sovereign")
    engine.select_model("Local", "llama")
    v = engine.vision_status()
    assert v["mode"] == "none" and "isn't allowed here" in v["why"]


# ---------------------------------------------------------------- retry

async def test_retry_resends_the_stranded_message_with_the_new_model(env):  # noqa: F811
    engine, fake, _ = env
    engine.new_case("r", "open")
    engine.select_model("Fake", "anthropic/claude-opus-5.5")
    assert not engine.can_retry
    engine.send("VPN is down")                     # no reply queued: the request fails
    await wait_turn(engine)
    assert engine.can_retry and engine.snapshot()["can_retry"]
    assert engine.chat[-1]["retry"] is True
    engine.select_model("Fake", "z-ai/glm-5.3")    # the technician switches model
    fake.responses.append(sse(({"role": "assistant", "content": "Let's look."}, "stop")))
    engine.retry()
    await wait_turn(engine)
    req = fake.requests[-1]
    assert req["model"] == "z-ai/glm-5.3"
    users = [m for m in req["messages"] if m["role"] == "user"]
    assert users == [{"role": "user", "content": "VPN is down"}]            # sent once, not twice
    assert engine.chat[-1]["text"] == "Let's look." and not engine.can_retry
    with pytest.raises(UserError, match="nothing to retry"):
        engine.retry()
    assert "Retrying the last message with z-ai/glm-5.3" in [e.get("text") for e in engine.chat if e["kind"] == "note"][-1]


async def test_a_setting_the_route_refuses_is_left_out_and_the_request_resent(env):  # noqa: F811
    engine, fake, _ = env
    engine.new_case("k", "open")
    engine.select_model("Fake", "moonshotai/kimi-k3")
    engine.cfg.settings.generation = {"temperature": 0.3, "top_p": 0.9}
    fake.refuse["moonshotai/kimi-k3"] = "temperature"
    fake.responses.append(sse(({"role": "assistant", "content": "Hello."}, "stop")))
    engine.send("hi")
    await wait_turn(engine)
    assert "temperature" in fake.requests[-2] and "temperature" not in fake.requests[-1]
    assert fake.requests[-1]["top_p"] == 0.9                          # the others are kept
    assert engine.chat[-1]["text"] == "Hello." and not engine._last_turn_error
    assert any("doesn't accept the temperature setting" in e.get("text", "") for e in engine.chat if e["kind"] == "note")
    fake.completions.append("Summary.")                               # remembered for other requests too
    await engine.ticket_summary()
    assert "temperature" not in fake.requests[-1]
    # an error naming no setting the request carried is an ordinary failure, not retried
    prov = engine.cfg.provider("Fake")
    assert engine._learn_unsupported(prov, "m", {"top_p": 0.9}, RuntimeError("does not support top_k")) is None
    assert engine._learn_unsupported(prov, "m", {"top_p": 0.9}, RuntimeError("503 all routes failed")) is None


async def test_retry_after_stop_drops_the_partial_reply(env):  # noqa: F811
    engine, fake, _ = env
    engine.new_case("s", "open")
    engine.select_model("Fake", "anthropic/claude-opus-5.5")
    engine.conv = [{"role": "user", "content": "hello"},
                   {"role": "assistant", "content": "Half an answ\n[response stopped by technician]"}]
    engine._last_turn_error = "stopped"
    assert engine.can_retry
    fake.responses.append(sse(({"role": "assistant", "content": "Full answer."}, "stop")))
    engine.retry()
    await wait_turn(engine)
    assert [m["role"] for m in fake.requests[-1]["messages"]] == ["system", "user"]
    await asyncio.sleep(0)


# ---------------------------------------------------------------- attestation of the vision helper

class _Att:
    def __init__(self, key="k1"):
        self.hpke_key_sha256 = key
        self.summary = "router-0.tinfoil.sh runs the router, measured by AMD SEV-SNP"

    def to_dict(self):
        return {"hpke_key_sha256": self.hpke_key_sha256, "summary": self.summary, "enclave": "router-0.tinfoil.sh"}


def _fake_private_client(engine, fake_api, fail=False):
    """A PrivateModeClient stand-in: attests (or refuses), then answers like the fake API."""
    from datoolkit.llm.private_mode import PrivateModeClient

    class Fake(PrivateModeClient):
        def __init__(self):
            self.calls = []

        async def attest(self, model=""):
            self.calls.append("attest")
            if fail:
                raise RuntimeError("measurement mismatch")
            return _Att()

        async def complete(self, model, messages, params=None):
            self.calls.append("complete")
            return fake_api.completions.pop(0)
    return Fake()


async def test_private_helper_is_attested_before_an_image_is_sealed(env, monkeypatch):  # noqa: F811
    engine, fake, _ = env
    engine.cfg.providers[0].vision_overrides = {"text/model": "no", "private/kimi-k3": "yes"}
    engine.new_case("p", "open")
    engine.select_model("Fake", "text/model")
    helper = _fake_private_client(engine, fake)
    real = engine._client
    monkeypatch.setattr(engine, "_client", lambda prov, model="": helper if model == "private/kimi-k3" else real(prov, model))
    engine.save_settings({"vision_model": "Fake|private/kimi-k3"})
    await asyncio.sleep(0.05)                                  # the background attestation
    assert engine.helper_attestation["status"] == "verified"
    assert engine.snapshot()["helper_attestation"]["model"] == "private/kimi-k3"
    fake.completions.append("A console menu.")
    fake.responses.append(sse(({"role": "assistant", "content": "ok"}, "stop")))
    helper.calls.clear()
    engine.send("look", images=[_png()])
    await wait_turn(engine)
    assert helper.calls == ["attest", "complete"]              # attested, then sealed
    assert "router-0.tinfoil.sh" in engine.chat[-2]["image_notes"]["img-1.png"]["sealed"]


async def test_image_not_sent_to_a_helper_that_fails_attestation(env, monkeypatch):  # noqa: F811
    engine, fake, _ = env
    engine.cfg.providers[0].vision_overrides = {"text/model": "no", "private/kimi-k3": "yes"}
    engine.new_case("f", "open")
    engine.select_model("Fake", "text/model")
    helper = _fake_private_client(engine, fake, fail=True)
    real = engine._client
    monkeypatch.setattr(engine, "_client", lambda prov, model="": helper if model == "private/kimi-k3" else real(prov, model))
    engine.save_settings({"vision_model": "Fake|private/kimi-k3"})
    await asyncio.sleep(0.05)
    assert engine.helper_attestation["status"] == "failed"
    engine.send("look", images=[_png()])
    await wait_turn(engine)
    assert "complete" not in helper.calls                      # nothing sealed to an unproven enclave
    assert "could not be attested" in engine._last_turn_error and engine.can_retry


# ---------------------------------------------------------------- context window

def test_overflow_errors_are_recognised_and_name_the_window():
    o = capabilities.overflow
    assert o("Error code: 400 - {'error': {'message': \"This model's maximum context length is 131072 tokens. "
             "However, your messages resulted in 140000 tokens.\", 'code': 'context_length_exceeded'}}") == (True, 131072)
    assert o("prompt is too long: 210345 tokens > 200000 maximum") == (True, 200000)
    assert o("The input token count (1200000) exceeds the maximum number of tokens allowed (1048576).") == (True, 1048576)
    assert o("the request exceeds the available context size, try increasing it") == (True, None)
    assert o("503 all routes failed") == (False, None)
    # llama.cpp's JSON as the SDK quotes it, Moonshot's wording; rate limits are no overflow
    assert o("Error code: 400 - {'error': {'message': 'the request exceeds the available context size', "
             "'n_prompt_tokens': 9000, 'n_ctx': 8192}}") == (True, 8192)
    assert o("Invalid request: Your request exceeded model token limit: 262144") == (True, 262144)
    assert o("ThrottlingException: Too many tokens, please wait before trying again.") == (False, None)
    assert o("Error code: 429 - Too many input tokens per minute") == (False, None)
    assert o("moonshotai/kimi-k3 does not support temperature on the selected route") == (False, None)


async def test_an_overflow_is_recognised_however_the_openai_library_words_its_error():
    """openai 3.38 and later write only the body's "message" into an error's text ("Error code: 400 - This request is
    too long for the model's context window."), and nothing at all of a body that isn't JSON: the code
    (context_length_exceeded) and a plain-text answer are in its .body alone. A source install takes the latest
    (3.51 on the lab VMs, Nov 14 2026), and saw no overflow as one; the lock's 3.37 wrote the whole body."""
    import openai

    from datoolkit.llm.client import LLMClient

    def answer(request):
        if b"plain" in request.content:
            return httpx.Response(400, text="prompt is too long: 210345 tokens > 200000 maximum")
        return httpx.Response(400, json={"error": {"message": "This request is too long for the model's context window.",
                                                   "code": "context_length_exceeded"}})

    client = LLMClient("https://fake.example/v1", "sk-test", httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    errors = []
    for asked in ("json", "plain"):
        with pytest.raises(openai.APIStatusError) as caught:
            await client.complete("m", [{"role": "user", "content": asked}])
        errors.append(caught.value)
    for error, limit in zip(errors, (None, 200000)):
        message = error.body.get("message") if isinstance(error.body, dict) else None
        # as the openai installed wrote it, and as 3.38 and later write it
        later = type(error)("Error code: 400" + (f" - {message}" if message else ""), response=error.response,
                            body=error.body)
        assert capabilities.overflow(error) == capabilities.overflow(later) == (True, limit), str(error)
    assert capabilities.overflow("Error code: 400") == (False, None)


async def _provider_errors(*answers):
    """The errors the real client raises for each of `answers` (httpx.Response), as the openai installed words
    them, each with its twin as openai 3.38 and later word it: only the body's message in the text."""
    import openai

    from datoolkit.llm.client import LLMClient

    out = []
    for answer in answers:
        client = LLMClient("https://fake.example/v1", "sk-test",
                           httpx.AsyncClient(transport=httpx.MockTransport(lambda r, a=answer: a)))
        with pytest.raises(openai.APIStatusError) as caught:
            await client.complete("m", [{"role": "user", "content": "hi"}])
        error = caught.value
        message = error.body.get("message") if isinstance(error.body, dict) else None
        later = type(error)(f"Error code: {error.status_code}" + (f" - {message}" if message else ""),
                            response=error.response, body=error.body)
        out.append((error, later))
    return out


async def test_an_error_is_shown_with_the_providers_own_words_labelled_short_and_on_one_line():
    """errors.shown_error: whichever openai wrote it, the status, the provider's message, and the rest of what it
    answered labelled as its own, on one line and cut short; 3.37 wrote the whole body in, uncut, and 3.38 and
    later nothing of a body that isn't JSON ("Error code: 400")."""
    from datoolkit.llm.errors import SHOWN_WORDS, shown_error

    (plain, plain_later), (coded, coded_later), (long, long_later) = await _provider_errors(
        httpx.Response(400, text="the upstream said no:\nquota\u2028exceeded for this key"),
        httpx.Response(400, json={"error": {"message": "This request is too long.", "code": "context_length_exceeded"}}),
        httpx.Response(400, text="x" * 70_000))
    assert shown_error(plain) == shown_error(plain_later) == \
        "Error code: 400 (the provider said: the upstream said no: quota exceeded for this key)"
    assert shown_error(coded) == shown_error(coded_later) == \
        'Error code: 400 - This request is too long. (the provider said: {"code": "context_length_exceeded"})'
    assert shown_error(long) == shown_error(long_later) == f"Error code: 400 (the provider said: {'x' * SHOWN_WORDS})"
    assert shown_error(ValueError("not a provider's")) == "not a provider's"


async def test_a_setting_refused_in_words_only_the_body_holds_is_still_recognised(env):  # noqa: F811
    engine, _, _ = env
    engine.new_case("c", "open")
    prov = engine.cfg.provider("Fake")
    params = {"temperature": 0.3, "max_tokens": 4000, "reasoning_effort": "medium"}
    [(error, later)] = await _provider_errors(
        httpx.Response(400, text="moonshotai/kimi-k3 does not support temperature on the selected route"))
    assert engine._learn_unsupported(prov, "kimi", params, error) == "temperature"
    assert engine._learn_unsupported(prov, "kimi-later", params, later) == "temperature"


async def test_a_failed_turn_shows_what_the_provider_answered_whichever_openai_is_installed(env, monkeypatch):  # noqa: F811
    from test_engine_turn_loop import answering
    from test_revise_search import setup

    engine, fake, _ = env
    setup(engine)
    answering(engine, fake, monkeypatch, lambda body: httpx.Response(
        400, text="this key's daily limit is spent\n" + "y" * 5000))
    engine.send("web01 is slow")
    await wait_turn(engine)
    note = engine.chat[-1]["text"]
    assert note.startswith("AI request failed: Error code: 400 (the provider said: this key's daily limit is "
                           "spent y")
    assert len(note) < 400 and "\n" not in note


async def test_a_turn_refused_for_its_key_says_where_the_key_is_changed(env, monkeypatch):  # noqa: F811
    from test_engine_turn_loop import answering
    from test_revise_search import setup

    engine, fake, _ = env
    setup(engine)
    answering(engine, fake, monkeypatch, lambda body: httpx.Response(
        401, json={"error": {"message": "Incorrect API key provided", "code": "invalid_api_key"}}))
    engine.send("web01 is slow")
    await wait_turn(engine)
    note = engine.chat[-1]["text"]
    assert "Incorrect API key provided" in note
    assert note.endswith(f"({engine.cfg.active_provider} refused the API key, or what it allows: check the key in "
                         "Settings → AI providers)")


@pytest.mark.parametrize("error,setting", [
    ("moonshotai/kimi-k3 does not support temperature on the selected route", "temperature"),
    ("Error code: 400 - {'error': {'message': \"Unsupported value: 'temperature' does not support 0.3 with this model. "
     "Only the default (1) value is supported.\", 'param': 'temperature'}}", "temperature"),
    ("Error code: 400 - {'error': {'message': \"Unsupported parameter: 'max_tokens' is not supported with this model. "
     "Use 'max_completion_tokens' instead.\"}}", "max_tokens"),
])
async def test_a_setting_a_route_refuses_is_recognised_however_it_says_so(env, error, setting):  # noqa: F811
    engine, _, _ = env
    engine.new_case("c", "open")
    prov = engine.cfg.provider("Fake")
    params = {"temperature": 0.3, "max_tokens": 4000, "reasoning_effort": "medium"}
    assert engine._learn_unsupported(prov, "gpt-5.5", params, Exception(error)) == setting
    assert setting not in engine._params(prov, "gpt-5.5")
    assert engine._learn_unsupported(prov, "gpt-5.5", params, Exception("503 all routes failed")) is None


async def test_context_limit_comes_from_override_then_provider_then_errors(env):  # noqa: F811
    engine, _, _ = env
    engine.new_case("c", "open")
    engine._caps["Fake"] = capabilities.parse(DETAILED)
    prov = engine.cfg.provider("Fake")
    engine.select_model("Fake", "moonshotai/kimi-k3")
    assert engine.snapshot()["context_limit"] == {"tokens": 1048576, "source": "provider"}
    assert engine.context_view()["limit"]["tokens"] == 1048576
    engine.select_model("Fake", "anthropic/claude-opus-5.5")     # the provider doesn't say
    assert engine.context_limit() is None
    engine.save_provider({"name": "Fake", "base_url": prov.base_url,
                          "context_overrides": {"anthropic/claude-opus-5.5": "200k", "moonshotai/kimi-k3": "32,768"}},
                         original_name="Fake")
    prov = engine.cfg.provider("Fake")
    assert prov.context_overrides == {"anthropic/claude-opus-5.5": 200000, "moonshotai/kimi-k3": 32768}
    assert engine.context_limit() == {"tokens": 200000, "source": "override"}
    assert engine.context_limit(prov, "moonshotai/kimi-k3")["tokens"] == 32768   # beats the provider's figure
    with pytest.raises(UserError, match="number of tokens"):
        engine.save_provider({"name": "Fake", "base_url": prov.base_url, "context_overrides": {"m": "lots"}},
                             original_name="Fake")


async def test_a_request_too_long_for_the_model_says_so_and_points_to_the_context_view(env):  # noqa: F811
    engine, fake, _ = env
    engine.new_case("long", "open")
    engine.select_model("Fake", "anthropic/claude-opus-5.5")
    fake.overflow = "prompt is too long: 210345 tokens > 200000 maximum"
    engine.send("VPN is down")
    await wait_turn(engine)
    note = engine.chat[-1]
    assert note["context"] is True and note["retry"] is True and engine.can_retry
    assert "too long for anthropic/claude-opus-5.5's context window (200,000 tokens)" in note["text"]
    assert "What the AI knows" in note["text"]
    assert engine.context_limit() == {"tokens": 200000, "source": "learned"}     # remembered for the figure
    # write-ups say the same
    with pytest.raises(UserError, match="too long for anthropic/claude-opus-5.5's context window"):
        await engine.ticket_summary()
    # other failures are unchanged
    fake.overflow = None
    engine.retry()
    await wait_turn(engine)                       # no reply queued: an ordinary failure
    assert "context" not in engine.chat[-1] and engine.chat[-1]["retry"] is True


def test_ui_shows_the_window_and_offers_the_context_view_on_overflow():
    from pathlib import Path
    js = (Path(__file__).parent.parent / "src/datoolkit/web/app.js").read_text()
    assert "S.state.context_limit" in js and "e.context && last" in js and "context_overrides" in js


async def test_a_resumed_case_shows_its_last_request_size(env):  # noqa: F811
    import json as _json
    engine, fake, _ = env
    engine.new_case("sized", "open")
    engine.select_model("Fake", "anthropic/claude-opus-5.5")
    chunk = {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "m", "choices": [],
             "usage": {"prompt_tokens": 23000, "completion_tokens": 400, "total_tokens": 23400}}
    fake.responses.append(sse(({"role": "assistant", "content": "Hello."}, "stop"))
                          .replace("data: [DONE]", f"data: {_json.dumps(chunk)}\n\ndata: [DONE]"))
    engine.send("hi")
    await wait_turn(engine)
    assert engine.last_usage["prompt_tokens"] == 23000
    case_id = engine.case.id
    engine.new_case("other", "open")
    assert engine.snapshot()["last_usage"] is None             # a new case starts empty
    engine.open_case(case_id)
    assert engine.snapshot()["last_usage"]["prompt_tokens"] == 23000


# ---------------------------------------------------------------- model-specific instructions

def test_model_notes_match_a_piece_of_the_model_id(monkeypatch):
    from datoolkit.llm import model_prompts
    monkeypatch.setattr(model_prompts, "BUILTIN", [(r"glm", "GLM note"), (r"qwen3\.8", "Qwen note")])
    rules = [{"match": "GLM-5", "text": "mine for glm 5"}, {"match": "kimi", "text": "kimi only"}]
    assert model_prompts.notes_for("z-ai/glm-5.3", rules) == "GLM note\n\nmine for glm 5"
    assert model_prompts.notes_for("private/glm-5-3", rules, builtin=False) == "mine for glm 5"
    assert model_prompts.notes_for("anthropic/claude-opus-5.5", rules) == ""
    assert model_prompts.notes_for("", rules) == ""


def test_model_notes_are_validated():
    from datoolkit.llm import model_prompts
    assert model_prompts.validate([{"match": " glm ", "text": " x "}, {"match": "", "text": ""}]) == [{"match": "glm", "text": "x"}]
    for bad in ([{"match": "glm", "text": ""}], [{"match": "", "text": "x"}], "glm", [{"match": "g", "text": "x" * 5000}],
                [{"match": "g", "text": "x"}] * 31):
        with pytest.raises(ValueError):
            model_prompts.validate(bad)


async def test_model_notes_end_the_static_system_prompt(env, monkeypatch):  # noqa: F811
    from datoolkit.llm import model_prompts
    engine, fake, _ = env
    monkeypatch.setattr(model_prompts, "BUILTIN", [(r"opus", "Built-in for Opus.")])
    engine.new_case("c", "open")
    engine.select_model("Fake", "anthropic/claude-opus-5.5")
    engine.save_settings({"model_prompts": [{"match": "claude", "text": "Queue every command you mention."}]})
    static, _ = engine._prompt_parts()
    assert static.endswith("Built-in for Opus.\n\nQueue every command you mention.")
    assert engine.snapshot()["model_notes"]["active"].startswith("Built-in for Opus.")
    engine.save_settings({"builtin_model_prompts": False})
    static, _ = engine._prompt_parts()
    assert "Built-in for Opus." not in static and static.endswith("Queue every command you mention.")
    with pytest.raises(UserError):
        engine.save_settings({"model_prompts": [{"match": "claude", "text": ""}]})
    engine.save_settings({"model_prompts": []})
    assert "Additional instructions" not in engine._prompt_parts()[0]


def test_tested_models_are_known_under_every_provider_prefix():
    from datoolkit.llm import model_prompts
    for mid in ("anthropic/claude-opus-5.5", "anthropic/claude-sonnet-5.5", "qwen/qwen3.8-max", "moonshotai/kimi-k3",
                "z-ai/glm-5.3", "TEE/glm-5.3", "private/glm-5-3", "moonshotai/kimi-k2.7-code",
                "deepseek/deepseek-v4-pro", "qwen/qwen3.7-plus", "qwen/qwen3.8-27b"):
        assert model_prompts.tested(mid), mid
    assert model_prompts.tested("anthropic/claude-opus-5.5").startswith("Recommended")
    for mid in ("z-ai/glm-5.3-flash", "private/kimi-k3:thinking", "anthropic/claude-opus-5.6", "qwen/qwen3.8", ""):
        assert model_prompts.tested(mid) is None, mid


async def test_the_model_list_says_which_models_the_prompts_were_tested_with(env):  # noqa: F811
    engine, _, _ = env
    tested = {m["id"]: m["tested"] for m in await engine.list_models("Fake")}
    assert tested["anthropic/claude-opus-5.5"].startswith("Recommended")
    assert tested["TEE/glm-5.3"] == tested["private/glm-5-3"] and "built-in note" in tested["TEE/glm-5.3"]
