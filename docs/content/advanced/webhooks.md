---
title: TLS verification of webhooks
---

By default, Pagoda does not verify the TLS certificate of HTTPS webhook
endpoints. To verify it for every webhook, set the following in `.env`:

```dotenv
AIRONE_WEBHOOK_VERIFY_TLS=true
```

An endpoint then needs a valid certificate that matches its hostname and is
issued by a trusted CA. Otherwise its registration stays unverified with the
error recorded, and the notification job of an already verified webhook fails.

To trust an internal CA, set `REQUESTS_CA_BUNDLE` to a PEM file for both the web
server and the Celery workers. The file replaces the default CA bundle, so
include the public CAs too if you also use public endpoints. Other HTTPS requests
that Pagoda sends with the Requests library use the same file.
