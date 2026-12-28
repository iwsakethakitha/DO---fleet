"""Translate vendor messages into the DO Fleet schema."""
import json, math, re, threading
from dataclasses import dataclass, asdict

@dataclass
class Telemetry:
    robot_id: str; brand: str; x: float; y: float; heading: float
    battery_pct: float; driving: bool; order_id: str = ""
    def dict(self): return asdict(self)

class VDA5050Adapter:
    """Parses a VDA5050 `state` message. Transport (normally MQTT) is up to you."""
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

class ROS2BridgeAdapter:
    """One namespaced ROS 2 robot. `available` is False when rclpy is missing."""
    def __init__(self, namespace, on_telemetry):
        self.ns, self.on_telemetry, self.battery = namespace.strip("/"), on_telemetry, None
        try:
            import rclpy
            from geometry_msgs.msg import Twist
            from nav_msgs.msg import Odometry
            from sensor_msgs.msg import BatteryState
        except ImportError:
            self.available = False
            return
        self.available, self.Twist = True, Twist
        if not rclpy.ok():
            rclpy.init()
        self.node = rclpy.create_node(f"do_fleet_{self.ns}")
        self.cmd = self.node.create_publisher(Twist, f"/{self.ns}/cmd_vel", 1)
        self.node.create_subscription(Odometry, f"/{self.ns}/odom", self._odom, 10)
        self.node.create_subscription(BatteryState, f"/{self.ns}/battery_state", self._batt, 10)
        threading.Thread(target=rclpy.spin, args=(self.node,), daemon=True).start()

    def _batt(self, msg):
        self.battery = msg.percentage * 100  # ROS reports 0..1

    def _odom(self, msg):
        p, q, v = msg.pose.pose.position, msg.pose.pose.orientation, msg.twist.twist.linear
        yaw = math.atan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.y * q.y + q.z * q.z))
        battery = -1 if self.battery is None else self.battery
        self.on_telemetry(Telemetry(self.ns, "ROS2", p.x, p.y, yaw, battery,
                                    math.hypot(v.x, v.y) > 0.01))

    def hold(self):
        """Publish one zero velocity. A real override needs twist_mux priority."""
        if self.available:
            self.cmd.publish(self.Twist())

class SimVendorAdapter:
    """Built-in simulated vendors with deliberately different native formats."""
    BRANDS = ("Tesla", "Unitree", "Kuka")
    def native(self, brand, x, y, heading, battery):
        if brand == "Tesla":
            return {"pose": [x, y, heading], "soc": battery / 100}
        if brand == "Unitree":
            return {"pos_mm": [x * 1000, y * 1000], "hdg_deg": math.degrees(heading), "bms": battery}
        return f"{x};{y};{heading};{battery}"

    def translate(self, brand, rid, raw, driving, order) -> Telemetry:
        if brand == "Tesla":
            (x, y, h), b = raw["pose"], raw["soc"] * 100
        elif brand == "Unitree":
            x, y = (v / 1000 for v in raw["pos_mm"])
            h, b = math.radians(raw["hdg_deg"]), raw["bms"]
        else:
            x, y, h, b = map(float, raw.split(";"))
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
        if "params" in m: args = m["params"]["arguments"]      # MCP tools/call
        elif "input" in m: args = m["input"]                   # Anthropic tool_use
        elif "tool_input" in m: args = m["tool_input"]         # LangChain
        elif "arguments" in m: args = m["arguments"]           # OpenAI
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
