![DO OS Live Demo](demo.gif)


# DO OS v3.0 — Universal AI & Robot Runtime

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

## Quickstart

```bash
pip install fastapi uvicorn numpy websockets httpx
export DO_LICENSE_SECRET=$(python -c "import secrets;print(secrets.token_hex(32))")
python server.py --demo-fleet 10 --meters-per-cell 1.0 --origin-lat 0.0 --origin-lon 0.0
# Open http://localhost:8000 for the 2-tab dark-mode command center
pip install do-fleet-os
