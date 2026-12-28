![DO Fleet Live Demo](demo.gif)


# DO Fleet v1.0

Coordinate robots from different brands on one warehouse map.

## Quickstart (Python 3.9+)

    pip install fastapi uvicorn numpy websockets
    python server.py --demo-fleet 10      # http://localhost:8000

## Architecture

    VDA5050 (POST) ─┐
    ROS 2 topics  ──┼─> adapters ─> server ─> WebSocket ─> dashboard
    Sim vendors   ──┘                 │
                       pathfinder (traffic + broker)    auth_db (SQLite, licences)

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
