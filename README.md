![DO Fleet Live Demo](demo.gif)

Author , Founder & Creator: I.W. Saketh Akitha — a 16-year-old software architect and founder from Sri Lanka.
    
# DO Fleet: Universal Execution Index for Software AI Agents & Physical Robots (v2.0)

A production-ready live capability search engine and unified orchestration protocol connecting **Digital Software AI Agents (OpenAI, Claude, LangChain, MCP)** and **Physical Multi-Brand Robots (VDA5050, ROS 2, Tesla, Unitree, Kuka)** on one shared execution layer.

Index: providers send heartbeats with capability, free capacity and price.
Search and route: one call ranks matches by distance, price and trust.
Instant lease and lock: the winner goes `ACTIVE -> HANDOFF -> STANDBY_LOCKED`, so nobody else can book it until it completes or the lease expires.
Real-world mapping: automatic coordinate scaling between meters/GPS and the planning grid.

Quickstart (Python 3.9+)
pip install do-fleet-os
do-fleet --demo-fleet 10 --meters-per-cell 1.0 --origin-lat 0.0 --origin-lon 0.0
pip install fastapi uvicorn numpy websockets httpx
python server.py --demo-fleet 10 --meters-per-cell 1.0 --origin-lat 0.0 --origin-lon 0.0      # http://localhost:8000

Architecture
VDA5050 (POST) ─┐
ROS 2 topics  ──┼─> adapters ─> server ─> WebSocket ─> dashboard
Sim vendors   ──┤                 │
AI agents     ──┘ (POST /api/agent/dispatch)
Providers ──> /api/index/* ──> ExecutionIndex (in adapters)
                   pathfinder (traffic + broker)    auth_db (SQLite, licences)

Agent API
curl -X POST http://localhost:8000/api/agent/dispatch \
  -H "Content-Type: application/json" \
  -d '{"agent_id":"openai-agent-1","framework":"MCP","task_name":"URGENT-MED-01","priority":1}'

| Field|Notes|
| ---|---|
| agent_id, framework|required; framework is OpenAI, Anthropic, Claude, LangChain or MCP|
| task_name|required for dispatch; unique among open tasks;  DEL- is reserved|
| intent|dispatch  (default) or  rate_limit  (hands open tasks to another active agent)|
| priority|1 (highest) to 5, default 3; orders the task queue, not traffic right of way|
| pickup_zone, drop_zone|accepted but not yet used for routing: the nearest free bay is chosen|

Tool-call shapes with `arguments`, `input`, `tool_input` or `params.arguments` are also accepted, with `agent_id` and `framework` at the top level or inside them. This is an HTTP endpoint, not an MCP server.
Responses: 200 queued, 401 bad token, 409 duplicate, 415 wrong content type, 422 invalid, 429 limit reached. Set `DO_AGENT_TOKEN` to require `Authorization: Bearer <token>`.

Robot Command API (Real Robots)
Real robots or MQTT-to-HTTP bridges poll their next conflict-free waypoint or YIELD/HOLD instruction in real time.
curl http://localhost:8000/api/robot/VDA5050-01/command -H "X-License-Key: DO-ENT-..."

Execution Index API
Send `Content-Type: application/json` on every call.

`POST /api/index/heartbeat` (every 30 s or so; offline after 60 s silent, removed after 10 min)
{"provider_id":"acme-crane-1","company_name":"Acme Lifts","capability":"heavy_lift",
 "location_xy":[12,4],"free_capacity":2,"price_per_task":2.1, "webhook_url":"https://..."}
The first reply contains `provider_token`. Save it and send it as `X-Provider-Token` on later heartbeats. While you are locked, the reply includes `lease` with its `lease_id`.

`POST /api/index/execute`
curl -X POST http://localhost:8000/api/index/execute -H "Content-Type: application/json" \
  -d '{"capability":"heavy_lift","origin":[10,12],"max_price":5.0}'
Returns `lease_id`, the provider, price and `expires_in_s`. 404 means no free match; retry later.

`POST /api/index/complete` with `{"lease_id":"..."}` releases the lock. Unfinished leases expire after 120 s. Simulated providers complete by themselves after 8 s.

Ranking: lowest of 0.4 x distance + 0.3 x price + 0.3 x (1 - trust), with distance and price scaled to the largest among matches. New providers get trust 0.5 and cannot set their own. There is no API to change trust yet.

Limits: a lease is a reservation inside this server, not a contract or payment, and nothing is dispatched to the provider beyond the heartbeat reply. One lease per provider at a time. Data is in memory and lost on restart (tasks and providers are persisted to SQLite). `location_xy` and `origin` use warehouse map cells, not GPS. Demo providers are fictional and imply no affiliation with any company. Set `DO_INDEX_TOKEN` to require `Authorization: Bearer <token>` on these three endpoints; without it, anyone who can reach the server can register or lease.

Licences
export DO_LICENSE_SECRET=$(python -c "import secrets;print(secrets.token_hex(32))")
python auth_db.py --generate-key "Acme Warehouse" 50
python server.py --demo-fleet 12 --license DO-ENT-...
Keep the secret: the server needs the same one to verify keys. HMAC suits servers you host. For self-hosted customers, move to public-key signatures. Open source code can also be edited to skip checks, so enforce terms contractually.

Integration
VDA5050: POST each `state` message to `/api/vda5050`. The standard transport is MQTT, so you need a small forwarder. Coordinates must be in map cells. The server generates standard VDA5050 2.0 order JSON payloads (`orderId`, `orderUpdateId`, `nodes`, `edges`) for outbound commands.
ROS 2:`python server.py --ros2 robot1 robot2 --license KEY` reads `/robot1/odom` and `/robot1/battery_state`. Publishes planned waypoints to `/{ns}/goal_pose` (`geometry_msgs/PoseStamped`) and automatic traffic-yield pauses (`cmd_vel = 0` when another robot has right-of-way, resuming automatically once clear).
Real-world coordinates: use `--meters-per-cell`, `--origin-lat`, and `--origin-lon` to automatically map real-world meters/GPS onto the DO Fleet planning grid.

Map
Edit `warehouse_map.json`: `#` shelf, `.` floor, `L` loading, `D` drop, `C` charger, `P` parking. L, D, C and P are endpoints: put them on the edges, never in a through route.

Proposed pricing

| Tier|Robots|Features|Price (suggestion)|
| ---|---|---|---|
| FREE|3 (simulated demo up to 10)|dashboard, traffic control|$0|
| PRO|per key|VDA5050, ROS 2, analytics, real robot command polling|$25 / robot / month|
| ENTERPRISE|50+|PRO plus support, SLA, webhook providers|custom|
