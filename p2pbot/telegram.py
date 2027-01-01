"""Telegram alerts, commands, and inline button dashboard."""

import logging
from typing import Any, Callable

import requests

log = logging.getLogger(__name__)

InlineKeyboard = list[list[dict[str, str]]]
CommandResult = str | tuple[str, InlineKeyboard | None]


class Telegram:
    def __init__(self, bot_token: str, chat_id: str, session: requests.Session | None = None):
        self.base = f"https://api.telegram.org/bot{bot_token}"
        self.chat_id = str(chat_id)
        self.http = session or requests.Session()
        self._offset = 0

    def send(self, text: str, buttons: InlineKeyboard | None = None) -> None:
        payload: dict[str, Any] = {"chat_id": self.chat_id, "text": text}
        if buttons:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        try:
            self.http.post(self.base + "/sendMessage", json=payload, timeout=15).raise_for_status()
        except requests.RequestException as exc:
            # An alert failing must never crash the bot.
            log.error("Telegram send failed: %s", exc)

    def edit_message(self, message_id: int, text: str, buttons: InlineKeyboard | None = None) -> None:
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "message_id": message_id,
            "text": text,
        }
        if buttons is not None:
            payload["reply_markup"] = {"inline_keyboard": buttons}
        try:
            resp = self.http.post(self.base + "/editMessageText", json=payload, timeout=15)
            # Telegram returns 400 "message is not modified" if the dashboard didn't change.
            if resp.status_code == 400 and "not modified" in (resp.text or "").lower():
                return
            resp.raise_for_status()
        except requests.RequestException as exc:
            log.warning("Telegram editMessageText failed: %s", exc)

    def answer_callback(self, callback_query_id: str, text: str = "") -> None:
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:200]
        try:
            self.http.post(self.base + "/answerCallbackQuery", json=payload, timeout=15).raise_for_status()
        except requests.RequestException as exc:
            log.warning("Telegram answerCallbackQuery failed: %s", exc)

    def handle_commands(
        self,
        handlers: dict[str, Callable[[str], CommandResult]],
        on_callback: Callable[[str, int], str] | None = None,
    ) -> None:
        """Answer commands and inline button taps from YOUR chat only."""
        try:
            resp = self.http.get(self.base + "/getUpdates",
                                 params={"offset": self._offset, "timeout": 0}, timeout=15)
            resp.raise_for_status()
            updates = resp.json().get("result", [])
        except requests.RequestException as exc:
            log.warning("Telegram getUpdates failed: %s", exc)
            return
        for update in updates:
            self._offset = update["update_id"] + 1
            callback = update.get("callback_query")
            if callback:
                msg = callback.get("message") or {}
                if str(msg.get("chat", {}).get("id")) != self.chat_id:
                    continue
                toast = ""
                if on_callback:
                    data = str(callback.get("data") or "")
                    message_id = int(msg.get("message_id") or 0)
                    toast = on_callback(data, message_id)
                self.answer_callback(str(callback.get("id") or ""), toast)
                continue

            message = update.get("message") or {}
            if str(message.get("chat", {}).get("id")) != self.chat_id:
                continue
            words = (message.get("text") or "").split(maxsplit=1)
            if not words:
                continue
            command = words[0].split("@")[0].lower()
            handler = handlers.get(command)
            if handler:
                result = handler(words[1] if len(words) > 1 else "")
                if isinstance(result, tuple):
                    self.send(result[0], result[1])
                else:
                    self.send(result)
