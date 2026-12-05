"""Authoritative ownership of shared application provider instances."""

from __future__ import annotations

import os

from sarvam_client import SarvamClient

openai_client = SarvamClient()
SARVAM_MODEL = os.environ.get("SARVAM_MODEL", "sarvam-105b")
