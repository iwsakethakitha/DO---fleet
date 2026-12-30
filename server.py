"""DO OS v3.0 Server + Clean 2-Tab Web Command Center."""
import asyncio, json, math, os, sqlite3, time, httpx
from collections import deque
from contextlib import asynccontextmanager
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Request
from fastapi.responses import HTMLResponse
import uvicorn

if len(os.environ.get("DO_LICENSE_SECRET", "")) < 32:
    os.environ["DO_LICENSE_SECRET"] = "do-os-default-dev-secret-key-32-chars-minimum"

from do_core import AIRuntimeRegistry
from adapters import VDA5050Adapter, ROS2BridgeAdapter, ExecutionIndex, CoordinateMapper
from pathfinder import Fleet
from auth_db import DB

db = DB()
conn = sqlite3.connect("do_os.db", check_same_thread=False)
runtime = AIRuntimeRegistry(conn)
index = ExecutionIndex()
mapper = CoordinateMapper(meters_per_cell=1.0, origin_lat=0.0, origin_lon=0.0)
fleet = None
vda_adapter = VDA5050Adapter()
ros2_bridges = {}
logs = deque(maxlen=60)

def add_log(msg: str):
    logs.appendleft(f"{time.strftime('%H:%M:%S')} {msg}")
    db.log(msg)

DASHBOARD_HTML = """<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>DO OS v3.0 Command Center</title>
<style>:root{--bg:#0d1117;--card:#161b22;--border:#30363d;--text:#c9d1d9;--accent:#58a6ff;--green:#3fb950;--yellow:#d29922;--red:#f85149}
*{box-sizing:border-box;margin:0;padding:0}body{background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;font-size:14px}
.tabs{display:flex;border-bottom:1px solid var(--border);background:#010409}.tab{padding:14px 24px;cursor:pointer;border-bottom:2px solid transparent;color:#8b949e;font-weight:600}.tab.active{color:var(--accent);border-bottom-color:var(--accent)}
.content{padding:20px;display:none}.content.active{display:block}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(280px,1fr));gap:16px}
.card{background:var(--card);border:1px solid var(--border);border-radius:6px;padding:16px}.card h3{margin-bottom:8px;color:var(--accent)}
.stat{display:flex;justify-content:space-between;padding:4px 0;border-bottom:1px solid var(--border)}.stat:last-child{border:none}
.badge{display:inline-block;padding:2px 8px;border-radius:12px;font-size:11px;font-weight:600}
.badge-active{background:#1a3a2a;color:var(--green)}.badge-idle{background:#1a1a2a;color:#8b949e}
canvas{background:var(--card);border:1px solid var(--border);border-radius:6px;width:100%;max-width:860px;height:420px}
.log-panel{background:var(--card);border:1px solid var(--border);border-radius:6px;padding:12px;height:200px;overflow-y:auto;font-family:monospace;font-size:12px;margin-top:16px}
.log-entry{padding:3px 0;border-bottom:1px solid var(--border)}</style></head>
<body><div class="tabs"><div class="tab active" onclick="switchTab(0)">Tab 1: AI Runtime &amp; Execution Index</div><div class="tab" onclick="switchTab(1)">Tab 2: Physical Robot Fleet</div></div>
<div id="tab0" class="content active"><h3 style="margin-bottom:12px">Registered AI Passports &amp; Micro-Wallets</h3><div class="grid" id="ai-grid"></div><div id="idx-box"></div></div>
<div id="tab1" class="content"><canvas id="fleet-canvas" width="800" height="520"></canvas><div class="log-panel" id="log-panel"></div></div>
<script>function switchTab(i){document.querySelectorAll('.tab').forEach((t,j)=>t.classList.toggle('active',j===i));document.querySelectorAll('.content').forEach((c,j)=>c.classList.toggle('active',j===i))}
function connect(){const ws=new WebSocket(location.origin.replace('http','ws')+'/ws');ws.onmessage=e=>render(JSON.parse(e.data));ws.onclose=()=>setTimeout(connect,1500)}
function render(d){
  document.getElementById('ai-grid').innerHTML=d.passports.map(p=>`<div class="card"><h3>${p.name}</h3><div class="stat"><span>Passport</span><code>${p.passport_id}</code></div><div class="stat"><span>Type</span><span>${p.entity_type}</span></div><div class="stat"><span>Wallet</span><span>$${p.wallet.balance.toFixed(2)}</span></div><div class="stat"><span>Status</span><span class="badge badge-active">${p.status}</span></div></div>`).join('')||'<p>No passports yet</p>';
  document.getElementById('idx-box').innerHTML=d.providers.length?`<h3 style="margin:24px 0 12px">Global Execution Index (Live Providers &amp; Trust Scores)</h3><div class="grid">${d.providers.map(p=>`<div class="card"><h3>${p.company_name}</h3><div class="stat"><span>Capability</span><span>${p.capability}</span></div><div class="stat"><span>Price</span><span>$${p.price_per_task}</span></div><div class="stat"><span>Trust Score</span><span>${(p.trust_score*100).toFixed(1)}%</span></div><div class="stat"><span>State</span><span class="badge ${p.lease_state==='ACTIVE'?'badge-active':'badge-idle'}">${p.lease_state}</span></div></div>`).join('')}</div>`:'';
  const cv=document.getElementById('fleet-canvas'),ctx=cv.getContext('2d'),col={Tesla:'#f85149',Unitree:'#39c5cf',Kuka:'#f0883e'};
  ctx.clearRect(0,0,800,520);const w=800/40,h=520/26;
  d.robots.forEach(r=>{const x=(r.x+.5)*w,y=(r.y+.5)*h;ctx.beginPath();ctx.arc(x,y,7,0,Math.PI*2);ctx.fillStyle=col[r.brand]||'#58a6ff';ctx.fill();ctx.fillStyle='#fff';ctx.font='10px monospace';ctx.fillText(r.robot_id.slice(-2),x+9,y+3)});
  document.getElementById('log-panel').innerHTML=d.logs.map(l=>`<div class="log-entry">${l}</div>`).join('');
}connect()</script></body></html>"""

@asynccontextmanager
async def lifespan(app: FastAPI):
    index.providers.update(db.load_providers())
    async def loop():
        tick = 0
        while True:
            try:
                tick += 1
                if fleet:
                    fleet.step()
                index.sweep()
                if fleet and tick % 20 == 0:
                    lease, prov = index.search_and_lock("code_audit", (0, 0), 1.0, simulated_only=True, job="AI-VERIFY")
                    if lease:
                        add_log(f"[AI-INDEX] Locked {prov.company_name} for {lease['capability']} (${lease['price']:.2f})")
            except Exception as exc:
                add_log(f"[ERR] {exc!r}")
            await asyncio.sleep(0.4)
    task = asyncio.create_task(loop())
    yield
    task.cancel()
    for p in index.providers.values():
        db.save_provider(p.provider_id, p.company_name, p.capability, p.location_xy, p.free_capacity, p.price_per_task, p.trust_score, p.lease_state, p.token, p.webhook_url)

app = FastAPI(title="DO OS v3.0", lifespan=lifespan)

def check_license(request: Request):
    key = request.headers.get("X-License-Key", "")
    try:
        return db.verify(key)
    except ValueError as e:
        raise HTTPException(status_code=401, detail=str(e))

@app.get("/", response_class=HTMLResponse)
async def dashboard():
    return DASHBOARD_HTML

@app.post("/api/runtime/register")
async def register_ai(m: dict, request: Request):
    check_license(request)
    et = m.get("entity_type", "software_ai")
    if et not in ("software_ai", "physical_ai"):
        raise HTTPException(422, "Invalid entity_type")
    passport = runtime.register(et, m.get("name", "unnamed"), float(m.get("initial_balance", 10.0)), float(m.get("spend_cap", 100.0)))
    add_log(f"[PASSPORT] Issued {passport.passport_id} to {passport.name}")
    return passport.dict()

@app.post("/api/runtime/memory")
async def set_memory(m: dict, request: Request):
    check_license(request)
    pid, key, val = m.get("passport_id"), m.get("key"), m.get("value")
    if not (pid and key):
        raise HTTPException(422, "Missing passport_id or key")
    runtime.set_memory(pid, key, val)
    return {"status": "stored"}

@app.get("/api/runtime/memory/{passport_id}")
async def get_memory(passport_id: str, request: Request):
    check_license(request)
    return runtime.get_memory(passport_id)

@app.post("/api/index/heartbeat")
async def index_heartbeat(m: dict, request: Request):
    wh_url = m.get("webhook_url", "")
    try:
        p, is_new = index.heartbeat(m, request.headers.get("X-Provider-Token", ""), wh_url)
        db.save_provider(p.provider_id, p.company_name, p.capability, p.location_xy, p.free_capacity, p.price_per_task, p.trust_score, p.lease_state, p.token, wh_url)
        resp = {"provider_id": p.provider_id, "online": True, "trust_score": p.trust_score}
        if is_new:
            resp["provider_token"] = p.token
        if p.lease:
            resp["lease"] = p.lease
        return resp
    except (ValueError, PermissionError, OverflowError) as e:
        raise HTTPException(400 if isinstance(e, ValueError) else 401, detail=str(e))

@app.post("/api/index/execute")
async def index_execute(m: dict, request: Request):
    check_license(request)
    try:
        origin = m.get("origin", [0, 0])
        lease, provider = index.search_and_lock(m["capability"], origin, m["max_price"])
        if not lease:
            raise HTTPException(404, "no free match")
        payer_id = m.get("payer_id", "system")
        receipt = runtime.settle_payment(payer_id, provider.provider_id, lease["price"], lease["lease_id"])
        db.save_provider(provider.provider_id, provider.company_name, provider.capability, provider.location_xy, provider.free_capacity, provider.price_per_task, provider.trust_score, provider.lease_state, provider.token, provider.webhook_url)
        add_log(f"[EXECUTE] {lease['capability']} -> {provider.company_name} (${lease['price']:.2f})")
        if provider.webhook_url:
            asyncio.create_task(send_webhook(provider.webhook_url, {**lease, "receipt_id": receipt}))
        lease["receipt_id"] = receipt
        return lease
    except KeyError as e:
        raise HTTPException(422, f"missing {e}")
    except ValueError as e:
        raise HTTPException(400, str(e))

async def send_webhook(url, payload):
    try:
        async with httpx.AsyncClient() as c:
            await c.post(url, json=payload, timeout=5)
    except Exception:
        pass

@app.get("/api/index/result/{lease_id}")
async def get_result(lease_id: str, request: Request):
    check_license(request)
    for p in index.providers.values():
        if p.lease and p.lease["lease_id"] == lease_id:
            return {"lease": p.lease, "status": "locked"}
    return {"status": "completed_or_not_found"}

@app.post("/api/index/complete")
async def index_complete(m: dict, request: Request):
    check_license(request)
    lease = index.complete(m["lease_id"])
    if not lease:
        raise HTTPException(404, "lease not found")
    prov = index.providers.get(lease["provider_id"])
    if prov:
        prov.trust_score = min(1.0, round(prov.trust_score + 0.01, 4))
    return {"status": "completed", "lease_id": m["lease_id"], "new_trust_score": prov.trust_score if prov else 0.5}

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
        raise HTTPException(422, str(e))

@app.get("/api/robot/{robot_id}/command")
async def robot_command(robot_id: str, request: Request):
    check_license(request)
    if not fleet:
        raise HTTPException(404, "fleet not initialized")
    for r in fleet.robots:
        if r.id == robot_id:
            return {"robot_id": robot_id, "command": r.last_command or {"action": "HOLD", "reason": "no_plan"}}
    raise HTTPException(404, "robot not found")

@app.get("/api/state")
async def get_state(request: Request):
    check_license(request)
    passports = [runtime.get_passport(pid).dict() for pid in [row[0] for row in conn.execute("SELECT passport_id FROM ai_passports").fetchall()] if runtime.get_passport(pid)]
    return {"time": fleet.t if fleet else 0, "deliveries": fleet.deliveries if fleet else 0, "robots": fleet.telemetry() if fleet else [], "providers": index.snapshot(), "passports": passports}

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    try:
        while True:
            passports = [runtime.get_passport(pid).dict() for pid in [row[0] for row in conn.execute("SELECT passport_id FROM ai_passports").fetchall()] if runtime.get_passport(pid)]
            await ws.send_json({"robots": fleet.telemetry() if fleet else [], "providers": index.snapshot(), "passports": passports, "logs": list(logs)})
            await asyncio.sleep(0.5)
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
    global fleet, mapper
    mapper = CoordinateMapper(a.meters_per_cell, a.origin_lat, a.origin_lon)
    if a.demo_fleet > 0:
        fleet = Fleet(a.demo_fleet, mapper=mapper, log=add_log)
        index.seed_demo()
        if not conn.execute("SELECT 1 FROM ai_passports").fetchone():
            runtime.register("software_ai", "Claude-CodeAuditor", 50.0, 500.0)
            runtime.register("software_ai", "GPT-LogisticsBrain", 120.0, 1000.0)
            runtime.register("physical_ai", "Unitree-H1-Edge", 35.0, 200.0)
    for ns in a.ros2:
        def make_handler(namespace):
            def handler(t):
                if fleet:
                    r = fleet.update_external(t.robot_id, (round(t.x), round(t.y)), t.battery_pct)
                    if not r:
                        fleet.register_external(t.robot_id, t.brand, (round(t.x), round(t.y)), t.battery_pct)
            return handler
        ros2_bridges[ns] = ROS2BridgeAdapter(ns, make_handler(ns))
    uvicorn.run(app, host="0.0.0.0", port=8000)

if __name__ == "__main__":
    main()
