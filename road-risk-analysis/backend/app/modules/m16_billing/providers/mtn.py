"""
MTN Mobile Money — the MoMo Open API, "Collection" product (request to pay).

  POST {base}/collection/token/                         Basic(api user, api key) → access token (1 h)
  POST {base}/collection/v1_0/requesttopay              X-Reference-Id = a new UUID, 202 when accepted
  GET  {base}/collection/v1_0/requesttopay/{reference}  status PENDING | SUCCESSFUL | FAILED

Every call carries Ocp-Apim-Subscription-Key and X-Target-Environment. The customer gets a prompt on the
phone and confirms with their Mobile Money PIN. Settings (environment, never in the database):
MTN_MOMO_BASE_URL, MTN_MOMO_TARGET_ENV, MTN_MOMO_CURRENCY, MTN_MOMO_SUBSCRIPTION_KEY, MTN_MOMO_API_USER,
MTN_MOMO_API_KEY — given by MTN with the merchant account (the sandbox ones from momodeveloper.mtn.com,
where the currency is EUR).
"""
import time
import uuid

import httpx

from app.core.config import settings

from .base import Outcome, Provider, ProviderError, Request

TIMEOUT_S = 20.0


class MtnMomo(Provider):
    key = "mtn"
    label = "MTN Mobile Money"

    def __init__(self) -> None:
        self._token: str | None = None
        self._token_until = 0.0

    def configured(self) -> bool:
        return bool(settings.MTN_MOMO_SUBSCRIPTION_KEY and settings.MTN_MOMO_API_USER and settings.MTN_MOMO_API_KEY)

    def _base(self) -> str:
        return settings.MTN_MOMO_BASE_URL.rstrip("/")

    def _headers(self, **extra: str) -> dict[str, str]:
        return {"Ocp-Apim-Subscription-Key": settings.MTN_MOMO_SUBSCRIPTION_KEY,
                "X-Target-Environment": settings.MTN_MOMO_TARGET_ENV, **extra}

    async def _bearer(self, client: httpx.AsyncClient) -> str:
        if self._token and time.monotonic() < self._token_until:
            return self._token
        r = await client.post(f"{self._base()}/collection/token/",
                              auth=(settings.MTN_MOMO_API_USER, settings.MTN_MOMO_API_KEY),
                              headers={"Ocp-Apim-Subscription-Key": settings.MTN_MOMO_SUBSCRIPTION_KEY})
        if r.status_code != 200:
            raise ProviderError(f"token: HTTP {r.status_code}")
        body = r.json()
        self._token = body.get("access_token")
        if not self._token:
            raise ProviderError("token: no access_token")
        self._token_until = time.monotonic() + max(60, int(body.get("expires_in") or 3600) - 120)
        return self._token

    async def start(self, req: Request) -> Outcome:
        reference = str(uuid.uuid4())
        body = {
            "amount": str(req.amount), "currency": settings.MTN_MOMO_CURRENCY or req.currency,
            "externalId": req.payment_id,
            "payer": {"partyIdType": "MSISDN", "partyId": req.msisdn},
            "payerMessage": req.description[:160], "payeeNote": req.description[:160],
        }
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
                token = await self._bearer(client)
                extra = {"Authorization": f"Bearer {token}", "X-Reference-Id": reference}
                if req.callback_url:
                    extra["X-Callback-Url"] = req.callback_url
                r = await client.post(f"{self._base()}/collection/v1_0/requesttopay", json=body,
                                      headers=self._headers(**extra))
        except httpx.HTTPError as exc:
            raise ProviderError(f"requesttopay: {type(exc).__name__}") from exc
        if r.status_code == 202:
            return Outcome("pending", reference=reference, said="accepted")
        if r.status_code in (400, 409):
            return Outcome("failed", reference=reference, reason="rejected", said=f"HTTP {r.status_code} {_code(r)}")
        raise ProviderError(f"requesttopay: HTTP {r.status_code} {_code(r)}")

    async def check(self, reference: str, req: Request) -> Outcome:
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
                token = await self._bearer(client)
                r = await client.get(f"{self._base()}/collection/v1_0/requesttopay/{reference}",
                                     headers=self._headers(Authorization=f"Bearer {token}"))
        except httpx.HTTPError as exc:
            raise ProviderError(f"status: {type(exc).__name__}") from exc
        if r.status_code == 404:
            return Outcome("pending", reference=reference, said="not found yet")
        if r.status_code != 200:
            raise ProviderError(f"status: HTTP {r.status_code}")
        body = r.json()
        status = str(body.get("status") or "").upper()
        said = status + (f" {body['reason']}" if body.get("reason") else "")
        if status == "SUCCESSFUL":
            return Outcome("successful", reference=reference, transaction=body.get("financialTransactionId"), said=said)
        if status in ("FAILED", "REJECTED", "TIMEOUT", "EXPIRED"):
            reason = "expired" if status in ("TIMEOUT", "EXPIRED") or "EXPIRED" in str(body.get("reason")).upper() else "refused"
            return Outcome("failed", reference=reference, reason=reason, said=said)
        return Outcome("pending", reference=reference, said=said or "PENDING")


def _code(r: httpx.Response) -> str:
    try:
        body = r.json()
        return str(body.get("code") or body.get("message") or "")[:80]
    except ValueError:
        return ""
