import json
import math
import time

from fastapi import APIRouter, Query, Request
from lnbits.core.services import create_invoice, websocket_manager
from lnurl import (
    CallbackUrl,
    InvalidLnurl,
    LightningInvoice,
    LnurlErrorResponse,
    LnurlPayActionResponse,
    LnurlPayMetadata,
    LnurlPayResponse,
    Max144Str,
    MessageAction,
    MilliSatoshi,
)
from loguru import logger
from pydantic import TypeAdapter, ValidationError

from .crud import create_switch_payment, get_trigger_state, get_zapbox
from .device_channel import has_device_channel
from .models import ZapBox
from .pricing import amount_accepted, max_sendable_msat, switch_price_msat

zapbox_lnurl_router = APIRouter(prefix="/api/v1/lnurl")


NO_CONNECTION_REASON = "No active ZapBox connections."
TOKEN_NOT_PROVEN_REASON = (
    "ZapBox device token is not valid. The owner must update the device string."
)


async def delivery_problem(zapbox_id: str) -> str | None:
    """None if a paid trigger will reach a device that accepts it, otherwise
    the reason shown to the payer's wallet (and logged).

    - Open device channel: the device proved its token when it connected.
    - Core WebSocket only (fallback while the channel is down, or single
      connection mode): only if the device proved the *current* token. The
      trigger there is signed with it, and a device with another token (after
      "New token", before the new device string is flashed) silently drops it:
      the payer would pay and get nothing. Devices that never proved a token
      cannot be told apart from stale ones and are not sold to either.
    """
    if has_device_channel(zapbox_id):
        return None
    if not websocket_manager.has_connection(zapbox_id):
        logger.warning(f"ZapBox {zapbox_id}: no invoice, device is not connected")
        return NO_CONNECTION_REASON
    _, proved_token = await get_trigger_state(zapbox_id)
    if not proved_token:
        logger.warning(
            f"ZapBox {zapbox_id}: no invoice, device is connected but has not "
            "proven the current device token (token renewed? new device string "
            "not flashed yet, or old firmware)"
        )
        return TOKEN_NOT_PROVEN_REASON
    return None

PASSWORD_REASON = "Password missing or wrong. Enter it as comment."
PASSWORD_LOCKED_REASON = "Too many wrong passwords. Try again later."
PASSWORD_MAX_FAILURES = 5
PASSWORD_WINDOW_S = 15 * 60

# zapbox_id -> times of wrong passwords within PASSWORD_WINDOW_S.
# Rejecting a wrong password still tells the caller it was wrong (error vs.
# invoice), so guesses are limited per device. While locked, every password
# attempt is rejected, the correct one too, so the lock reveals nothing.
_password_failures: dict[str, list[float]] = {}


def _recent_failures(zapbox_id: str, now: float) -> list[float]:
    recent = [
        t
        for t in _password_failures.get(zapbox_id, [])
        if now - t < PASSWORD_WINDOW_S
    ]
    if recent:
        _password_failures[zapbox_id] = recent
    else:
        _password_failures.pop(zapbox_id, None)
    return recent


def password_problem(zapbox: ZapBox, comment: str | None) -> str | None:
    """None if the LNURL-pay comment carries the ZapBox password (or none is
    set), otherwise the reason for the wallet. No invoice is issued then:
    the payer would pay and the relay would not trigger."""
    if not zapbox.password:
        return None
    now = time.monotonic()
    if len(_recent_failures(zapbox.id, now)) >= PASSWORD_MAX_FAILURES:
        logger.warning(f"ZapBox {zapbox.id}: password attempts locked")
        return PASSWORD_LOCKED_REASON
    if zapbox.password_ok(comment):
        return None
    _password_failures.setdefault(zapbox.id, []).append(now)
    logger.info(f"ZapBox {zapbox.id}: wrong password, no invoice")
    return PASSWORD_REASON


# Both routes are called by Lightning wallets. The opt-in lets wallets on the
# same LNbits instance pay a ZapBox (LNbits >= 1.7.0 blocks self-requests
# otherwise and dispatches opted-in GET routes in-process).
LOCAL_LNURL = {"x-lnbits-local-lnurl": True}


def _parse_pin(pin: str) -> int | None:
    try:
        return int(pin)
    except (TypeError, ValueError):
        return None


@zapbox_lnurl_router.get("/{zapbox_id}", openapi_extra=LOCAL_LNURL)
async def lnurl_params(
    request: Request, zapbox_id: str, pin: str
) -> LnurlPayResponse | LnurlErrorResponse:
    switch = await get_zapbox(zapbox_id)
    if not switch:
        return LnurlErrorResponse(
            reason=f"ZapBox {zapbox_id} not found on this server"
        )
    if switch.disabled:
        return LnurlErrorResponse(
            reason=f"ZapBox {zapbox_id} is disabled"
        )

    pin_int = _parse_pin(pin)
    _switch = next((_s for _s in switch.switches if _s.pin == pin_int), None)
    if not _switch:
        return LnurlErrorResponse(reason=f"Switch with pin {pin} not found.")

    price_msat = await switch_price_msat(switch, _switch)
    if price_msat < 1000:
        return LnurlErrorResponse(
            reason=(
                f"Configured amount ({_switch.amount} {switch.currency}) is less than "
                f"1 satoshi — please use whole numbers for satoshis or fiat currency."
            )
        )
    url = request.url_for("zapbox.lnurl_cb", switch_id=zapbox_id, pin=pin_int)
    try:
        callback_url = TypeAdapter(CallbackUrl).validate_python(str(url))
    except (InvalidLnurl, ValidationError):
        return LnurlErrorResponse(reason=f"Invalid LNURL callback URL: {url!s}")
    res = LnurlPayResponse(
        callback=callback_url,
        minSendable=MilliSatoshi(price_msat),
        maxSendable=MilliSatoshi(max_sendable_msat(price_msat, _switch)),
        metadata=LnurlPayMetadata(json.dumps([["text/plain", switch.title]])),
    )
    # The password is entered as comment: offer the field whenever one is set.
    if _switch.comment is True or switch.password:
        res.commentAllowed = 255
    return res


@zapbox_lnurl_router.get(
    "/cb/{switch_id}/{pin}", name="zapbox.lnurl_cb", openapi_extra=LOCAL_LNURL
)
async def lnurl_callback(
    switch_id: str,
    pin: int,
    amount: int | None = Query(None),
    comment: str | None = Query(None),
) -> LnurlPayActionResponse | LnurlErrorResponse:
    if comment and len(comment) > 255:
        return LnurlErrorResponse(reason="Comment too long, max 255 characters.")
    if not amount:
        return LnurlErrorResponse(reason="No amount specified.")

    switch = await get_zapbox(switch_id)
    if not switch:
        return LnurlErrorResponse(reason="Switch not found.")
    if switch.disabled:
        return LnurlErrorResponse(reason=f"ZapBox {switch_id} is disabled")
    _switch = next((_s for _s in switch.switches if _s.pin == int(pin)), None)
    if not _switch:
        return LnurlErrorResponse(reason=f"Switch with pin {pin} not found.")

    # The price advertised as minSendable/maxSendable is only a hint for the
    # wallet. Enforce it here, otherwise a direct callback with amount=1000
    # triggers a fixed-price switch for 1 sat.
    price_msat = await switch_price_msat(switch, _switch)
    if price_msat < 1000 or not amount_accepted(switch, _switch, price_msat, amount):
        max_msat = max_sendable_msat(price_msat, _switch)
        return LnurlErrorResponse(
            reason=f"Amount must be between {price_msat} and {max_msat} msat."
        )

    problem = password_problem(switch, comment)
    if problem:
        return LnurlErrorResponse(reason=problem)

    # Never take a payment the device cannot act on (v2.7.1).
    problem = await delivery_problem(switch_id)
    if problem:
        return LnurlErrorResponse(reason=problem)

    memo = f"{switch.title} (pin: {pin})"
    if comment:
        memo += f" - {comment}"

    metadata = LnurlPayMetadata(json.dumps([["text/plain", switch.title]]))

    payment = await create_invoice(
        wallet_id=switch.wallet,
        amount=math.ceil(amount / 1000),
        unhashed_description=metadata.encode(),
        memo=memo,
        extra={
            "tag": "ZapBox",
            "pin": pin,
            "comment": comment,
            "zapbox_id": switch_id,
        },
    )

    await create_switch_payment(
        payment_hash=payment.payment_hash,
        switch_id=switch.id,
        pin=pin,
        amount_msat=amount,
    )

    message = f"{int(amount / 1000)}sats sent"
    if _switch.label:
        message = f"{_switch.label} - GPIO {pin} - {message}"
    else:
        message = f"GPIO {pin} - {message}"

    return LnurlPayActionResponse(
        pr=TypeAdapter(LightningInvoice).validate_python(payment.bolt11),
        successAction=MessageAction(
            message=TypeAdapter(Max144Str).validate_python(message[:144])
        ),
        disposable=switch.disposable,
    )
