![DO Fleet Live Demo](demo.gif)


# DO Fleet v1.1: Hybrid AI Agent + Multi-Brand Robot Orchestration

One coordination protocol for digital AI agents (OpenAI, Claude, LangChain, MCP-based) and robots (Tesla, Unitree, Kuka, ROS 2, VDA5050). Agents create delivery tasks; the broker assigns them to robots and the traffic controller routes those robots. Vendor robots and demo agents are simulated.

## Quickstart (Python 3.9+)

    pip install fastapi uvicorn numpy websockets
    python server.py --demo-fleet 10      # http://localhost:8000

## Architecture

    VDA5050 (POST) ─┐
    ROS 2 topics  ──┼─> adapters ─> server ─> WebSocket ─> dashboard
    Sim vendors   ──┤                 │
    AI agents     ──┘ (POST /api/agent/dispatch)
                       pathfinder (traffic + broker)    auth_db (SQLite, licences)

## Agent API

    curl -X POST http://localhost:8000/api/agent/dispatch \
      -H "Content-Type: application/json" \
      -d '{"agent_id":"openai-agent-1","framework":"MCP","task_name":"URGENT-MED-01","priority":1}'

| Field | Notes |
|---|---|
| agent_id, framework | required; framework is OpenAI, Anthropic, Claude, LangChain or MCP |
| task_name | required for dispatch; unique among open tasks; `DEL-` is reserved |
| intent | `dispatch` (default) or `rate_limit` (hands open tasks to another active agent) |
| priority | 1 (highest) to 5, default 3; orders the task queue, not traffic right of way |
| pickup_zone, drop_zone | accepted but not yet used for routing: the nearest free bay is chosen |

Tool-call shapes with `arguments`, `input`, `tool_input` or `params.arguments` are also accepted, with `agent_id` and `framework` at the top level or inside them. This is an HTTP endpoint, not an MCP server.

Responses: 200 queued, 401 bad token, 409 duplicate, 415 wrong content type, 422 invalid, 429 limit reached. Set `DO_AGENT_TOKEN` to require `Authorization: Bearer <token>`.

A 200 means queued, not delivered. Watch the dashboard log or `GET /api/state`. Tasks are held in memory and lost on restart. Dispatch goes to the simulated fleet (run with `--demo-fleet`); VDA5050 and ROS 2 robots are not sent tasks yet.

## Licences

    export DO_LICENSE_SECRET=$(python -c "import secrets;print(secrets.token_hex(32))")
    python auth_db.py --generate-key "Acme Warehouse" 50
    python server.py --demo-fleet 12 --license DO-ENT-...

Keep the secret: the server needs the same one to verify keys. HMAC suits servers you host. For self-hosted customers, move to public-key signatures. Open source code can also be edited to skip checks, so enforce terms contractually.

## Integration
- **VDA5050:** POST each `state` message to `/api/vda5050`. The standard transport is MQTT, so you need a small forwarder. Coordinates must be in map cells.
- **ROS 2:** `python server.py --ros2 robot1 robot2 --license KEY` reads `/robot1/odom` and `/robot1/battery_state`. `ROS2BridgeAdapter.hold()` sends zero `cmd_vel`; the server does not call it automatically.

## Map
Edit `warehouse_map.json`: `#` shelf, `.` floor, `L` loading, `D` drop, `C` charger, `P` parking. L, D, C and P are endpoints: put them on the edges, never in a through route.

## Before real deployment
Traffic guarantees apply to simulated robots only. External robots are displayed and avoided by new plans, but not commanded. There is no authentication, TLS or safety certification. `pip install do-fleet` works only once you publish the package (check that the name is free).

## Proposed pricing
| Tier | Robots | Features | Price (suggestion) |
|---|---|---|---|
| FREE | 3 (simulated demo up to 10) | dashboard, traffic control | $0 |
| PRO | per key | VDA5050, ROS 2, analytics | $25 / robot / month |
| ENTERPRISE | 50+ | PRO plus support and SLA | custom |
