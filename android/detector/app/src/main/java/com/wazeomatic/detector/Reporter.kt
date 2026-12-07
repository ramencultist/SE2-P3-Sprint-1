/*
Module Name: Reporter.kt
Description: Hands confirmed hazards to the reporting macro

Class Name: Reporter
Description: Sends one HAZARD_DETECTED broadcast per HazardEvent and logs it to logcat and files/events.jsonl

Inputs: HazardEvents from the Pipeline or the TCP server
Outputs: Broadcast Intents for the macro and a JSONL event log
External Sources: Claude Fable 5.1
Attributions:

Creation 11/5/2026 - Blake Pennel and Claude Fable 5.1:
A description of how and why AI was used: Claude Fable 5.1 used to write the broadcast that passes each detection to the reporting macro
How you validated and revised the AI output: Proofreading, the JVM unit tests (gradlew test), and emulator Stage B: detector app in video mode sending broadcasts that mock Waze turns into reports with the matching hazard type
The challenges or limitations you faced while using AI: Making sure the broadcast reaches the macro app even when it is stopped, with an optional target package
Authors: Blake Pennel
Creation Date: 11/5/2026

Revision 12/06/2026 - Sprint 3 port from Blake Pennel's wazeomatic (998bad7) with Codex.
*/

package com.wazeomatic.detector

import android.content.Context
import android.content.Intent
import android.util.Log
import java.io.File

/**
 * Sends one broadcast per HazardEvent for the MacroDroid macro, and records it in logcat
 * (tag WazeomaticEvent, one JSON line), in files/events.jsonl and, with a [driveLog], as one line of the drive log
 * with its outcome: "broadcast", or held back for "send_error" when sendBroadcast threw. Android gives the sender no
 * word on delivery, so a broadcast that no receiver takes (the macro off, a wrong target package) still counts as
 * broadcast; the macro's own log has the rest (docs/pipeline-to-macro.md).
 */
class Reporter(
    private val ctx: Context,
    private val dryRun: Boolean,
    private val targetPackage: String,
    val driveLog: DriveLog? = null,
) {
    val eventsFile: File = File(ctx.getExternalFilesDir(null) ?: ctx.filesDir, "events.jsonl")

    /** Broadcasts [ev]; false when the broadcast could not be sent. [t]: the frame time, [via]: "tcp" for an event
     *  from the TCP listener, both for the drive log. */
    @Synchronized
    fun report(ev: HazardEvent, t: Double? = null, via: String? = null): Boolean {
        val intent = Intent(INTENT_ACTION).apply {
            for ((k, v) in ev.intentExtras()) putExtra(k, v)
            putExtra("dry_run", if (dryRun) "true" else "false")
            addFlags(Intent.FLAG_INCLUDE_STOPPED_PACKAGES)
            if (targetPackage.isNotBlank()) setPackage(targetPackage.trim())
        }
        val sent = try {
            ctx.sendBroadcast(intent)
            true
        } catch (e: Exception) {
            Log.e(TAG, "broadcast failed", e)
            false
        }
        val json = ev.toJson()
        Log.i(EVENT_TAG, json)
        try {
            eventsFile.appendText(json + "\n")
        } catch (e: Exception) {
            Log.e(TAG, "could not append to $eventsFile", e)
        }
        driveLog?.event(ev, if (sent) DriveTally.BROADCAST else DriveTally.HELD_BACK, if (sent) null else "send_error", t,
            via = via)
        PipelineBus.postEvent(ev, ReportOutcome.from(sent, dryRun))
        return sent
    }

    /** A qualified hazard the ReportManager did not send, for the drive log and the status line counts. */
    fun heldBack(h: HeldBack, t: Double? = null, via: String? = null) {
        Log.i(TAG, "held back (${h.reason}): ${h.event.hazardType}" + (via?.let { " via $it" } ?: ""))
        driveLog?.event(h.event, DriveTally.HELD_BACK, h.reason, t, h.waze, via)
    }

    companion object {
        const val EVENT_TAG = "WazeomaticEvent"
        private const val TAG = "Wazeomatic"
    }
}
