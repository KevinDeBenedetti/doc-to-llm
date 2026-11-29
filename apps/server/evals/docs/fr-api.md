---
title: API
outline: deep
---

# Utiliser l'API

Chaque route demande une clé dans l'entête `X-API-Key`.

```sh
curl -H "X-API-Key: $API_KEY" http://localhost:8000/healthz
```

## Erreurs

Les erreurs renvoie un objet avec un `code` et un `detail`.

::: warning
Le `detail` peut changer, il faut se baser sur le `code`.
:::
