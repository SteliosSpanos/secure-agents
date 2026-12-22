# Key Architectural Decisions (ADRs)

| Decision | Why |
| -------- | --- |
| **Claude Haiku 4.5 on Bedrock** | Fast and inexpensive for short summaries, and reachable through a private endpoint |
| **NAT instances instead of NAT Gateways** | Little outbound traffic. About $7 per month each, compared with about $32 |
| **Signed webhooks through SQS** | Clients do not have to poll, short outages are retried, and signatures avoid IP allowlists |
| **Header checks at API Gateway** | Requests with missing headers are rejected before the authorizer runs, which saves cost and reduces attack surface |
