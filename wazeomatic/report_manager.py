"""
Module Name: report_manager.py
Description: Turns noisy per-frame detections into rare, trustworthy hazard events using persistence, confidence floors and cooldowns

Class Name: ReportConfig
Description: Thresholds for the report manager: window, minimum hits, confidence floors, cooldowns and heuristics

Class Name: _Track
Description: Recent hits for one label used by the spatial tracking check

Class Name: _Tracklet
Description: A chain of overlapping boxes followed from frame to frame

Class Name: Decision
Description: One logged reason a detection or confirmed hazard did not become a report (low confidence, hood zone, unconfirmed, cooldown, carried object)

Class Name: ReportManager
Description: Applies persistence, low-confidence filtering, the hood zone, the in-lane road-object rule and per-type cooldowns, then emits HazardEvents and logs every dropped detection

Inputs: Per-frame detections and a clock
Outputs: HazardEvents for detections that pass every check; a Decision log entry for each low-confidence, hood-zone, unconfirmed or suppressed detection
External Sources: Claude Fable 5.1, Claude Opus 5.5
Attributions:

Creation 11/5/2026 - Blake Pennel and Claude Fable 5.1:
A description of how and why AI was used: Claude Fable 5.1 used to write the persistence window and per-type cooldown so one real hazard produces one report and repeats inside a minute are suppressed
How you validated and revised the AI output: Proofreading, and the pytest unit tests in tests/ run on the desktop (tests/test_report_manager.py covers persistence, low confidence, cooldowns, unmapped labels and the hood zone)
The challenges or limitations you faced while using AI: Choosing thresholds that suppress false reports without missing real hazards, and keeping the rules identical to the Kotlin ReportManager
Authors: Blake Pennel
Creation Date: 11/5/2026

Revision 11/17/2026 - Luke Reicherter and Claude Opus 5.5 (Sprint 2, requirements 7 and 9):
A description of how and why AI was used: Claude Opus 5.5 used to add the decision log required by criteria 7.3-7.6 and 9.3-9.5 (every unconfirmed, low-confidence, hood-zone and suppressed detection is logged with its score) and the in-lane road-object rule for criterion 7.2 (HAZARD_ON_ROAD_OBJECT from stock COCO objects inside the driving lane)
How you validated and revised the AI output: Proofreading, tests/test_sprint2_requirements.py (one test per Sprint 2 acceptance criterion), and runs of run_video.py on the CC0 dashcam clip with the decision log written to JSONL
The challenges or limitations you faced while using AI: Logging every dropped detection without flooding the log in a long work zone, so cooldown suppressions are logged once per window; picking COCO classes that are plausible road debris
Authors: Blake Pennel, Luke Reicherter
Creation Date: 11/5/2026

Revision 12/06/2026 - Sprint 3 port from Blake Pennel's wazeomatic (998bad7) with Codex.
"""
from __future__ import annotations

"""Turns noisy per-frame detections into rare, trustworthy HazardEvents.

Three layers, in order:

1. **Persistence** - a hazard class must be seen in at least ``min_hits`` of the last
   ``window`` inference frames (per class). Single-frame flickers never report.
2. **Cooldown / de-duplication** - after a hazard type is emitted it is muted for
   ``cooldown_s`` seconds. This mirrors the macro's own one-report-per-minute guard and
   stops the same pothole being reported ten times while we drive over it.
3. **Heuristics** - a hood exclusion zone (boxes touching the bottom edge of the frame are
   the car's own bonnet reflection, not road), livery and pet checks, debris that must lie on the
   road. A car, truck or bus alone is never reported (Car on shoulder comes only from wazeomatic/shoulder.py).
4. **Spatial consistency** (``track_iou`` > 0) - the hits that make up a report must come from
   boxes that overlap frame to frame, i.e. from one object the car is approaching, not from a
   flicker here and a flicker there. Per-label confidence floors (``min_confidence_by_label``)
   let a noisy class such as cone demand more than a clean one such as construction sign.
5. **Guard** (optional) - a ``guard`` such as ``light_guard.LightGuard`` can hold a hazard type back for as
   long as it says so; ``guard.held_reason(hazard_type)`` names the reason ("dark"), which is counted in
   ``held_back_by_reason``.

Everything here is pure Python so it can be unit tested without a model, and the
Kotlin ``ReportManager`` in the Android app implements the same rules.
"""

from collections import defaultdict, deque
from dataclasses import asdict, dataclass, field
import logging

log = logging.getLogger(__name__)
from typing import Callable, Iterable, Optional

from .odometer import EgoReading, offset
from .schema import DEFAULT_CLASS_TO_HAZARD, Detection, HazardEvent


# worker: a pedestrian in an orange or yellow shirt looks like hi-vis; 0.6 dropped the one such Construction
# report on the held-out Argoverse clips and cost no Construction event on the val clips (docs/waze-coverage.md)
DEFAULT_ROAD_OBJECT_LABELS: tuple[str, ...] = (
    "suitcase", "backpack", "handbag", "umbrella", "sports ball", "skateboard",
    "chair", "couch", "bench", "potted plant", "bed", "toilet", "refrigerator", "tv",
)

# debris: 0.5 keeps 89 % of Object reports on Lost and Found frames right at 55 % recall (0.4: 84 %, 59 %)
DEFAULT_LABEL_FLOORS: dict[str, float] = {"pothole": 0.45, "police_vehicle": 0.85, "worker": 0.6, "debris": 0.5}
DEFAULT_MIN_HITS_BY_HAZARD: dict[str, int] = {"POLICE": 3, "POLICE_OTHER_SIDE": 3}

# Decision reasons (also used by the Kotlin port and the run_video.py summary).
LOW_CONFIDENCE = "low_confidence"     # 7.4, 9.5: below the confidence floor for its label
HOOD_ZONE = "hood_zone"               # 7.6: box bottom inside the car's own hood / dashboard zone
UNCONFIRMED = "unconfirmed"           # 7.3, 9.4: seen in fewer than min_hits of the last window frames
COOLDOWN = "cooldown"                 # 7.5, 9.3: confirmed again inside the per-type cooldown
GLOBAL_COOLDOWN = "global_cooldown"   # confirmed, but another hazard was reported seconds ago
CARRIED_OBJECT = "carried_object"     # road-object candidate inside a person box (a bag being carried)


@dataclass(frozen=True)
class Decision:
    """Why a detection, or a confirmed hazard, did not turn into a report on this frame."""

    frame: int
    reason: str
    label: str
    hazard: Optional[str]
    confidence: float
    ts: float
    detail: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["confidence"] = round(self.confidence, 3)
        return d

    def __str__(self) -> str:
        return (f"frame {self.frame}: {self.reason} {self.label} ({self.confidence:.2f})"
                f"{' -> ' + self.hazard if self.hazard else ''}{': ' + self.detail if self.detail else ''}")


# what ReportManager.admit decided about an event from another pipeline (the Pi over TCP); the phone app's
# TcpEventServer answers the sender with "ok <outcome>". Same words as Admit in ReportManager.kt
ADMIT_SENT = "sent"              # send it: it took this minute's report
ADMIT_COOLDOWN = "cooldown"      # the same hazard type was reported (or confirmed) within its cooldown
ADMIT_HELD_BACK = "held_back"    # another report holds the global cooldown; counted in held_back
ADMIT_CONFIRMED = "confirmed"    # Waze already shows it nearby; counted in already_reported
# not an admit() outcome: the phone admitted it (sent) and its broadcast failed (tcp_listener.admit_event)
ADMIT_SEND_ERROR = "send_error"


def _scene_cooldowns() -> dict[str, float]:
    from .scene import SCENE_COOLDOWNS   # scene imports cv2; keep it out of the module import path

    return SCENE_COOLDOWNS


def default_label_floor_spec() -> str:
    """The shipped per-label floors as a CLI string (``"pothole=0.55"``): the default value of
    ``--report-class-conf`` so the command-line tools run the same operating point as the phone."""
    return ",".join(f"{k}={v:g}" for k, v in DEFAULT_LABEL_FLOORS.items())


@dataclass
class ReportConfig:
    window: int = 10                 # inference frames considered
    min_hits: int = 3                # hits required inside the window
    min_hits_by_hazard: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_MIN_HITS_BY_HAZARD))
    min_confidence: float = 0.40     # per-detection confidence to count as a hit
    # per-label floors on top of min_confidence (the higher of the two applies). Potholes need
    # more: the v3 model is clean on 12 minutes of hazard-free footage at 0.45 (the older 640c
    # needed 0.55; docs/model-research.md)
    min_confidence_by_label: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_LABEL_FLOORS))
    track_iou: float = 0.0           # > 0: hits must chain through boxes with at least this IoU
                                     # (frame to frame, boxes grown by track_grow), or whose centres
                                     # lie within track_grow box sizes of each other
    track_grow: float = 1.5          # box growth for the IoU test / centre-distance tolerance
    hood_frac: float = 0.10          # ignore boxes whose bottom edge is in the lowest 10 % of the frame
                                     # (the car's own hood / dashboard reflection looks like a pothole)
    cooldown_s: float = 60.0         # per hazard type
    # longer per-type cooldowns for conditions that last minutes (scene.SCENE_COOLDOWNS): one report per
    # traffic jam or fog bank, not one a minute for as long as it lasts
    cooldown_by_hazard: dict[str, float] = field(default_factory=lambda: dict(_scene_cooldowns()))
    global_cooldown_s: float = 5.0   # between any two events in a standalone manager
    # a hazard is not sent while Waze shows the same report at most waze_skip_m ahead, on screen within the
    # last waze_skip_s seconds (needs a WazeAlerts; ReportConfig.wazeSkipM / wazeSkipS on the phone)
    waze_skip_m: float = 1200.0
    waze_skip_s: float = 120.0
    # a report pin found in a Waze screenshot (waze_vision) may stand for the report too, by category only
    # (waze_vision.PIN_KEY); off by default because a pin carries no distance (ReportConfig.wazePinSkip)
    waze_pin_skip: bool = False
    class_to_hazard: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_CLASS_TO_HAZARD))
    vehicle_labels: tuple[str, ...] = ("car", "truck", "bus")
    # red-and-white chevrons on the back of a works van look like a barricade; a box of these labels that lies
    # almost wholly inside a vehicle box is the vehicle's livery, not a barrier on the road
    livery_labels: tuple[str, ...] = ("barricade",)
    livery_inside: float = 0.8
    # a dog or cat beside a person standing on the same ground is a pet being walked on the pavement, not an
    # animal loose on the road (the one Animal report on 38 minutes of held-out Argoverse city clips)
    pet_labels: tuple[str, ...] = ("dog", "cat")
    pet_reach: float = 0.75          # horizontal gap to the person's box, in person heights
    # an object lying on the road touches the road: a box of these labels whose bottom edge is above road_top
    # (a vent on a building front) is not on the road, nor is one mostly inside a person or a vehicle (trouser
    # legs, a roof box); the two Object reports on the held-out Argoverse clips were one of each
    road_object_enabled: bool = True
    road_object_labels: tuple[str, ...] = DEFAULT_ROAD_OBJECT_LABELS
    lane_x_min: float = 0.30         # driving lane ahead, box centre (normalized)
    lane_x_max: float = 0.70
    lane_y_min: float = 0.45         # below the horizon: on the road surface, not in the sky or on a sign
    person_labels: tuple[str, ...] = ("person",)
    # decision log
    decision_log_size: int = 2000    # entries kept in ReportManager.decisions (oldest dropped)

    stopped_vehicle_enabled: bool = False
    shoulder_x_min: float = 0.62     # right-hand shoulder region of interest (normalized)
    shoulder_y_min: float = 0.40
    vehicle_min_area: float = 0.02   # bbox area fraction - close enough to matter
    vehicle_min_growth: float = 1.35 # area must grow by this factor across the window
    road_labels: tuple[str, ...] = ("debris",)
    road_top: float = 0.35           # the horizon row (0.5 on a level mount) less 0.15 for tilt
    on_object_inside: float = 0.5


@dataclass
class HeldBack:
    """A hazard that qualified and was not sent (``ReportManager.last_held_back``): the event it would have been,
    and why. ``waze``: the Waze alert that already showed it (reason "waze")."""

    event: HazardEvent
    reason: str                    # "cooldown" | "waze" | a guard reason ("dark")
    waze: Optional[dict] = None


@dataclass
class _Track:
    hits: deque = field(default_factory=deque)        # (frame_idx, confidence, bbox, label)
    last_emitted_ts: float = -1e9
    last_suppressed_frame: int = -10**9
    tracklets: list = field(default_factory=list)     # spatial mode: [_Tracklet]
    first: Optional[EgoReading] = None                # where the current run of hits began


@dataclass
class _Tracklet:
    bbox: tuple
    hits: deque = field(default_factory=deque)        # (frame_idx, confidence, bbox, label)
    first: Optional[EgoReading] = None


def _grown_iou(a: tuple, b: tuple, grow: float) -> float:
    ax1, ay1 = a[0] - a[2] * grow / 2, a[1] - a[3] * grow / 2
    ax2, ay2 = a[0] + a[2] * grow / 2, a[1] + a[3] * grow / 2
    bx1, by1 = b[0] - b[2] * grow / 2, b[1] - b[3] * grow / 2
    bx2, by2 = b[0] + b[2] * grow / 2, b[1] + b[3] * grow / 2
    iw, ih = max(0.0, min(ax2, bx2) - max(ax1, bx1)), max(0.0, min(ay2, by2) - max(ay1, by1))
    inter = iw * ih
    union = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter
    return inter / union if union > 0 else 0.0


def _center_inside(inner: tuple, outer: tuple) -> bool:
    """Centre of ``inner`` lies inside box ``outer`` (both normalized centre-xywh)."""
    return abs(inner[0] - outer[0]) <= outer[2] / 2 and abs(inner[1] - outer[1]) <= outer[3] / 2


def _associated(a: tuple, b: tuple, iou_thr: float, grow: float) -> bool:
    """Same object across two frames: grown boxes overlap enough, or the centres are within
    ``grow`` box sizes of each other (an object close to the car moves a lot per frame)."""
    if _grown_iou(a, b, grow) >= iou_thr:
        return True
    dist = ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5
    return dist <= grow * max(a[2], a[3], b[2], b[3])


def _inside(a, b) -> float:
    """Fraction of box ``a`` (normalised xywh) that lies inside box ``b``."""
    ix = max(0.0, min(a[0] + a[2] / 2, b[0] + b[2] / 2) - max(a[0] - a[2] / 2, b[0] - b[2] / 2))
    iy = max(0.0, min(a[1] + a[3] / 2, b[1] + b[3] / 2) - max(a[1] - a[3] / 2, b[1] - b[3] / 2))
    return ix * iy / max(a[2] * a[3], 1e-9)


def _beside(pet, person, reach: float) -> bool:
    """``pet`` (normalised xywh) stands next to ``person``: a horizontal gap of at most ``reach`` person heights,
    and the bottoms of the two boxes (where they touch the ground) within half a person height."""
    gap = max(0.0, abs(pet[0] - person[0]) - (pet[2] + person[2]) / 2)
    ground = abs((pet[1] + pet[3] / 2) - (person[1] + person[3] / 2))
    return gap <= reach * person[3] and ground <= 0.5 * person[3]


class ReportManager:
    def __init__(self, config: ReportConfig | None = None, source: str = "sim",
                 clock: Callable[[], float] | None = None, waze=None, guard=None,
                 on_decision: Callable[[Decision], None] | None = None):
        import time

        self.cfg = config or ReportConfig()
        self.decisions: deque[Decision] = deque(maxlen=self.cfg.decision_log_size)
        self.decision_counts: dict[str, int] = defaultdict(int)
        self.on_decision = on_decision
        # holds hazard types back while it says so (light_guard.LightGuard: in the dark). It has ``reasons`` and
        # ``held_reason(hazard_type) -> str | None``; a held type is counted once per its cooldown, by reason
        self.guard = guard
        self._guarded: dict[str, int] = {}
        self._guarded_at: dict[str, float] = {}
        # read-only view of the Waze screen (waze_reader.WazeAlerts): a hazard Waze already shows nearby is
        # a confirmation, not a new report
        self.waze = waze
        self.already_reported = 0
        self.confirmations: list[dict] = []
        self.source = source
        self.clock = clock or time.time
        self._tracks: dict[str, _Track] = defaultdict(_Track)
        self._last_global_ts = -1e9
        self._frame = 0
        self._hood_frac_dynamic = 0.0
        # hazards that qualified while another type's report held the global cooldown, counted once
        # per hazard type per cooldown window: reports the driver would have expected and did not get
        self.held_back = 0
        self._held: set[str] = set()
        # what the last update() or admit() held back, one record per count above (the drive log writes them
        # out); read it under the same lock as the call
        self.last_held_back: list[HeldBack] = []

    @property
    def held_back_by_reason(self) -> dict[str, int]:
        """Everything that qualified and was not sent, by reason: the global cooldown, Waze already had it, or
        the guard held the type back (its reasons, e.g. "dark", show with 0 while it holds nothing)."""
        out = {"cooldown": self.held_back, "waze": self.already_reported}
        out.update({r: 0 for r in getattr(self.guard, "reasons", ())})
        out.update(self._guarded)
        return out

    # ------------------------------------------------------------------ public
    def update(self, detections: Iterable[Detection], frame_index: Optional[int] = None,
               lat: float | None = None, lon: float | None = None,
               ego: Optional[EgoReading] = None) -> list[HazardEvent]:
        """Feed one inference frame; returns zero or more events to report. ``ego``: our motion at this frame
        (odometer.Odometer) for the report-offset fields; without it the offset is timed on the clock alone."""
        self._frame = self._frame + 1 if frame_index is None else frame_index
        now = self.clock()
        ego = ego if ego is not None else EgoReading(t=now)
        self.last_held_back = []
        best: dict[str, Detection] = {}
        accepted: dict[str, list[Detection]] = defaultdict(list)
        detections = list(detections)
        vehicles = [d.bbox for d in detections if d.label in self.cfg.vehicle_labels]
        people = [d.bbox for d in detections if d.label == "person"]
        for d in detections:
            hazard = self._hazard_for(d)
            if hazard is None:
                continue
            floor = self._min_conf(d.label)
            if d.confidence < floor:
                self._record(LOW_CONFIDENCE, d.label, hazard, d.confidence, now, f"below floor {floor:.2f}")
                continue
            if d.model != "scene" and self._in_hood_zone(d):
                self._record(HOOD_ZONE, d.label, hazard, d.confidence, now, f"inside hood zone {self.hood_frac:.2f}")
                continue
            if hazard == "HAZARD_ON_ROAD_OBJECT" and any(_center_inside(d.bbox, p) for p in people):
                self._record(CARRIED_OBJECT, d.label, hazard, d.confidence, now, "inside a person box")
                continue
            if d.label in self.cfg.livery_labels and any(_inside(d.bbox, v) >= self.cfg.livery_inside
                                                         for v in vehicles):
                continue
            if d.label in self.cfg.pet_labels and any(_beside(d.bbox, p, self.cfg.pet_reach) for p in people):
                continue
            if d.label in self.cfg.road_labels and (
                    d.bbox[1] + d.bbox[3] / 2 < self.cfg.road_top or
                    any(_inside(d.bbox, o) >= self.cfg.on_object_inside for o in people + vehicles)):
                continue
            accepted[hazard].append(d)
            if hazard not in best or d.confidence > best[hazard].confidence:
                best[hazard] = d
        # record hits (one per hazard per frame) and trim the window
        for hazard, d in best.items():
            tr = self._tracks[hazard]
            if not tr.hits or tr.hits[-1][0] <= self._frame - self.cfg.window:
                tr.first = ego                    # a new run of hits: the first sighting for the report offset
            tr.hits.append((self._frame, d.confidence, d.bbox, d.label))
        for hazard, tr in self._tracks.items():
            while tr.hits and tr.hits[0][0] <= self._frame - self.cfg.window:
                tr.hits.popleft()
        if self.cfg.track_iou > 0:
            self._update_tracklets(accepted, ego)

        events: list[HazardEvent] = []
        # the type reported longest ago goes first when the global cooldown frees, so a work zone that keeps
        # qualifying does not hold back a police car every minute (sorted is stable: ties keep first-seen order)
        for hazard, tr in sorted(self._tracks.items(), key=lambda kv: kv[1].last_emitted_ts):
            need = self.cfg.min_hits_by_hazard.get(hazard, self.cfg.min_hits)
            got = self._qualifying_hits(tr, need)
            if got is None:
                if hazard in best:
                    d = best[hazard]
                    self._record(UNCONFIRMED, d.label, hazard, d.confidence, now,
                                 f"{self._hit_count(tr)}/{need} hits in last {self.cfg.window} frames")
                continue
            hits, first = got
            cooldown = self.cfg.cooldown_by_hazard.get(hazard, self.cfg.cooldown_s)
            if now - tr.last_emitted_ts < cooldown:
                self._log_suppressed(COOLDOWN, hazard, tr, hits, now, f"within {cooldown:g}s cooldown")
                continue
            if hazard == "HAZARD_SHOULDER_CAR_STOPPED" and self.cfg.stopped_vehicle_enabled and not self._stopped_vehicle_confirmed(tr):
                continue
            reason = self.guard.held_reason(hazard) if self.guard is not None else None
            if reason is not None:
                # not trusted in this light: no report and no Waze confirmation; counted once per type cooldown
                # (and only that one is a qualified hazard in the drive log). The hits go too, so evidence
                # gathered in the dark does not report the moment it lifts
                if now - self._guarded_at.get(hazard, -1e9) >= cooldown:
                    self._guarded_at[hazard] = now
                    self._guarded[reason] = self._guarded.get(reason, 0) + 1
                    self._hold(reason, self._event(hazard, hits, first, now, ego, lat, lon))
                tr.hits.clear()
                tr.tracklets.clear()
                continue
            cover = (self.waze.covering(hazard, self.cfg.waze_skip_m, self.cfg.waze_skip_s, pins=self.cfg.waze_pin_skip)
                     if self.waze is not None else None)
            if cover is not None:
                # Waze already shows it: count the agreement, mute the type for a cooldown, send nothing.
                # The global cooldown is left alone because no report goes out.
                _, conf, _, label = max(hits, key=lambda h: h[1])
                self.already_reported += 1
                self.confirmations.append({"hazard_type": hazard, "confidence": round(conf, 3), "label": label,
                                           "ts": now, "frame_index": self._frame, "waze": cover.to_dict()})
                self._hold("waze", self._event(hazard, hits, first, now, ego, lat, lon), cover.to_dict())
                tr.last_emitted_ts = now
                tr.hits.clear()
                tr.tracklets.clear()
                continue
            if now - self._last_global_ts < self.cfg.global_cooldown_s:
                self._log_suppressed(GLOBAL_COOLDOWN, hazard, tr, hits, now, 'global cooldown')
                if hazard not in self._held:
                    self._held.add(hazard)
                    self.held_back += 1
                    self._hold("cooldown", self._event(hazard, hits, first, now, ego, lat, lon))
                continue
            ev = self._event(hazard, hits, first, now, ego, lat, lon)
            events.append(ev)
            tr.last_emitted_ts = now
            self._last_global_ts = now
            self._held.clear()
            tr.hits.clear()
            tr.tracklets.clear()
        return events

    def _event(self, hazard: str, hits, first: Optional[EgoReading], now: float, ego: EgoReading,
               lat: float | None, lon: float | None) -> HazardEvent:
        """The event these hits make: the most confident hit, with the report offset from ``first`` to ``ego``."""
        _, conf, bbox, label = max(hits, key=lambda h: h[1])
        return HazardEvent(hazard_type=hazard, confidence=conf, source=self.source, ts=now,
                           frame_index=self._frame, bbox=bbox, label=label, lat=lat, lon=lon,
                           **offset(first or ego, ego))

    def _hold(self, reason: str, ev: HazardEvent, waze: Optional[dict] = None) -> None:
        """Records one qualified hazard that is not sent, for the drive log (``last_held_back``). Every hold point
        calls it next to its own counter, so the log and the counters agree."""
        self.last_held_back.append(HeldBack(ev, reason, waze))

    def admit(self, ev: HazardEvent) -> str:
        """An event another pipeline already trusts (the Pi over TCP, after its own persistence rule) against this
        manager's budget: the per-type cooldown, the Waze check and the global cooldown of ``update``, in that
        order, on this manager's clock (the sender's ``ts`` is not used for timing), with a hazard held back here
        counted in ``held_back`` once per type per window like one of our own. Returns ``ADMIT_SENT`` when the
        caller should send ``ev``; then the event holds the type's and the global cooldown, so the phone's own
        detections and the Pi's share one report a minute. A held-back event is not kept for later: the sender
        has already spent its own cooldown on it. Twin of ``ReportManager.admit`` in the app.

        For the loss accounting the event is a qualified hazard like one of ``update``'s: a confirmation and a
        counted global-cooldown hold go into ``last_held_back`` (reasons "waze" and "cooldown", with the sender's
        event), and a sent one is the caller's to log. An event refused by the per-type cooldown is not
        qualified, as in ``update``, where that check comes before a hazard counts: it is the same report again
        (the Pi's next copy, or a resend of one already taken), so it is answered "ok cooldown" and nothing more.
        The light guard is never asked: the event comes from another camera, with its own light."""
        now = self.clock()
        self.last_held_back = []
        hazard = ev.hazard_type
        tr = self._tracks[hazard]
        if now - tr.last_emitted_ts < self.cfg.cooldown_by_hazard.get(hazard, self.cfg.cooldown_s):
            return ADMIT_COOLDOWN
        cover = (self.waze.covering(hazard, self.cfg.waze_skip_m, self.cfg.waze_skip_s, pins=self.cfg.waze_pin_skip)
                 if self.waze is not None else None)
        if cover is not None:
            self.already_reported += 1
            self.confirmations.append({"hazard_type": hazard, "confidence": round(ev.confidence, 3),
                                       "label": ev.label or "", "ts": now, "frame_index": self._frame,
                                       "waze": cover.to_dict()})
            self._hold("waze", ev, cover.to_dict())
            tr.last_emitted_ts = now
            tr.hits.clear()
            tr.tracklets.clear()
            return ADMIT_CONFIRMED
        if now - self._last_global_ts < self.cfg.global_cooldown_s:
            if hazard not in self._held:
                self._held.add(hazard)
                self.held_back += 1
                self._hold("cooldown", ev)
            return ADMIT_HELD_BACK
        tr.last_emitted_ts = now
        self._last_global_ts = now
        self._held.clear()
        tr.hits.clear()
        tr.tracklets.clear()
        return ADMIT_SENT

    # ------------------------------------------------------------ spatial tracking
    def _min_conf(self, label: str) -> float:
        """A label floor only ever raises the bar: the higher of min_confidence and the label value."""
        return max(self.cfg.min_confidence, self.cfg.min_confidence_by_label.get(label, 0.0))

    def _update_tracklets(self, accepted: dict[str, list[Detection]], ego: Optional[EgoReading] = None) -> None:
        """Greedy IoU association of this frame's accepted boxes to per-hazard tracklets."""
        for hazard, dets in accepted.items():
            tr = self._tracks[hazard]
            used: set[int] = set()
            for d in sorted(dets, key=lambda x: -x.confidence):
                best_i, best_iou = -1, -1.0
                for i, tl in enumerate(tr.tracklets):
                    if i in used or not _associated(tl.bbox, d.bbox, self.cfg.track_iou, self.cfg.track_grow):
                        continue
                    iou = _grown_iou(tl.bbox, d.bbox, self.cfg.track_grow)
                    if iou > best_iou:
                        best_i, best_iou = i, iou
                hit = (self._frame, d.confidence, d.bbox, d.label)
                if best_i < 0:
                    tr.tracklets.append(_Tracklet(bbox=d.bbox, hits=deque([hit]), first=ego))
                    used.add(len(tr.tracklets) - 1)
                else:
                    tl = tr.tracklets[best_i]
                    tl.bbox = d.bbox
                    tl.hits.append(hit)
                    used.add(best_i)
        # trim windows and drop stale tracklets (for every hazard, not only those seen now)
        for tr in self._tracks.values():
            for tl in tr.tracklets:
                while tl.hits and tl.hits[0][0] <= self._frame - self.cfg.window:
                    tl.hits.popleft()
            tr.tracklets = [tl for tl in tr.tracklets if tl.hits]

    def _qualifying_hits(self, tr: _Track, need: int):
        """(the hits that justify a report now, at least ``need`` in the window; where their run began), or None."""
        if self.cfg.track_iou <= 0:
            return (tr.hits, tr.first) if len(tr.hits) >= need else None
        ready = [tl for tl in tr.tracklets if len(tl.hits) >= need]
        if not ready:
            return None
        tl = max(ready, key=lambda tl: max(h[1] for h in tl.hits))
        return tl.hits, tl.first

    # ----------------------------------------------------------------- helpers
    def _hit_count(self, tr: _Track) -> int:
        if self.cfg.track_iou <= 0:
            return len(tr.hits)
        return max((len(tl.hits) for tl in tr.tracklets), default=0)

    # ------------------------------------------------------------- decision log
    def _record(self, reason: str, label: str, hazard: Optional[str], confidence: float, ts: float,
                detail: str = "") -> None:
        dec = Decision(self._frame, reason, label, hazard, float(confidence), ts, detail)
        self.decisions.append(dec)
        self.decision_counts[reason] += 1
        log.info("%s", dec)
        if self.on_decision is not None:
            self.on_decision(dec)

    def _log_suppressed(self, reason: str, hazard: str, tr: _Track, hits, now: float, detail: str) -> None:
        """A confirmed hazard held back by a cooldown. The hits stay in the window (so the report
        goes out as soon as the cooldown ends), so log it once per window, not on every frame."""
        if self._frame - tr.last_suppressed_frame < self.cfg.window:
            return
        tr.last_suppressed_frame = self._frame
        _, conf, _, label = max(hits, key=lambda h: h[1])
        self._record(reason, label, hazard, conf, now, detail)

    # ----------------------------------------------------------------- helpers
    def _hazard_for(self, d: Detection) -> Optional[str]:
        if d.label in self.cfg.class_to_hazard:
            return self.cfg.class_to_hazard[d.label]
        if self.cfg.road_object_enabled and d.label in self.cfg.road_object_labels and self._in_lane(d):
            return "HAZARD_ON_ROAD_OBJECT"
        if self.cfg.stopped_vehicle_enabled and d.label in self.cfg.vehicle_labels and self._in_shoulder(d):
            return "HAZARD_SHOULDER_CAR_STOPPED"
        return None

    def _in_lane(self, d: Detection) -> bool:
        cx, cy = d.bbox[0], d.bbox[1]
        return self.cfg.lane_x_min <= cx <= self.cfg.lane_x_max and cy >= self.cfg.lane_y_min


    @property
    def hood_frac(self) -> float:
        """Active hood zone: the configured minimum, or a larger value learnt from the video
        (see ``hood.HoodEstimator``; the pipeline calls ``set_hood_frac``)."""
        return max(self.cfg.hood_frac, self._hood_frac_dynamic)

    def set_hood_frac(self, frac: float) -> None:
        self._hood_frac_dynamic = float(frac)

    def _in_hood_zone(self, d: Detection) -> bool:
        cy, h = d.bbox[1], d.bbox[3]
        hood = self.hood_frac
        if hood <= 0:
            return False
        if d.model == "vehicle":
            # a police car or ambulance close by reaches the bottom of the frame; only a vehicle box that lies
            # entirely in the hood zone is the car itself
            return (cy - h / 2) > (1.0 - hood)
        return (cy + h / 2) > (1.0 - hood)


    def _in_shoulder(self, d: Detection) -> bool:
        cx, cy, w, h = d.bbox
        return cx >= self.cfg.shoulder_x_min and cy >= self.cfg.shoulder_y_min and w * h >= self.cfg.vehicle_min_area

    def _stopped_vehicle_confirmed(self, tr: _Track) -> bool:
        """A parked car on the shoulder grows in the frame as we approach it and stays
        on the right edge; a car in the next lane moving with us does neither."""
        if len(tr.hits) < 2:
            return False
        first, last = tr.hits[0][2], tr.hits[-1][2]
        a0, a1 = first[2] * first[3], last[2] * last[3]
        return a1 >= a0 * self.cfg.vehicle_min_growth and last[0] >= first[0] - 0.02
