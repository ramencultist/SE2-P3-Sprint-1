"""
Module Name: test_sprint3_requirements.py
Description: Verify Sprint 3 criteria for police events and Android controls
Inputs: Synthetic detections, an absent or corrupt ONNX model, and Android source and resources
Outputs: pytest results for criteria 3.1–3.8 and 6.1–6.6
External Sources: OpenAI Codex
Attributions: Codex authored the acceptance tests using the architecture criteria and Sprint 2 fixtures.
Validation: Run with pytest. Android behavior also has JVM coverage and the device checks in docs/sprint3.md.
Limitations: Scripted fixtures verify event logic. Model accuracy and Waze delivery require the replay assets and a device.
Authors: Wazeomatic team, OpenAI Codex
Creation Date: 12/06/2026
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from xml.etree import ElementTree

import numpy as np
import pytest

from test_sprint2_requirements import ScriptedDetector, det, feed, make
from wazeomatic.build import LOAD_ERRORS, add_scene_args, build_second_stage
from wazeomatic.classifiers import VehicleClassifier
from wazeomatic.pipeline import Pipeline
from wazeomatic.report_manager import COOLDOWN, LOW_CONFIDENCE, UNCONFIRMED
from wazeomatic.sinks import JsonlSink
from wazeomatic.sources import Frame

ANDROID = Path(__file__).resolve().parents[1] / "android/detector/app/src/main"
KOTLIN = ANDROID / "java/com/wazeomatic/detector"
POLICE = det("police_vehicle", 0.92, model="vehicle")


def test_3_1_three_hits_emit_police_with_report_fields():
    manager, clock = make()
    events = feed(manager, clock, [[POLICE], [], [POLICE], [], [POLICE]])
    assert len(events) == 1
    event = json.loads(events[0].to_json())
    assert event["hazard_type"] == "POLICE"
    assert event["waze_category"] == "Police"
    assert event["confidence"] == pytest.approx(0.92)
    assert event["ts"] > 0


def test_3_2_two_hits_or_three_outside_window_are_unconfirmed():
    manager, clock = make()
    assert feed(manager, clock, [[POLICE], [POLICE]] + [[]] * 9 + [[POLICE]]) == []
    assert [d.reason for d in manager.decisions] == [UNCONFIRMED] * 3


def test_3_3_below_police_floor_is_logged():
    manager, clock = make()
    assert feed(manager, clock, [[det("police_vehicle", 0.84, model="vehicle")]] * 4) == []
    assert [(d.reason, d.confidence) for d in manager.decisions] == [(LOW_CONFIDENCE, 0.84)] * 4


def test_3_4_sustained_police_is_suppressed_within_a_minute():
    manager, clock = make()
    assert len(feed(manager, clock, [[POLICE]] * 3)) == 1
    assert feed(manager, clock, [[POLICE]] * 25) == []
    assert any(d.hazard == "POLICE" and d.reason == COOLDOWN for d in manager.decisions)


def test_3_5_civilian_lookalike_scores_are_retained_without_a_report(monkeypatch):
    class CivilianModel:
        labels = ["civilian", "police"]
        size = 160
        last_ms = 0.0

        def __init__(self, *args, **kwargs):
            pass

        def predict(self, crops):
            return np.tile([0.87, 0.13], (len(crops), 1))

    monkeypatch.setattr("wazeomatic.classifiers.OnnxClassifier", CivilianModel)
    classifier = VehicleClassifier("scripted.onnx")
    image = np.zeros((256, 256, 3), dtype=np.uint8)
    vehicle = det("car", 0.92, bbox=(0.5, 0.55, 0.4, 0.3), model="coco")
    classified = classifier(image, [vehicle])
    assert classifier.last_probs[0][1]["civilian"] == pytest.approx(0.87)
    manager, clock = make()
    assert feed(manager, clock, [classified] * 4) == []
    assert manager.decisions[-1].reason == LOW_CONFIDENCE


def test_3_6_police_has_its_own_category_cooldown():
    manager, clock = make()
    construction = feed(manager, clock, [[det("cone", 0.92)]] * 3)
    police = feed(manager, clock, [[POLICE]] * 3)
    assert [e.hazard_type for e in construction + police] == ["HAZARD_ON_ROAD_CONSTRUCTION", "POLICE"]
    assert police[0].ts - construction[0].ts < 60


@pytest.mark.parametrize("corrupt", [False, True])
def test_3_7_model_load_failure_keeps_other_detection_working(tmp_path, capsys, corrupt):
    path = tmp_path / "vehicle.onnx"
    if corrupt:
        path.write_bytes(b"invalid ONNX")
        path.with_suffix(".labels.txt").write_text("civilian\npolice\n", encoding="utf-8")
    parser = argparse.ArgumentParser()
    add_scene_args(parser)
    args = parser.parse_args(["--vehicle-model", str(path), "--no-weather", "--no-scene"])
    LOAD_ERRORS.clear()
    assert build_second_stage(args)[0] is None
    assert LOAD_ERRORS[0][0] == str(path)
    assert str(path) in capsys.readouterr().err

    manager, clock = make()
    assert [e.hazard_type for e in feed(manager, clock, [[det("cone", 0.92)]] * 3)] == [
        "HAZARD_ON_ROAD_CONSTRUCTION"
    ]


def test_3_8_scripted_replay_matches_labelled_police_events(tmp_path):
    truth = (4, 16)
    detections = {i: [POLICE] for start in truth for i in range(start - 2, start + 1)}
    detections[19] = [POLICE]
    output = tmp_path / "events.jsonl"
    manager, clock = make(cooldown_s=0)
    pipe = Pipeline([ScriptedDetector(detections)], manager, [JsonlSink(output)], parallel=False)
    for i in range(20):
        pipe.process(Frame(np.zeros((72, 128, 3), np.uint8), i, i * 0.1))
        clock.advance(0.1)
    assert [(e["hazard_type"], e["frame_index"]) for e in map(json.loads, output.read_text().splitlines())] == [
        ("POLICE", i + 1) for i in truth
    ]


def source(name):
    return (KOTLIN / name).read_text(encoding="utf-8")


def test_6_1_activity_connects_source_model_and_permission_status():
    main = source("MainActivity.kt")
    assert "StatusLine.card(" in main and "refreshHints(s)" in main
    assert "camera" in source("DetectorService.kt") and "tcp only, listening" in source("DetectorService.kt")
    assert all(asset in source("StatusLine.kt") for asset in ("hazard.onnx", "coco.onnx", "vehicle_cls.onnx"))


def test_6_2_report_outcome_reaches_the_recent_reports_list():
    assert "ReportOutcome.from(sent, dryRun)" in source("Reporter.kt")
    assert "PipelineBus.recentEvents.toList()" in source("MainActivity.kt")
    adapter = source("ReportsAdapter.kt")
    assert "ReportFormat.title(ev)" in adapter and "withTime = true" in adapter and "outcome.label" in adapter
    assert all(result in source("PipelineBus.kt") for result in ("Broadcast sent", "Failed", "Dry run"))


def test_6_3_muted_hazards_are_wired_to_both_input_paths():
    assert 'SettingSpec.Multi("disabled_hazards"' in source("SettingsSpec.kt")
    manager = source("ReportManager.kt")
    assert manager.count("in cfg.disabledHazards") == 2
    assert 'record("disabled"' in manager


def test_6_4_changed_confidence_and_dry_run_save_and_restart():
    settings = source("Settings.kt")
    assert 'putFloat("conf", confThreshold)' in settings and 'getFloat("conf", d.confThreshold)' in settings
    assert 'putBoolean("dry_run", dryRun)' in settings and 'getBoolean("dry_run", d.dryRun)' in settings
    activity = source("SettingsActivity.kt").split("private fun write", 1)[1]
    assert activity.index("next.save(this)") < activity.index("DetectorService.restartIfStale(this)")


def test_6_5_camera_watchdog_and_tcp_status_are_wired():
    service = source("DetectorService.kt")
    assert "RunHealth.stallNote(" in service and "camera offline" in service
    assert "TcpEventServer(" in service and "tcpError" in service
    assert "tcp?.sourceStatus" in service and "RPi offline" in source("TcpEventServer.kt")


def test_6_6_accessibility_banner_has_system_settings_action():
    assert "ACTION_ACCESSIBILITY_SETTINGS" in source("MainActivity.kt")
    assert "ENABLED_ACCESSIBILITY_SERVICES" in source("MainActivity.kt")
    hint = ElementTree.parse(ANDROID / "res/layout/hint_card.xml")
    android_id = "{http://schemas.android.com/apk/res/android}id"
    assert any(node.get(android_id) == "@+id/hintButton" for node in hint.iter())
