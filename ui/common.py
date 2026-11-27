"""Shared by the console pages: the API client."""

from __future__ import annotations

import os

import httpx

API = os.environ.get("FRAUD_API_URL", "http://localhost:8000")
client = httpx.Client(base_url=API, timeout=180)
