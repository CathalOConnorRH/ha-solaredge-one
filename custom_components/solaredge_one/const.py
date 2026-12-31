"""Constants for the SolarEdge ONE integration."""

from __future__ import annotations

from datetime import timedelta
import logging

from homeassistant.const import Platform

DOMAIN = "solaredge_one"
LOGGER = logging.getLogger(__package__)

# Config entry / flow keys
CONF_PLAN_TYPE = "plan_type"
CONF_API_KEY = "api_key"
CONF_ACCOUNT_KEY = "account_key"
CONF_SITE_ID = "site_id"
CONF_SITE_NAME = "site_name"
CONF_MONTHLY_BUDGET = "monthly_credit_budget"
CONF_CALLS_PER_MINUTE = "calls_per_minute"
CONF_SAFETY_FACTOR = "budget_safety_factor"
CONF_AUTH_TYPE = "auth_type"
CONF_REDIRECT_URL = "redirect_url"
CONF_REDIRECT_URI = "redirect_uri"
CONF_SIGN_IN_METHOD = "sign_in_method"
SIGN_IN_AUTOMATIC = "authorize"
SIGN_IN_PASTE = "paste"
SIGN_IN_METHODS = [SIGN_IN_AUTOMATIC, SIGN_IN_PASTE]

# Auth types. Entries created before OAuth support have no CONF_AUTH_TYPE and
# are treated as AUTH_API_KEY.
AUTH_API_KEY = "api_key"
AUTH_OAUTH = "oauth"

# OAuth 2.0 Site Access (SolarEdge Connect). SolarEdge redirects back with
# ``code``, ``site_id`` and our ``external_id`` but never echoes ``state``, so
# HA's generic /auth/external/callback (and my.home-assistant.io) can't route
# the redirect; we serve our own callback and correlate on ``external_id``.
OAUTH_CALLBACK_PATH = "/auth/solaredge_one/callback"
DEVELOPER_PORTAL_URL = "https://developer.solaredge.com"

# Plan types (see prd/00-overview.md)
PLAN_FLEET = "fleet"
PLAN_SITE_OWNER = "site_owner"
PLANS = [PLAN_FLEET, PLAN_SITE_OWNER]

# Defaults from the reference My Fleet token; user-editable via the options flow.
DEFAULT_MONTHLY_BUDGET = 2000
DEFAULT_CALLS_PER_MINUTE = 10
DEFAULT_SAFETY_FACTOR = 0.7

# Adaptive scheduler bounds (see prd/02-api-and-rate-limiting.md).
# One poll cycle issues 3 calls: overview + power + alerts. The device inventory
# is fetched once at setup (rarely changes), not per cycle.
CREDITS_PER_CYCLE = 3
MIN_INTERVAL = timedelta(minutes=1)
MAX_INTERVAL = timedelta(hours=6)
NIGHT_FACTOR = 3.0

# Lifetime / this-year / this-month energy totals (and the environmental
# benefits) come from /energy and /environmental-benefits, separate from the
# per-cycle overview call. These change slowly, so we refresh them at most this
# often (and skip at night, when nothing is produced), caching the last values
# between polls. Per refresh: one TOTAL call (lifetime) + one MONTH call
# (year-to-date + month-to-date) + one environmental-benefits call.
ENERGY_REFRESH_INTERVAL = timedelta(minutes=60)
ACCOUNT_BALANCE_REFRESH_INTERVAL = timedelta(minutes=60)
INVENTORY_REFRESH_INTERVAL = timedelta(hours=24)

# 429 backoff: exponential from 1 min, capped at 1 hour.
BACKOFF_BASE = timedelta(minutes=1)
BACKOFF_CAP = timedelta(hours=1)

# Persisted credit ledger (helpers.storage).
STORAGE_VERSION = 1
LEDGER_STORAGE_KEY = "ledger"

# Repair issue raised when projected month-end spend exceeds the budget.
ISSUE_OVER_BUDGET = "over_budget"

# EV charger device type (from the /devices inventory and telemetry endpoint).
EV_CHARGER_TYPE = "EV_CHARGER"

# Per-EV-charger power (W) + energy (Wh) telemetry. Fetched every cycle like
# storage telemetry (minute-to-minute), gated on charger presence so PV-only
# sites never spend a credit here. Per charger per cycle: one QUARTER_HOUR call
# (power + energy in the same response).
EV_CHARGER_TELEMETRY_INTERVAL = timedelta(minutes=1)

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR]
