"""The call pipeline, generic over agents.

Per call: Twilio streams audio over a websocket -> we find the agent assigned to the dialed
number -> build caller audio -> ElevenLabs STT -> OpenAI LLM -> ElevenLabs TTS -> caller from
that agent's settings. Tools: search_knowledge_base (the agent's KB), transfer_to_live_agent, and end_call.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import time
from typing import Literal

from loguru import logger
from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADAnalyzer
from pipecat.frames.frames import (
    MetricsFrame,
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    EndWorkerFrame,
    FunctionCallResultProperties,
    LLMMessagesAppendFrame,
    MixerEnableFrame,
    MixerUpdateSettingsFrame,
    TTSSpeakFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.metrics.metrics import LLMUsageMetricsData
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import parse_telephony_websocket
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.services.elevenlabs.stt import ElevenLabsRealtimeSTTService
from pipecat.services.elevenlabs.tts import ElevenLabsTTSService
from pipecat.services.llm_service import FunctionCallParams
from pipecat.services.anthropic.llm import AnthropicLLMService
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.transcriptions.language import Language
from pipecat.transports.base_transport import BaseTransport
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams, FastAPIWebsocketTransport
from pipecat.turns.user_mute import MuteUntilFirstBotCompleteUserMuteStrategy
from pipecat.turns.user_mute.base_user_mute_strategy import BaseUserMuteStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.workers.runner import WorkerRunner

from . import ai_routing, ai_usage, audit, kb_client, routing, store
from .audio import (
    LOUDNESS_DB_BY_FILTER,
    CallerSpeechTurnStartStrategy,
    ClosingAwareTurnStopStrategy,
    TypingMixer,
)
from .capacity import limiter
from .calllog import CallLog
from .models import Agent, KnowledgeBase, LLMConfig
from .prompt import system_prompt

# Twilio sends 20 ms of audio per message; passing each on as its own STT message is 50 a
# second, and a burst of them (the caller's network catching up after a hiccup) makes
# ElevenLabs end the session ("audio data is being sent too frequently"), leaving the agent
# deaf until it reconnects. Batch it: at most one message per STT_SEND_INTERVAL_S, whatever
# arrives in between goes together. When the caller stops talking the rest is sent before the
# commit, so the end of what they said isn't held back.
STT_SEND_INTERVAL_S = 0.1
FILLER_REPEAT_S = 5.0


class BatchedElevenLabsSTT(ElevenLabsRealtimeSTTService):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._pending = bytearray()
        self._last_send = 0.0

    async def _send_pending(self):
        audio, self._pending = bytes(self._pending), bytearray()
        self._last_send = time.monotonic()
        async for frame in super().run_stt(audio):
            if frame is not None:
                await self.push_frame(frame)

    async def run_stt(self, audio: bytes):
        self._pending.extend(audio)
        if time.monotonic() - self._last_send >= STT_SEND_INTERVAL_S:
            await self._send_pending()
        yield None

    async def process_frame(self, frame, direction):
        if isinstance(frame, VADUserStoppedSpeakingFrame) and self._pending:
            await self._send_pending()
        await super().process_frame(frame, direction)


# Off only with TWILIO_SIGNATURE_CHECK=off (local testing): then /incoming isn't checked either.
REQUIRE_RESERVATION = os.getenv("TWILIO_SIGNATURE_CHECK", "on").lower() not in ("off", "0", "false", "no")

UNASSIGNED_MESSAGE = "We're sorry, this number is not set up yet. Please try again later. Goodbye."


class CallSession:
    """Per-call state shared with the tool handlers (via PipelineWorker.app_resources)."""

    def __init__(self, agent: Agent, kb: KnowledgeBase | None, call_sid: str | None, log: CallLog):
        self.agent = agent
        self.kb = kb
        self.call_sid = call_sid
        self.log = log
        self.worker: PipelineWorker | None = None
        self.transferring = False
        self.ending = False
        self.typing = False
        # Whether the LLM called a tool since the caller last spoke (see run_bot's
        # on_assistant_turn_stopped), and whether we've already nudged it this turn.
        self.tool_called = False
        self.nudged = False
        self.filler_at = 0.0  # when the lookup filler was last said (time.monotonic())
        self._started = asyncio.Event()
        self._stopped = asyncio.Event()

    def on_frame(self, frame) -> None:
        if isinstance(frame, BotStartedSpeakingFrame):
            self._stopped.clear()
            self._started.set()
        elif isinstance(frame, BotStoppedSpeakingFrame):
            self._stopped.set()

    async def say(self, text: str, source: str) -> None:
        """Speak a fixed line (not LLM-written) and log it."""
        self.log.event("bot_said", source=source, text=text)
        await self.worker.queue_frames([TTSSpeakFrame(text)])

    async def say_and_wait(self, text: str, source: str) -> None:
        """Speak `text` and return once the caller has heard it."""
        self.log.event("bot_said", source=source, text=text)
        self._started.clear()
        self._stopped.clear()
        await self.worker.queue_frames([TTSSpeakFrame(text)])
        try:
            await asyncio.wait_for(self._started.wait(), 10)
            await asyncio.wait_for(self._stopped.wait(), 60)
        except asyncio.TimeoutError:
            self.log.error("timed out waiting for speech to finish", text=text)
        await asyncio.sleep(0.5)  # let Twilio play out its audio buffer

    async def transfer(self, number: str | None, message: str, reason: str) -> bool:
        """Say `message`, then move the call to `number`. False if it couldn't."""
        if not number or not self.call_sid or self.transferring:
            why = "no transfer number configured" if not number else (
                "no call SID" if not self.call_sid else "already transferring")
            self.log.transfer(number=number, reason=reason, success=False, error=why)
            return False
        self.transferring = True
        await self.say_and_wait(message, source="transfer_message")
        ok, err = await routing.transfer_call(self.call_sid, number, self.agent.id)
        self.log.transfer(number=number, reason=reason, office_open=routing.office_is_open(self.agent.routing),
                          success=ok, error=err)
        if ok:
            self.log.end_reason = f"transferred ({reason})"
            return True
        self.transferring = False
        return False

    async def hang_up(self, reason: str) -> None:
        """Say the goodbye line, then end the call."""
        if self.ending or self.transferring:
            return
        self.ending = True
        self.log.end_reason = reason
        self.log.event("end_call", reason=reason)
        if self.agent.conversation.goodbye_message:
            await self.say_and_wait(self.agent.conversation.goodbye_message, source="goodbye")
        # Closing the media stream ends a <Connect><Stream> call; the REST hang-up makes sure
        # of it (and covers a stream that is slow to close).
        if self.call_sid:
            ok, err = await routing.hang_up(self.call_sid)
            if not ok:  # e.g. the caller already hung up; closing the stream still ends the call
                self.log.event("twilio_hangup_failed", error=err)
        await self.worker.queue_frames([EndWorkerFrame()])


class MuteWhileEnding(BaseUserMuteStrategy):
    """Ignore the caller once the agent is saying goodbye or transferring them."""

    def __init__(self, session: CallSession, **kwargs):
        super().__init__(**kwargs)
        self._session = session

    async def process_frame(self, frame) -> bool:
        return self._session.ending or self._session.transferring


# ---------------------------------------------------------------------------- tools


async def search_knowledge_base(params: FunctionCallParams, question: str):
    """Answer the caller's question from the knowledge base.

    Args:
        question: The caller's question as one clear, complete question. Resolve follow-ups
            from the conversation ("how much is it?" -> what "it" is), and fix words the
            phone line clearly misheard, using the topics of this line ("birds on LinkedIn"
            -> "badges on LinkedIn"). Keep the caller's meaning; don't add topics they didn't
            ask about, and don't add the organization's or program's name (the knowledge base
            is already only about it, and the extra words make the search worse).
    """
    s: CallSession = params.app_resources
    k = s.agent.knowledge
    s.log.event("tool_call", name="search_knowledge_base", arguments={"question": question})
    if s.typing:
        await params.llm.push_frame(MixerEnableFrame(True))
    r = await kb_client.lookup(s.kb, question)
    if s.typing:
        # Word for word: stop now, the answer follows. Rephrase: keep typing until the LLM's
        # reworded answer starts playing.
        await params.llm.push_frame(MixerEnableFrame(False) if k.answer_mode == "verbatim"
                                    else MixerUpdateSettingsFrame({"stop_on_speech": True}))
    if k.answer_mode == "verbatim":
        # Strict RAG: the caller hears the KB's text word for word; the LLM doesn't run on it.
        spoken = f"{r.text} {k.follow_up}".strip() if r.found else r.text
        s.log.kb_lookup(**r.log_fields(), answer_mode="verbatim", spoken_to_caller=spoken)
        s.log.event("bot_said", source="kb_answer" if r.found else "kb_fallback", text=spoken)
        await params.llm.push_frame(TTSSpeakFrame(spoken))
        await params.result_callback(
            {"found": r.found, "spoken_to_caller": spoken},
            properties=FunctionCallResultProperties(run_llm=False),
        )
    else:
        s.log.kb_lookup(**r.log_fields(), answer_mode="rephrase")
        await params.result_callback({"found": r.found, "text": r.text})


async def transfer_to_live_agent(params: FunctionCallParams):
    """Transfer the caller to a live agent. Use when the caller asks for a person or a live
    agent, or says yes to an offer to transfer them."""
    s: CallSession = params.app_resources
    s.log.event("tool_call", name="transfer_to_live_agent", arguments={})
    number, message = routing.transfer_target(s.agent.routing)
    await params.result_callback(
        {"status": "transferring"}, properties=FunctionCallResultProperties(run_llm=False)
    )

    async def run():
        if not await s.transfer(number, message, reason="caller asked for a live agent"):
            await s.say_and_wait(s.agent.routing.transfer_failed_message, source="transfer_failed")

    # Its own task, so a caller talking over the hold message can't cancel the transfer.
    asyncio.create_task(run())


async def get_safety_help(params: FunctionCallParams, kind: Literal["emergency", "crisis"]):
    """Tell a caller in danger who to call. Use straight away, without a knowledge-base
    search, when the caller describes an emergency happening now (kind "emergency": someone
    hurt or in danger, a medical emergency, violence, a fire) or talks about suicide, wanting
    to die, or hurting themselves, or is in severe emotional crisis (kind "crisis").

    Args:
        kind: "emergency" or "crisis".
    """
    s: CallSession = params.app_resources
    s.log.event("tool_call", name="get_safety_help", arguments={"kind": kind})
    sf = s.agent.safety
    message = sf.emergency_message if kind == "emergency" else sf.crisis_message
    s.log.event("safety_help", category=kind)
    s.log.event("bot_said", source=f"safety_{kind}", text=message)
    await asyncio.to_thread(audit.record, "call", f"Safety message given on a call ({kind})",
                            target=s.call_sid, agent=s.agent.name)
    await params.llm.push_frame(TTSSpeakFrame(message))
    await params.result_callback(
        {"status": "safety message spoken to caller", "spoken_to_caller": message},
        properties=FunctionCallResultProperties(run_llm=False),
    )


async def end_call(params: FunctionCallParams):
    """End the phone call. Call this when the caller is finished: they thank you without
    asking anything else ("thank you", "thanks", "no thank you", "that's all", "that's it"),
    say goodbye, or say they have no more questions. Don't call it if the caller asks
    something else in the same breath."""
    s: CallSession = params.app_resources
    s.log.event("tool_call", name="end_call", arguments={})
    await params.result_callback({"status": "ending call"}, properties=FunctionCallResultProperties(run_llm=False))
    # Its own task, so nothing the caller says now can cut the goodbye short.
    asyncio.create_task(s.hang_up("agent ended the call"))


_PROMISE = re.compile(r"^(ok(ay)?[,.]? )?(let me|i('| wi)ll|one moment|just a moment|give me a moment)\b.{0,40}"
                      r"\b(check|look|find|search|see)\b", re.I)


def promises_lookup(text: str, filler: str) -> bool:
    """A short reply that only says the agent is about to look something up."""
    t = text.strip()
    if not t or len(t) > 80:
        return False
    norm = lambda s: re.sub(r"[^a-z ]", "", s.lower()).strip()  # noqa: E731
    return (bool(filler) and norm(t) == norm(filler)) or bool(_PROMISE.match(t))


# ---------------------------------------------------------------------------- warm-up

# Building a SileroVADAnalyzer creates an ONNX session (~2 s). Each call needs its own
# (it is stateful), so keep a few built ahead of time and top the pool up whenever a call
# takes one. Each caller pops its own future: sharing one would let two simultaneous callers
# drive the same analyzer. A burst bigger than the pool just builds extras in parallel threads.
# The smart-turn end-of-turn model (an ONNX session, ~40 ms to load) gets the same treatment:
# loaded on the event loop, ten calls starting together stalled every call's audio ~0.4 s.
#
# The models are also reused from call to call rather than built and thrown away: creating and
# freeing two ONNX sessions per call made the server's memory grow ~30 MB per call under load
# (the allocator kept what they freed). A pool holds at most one set per simultaneous call.
VAD_POOL_SIZE = int(os.getenv("VAD_POOL_SIZE", "3"))


class _ModelPool:
    """Loaded models, built in threads, lent to one call at a time and given back."""

    def __init__(self, build, reset, warm: int):
        self._build, self._reset, self._warm = build, reset, warm
        self._free: list = []

    async def ready(self) -> None:
        self._free += await asyncio.gather(*[asyncio.to_thread(self._build) for _ in range(self._warm)])

    async def take(self):
        return self._free.pop() if self._free else await asyncio.to_thread(self._build)

    def give(self, model) -> None:
        try:
            self._reset(model)
        except Exception:
            logger.exception("Couldn't reset a pooled model; dropping it")
            return
        self._free.append(model)

    @property
    def size(self) -> int:
        return len(self._free)


def _load_silero_model():
    return SileroVADAnalyzer()._model


class _PooledSileroVAD(SileroVADAnalyzer):
    """A fresh Silero VAD analyzer (fresh per-call state) around an already-loaded model."""

    def __init__(self, model):
        VADAnalyzer.__init__(self)  # skip SileroVADAnalyzer.__init__: it loads a new model
        self._model = model
        self._windows_since_reset = 0
        self._low_confidence_windows = 0


def _new_turn_analyzer():
    return LocalSmartTurnAnalyzerV3()


_vad_models = _ModelPool(_load_silero_model, lambda m: m.reset_states(), VAD_POOL_SIZE)
_turn_analyzers = _ModelPool(_new_turn_analyzer, lambda a: a.clear(), VAD_POOL_SIZE)


async def prepare_spare_vad() -> None:
    await asyncio.gather(_vad_models.ready(), _turn_analyzers.ready())


def prewarm() -> None:
    """Load the VAD and smart-turn models and the services' lazy imports before the first
    call, so callers don't hear dead air. Runs in a worker thread at server startup."""
    LLMContextAggregatorPair(LLMContext(), user_params=LLMUserAggregatorParams(vad_analyzer=SileroVADAnalyzer()))
    ElevenLabsTTSService(api_key="prewarm", settings=ElevenLabsTTSService.Settings(voice="prewarm"))
    ElevenLabsRealtimeSTTService(api_key="prewarm")
    OpenAILLMService(api_key="prewarm")
    AnthropicLLMService(api_key="prewarm")


class UsageObserver(BaseObserver):
    """Writes one AI_USAGE line (tokens and model, never text) for every reply the call's LLM makes, for the
    Compass Operations Console. Pipecat reports Anthropic input net of the cache and OpenAI input gross of it."""

    def __init__(self, agent: Agent, call_sid: str | None):
        super().__init__()
        self._agent, self._call_sid = agent, call_sid

    async def on_push_frame(self, data: FramePushed):
        if not isinstance(data.frame, MetricsFrame) or not getattr(data, "first_push", True):
            return
        for m in data.frame.data:
            if not isinstance(m, LLMUsageMetricsData):
                continue
            u, model = m.value, m.model or self._agent.llm.model
            if ai_routing.provider_of(model) == "anthropic":
                usage = {"input_tokens": u.prompt_tokens, "output_tokens": u.completion_tokens,
                         "cache_read_input_tokens": u.cache_read_input_tokens or 0,
                         "cache_creation_input_tokens": u.cache_creation_input_tokens or 0}
            else:
                usage = {"prompt_tokens": u.prompt_tokens, "completion_tokens": u.completion_tokens,
                         "prompt_tokens_details": {"cached_tokens": u.cache_read_input_tokens or 0}}
            ai_usage.record(app="numen", project=self._agent.id, project_name=self._agent.name, feature="conversation",
                            model=model, usage=usage, ref=self._call_sid)


def routed_model(agent: Agent, settings) -> str:
    """The conversation model: the Operations Console's choice for this agent if it made one (and that provider's
    key is set), otherwise the agent's own setting."""
    keys = {"anthropic": bool(settings.anthropic_api_key), "openai": bool(settings.openai_api_key)}
    choice = ai_routing.choice("numen", agent.id, keys=keys)
    return choice["main"] if choice else agent.llm.model


def make_llm(model: str, prompt: str, settings):
    """The conversation's LLM service for `model` (Claude models on Anthropic, the rest on
    OpenAI), and a warm-up to run while the greeting plays.

    The call's first LLM request opens a new connection and was taking 0.7-4.6 s to start
    answering (later ones ~0.45 s), so the caller's first question waited. The warm-up makes a
    one-token request, so the connection is open by the time they ask."""
    if model.startswith("claude-"):
        # Pipecat runs Claude Opus 5.5 at low effort by default: the fastest it answers.
        llm = AnthropicLLMService(
            api_key=settings.anthropic_api_key,
            settings=AnthropicLLMService.Settings(model=model, system_instruction=prompt,
                                                  enable_prompt_caching=True),
        )

        async def request():
            extra = {} if model.startswith("claude-haiku-4") else {"output_config": {"effort": "low"}}
            started = time.monotonic()
            r = await llm._client.messages.create(model=model, max_tokens=1, system=prompt,
                                                  messages=[{"role": "user", "content": "Hello"}], **extra)
            ai_usage.record(app="numen", project=None, feature="warm-up", model=model, message=r,
                            ms=(time.monotonic() - started) * 1000)
    else:
        llm = OpenAILLMService(
            api_key=settings.openai_api_key,
            settings=OpenAILLMService.Settings(model=model, system_instruction=prompt),
        )

        async def request():
            effort = ai_routing.openai_effort(model)
            # reasoning models need room to think even for "Hello": a cap below ~64 is refused outright
            extra = {"reasoning_effort": effort, "max_completion_tokens": 256} if effort else {"max_completion_tokens": 1}
            started = time.monotonic()
            r = await llm._client.chat.completions.create(
                model=model, messages=[{"role": "system", "content": prompt}, {"role": "user", "content": "Hello"}], **extra)
            ai_usage.record(app="numen", project=None, feature="warm-up", model=model, message=r,
                            ms=(time.monotonic() - started) * 1000)

    async def warm():
        try:
            await request()
        except Exception as e:
            logger.debug(f"LLM warm-up failed (harmless): {e}")

    return llm, warm


# ---------------------------------------------------------------------------- the call


def config_snapshot(agent: Agent, kb: KnowledgeBase | None, prompt: str) -> dict:
    """Every setting that shapes this call, for the call log (no secrets)."""
    r = agent.routing
    return {
        "agent": {"id": agent.id, "name": agent.name, "updated_at": agent.updated_at},
        "rag": kb_client.config_snapshot(kb),
        "knowledge": agent.knowledge.model_dump(),
        "llm": agent.llm.model_dump(),
        "prompt": {"sha256": hashlib.sha256(prompt.encode()).hexdigest()[:16], "chars": len(prompt), "text": prompt},
        "greeting": agent.greeting,
        "voice": agent.voice.model_dump(),
        "stt": {"provider": "elevenlabs", "service": "ElevenLabsRealtimeSTTService",
                "language": agent.conversation.caller_language, "keyterms": agent.conversation.keyterms,
                "filter_background_audio": agent.conversation.background_voice_filter != "off"},
        "conversation": agent.conversation.model_dump(),
        "routing": {**r.model_dump(mode="json"), "office_open_at_call_start": routing.office_is_open(r)},
    }


async def run_bot(transport: BaseTransport, runner_args: RunnerArguments, agent: Agent, log: CallLog,
                  call_sid: str | None) -> None:
    # Blocking database reads run in threads: the event loop also carries every other live call's audio.
    settings = await asyncio.to_thread(store.get_settings)
    model = routed_model(agent, settings)
    if model != agent.llm.model:        # the console chose another model: the call (and its log) uses that one
        agent = agent.model_copy(update={"llm": LLMConfig(model=model)})
    ai_usage.current.set((agent.id, agent.name, call_sid))      # usage lines from this call name this agent
    kb_id = agent.knowledge.knowledge_base_id
    kb = await asyncio.to_thread(store.get, KnowledgeBase, kb_id) if kb_id else None
    session = CallSession(agent, kb, call_sid, log)
    session.typing = bool(kb and agent.knowledge.typing_sound)
    prompt = system_prompt(agent)
    log.set_config(config_snapshot(agent, kb, prompt))

    v = agent.voice
    tts = ElevenLabsTTSService(
        api_key=settings.elevenlabs_api_key,
        settings=ElevenLabsTTSService.Settings(
            voice=v.voice_id, model=v.model, speed=v.speed, stability=v.stability,
            similarity_boost=v.similarity_boost,
        ),
    )
    conv = agent.conversation
    stt = BatchedElevenLabsSTT(
        api_key=settings.elevenlabs_api_key,
        settings=ElevenLabsRealtimeSTTService.Settings(
            language=None if conv.caller_language == "auto" else Language(conv.caller_language),
            keyterms=[t.strip() for t in conv.keyterms if t.strip()] or None,
            # ElevenLabs' own background-audio removal, before transcription.
            filter_background_audio=conv.background_voice_filter != "off",
        ),
    )
    llm, warm_llm = make_llm(agent.llm.model, prompt, settings)

    tools = [search_knowledge_base] if kb else []
    if agent.routing.can_transfer:
        tools.append(transfer_to_live_agent)
    if agent.safety.enabled:
        tools.append(get_safety_help)
    if agent.conversation.end_call_enabled:
        tools.append(end_call)
    context = LLMContext(tools=tools) if tools else LLMContext()

    @llm.event_handler("on_function_calls_started")
    async def on_function_calls_started(service, function_calls):
        session.tool_called = True
        filler = agent.knowledge.lookup_filler
        # After a nudge the caller has just heard the LLM's own "let me check": don't say it twice.
        # Nor when it was said moments ago: a caller who pauses between two sentences ("Coursera
        # is asking me to pay. What do I do?") starts a second lookup right after the first.
        if (filler and not session.nudged and time.monotonic() - session.filler_at > FILLER_REPEAT_S
                and any(c.function_name == "search_knowledge_base" for c in function_calls)):
            session.filler_at = time.monotonic()
            log.event("bot_said", source="lookup_filler", text=filler)
            # Kept out of the LLM's context: seeing its own turns open with the filler, the LLM
            # starts writing it as text instead of calling the lookup, and callers hear it twice.
            await service.push_frame(TTSSpeakFrame(filler, append_to_context=False))

    vad_model = await _vad_models.take()
    turn_analyzer = await _turn_analyzers.take()
    vad = _PooledSileroVAD(vad_model)
    caller_speech = CallerSpeechTurnStartStrategy(
        min_words=conv.min_words_to_interrupt,
        min_dbfs=LOUDNESS_DB_BY_FILTER.get(conv.background_voice_filter),
        on_ignored=lambda text: log.event("ignored_background_speech", text=text,
                                          loudest_dbfs=caller_speech.last_ignored_dbfs),
    )
    mute = [MuteWhileEnding(session)]
    if conv.mute_during_greeting:
        # Phone lines echo the bot's own voice back; without this the bot hears itself as
        # the caller interrupting the greeting.
        mute.insert(0, MuteUntilFirstBotCompleteUserMuteStrategy())
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(
            vad_analyzer=vad,
            user_mute_strategies=mute,
            # A turn nothing else has ended (e.g. a short reply said over the agent, answered
            # once it stops) ends after this long without the caller speaking. Default 5 s.
            user_turn_stop_timeout=2.5,
            user_turn_strategies=UserTurnStrategies(
                start=[caller_speech], stop=[ClosingAwareTurnStopStrategy(turn_analyzer=turn_analyzer)]),
        ),
    )

    @user_aggregator.event_handler("on_user_turn_message_added")
    async def on_user_turn_message_added(aggregator, message):
        session.tool_called = session.nudged = False
        log.event("caller_said", text=message.content, loudness_dbfs=caller_speech.last_turn_dbfs)

    @assistant_aggregator.event_handler("on_assistant_turn_stopped")
    async def on_assistant_turn_stopped(aggregator, message):
        if message.content:
            log.event("assistant_turn", text=message.content, interrupted=message.interrupted)
        # The LLM sometimes says "Let me check on that" as text without calling the lookup,
        # leaving the caller in silence. Send it back to actually do the lookup (once).
        if (kb and not session.tool_called and not session.nudged and not message.interrupted
                and promises_lookup(message.content or "", agent.knowledge.lookup_filler)):
            session.nudged = True
            log.event("nudged_llm", reason="said it would look something up without calling the tool")
            await worker.queue_frames([LLMMessagesAppendFrame(messages=[{
                "role": "developer",
                "content": "You told the caller you would check, but you didn't call "
                           "search_knowledge_base. Call it now with the caller's last question. "
                           "Don't say anything else first.",
            }], run_llm=True)])

    worker = PipelineWorker(
        Pipeline([transport.input(), stt, user_aggregator, llm, tts, transport.output(), assistant_aggregator]),
        observers=[UsageObserver(agent, call_sid)],
        params=PipelineParams(
            audio_in_sample_rate=8000,  # Twilio media streams are 8 kHz mu-law
            audio_out_sample_rate=8000,
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
        app_resources=session,
    )
    session.worker = worker
    worker.set_reached_downstream_filter((BotStartedSpeakingFrame, BotStoppedSpeakingFrame))

    @worker.event_handler("on_frame_reached_downstream")
    async def on_frame_reached_downstream(worker, frame):
        session.on_frame(frame)

    runner = WorkerRunner(handle_sigint=runner_args.handle_sigint)
    await runner.add_workers(worker)

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        r = agent.routing
        open_now = routing.office_is_open(r)
        if routing.after_hours_transfer(r):
            log.event("call_connected", office_open=False, route="after_hours_transfer")
            asyncio.create_task(after_hours(session))
            return
        log.event("call_connected", office_open=open_now, route="agent")
        asyncio.create_task(kb_client.warm(kb))
        asyncio.create_task(warm_llm())
        # The greeting is spoken verbatim, and added to the context so the LLM knows the
        # caller has been greeted.
        await session.say(agent.greeting, source="greeting")

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        log.event("call_disconnected", transferred=session.transferring)
        if not session.transferring and not session.ending:
            log.end_reason = "caller hung up"
        await runner.cancel()

    async def enforce_max_duration():
        """Hard cap on call length: a stuck or abusive call can't hold a slot (and bills) forever."""
        await asyncio.sleep(limiter.limits.max_call_s)
        if session.transferring:
            return
        log.end_reason = "maximum call length reached"
        log.event("max_call_length", seconds=limiter.limits.max_call_s)
        await session.say_and_wait("We've reached the maximum length for this call. Goodbye.", source="max_duration")
        await runner.cancel()

    limit_task = asyncio.create_task(enforce_max_duration()) if limiter.limits.max_call_s else None
    try:
        await runner.run()
    except Exception as e:
        log.error("pipeline crashed", exception=f"{type(e).__name__}: {e}")
        raise
    finally:
        if limit_task:
            limit_task.cancel()
        # The pipeline is finished with them: back to the pool for the next call.
        _vad_models.give(vad_model)
        _turn_analyzers.give(turn_analyzer)


async def after_hours(session: CallSession) -> None:
    """Outside office hours: a short message, then the after-hours line. If the transfer
    fails, the agent greets and answers the call instead."""
    r = session.agent.routing
    if await session.transfer(r.after_hours_number, r.after_hours_message, reason="called outside office hours"):
        return
    asyncio.create_task(kb_client.warm(session.kb))
    await session.say(session.agent.greeting, source="greeting")


async def bot(runner_args: RunnerArguments) -> None:
    """Entry point for one Twilio media stream."""
    _, call_data = await parse_telephony_websocket(runner_args.websocket)
    params = call_data.get("body") or {}  # <Parameter>s from the TwiML in server.py
    call_sid = call_data.call_id
    # Only streams for calls admitted by the (signature-checked) /incoming webhook may run: a
    # stream opened directly, with no reservation, would otherwise get an agent session.
    if REQUIRE_RESERVATION and not limiter.is_reserved(call_sid):
        logger.warning(f"Refused media stream for {call_sid}: no call was admitted with that SID")
        await runner_args.websocket.close()
        return
    # The slot reserved at /incoming becomes live here. No slot (reservation expired) and the
    # server is full: refuse rather than degrade every live call.
    if not limiter.connect(call_sid, params.get("from") or ""):
        logger.warning(f"Refused media stream for {call_sid}: at capacity or draining")
        await runner_args.websocket.close()
        return
    try:
        log = await asyncio.to_thread(CallLog, call_sid, call_data.stream_id, params.get("from"), params.get("to"))
        with logger.contextualize(call_sid=call_sid):
            try:
                agent = None
                if params.get("agent_id"):
                    agent = await asyncio.to_thread(store.get, Agent, params["agent_id"])
                if agent is None:
                    number = await asyncio.to_thread(store.number_for, params.get("to"))
                    agent = await asyncio.to_thread(store.get, Agent, number.agent_id) if number and number.agent_id else None
                log.set_agent(agent.id if agent else None, agent.name if agent else None)
                logger.info(f"Call {call_sid} from {params.get('from')} to {params.get('to')} -> "
                            f"agent {agent.name if agent else 'NONE'} "
                            f"(active {limiter.live}/{limiter.limits.max_calls})")
                typing = bool(agent and agent.knowledge.knowledge_base_id and agent.knowledge.typing_sound)
                transport = _transport(runner_args, call_data, typing)
                if agent is None:
                    log.error("no agent assigned to the dialed number", to=params.get("to"))
                    log.end_reason = "no agent assigned"
                    return
                await run_bot(transport, runner_args, agent, log, call_sid)
            finally:
                await asyncio.to_thread(log.finish)
    finally:
        limiter.release(call_sid)  # frees the slot and promotes the next caller in the queue


def _transport(runner_args: RunnerArguments, call_data, typing_sound: bool = False) -> FastAPIWebsocketTransport:
    # auto_hang_up is off: when the session ends, Twilio already ends the call unless it was
    # transferred, and hanging up by call SID would cut off a transfer.
    serializer = TwilioFrameSerializer(
        stream_sid=call_data["stream_id"],
        call_sid=call_data["call_id"],
        params=TwilioFrameSerializer.InputParams(auto_hang_up=False),
    )
    return FastAPIWebsocketTransport(
        websocket=runner_args.websocket,
        params=FastAPIWebsocketParams(
            audio_in_enabled=True, audio_out_enabled=True, add_wav_header=False, serializer=serializer,
            # Plays the typing sound during lookups. Only when needed: with a mixer the
            # transport streams audio (silence when idle) for the whole call.
            audio_out_mixer=TypingMixer() if typing_sound else None,
        ),
    )
