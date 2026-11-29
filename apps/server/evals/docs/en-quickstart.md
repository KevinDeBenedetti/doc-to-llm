---
title: Quickstart
---

# Quickstart

Start the service and send it a markdown file, it give you back a cleaned version.

```sh
make start
curl -H "X-API-Key: $API_KEY" -F file=@guide.md http://localhost:8000/format/doc/markdown
```

::: info
The first request can be slow while the model warm up.
:::
