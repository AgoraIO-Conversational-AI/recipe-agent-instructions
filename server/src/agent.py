"""
Agent — Instructions Recipe

High-level API for managing Agora Conversational AI Agents with the managed
OpenAI vendor on the V3 Platform API. Demonstrates typed prompt variables
({{assistant_name}}, {{today}}) filled per session, REPLY_STYLE-controlled
max_tokens, a live POST /updateInstructions swap through the V3 session update,
and a custom exit message closing instruction.
"""
import datetime
import logging
import os
from typing import Any, Dict

from agora_agent import AsyncAgora
from agora_agent.agentkit import Agent as AgoraAgent
from agora_agent.agentkit.vendors import DeepgramSTT, MiniMaxTTS, OpenAI

from instruction_config import (
    TEMPLATE_VARIABLE_TYPES,
    build_instructions,
    build_template_variables,
    build_update_messages,
    reply_max_tokens,
)

logger = logging.getLogger("uvicorn.error")

OPENAI_CHAT_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"

# Limits of the v3 API for RTC sessions.
MAX_CHANNEL_NAME_BYTES = 64
MAX_RTC_UID = 2147483647

TURN_DETECTION = {
    "speech_threshold": 0.5,
    "start_of_speech": {
        "type": "vad",
        "interrupt_duration_ms": 160,
        "prefix_padding_ms": 300,
    },
    "end_of_speech": {"type": "vad", "silence_duration_ms": 480},
}


def validate_session_args(channel_name: str, agent_uid: int, user_uid: int) -> None:
    """Reject values the v3 API would refuse before calling it."""
    if not channel_name or not str(channel_name).strip():
        raise ValueError("channel_name is required and cannot be empty")
    if len(str(channel_name).encode("utf-8")) > MAX_CHANNEL_NAME_BYTES:
        raise ValueError(f"channel_name must be at most {MAX_CHANNEL_NAME_BYTES} bytes")
    if agent_uid <= 0:
        raise ValueError("agent_uid is required and cannot be empty")
    if user_uid <= 0:
        raise ValueError("user_uid is required and cannot be empty")
    if agent_uid > MAX_RTC_UID or user_uid > MAX_RTC_UID:
        raise ValueError(f"agent_uid and user_uid must be at most {MAX_RTC_UID}")


class Agent:
    """
    High-level wrapper for Agora Conversational AI Agent using the managed
    OpenAI vendor.

    Key features:
    - typed variables {{assistant_name}} and {{today}}, filled with session values
    - REPLY_STYLE controls llm.params.max_tokens (short=40, normal=1024) and verbosity
    - update_instructions() swaps the system prompt on a live session
    - AGENT_EXIT_MESSAGE appends a closing instruction to the system prompt
    """

    def __init__(self):
        self.app_id = os.getenv("AGORA_APP_ID")
        self.app_certificate = os.getenv("AGORA_APP_CERTIFICATE")
        self.greeting = os.getenv(
            "AGENT_GREETING",
            "Hi! I'm your configurable assistant. Ask me anything.",
        )

        # OpenAI is Agora-managed (keyless), like Deepgram/MiniMax. OPENAI_API_KEY is optional —
        # set it only if your Agora account requires a bring-your-own key.
        self.openai_api_key = os.getenv("OPENAI_API_KEY")
        self.openai_model = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
        self.reply_style = os.getenv("REPLY_STYLE", "normal")
        self.assistant_name = os.getenv("ASSISTANT_NAME", "Ada")
        self.exit_message = os.getenv("AGENT_EXIT_MESSAGE", "Thanks for chatting — goodbye!")

        if not self.app_id or not self.app_certificate:
            raise ValueError("AGORA_APP_ID and AGORA_APP_CERTIFICATE are required")

        self.client = AsyncAgora(
            app_id=self.app_id,
            app_certificate=self.app_certificate,
        )

        # Track active sessions by session ID
        self._sessions: Dict[str, Any] = {}

    def _llm(self) -> OpenAI:
        # Without a key the LLM uses Agora-managed credentials. A BYO key needs the endpoint.
        byok = (
            {"api_key": self.openai_api_key, "base_url": OPENAI_CHAT_COMPLETIONS_URL}
            if self.openai_api_key
            else {}
        )
        return OpenAI(
            model=self.openai_model,
            failure_message="Please wait a moment.",
            max_history=50,
            # Sent as llm.params.max_tokens.
            max_tokens=reply_max_tokens(self.reply_style),
            temperature=0.7,
            **byok,
        )

    def configuration(self) -> AgoraAgent:
        stt = DeepgramSTT(model="nova-3", language="en")
        tts = MiniMaxTTS(model="speech-2.6-turbo", voice_id="English_captivating_female1")

        agora_agent = (
            AgoraAgent(
                client=self.client,
                instructions=build_instructions(self.reply_style, self.exit_message),
                greeting=self.greeting,
                turn_detection=TURN_DETECTION,
            )
            .with_stt(stt)
            .with_llm(self._llm())
            .with_tts(tts)
        )
        # The prompt references {{assistant_name}} and {{today}}. V3 declares them as
        # typed variables on the agent and fills them per session with `values`.
        for name, var_type in TEMPLATE_VARIABLE_TYPES.items():
            agora_agent = agora_agent.with_variable(name, type=var_type, required=True)
        return agora_agent

    async def start(
        self,
        channel_name: str,
        agent_uid: int,
        user_uid: int,
    ) -> Dict[str, Any]:
        """Start agent with managed OpenAI vendor chain."""
        validate_session_args(channel_name, agent_uid, user_uid)

        today = datetime.date.today().isoformat()
        session = self.configuration().create_async_session(
            channel=channel_name,
            agent_uid=str(agent_uid),
            remote_uids=[str(user_uid)],
            idle_timeout=30,
            max_duration=3600,  # hard stop after one hour (seconds)
            audio_scenario="chorus",  # web client → ultra-low-latency chorus profile
            values=build_template_variables(self.assistant_name, today),
        )

        logger.info(
            "Starting instructions agent channel=%s agent_uid=%s user_uid=%s reply_style=%s",
            channel_name,
            agent_uid,
            user_uid,
            self.reply_style,
        )

        try:
            # start() returns the session ID, which /stopAgent needs.
            agent_id = await session.start()
        except Exception:
            logger.exception(
                "Failed to start instructions agent channel=%s agent_uid=%s user_uid=%s",
                channel_name,
                agent_uid,
                user_uid,
            )
            raise

        # Save session for later stop / update
        self._sessions[agent_id] = session

        logger.info(
            "Started instructions agent agent_id=%s channel=%s",
            agent_id,
            channel_name,
        )

        return {
            "agent_id": agent_id,
            "channel_name": channel_name,
            "status": "started",
        }

    async def stop(self, agent_id: str) -> None:
        """Stop a session. Succeeds if it has already ended or is already stopping."""
        if not agent_id or not str(agent_id).strip():
            raise ValueError("agent_id is required and cannot be empty")

        session = self._sessions.pop(agent_id, None)
        try:
            if session:
                await session.stop()
            else:
                # Not started by this process, for example after a restart.
                await self.client.stop_agent(agent_id)
        except Exception:
            # The agent may still be running. Keep the session so the caller can retry.
            if session:
                self._sessions[agent_id] = session
            logger.exception("Failed to stop agent agent_id=%s", agent_id)
            raise

        logger.info("Stopped agent agent_id=%s", agent_id)

    async def update_instructions(self, agent_id: str, instructions: str) -> None:
        """Swap the running agent's system prompt with a V3 session update.

        The update sends ``agent.overrides.messages``. V3 replaces the session's
        whole message list with it, including the original instructions, so the
        new system message is the complete prompt from now on.
        """
        if not agent_id or not str(agent_id).strip():
            raise ValueError("agent_id is required and cannot be empty")
        if not instructions or not str(instructions).strip():
            raise ValueError("instructions is required and cannot be empty")
        session = self._sessions.get(agent_id)
        if not session:
            raise ValueError(f"No active session for agent_id={agent_id}")
        await session.update({"messages": build_update_messages(instructions)})
