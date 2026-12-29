"""Translate vendor messages into the DO Fleet schema."""
import hmac, json, math, re, secrets, threading, time
from dataclasses import dataclass, asdict

@dataclass
class Telemetry:
    robot_id: str; brand: str; x: float; y: float; heading: float
    battery_pct: float; driving: bool; order_id: str = ""
    def dict(self): return asdict(self)

class CoordinateMapper:
    """Maps real-world meters/GPS to DO Fleet grid cells and vice versa."""
    def __init__(self, meters_per_cell=1.0, origin_lat=0.0, origin_lon=0.0):
        self.meters_per_cell = meters_per_cell
        self.origin_lat = origin_lat
        self.origin_lon = origin_lon

    def world_to_grid(self, x_m, y_m):
        return (round(x_m / self.meters_per_cell), round(y_m / self.meters_per_cell))

    def grid_to_world(self, x, y):
        return (x * self.meters_per_cell, y * self.meters_per_cell)

    def gps_to_grid(self, lat, lon):
        dlat = (lat - self.origin_lat) * 111320
        dlon = (lon - self.origin_lon) * 111320 * math.cos(math.radians(self.origin_lat))
        return (round(dlon / self.meters_per_cell), round(dlat / self.meters_per_cell))

    def grid_to_gps(self, x, y):
        dlon = x * self.meters_per_cell
        dlat = y * self.meters_per_cell
        lon = self.origin_lon + dlon / (111320 * math.cos(math.radians(self.origin_lat)))
        lat = self.origin_lat + dlat / 111320
        return lat, lon

class VDA5050Adapter:
    """Parses a VDA5050 `state` message and generates outbound VDA5050 orders."""
    def parse(self, m: dict) -> Telemetry:
        p, b = m["agvPosition"], m["batteryState"]
        if not p.get("positionInitialized", True):
            raise ValueError("AGV position not initialised")
        t = Telemetry(f'{m["manufacturer"]}/{m["serialNumber"]}', str(m["manufacturer"]),
                      float(p["x"]), float(p["y"]), float(p["theta"]),
                      float(b["batteryCharge"]), bool(m["driving"]), str(m.get("orderId", "")))
        if not all(map(math.isfinite, (t.x, t.y, t.heading, t.battery_pct))):
            raise ValueError("non-finite value")
        return t

    def generate_order(self, rid, path, t0):
        """Generates a standard VDA5050 2.0 order JSON payload."""
        nodes, edges = [], []
        for i, (x, y) in enumerate(path):
            node_id = f"node_{i}"
            nodes.append({"nodeId": node_id, "sequenceId": i, "released": True, "actions": []})
            if i > 0:
                prev_x, prev_y = path[i-1]
                edges.append({
                    "edgeId": f"edge_{i-1}_{i}", "sequenceId": i-1,
                    "startNodeId": f"node_{i-1}", "endNodeId": node_id,
                    "released": True, "actions": [],
                    "direction": math.degrees(math.atan2(y - prev_y, x - prev_x))
                })
        parts = rid.split('/') if '/' in rid else ["DO", rid]
        return {
            "headerId": int(time.time() * 1000),
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()),
            "version": "2.0.0", "manufacturer": parts[0], "serialNumber": parts[1],
            "orderId": f"order_{rid}_{t0}", "orderUpdateId": 1,
            "nodes": nodes, "edges": edges
        }

class ROS2BridgeAdapter:
    """One namespaced ROS 2 robot. Publishes goal_pose and handles traffic yields."""
    def __init__(self, namespace, on_telemetry):
        self.ns, self.on_telemetry, self.battery = namespace.strip("/"), on_telemetry, None
        try:
            import rclpy
            from geometry_msgs.msg import Twist, PoseStamped
            from nav_msgs.msg import Odometry
            from sensor_msgs.msg import BatteryState
        except ImportError:
            self.available = False
            return
        self.available, self.Twist, self.PoseStamped = True, Twist, PoseStamped
        if not rclpy.ok():
            rclpy.init()
        self.node = rclpy.create_node(f"do_fleet_{self.ns}")
        self.cmd = self.node.create_publisher(Twist, f"/{self.ns}/cmd_vel", 1)
        self.goal_pub = self.node.create_publisher(PoseStamped, f"/{self.ns}/goal_pose", 10)
        self.node.create_subscription(Odometry, f"/{self.ns}/odom", self._odom, 10)
        self.node.create_subscription(BatteryState, f"/{self.ns}/battery_state", self._batt, 10)
        threading.Thread(target=rclpy.spin, args=(self.node,), daemon=True).start()

    def _batt(self, msg): self.battery = msg.percentage * 100

    def _odom(self, msg):
        p, q, v = msg.pose.pose.position, msg.pose.pose.orientation, msg.twist.twist.linear
        yaw = math.atan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.y * q.y + q.z * q.z))
        battery = -1 if self.battery is None else self.battery
        self.on_telemetry(Telemetry(self.ns, "ROS2", p.x, p.y, yaw, battery, math.hypot(v.x, v.y) > 0.01))

    def send_goal(self, x, y, yaw):
        if not self.available: return
        msg = self.PoseStamped()
        msg.header.stamp = self.node.get_clock().now().to_msg()
        msg.header.frame_id = "map"
        msg.pose.position.x, msg.pose.position.y = x, y
        msg.pose.orientation.z = math.sin(yaw / 2)
        msg.pose.orientation.w = math.cos(yaw / 2)
        self.goal_pub.publish(msg)

    def set_yield(self, yielding):
        if not self.available: return
        if yielding: self.cmd.publish(self.Twist())

class SimVendorAdapter:
    """Built-in simulated vendors with deliberately different native formats."""
    BRANDS = ("Tesla", "Unitree", "Kuka")
    def native(self, brand, x, y, heading, battery):
        if brand == "Tesla": return {"pose": [x, y, heading], "soc": battery / 100}
        if brand == "Unitree": return {"pos_mm": [x * 1000, y * 1000], "hdg_deg": math.degrees(heading), "bms": battery}
        return f"{x};{y};{heading};{battery}"
    def translate(self, brand, rid, raw, driving, order) -> Telemetry:
        if brand == "Tesla": (x, y, h), b = raw["pose"], raw["soc"] * 100
        elif brand == "Unitree": x, y = (v / 1000 for v in raw["pos_mm"]); h, b = math.radians(raw["hdg_deg"]), raw["bms"]
        else: x, y, h, b = map(float, raw.split(";"))
        return Telemetry(rid, brand, x, y, h, b, driving, order)

@dataclass
class AgentOrder:
    agent_id: str; framework: str; intent: str; task_name: str
    pickup_zone: str = "ANY"; drop_zone: str = "ANY"; priority: int = 3

class AIAgentAdapter:
    """Turns a flat JSON intent, or an OpenAI / Anthropic / LangChain / MCP
    style tool call wrapped with agent_id and framework, into an AgentOrder."""
    FRAMEWORKS = {n.lower(): n for n in ("OpenAI", "Anthropic", "Claude", "LangChain", "MCP")}
    INTENTS = ("dispatch", "rate_limit")
    _NAME = re.compile(r"[A-Za-z0-9_.:-]{1,48}")
    def parse(self, m: dict) -> AgentOrder:
        args = m
        if "params" in m: args = m["params"]["arguments"]
        elif "input" in m: args = m["input"]
        elif "tool_input" in m: args = m["tool_input"]
        elif "arguments" in m: args = m["arguments"]
        if isinstance(args, str): args = json.loads(args)
        d = {**m, **args}
        o = AgentOrder(str(d["agent_id"]), self.FRAMEWORKS[str(d["framework"]).lower()],
                       str(d.get("intent", "dispatch")).lower(), str(d.get("task_name", "")),
                       str(d.get("pickup_zone", "ANY")), str(d.get("drop_zone", "ANY")),
                       int(d.get("priority", 3)))
        names = [o.agent_id, o.pickup_zone, o.drop_zone]
        if o.intent == "dispatch": names.append(o.task_name)
        if o.intent not in self.INTENTS or not 1 <= o.priority <= 5 \
                or not all(self._NAME.fullmatch(n) for n in names):
            raise ValueError("bad intent, priority (1-5) or name")
        return o

class SimAIAgent:
    """Scripted stand-in for an LLM agent. It calls no model and no network."""
    def __init__(self, agent_id, framework, limit):
        self.agent_id, self.framework, self.limit, self.used = agent_id, framework, limit, 0
    def message(self, task_name, priority):
        args = {"task_name": task_name, "priority": priority}
        head = {"agent_id": self.agent_id, "framework": self.framework}
        if self.framework == "OpenAI":
            return {**head, "name": "dispatch", "arguments": json.dumps(args)}
        return {**head, "type": "tool_use", "name": "dispatch", "input": args}

STALE_S, DROP_S, LEASE_S, DEMO_JOB_S, MAX_PROVIDERS = 60, 600, 120, 8, 200

@dataclass
class Provider:
    """Latest heartbeat from one provider. trust_score is set by the operator."""
    provider_id: str; company_name: str; capability: str; location_xy: tuple
    free_capacity: int; price_per_task: float; trust_score: float = 0.5
    lease_state: str = "ACTIVE"; simulated: bool = False; seen: float = 0.0
    token: str = ""; lease: dict = None; webhook_url: str = ""
    def public(self):
        return {k: v for k, v in asdict(self).items() if k not in ("token", "lease", "seen")}

def _point(p):
    x, y = (float(v) for v in p)
    if not (math.isfinite(x) and math.isfinite(y)): raise ValueError("bad coordinates")
    return x, y

def _price(v):
    v = float(v)
    if not (math.isfinite(v) and v >= 0): raise ValueError("price must be 0 or more")
    return v

class ExecutionIndex:
    """In-memory, thread-safe registry. One exclusive lease per provider."""
    _NAME = re.compile(r"[A-Za-z0-9_.:-]{1,48}")
    def __init__(self, clock=time.monotonic):
        self.providers, self.lock, self.clock = {}, threading.RLock(), clock
    def heartbeat(self, m, token="", webhook_url=""):
        """Register or update. Returns (provider, is_new)."""
        pid, cap, company = str(m["provider_id"]), str(m["capability"]), str(m["company_name"])
        if not (self._NAME.fullmatch(pid) and self._NAME.fullmatch(cap)
                and 0 < len(company) <= 64 and company.isprintable()):
            raise ValueError("bad provider_id, capability or company_name")
        where, price = _point(m["location_xy"]), _price(m["price_per_task"])
        capacity = int(m["free_capacity"])
        if not 0 <= capacity <= 10000: raise ValueError("free_capacity must be 0-10000")
        with self.lock:
            p = self.providers.get(pid)
            if p and not hmac.compare_digest(p.token.encode(), token.encode()):
                raise PermissionError("wrong provider token")
            if p is None:
                if len(self.providers) >= MAX_PROVIDERS: raise OverflowError("index is full")
                p = self.providers[pid] = Provider(pid, company, cap, where, capacity, price,
                                                   token=secrets.token_urlsafe(24), webhook_url=webhook_url)
                new = True
            else:
                p.company_name, p.capability, p.location_xy = company, cap, where
                p.free_capacity, p.price_per_task, p.webhook_url, new = capacity, price, webhook_url, False
            p.seen = self.clock()
            return p, new
    def seed_demo(self):
        for pid, company, cap, xy, n, price, trust in (
                ("ColomboPort-Cranes", "ColomboPort (demo)", "heavy_lift", (8, 12), 3, 2.50, .92),
                ("SwiftDrone-LK", "SwiftDrone (demo)", "aerial_delivery", (30, 4), 5, 1.80, .85),
                ("NVIDIA-EdgeNode-04", "Edge compute (demo)", "gpu_inference", (20, 13), 8, .40, .95),
                ("ColdChain-Rovers", "ColdChain (demo)", "cold_transport", (34, 20), 4, 3.20, .88)):
            self.providers[pid] = Provider(pid, company, cap, xy, n, price, trust, simulated=True, token=secrets.token_urlsafe(24))
    def search_and_lock(self, capability, origin_xy, max_price, simulated_only=False, job=None):
        """Rank by distance, price and trust, then lock the winner. None if no match."""
        origin, max_price = _point(origin_xy), _price(max_price)
        with self.lock:
            now = self.clock()
            found = [p for p in self.providers.values()
                     if p.capability == capability and p.lease_state == "ACTIVE"
                     and p.free_capacity > 0 and p.price_per_task <= max_price
                     and (p.simulated or (not simulated_only and now - p.seen <= STALE_S))]
            if not found: return None
            far = max(math.dist(origin, p.location_xy) for p in found) or 1
            dear = max(p.price_per_task for p in found) or 1
            best = min(found, key=lambda p: (.4 * math.dist(origin, p.location_xy) / far
                       + .3 * p.price_per_task / dear + .3 * (1 - p.trust_score), p.provider_id))
            best.lease_state = "HANDOFF"
            best.lease = {"lease_id": secrets.token_urlsafe(16), "provider_id": best.provider_id,
                          "capability": capability, "origin": origin, "price": best.price_per_task,
                          "expires": now + (DEMO_JOB_S if best.simulated else LEASE_S), "job": job}
            best.lease_state = "STANDBY_LOCKED"
            return dict(best.lease), best
    def complete(self, lease_id):
        with self.lock:
            for p in self.providers.values():
                if p.lease and hmac.compare_digest(p.lease["lease_id"].encode(), lease_id.encode()):
                    lease, p.lease, p.lease_state = p.lease, None, "ACTIVE"
                    return lease
        return None
    def sweep(self):
        ended = []
        with self.lock:
            now = self.clock()
            for pid, p in list(self.providers.items()):
                if p.lease and now >= p.lease["expires"]:
                    ended.append((self.complete(p.lease["lease_id"]), p))
                elif not p.lease and not p.simulated and now - p.seen > DROP_S:
                    del self.providers[pid]
        return ended
    def snapshot(self):
        with self.lock:
            now = self.clock()
            return [{**p.public(), "online": p.simulated or now - p.seen <= STALE_S}
                    for p in self.providers.values()]