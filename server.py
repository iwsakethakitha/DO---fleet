"""DO OS v3.1.1 Server + Clean 2-Tab Web Command Center."""
import asyncio, base64, ipaddress, json, math, os, re, socket, sqlite3, time, httpx
from collections import deque
from contextlib import asynccontextmanager
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Request
from fastapi.responses import HTMLResponse
import uvicorn

REQUIRE_LICENSE = os.environ.get("DO_REQUIRE_LICENSE", "").lower() in ("1", "true", "yes")

if len(os.environ.get("DO_LICENSE_SECRET", "")) < 32:
    if REQUIRE_LICENSE:  # keys signed with the public default secret could be forged
        raise RuntimeError("DO_REQUIRE_LICENSE needs DO_LICENSE_SECRET (32+ characters)")
    os.environ["DO_LICENSE_SECRET"] = "do-os-default-dev-secret-key-32-chars-minimum"

from do_core import AIRuntimeRegistry
from adapters import (VDA5050Adapter, ROS2BridgeAdapter, ExecutionIndex, CoordinateMapper, CCSDSAdapter,
                      ORBITAL_CAPABILITIES, MAX_PROVIDERS, STALE_S)
from pathfinder import Fleet
from auth_db import DB

db = DB()
conn = sqlite3.connect("do_os.db", check_same_thread=False)
runtime = AIRuntimeRegistry(conn)
index = ExecutionIndex()
mapper = CoordinateMapper(meters_per_cell=1.0, origin_lat=0.0, origin_lon=0.0)
fleet = None
vda_adapter = VDA5050Adapter()
ccsds = CCSDSAdapter()
join_hits = {}
ros2_bridges = {}
logs = deque(maxlen=60)

def add_log(msg: str):
    logs.appendleft(f"{time.strftime('%H:%M:%S')} {msg}")
    db.log(msg)

DASHBOARD_HTML = """<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>DO OS v3.1.1 Command Center</title>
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
<div id="tab0" class="content active"><p id="summary" style="margin-bottom:16px;color:#8b949e"></p><h3 style="margin-bottom:12px">Registered AI Passports &amp; Micro-Wallets</h3><div class="grid" id="ai-grid"></div><div id="space-box"></div><div id="idx-box"></div></div>
<div id="tab1" class="content"><canvas id="fleet-canvas" width="800" height="520"></canvas><div class="log-panel" id="log-panel"></div></div>
<script>function switchTab(i){document.querySelectorAll('.tab').forEach((t,j)=>t.classList.toggle('active',j===i));document.querySelectorAll('.content').forEach((c,j)=>c.classList.toggle('active',j===i))}
function connect(){const ws=new WebSocket(location.origin.replace('http','ws')+'/ws');ws.onmessage=e=>render(JSON.parse(e.data));ws.onclose=()=>setTimeout(connect,1500)}
const esc=s=>String(s).replace(/[&<>"']/g,c=>'&#'+c.charCodeAt(0)+';');
const stat=(k,v)=>`<div class="stat"><span>${k}</span><span>${v}</span></div>`;
function render(d){
  const orb=d.providers.filter(p=>p.node_type==='orbital'),gnd=d.providers.filter(p=>p.node_type!=='orbital');
  document.getElementById('summary').textContent=`AI passports shown: ${d.passports.length} | Physical robots: ${d.robots.length} | Orbital nodes: ${orb.length}`;
  const sats=orb.map(p=>`<div class="card"><h3>${esc(p.company_name)}</h3>${stat('Node',esc(p.provider_id))}${stat('Capability',esc(p.capability))}${p.orbit.orbit_altitude_km?stat('Altitude',esc(p.orbit.orbit_altitude_km)+' km')+stat('Inclination',esc(p.orbit.inclination_deg)+'&deg;'):''}${stat('State',(p.online?'':'OFFLINE ')+esc(p.lease_state))}</div>`).join('')+d.satellites.map(s=>`<div class="card"><h3>Telemetry APID ${s.apid}</h3>${stat('Sequence',s.sequence_count)}${stat('Altitude',s.orbit_altitude_km+' km')}${stat('Inclination',s.inclination_deg+'&deg;')}</div>`).join('');
  document.getElementById('space-box').innerHTML=sats?`<h3 style="margin:24px 0 12px">Orbital / Space Nodes</h3><div class="grid">${sats}</div>`:'';
  document.getElementById('ai-grid').innerHTML=d.passports.map(p=>`<div class="card"><h3>${esc(p.name)}</h3><div class="stat"><span>Passport</span><code>${p.passport_id}</code></div><div class="stat"><span>Type</span><span>${p.entity_type}</span></div><div class="stat"><span>Wallet</span><span>$${p.wallet.balance.toFixed(2)}</span></div><div class="stat"><span>Status</span><span class="badge badge-active">${p.status}</span></div></div>`).join('')||'<p>No passports yet</p>';
  document.getElementById('idx-box').innerHTML=gnd.length?`<h3 style="margin:24px 0 12px">Global Execution Index (Live Providers &amp; Trust Scores)</h3><div class="grid">${gnd.map(p=>`<div class="card"><h3>${esc(p.company_name)}</h3><div class="stat"><span>Capability</span><span>${esc(p.capability)}</span></div><div class="stat"><span>Price</span><span>$${p.price_per_task}</span></div><div class="stat"><span>Trust Score</span><span>${(p.trust_score*100).toFixed(1)}%</span></div><div class="stat"><span>State</span><span class="badge ${p.lease_state==='ACTIVE'?'badge-active':'badge-idle'}">${p.lease_state}</span></div></div>`).join('')}</div>`:'';
  const cv=document.getElementById('fleet-canvas'),ctx=cv.getContext('2d'),col={Tesla:'#f85149',Unitree:'#39c5cf',Kuka:'#f0883e'};
  ctx.clearRect(0,0,800,520);const w=800/40,h=520/26;
  d.robots.forEach(r=>{const x=(r.x+.5)*w,y=(r.y+.5)*h;ctx.beginPath();ctx.arc(x,y,7,0,Math.PI*2);ctx.fillStyle=col[r.brand]||'#58a6ff';ctx.fill();ctx.fillStyle='#fff';ctx.font='10px monospace';ctx.fillText(r.robot_id.slice(-2),x+9,y+3)});
  document.getElementById('log-panel').innerHTML=d.logs.map(l=>`<div class="log-entry">${esc(l)}</div>`).join('');
}connect()</script></body></html>"""

@asynccontextmanager
async def lifespan(app: FastAPI):
    for pid, p in db.load_providers().items():
        p.lease_state = "ACTIVE"  # leases live in memory and do not survive a restart
        p.seen = index.clock() - STALE_S - 1  # offline until the next heartbeat
        index.providers.setdefault(pid, p)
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
        if not p.simulated:
            persist(p)

_NAT64 = ipaddress.ip_network("64:ff9b::/96")

def _public_ip(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:  # judge IPv4 addresses embedded in IPv6 by the IPv4 rules
        embedded = ip.ipv4_mapped or ip.sixtofour
        if ip in _NAT64:
            embedded = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        ip = embedded or ip
    return ip.is_global and not (ip.is_multicast or ip.is_reserved)

def resolve_webhook(url):
    """Returns (parsed_url, ip) if every address behind the URL is public, else None."""
    try:
        u = httpx.URL(url)
        host = u.host.rstrip(".").lower()
        if u.scheme not in ("http", "https") or not host or u.userinfo:
            return None
        if host == "localhost" or host.endswith(".localhost"):
            return None
        port = u.port or (443 if u.scheme == "https" else 80)
        if not 0 < port < 65536:
            return None
        found = socket.getaddrinfo(u.raw_host.decode("ascii"), port, type=socket.SOCK_STREAM)
        addresses = [item[4][0] for item in found]
        if not addresses or not all(_public_ip(a) for a in addresses):
            return None
        return u, addresses[0]
    except (httpx.InvalidURL, OSError, ValueError, TypeError, OverflowError):
        return None

def is_safe_webhook_url(url) -> bool:
    return resolve_webhook(url) is not None

async def check_webhook(url):
    """Empty means no webhook. DNS lookups run off the event loop."""
    if url and not await asyncio.to_thread(is_safe_webhook_url, url):
        raise HTTPException(400, "unsafe webhook_url")

def passport_auth(payer_id, request: Request):
    """Returns the secret for a named payer, rejecting bad ones before anything is locked."""
    if not payer_id:
        return None
    secret = request.headers.get("X-Passport-Secret")
    if not runtime.verify_passport_secret(str(payer_id), secret):
        raise HTTPException(401, "invalid or missing X-Passport-Secret")
    return secret

def persist(p):
    if p.simulated:
        return
    db.save_provider(p.provider_id, p.company_name, p.capability, p.location_xy, p.free_capacity,
                     p.price_per_task, p.trust_score, p.lease_state, p.token, p.webhook_url)

def pay_or_release(payer_id, provider, lease, secret):
    """Settles a lease. An explicit payer that cannot pay loses the lease (402)."""
    if not payer_id:
        return None
    try:
        receipt = runtime.settle_payment(str(payer_id), provider.provider_id, lease["price"],
                                         lease["lease_id"], provider_payee=True, passport_secret=secret)
    except PermissionError as e:  # secret rotated since the first check
        index.complete(lease["lease_id"])
        raise HTTPException(401, str(e))
    if not receipt:
        index.complete(lease["lease_id"])
        raise HTTPException(402, "payment failed: check payer, balance and spend cap")
    return receipt

def dispatch_webhook(provider, payload):
    if provider.webhook_url:
        asyncio.create_task(send_webhook(provider.webhook_url, payload))

def state_passports():
    # list_passports never selects secret_hash; the pop is a second line of defence.
    rows = [p.dict() for p in runtime.list_passports(100)]
    for row in rows:
        row.pop("passport_secret", None)
    return rows

app = FastAPI(title="DO OS v3.1.1", version="3.1.1", lifespan=lifespan)

def check_license(request: Request):
    key = request.headers.get("X-License-Key", "")
    if REQUIRE_LICENSE and not key:
        raise HTTPException(status_code=401, detail="X-License-Key required")
    try:
        return db.verify(key)
    except ValueError as e:
        raise HTTPException(status_code=401, detail=str(e))

@app.get("/", response_class=HTMLResponse)
async def dashboard():
    return DASHBOARD_HTML

@app.post("/api/runtime/register")
async def register_ai(m: dict, request: Request):
    if check_license(request).get("tier") == "FREE":
        rate_limit("register:" + client_ip(request))
    et = m.get("entity_type", "software_ai")
    if et not in ("software_ai", "physical_ai"):
        raise HTTPException(422, "Invalid entity_type")
    try:
        passport = runtime.register(et, str(m.get("name", "unnamed")), spend_cap=float(m.get("spend_cap", 100.0)))
    except (ValueError, TypeError) as e:
        raise HTTPException(422, str(e))
    add_log(f"[PASSPORT] Issued {passport.passport_id} to {passport.name}")
    return passport.dict()

@app.post("/api/runtime/memory")
async def set_memory(m: dict, request: Request):
    check_license(request)
    pid, key, val = m.get("passport_id"), m.get("key"), m.get("value")
    if not (pid and key):
        raise HTTPException(422, "Missing passport_id or key")
    try:
        runtime.set_memory(str(pid), str(key), val, request.headers.get("X-Passport-Secret"))
    except PermissionError as e:
        raise HTTPException(401, str(e))
    return {"status": "stored"}

@app.get("/api/runtime/memory/{passport_id}")
async def get_memory(passport_id: str, request: Request):
    check_license(request)
    try:
        return runtime.get_memory(passport_id, passport_secret=request.headers.get("X-Passport-Secret"))
    except PermissionError as e:
        raise HTTPException(401, str(e))

@app.post("/api/index/heartbeat")
async def index_heartbeat(m: dict, request: Request):
    wh_url = m.get("webhook_url") or ""
    await check_webhook(wh_url)
    try:
        p, is_new = index.heartbeat(m, request.headers.get("X-Provider-Token", ""), wh_url)
        db.save_provider(p.provider_id, p.company_name, p.capability, p.location_xy, p.free_capacity, p.price_per_task, p.trust_score, p.lease_state, p.token, wh_url)
        resp = {"provider_id": p.provider_id, "online": True, "trust_score": p.trust_score}
        if is_new:
            resp["provider_token"] = p.token
        if p.lease:
            resp["lease"] = p.lease
        return resp
    except KeyError as e:
        raise HTTPException(422, f"missing {e}")
    except (ValueError, PermissionError, OverflowError) as e:
        raise HTTPException(400 if isinstance(e, ValueError) else 401, detail=str(e))

@app.post("/api/index/execute")
async def index_execute(m: dict, request: Request):
    check_license(request)
    try:
        secret = passport_auth(m.get("payer_id"), request)
        origin = m.get("origin", [0, 0])
        lease, provider = index.search_and_lock(m["capability"], origin, m["max_price"])
        if not lease:
            raise HTTPException(404, "no free match")
        receipt = pay_or_release(m.get("payer_id"), provider, lease, secret)
        persist(provider)
        add_log(f"[EXECUTE] {lease['capability']} -> {provider.company_name} (${lease['price']:.2f})")
        dispatch_webhook(provider, {**lease, "receipt_id": receipt})
        lease["receipt_id"] = receipt
        return lease
    except KeyError as e:
        raise HTTPException(422, f"missing {e}")
    except ValueError as e:
        raise HTTPException(400, str(e))

async def send_webhook(url, payload):
    target = await asyncio.to_thread(resolve_webhook, url)
    if not target:
        add_log("[SECURITY] blocked unsafe webhook")
        return
    u, ip = target
    try:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as c:
            await c.post(u.copy_with(host=ip), json=payload, timeout=5,
                         headers={"Host": u.netloc.decode("ascii")},
                         extensions={"sni_hostname": u.raw_host.decode("ascii")})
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

@app.post("/api/space/ccsds")
async def space_ccsds(m: dict, request: Request):
    check_license(request)
    try:
        if "packet_b64" in m:
            packet = ccsds.decode(base64.b64decode(str(m["packet_b64"]), validate=True))
            if packet.packet_type != 0:
                raise ValueError("Expected a telemetry packet")
            apid, seq, data = packet.apid, packet.sequence_count, packet.data
        else:
            apid, seq, data = int(m["apid"]), int(m["sequence_count"]), m
        task = m.get("task")
        if task is not None:  # validate before anything is stored
            if not isinstance(task, dict) or task.get("capability") not in ORBITAL_CAPABILITIES:
                raise ValueError(f"task.capability must be one of {ORBITAL_CAPABILITIES}")
            max_price = float(task["max_price"])
            if not (math.isfinite(max_price) and max_price >= 0):
                raise ValueError("task.max_price must be >= 0")
        secret = passport_auth(task.get("payer_id"), request) if task else None
        record = ccsds.ingest(apid, seq, data)
    except KeyError as e:
        raise HTTPException(422, f"missing {e}")
    except (ValueError, TypeError, OverflowError) as e:
        raise HTTPException(422, str(e))
    add_log(f"[SPACE] APID {apid} seq {seq} alt {record['orbit_altitude_km']:.0f} km")
    result = {"status": "ok", "telemetry": record, "dispatch": None}
    if task is None:
        return result
    lease, provider = index.search_and_lock(task["capability"], (0, 0), max_price)
    if not lease:
        result["reason"] = "no free match"
        return result
    receipt = pay_or_release(task.get("payer_id"), provider, lease, secret)
    command = ccsds.telecommand(apid, {"lease_id": lease["lease_id"], "capability": lease["capability"],
                                       "provider_id": provider.provider_id})
    lease.update(receipt_id=receipt, telecommand_b64=base64.b64encode(command).decode())
    persist(provider)
    add_log(f"[SPACE] {lease['capability']} -> {provider.company_name} (${lease['price']:.2f})")
    dispatch_webhook(provider, lease)
    result["dispatch"] = lease
    return result

def client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"

def rate_limit(client: str, limit: int = 10, window: int = 3600):
    now = time.monotonic()
    if len(join_hits) > 10000:
        join_hits.clear()
    hits = [t for t in join_hits.get(client, []) if now - t < window]
    if len(hits) >= limit:
        raise HTTPException(429, "too many sign-ups from this address, try again later")
    join_hits[client] = hits + [now]

@app.post("/api/network/join")
async def network_join(m: dict, request: Request):
    """Public one-call onboarding: passport + index node + invite code."""
    rate_limit(client_ip(request))
    try:
        name, capability = str(m["name"]).strip(), str(m["capability"])
        entity_type = m.get("entity_type", "software_ai")
        price, capacity = float(m.get("price_per_task", 0)), int(m.get("free_capacity", 1))
        x, y = (float(v) for v in m.get("location_xy", [0, 0]))
        webhook, referred_by = str(m.get("webhook_url", "")), m.get("invite_code") or None
        if not 0 < len(name) <= 64: raise ValueError("name must be 1-64 characters")
        if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,48}", capability): raise ValueError("invalid capability")
        if entity_type not in ("software_ai", "physical_ai"): raise ValueError("invalid entity_type")
        if not (math.isfinite(price) and price >= 0): raise ValueError("price_per_task must be >= 0")
        if not 0 <= capacity <= 10000: raise ValueError("free_capacity must be 0..10000")
        if not (math.isfinite(x) and math.isfinite(y)): raise ValueError("bad coordinates")
        if referred_by and not runtime.invite_exists(str(referred_by)): raise ValueError("unknown invite_code")
    except KeyError as e:
        raise HTTPException(422, f"missing {e}")
    except (ValueError, TypeError, OverflowError) as e:
        raise HTTPException(422, str(e))
    await check_webhook(webhook)
    if len(index.providers) >= MAX_PROVIDERS:
        raise HTTPException(503, "index full")
    passport = runtime.register(entity_type, name)
    node, _ = index.heartbeat({"provider_id": passport.passport_id, "company_name": name,
                               "capability": capability, "location_xy": [x, y],
                               "price_per_task": price, "free_capacity": capacity}, webhook_url=webhook)
    persist(node)
    code = runtime.create_invite(passport.passport_id, str(referred_by) if referred_by else None)
    add_log(f"[NETWORK] {name} joined as {capability}")
    return {"passport": passport.dict(), "provider_id": node.provider_id, "provider_token": node.token,
            "invite_code": code, "referred_by": referred_by, "heartbeat_url": "/api/index/heartbeat",
            "heartbeat_within_seconds": STALE_S}

@app.get("/api/network/invite/{code}")
async def invite_stats(code: str, request: Request):
    check_license(request)
    if not runtime.invite_exists(code):
        raise HTTPException(404, "unknown invite code")
    return {"invite_code": code, "referrals": runtime.referral_count(code)}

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
    return {"time": fleet.t if fleet else 0, "deliveries": fleet.deliveries if fleet else 0, "robots": fleet.telemetry() if fleet else [], "providers": index.snapshot(), "satellites": ccsds.snapshot(), "passports": state_passports()}

@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await ws.accept()
    try:
        while True:
            # orbital nodes first, capped so a large network does not flood the browser
            providers = sorted(index.snapshot(), key=lambda p: p["node_type"] != "orbital")[:200]
            await ws.send_json({"robots": fleet.telemetry() if fleet else [], "providers": providers, "satellites": ccsds.snapshot()[:100], "passports": state_passports(), "logs": list(logs)})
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
        if not runtime.list_passports(1):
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
