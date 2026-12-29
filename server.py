"""DO Fleet web command center."""
import argparse, asyncio, hmac, os, time
from collections import deque
from contextlib import asynccontextmanager
import uvicorn
from fastapi import Body, FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from adapters import (AIAgentAdapter, ExecutionIndex, ROS2BridgeAdapter,
                      SimAIAgent, VDA5050Adapter)
from auth_db import DB
from pathfinder import Fleet

DEMO_CAP = 10          # simulated robots allowed without a licence
MAX_OPEN, MAX_AGENTS = 100, 50

class AgentHub:
    """Feeds AI agent orders into the TaskBroker queue and tracks them."""
    def __init__(self, fleet, log):
        self.fleet, self.log, self.orders, self.agents, self.tick = fleet, log, {}, {}, 0
        self.adapter = AIAgentAdapter()
        self.sims = [SimAIAgent("OpenAI-OrderAgent", "OpenAI", 4),
                     SimAIAgent("Claude-InventoryAgent", "Claude", 6)]

    def agent(self, agent_id, framework):
        if agent_id not in self.agents and len(self.agents) >= MAX_AGENTS:
            raise OverflowError("agent limit reached")
        return self.agents.setdefault(agent_id, {"agent_id": agent_id, "framework": framework,
            "status": "ACTIVE", "until": 0, "dispatched": 0, "completed": 0})

    def submit(self, o):
        a = self.agent(o.agent_id, o.framework)
        if o.intent == "rate_limit":
            return self.rate_limit(a)
        if a["status"] != "ACTIVE": raise OverflowError("agent is rate limited")
        if o.task_name in self.orders: raise KeyError("task is already open")
        if len(self.orders) >= MAX_OPEN: raise OverflowError("too many open tasks")
        self.orders[o.task_name] = {"order": o, "owner": o.agent_id, "robot": None}
        self.fleet.broker.queue.append(o.task_name)
        a["dispatched"] += 1
        self.log(f"[AI-AGENT] {o.agent_id} ({o.framework}) queued {o.task_name} P{o.priority}")
        return {"status": "queued", "task_name": o.task_name, "agent_id": o.agent_id}

    def rate_limit(self, a):
        a["status"], a["until"] = "RATE_LIMITED", self.tick + 40
        sims = {s.agent_id for s in self.sims}          # sims never hand work to real agents
        peer = next((p for p in self.agents.values() if p["status"] == "ACTIVE"
                     and (p["agent_id"] in sims or a["agent_id"] not in sims)), None)
        moved = []
        if peer:
            for name, rec in self.orders.items():
                if rec["owner"] == a["agent_id"]:
                    rec["owner"] = peer["agent_id"]; moved.append(name)
        to = peer["agent_id"] if peer else "nobody available"
        self.log(f"[AI-AGENT] {a['agent_id']} RATE_LIMIT -> HANDOFF to {to} ({len(moved)} tasks)")
        return {"status": "rate_limited", "handoff_to": peer and to, "tasks": moved}

    def auto_task(self):
        self.fleet.broker.n += 1
        return f"DEL-{self.fleet.broker.n:04d}"

    def before_step(self, demo):
        self.tick += 1
        for a in self.agents.values():
            if a["status"] != "ACTIVE" and self.tick >= a["until"]:
                a["status"] = "ACTIVE"
        if demo:
            for i, sim in enumerate(self.sims):
                a = self.agent(sim.agent_id, sim.framework)
                if (self.tick + i * 6) % 12 or a["status"] != "ACTIVE" or len(self.orders) >= 20:
                    continue
                name = self.auto_task()
                if sim.used >= sim.limit:          # simulated token budget spent
                    sim.used = 0
                    peer = self.rate_limit(a)["handoff_to"]
                    sim = next((s for s in self.sims if s.agent_id == peer), None)
                    if not sim: continue
                sim.used += 1
                self.submit(self.adapter.parse(sim.message(name, 2 + i)))
        # AI orders go first, most urgent first; automatic deliveries follow.
        self.fleet.broker.queue.sort(
            key=lambda n: self.orders[n]["order"].priority if n in self.orders else 9)

    def after_step(self):
        for r in self.fleet.robots:
            rec = self.orders.get(r.task)
            if rec and rec["robot"] != r.id:
                rec["robot"] = r.id
                self.log(f"[AI-AGENT] {rec['owner']} -> Dispatched {r.task} to {r.id}")

    def done(self, task):
        rec = self.orders.pop(task, None)
        if rec:
            self.agents[rec["owner"]]["completed"] += 1

class Overflow:
    """Demo only: sends overflow work to SIMULATED providers, never to real ones."""
    def __init__(self, index, fleet, hub, log):
        self.index, self.fleet, self.hub, self.log, self.turn = index, fleet, hub, log, 0
        self.caps = ("heavy_lift", "cold_transport", "gpu_inference", "aerial_delivery")

    def step(self, tick):
        if tick % 15 or not self.fleet.robots: return
        low = next((r for r in self.fleet.robots if r.battery < 25), None)
        if not low and any(r.phase == "idle" for r in self.fleet.robots): return
        cap = self.caps[self.turn % len(self.caps)]; self.turn += 1
        queue = self.fleet.broker.queue
        job = queue[-1] if queue and cap == "cold_transport" else None
        found = self.index.search_and_lock(cap, low.pos if low else (20, 13), 5.0,
                                           simulated_only=True, job=job)
        if not found: return
        if job: queue.pop()          # the provider now owns this queued delivery
        why = f"{low.id} low battery" if low else "fleet busy"
        announce(self.log, *found, f"{why}{', task ' + job if job else ''}")

    def finish(self):
        for lease, p in self.index.sweep():
            done = "completed" if p.simulated else "lease expired"
            self.log(f"[EXEC-INDEX] {p.provider_id} {done}; lock released")
            if lease["job"]: self.hub.done(lease["job"])

def announce(log, lease, p, why=""):
    log(f"[EXEC-INDEX] Handed off {lease['capability']} to {p.provider_id} "
        f"(${lease['price']:.2f}, locked)" + (f" [{why}]" if why else ""))

def guard(env, authorization, content_type):
    token = os.environ.get(env)
    if token and not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(401, "Bad or missing token")
    if not content_type.startswith("application/json"):   # blocks cross-site form posts
        raise HTTPException(415, "Send application/json")

PAGE = """<!doctype html><meta charset=utf-8><title>DO Fleet</title><style>
body{margin:0;background:#0d1117;color:#e6edf3;font:13px system-ui;display:flex;flex-wrap:wrap;gap:12px;padding:12px}
canvas{background:#161b22;max-width:100%}aside{flex:1;min-width:300px}b{background:#a371f7;color:#0d1117;padding:3px 8px;border-radius:4px}
table{width:100%;border-collapse:collapse;font-size:11px}td,th{text-align:left;padding:2px 4px;border-bottom:1px solid #30363d}
pre{white-space:pre-wrap;font-size:11px;height:420px;overflow:auto;background:#161b22;padding:8px}</style>
<canvas id=c width=800 height=520></canvas><aside><h2>DO Fleet</h2><b id=badge>connecting</b><p id=stats></p><h3>Digital AI Agents</h3><pre id=agents style="height:auto;max-height:120px"></pre><h3>Global Execution Index (Live Providers)</h3><table id=idx></table><h3>Live log</h3><pre id=log></pre></aside>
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
agents.textContent=s.agents.map(a=>`${a.agent_id} [${a.framework}] ${a.status}  sent ${a.dispatched}  done ${a.completed}`).join('\\n')||'none';
idx.replaceChildren();[['Provider','Capability','Free','Price','Trust','State'],...s.providers.map(p=>[p.provider_id+(p.simulated?' (sim)':''),p.capability,p.free_capacity,'$'+p.price_per_task.toFixed(2),p.trust_score.toFixed(2),p.online?p.lease_state:'OFFLINE'])].forEach(row=>{const tr=idx.insertRow();row.forEach(v=>tr.insertCell().textContent=v)});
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

    def delivered(task, robot):
        db.delivery(task, robot); hub.done(task)

    fleet = Fleet(min(demo, limit), log=log, on_delivery=delivered)
    hub = AgentHub(fleet, log)
    index = ExecutionIndex()
    if demo > 0: index.seed_demo()
    overflow = Overflow(index, fleet, hub, log)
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
                "agents": list(hub.agents.values()),
                "providers": index.snapshot(),
                "rate": round(fleet.deliveries * 60 / max(1, time.time() - started), 1)}

    async def simulate():
        while True:
            try:
                fleet.blocked = frozenset((round(t.x), round(t.y)) for t in list(external.values()))
                hub.before_step(demo > 0)
                fleet.step()
                hub.after_step()
                overflow.finish()
                if demo > 0: overflow.step(hub.tick)
            except Exception as exc:
                log(f"[ERROR] {exc!r}")
            await asyncio.sleep(tick)

    @asynccontextmanager
    async def lifespan(_):
        task = asyncio.create_task(simulate())
        yield
        task.cancel()

    app = FastAPI(title="DO Fleet", version="1.2.0", lifespan=lifespan)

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

    @app.post("/api/agent/dispatch")
    async def dispatch(message: dict = Body(...), authorization: str = Header(""),
                       content_type: str = Header("")):
        guard("DO_AGENT_TOKEN", authorization, content_type)
        try:
            o = hub.adapter.parse(message)
            if o.task_name.upper().startswith("DEL-"):
                raise ValueError("the DEL- prefix is reserved")
            return hub.submit(o)
        except KeyError as exc: raise HTTPException(409 if "open" in str(exc) else 422, str(exc))
        except (TypeError, ValueError) as exc: raise HTTPException(422, str(exc))
        except OverflowError as exc: raise HTTPException(429, str(exc))

    @app.post("/api/index/heartbeat")
    async def heartbeat(message: dict = Body(...), authorization: str = Header(""),
                        content_type: str = Header(""), x_provider_token: str = Header("")):
        guard("DO_INDEX_TOKEN", authorization, content_type)
        try: p, new = index.heartbeat(message, x_provider_token)
        except PermissionError as exc: raise HTTPException(403, str(exc))
        except OverflowError as exc: raise HTTPException(429, str(exc))
        except (KeyError, TypeError, ValueError) as exc: raise HTTPException(422, repr(exc))
        if new: log(f"[EXEC-INDEX] {p.provider_id} joined ({p.capability})")
        lease = p.lease and {k: p.lease[k] for k in ("lease_id", "capability", "origin", "price")}
        return {**p.public(), "lease": lease, **({"provider_token": p.token} if new else {})}

    @app.post("/api/index/execute")
    async def execute(message: dict = Body(...), authorization: str = Header(""),
                      content_type: str = Header("")):
        guard("DO_INDEX_TOKEN", authorization, content_type)
        try: found = index.search_and_lock(str(message["capability"]), message["origin"],
                                           message["max_price"])
        except (KeyError, TypeError, ValueError) as exc: raise HTTPException(422, repr(exc))
        if not found: raise HTTPException(404, "No available provider matches")
        lease, p = found
        announce(log, lease, p)
        return {"lease_id": lease["lease_id"], "provider": p.public(), "price": lease["price"],
                "expires_in_s": round(lease["expires"] - index.clock())}

    @app.post("/api/index/complete")
    async def complete(message: dict = Body(...), authorization: str = Header(""),
                       content_type: str = Header("")):
        guard("DO_INDEX_TOKEN", authorization, content_type)
        lease = index.complete(str(message.get("lease_id", "")))
        if not lease: raise HTTPException(404, "Unknown or finished lease")
        log(f"[EXEC-INDEX] {lease['provider_id']} completed; lock released")
        return {"status": "released", "provider_id": lease["provider_id"]}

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
