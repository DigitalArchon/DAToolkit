"""How much each private model reasons: the body Tinfoil's router is sent for each model family and
each level the technician may choose, as NanoGPT's proxy shapes it and by SealedLore's rules
(llm/private_mode.py shape_body), and the engine's side of it (the level as chosen, and the reply's
own reasoning kept for the models given it back)."""

import asyncio
import json

import pytest

from datoolkit.llm import private_mode as _private_mode
from datoolkit.llm.private_mode import KIMI_MAX_TOKENS, KIMI_MAX_TOKENS_AT_MAX, shape_body

from test_engine import env  # noqa: F401
from test_private_mode import LISTED, Relay, chunk

LEVELS = [None, "none", "minimal", "low", "medium", "high", "xhigh", "max"]
SAMPLING = {"temperature": 0.3, "top_p": 0.9, "frequency_penalty": 0.1, "presence_penalty": 0.1, "seed": 7}


def shaped(model: str, upstream: str, effort: str | None, messages=None, **params) -> dict:
    params = {**SAMPLING, **params, **({"reasoning_effort": effort} if effort is not None else {})}
    return shape_body(model, upstream, messages or [{"role": "user", "content": "x"}], None, "s", params)


# ------------------------------------------------------------------ per family and level

GLM = {None: None, "none": "low", "minimal": "low", "low": "low", "medium": "high", "high": "high",
       "xhigh": "max", "max": "max"}


@pytest.mark.parametrize("effort", LEVELS)
def test_glm_always_reasons_at_the_level_asked_and_the_least_for_none(effort):
    """GLM-5.x can't be kept from reasoning (thinking false was ignored, live): thinking always on, the level at
    the top level, low for "none" (sent as it was, it reasoned at its default, max), never more than asked."""
    body = shaped("private/glm-5-3", "glm-5-3", effort)
    assert body["chat_template_kwargs"] == {"thinking": True}
    assert body.get("reasoning_effort") == GLM[effort]
    assert body["temperature"] == 0.3                           # its sampling is the technician's


@pytest.mark.parametrize("effort", LEVELS)
@pytest.mark.parametrize("upstream", ["kimi-k3", "kimi-k3-1-pro"])
def test_kimi_reasons_at_the_level_asked_with_its_own_sampling_and_the_proxys_allowance(upstream, effort):
    body = shaped(f"private/{upstream}", upstream, effort, n=2, logit_bias={"1": 1})
    assert body.get("reasoning_effort") == GLM[effort]
    assert "chat_template_kwargs" not in body
    for field in ("temperature", "top_p", "frequency_penalty", "presence_penalty", "n", "logit_bias"):
        assert field not in body, field
    assert body["seed"] == 7
    # 65,536 at max, and sent no level (its own default is max, as the proxy takes it); 16,384 otherwise
    assert body["max_tokens"] == (KIMI_MAX_TOKENS_AT_MAX if GLM[effort] in (None, "max") else KIMI_MAX_TOKENS)
    assert shaped(f"private/{upstream}", upstream, effort, max_tokens=900)["max_tokens"] == 900


DEEPSEEK = {None: {"thinking": False}, "none": {"thinking": False},
            "minimal": {"thinking": True, "reasoning_effort": "low"}, "low": {"thinking": True, "reasoning_effort": "low"},
            "medium": {"thinking": True, "reasoning_effort": "high"}, "high": {"thinking": True, "reasoning_effort": "xhigh"},
            "xhigh": {"thinking": True, "reasoning_effort": "xhigh"}, "max": {"thinking": True, "reasoning_effort": "xhigh"}}


@pytest.mark.parametrize("effort", LEVELS)
def test_deepseek_thinks_in_its_template_only_when_reasoning_is_asked(effort):
    """Its template doesn't think by default, and a top-level level alone left it so: thinking and its level go
    in the template, and nothing about it at the top level."""
    body = shaped("private/deepseek-v4-1-flash", "deepseek-v4-1-flash", effort)
    assert body["chat_template_kwargs"] == DEEPSEEK[effort]
    assert "reasoning_effort" not in body and "thinking" not in body


DEEPSEEK_1214 = {**DEEPSEEK, "high": {"thinking": True, "reasoning_effort": "high"},
                 "max": {"thinking": True, "reasoning_effort": "max"}}


@pytest.mark.parametrize("effort", LEVELS)
def test_deepseek_v4_1_flash_1214_takes_high_and_max_as_given(effort):
    """Proxy 0.2.35's rule for that upstream exactly (normalizeDeepSeekV4ReasoningEffort): high and max go
    as given; low, medium and xhigh as for the other DeepSeek models; thinking as for them."""
    body = shaped("private/deepseek-v4-1-flash-1214", "deepseek-v4-1-flash-1214", effort)
    assert body["chat_template_kwargs"] == DEEPSEEK_1214[effort]
    assert "reasoning_effort" not in body and "thinking" not in body
    # an upstream it is only the start of isn't it
    other = shaped("private/deepseek-v4-1-flash-12140", "deepseek-v4-1-flash-12140", effort)
    assert other["chat_template_kwargs"] == DEEPSEEK[effort]


def test_a_deepseek_thinking_model_thinks_whatever_level_is_given():
    body = shaped("private/deepseek-v4-1-flash:thinking", "deepseek-v4-1-flash", None)
    assert body["chat_template_kwargs"] == {"thinking": True}


@pytest.mark.parametrize("effort", LEVELS)
def test_gemma_thinks_for_its_thinking_model_or_above_low(effort):
    """The two private Gemma models are one upstream model: they were sent alike."""
    plain = shaped("private/gemma4-31b", "gemma4-31b", effort)
    thinking = shaped("private/gemma4-31b:thinking", "gemma4-31b", effort)
    assert plain["chat_template_kwargs"] == {"enable_thinking": effort in ("medium", "high", "xhigh", "max")}
    assert thinking["chat_template_kwargs"] == {"enable_thinking": True}
    for body in (plain, thinking):
        assert "reasoning_effort" not in body and "thinking" not in body


@pytest.mark.parametrize("effort", LEVELS)
def test_inkling_reasons_only_as_asked_and_not_at_all_unasked(effort):
    """Proxy 0.2.32 (inklingReasoning.js), by SealedLore's rule: "none" when not reasoning, "none" or no level
    asked; a level it names as asked. Nothing about reasoning or thinking beside it."""
    body = shaped("private/inkling-2-small", "inkling-2-small", effort)
    assert body["chat_template_kwargs"] == {"reasoning_effort": effort or "none"}
    assert "reasoning_effort" not in body and body["temperature"] == 0.3


def test_inkling_takes_its_own_levels_and_high_for_one_it_doesnt_name():
    assert shaped("private/inkling-2-small", "inkling-2-small", " LOW ")["chat_template_kwargs"] == {"reasoning_effort": "low"}
    assert shaped("private/inkling-2-small", "inkling-2-small", "auto")["chat_template_kwargs"] == {"reasoning_effort": "auto"}
    assert shaped("private/inkling-2-small", "inkling-2-small", "extreme")["chat_template_kwargs"] == {"reasoning_effort": "high"}


@pytest.mark.parametrize("upstream", ["gpt-oss-120b", "llama3-3-70b"])
def test_any_other_family_is_sent_as_it_was(upstream):
    body = shaped(f"private/{upstream}", upstream, "medium")
    assert body["reasoning_effort"] == "medium" and body["temperature"] == 0.3
    assert "chat_template_kwargs" not in body and "max_tokens" not in body


# ------------------------------------------------------------------ the reasoning kept in the history

HISTORY = [
    {"role": "user", "content": "disk full?"},
    {"role": "assistant", "content": None, "reasoning_content": "Check df first.",
     "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "propose_commands", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "c1", "content": "queued"},
    {"role": "assistant", "content": "Queued df -h."},                      # a reply that reasoned nothing
    {"role": "user", "content": "done"},
    {"role": "assistant", "content": "It's /var.", "reasoning_content": "The log is big."},
    {"role": "user", "content": "thanks"},
]


@pytest.mark.parametrize("model, upstream, kept", [
    ("private/glm-5-3", "glm-5-3", True), ("private/kimi-k3-1-pro", "kimi-k3-1-pro", True),
    ("private/deepseek-v4-1-flash", "deepseek-v4-1-flash", False), ("private/gemma4-31b:thinking", "gemma4-31b", False),
    ("private/inkling-2-small", "inkling-2-small", False), ("private/gpt-oss-120b", "gpt-oss-120b", False)])
def test_kimi_and_glm_are_given_their_earlier_reasoning_and_no_other_model_is(model, upstream, kept):
    """As the proxy keeps it for Kimi K3 and GLM-5.3 (normalizePrivateModeKimiK3ReasoningFromMessages): each
    earlier reply's own reasoning as reasoning_content on it, and nothing for a reply that had none."""
    body = shaped(model, upstream, "high", messages=HISTORY)
    said = [m.get("reasoning_content") for m in body["messages"] if m["role"] == "assistant"]
    assert said == (["Check df first.", None, "The log is big."] if kept else [None, None, None])
    assert all(set(m) <= {"role", "content", "tool_calls", "tool_call_id", "name", "reasoning_content"}
               for m in body["messages"])


# ------------------------------------------------------------------ through the sealed request

FAMILIES = [("private/glm-5-3", "glm-5-3"), ("private/kimi-k3-1-pro", "kimi-k3-1-pro"),
            ("private/deepseek-v4-1-flash", "deepseek-v4-1-flash"), ("private/gemma4-31b", "gemma4-31b"),
            ("private/gemma4-31b:thinking", "gemma4-31b"), ("private/inkling-2-small", "inkling-2-small")]


@pytest.mark.parametrize("effort", ["none", "low", "medium", "high", "max"])
@pytest.mark.parametrize("model, upstream", FAMILIES)
async def test_the_sealed_body_is_the_shaped_one(model, upstream, effort):
    relay = Relay(upstream=upstream, listed=sorted(set(LISTED) | {model}))
    async for _ in relay.client().stream(model, HISTORY, None, params={**SAMPLING, "reasoning_effort": effort}):
        pass
    body, _ = relay.requests[0]
    expected = shaped(model, upstream, effort, messages=HISTORY)
    assert {k: v for k, v in body.items() if k != "user_cache_secret"} == \
        {k: v for k, v in expected.items() if k != "user_cache_secret"}


# ------------------------------------------------------------------ the engine's side

REASONED = (chunk({"role": "assistant", "reasoning_content": "Probably /var/log."}) + chunk({"content": "Look at /var."})
            + chunk({}, "stop") + "data: [DONE]\n\n")
ANSWERED = chunk({"role": "assistant", "content": "Done."}) + chunk({}, "stop") + "data: [DONE]\n\n"


async def turn(engine, text):
    engine.send(text)
    for _ in range(500):
        if not engine.busy:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the turn didn't end")


@pytest.mark.parametrize("effort", ["none", "medium"])
async def test_the_engine_sends_a_private_model_the_level_as_chosen(env, monkeypatch, effort):  # noqa: F811
    """Every private model was held to low, high and max first, the nearest and cheaper: "none" and the default
    "medium" both went as low. The level reaches the shaper as chosen, and GLM is sent low and high."""
    engine, _, _ = env
    relay = Relay(replies=[(200, ANSWERED)])
    sealed = relay.client()
    monkeypatch.setattr(engine, "_client", lambda prov, model="": sealed)
    asked = []
    real = _private_mode.shape_body

    def spy(model, upstream, messages, tools, secret, params=None):
        asked.append((params or {}).get("reasoning_effort"))
        return real(model, upstream, messages, tools, secret, params)
    monkeypatch.setattr(_private_mode, "shape_body", spy)
    engine.cfg.settings.generation = {"reasoning_effort": effort}
    engine.new_case("o", "open")
    engine.select_model("Fake", "private/glm-5-3")
    await turn(engine, "disk full?")
    assert asked and set(asked) == {effort}
    assert relay.requests[0][0]["reasoning_effort"] == GLM[effort]


@pytest.mark.parametrize("model, upstream, kept", [("private/kimi-k3-1-pro", "kimi-k3-1-pro", True),
                                                   ("private/deepseek-v4-1-flash", "deepseek-v4-1-flash", False)])
async def test_the_engine_keeps_a_replys_own_reasoning_for_the_next_request(env, monkeypatch, model, upstream, kept):  # noqa: F811
    """Until Dec 2026 none was kept: Kimi K3 lost its reasoning between turns, which the proxy gives back."""
    engine, _, _ = env
    relay = Relay(replies=[(200, REASONED), (200, ANSWERED)], upstream=upstream, listed=sorted(set(LISTED) | {model}))
    sealed = relay.client()
    monkeypatch.setattr(engine, "_client", lambda prov, model="": sealed)
    engine.new_case("o", "open")
    engine.select_model("Fake", model)
    await turn(engine, "disk full?")
    await turn(engine, "and now?")
    assert len(relay.requests) == 2
    assistant = [m for m in relay.requests[1][0]["messages"] if m["role"] == "assistant"]
    assert [m.get("reasoning_content") for m in assistant] == (["Probably /var/log."] if kept else [None])
    # kept on the conversation as the reply's own, and no other request carries it
    assert [m.get("reasoning_content") for m in engine.conv if m["role"] == "assistant"][-2] == "Probably /var/log."
    from datoolkit.llm.client import openai_messages
    assert not any("reasoning_content" in m for m in openai_messages(engine.conv))
    json.dumps(engine.conv)
