"""
What every payment operator gives the billing service (app.modules.m16_billing.service).

An operator is asked twice: `start` sends the request to pay to the customer's phone (the customer confirms
it there with their secret code), `check` asks where it stands. The answer of a call-back is never trusted
as such: it only makes the server `check` again. Adding an operator (an aggregator, a card) is one more
class here and one line in providers/__init__.py.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal

Status = Literal["pending", "successful", "failed"]


@dataclass
class Outcome:
    status: Status
    reference: str | None = None       # the operator's id of the request (kept to check it later)
    transaction: str | None = None     # the operator's transaction id, once paid
    reason: str | None = None          # failed: refused | expired | unreachable | rejected
    said: str | None = None            # the operator's own words, for support (no secret, no token)


@dataclass
class Request:
    payment_id: str
    amount: int
    currency: str
    msisdn: str                        # 2376XXXXXXXX
    description: str
    callback_url: str | None
    sent_at: float = 0.0               # epoch seconds the request was made (the payment's creation)


class ProviderError(Exception):
    """The operator did not answer, or answered something unexpected."""


class Provider(ABC):
    key: str                           # mtn | orange
    label: str

    @abstractmethod
    def configured(self) -> bool:
        """Its credentials are set on the server."""

    @abstractmethod
    async def start(self, req: Request) -> Outcome:
        """Sends the request to pay. `pending` with the reference to check, or `failed`."""

    @abstractmethod
    async def check(self, reference: str, req: Request) -> Outcome:
        """Where the request stands now."""
