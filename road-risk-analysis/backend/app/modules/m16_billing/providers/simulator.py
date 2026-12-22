"""
Stand-in operator for test stacks (PAYMENT_SIMULATION=1, never in production): no money moves. A request
is paid SIMULATED_AFTER_S seconds after it was sent; a number ending in 99 is refused, one ending in 98
never answers (the payment expires).
"""
import time

from .base import Outcome, Provider, Request

SIMULATED_AFTER_S = 8.0


class Simulator(Provider):
    def __init__(self, key: str, label: str) -> None:
        self.key, self.label = key, label

    def configured(self) -> bool:
        return True

    async def start(self, req: Request) -> Outcome:
        ref = f"sim-{req.payment_id}"
        return Outcome("pending", reference=ref, said="SIMULATED PENDING")

    async def check(self, reference: str, req: Request) -> Outcome:
        if req.msisdn.endswith("98"):
            return Outcome("pending", reference=reference, said="SIMULATED PENDING")
        if time.time() - req.sent_at < SIMULATED_AFTER_S:
            return Outcome("pending", reference=reference, said="SIMULATED PENDING")
        if req.msisdn.endswith("99"):
            return Outcome("failed", reference=reference, reason="refused", said="SIMULATED FAILED")
        return Outcome("successful", reference=reference, transaction=f"SIM{int(time.time())}", said="SIMULATED SUCCESSFUL")
