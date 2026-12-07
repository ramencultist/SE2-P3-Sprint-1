# Sprint 3 requirements and verification

Run the acceptance checks from the repository root.

~~~sh
python -m pip install -r requirements.txt
python -m pytest
cd android/detector
./gradlew testDebugUnitTest assembleDebug
~~~

The Python tests exercise the desktop pipeline and check Android source and resource wiring. The Kotlin tests exercise Android logic. The device checks below cover the live UI and the MacroDroid handoff.

## Requirements 3 and 6

Android links point to the [detector source](../android/detector/app/src/main/java/com/wazeomatic/detector). The test names are in [test_sprint3_requirements.py](../tests/test_sprint3_requirements.py).

| Criterion | Implementation | Acceptance evidence |
| --- | --- | --- |
| 3.1 Police event after three qualifying frames | [Vehicle classifier](../wazeomatic/classifiers.py), [persistence](../wazeomatic/report_manager.py), [macro](../android_setup/wazeomatic.macro) | test_3_1 checks the category, confidence and timestamp. Verify the Police menu handoff in the device run. |
| 3.2 Brief sighting | [Report manager](../wazeomatic/report_manager.py) | test_3_2 checks suppression and the unconfirmed log. |
| 3.3 Low confidence | [Report manager](../wazeomatic/report_manager.py) | test_3_3 checks the police floor and logs the original score. |
| 3.4 Duplicate within one minute | [Report manager](../wazeomatic/report_manager.py) | test_3_4 checks the per-type cooldown and log. |
| 3.5 Look-alike vehicles | [Classifier](../wazeomatic/classifiers.py), [evaluation](../tools/eval_vehicle.py) | test_3_5 exercises the score and report gate with scripted classifier output. Use labelled clips for accuracy. |
| 3.6 Police during a work-zone cooldown | [Report manager](../wazeomatic/report_manager.py) | test_3_6 isolates per-type cooldowns. The supplied live macro also limits submissions to one per minute across all types. |
| 3.7 Missing or invalid police model | [Desktop loader](../wazeomatic/build.py), [Android loader](../android/detector/app/src/main/java/com/wazeomatic/detector/Pipeline.kt) | test_3_7 covers missing and corrupt weights and verifies construction detection can continue. Check the Android model status without the asset. |
| 3.8 Labelled replay | [Desktop pipeline](../wazeomatic/pipeline.py), [Argoverse labels](../configs/police_truth_argoverse.txt) | test_3_8 verifies counts and appearance frames with scripted detections. Run the real clip replay below. |
| 6.1 Status | [Main screen](../android/detector/app/src/main/java/com/wazeomatic/detector/MainActivity.kt), [status card](../android/detector/app/src/main/java/com/wazeomatic/detector/StatusLine.kt) | test_6_1 checks source, model and permission wiring. StatusLineTest exercises status classification. |
| 6.2 Recent reports | [Reporter](../android/detector/app/src/main/java/com/wazeomatic/detector/Reporter.kt), [adapter](../android/detector/app/src/main/java/com/wazeomatic/detector/ReportsAdapter.kt) | test_6_2 checks event and outcome wiring. ClipsTest exercises the report text. |
| 6.3 Disable a hazard type | [Settings](../android/detector/app/src/main/java/com/wazeomatic/detector/Settings.kt), [report manager](../android/detector/app/src/main/java/com/wazeomatic/detector/ReportManager.kt) | test_6_3 checks both camera and TCP wiring. Use Muted report types on the device. |
| 6.4 Apply and persist preferences | [Settings screen](../android/detector/app/src/main/java/com/wazeomatic/detector/SettingsActivity.kt) | test_6_4 checks the save and restart paths. Verify the values after relaunch. |
| 6.5 Connection stops | [Service](../android/detector/app/src/main/java/com/wazeomatic/detector/DetectorService.kt), [watchdog](../android/detector/app/src/main/java/com/wazeomatic/detector/RunHealth.kt) | test_6_5 checks the health monitor and TCP error wiring. RunHealthTest checks the stall timeout. |
| 6.6 Accessibility disabled | [Accessibility banner](../android/detector/app/src/main/java/com/wazeomatic/detector/MainActivity.kt) | test_6_6 checks the Android settings action. Revoke and restore MacroDroid accessibility on the device. |

## Model replay and device checks

1. Place the SharePoint assets named in the [README](../README.md#sprint-3) in the model folder, then build and install the detector.
2. Run a labelled police clip with dry run enabled. Check the Police event, type, score, time and outcome in Recent reports. Android confirms the broadcast handoff. Confirm the Waze menu action in MacroDroid's log.
3. Use the status card to inspect model and source status. Test a build without the vehicle model. During a camera run, interrupt the frame source and inspect the camera offline status. In TCP mode, send a valid event and then close the connection. The status follows the sender connection after its first valid event. The server also closes idle connections, so the status reflects the socket rather than continuous camera health on the Pi.
4. Use Muted report types to disable Police and replay the clip. Check the disabled decision in logcat. Change the confidence and dry-run settings, then relaunch and verify that both were saved. Revoke MacroDroid accessibility and use the banner button to restore it.
5. Run the real classifier on labelled footage with the desktop entry point. Keep real reporting sinks disabled during replay.

~~~sh
python -m wazeomatic.run_video <labelled-clip.mp4> --vehicle-model models/vehicle_cls.onnx --sink jsonl:runs/sprint3-events.jsonl
~~~

Blake's original evaluation reported 12 of 13 positive clips with moving vehicles allowed and zero false reports across 150 negative clips. With the standing-vehicle guard enabled, the original run reported 11 of 13. Both results used the upstream two-hit rule. This submission uses three hits for the architecture criterion, so measure it independently before quoting the original recall for this branch. [Upstream evaluation](https://github.com/blakepennel/wazeomatic/blob/998bad7/docs/sprint-summary.md)

## Requirements 16, 18 and 19

- **16. False positive filtering.** The v8 classifier adds labelled hard negatives. The pipeline logs classifier scores and applies a per-label floor, temporal confirmation and a stationary-vehicle check. For the recorded evaluation and data notes, see the [upstream model research](https://github.com/blakepennel/wazeomatic/blob/998bad7/docs/model-research.md).
- **18. Vision model performance.** Android prefers the int8 dynamic hazard and COCO files when present. The upstream N10 measurements found about 1.5× hazard throughput and a reduction from 111 to 71 ms for the COCO pass. To reproduce, compare matched float and int8 builds using the same settings and footage, and compare event counts and times. [Benchmark source](https://github.com/blakepennel/wazeomatic/blob/998bad7/docs/model-research.md)
- **19. Low light.** [Python](../wazeomatic/light_guard.py) and [Android](../android/detector/app/src/main/java/com/wazeomatic/detector/LightGuard.kt) hold back selected local camera reports when the scene is persistently dark. [Python tests](../tests/test_light_guard.py) and [Kotlin tests](../android/detector/app/src/test/java/com/wazeomatic/detector/LightGuardTest.kt) cover the hold and recovery. Use a dark-to-bright clip to verify the status and drive log.
