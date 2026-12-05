"""v2.7.2: ZapBox password (LNURL-pay comment).

- No password oracle in the LNURL callback: a wrong password gets no invoice,
  and guesses are limited per device.
- The comment (which may hold the password) is never sent to the device.
- NFC payments skip the password.
"""

import pytest

from .. import tasks, views_lnurl
from ..crud import create_switch_payment
from .test_security import API, fake_payment, make_zapbox

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest.fixture(autouse=True)
def reset_failures():
    views_lnurl._password_failures.clear()
    yield
    views_lnurl._password_failures.clear()


@pytest.fixture
def online(monkeypatch):
    monkeypatch.setattr(views_lnurl, "has_device_channel", lambda _id: True)


@pytest.fixture
def pushed(monkeypatch):
    calls = []

    async def push(device_id, text):
        calls.append((device_id, text))

    monkeypatch.setattr(tasks, "push_to_device", push)
    monkeypatch.setattr(tasks, "RETRY_DELAYS", ())
    return calls


def cb(zapbox):
    return f"{API}/lnurl/cb/{zapbox.id}/4"


async def test_password_ok(owner):
    assert (await make_zapbox(owner)).password_ok(None)
    zapbox = await make_zapbox(owner, password="secret")
    assert zapbox.password_ok("secret")
    assert not zapbox.password_ok("Secret")
    assert not zapbox.password_ok("")
    assert not zapbox.password_ok(None)


async def test_callback_wrong_password_gets_no_invoice(client, owner, online):
    zapbox = await make_zapbox(owner, password="secret")
    for comment in (None, "guess"):
        params = {"amount": 1_000_000}
        if comment:
            params["comment"] = comment
        body = (await client.get(cb(zapbox), params=params)).json()
        assert body["status"] == "ERROR"
        assert body["reason"] == views_lnurl.PASSWORD_REASON
        assert "pr" not in body

    body = (
        await client.get(cb(zapbox), params={"amount": 1_000_000, "comment": "secret"})
    ).json()
    assert "pr" in body, body
    assert "incorrect" not in body["successAction"]["message"]


async def test_callback_without_password_ignores_comment(client, owner, online):
    zapbox = await make_zapbox(owner)
    body = (
        await client.get(cb(zapbox), params={"amount": 1_000_000, "comment": "hi"})
    ).json()
    assert "pr" in body, body


async def test_password_guesses_are_locked(client, owner, online):
    zapbox = await make_zapbox(owner, password="secret")
    other = await make_zapbox(owner, password="secret")
    for i in range(views_lnurl.PASSWORD_MAX_FAILURES):
        await client.get(cb(zapbox), params={"amount": 1_000_000, "comment": f"g{i}"})

    # Locked: the correct password is rejected too, so the lock reveals nothing.
    body = (
        await client.get(cb(zapbox), params={"amount": 1_000_000, "comment": "secret"})
    ).json()
    assert body["status"] == "ERROR"
    assert body["reason"] == views_lnurl.PASSWORD_LOCKED_REASON

    # Per device: another ZapBox is not affected.
    body = (
        await client.get(cb(other), params={"amount": 1_000_000, "comment": "secret"})
    ).json()
    assert "pr" in body, body


async def test_password_lock_expires(client, owner, online, monkeypatch):
    zapbox = await make_zapbox(owner, password="secret")
    now = [1000.0]
    monkeypatch.setattr(views_lnurl.time, "monotonic", lambda: now[0])
    for i in range(views_lnurl.PASSWORD_MAX_FAILURES):
        await client.get(cb(zapbox), params={"amount": 1_000_000, "comment": f"g{i}"})
    now[0] += views_lnurl.PASSWORD_WINDOW_S + 1
    body = (
        await client.get(cb(zapbox), params={"amount": 1_000_000, "comment": "secret"})
    ).json()
    assert "pr" in body, body


async def test_lnurl_params_offers_comment_when_password_set(client, owner):
    plain = await make_zapbox(owner)
    body = (await client.get(f"{API}/lnurl/{plain.id}", params={"pin": 4})).json()
    assert not body.get("commentAllowed")

    protected = await make_zapbox(owner, password="secret")
    body = (await client.get(f"{API}/lnurl/{protected.id}", params={"pin": 4})).json()
    assert body["commentAllowed"] == 255


async def test_trigger_never_contains_comment(owner, pushed):
    zapbox = await make_zapbox(owner, password="secret")
    payment = fake_payment(
        owner.wallets[0].id,
        1_000_000,
        {"tag": "ZapBox", "zapbox_id": zapbox.id, "pin": 4, "comment": "secret"},
    )
    await create_switch_payment(payment.payment_hash, zapbox.id, 4, 1_000_000)
    await tasks.on_invoice_paid(payment)
    assert pushed == [(zapbox.id, "4-2000")]

    plain = await make_zapbox(owner)
    payment = fake_payment(
        owner.wallets[0].id,
        1_000_000,
        {"tag": "ZapBox", "zapbox_id": plain.id, "pin": 4, "comment": "hello"},
    )
    await create_switch_payment(payment.payment_hash, plain.id, 4, 1_000_000)
    await tasks.on_invoice_paid(payment)
    assert pushed[-1] == (plain.id, "4-2000")


async def test_settlement_wrong_password_does_not_trigger(owner, pushed):
    zapbox = await make_zapbox(owner, password="secret")
    payment = fake_payment(
        owner.wallets[0].id,
        1_000_000,
        {"tag": "ZapBox", "zapbox_id": zapbox.id, "pin": 4, "comment": "guess"},
    )
    await create_switch_payment(payment.payment_hash, zapbox.id, 4, 1_000_000)
    await tasks.on_invoice_paid(payment)
    assert pushed == []


async def test_nfc_payment_skips_password(owner, pushed):
    zapbox = await make_zapbox(owner, password="secret")
    extra = {
        "tag": "ZapBox",
        "zapbox_id": zapbox.id,
        "pin": 4,
        "comment": None,
        "nfc": True,
    }
    payment = fake_payment(owner.wallets[0].id, 1_000_000, extra)
    await create_switch_payment(payment.payment_hash, zapbox.id, 4, 1_000_000)
    await tasks.on_invoice_paid(payment)
    assert pushed == [(zapbox.id, "4-2000")]

    # Unrecorded settlement (switch_payment insert lost) as well.
    await tasks.on_invoice_paid(fake_payment(owner.wallets[0].id, 1_000_000, extra))
    assert pushed[-1] == (zapbox.id, "4-2000")
