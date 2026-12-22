"""The payment operators of the app: MTN Mobile Money and Orange Money, or their stand-ins on a test stack."""
from app.core.config import settings

from .base import Outcome, Provider, ProviderError, Request
from .mtn import MtnMomo
from .orange import OrangeMoney
from .simulator import Simulator

METHODS = ("mtn", "orange")

_real: dict[str, Provider] = {"mtn": MtnMomo(), "orange": OrangeMoney()}
_sim: dict[str, Provider] = {k: Simulator(k, p.label) for k, p in _real.items()}


def simulated() -> bool:
    return bool(settings.PAYMENT_SIMULATION)


def get(method: str) -> Provider:
    return (_sim if simulated() else _real)[method]


__all__ = ["METHODS", "Outcome", "Provider", "ProviderError", "Request", "get", "simulated"]
