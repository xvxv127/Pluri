# Pluri decision log
- Product: multi-account perpetual futures trading terminal (SaaS).
- First exchanges: Hyperliquid, then MEXC (conditional on client order ID support; substitute Bybit, OKX or Bitget if it fails).
- Order size input: notional in USD by default.
- Leg failure default: leave filled legs untouched; unwinding is opt-in.
- Hosting: Fly.io with static egress IPs. Auth and database: Supabase. Billing: Stripe with Stripe Tax.
- Pricing: flat monthly tiers, 1-month free trial with card required; trial abuse prevention via server-side trial_claims table.
- Regions: country gating built in from day one; blocklist decided with a lawyer.
- 2026-12-17: An order or fill reported by an exchange may have no Pluri client id, for example an order placed on the venue's own website. A lookup that returns None, or a venue status of unknownOid, is never proof that an order was not placed. Placement safety rules still apply.
- 2026-12-17: Focus on non-KYC venues first. Hyperliquid stays first; the second exchange will be a non-KYC order-book perpetuals venue with a documented API. Large KYC exchanges (including MEXC) are deferred. Reasons: user preference, reports that MEXC lacks EU authorization (VERIFY, this is a legal question for the lawyer). No-KYC applies to traders only; Pluri's own legal position still needs a lawyer.
