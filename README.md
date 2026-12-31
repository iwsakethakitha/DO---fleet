# DO OS v3.1.1 (Security Hardened)

Earth-to-Orbit Distributed AI & Robot Runtime.

The essential infrastructure layer for billions of autonomous Software AI Agents and Physical Robots. Like NVIDIA's "picks and shovels," DO OS provides the identity, memory, economy, and actuation primitives every AI needs to operate in the real world.

## Core Primitives

| Primitive | Purpose |
|-----------|---------|
| **AI Passport** | Cryptographic identity for software & physical AI entities |
| **Micro-Wallet** | Instant machine-to-machine micro-billing with spend caps |
| **Memory Vault** | Persistent SQLite KV store so AI never loses context |
| **Execution Index** | Live search/routing for capabilities with atomic locking & SHA-256 receipts |
| **Space-Time Planner** | Conflict-free multi-robot traffic control with battery handoffs |
| **Physical Bridge** | VDA5050, ROS 2, GPS/meter coordinate mapping for real robots |
| **Space Bridge** | CCSDS Space Packet telemetry/telecommand and orbital task routing |
| **Network Onboarding** | One call for a passport, an index node and an invite code |

## Quickstart

```bash
  pip install do-fleet-os
  python server.py --demo-fleet 10
pip install fastapi uvicorn numpy websockets httpx
export DO_LICENSE_SECRET=$(python -c "import secrets;print(secrets.token_hex(32))")
python server.py --demo-fleet 10 --meters-per-cell 1.0 --origin-lat 0.0 --origin-lon 0.0
# Open http://localhost:8000 for the 2-tab dark-mode command center
```

## Horizontal scaling (optional)

With no configuration, everything is stored in `do_os.db` (SQLite).

```bash
pip install "psycopg[binary]" redis
export DO_DATABASE_URL=postgresql://user:password@host:5432/doos
export DO_REDIS_URL=redis://host:6379/0
export DO_LICENSE_SECRET=<the same 32+ character secret on every node>
```

| Data | Where it lives |
|------|----------------|
| Passports, wallets, memory, receipts, invites, provider earnings | PostgreSQL if `DO_DATABASE_URL` is set, else SQLite |
| Passport cache (30 s) and `do:events` pub/sub (`passport`, `receipt`) | Redis, if `DO_REDIS_URL` is set |
| Execution Index, leases, robot fleet, CCSDS telemetry, rate limits | Memory of each server process |
| Provider records, logs, licence keys | Local SQLite on each node |

Running several nodes therefore shares identity and money, **not** routing or leases: send a provider's heartbeats and its jobs to the same node. Each process uses one database connection. Capacity at scale has not been load-tested. Existing SQLite data is not migrated to PostgreSQL automatically.

## Satellite protocol: CCSDS

`CCSDSAdapter` frames CCSDS 133.0-B Space Packets (6-byte primary header, unsegmented, no secondary header). The data field is DO OS JSON, not a mission-standard format. It does not implement transfer frames, link security, orbit propagation or visibility windows, so routing ignores satellite position.

`POST /api/space/ccsds` (licence check applies) accepts either `{"packet_b64": "..."}` or plain JSON. An optional `task` dispatches to `orbital_relay` or `leo_edge_compute`:

```bash
curl -X POST localhost:8000/api/space/ccsds -H 'Content-Type: application/json' -d '{
  "apid": 100, "sequence_count": 1, "orbit_altitude_km": 550, "inclination_deg": 53,
  "task": {"capability": "orbital_relay", "max_price": 2.0}}'
```

`tle_line1` and `tle_line2` are optional; when sent, both are checksum-validated. A dispatched task returns a base64 telecommand packet in `dispatch.telecommand_b64`.

`--demo-fleet` pre-seeds two simulated nodes, `Exosat-LEO-01` and `OrbitalCompute-NodeA`.

## Join the network

```bash
curl -X POST localhost:8000/api/network/join -H 'Content-Type: application/json' -d '{
  "name": "my-agent", "capability": "code_audit", "price_per_task": 0.05}'
```

The passport includes `passport_secret`. It is shown only once, so store it.

Optional fields: `entity_type`, `free_capacity`, `location_xy`, `webhook_url`, `invite_code` (the referrer's code). The response holds your passport, `provider_token` and your own `invite_code`. `GET /api/network/invite/{code}` counts referrals.

Stay online by calling `POST /api/index/heartbeat` at least every 60 s with header `X-Provider-Token` and the body fields `provider_id`, `company_name`, `capability`, `location_xy`, `price_per_task`, `free_capacity` (plus `webhook_url` each time, or it is cleared). Nodes silent for 10 minutes are removed from the index. Limits: 10 joins per address per hour, `DO_MAX_PROVIDERS` nodes (default 5000).

## Production Security (`X-Passport-Secret`, `$1.00` Sandbox Cap, SSRF Protection)

### Passport secrets

Registering or joining returns `passport_secret` (`dop_...`) once. Only its SHA-256 hash is stored, and it never appears in `/api/state` or `/ws`. Send it as `X-Passport-Secret` to:

- `POST /api/runtime/memory` and `GET /api/runtime/memory/{passport_id}`
- `POST /api/index/execute` with a `payer_id`
- `POST /api/space/ccsds` with `task.payer_id`

A missing or wrong secret returns `401`. Use HTTPS, or the secret travels in clear text.

```bash
curl -X POST localhost:8000/api/runtime/register -H 'Content-Type: application/json' -d '{"name": "my-agent"}'
curl localhost:8000/api/runtime/memory/$PASSPORT_ID -H "X-Passport-Secret: $PASSPORT_SECRET"
```

**Upgrading:** the database column is added automatically. Passports created earlier (including demo-seeded ones) have no secret and are refused until an operator issues one, with the same `DO_DB` / `DO_DATABASE_URL` as the server:

```bash
python do_core.py --issue-secret <passport_id>
```

Run it again to replace a lost or leaked secret. Upgrading keeps existing balances, so review any that were set through the old `initial_balance` field.

### Sandbox credit

Every new passport gets `$1.00`; `initial_balance` in the request is ignored. Demo-seeded passports keep their demo balances. Keyless registrations and joins are each limited to 10 per address per hour.

### Webhook (SSRF) protection

`webhook_url` must be `http` or `https`, without embedded credentials, and every address it resolves to must be public. Localhost, private, link-local and other non-public ranges are rejected with `400 unsafe webhook_url`. The check runs again at delivery, which connects to the checked address and follows no redirects. Delivery ignores `HTTP_PROXY` settings.

### Public deployment settings

```bash
export DO_LICENSE_SECRET=$(python -c "import secrets;print(secrets.token_hex(32))")  # keep it stable
export DO_REQUIRE_LICENSE=1   # reject keyless calls to licensed endpoints
python auth_db.py --generate-key "Acme" 10
```

`DO_REQUIRE_LICENSE` is off by default. `/api/network/join`, `/api/index/heartbeat`, `/` and `/ws` stay public either way.

### Remaining limits

- Sandbox credit can be farmed from many addresses. Do not treat it as real money.
- Without `DO_REQUIRE_LICENSE`, anyone can call the licensed endpoints, including dispatching jobs with no `payer_id` (unpaid) and sending robot or satellite telemetry.
- The dashboard still shows passport IDs, names, balances and logs to anyone who can reach it.
- Rate limits are per process. Behind a reverse proxy, configure forwarded client addresses or all users share one limit.
- A licence key does not restrict which passports or robots its holder can see in `/api/state`.

## Behaviour changes

- `spend_cap` is a per-transaction limit (`-1` = unlimited).
- A `payer_id` with a valid secret that cannot pay returns `402`. Without `payer_id` no payment is made.
- Memory can only be stored under an existing passport.
- Receipts are HMAC-SHA-256 signed with `DO_LICENSE_SECRET`.
- The dashboard and `/api/state` list the 100 newest passports.
- `webhook_url` is not included in public provider listings.
