from __future__ import annotations

from collections.abc import Callable
import html
import logging
import queue
import threading
import time as time_module
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Any

import requests

from .record import estimate_costs

LOG = logging.getLogger(__name__)


def _ist_time(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%d %b %Y, %H:%M:%S IST")
    return html.escape(str(value))


def _iso_time(value: Any) -> str:
    """An ISO timestamp string (or datetime) as IST text; '' when missing."""
    if not value:
        return ""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return html.escape(value)
    return _ist_time(value)


def _optional(label: str, value: Any) -> str:
    return f"<b>{label}:</b> {html.escape(str(value))}\n" if value is not None and value != "" else ""


# Trade notifications: only exits that book a loss after charges (full or partial) are sent.
# Entry fills, profitable partials and target / profit exits stay silent.
ORDER_NOTIFY_ENTRIES = False


def _net_pnl(gross: Any, entry_price: Any, exit_price: Any, quantity: Any,
             symbol: str | None, strategy_name: str | None) -> float | None:
    """Gross P/L less the estimated charges for the exited quantity (entry and exit order,
    the record pages' rates). Without an entry price there is no estimate: gross is used."""
    try:
        gross = float(gross)
    except (TypeError, ValueError):
        return None
    try:
        entry, exit_, qty = float(entry_price), float(exit_price), int(quantity)
    except (TypeError, ValueError):
        return gross
    if qty <= 0 or entry <= 0:
        return gross
    index = "SENSEX" if "SENSEX" in f"{symbol or ''} {strategy_name or ''}".upper() else "NIFTY"
    return gross - estimate_costs({"entry": entry, "exit": exit_, "quantity": qty, "index": index})


def _books_loss(net: float | None) -> bool:
    return net is not None and net < 0


class TelegramBot:
    """Non-blocking Telegram notifier and interactive control listener."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        status_provider: Callable[[], dict[str, Any]],
        control_dispatcher: Callable[[str, dict[str, Any]], dict[str, Any]],
        api_base_url: str = "https://api.telegram.org",
        session: requests.Session | None = None,
    ):
        self.bot_token = bot_token.strip()
        self.chat_id = str(chat_id).strip()
        self.status_provider = status_provider
        self.control = control_dispatcher
        self.base_url = f"{api_base_url.rstrip('/')}/bot{self.bot_token}"
        self.session = session or requests.Session()

        self._outbound_queue: queue.Queue[str] = queue.Queue(maxsize=1000)
        self._stop_event = threading.Event()
        self._sender_thread: threading.Thread | None = None
        self._listener_thread: threading.Thread | None = None
        self._last_update_id = 0
        self._muted = False
        self._alert_times: dict[tuple[str, str], float] = {}

    @property
    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def start(self) -> None:
        if not self.is_configured:
            LOG.info("Telegram integration is disabled (missing token or chat ID)")
            return
        self._stop_event.clear()
        self._sender_thread = threading.Thread(
            target=self._sender_loop, name="telegram-sender", daemon=True
        )
        self._listener_thread = threading.Thread(
            target=self._listener_loop, name="telegram-listener", daemon=True
        )
        self._sender_thread.start()
        self._listener_thread.start()
        LOG.info("Telegram notifier and command listener started")

    def stop(self) -> None:
        self._stop_event.set()
        if self._sender_thread and self._sender_thread.is_alive():
            self._sender_thread.join(timeout=15)
        if self._listener_thread and self._listener_thread.is_alive():
            self._listener_thread.join(timeout=3)

    @property
    def muted(self) -> bool:
        return self._muted

    def set_muted(self, muted: bool, *, discard_pending: bool = False) -> None:
        self._muted = bool(muted)
        if discard_pending:
            while True:
                try:
                    self._outbound_queue.get_nowait()
                except queue.Empty:
                    break

    def send(self, message: str, *, force: bool = False) -> None:
        """Enqueue message for non-blocking outbound delivery."""
        if not self.is_configured or (self._muted and not force):
            return
        try:
            self._outbound_queue.put_nowait(message)
        except queue.Full:
            LOG.warning("Telegram outbound queue full; dropping notification")

    def _sender_loop(self) -> None:
        while not self._stop_event.is_set() or not self._outbound_queue.empty():
            try:
                message = self._outbound_queue.get(timeout=0.5)
            except queue.Empty:
                continue

            sent = False
            for attempt in range(3):
                try:
                    resp = self.session.post(
                        f"{self.base_url}/sendMessage",
                        json={
                            "chat_id": self.chat_id,
                            "text": message,
                            "parse_mode": "HTML",
                            "disable_web_page_preview": True,
                        },
                        timeout=8,
                    )
                    if resp.status_code == 200:
                        sent = True
                        break
                    LOG.warning("Telegram sendMessage returned %s: %s", resp.status_code, resp.text[:200])
                except requests.RequestException as exc:
                    LOG.warning("Telegram sendMessage attempt %d failed: %s", attempt + 1, exc)
                time_module.sleep(1)

            if not sent:
                LOG.error("Failed to send Telegram message after 3 attempts: %s", message[:80])

    def _listener_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                resp = self.session.get(
                    f"{self.base_url}/getUpdates",
                    params={
                        "offset": self._last_update_id + 1,
                        "timeout": 15,
                        "allowed_updates": ["message"],
                    },
                    timeout=20,
                )
                if resp.status_code != 200:
                    time_module.sleep(3)
                    continue

                data = resp.json()
                for update in data.get("result", []):
                    update_id = update.get("update_id", 0)
                    if update_id > self._last_update_id:
                        self._last_update_id = update_id

                    msg = update.get("message", {})
                    self._handle_incoming_message(msg)
            except requests.RequestException as exc:
                LOG.debug("Telegram polling transient error: %s", exc)
                time_module.sleep(3)
            except Exception as exc:
                LOG.exception("Unexpected error in Telegram polling: %s", exc)
                time_module.sleep(3)

    def _handle_incoming_message(self, msg: dict[str, Any]) -> None:
        sender_id = str(msg.get("chat", {}).get("id", ""))
        text = str(msg.get("text", "")).strip()
        if not text:
            return

        # Bank-grade security: strictly reject any unauthorized chat ID
        if sender_id != self.chat_id:
            LOG.warning("Unauthorized Telegram command attempt from chat_id %s: %s", sender_id, text)
            return

        reply = self._dispatch_command(text)
        if reply:
            self.send(reply, force=True)

    def _dispatch_command(self, text: str) -> str:
        parts = text.split()
        cmd = parts[0].lower().split("@")[0]  # strip @botname if sent in groups

        if cmd in {"/start", "/help"}:
            return (
                "🤖 <b>NIFTY Quick Scalp Bot Commands</b>\n\n"
                "📊 <b>Monitoring:</b>\n"
                "/status — Live market state, active position & P/L\n\n"
                "⚙️ <b>Parameters (Flat Only):</b>\n"
                "/lots &lt;N&gt; — Set lots (e.g. <code>/lots 2</code>)\n"
                "/target &lt;pts&gt; — Set target points (e.g. <code>/target 10</code>)\n\n"
                "🚨 <b>Controls:</b>\n"
                "/pause — Pause new entry signals\n"
                "/resume — Resume entry signals\n"
                "/halt — Stop feeds, entries and automatic Telegram alerts\n"
                "/monitor — Resume feeds/alerts; strategies remain paused\n"
                "/kill — Emergency exit bot position & pause\n\n"
                "🔑 <b>Dhan access token:</b>\n"
                "/token — Expiry, last renewal and any error\n"
                "/renewtoken — Renew the token now (market hours: <code>/renewtoken confirm</code>)\n"
                "/reloadtoken — Re-initialize from the saved token file (<code>force</code> to reconnect anyway)"
            )

        if cmd == "/status":
            return self._format_status_reply()

        if cmd == "/pause":
            res = self.control("pause", {})
            if res.get("ok"):
                return "⏸️ <b>New entries PAUSED.</b>"
            return f"❌ Failed to pause: {res.get('error')}"

        if cmd == "/resume":
            res = self.control("resume", {})
            if res.get("ok"):
                return "▶️ <b>Entries RESUMED.</b>"
            return f"❌ Failed to resume: {res.get('error')}"

        if cmd == "/halt":
            res = self.control("emergency_halt", {})
            if res.get("ok"):
                return "🛑 <b>BOT HALTED.</b> Feeds and automatic alerts stopped; dashboard remains available."
            return f"❌ Failed to halt: {res.get('error')}"

        if cmd == "/monitor":
            res = self.control("resume_monitoring", {})
            if res.get("ok"):
                return "👁️ <b>MONITORING RESUMED.</b> Strategies remain paused."
            return f"❌ Failed to resume monitoring: {res.get('error')}"

        if cmd == "/kill":
            res = self.control("kill", {})
            if res.get("ok"):
                return "🛑 <b>EMERGENCY EXIT EXECUTED:</b> Position closed at market & entries paused."
            return f"❌ Failed to exit: {res.get('error')}"

        if cmd == "/token":
            return self._format_token_status(self.control("token_status", {}))

        if cmd == "/renewtoken":
            confirm = len(parts) > 1 and parts[1].lower() in {"confirm", "yes", "now"}
            res = self.control("renew_token_now", {"confirm": confirm, "source": "Telegram"})
            if res.get("ok"):
                return f"🔄 <b>Token renewal:</b> {html.escape(str(res.get('message', 'started')))}"
            return f"⚠️ <b>Token not renewed:</b> {html.escape(str(res.get('error')))}"

        if cmd == "/reloadtoken":
            force = len(parts) > 1 and parts[1].lower() == "force"
            res = self.control("reload_access_token", {"force": force})
            if res.get("ok"):
                valid = res.get("token_validity")
                return ("✅ <b>Dhan token:</b> " + html.escape(str(res.get("message", "re-initialized")))
                        + (f"\n<b>Valid until:</b> {html.escape(str(valid))}" if valid else ""))
            return f"❌ <b>Token reload failed:</b> {html.escape(str(res.get('error')))}"

        if cmd in {"/lots", "/target"}:
            if len(parts) < 2:
                return f"⚠️ Usage: <code>{cmd} &lt;value&gt;</code>"
            return self._handle_parameter_update(cmd, parts[1])

        return f"❓ Unknown command: <code>{html.escape(cmd)}</code>. Send /help for command list."

    @staticmethod
    def _format_token_status(res: dict[str, Any]) -> str:
        if not res.get("ok"):
            return f"❌ Token status unavailable: {html.escape(str(res.get('error')))}"
        left = res.get("minutes_left")
        left_text = "unknown" if left is None else ("expired" if left <= 0 else f"{left // 60}h {left % 60:02d}m")
        lines = [
            "🔑 <b>Dhan access token</b>",
            f"• <b>Working:</b> {'yes ✅' if res.get('credentials_ready') else 'no — Dhan rejects it ❌'}",
            f"• <b>Expires:</b> {_iso_time(res.get('token_expires_at')) or 'unknown'} ({left_text} left)",
            f"• <b>Last renewed:</b> {_iso_time(res.get('last_renewed_at')) or 'not since the last restart'}",
        ]
        if res.get("renewal_running"):
            lines.append("• A renewal is running now")
        if res.get("renewed_token_pending"):
            lines.append("• A renewed token is saved and waiting to be applied (/reloadtoken applies it)")
        if res.get("last_error"):
            lines.append(f"• <b>Last error:</b> {html.escape(str(res.get('last_error')))}")
        if res.get("operational_halted"):
            lines.append("• Emergency halt is active; renewals still run")
        lines.append("Renewal is automatic outside 09:00–15:40 once 12 h or less remain. "
                     "/renewtoken retries now · /reloadtoken re-reads the saved token.")
        return "\n".join(lines)

    def _format_status_reply(self) -> str:
        s = self.status_provider()
        mode_str = str(s.get("mode", "paper")).upper()
        phase = s.get("phase", "UNKNOWN")
        pnl = float(s.get("realized_pnl", 0.0))
        pnl_icon = "🟢" if pnl >= 0 else "🔴"
        feed = "Connected 🟢" if s.get("market_feed_connected") else "Disconnected 🔴"
        entry_state = "Paused ⏸️" if s.get("manual_paused") else "Enabled ✅"

        pos = s.get("position")
        if pos:
            pos_pnl = (float(pos.get("last_price", 0)) - float(pos.get("entry_price", 0))) * int(pos.get("quantity", 0))
            pos_icon = "🟢" if pos_pnl >= 0 else "🔴"
            pos_text = (
                f"<b>Active Position:</b> {pos.get('side')} {pos.get('strike')}\n"
                f"• Lots/Qty: {pos.get('lots')}L ({pos.get('quantity')} qty)\n"
                f"• Entry Price: ₹{pos.get('entry_price'):.2f}\n"
                f"• LTP: ₹{pos.get('last_price', 0):.2f}\n"
                f"• Target: ₹{pos.get('target_price'):.2f}\n"
                f"• Hard Stop: ₹{pos.get('hard_stop_price'):.2f}\n"
                f"• Open P/L: {pos_icon} <b>₹{pos_pnl:+.2f}</b>"
            )
        else:
            pos_text = "<b>Position:</b> Flat"

        params = s.get("parameters", {})
        return (
            f"📊 <b>NIFTY Quick Scalp Status ({mode_str})</b>\n\n"
            f"• <b>Phase:</b> <code>{phase}</code>\n"
            f"• <b>Feed:</b> {feed}\n"
            f"• <b>Entries:</b> {entry_state}\n"
            f"• <b>Realized Day P/L:</b> {pnl_icon} <b>₹{pnl:+.2f}</b>\n\n"
            f"{pos_text}\n\n"
            f"⚙️ <b>Settings:</b>\n"
            f"• Lots: {params.get('lots', 1)} | Initial SL: {params.get('initial_stop_points', 10):.1f} pts | "
            f"VWAP trail after {params.get('trailing_activation_minutes', 1)} completed min | "
            f"Target: {params.get('target_points', 10):.1f} pts"
        )

    def _handle_parameter_update(self, cmd: str, raw_value: str) -> str:
        s = self.status_provider()
        params = s.get("parameters", {})
        lots = params.get("lots", 1)
        target = params.get("target_points", 10.0)

        try:
            if cmd == "/lots":
                val = int(raw_value)
                if val < 1 or val > 100:
                    return "❌ Lots must be between 1 and 100."
                lots = val
            elif cmd == "/risk":
                return "❌ Strategy 1 uses its fixed 10-point stop; rupee risk is not configurable."
            elif cmd == "/target":
                val = float(raw_value)
                if val <= 0 or val > 1_000:
                    return "❌ Target points must be positive."
                target = val
        except ValueError:
            return f"❌ Invalid numerical value: <code>{html.escape(raw_value)}</code>"

        res = self.control("settings", {
            "lots": lots,
            "target_points": target,
        })
        if res.get("ok"):
            return (
                "✅ <b>Settings Updated Successfully:</b>\n"
                f"• Lots: <b>{lots}</b>\n"
                f"• Target: <b>{target:.1f} pts</b>"
            )
        return f"❌ Settings rejected: {res.get('error')}"

    # Notification Dispatches
    def notify_session_prepared(
        self,
        expiry: Any,
        spot_close: float,
        call_strike: float,
        call_trigger: float,
        put_strike: float,
        put_trigger: float,
        lots: int,
        mode: str,
    ) -> None:
        return

    def notify_entry_filled(
        self,
        side: str,
        strike: float,
        lots: int,
        quantity: int,
        entry_price: float,
        target_price: float,
        hard_stop_price: float,
        mode: str,
        strategy_name: str = "09:15 Quick Scalp",
        symbol: str | None = None,
        entry_time: Any = None,
        trade_id: str | None = None,
        expiry: Any = None,
        product_type: str | None = None,
        entry_order_id: str | None = None,
        protective_order_id: str | None = None,
        signal_reference: float | None = None,
    ) -> None:
        # Order notifications are sent only when a loss is booked; entries are not notified.
        if not ORDER_NOTIFY_ENTRIES or str(mode).lower() != "live":
            return
        message = (
            f"🔵 🔹 <b>LIVE TRADE OPENED | {html.escape(strategy_name)}</b>\n"
            + _optional("Trade", trade_id)
            + f"<b>Contract:</b> {html.escape(symbol or f'NIFTY {strike:g} {side}')} ({html.escape(side)})\n"
            + _optional("Expiry", expiry)
            + _optional("Product", product_type)
            + f"<b>Size:</b> {lots} lot(s), {quantity} qty\n"
            + f"<b>Fill:</b> ₹{entry_price:.2f}\n"
            + (f"<b>Filled at:</b> {_ist_time(entry_time)}\n" if entry_time else "")
            + f"<b>Target:</b> ₹{target_price:.2f} ({target_price - entry_price:+.2f} points)\n"
            + f"<b>Initial stop:</b> ₹{hard_stop_price:.2f} ({hard_stop_price - entry_price:+.2f} points)\n"
            + (f"<b>Signal reference:</b> ₹{signal_reference:.2f}\n" if signal_reference is not None else "")
            + _optional("Entry order", entry_order_id)
            + _optional("Protective order", protective_order_id)
        )
        self.send(message)

    def notify_exit_filled(
        self,
        side: str,
        strike: float,
        quantity: int,
        exit_price: float,
        reason: str,
        trade_pnl: float,
        day_pnl: float,
        mode: str,
        strategy_name: str = "09:15 Quick Scalp",
        symbol: str | None = None,
        entry_price: float | None = None,
        entry_time: Any = None,
        exit_time: Any = None,
        trade_id: str | None = None,
        expiry: Any = None,
        product_type: str | None = None,
        lots: int | None = None,
        entry_order_id: str | None = None,
        exit_order_id: str | None = None,
    ) -> None:
        net = _net_pnl(trade_pnl, entry_price, exit_price, quantity, symbol, strategy_name)
        if str(mode).lower() != "live" or not _books_loss(net):
            return
        duration = ""
        if isinstance(entry_time, datetime) and isinstance(exit_time, datetime):
            elapsed = max(0, int((exit_time - entry_time).total_seconds()))
            minutes, seconds = divmod(elapsed, 60)
            duration = f"<b>Held:</b> {minutes}m {seconds}s\n"
        move = f"<b>Move:</b> {exit_price - entry_price:+.2f} points\n" if entry_price is not None else ""
        exit_icon = "🟢 ✅" if trade_pnl > 0 else "🔴 🛑" if trade_pnl < 0 else "⚪"
        message = (
            f"{exit_icon} <b>LIVE TRADE CLOSED | {html.escape(strategy_name)}</b>\n"
            + _optional("Trade", trade_id)
            + f"<b>Contract:</b> {html.escape(symbol or f'NIFTY {strike:g} {side}')} ({html.escape(side)})\n"
            + _optional("Expiry", expiry)
            + _optional("Product", product_type)
            + (f"<b>Lots:</b> {lots}\n" if lots is not None else "")
            + f"<b>Exited:</b> {quantity} qty\n"
            + (f"<b>Entry:</b> ₹{entry_price:.2f}\n" if entry_price is not None else "")
            + (f"<b>Entry at:</b> {_ist_time(entry_time)}\n" if entry_time else "")
            + f"<b>Exit:</b> ₹{exit_price:.2f}\n"
            + (f"<b>Exit at:</b> {_ist_time(exit_time)}\n" if exit_time else "")
            + duration
            + f"<b>Reason:</b> {html.escape(reason)}\n"
            + move
            + f"<b>Gross P/L (before charges):</b> ₹{trade_pnl:+.2f}\n"
            + f"<b>Net P/L (after est. charges):</b> ₹{net:+.2f}\n"
            + f"<b>Strategy live day gross P/L:</b> ₹{day_pnl:+.2f}\n"
            + _optional("Entry order", entry_order_id)
            + _optional("Exit order", exit_order_id)
        )
        self.send(message)

    def notify_partial_exit_filled(
        self,
        side: str,
        strike: float,
        sold_quantity: int,
        remaining_quantity: int,
        exit_price: float,
        reason: str,
        trade_pnl: float,
        mode: str,
        strategy_name: str = "NIFTY VWMA 3/3 Scalp",
        symbol: str | None = None,
        entry_price: float | None = None,
        entry_time: Any = None,
        exit_time: Any = None,
        trade_id: str | None = None,
        sold_lots: int | None = None,
        remaining_lots: int | None = None,
        day_pnl: float | None = None,
        exit_order_id: str | None = None,
    ) -> None:
        net = _net_pnl(trade_pnl, entry_price, exit_price, sold_quantity, symbol, strategy_name)
        if str(mode).lower() != "live" or not _books_loss(net):
            return
        sym_str = symbol or f"NIFTY {side} {strike:g}"
        pnl_icon = "🟢" if trade_pnl > 0 else "🔴" if trade_pnl < 0 else "⚪"
        outcome = "PROFIT" if trade_pnl > 0 else "LOSS" if trade_pnl < 0 else "FLAT"
        move = exit_price - entry_price if entry_price is not None else None
        duration = ""
        if isinstance(entry_time, datetime) and isinstance(exit_time, datetime):
            elapsed = max(0, int((exit_time - entry_time).total_seconds()))
            minutes, seconds = divmod(elapsed, 60)
            duration = f"<b>Held:</b> {minutes}m {seconds}s\n"

        sold_size = f"{sold_lots} lot(s) / {sold_quantity} qty" if sold_lots is not None else f"{sold_quantity} qty"
        remaining_size = (
            f"{remaining_lots} lot(s) / {remaining_quantity} qty"
            if remaining_lots is not None else f"{remaining_quantity} qty"
        )
        msg = (
            f"{pnl_icon} <b>PARTIAL EXIT FILLED | {html.escape(strategy_name)}</b>\n"
            f"<b>Result:</b> {outcome} · <b>LIVE</b>\n\n"
            + _optional("Trade", trade_id)
            + f"<b>Contract:</b> {html.escape(sym_str)} ({html.escape(side)})\n"
            + f"<b>Exited:</b> {sold_size}\n"
            + (f"<b>Entry:</b> ₹{entry_price:.2f}\n" if entry_price is not None else "")
            + f"<b>Exit:</b> ₹{exit_price:.2f}\n"
            + (f"<b>Move captured:</b> {move:+.2f} points\n" if move is not None else "")
            + f"<b>Gross partial P/L:</b> ₹{trade_pnl:+.2f}\n"
            + f"<b>Net partial P/L (after est. charges):</b> ₹{net:+.2f}\n"
            + (f"<b>Strategy live day gross P/L:</b> ₹{day_pnl:+.2f}\n" if day_pnl is not None else "")
            + f"\n<b>Position remaining:</b> {remaining_size}\n"
            + f"<b>Reason:</b> {html.escape(reason)}\n"
            + (f"<b>Filled at:</b> {_ist_time(exit_time)}\n" if exit_time else "")
            + duration
            + _optional("Exit order", exit_order_id)
        )
        self.send(msg)

    def notify_token(self, title: str, detail: str) -> None:
        """Dhan token notices: always sent, even while routine alerts are muted by a halt."""
        msg = (
            f"<b>DHAN TOKEN | {html.escape(title)}</b>\n"
            f"<b>At:</b> {_ist_time(datetime.now(ZoneInfo('Asia/Kolkata')))}\n"
            f"{html.escape(detail)}"
        )
        self.send(msg, force=True)

    def notify_alert(self, title: str, detail: str, *, mode: str = "live") -> None:
        if str(mode).lower() != "live":
            return
        now = time_module.monotonic()
        key = (str(mode).lower(), str(title))
        if now - self._alert_times.get(key, -10_000.0) < 300:
            return
        self._alert_times[key] = now
        msg = (
            f"<b>LIVE ALERT | {html.escape(title)}</b>\n"
            f"<b>At:</b> {_ist_time(datetime.now(ZoneInfo('Asia/Kolkata')))}\n"
            f"{html.escape(detail)}"
        )
        self.send(msg)
