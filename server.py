"""DO Fleet web command center."""
import argparse, asyncio, os, time
from collections import deque
from contextlib import asynccontextmanager
import uvicorn
from fastapi import Body, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from adapters import ROS2BridgeAdapter, VDA5050Adapter
from auth_db import DB
from pathfinder import Fleet

DEMO_CAP = 10          # simulated robots allowed without a licence
PAGE = """<!doctype html><meta charset=utf-8><title>DO Fleet</title><style>
body{margin:0;background:#0d1117;color:#e6edf3;font:13px system-ui;display:flex;flex-wrap:wrap;gap:12px;padding:12px}
canvas{background:#161b22;max-width:100%}aside{flex:1;min-width:300px}b{background:#a371f7;color:#0d1117;padding:3px 8px;border-radius:4px}
pre{white-space:pre-wrap;font-size:11px;height:420px;overflow:auto;background:#161b22;padding:8px}</style>
<canvas id=c width=800 height=520></canvas><aside><h2>DO Fleet</h2><b id=badge>connecting</b><p id=stats></p><pre id=log></pre></aside>
<script>
const x=c.getContext('2d'),col={Tesla:'#f85149',Unitree:'#39c5cf',Kuka:'#f0883e'},
st={MOVING:'#3fb950',YIELDING:'#d29922',HANDOFF:'#a371f7',CHARGING:'#58a6ff',IDLE:'#7d8590'},
zone={'#':'#484f58',L:'#12414a',D:'#173d20',C:'#1c3356',P:'#21262d'};
function draw(s){const k=Math.min(800/s.map[0].length,520/s.map.length);x.clearRect(0,0,800,520);
s.map.forEach((r,j)=>[...r].forEach((v,i)=>{if(zone[v]){x.fillStyle=zone[v];x.fillRect(i*k,j*k,k-1,k-1)}}));
for(const r of s.robots){const a=(r.x+.5)*k,b=(r.y+.5)*k;x.fillStyle=col[r.brand]||'#fff';x.beginPath();x.arc(a,b,k*.4,0,7);x.fill();
x.strokeStyle=st[r.state]||'#fff';x.lineWidth=3;x.stroke();x.beginPath();x.moveTo(a,b);x.lineTo(a+Math.cos(r.heading)*k*.6,b+Math.sin(r.heading)*k*.6);x.stroke();
x.fillStyle='#fff';x.fillText(r.robot_id.slice(-2)+(r.order_id?'*':''),a-6,b-k*.5)}
badge.textContent=s.badge;stats.textContent=`Deliveries ${s.deliveries} | per minute ${s.rate} | yielding ${s.robots.filter(r=>r.state=='YIELDING').length} | ring = state, * = has task`;
log.textContent=s.logs.join('\\n')}
function connect(){const w=new WebSocket(location.origin.replace('http','ws')+'/ws');w.onmessage=e=>draw(JSON.parse(e.data));
w.onclose=()=>{badge.textContent='reconnecting';setTimeout(connect,1000)}}connect()
</script>"""

def create_app(demo=0, key=None, ros2=(), tick=0.4):
    db, logs, external, bridges = DB(), deque(maxlen=40), {}, []
    lic = db.verify(key)
    paid = lic["tier"] != "FREE"
    limit = lic["max_robots"] if paid else max(lic["max_robots"], DEMO_CAP)

    def log(message):
        logs.appendleft(time.strftime("%H:%M:%S ") + message); db.log(message)

    fleet = Fleet(min(demo, limit), log=log, on_delivery=db.delivery)
    started = time.time()

    def count(): return len(fleet.robots) + len(external)

    def ingest(t):
        if t.robot_id not in external:
            if count() >= limit: return False
            log(f"[BRIDGE] {t.robot_id} joined")
        external[t.robot_id] = t
        return True

    if ros2:
        if not paid: raise SystemExit("ROS 2 bridge requires a PRO or ENTERPRISE key")
        bridges = [ROS2BridgeAdapter(ns, ingest) for ns in ros2]
        if not all(b.available for b in bridges): log("[ROS2] rclpy not installed; bridge disabled")

    def snapshot():
        if paid: badge = f'{lic["tier"]}: {count()}/{limit} Robots'
        elif count() <= 3: badge = f"FREE: {count()}/3 Robots"
        else: badge = f"FREE DEMO: {count()} simulated robots"
        ext = [{**t.dict(), "state": "MOVING" if t.driving else "IDLE"} for t in list(external.values())]
        return {"map": fleet.grid.rows, "robots": fleet.telemetry() + ext, "badge": badge,
                "deliveries": fleet.deliveries, "logs": list(logs),
                "rate": round(fleet.deliveries * 60 / max(1, time.time() - started), 1)}

    async def simulate():
        while True:
            try:
                fleet.blocked = frozenset((round(t.x), round(t.y)) for t in list(external.values()))
                fleet.step()
            except Exception as exc:
                log(f"[ERROR] {exc!r}")
            await asyncio.sleep(tick)

    @asynccontextmanager
    async def lifespan(_):
        task = asyncio.create_task(simulate())
        yield
        task.cancel()

    app = FastAPI(title="DO Fleet", lifespan=lifespan)

    @app.get("/", response_class=HTMLResponse)
    def home(): return PAGE

    @app.get("/api/state")
    def state(): return snapshot()

    @app.get("/api/analytics")
    async def analytics():
        if not paid: raise HTTPException(402, "Requires PRO or ENTERPRISE")
        return db.analytics()

    @app.post("/api/vda5050")
    async def vda5050(message: dict = Body(...)):
        if not paid: raise HTTPException(402, "Requires PRO or ENTERPRISE")
        try: t = VDA5050Adapter().parse(message)
        except (KeyError, TypeError, ValueError) as exc: raise HTTPException(422, repr(exc))
        if not ingest(t): raise HTTPException(403, "Licensed robot limit reached")
        return t.dict()

    @app.websocket("/ws")
    async def ws(socket: WebSocket):
        await socket.accept()
        try:
            while True:
                await socket.send_json(snapshot()); await asyncio.sleep(tick)
        except (WebSocketDisconnect, RuntimeError):
            pass

    return app

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo-fleet", type=int, default=0)
    ap.add_argument("--license", default=os.environ.get("DO_LICENSE_KEY"))
    ap.add_argument("--ros2", nargs="*", default=[], help="robot namespaces")
    ap.add_argument("--host", default="127.0.0.1", help="no authentication: keep local")
    ap.add_argument("--port", type=int, default=8000)
    a = ap.parse_args()
    uvicorn.run(create_app(a.demo_fleet, a.license, a.ros2), host=a.host, port=a.port)

if __name__ == "__main__":
    main()
