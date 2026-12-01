"""
goals/g13_coordinator_transfer.py  —  Goal 13: Coordinator Transfer & Call Control

Actions:
  ├── transfer_to_coordinator()  dials human HR coordinator into the call
  └── end_call()                 hangs up the phone line cleanly after closing
"""

import asyncio
import logging
import os
import time
from datetime import timedelta
from typing import Any
from goals.base import GoalService, GoalMeta, function_tool, RunContext
from manage_blocked_numbers import is_number_blocked

logger = logging.getLogger("goals.g13_coordinator")

COORDINATOR_PHONE_NUMBER = os.environ.get("COORDINATOR_PHONE_NUMBER", "+918925355704")
COORDINATOR_DIAL_TIMEOUT_SECONDS = int(os.environ.get("COORDINATOR_DIAL_TIMEOUT_SECONDS", "30"))
SIP_CALLER_ID = os.environ.get("SIP_CALLER_ID", "+918035315803")



class CoordinatorTransferService(GoalService):
    """
    Goal 13 — Coordinator Transfer & Call Control

    Actions:
      ├── transfer_to_coordinator()   dials human HR coordinator into current room
      └── end_call()                  hangs up phone line after goodbye
    """

    meta = GoalMeta(
        id="g13_coordinator",
        name="Coordinator Transfer & Call Flow",
        description="Transfers calls to human HR coordinator and cleanly terminates calls.",
        trigger_phrases=[
            "talk to coordinator",
            "transfer me",
            "speak to human",
            "connect to hr",
            "coordinator",
            "representative",
            "agent",
            "bye",
            "goodbye",
            "end call",
        ],
    )

    def __init__(self, job_ctx: Any = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.job_ctx = job_ctx

    @function_tool
    async def transfer_to_coordinator(self, context: RunContext) -> str:
        """Transfer the call to a human HR coordinator after the caller confirms they wish to proceed."""
        self.log_action("transfer_to_coordinator")
        coord_num = os.environ.get("COORDINATOR_PHONE_NUMBER", COORDINATOR_PHONE_NUMBER)

        if is_number_blocked(coord_num):
            logger.warning(f"🚫 Coordinator transfer blocked: {coord_num} is in blocklist.")
            return "The transfer cannot be completed because the coordinator's number is currently blocked."

        if not self.job_ctx or not getattr(self.job_ctx, "room", None):
            return "Call context is unavailable. Unable to complete live transfer at this moment."

        room = self.job_ctx.room
        identity = f"coordinator-{int(time.time())}"

        # Check recording mode: if cutoff, stop recording before dialing coordinator
        rec_mode = os.environ.get("RECORDING_COORDINATOR_MODE", "record_all").strip().lower()
        if rec_mode == "cutoff" and getattr(context.session, "recorder", None):
            logger.info("🛑 [Transfer] Mode is 'cutoff': stopping recorder before coordinator pick.")
            await context.session.recorder.stop()

        timeout_sec = int(os.environ.get("COORDINATOR_DIAL_TIMEOUT_SECONDS", str(COORDINATOR_DIAL_TIMEOUT_SECONDS)))
        caller_id = os.environ.get("SIP_CALLER_ID", SIP_CALLER_ID)
        trunk_id = os.environ.get("SIP_OUTBOUND_TRUNK_ID", OUTBOUND_TRUNK_ID)

        # Underlying session is an Asterisk telephony session
        telephony_session = getattr(context, "session", None)
        if telephony_session and hasattr(telephony_session, "transfer_call"):
            logger.info(f"🔀 [Transfer] Asterisk telephony session detected. Calling transfer_call({coord_num})...")
            transfer_ok = await telephony_session.transfer_call(coord_num)
            if not transfer_ok:
                logger.warning(f"⚠️ [Transfer] Asterisk transfer to {coord_num} failed.")
                return (
                    f"The coordinator at {coord_num} could not be reached right now. "
                    "Apologise to the caller and say: 'The HR coordinator is currently unavailable. "
                    "I can raise an HR ticket for your query so they can call you back, or I can help you with anything else. "
                    "Which would you prefer?'"
                )
        else:
            logger.warning(f"⚠️ [Transfer] No active telephony session found for transfer.")
            return "Call transfer service is currently unavailable."

        logger.info(f"✅ [Transfer] Coordinator answered: {coord_num} joined room {room.name}")
        if hasattr(context, "session") and context.session:
            setattr(context.session, "coordinator_connected", True)
            try:
                handle = context.session.say(
                    "Connecting you to the coordinator now.",
                    allow_interruptions=False,
                )
                await handle.wait_for_playout()
                if hasattr(context.session, "input"):
                    context.session.input.set_audio_enabled(False)
                if hasattr(context.session, "output"):
                    context.session.output.set_audio_enabled(False)
            except Exception as se:
                logger.debug(f"[Transfer] Session handoff notice: {se}")

        return (
            "Coordinator connected and the handoff line has already been "
            "spoken by this tool. The agent is now muted at the code "
            "level -- do not attempt to say anything else."
        )

    @function_tool
    async def end_call(self, context: RunContext) -> str:
        """Terminates and hangs up the phone call after saying goodbye."""
        self.log_action("end_call")
        telephony_session = getattr(context, "session", None)
        if telephony_session and hasattr(telephony_session, "hangup"):
            logger.info("📴 [end_call] Asterisk telephony session confirmed. Session handles farewell playout, cut tone, and ARI hangup.")
            return "Call termination confirmed. Deliver your warm, concise spoken closing to the caller now (e.g. 'Thank you for calling HR. Have a great day!')."

        await context.wait_for_playout()
        if self.job_ctx and getattr(self.job_ctx, "room", None):
            try:
                for p in list(self.job_ctx.room.remote_participants.values()):
                    if p.identity.startswith("sip_") or "participant" in p.identity.lower():
                        logger.info(f"📴 [Hangup] Disconnecting participant {p.identity}")
                        await self.job_ctx.room.local_participant.disconnect()
                        break
                await self.job_ctx.disconnect()
            except Exception as e:
                logger.debug(f"[Hangup] Cleanup error (safe to ignore): {e}")
        return "Call disconnected."
