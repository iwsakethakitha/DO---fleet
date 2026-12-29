"""DO Fleet v2.0 Production Server."""
import asyncio, json, os, sqlite3, time
from collections import deque
from contextlib import asynccontextmanager
import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse

from adapters import (
    AIAgentAdapter, AgentOrder, CoordinateMapper, ExecutionIndex,
    Provider, ROS2BridgeAdapter, VDA5050Adapter
)
from auth_db import DB
from pathfinder import Fleet

class TaskStore:
    def __init__(self, db_path="do_fleet.db"):
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS tasks(
                task_id TEXT PRIMARY KEY, agent_id TEXT, framework TEXT,
                intent TEXT, task_name TEXT, pickup_zone TEXT, drop_zone TEXT,
                priority INT, status TEXT DEFAULT 'open', created REAL
            );
            CREATE TABLE IF NOT EXISTS providers(
                provider_id TEXT PRIMARY KEY, company_name TEXT, capability TEXT,
                location_xy TEXT, free_capacity INT, price_per_task REAL,
                trust_score REAL, lease_state TEXT, token TEXT, webhook_url TEXT
            );
        """)

    def save_task(self, o: AgentOrder):
        self.conn.execute(
            "INSERT OR REPLACE INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?)",
            (f"T-{o.task_name}", o.agent_id, o.framework, o.intent, o.task_name,
             o.pickup_zone, o.drop_zone, o.priority, "open", time.time())
        )
        self.conn.commit()

    def save_provider(self, p: Provider, webhook_url: str):
        self.conn.execute(
            "INSERT OR REPLACE INTO providers VALUES(?,?,?,?,?,?,?,?,?,?)",
            (p.provider_id, p.company_name, p.capability, json.dumps(p.location_xy),
             p.free_capacity, p.price_per_task, p.trust_score, p.lease_state, p.token, webhook_url)
        )
        self.conn.commit()

    def load_providers(self):
        rows = self.conn.execute("SELECT * FROM providers").fetchall()
        providers = {}
        for r in rows:
            p = Provider(
                r[0], r[1], r[2], tuple(json.loads(r[3])), r[4], r[5], r[6], r[7],
                simulated=False, seen=time.time(), token=r[8], webhook_url=r[9]
            )
            providers[p.provider_id] = p
        return providers


db = DB()
task_store = TaskStore()
index = ExecutionIndex()
mapper = CoordinateMapper(meters_per_cell=1.0, origin_lat=0.0, origin_lon=0.0)
fleet = None
vda_adapter = VDA5050Adapter()
agent_adapter = AIAgentAdapter()
ros2_bridges = {}
logs = deque(maxlen=40)
started_at = time.time()
lic_info = {"tier": "FREE", "max_robots": 3, "customer": "-"}


def add_log(msg: str):
    logs.appendleft(time.strftime("%H:%M:%S ") + msg)
    db.log(msg)


def snapshot():
    if not fleet:
        return {"map": ["."], "robots": [], "providers": [], "deliveries": 0, "rate": 0, "logs": list(logs), "badge": "IDLE"}
    paid = lic_info["tier"] != "FREE"
    count = len(fleet.robots)
    badge = f"{lic_info['tier']}: {count}/{lic_info['max_robots']} Robots" if paid else f"FREE DEMO: {count} Robots"
    return {
        "map": fleet.grid.rows,
        "robots": fleet.telemetry(),
        "providers": index.snapshot(),
        "deliveries": fleet.deliveries,
        "rate": round(fleet.deliveries * 60 / max(1, time.time() - started_at), 1),
        "logs": list(logs),
        "badge": badge
    }


@asynccontextmanager
async def lifespan(app: FastAPI):
    index.providers.update(task_store.load_providers())

    async def loop():
        tick_count = 0
        while True:
            try:
                tick_count += 1
                if fleet:
                    fleet.step()
                index.sweep()
                if fleet and tick_count % 25 == 0:
                    res = index.search_and_lock("heavy_lift", (10, 12), 5.0, simulated_only=True, job="AUTO-OVERFLOW")
                    if res:
                        lease, prov = res
                        add_log(f"[EXEC-INDEX] Handed off overflow to {prov.company_name} (${lease['price']:.2f}, locked)")
            except Exception as exc:
                add_log(f"[ERROR] {exc!r}")
            await asyncio.sleep(0.4)

    task = asyncio.create_task(loop())
    yield
    task.cancel()
    for p in index.providers.values():
        task_store.save_provider(p, p.webhook_url)


app = FastAPI(title="DO Fleet v2.0", lifespan=lifespan)

PAGE = """<!doctype html><meta charset=utf-8><title>DO Fleet v2.0</title><style>
body{margin:0;background:#0d1117;color:#e6edf3;font:13px system-ui;display:flex;flex-wrap:wrap;gap:12px;padding:12px}
canvas{background:#161b22;max-width:100%;border:1px solid #30363d}aside{flex:1;min-width:320px}
b{background:#238636;color:#fff;padding:3px 8px;border-radius:4px}
pre{white-space:pre-wrap;font-size:11px;height:280px;overflow:auto;background:#161b22;padding:8px;border:1px solid #30363d}</style>
<canvas id=c width=800 height=520></canvas><aside><h2>DO Fleet v2.0 (Production)</h2><b id=badge>connecting</b><p id=stats></p>
<h3>Global Execution Index (Live Providers)</h3><pre id=prov style="height:auto;max-height:120px"></pre>
<h3>Live Telemetry &amp; Index Log</h3><pre id=log></pre></aside>
<script>
const x=c.getContext('2d'),col={Tesla:'#f85149',Unitree:'#39c5cf',Kuka:'#f0883e'},
st={MOVING:'#3fb950',YIELDING:'#d29922',HANDOFF:'#a371f7',CHARGING:'#58a6ff',IDLE:'#7d8590'},
zone={'#':'#484f58',L:'#12414a',D:'#173d20',C:'#1c3356',P:'#21262d'};
function draw(s){const k=Math.min(800/s.map[0].length,520/s.map.length);x.clearRect(0,0,800,520);
s.map.forEach((r,j)=>[...r].forEach((v,i)=>{if(zone[v]){x.fillStyle=zone[v];x.fillRect(i*k,j*k,k-1,k-1)}}));
for(const r of s.robots){const a=(r.x+.5)*k,b=(r.y+.5)*k;x.fillStyle=col[r.brand]||'#fff';x.beginPath();x.arc(a,b,k*.4,0,7);x.fill();
x.strokeStyle=st[r.state]||'#fff';x.lineWidth=3;x.stroke();x.beginPath();x.moveTo(a,b);x.lineTo(a+Math.cos(r.heading)*k*.6,b+Math.sin(r.heading)*k*.6);x.stroke();
x.fillStyle='#fff';x.fillText(r.robot_id.slice(-2)+(r.order_id?'*':''),a-6,b-k*.5)}
badge.textContent=s.badge;stats.textContent=`Deliveries ${s.deliveries} | per min ${s.rate} | yielding ${s.robots.filter(r=>r.state=='YIELDING').length}`;
prov.textContent=s.providers.map(p=>`${p.company_name} [${p.capability}] $${p.price_per_task} -> ${p.lease_state}`).join('\\n')||'none';
log.textContent=s.logs.join('\\n')}
function connect(){const w=new WebSocket(location.origin.replace('http','ws')+'/ws');w.onmessage=e=>draw(JSON.parse(e.data));
w.onclose=()=>{badge.textContent='reconnecting';setTimeout(connect,1000)}}connect()
</script>"""


def check_license(request: Request):
    key = request.headers.get("X-License-Key", "")
    try:
        return db.verify(key)
    except ValueError as e:
        raise HTTPException(status_code=401, detail=str(e))


def check_agent_token(request: Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    expected = os.environ.get("DO_AGENT_TOKEN", "")
    if expected and token != expected:
        raise HTTPException(status_code=401, detail="bad agent token")


def check_index_token(request: Request):
    token = request.headers.get("Authorization", "").replace("Bearer ", "")
    expected = os.environ.get("DO_INDEX_TOKEN", "")
    if expected and token != expected:
        raise HTTPException(status_code=401, detail="bad index token")


@app.get("/", response_class=HTMLResponse)
def home():
    return PAGE


@app.post("/api/vda5050")
async def vda5050_state(m: dict, request: Request):
    check_license(request)
    try:
        t = vda_adapter.parse(m)
        if fleet:
            r = fleet.update_external(t.robot_id, (round(t.x), round(t.y)), t.battery_pct)
            if not r:
                fleet.register_external(t.robot_id, t.brand, (round(t.x), round(t.y)), t.battery_pct)
        return {"status": "ok", "robot_id": t.robot_id}
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@app.post("/api/agent/dispatch")
async def agent_dispatch(m: dict, request: Request):
    check_agent_token(request)
    check_license(request)
    if not request.headers.get("content-type", "").startswith("application/json"):
        raise HTTPException(status_code=415, detail="wrong content type")
    try:
        o = agent_adapter.parse(m)
    except (ValueError, KeyError, json.JSONDecodeError) as e:
        raise HTTPException(status_code=422, detail=str(e))
    task_store.save_task(o)
    if fleet:
        fleet.broker.queue.append(o.task_name)
    add_log(f"[AI-AGENT] {o.agent_id} ({o.framework}) dispatched {o.task_name}")
    return {"status": "queued", "task_name": o.task_name}


@app.post("/api/index/heartbeat")
async def index_heartbeat(m: dict, request: Request):
    check_index_token(request)
    webhook_url = m.get("webhook_url", "")
    try:
        p, is_new = index.heartbeat(m, request.headers.get("X-Provider-Token", ""), webhook_url)
        task_store.save_provider(p, webhook_url)
        resp = {"provider_id": p.provider_id, "online": True}
        if is_new:
            resp["provider_token"] = p.token
        if p.lease:
            resp["lease"] = p.lease
        return resp
    except (ValueError, PermissionError, OverflowError) as e:
        raise HTTPException(status_code=400 if isinstance(e, ValueError) else 401, detail=str(e))


@app.post("/api/index/execute")
async def index_execute(m: dict, request: Request):
    check_index_token(request)
    try:
        res = index.search_and_lock(m["capability"], m["origin"], m["max_price"])
        if not res:
            raise HTTPException(status_code=404, detail="no free match")
        lease, provider = res
        task_store.save_provider(provider, provider.webhook_url)
        add_log(f"[EXEC-INDEX] Locked {provider.company_name} for {m['capability']} (${lease['price']:.2f})")
        if provider.webhook_url:
            asyncio.create_task(send_webhook(provider.webhook_url, lease))
        return lease
    except KeyError as e:
        raise HTTPException(status_code=422, detail=f"missing {e}")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


async def send_webhook(url, payload):
    try:
        async with httpx.AsyncClient() as client:
            await client.post(url, json=payload, timeout=5.0)
    except Exception:
        pass


@app.post("/api/index/complete")
async def index_complete(m: dict, request: Request):
    check_index_token(request)
    lease = index.complete(m["lease_id"])
    if not lease:
        raise HTTPException(status_code=404, detail="lease not found")
    return {"status": "completed", "lease_id": m["lease_id"]}


@app.get("/api/robot/{robot_id}/command")
async def robot_command(robot_id: str, request: Request):
    check_license(request)
    if not fleet:
        raise HTTPException(status_code=404, detail="fleet not initialized")
    for r in fleet.robots:
        if r.id == robot_id:
            return {"robot_id": robot_id, "command": r.last_command or {"action": "HOLD", "reason": "no_plan"}}
    raise HTTPException(status_code=404, detail="robot not found")


@app.get("/api/state")
async def get_state(request: Request):
    check_license(request)
    return snapshot()


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    try:
        while True:
            await ws.send_json(snapshot())
            await asyncio.sleep(0.4)
    except WebSocketDisconnect:
        pass


def main():
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo-fleet", type=int, default=0)
    ap.add_argument("--license", default="")
    ap.add_argument("--meters-per-cell", type=float, default=1.0)
    ap.add_argument("--origin-lat", type=float, default=0.0)
    ap.add_argument("--origin-lon", type=float, default=0.0)
    ap.add_argument("--ros2", nargs="+", default=[])
    a = ap.parse_args()

    global fleet, mapper, lic_info
    lic_info = db.verify(a.license)
    mapper = CoordinateMapper(a.meters_per_cell, a.origin_lat, a.origin_lon)

    if a.demo_fleet > 0:
        fleet = Fleet(a.demo_fleet, mapper=mapper, log=add_log)
        index.seed_demo()

    for ns in a.ros2:
        def make_telemetry_handler(namespace):
            def handler(t):
                if fleet:
                    r = fleet.update_external(t.robot_id, (round(t.x), round(t.y)), t.battery_pct)
                    if not r:
                        fleet.register_external(t.robot_id, t.brand, (round(t.x), round(t.y)), t.battery_pct)
            return handler
        ros2_bridges[ns] = ROS2BridgeAdapter(ns, make_telemetry_handler(ns))

    uvicorn.run(app, host="127.0.0.1", port=8000)


if __name__ == "__main__":
    main()
