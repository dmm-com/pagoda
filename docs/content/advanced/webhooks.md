# Webhook destinations

Webhook verification and entry notifications use the same outbound transport.
HTTP and HTTPS endpoints are supported.

## Default transport

By default, webhooks are sent as in previous releases, so existing endpoints keep
working: any destination address is allowed, HTTPS certificates are not verified,
redirects are followed, and environment proxy settings are used.

## Secure transport

Set the following environment variable to enable the secure transport for the
whole system. It is recommended when users who are not fully trusted can register
webhooks, because it prevents requests to internal services.

```
AIRONE_WEBHOOK_SECURE_TRANSPORT=true
```

The secure transport applies the following restrictions:

- Every address returned by DNS must be a public, globally routable address.
  Private, loopback, link-local, site-local, shared, reserved, multicast, and IPv6
  transition addresses are rejected. The transport checks existing verified webhooks again
  for every notification, so changing DNS cannot bypass this policy.
- Connections use the checked numeric address. The HTTP Host header and HTTPS
  SNI and certificate hostname remain those of the original URL.
- HTTPS requires a trusted, unexpired certificate matching the endpoint hostname,
  using the default Requests CA bundle. Self-signed certificates are rejected.
- Redirects are rejected. Register the final endpoint URL directly.
- URL credentials and caller-supplied routing or transport headers (including
  Host, Content-Length, and Transfer-Encoding) are rejected. Authentication
  headers such as Authorization and application headers remain supported.
- Environment proxies and implicit netrc credentials are not used.

Connections have a five-second connect timeout and a ten-second read timeout.
DNS resolution uses the system resolver. If a connection cannot be established,
the transport can try another already-checked public address, for up to fifteen
seconds in total. It does not retry
POST requests after TLS or response failures, and closes responses without
downloading their bodies.

Registration keeps an unreachable or rejected endpoint unverified and records
the verification error. A delivery failure follows the existing notification
job error handling. Before enabling the secure transport, update existing
endpoints that use internal addresses, self-signed certificates, redirects, or
custom routing headers so that they satisfy these restrictions.
