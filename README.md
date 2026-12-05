# ZapBox Extension - <small>[LNbits](https://github.com/lnbits/lnbits) extension</small>

> **Forked from [lnbits/bitcoinswitch_extension](https://github.com/lnbits/bitcoinswitch_extension)**  
> Extended with NFC Bolt Card (NTAG424 DNA / LNURLW) support for the [ZapBox](https://github.com/AxelHamburch/ZapBox) device.<br>
> **Basic NFC Bolt Card functions were taken from [pieterjm/partytap_extension](https://github.com/pieterjm/partytap_extension)**

Turn things on with bitcoin – now with NFC Bolt Card support!

Check out [lnbits.com](https://lnbits.com) & join the Telegram support group [Makerbits](https://t.me/makerbits)

`Original authors: Ben Arc, DNI, pieterjm` / `ZapBox extension: AxelHamburch`

Extension manifest source for LNbits: [https://raw.githubusercontent.com/AxelHamburch/zapbox_extension/main/extensions.json](https://raw.githubusercontent.com/AxelHamburch/zapbox_extension/main/extensions.json)

---

## v2.7.2 – Password fixes

The optional ZapBox password (entered by the payer as LNURL comment) was weaker than it looked:

- **No password oracle.** The LNURL callback used to issue an invoice for a wrong password and say so in the success message ("password was incorrect"), before anything was paid. Anyone could test passwords for free, and a payer with a typo paid without the relay triggering. A wrong or missing password now gets an error and no invoice. After 5 wrong passwords within 15 minutes, every password attempt for that ZapBox is rejected until the window has passed (the correct one too, so the lock reveals nothing).
- **Password no longer sent to the device.** The relay trigger used to carry the comment (`<pin>-<duration>-<comment>`), i.e. the password. On the core WebSocket fallback anyone who knows the public device ID can read it. The trigger is now always `<pin>-<duration>`; the firmware never used the comment.
- **Comment field offered when a password is set**, even if comments are off for the switch. Otherwise wallets showed no field to enter the password.
- **NFC payments skip the password.** Bolt Card payments never carried a comment, so with a password set the card was charged and the relay did not trigger. The card is tapped at the device itself, so no password is needed.

No migration, no firmware change, not breaking.

---

## v2.7.1 – "New token" disconnects the device at once, no payment without delivery

The device token was only checked when the device channel was opened. After **New token** an already connected ZapBox therefore kept working with the old token until it reconnected (for example after a restart). The open channel is now closed immediately with the event `device_token_invalid` (close code 4401); the firmware shows "Token invalid: update device string".

A ZapBox that still holds the old token also drops the relay trigger sent over the core WebSocket, because it is signed with the new token. The LNURL callback therefore no longer issues an invoice in that state: a payer could have paid without getting anything. The wallet shows "No active ZapBox connections." if the device is offline, and "ZapBox device token is not valid. The owner must update the device string." if it is connected with a token it has not proven; the reason is also logged. An invoice is now only issued if the device channel is open, or if the device is on the core WebSocket **and** has proven the current token (device channel or public config fetched with it). After **New token** that proof is reset until the device has the new device string. No migration, no firmware change.

---

## v2.7.0 – Security update for LNbits 1.7.0 (breaking)

Requires **LNbits 1.7.0** or newer and **ZapBox firmware with device token support**.

> ⚠️ **Breaking change for security reasons:** every ZapBox now has a secret **device token**. Devices with older firmware stop working after this update until they get the new firmware **and** the new device string (copy button in the ZapBox list, paste it into the Web Installer). LNbits 1.7.0 updates extensions automatically, so plan the firmware update together with the LNbits upgrade.

**Device token**

- Created automatically for every ZapBox (existing ones get one during the update). It is part of the device string: `wss://<host>/api/v1/ws/<id>?token=<token>`.
- The firmware sends it as `X-Device-Token` header on every device call: device channel, NFC payments, PIN entry, Mini-PoS, Ring-Login, LNURL-auth and teach mode. It is never sent in a URL.
- "New token" in the ZapBox editor creates a new token; the old one stops working immediately.

**Security fixes**

- Relay could be triggered without paying the switch: invoices with a forged `extra` field in another wallet, Mini-PoS invoices for foreign devices, and direct LNURL callbacks with 1 sat for a fixed-price switch. Settlement now requires the payment to land in the ZapBox wallet with the full amount, Mini-PoS needs the invoice key of the ZapBox owner's account, and the LNURL callback enforces the price.
- A ZapBox could be taken over by another user via `PUT /zapbox/api/v1/{id}`.
- NFC payments and Ring-Login requests to TagID could be pointed at internal addresses (SSRF). Card requests now go through LNbits' protected LNURL client; TagID on the same instance is called in-process.
- The device channel, teach mode and Ring-Login could be used by anyone who knew the (public) device ID.
- New option **"Ring-Login only with PIN"**: the card only opens if TagID (v2.2.0+) confirmed its PIN.
- Bolt Cards with a used-up daily budget are rejected with "Card limit reached" before an invoice is created.

**Other changes**

- Pydantic 2 / lnurl 2 (LNbits 1.7.0), payments from wallets on the same instance work again (local LNURL opt-in).
