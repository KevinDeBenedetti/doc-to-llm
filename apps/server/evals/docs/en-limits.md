# Limits

## Size

Uploads above `MAX_UPLOAD_BYTES` are refused with a 413.

## Rate

Each key can send `RATE_LIMIT_PER_MINUTE` request per minute. More gets a 429 with a `Retry-After` header.

::: details Example
```text
HTTP/1.1 429 Too Many Requests
Retry-After: 42
```
:::
