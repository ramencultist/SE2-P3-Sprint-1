"""
Module Name: __init__.py
Description: Package marker for the desktop and Raspberry Pi detection pipeline; holds the package version

Inputs: None
Outputs: The wazeomatic package and its __version__ string
External Sources: Claude Fable 5.1
Attributions:

Creation 11/5/2026 - Blake Pennel and Claude Fable 5.1:
A description of how and why AI was used: Claude Fable 5.1 used to lay out the Python package that holds the Sprint 1 pipeline modules
How you validated and revised the AI output: Proofreading, and importing the package from the pytest unit tests in tests/
The challenges or limitations you faced while using AI: None beyond keeping the package importable from both the scripts and the tests
Authors: Blake Pennel
Creation Date: 11/5/2026

Revision 12/06/2026 - Sprint 3 port from Blake Pennel's wazeomatic (998bad7) with Codex.
"""

"""Wazeomatic: on-device hazard detection that drives automated Waze reports."""

__version__ = "0.1.0"
