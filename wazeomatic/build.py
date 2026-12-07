"""
Module Name: build.py
Description: Builds the detector stack (hazard model, zoom pass, ensemble, COCO model) from command-line options, shared by run_video.py and tools/eval_events.py

Class Name: DetectorSpec
Description: Which models, thresholds, zoom crop and fusion settings to build

Inputs: Command-line options and ONNX model files in models/
Outputs: A list of detectors for the pipeline; models that fail to load are logged in LOAD_ERRORS and skipped
External Sources: Claude Fable 5.1, Claude Opus 5.5
Attributions:

Creation 11/6/2026 - Blake Pennel and Claude Fable 5.1:
A description of how and why AI was used: Claude Fable 5.1 used to factor the detector construction out of run_video.py so evaluation and the live pipeline run the same stack
How you validated and revised the AI output: Proofreading, tests/test_ensemble_tracking.py and runs of run_video.py and eval_events.py with the same flags
The challenges or limitations you faced while using AI: Keeping the many flag combinations (ensemble, zoom, COCO on or off) consistent between the two entry points
Authors: Blake Pennel, Luke Reicherter
Creation Date: 11/6/2026

Ported to the SE2-P3 repository 11/17/2026 by Luke Reicherter with Claude Opus 5.5 for Sprint 2 (requirements 7 and 9); code unchanged from the team's wazeomatic development repository unless a Revision entry says otherwise

Revision 11/17/2026 - Luke Reicherter and Claude Opus 5.5 (Sprint 2):
A description of how and why AI was used: Claude Opus 5.5 used to log and skip a model that is missing, corrupt or has no labels file instead of crashing (criterion 7.7)
How you validated and revised the AI output: tests/test_sprint2_requirements.py::test_7_7 with a missing file, a corrupt file and a missing labels file, and a run_video.py run without the hazard model
The challenges or limitations you faced while using AI: labels_for raises SystemExit, which a plain except Exception does not catch

Revision 12/06/2026 - Sprint 3 port from Blake Pennel's wazeomatic (998bad7) with Codex.
"""
from __future__ import annotations

"""Build the detector stack from command-line style options.

Shared by ``run_video.py`` (live pipeline) and ``tools/eval_events.py`` (evaluation) so both
run exactly the same models, fusion and thresholds::

    hazard models  -> [OnnxDetector] -> (ZoomDetector each) -> EnsembleDetector (WBF) -> ClassFilter
    coco model     -> OnnxDetector   -> (ZoomDetector)

A single hazard model without zoom stays a plain ``OnnxDetector`` (no fusion overhead).
"""

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from .detector import ClassFilter, EnsembleDetector, OnnxDetector, ZoomDetector
from .fusion import parse_class_thresholds

ROOT = Path(__file__).resolve().parents[1]


def labels_for(model_path: Path, explicit: str | None = None) -> list[str]:
    if explicit:
        return [ln.strip() for ln in Path(explicit).read_text(encoding="utf-8").splitlines() if ln.strip()]
    cand = model_path.with_suffix(".labels.txt")
    if cand.exists():
        return [ln.strip() for ln in cand.read_text(encoding="utf-8").splitlines() if ln.strip()]
    raise SystemExit(f"no labels file for {model_path} (expected {cand})")


def parse_crop(spec: str | None) -> tuple[float, float, float, float] | None:
    if not spec:
        return None
    crop = tuple(float(v) for v in spec.split(","))
    if len(crop) != 4:
        raise SystemExit("--zoom-crop wants x1,y1,x2,y2 as fractions, e.g. 0.25,0.35,0.75,0.75")
    return crop  # type: ignore[return-value]


def detector_conf(conf: float, report_conf: float | None = None) -> float:
    """The detector's box threshold: never above the report floor, otherwise lowering ``--report-conf`` changes
    nothing (the phone's ``Settings.effectiveDetConf``, min(det_conf, conf)). None = no report floor known."""
    return conf if report_conf is None else min(conf, report_conf)


@dataclass
class DetectorSpec:
    hazard_models: list[Path] = field(default_factory=list)   # one or more; >1 = ensemble
    hazard_labels: str | None = None
    coco_model: Path | None = None
    coco_labels: str | None = None
    conf: float = 0.35
    iou: float = 0.5
    threads: int = 4
    rect: bool = False               # open-shape exports run at the frame's aspect (as on the phone)
    zoom_crop: tuple[float, float, float, float] | None = None
    zoom_coco: bool = False          # also zoom the COCO model (costly, rarely useful)
    zoom_every: int = 1              # the zoom pass on every n-th frame (the phone's zoom_every)
    fusion: str = "wbf"              # wbf | nms
    weights: list[float] | None = None
    conf_type: str = "avg"
    fusion_iou: float = 0.55
    class_conf: dict[str, float] = field(default_factory=dict)
    parallel: bool = True
    max_det: int = 40                # boxes per pass, best first (detector.MAX_DET); 0 = no cap
    max_per_class: int = 12          # of one class per pass (detector.MAX_PER_CLASS); 0 = no cap

    @classmethod
    def from_args(cls, args) -> "DetectorSpec":
        """Read the shared CLI flags added by ``add_detector_args``; with a ``--report-conf`` the detector
        threshold is the lower of the two, as on the phone (``detector_conf``)."""
        hz: list[Path] = []
        if not getattr(args, "no_hazard", False):
            hz.append(Path(args.hazard_model))
            hz += [Path(p) for p in (getattr(args, "ensemble_model", None) or [])]
        weights = None
        if getattr(args, "ensemble_weights", None):
            weights = [float(v) for v in args.ensemble_weights.split(",")]
        return cls(
            hazard_models=hz,
            hazard_labels=getattr(args, "hazard_labels", None),
            coco_model=None if getattr(args, "no_coco", False) else Path(args.coco_model),
            coco_labels=getattr(args, "coco_labels", None),
            conf=detector_conf(args.conf, getattr(args, "report_conf", None)), iou=args.iou, threads=args.threads,
            rect=bool(getattr(args, "rect", False)),
            zoom_crop=None if getattr(args, "no_zoom", False) else parse_crop(getattr(args, "zoom_crop", None)),
            zoom_coco=bool(getattr(args, "zoom_coco", False)),
            zoom_every=int(getattr(args, "zoom_every", 1) or 1),
            fusion=getattr(args, "fusion", "wbf"), weights=weights,
            conf_type=getattr(args, "conf_type", "avg"), fusion_iou=getattr(args, "fusion_iou", 0.55),
            class_conf=parse_class_thresholds(getattr(args, "class_conf", None)),
            max_det=getattr(args, "max_det", 40), max_per_class=getattr(args, "max_per_class", 12),
            parallel=not getattr(args, "no_parallel", False),
        )

    def describe(self) -> str:
        parts = [f"hazard={[p.name for p in self.hazard_models]}"]
        if len(self.hazard_models) > 1:
            parts.append(f"fusion={self.fusion}/{self.conf_type} weights={self.weights or 'equal'}")
        if self.zoom_crop:
            parts.append(f"zoom={self.zoom_crop}")
        if self.class_conf:
            parts.append(f"class_conf={self.class_conf}")
        if self.coco_model:
            parts.append(f"coco={self.coco_model.name}")
        return " ".join(parts)


def add_detector_args(ap, default_hazard: Path | None = None, default_coco: Path | None = None) -> None:
    """Attach the shared detector flags to an argparse parser."""
    ap.add_argument("--hazard-model", default=str(default_hazard or ROOT / "models" / "hazard_yolo11n.onnx"))
    ap.add_argument("--hazard-labels")
    ap.add_argument("--ensemble-model", action="append", default=[],
                    help="extra hazard ONNX model(s) fused with --hazard-model (repeatable)")
    ap.add_argument("--ensemble-weights", help="comma list, one weight per hazard model (default equal)")
    ap.add_argument("--fusion", default="wbf", choices=["wbf", "nms"], help="how ensemble boxes are merged")
    ap.add_argument("--conf-type", default="avg", choices=["avg", "max", "box_avg"],
                    help="WBF confidence: avg penalises boxes missing from a member (default)")
    ap.add_argument("--fusion-iou", type=float, default=0.55)
    ap.add_argument("--class-conf", help="per-label confidence floors after fusion, e.g. pothole=0.5,cone=0.4")
    ap.add_argument("--coco-model", default=str(default_coco or ROOT / "models" / "coco_yolo11n.onnx"))
    ap.add_argument("--coco-labels")
    ap.add_argument("--no-coco", action="store_true", help="skip the stock COCO detector")
    ap.add_argument("--no-hazard", action="store_true", help="skip the custom hazard detector")
    ap.add_argument("--conf", type=float, default=0.35,
                    help="detector confidence threshold; never above --report-conf where a tool has one "
                         "(the phone's det_conf and conf)")
    ap.add_argument("--iou", type=float, default=0.5)
    ap.add_argument("--max-det", type=int, default=40, help="boxes per detector pass, best first (0 = no cap)")
    ap.add_argument("--max-per-class", type=int, default=12,
                    help="boxes of one class per detector pass, best first (0 = no cap)")
    ap.add_argument("--threads", type=int, default=4, help="ORT intra-op threads per model (phone-like: 4)")
    ap.add_argument("--rect", action="store_true",
                    help="with a model exported with --dynamic: feed each image at its own aspect (640 x 384 for "
                         "16:9) instead of the padded square, as the phone app does")
    ap.add_argument("--zoom-every", type=int, default=1,
                    help="with --zoom-crop: the zoom pass on every n-th frame only (as the phone's zoom_every)")
    ap.add_argument("--zoom-crop", nargs="?", const="0.25,0.35,0.75,0.75", default=None,
                    help="also run the hazard model(s) on a zoomed crop of the road ahead (x1,y1,x2,y2 "
                         "fractions); one extra inference per model, finds small distant hazards. "
                         "run_video.py turns it on by default (pass --no-zoom to disable); eval_events.py "
                         "leaves it off unless asked, so old comparisons stay valid")
    ap.add_argument("--no-zoom", action="store_true", help="disable the zoom pass where it is on by default")
    ap.add_argument("--zoom-coco", action="store_true", help="apply the zoom pass to the COCO model too")
    ap.add_argument("--no-parallel", action="store_true", help="run models one after another (debugging)")


LOAD_ERRORS: list[tuple[str, str]] = []


def _load_error(path: Path, reason: str) -> None:
    """Criterion 7.7: a missing or broken model is logged and skipped; the other models keep running."""
    LOAD_ERRORS.append((str(path), reason))
    print(f"[error] model {path} not loaded: {reason}; continuing with the other models", file=sys.stderr)


def _try_load(path: Path, labels: str | None, name: str, spec: DetectorSpec):
    try:
        return OnnxDetector(path, labels_for(path, labels), name, spec.conf, spec.iou, threads=spec.threads,
                            rect=spec.rect, max_det=spec.max_det, max_per_class=spec.max_per_class)
    except SystemExit as e:          # labels_for: no labels file next to the model
        _load_error(path, str(e))
    except Exception as e:           # noqa: BLE001 - corrupt file, wrong opset, class/label count mismatch
        _load_error(path, f"{type(e).__name__}: {e}")
    return None


def build_hazard_detector(spec: DetectorSpec):
    """Hazard side only: plain detector, zoomed, ensemble, with class floors. None if no model."""
    members = []
    for p in spec.hazard_models:
        if not p.exists():
            _load_error(p, "file not found")
            continue
        det = _try_load(p, spec.hazard_labels, f"hazard:{p.stem}", spec)
        if det is None:
            continue
        if spec.zoom_crop:
            det = ZoomDetector(det, spec.zoom_crop, spec.iou, every=spec.zoom_every)
        members.append(det)
    if not members:
        return None
    if len(members) == 1:
        det = members[0]
        det.name = "hazard"
        return ClassFilter(det, spec.class_conf) if spec.class_conf else det
    return EnsembleDetector(members, spec.weights, spec.fusion, spec.fusion_iou, spec.conf_type,
                            parallel=spec.parallel, class_conf=spec.class_conf, name="hazard")


def build_detectors(spec: DetectorSpec) -> list:
    """Everything the pipeline runs per frame: [hazard stack, coco]."""
    out = []
    hz = build_hazard_detector(spec)
    if hz is not None:
        out.append(hz)
    if spec.coco_model is not None:
        if not spec.coco_model.exists():
            _load_error(spec.coco_model, "file not found")
        else:
            coco = _try_load(spec.coco_model, spec.coco_labels, "coco", spec)
            if coco is not None:
                if spec.zoom_crop and spec.zoom_coco:
                    coco = ZoomDetector(coco, spec.zoom_crop, spec.iou, every=spec.zoom_every)
                out.append(coco)
    return out


DEFAULT_VEHICLE_MODEL = ROOT / "models" / "vehicle_cls.onnx"
DEFAULT_VEHICLE_MODEL2 = ROOT / "models" / "vehicle_cls2.onnx"     # averaged with the first when present
DEFAULT_WEATHER_MODEL = ROOT / "models" / "weather_cls.onnx"
DEFAULT_SURFACE_MODEL = ROOT / "models" / "surface_cls.onnx"
SCENE_FEATURES = ("traffic", "crash", "lanes", "signals", "weather")


def add_scene_args(ap) -> None:
    """Flags for the second stage (vehicle classifier), the weather classifier and the scene rules."""
    ap.add_argument("--vehicle-model", help=f"police / ambulance / fire classifier for COCO vehicles; a comma list "
                                            f"averages several (default {DEFAULT_VEHICLE_MODEL.relative_to(ROOT)}, "
                                            f"plus {DEFAULT_VEHICLE_MODEL2.relative_to(ROOT)} if present)")
    ap.add_argument("--no-vehicle", action="store_true", help="no vehicle classifier: no police, ambulance, fire")
    ap.add_argument("--vehicle-crops", type=int, default=4, help="largest vehicles classified per frame")
    ap.add_argument("--weather-model", help=f"whole-frame weather classifier "
                                            f"(default {DEFAULT_WEATHER_MODEL.relative_to(ROOT)} if present)")
    ap.add_argument("--surface-model", help=f"road-surface classifier (default "
                                            f"{DEFAULT_SURFACE_MODEL.relative_to(ROOT)} if present)")
    ap.add_argument("--no-weather", action="store_true", help="no weather and no road-surface classifier")
    ap.add_argument("--no-scene", action="store_true", help="no scene rules (traffic, crash, lanes, signals, weather)")
    ap.add_argument("--scene-features", default=",".join(SCENE_FEATURES),
                    help="comma list of scene rules to run: " + ",".join(SCENE_FEATURES))
    ap.add_argument("--police-other-side", action="store_true",
                    help="report a police car far on the opposite side as Police > Other side")
    ap.add_argument("--police-any-motion", action="store_true",
                    help="report police cars that drive too (by default only one read as standing still counts)")
    ap.add_argument("--shoulder-cars", "--stopped-vehicle", action="store_true",
                    help="report Hazard > Car on shoulder: a vehicle standing beside the road on our side while we "
                         "drive at 90 km/h or more (wazeomatic/shoulder.py); needs --camera-geometry")
    ap.add_argument("--drive-side", default="right", choices=["right", "left"])
    ap.add_argument("--ego-textured", action="store_true",
                    help="judge stopped / slow / moving from textured ground pixels only (EgoMotion textured): fewer "
                         "cars at speed read as stopped, a crawl more often (docs/waze-coverage.md)")
    ap.add_argument("--camera-geometry", metavar="HFOV,HEIGHT,HORIZON",
                    help="camera geometry for the blocked-lane rule: horizontal field of view in degrees, mount "
                         "height in metres, horizon row as a fraction of the frame (default 70,1.3,0.5)")


def _optional_model(explicit: str | None, default: Path, what: str):
    if explicit:
        p = Path(explicit)
        if not p.exists():
            _load_error(p, f"{what} file not found")
            return None
        return p
    if default.exists():
        return default
    _load_error(default, f"{what} file not found")
    return None


def build_second_stage(args):
    """(vehicle classifier, weather classifier, scene analyzer) from the add_scene_args flags; any may be None."""
    from .classifiers import RoadSurface, SceneClassifier, SceneClassifiers, VehicleClassifier
    from .scene import SceneAnalyzer, SceneConfig

    vehicle = weather = scene = None
    geo = {}
    if getattr(args, "camera_geometry", None):
        hfov, height, horizon = (float(v) for v in args.camera_geometry.split(","))
        geo = {"hfov_deg": hfov, "cam_height_m": height, "horizon_y": horizon}
    if not getattr(args, "no_vehicle", False) and not getattr(args, "no_coco", False):
        explicit = getattr(args, "vehicle_model", None)
        if explicit and "," in explicit:
            paths = [_optional_model(m.strip(), DEFAULT_VEHICLE_MODEL, "vehicle classifier") for m in explicit.split(",")]
        else:
            p = _optional_model(explicit, DEFAULT_VEHICLE_MODEL, "vehicle classifier")
            paths = [p] if p is not None else []
            if p is not None and not explicit and DEFAULT_VEHICLE_MODEL2.exists():
                paths.append(DEFAULT_VEHICLE_MODEL2)
        classifiers = []
        for path in filter(None, paths):
            try:
                member = VehicleClassifier(path, max_crops=getattr(args, "vehicle_crops", 4))
            except (Exception, SystemExit) as error:
                _load_error(path, f"{type(error).__name__}: {error}")
                continue
            if classifiers and set(member.clf.labels) != set(classifiers[0].clf.labels):
                _load_error(path, "vehicle classifiers disagree on classes")
                continue
            classifiers.append(member)
        if classifiers:
            vehicle = classifiers[0]
            vehicle.clfs = [model for classifier in classifiers for model in classifier.clfs]
    if not getattr(args, "no_weather", False):
        p = _optional_model(getattr(args, "weather_model", None), DEFAULT_WEATHER_MODEL, "weather classifier")
        q = _optional_model(getattr(args, "surface_model", None), DEFAULT_SURFACE_MODEL, "road-surface classifier")
        surface = None
        if q is not None:
            surface = RoadSurface(q)
            if "damp" in surface.clf.labels:       # a RoadSaW / RoadSC model: it wants the bird's-eye patch
                cfg = SceneConfig(**geo)
                surface.topview = (cfg.hfov_deg, cfg.cam_height_m, cfg.horizon_y)
        parts = [SceneClassifier(p) if p is not None else None, surface]
        if any(parts):
            weather = SceneClassifiers(*parts)
    if not getattr(args, "no_scene", False):
        feats = tuple(f.strip() for f in str(getattr(args, "scene_features", "")).split(",") if f.strip())
        unknown = [f for f in feats if f not in SCENE_FEATURES]
        if unknown:
            raise SystemExit(f"unknown --scene-features {unknown}; choose from {SCENE_FEATURES}")
        scene = SceneAnalyzer(SceneConfig(enabled=feats, drive_side=getattr(args, "drive_side", "right"),
                                          police_other_side=bool(getattr(args, "police_other_side", False)),
                                          police_stopped_only=not getattr(args, "police_any_motion", False),
                                          shoulder_cars=bool(getattr(args, "shoulder_cars", False)),
                                          ego_textured=bool(getattr(args, "ego_textured", False)),
                                          **geo))
    return vehicle, weather, scene
