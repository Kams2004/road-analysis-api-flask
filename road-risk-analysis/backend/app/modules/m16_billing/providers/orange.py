"""
Orange Money Cameroun — the merchant payment API ("mp"): the customer gets a prompt on the phone and
confirms with their Orange Money code.

  POST {base}/token                              Basic(consumer key, consumer secret), client_credentials
  POST {base}/{path}/mp/init                     → payToken
  POST {base}/{path}/mp/pay                      the request to pay (payToken, amount, numbers, orderId)
  GET  {base}/{path}/mp/paymentstatus/{payToken} status PENDING | SUCCESSFULL | FAILED | EXPIRED | CANCELLED

Calls to /mp carry the access token and X-AUTH-TOKEN (Basic of the API user given with the merchant
account). Written from the description of that API: check the field names against the documentation
Orange Cameroun delivers with the merchant account before switching it on, and adjust them here only.
Settings (environment, never in the database): ORANGE_OM_BASE_URL, ORANGE_OM_API_PATH,
ORANGE_OM_CONSUMER_KEY, ORANGE_OM_CONSUMER_SECRET, ORANGE_OM_API_USERNAME, ORANGE_OM_API_PASSWORD,
ORANGE_OM_CHANNEL_MSISDN (the merchant's number) and ORANGE_OM_PIN (its code).
"""
import base64
import time

import httpx

from app.core.config import settings

from .base import Outcome, Provider, ProviderError, Request

TIMEOUT_S = 20.0


class OrangeMoney(Provider):
    key = "orange"
    label = "Orange Money"

    def __init__(self) -> None:
        self._token: str | None = None
        self._token_until = 0.0

    def configured(self) -> bool:
        return bool(settings.ORANGE_OM_CONSUMER_KEY and settings.ORANGE_OM_CONSUMER_SECRET
                    and settings.ORANGE_OM_API_USERNAME and settings.ORANGE_OM_API_PASSWORD
                    and settings.ORANGE_OM_CHANNEL_MSISDN and settings.ORANGE_OM_PIN)

    def _url(self, tail: str) -> str:
        return f"{settings.ORANGE_OM_BASE_URL.rstrip('/')}/{settings.ORANGE_OM_API_PATH.strip('/')}/{tail}"

    async def _headers(self, client: httpx.AsyncClient) -> dict[str, str]:
        if not (self._token and time.monotonic() < self._token_until):
            r = await client.post(f"{settings.ORANGE_OM_BASE_URL.rstrip('/')}/token",
                                  auth=(settings.ORANGE_OM_CONSUMER_KEY, settings.ORANGE_OM_CONSUMER_SECRET),
                                  data={"grant_type": "client_credentials"})
            if r.status_code != 200:
                raise ProviderError(f"token: HTTP {r.status_code}")
            body = r.json()
            self._token = body.get("access_token")
            if not self._token:
                raise ProviderError("token: no access_token")
            self._token_until = time.monotonic() + max(60, int(body.get("expires_in") or 3600) - 120)
        auth = base64.b64encode(f"{settings.ORANGE_OM_API_USERNAME}:{settings.ORANGE_OM_API_PASSWORD}".encode()).decode()
        return {"Authorization": f"Bearer {self._token}", "X-AUTH-TOKEN": auth, "Accept": "application/json"}

    async def start(self, req: Request) -> Outcome:
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
                headers = await self._headers(client)
                r = await client.post(self._url("mp/init"), headers=headers)
                if r.status_code not in (200, 201):
                    raise ProviderError(f"init: HTTP {r.status_code}")
                token = (r.json().get("data") or {}).get("payToken")
                if not token:
                    raise ProviderError("init: no payToken")
                body = {
                    "notifUrl": req.callback_url or "",
                    "channelUserMsisdn": settings.ORANGE_OM_CHANNEL_MSISDN,
                    "amount": str(req.amount),
                    "subscriberMsisdn": req.msisdn[-9:],          # the 9 digits, without 237
                    "pin": settings.ORANGE_OM_PIN,
                    "orderId": req.payment_id.replace("-", "")[:20],
                    "description": req.description[:120],
                    "payToken": token,
                }
                r = await client.post(self._url("mp/pay"), headers=headers, json=body)
        except httpx.HTTPError as exc:
            raise ProviderError(f"pay: {type(exc).__name__}") from exc
        data = _data(r)
        status = str(data.get("status") or "").upper()
        if r.status_code in (200, 201, 202) and status in ("", "PENDING", "INITIATED"):
            return Outcome("pending", reference=token, said=status or f"HTTP {r.status_code}")
        if status.startswith("SUCCESS"):
            return Outcome("successful", reference=token, transaction=data.get("txnid"), said=status)
        if 400 <= r.status_code < 500 or status in ("FAILED", "CANCELLED"):
            return Outcome("failed", reference=token, reason="rejected",
                           said=f"HTTP {r.status_code} {status} {str(data.get('inittxnmessage') or '')[:60]}".strip())
        raise ProviderError(f"pay: HTTP {r.status_code}")

    async def check(self, reference: str, req: Request) -> Outcome:
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S) as client:
                r = await client.get(self._url(f"mp/paymentstatus/{reference}"), headers=await self._headers(client))
        except httpx.HTTPError as exc:
            raise ProviderError(f"status: {type(exc).__name__}") from exc
        if r.status_code != 200:
            raise ProviderError(f"status: HTTP {r.status_code}")
        data = _data(r)
        status = str(data.get("status") or "").upper()
        if status.startswith("SUCCESS"):                     # the API spells it SUCCESSFULL
            return Outcome("successful", reference=reference, transaction=data.get("txnid"), said=status)
        if status in ("FAILED", "CANCELLED", "EXPIRED"):
            return Outcome("failed", reference=reference, reason="expired" if status == "EXPIRED" else "refused", said=status)
        return Outcome("pending", reference=reference, said=status or "PENDING")


def _data(r: httpx.Response) -> dict:
    try:
        body = r.json()
    except ValueError:
        return {}
    data = body.get("data") if isinstance(body, dict) else None
    return data if isinstance(data, dict) else (body if isinstance(body, dict) else {})
