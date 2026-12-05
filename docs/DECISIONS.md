# Pluri decision log
- Product: multi-account perpetual futures trading terminal (SaaS).
- First exchanges: Hyperliquid, then MEXC (conditional on client order ID support; substitute Bybit, OKX or Bitget if it fails).
- Order size input: notional in USD by default.
- Leg failure default: leave filled legs untouched; unwinding is opt-in.
- Hosting: Fly.io with static egress IPs. Auth and database: Supabase. Billing: Stripe with Stripe Tax.
- Pricing: flat monthly tiers, 1-month free trial with card required; trial abuse prevention via server-side trial_claims table.
- Regions: country gating built in from day one; blocklist decided with a lawyer.
