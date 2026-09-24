"""Channel Detection - line-gate based droplet tracking."""
from __future__ import annotations
import time, cv2, numpy as np
from dataclasses import dataclass, field
from typing import Optional

def _bresenham_line(start, end):
    x0, y0 = start; x1, y1 = end; points = []
    dx = abs(x1 - x0); dy = abs(y1 - y0)
    sx = 1 if x0 < x1 else -1; sy = 1 if y0 < y1 else -1; err = dx - dy
    while True:
        points.append((x0, y0))
        if x0 == x1 and y0 == y1: break
        e2 = 2 * err
        if e2 > -dy: err -= dy; x0 += sx
        if e2 < dx: err += dx; y0 += sy
    return points

def _find_channel_edges(intensity_profile, inverted, threshold):
    if len(intensity_profile) < 3: return None, None
    signal = 255.0 - intensity_profile.astype(np.float64) if inverted else intensity_profile.astype(np.float64)
    above = signal > threshold
    if not np.any(above): return None, None
    indices = np.where(above)[0]; return int(indices[0]), int(indices[-1])

@dataclass
class TrackerAction:
    target: str = "stage"; command: str = "move_x"
    params: dict = field(default_factory=dict)
    edge: str = "falling"; enabled: bool = True

@dataclass
class TrackerResult:
    tracker_name: str = ""; timestamp: float = 0.0; frame_idx: int = 0
    intensity_a: float = 0.0; intensity_b: Optional[float] = None
    active: bool = False; edge_event: Optional[str] = None
    droplet_length_um: Optional[float] = None
@dataclass
class LineGate:
    point_a: tuple = (0, 0); point_b: tuple = (0, 0)
    name: str = "Gate"; inverted: bool = False
    threshold: float = 128.0; hysteresis: float = 10.0
    edge_trigger: str = "both"; enabled: bool = True
    _prev_active: bool = field(default=False, repr=False)
    _prev_median: float = field(default=0.0, repr=False)
    def as_dict(self):
        return {"point_a":self.point_a,"point_b":self.point_b,"name":self.name,
                "inverted":self.inverted,"threshold":self.threshold,
                "hysteresis":self.hysteresis,"edge_trigger":self.edge_trigger}
    @classmethod
    def from_dict(cls, data):
        return cls(name=data.get("name","Gate"),point_a=tuple(data.get("point_a",(0,0))),
                   point_b=tuple(data.get("point_b",(0,0))),inverted=data.get("inverted",False),
                   threshold=data.get("threshold",128.0),hysteresis=data.get("hysteresis",10.0),
                   edge_trigger=data.get("edge_trigger","both"))
    def _get_pixels(self): return _bresenham_line(self.point_a, self.point_b)
    def intensity_profile(self, frame_gray):
        pixels=self._get_pixels(); h,w=frame_gray.shape[:2]
        return np.array([float(frame_gray[y,x]) if 0<=x<w and 0<=y<h else 0.0 for x,y in pixels])
    def median_intensity(self, frame_gray):
        profile=self.intensity_profile(frame_gray)
        return float(np.median(profile)) if len(profile)>0 else 0.0
    def is_active(self, median):
        if self.hysteresis<=0:
            return median<self.threshold if self.inverted else median>self.threshold
        upper=self.threshold+self.hysteresis; lower=self.threshold-self.hysteresis
        if self._prev_active:
            return median<=upper if self.inverted else median>=lower
        else:
            return median<lower if self.inverted else median>upper
    def detect_edge(self, curr_active):
        if curr_active and not self._prev_active: edge="rising"
        elif not curr_active and self._prev_active: edge="falling"
        else: edge=None
        self._prev_active=curr_active; return edge
    def reset_state(self): self._prev_active=False; self._prev_median=0.0
@dataclass
class ChannelTracker:
    name: str = "Tracker"; gates: list = field(default_factory=list)
    actions: list = field(default_factory=list); color: tuple = (0, 255, 0)
    enabled: bool = True
    _prev_active: bool = field(default=False, repr=False)
    _intensity_history: list = field(default_factory=list, repr=False)
    _edge_history: list = field(default_factory=list, repr=False)
    last_result: object = field(default=None, repr=False)
    last_action: str = ""
    def __post_init__(self):
        if not self.gates: self.gates = [LineGate()]
        if not self.color: self.color = _random_neon_color()
    def evaluate(self, frame_bgr, frame_idx=0, timestamp=0.0, px_um=1.0):
        gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY) if len(frame_bgr.shape)==3 else frame_bgr
        gate_a = self.gates[0] if self.gates else None
        gate_b = self.gates[1] if len(self.gates)>1 else None
        intensity_a = gate_a.median_intensity(gray) if gate_a else 0.0
        intensity_b = gate_b.median_intensity(gray) if gate_b else None
        if gate_a: active = gate_a.is_active(intensity_a); edge_event = gate_a.detect_edge(active)
        else: active = False; edge_event = None
        self._intensity_history.append(intensity_a)
        self._edge_history.append(edge_event)
        if len(self._intensity_history) > 500:
            self._intensity_history.pop(0)
            self._edge_history.pop(0)
        droplet_length = None
        if gate_b and active and intensity_b is not None: droplet_length = abs(intensity_a-intensity_b)*px_um
        self._prev_active = active
        self.last_result = TrackerResult(tracker_name=self.name, timestamp=timestamp, frame_idx=frame_idx,
                                         intensity_a=intensity_a, intensity_b=intensity_b, active=active,
                                         edge_event=edge_event, droplet_length_um=droplet_length)
        return self.last_result
    def as_dict(self):
        return {"name":self.name,"gates":[g.as_dict() for g in self.gates],
                "actions":[{"target":a.target,"command":a.command,"params":a.params,"edge":a.edge,"enabled":a.enabled} for a in self.actions],
                "color":list(self.color),"enabled":self.enabled,
                "active":bool(self._prev_active)}
    @classmethod
    def from_dict(cls, data):
        gates=[LineGate.from_dict(g) for g in data.get("gates",[])]
        actions=[TrackerAction(**a) for a in data.get("actions",[])]
        return cls(name=data.get("name","Tracker"),gates=gates,actions=actions,
                   color=tuple(data.get("color",(0,255,0))),enabled=data.get("enabled",True))
    def reset_state(self):
        self._prev_active=False; self._intensity_history.clear(); self._edge_history.clear()
        for g in self.gates: g.reset_state()

def _random_neon_color():
    import random, colorsys
    h=random.random(); r,g,b=colorsys.hsv_to_rgb(h,1.0,1.0)
    return (int(b*255),int(g*255),int(r*255))

class TrackerEngine:
    def __init__(self): self.trackers={}
    def add_tracker(self, tracker):
        if tracker.name in self.trackers: return False
        self.trackers[tracker.name]=tracker; return True
    def remove_tracker(self, name): return self.trackers.pop(name,None) is not None
    def get_tracker(self, name): return self.trackers.get(name)
    def has_active(self): return any(t.enabled for t in self.trackers.values())
    def clear_all(self): self.trackers.clear()
    def process(self, frame_bgr, px_um=1.0):
        results=[]; now=time.perf_counter()
        for tracker in self.trackers.values():
            if not tracker.enabled: continue
            try: results.append(tracker.evaluate(frame_bgr,timestamp=now,px_um=px_um))
            except Exception as e: print(f"Tracker error: {e}")
        return results
    def intensity_history(self, name, max_len=200):
        t=self.trackers.get(name)
        if not t: return [], []
        return t._intensity_history[-max_len:], t._edge_history[-max_len:]
    def as_dict(self): return [t.as_dict() for t in self.trackers.values()]
    def load_dict(self, data):
        self.trackers.clear()
        for d in data: t=ChannelTracker.from_dict(d); self.trackers[t.name]=t
