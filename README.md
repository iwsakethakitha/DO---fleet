# DO OS v3.1 (Earth-to-Orbit Distributed Runtime)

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

Optional fields: `entity_type`, `free_capacity`, `location_xy`, `webhook_url`, `invite_code` (the referrer's code). The response holds your passport, `provider_token` and your own `invite_code`. `GET /api/network/invite/{code}` counts referrals.

Stay online by calling `POST /api/index/heartbeat` at least every 60 s with header `X-Provider-Token` and the body fields `provider_id`, `company_name`, `capability`, `location_xy`, `price_per_task`, `free_capacity` (plus `webhook_url` each time, or it is cleared). Nodes silent for 10 minutes are removed from the index. Limits: 10 joins per address per hour, `DO_MAX_PROVIDERS` nodes (default 5000).

## Behaviour changes from v3.0

- `spend_cap` is now a per-transaction limit (`-1` = unlimited).
- `/api/index/execute` with a `payer_id` that cannot pay returns `402`. Without `payer_id` no payment is made.
- Receipts are HMAC-SHA-256 signed with `DO_LICENSE_SECRET`.
- The dashboard and `/api/state` list the 100 newest passports.
- `webhook_url` is no longer included in public provider listings.

## Security before public exposure

This release is not safe to expose to the open internet as is:

- Requests without a licence key are accepted as the free tier.
- Passports have no secret of their own, and their IDs are visible on the unauthenticated dashboard. Anyone can read or write a passport's memory, or name it as `payer_id`.
- `/api/runtime/register` accepts an `initial_balance` from the caller.
- Webhook URLs are not restricted, so the server can be made to call internal addresses (SSRF).
- Without `DO_LICENSE_SECRET`, the server uses a default secret that is public in the source.
