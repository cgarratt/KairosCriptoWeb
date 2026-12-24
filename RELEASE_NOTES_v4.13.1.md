# 4.13.1 — Portfolio 7 live reader / worker startup hotfix
- Move startup Sheets probe to Gunicorn post_worker_init; no diagnostic thread before fork.
- Null-safe market source label; no fallback price, balance or snapshot.
- Classify reader/render internal exceptions separately; log only class, stage and static code location.
- Validate actual PUBLICADO strict and valuation readers, current homologation and certified preview. In-worker authenticated GET smoke tests for four Web/PWA routes, no writes.
- No change to schema 5.0.0, targets, Balancer, BTC/HODL/Core protections, price freshness, or qualification controls.
- No MASTER writes, no fills or execution; KairosInvest independent reception not implied.
- Rollback code only: ab1c5411aab34186ad4f436eed4f463a3bbb8cb5; preserve published accounting snapshot.
