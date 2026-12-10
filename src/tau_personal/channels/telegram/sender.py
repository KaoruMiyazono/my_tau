"""Telegram delivery adapter; no claims, history or model calls."""

from tau_personal.alwayson.models import Delivery, SendOutcome
from tau_personal.alwayson.ports import DeliveryEncoder
from tau_personal.alwayson.schema import DEFAULT_INSTANCE, DEFAULT_ROUTE
from tau_personal.channels.telegram.client import TelegramClient, TelegramError, chunks


class TelegramSender:
    instance_id = DEFAULT_INSTANCE

    @property
    def encode_delivery(self) -> DeliveryEncoder:
        return chunks

    def __init__(self, peer: TelegramClient, chat_id: int) -> None:
        self.peer, self.chat_id = peer, chat_id
        self.last_error: TelegramError | None = None

    async def send(self, delivery: Delivery) -> SendOutcome:
        if delivery.channel_instance != self.instance_id or delivery.route_id != DEFAULT_ROUTE:
            return SendOutcome("refused", "route")
        try:
            await self.peer.send(self.chat_id, delivery.text)
        except TelegramError as error:
            self.last_error = error
            if error.fatal:
                return SendOutcome("fatal", "transport", uncertain=error.uncertain)
            if error.code == 429 and error.retry_after is not None:
                return SendOutcome("retry_after", "rate_limit", error.retry_after)
            return SendOutcome("uncertain" if error.uncertain else "refused", "transport")
        return SendOutcome("sent")

    async def aclose(self) -> None:
        pass  # borrowed transport
