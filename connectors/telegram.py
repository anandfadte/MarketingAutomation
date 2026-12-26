"""Telegram Bot API approval and notification channel (Full Build).

Supports FastAPI webhook updates (`POST /webhooks/telegram`) and auto-started
polling mode (`TELEGRAM_USE_POLLING=true`) via `python-telegram-bot`.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
from typing import Any

from telegram import Bot, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from connectors.base import BaseConnector, ConnectorHealth
from core.approval import ApprovalBlocked, ClientPaused, ProposalAlreadyDecided, get_proposal, record_decision
from core.config import get_settings
from core.state import Proposal

logger = logging.getLogger(__name__)


class TelegramApprovalConnector(BaseConnector):
    """Sends approval-gated proposals to Telegram and handles Approve/Reject/Reason callbacks."""

    connector_name = "telegram"
    is_mock = False

    def __init__(self, bot_token: str | None = None, chat_id: str | None = None) -> None:
        settings = get_settings()
        try:
            from core.agency_config import get_agency_config
            db_token = get_agency_config("telegram_bot_token")
            db_chat  = get_agency_config("telegram_chat_id")
        except Exception:
            db_token = db_chat = ""
        self.bot_token = bot_token if bot_token is not None else (db_token or settings.telegram_bot_token)
        self.chat_id   = chat_id  if chat_id  is not None else (db_chat  or settings.telegram_chat_id)
        self.webhook_secret = settings.telegram_webhook_secret
        self._polling_app: Application | None = None

    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id and "your-telegram" not in self.bot_token)

    def has_valid_bot_token(self) -> bool:
        return bool(self.bot_token and "your-telegram" not in self.bot_token and ":" in self.bot_token)

    def health_check(self) -> ConnectorHealth:
        configured = self.is_configured()
        return ConnectorHealth(
            connector=self.connector_name,
            configured=configured,
            mock=False,
            healthy=configured,
            detail="Bot token and chat ID configured" if configured else "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID",
        )

    def fetch_data(self, **kwargs: Any) -> dict[str, Any]:
        return {"configured": self.is_configured(), "chat_id": self.chat_id}

    @staticmethod
    def format_proposal_message(proposal: Proposal) -> str:
        """Format any Proposal into a readable Telegram HTML message prefixed with bold customer name."""
        cust_label = html.escape(proposal.customer_name or f"Customer #{proposal.customer_id}")
        demo_tag = "[DEMO DATA] " if proposal.mock else ""
        title_esc = html.escape(proposal.title)
        summary_esc = html.escape(proposal.summary)
        diff = proposal.to_diff_text()
        # A whole page or keyword list would overrun Telegram's limit and fail to send. Escaping makes
        # text longer, so the limit is checked on the escaped form.
        keep = len(diff)
        while len(html.escape(diff[:keep])) > 2500:
            keep -= 100
        diff_esc = html.escape(diff[:keep].rstrip())
        if keep < len(diff):
            diff_esc += "\n… (open the dashboard to read all of it)"

        lines = [
            f"<b>[{cust_label}]</b> {demo_tag}{title_esc}",
            f"Agent: {html.escape(proposal.agent_name)} | Channel: {html.escape(proposal.channel)} | Action: {html.escape(proposal.action_type)}",
            "",
            f"Summary: {summary_esc}",
        ]
        if proposal.rationale:
            lines.append(f"Rationale: {html.escape(proposal.rationale)}")
        if diff_esc:
            lines.extend(["", "Proposed Changes:", f"<pre>{diff_esc}</pre>"])
        if proposal.impact_estimate:
            lines.append(f"Estimated Impact: {html.escape(proposal.impact_estimate)}")
        lines.append(
            f"Confidence: {int(proposal.confidence * 100)}% | Proposal ID: <code>{html.escape(proposal.proposal_id)}</code>"
        )
        if proposal.mock:
            lines.append("\n[Note: Generated from demo/mock data — not a live account write.]")
        return "\n".join(lines)

    @staticmethod
    def build_approval_keyboard(proposal_id: str) -> InlineKeyboardMarkup:
        """Create inline Approve / Reject / Reject + Reason buttons for a proposal."""
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("Approve", callback_data=f"approve:{proposal_id}"),
                    InlineKeyboardButton("Reject", callback_data=f"reject:{proposal_id}"),
                    InlineKeyboardButton("Reject + Reason", callback_data=f"reject_reason:{proposal_id}"),
                ]
            ]
        )

    async def send_proposal(self, proposal: Proposal, chat_id: str | None = None) -> int | None:
        """Send a proposal with Approve/Reject inline keyboard to Telegram."""
        target_chat = chat_id or self.chat_id
        text = self.format_proposal_message(proposal)
        if not self.is_configured() and not (self.bot_token and target_chat):
            logger.info("[Telegram dry-run] Would send proposal %s:\n%s", proposal.proposal_id, text)
            return None

        bot = Bot(token=self.bot_token)
        async with bot:
            msg = await bot.send_message(
                chat_id=target_chat,
                text=text[:4096],
                parse_mode=ParseMode.HTML,
                reply_markup=self.build_approval_keyboard(proposal.proposal_id),
            )
            return msg.message_id

    def send_proposal_sync(self, proposal: Proposal, chat_id: str | None = None) -> int | None:
        """Synchronous wrapper for sending a proposal from LangGraph nodes."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(asyncio.run, self.send_proposal(proposal, chat_id=chat_id)).result()

        return asyncio.run(self.send_proposal(proposal, chat_id=chat_id))

    async def send_digest(
        self,
        digest_text: str,
        chat_id: str | None = None,
        *,
        customer_name: str | None = None,
    ) -> list[int]:
        """Send a weekly digest summary (chunked to respect Telegram's 4096 char limit)."""
        target_chat = chat_id or self.chat_id
        prefix = f"<b>[{html.escape(customer_name)}]</b>\n" if customer_name else ""
        full_text = f"{prefix}{html.escape(digest_text)}" if customer_name else digest_text
        if not self.is_configured() and not (self.bot_token and target_chat):
            logger.info("[Telegram dry-run] Weekly digest:\n%s", full_text)
            return []

        bot = Bot(token=self.bot_token)
        message_ids: list[int] = []
        chunks = [full_text[i : i + 4000] for i in range(0, len(full_text), 4000)] or ["Empty digest."]
        async with bot:
            for chunk in chunks:
                msg = await bot.send_message(
                    chat_id=target_chat,
                    text=chunk,
                    parse_mode=ParseMode.HTML if customer_name else None,
                )
                message_ids.append(msg.message_id)
        return message_ids

    async def send_outcome_summary(
        self,
        *,
        customer_name: str,
        summary_text: str,
        chat_id: str | None = None,
    ) -> int | None:
        """Send a short 14-day outcome delta notification prefixed with bold customer name."""
        target_chat = chat_id or self.chat_id
        full_text = f"<b>[{html.escape(customer_name)}]</b> {html.escape(summary_text)}"
        if not self.is_configured() and not (self.bot_token and target_chat):
            logger.info("[Telegram dry-run] Outcome summary:\n%s", full_text)
            return None

        bot = Bot(token=self.bot_token)
        async with bot:
            msg = await bot.send_message(
                chat_id=target_chat,
                text=full_text[:4096],
                parse_mode=ParseMode.HTML,
            )
            return msg.message_id

    def send_outcome_summary_sync(
        self,
        *,
        customer_name: str,
        summary_text: str,
        chat_id: str | None = None,
    ) -> int | None:
        """Synchronous wrapper for sending a 14-day outcome summary."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                return pool.submit(
                    asyncio.run,
                    self.send_outcome_summary(customer_name=customer_name, summary_text=summary_text, chat_id=chat_id),
                ).result()

        return asyncio.run(
            self.send_outcome_summary(customer_name=customer_name, summary_text=summary_text, chat_id=chat_id)
        )

    async def send_text(self, text: str, *, parse_mode: str | None = None, chat_id: str | None = None) -> int:
        """Send a plain notification; raises RuntimeError when the bot token or chat id is missing."""
        target_chat = chat_id or self.chat_id
        if not self.has_valid_bot_token() or not target_chat:
            raise RuntimeError("Telegram is not configured (bot token / chat id missing).")
        bot = Bot(token=self.bot_token)
        async with bot:
            msg = await bot.send_message(chat_id=target_chat, text=text[:4096], parse_mode=parse_mode)
            return msg.message_id

    def handle_callback_payload(
        self,
        callback_data: str,
        actor: str = "telegram_user",
        *,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Process an Approve/Reject button tap, update Postgres, and resume the LangGraph run."""
        if ":" not in callback_data:
            raise ValueError(f"Invalid callback_data: {callback_data}")

        action, proposal_id = callback_data.split(":", 1)
        action = action.lower().strip()
        if action not in {"approve", "reject"}:
            raise ValueError(f"Unsupported callback action: {action}")

        existing = get_proposal(proposal_id)
        if existing is None:
            raise KeyError(f"Proposal '{proposal_id}' not found.")

        decision_notes = notes or f"Decided via Telegram inline button ({action})."
        updated = record_decision(
            proposal_id=proposal_id,
            decision=action,
            actor=actor,
            notes=decision_notes,
        )

        from agents.orchestrator import resume_proposal_decision

        resumed_state = resume_proposal_decision(
            thread_id=updated["thread_id"],
            proposal_id=proposal_id,
            decision=action,
            actor=actor,
            notes=decision_notes,
        )
        return {
            "proposal_id": proposal_id,
            "decision": action,
            "actor": actor,
            "notes": decision_notes,
            "proposal": get_proposal(proposal_id) or updated,
            "graph_resumed": resumed_state is not None,
        }

    def _decide_from_webhook(self, callback_data: str, actor: str, notes: str | None = None) -> dict[str, Any]:
        """A repeat tap must not return an error, or Telegram keeps redelivering the update."""
        try:
            return self.handle_callback_payload(callback_data, actor=actor, notes=notes)
        except ProposalAlreadyDecided as exc:
            return {"ignored": True, "reason": str(exc)}
        except ApprovalBlocked as exc:
            return {"ignored": True, "blocked": True, "paused": isinstance(exc, ClientPaused), "reason": str(exc)}

    async def process_webhook_update(self, update_json: dict[str, Any]) -> dict[str, Any]:
        """Process a raw Telegram webhook Update JSON payload."""
        # Support reply-with-reason messages even without live bot token
        msg_obj = update_json.get("message") or {}
        reply_to = msg_obj.get("reply_to_message") or {}
        reply_text = (msg_obj.get("text") or "").strip()
        if reply_to and reply_text:
            match = re.search(r"\[reject-reason:([^\]]+)\]", reply_to.get("text") or "")
            if match:
                pid = match.group(1).strip()
                user = msg_obj.get("from", {})
                actor = user.get("username") or str(user.get("id", "telegram_user"))
                return self._decide_from_webhook(f"reject:{pid}", f"telegram:{actor}", reply_text)

        if not self.bot_token:
            cq = update_json.get("callback_query")
            if cq and cq.get("data"):
                user = cq.get("from", {})
                actor = user.get("username") or str(user.get("id", "telegram_user"))
                cb_data = cq["data"]
                if cb_data.startswith("rrp:"):
                    from agents.review_reply_agent import handle_telegram_callback
                    handle_telegram_callback(cb_data)
                    return {"review_reply_callback": True}
                return self._decide_from_webhook(cb_data, f"telegram:{actor}")
            return {"ignored": True, "reason": "No callback_query in update"}

        bot = Bot(token=self.bot_token)
        update = Update.de_json(update_json, bot)
        if update is None or update.callback_query is None or not update.callback_query.data:
            return {"ignored": True, "reason": "Update has no callback_query"}

        cq = update.callback_query
        actor_name = cq.from_user.username or str(cq.from_user.id)

        if cq.data.startswith("reject_reason:"):
            pid = cq.data.split(":", 1)[1]
            async with bot:
                await bot.answer_callback_query(callback_query_id=cq.id, text="Reply with your rejection reason")
                if cq.message:
                    await bot.send_message(
                        chat_id=cq.message.chat_id,
                        text=f"Please reply to this message with the rejection reason for [reject-reason:{pid}]",
                        reply_markup=ForceReply(selective=True),
                    )
            return {"proposal_id": pid, "awaiting_reason": True}

        if cq.data.startswith("rrp:"):
            from agents.review_reply_agent import handle_telegram_callback, review_reply_block_reason, review_reply_outcome
            reason = review_reply_block_reason(cq.data)
            if reason:  # leave the buttons in place for later
                async with bot:
                    await bot.answer_callback_query(callback_query_id=cq.id, text=reason[:200], show_alert=True)
                return {"review_reply_callback": True, "paused": True, "reason": reason}
            handle_telegram_callback(cq.data)
            async with bot:
                await bot.answer_callback_query(callback_query_id=cq.id, text="Got it!")
                if cq.message:
                    action_word = review_reply_outcome(cq.data.split(":", 2)[-1])
                    orig = cq.message.text or ""
                    await bot.edit_message_text(
                        chat_id=cq.message.chat_id,
                        message_id=cq.message.message_id,
                        text=f"{orig}\n\n{action_word} by @{actor_name}",
                    )
            return {"review_reply_callback": True}

        result = self._decide_from_webhook(cq.data, f"telegram:{actor_name}")
        if result.get("ignored"):
            async with bot:
                text = result["reason"][:200] if result.get("blocked") else "This was already decided."
                await bot.answer_callback_query(callback_query_id=cq.id, text=text, show_alert=bool(result.get("blocked")))
            return result

        status_label = "APPROVED" if result["decision"] == "approve" else "REJECTED"
        async with bot:
            await bot.answer_callback_query(callback_query_id=cq.id, text=f"Proposal {status_label}")
            if cq.message:
                original = cq.message.text or ""
                await bot.edit_message_text(
                    chat_id=cq.message.chat_id,
                    message_id=cq.message.message_id,
                    text=f"{original}\n\nDecision: {status_label} by @{actor_name}",
                )
        return result

    def build_polling_application(self) -> Application:
        """Build a python-telegram-bot Application for local polling mode."""
        if not self.has_valid_bot_token():
            raise RuntimeError("A valid TELEGRAM_BOT_TOKEN is required to start Telegram polling.")

        app = ApplicationBuilder().token(self.bot_token).build()

        async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if update.message:
                app_name = get_settings().app_name
                await update.message.reply_text(
                    f"{app_name} approval bot is active.\n"
                    f"Your chat_id is: {update.effective_chat.id if update.effective_chat else 'unknown'}"
                )

        async def reject_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not update.message or not context.args or len(context.args) < 2:
                if update.message:
                    await update.message.reply_text("Usage: /reject <proposal_id> <reason>")
                return
            pid = context.args[0]
            reason = " ".join(context.args[1:]).strip()
            actor_name = update.effective_user.username or str(update.effective_user.id) if update.effective_user else "user"
            try:
                res = self.handle_callback_payload(f"reject:{pid}", actor=f"telegram:{actor_name}", notes=reason)
                await update.message.reply_text(f"Rejected {res['proposal_id']} with reason: {reason}")
            except Exception as exc:
                await update.message.reply_text(f"Failed to reject {pid}: {exc}")

        async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            cq = update.callback_query
            if not cq or not cq.data:
                return
            await cq.answer()
            actor_name = cq.from_user.username or str(cq.from_user.id)
            if cq.data.startswith("reject_reason:"):
                pid = cq.data.split(":", 1)[1]
                if cq.message:
                    await cq.message.reply_text(
                        f"Reply to this message with your rejection reason for [reject-reason:{pid}]",
                        reply_markup=ForceReply(selective=True),
                    )
                return

            if cq.data.startswith("rrp:"):
                from agents.review_reply_agent import handle_telegram_callback, review_reply_block_reason, review_reply_outcome
                reason = review_reply_block_reason(cq.data)
                if reason:
                    if cq.message:
                        await cq.message.reply_text(reason)
                    return
                await asyncio.to_thread(handle_telegram_callback, cq.data)
                if cq.message:
                    outcome = review_reply_outcome(cq.data.split(":", 2)[-1])
                    await cq.edit_message_text(text=f"{cq.message.text or ''}\n\n{outcome} by @{actor_name}")
                return

            try:
                result = self.handle_callback_payload(cq.data, actor=f"telegram:{actor_name}")
                status_label = "APPROVED" if result["decision"] == "approve" else "REJECTED"
                if cq.message:
                    await cq.edit_message_text(
                        text=f"{cq.message.text or ''}\n\nDecision: {status_label} by @{actor_name}"
                    )
            except ApprovalBlocked as exc:
                if cq.message:
                    await cq.message.reply_text(str(exc))
            except Exception as exc:
                logger.exception("Error processing Telegram callback: %s", exc)
                if cq.message:
                    await cq.message.reply_text(f"Error processing decision: {exc}")

        async def on_reply_reason(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not update.message or not update.message.reply_to_message or not update.message.text:
                return
            parent_text = update.message.reply_to_message.text or ""
            match = re.search(r"\[reject-reason:([^\]]+)\]", parent_text)
            if not match:
                return
            pid = match.group(1).strip()
            reason = update.message.text.strip()
            actor_name = update.effective_user.username or str(update.effective_user.id) if update.effective_user else "user"
            try:
                self.handle_callback_payload(f"reject:{pid}", actor=f"telegram:{actor_name}", notes=reason)
                await update.message.reply_text(f"Rejected proposal {pid} with reason: {reason}")
            except Exception as exc:
                await update.message.reply_text(f"Error rejecting {pid}: {exc}")

        app.add_handler(CommandHandler("start", start_cmd))
        app.add_handler(CommandHandler("reject", reject_cmd))
        app.add_handler(CallbackQueryHandler(on_button))
        app.add_handler(MessageHandler(filters.REPLY & filters.TEXT & ~filters.COMMAND, on_reply_reason))
        return app

    async def start_polling(self) -> Application:
        """Initialize and start non-blocking Telegram polling inside FastAPI's event loop."""
        app = self.build_polling_application()
        await app.initialize()
        await app.start()
        if app.updater is not None:
            await app.updater.start_polling(drop_pending_updates=True)
        self._polling_app = app
        logger.info("Telegram polling started.")
        return app

    async def stop_polling(self) -> None:
        """Gracefully stop background Telegram polling."""
        app = self._polling_app
        if app is None:
            return
        try:
            if app.updater is not None and app.updater.running:
                await app.updater.stop()
            await app.stop()
            await app.shutdown()
        finally:
            self._polling_app = None
            logger.info("Telegram polling stopped.")


def send_telegram_message(text: str, parse_mode: str | None = None) -> int:
    """Send a notification via the agency Telegram bot (sync). Raises if Telegram is not configured."""
    connector = TelegramApprovalConnector()
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(connector.send_text(text, parse_mode=parse_mode))

    import concurrent.futures

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, connector.send_text(text, parse_mode=parse_mode)).result()
