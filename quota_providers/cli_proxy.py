from __future__ import annotations

import json
import urllib.request
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import quote, urlsplit

from .base import QuotaAccount, QuotaResult, QuotaWindow, build_unavailable, urlopen_no_redirect

# Set only while manual_refresh() runs its sweep, so a scheduled sweep never reuses it.
_refreshed: dict[str, Any] = {}

_TIMEOUT_S = 5
# The broker's refresh polls every account upstream and gives up after 12 s.
_REFRESH_TIMEOUT_S = 15
_MAX_BYTES = 2 * 1024 * 1024
_MAX_AGE_S = 300
_MAX_ACCOUNTS = 32

FAMILIES = {
    "proxy-claude": "claude",
    "proxy-codex": "codex",
}


def _config() -> dict[str, Any]:
    try:
        from hermes_cli.config import load_config_readonly

        config = load_config_readonly() or {}
    except Exception:  # noqa: BLE001
        return {}
    return config if isinstance(config, dict) else {}


def _usage_url(config: dict[str, Any], field: str = "path") -> Optional[str]:
    section = config.get("proxy_usage")
    url = section.get("url") if isinstance(section, dict) else None
    if not isinstance(url, str):
        return None
    parts = urlsplit(url.strip())
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
        return None
    if parts.query or parts.fragment or parts.path not in {"", "/"}:
        return None
    path = section.get(field)
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    return url.strip().rstrip("/") + path


def _usage_key() -> Optional[str]:
    try:
        from hermes_cli.config import get_env_value_prefer_dotenv

        key = get_env_value_prefer_dotenv("CLIPROXY_USAGE_KEY")
    except Exception:  # noqa: BLE001
        return None
    return key.strip() if isinstance(key, str) and key.strip() else None


def _account_names(config: dict[str, Any]) -> dict[str, str]:
    plugins = config.get("plugins")
    entries = plugins.get("entries") if isinstance(plugins, dict) else None
    entry = entries.get("quota") if isinstance(entries, dict) else None
    settings = entry.get("settings") if isinstance(entry, dict) else None
    names = settings.get("accountNames") if isinstance(settings, dict) else None
    if not isinstance(names, dict):
        return {}
    return {
        str(key).strip().lower(): value.strip()[:64]
        for key, value in names.items()
        if len(str(key).strip()) >= 6 and isinstance(value, str) and value.strip()
    }


def _read_usage(url: str, timeout: float = _TIMEOUT_S) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    key = _usage_key()
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"} if key else {})
    try:
        with urlopen_no_redirect(request, timeout=timeout) as response:
            raw = response.read(_MAX_BYTES + 1)
    except Exception:  # noqa: BLE001
        return None, "proxy-unreachable"
    if len(raw) > _MAX_BYTES:
        return None, "bad-json"
    try:
        payload = json.loads(raw)
    except ValueError:
        return None, "bad-json"
    if not isinstance(payload, dict) or payload.get("schema") != 1:
        return None, "bad-json"
    try:
        stamp = datetime.fromisoformat(str(payload.get("fetched_at")))
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
    except (TypeError, ValueError):
        return None, "stale-data"
    if not 0 <= age <= _MAX_AGE_S:
        return None, "stale-data"
    return payload, None


def _windows(raw: Any) -> list[QuotaWindow]:
    out = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        used = item.get("used_percent")
        if isinstance(used, bool) or not isinstance(used, (int, float)) or not 0 <= used <= 100:
            continue
        reset = item.get("resets_at")
        scope = item.get("scope")
        out.append(QuotaWindow(
            label=str(item.get("label") or "Quota"),
            used_percent=float(used),
            reset_at=reset if isinstance(reset, str) and reset else None,
            scope=scope if isinstance(scope, str) and scope else None,
        ))
    return out


def _account(entry: dict[str, Any], names: dict[str, str]) -> Optional[QuotaAccount]:
    account_id = entry.get("id")
    if not isinstance(account_id, str) or not account_id.strip():
        return None
    account_id = account_id.strip().lower()
    email = entry.get("email")
    keys = [account_id] + ([email.strip().lower()] if isinstance(email, str) and email.strip() else [])
    label = next((name for key, name in names.items() if any(k.startswith(key) for k in keys)), None)
    payload_label = entry.get("label")
    label = label or (payload_label.strip()[:64] if isinstance(payload_label, str) and payload_label.strip() else None)
    label = label or account_id[:6]
    state = entry.get("state") if isinstance(entry.get("state"), str) else None
    # A quota drain ends at the reset and still serves as a last resort, so it must not count as a manual one.
    if state == "draining" and entry.get("auto_draining") is True:
        state = "auto_draining"
    meta = {"state": state, "enabled": entry.get("enabled") if isinstance(entry.get("enabled"), bool) else None,
            "email": email.strip().lower() if isinstance(email, str) and email.strip() else None}
    if state == "disabled":
        windows = _windows(entry.get("windows"))
        return QuotaAccount(id=account_id, label=label, windows=windows,
                            unavailable_reason=None if windows else "disabled", **meta)
    if state == "reauth_required":
        return QuotaAccount(id=account_id, label=label, windows=_windows(entry.get("windows")),
                            unavailable_reason="reauth-required", **meta)
    if state == "unavailable":
        reason = entry.get("reason")
        return QuotaAccount(id=account_id, label=label, unavailable_reason="proxy-unavailable",
                            details=[reason[:120]] if isinstance(reason, str) and reason else [], **meta)
    windows = _windows(entry.get("windows"))
    if not windows:
        return QuotaAccount(id=account_id, label=label, unavailable_reason="no-data", **meta)
    return QuotaAccount(id=account_id, label=label, windows=windows, **meta)


def fetch_cli_proxy(provider_id: str) -> QuotaResult:
    config = _config()
    url = _usage_url(config)
    if not url:
        return build_unavailable(provider_id, "no-credentials")
    payload, reason = _refreshed.get("payload"), None
    if payload is None:
        payload, reason = _read_usage(url)
    if payload is None:
        return build_unavailable(provider_id, reason or "no-data", accounts_unknown=True)
    providers = payload.get("providers")
    group = providers.get(FAMILIES[provider_id]) if isinstance(providers, dict) else None
    entries = group.get("accounts") if isinstance(group, dict) else None
    if not isinstance(entries, list) or not entries:
        return build_unavailable(provider_id, "no-credentials")
    names = _account_names(config)
    accounts = [a for a in (_account(e, names) for e in entries[:_MAX_ACCOUNTS] if isinstance(e, dict)) if a]
    if not accounts:
        return build_unavailable(provider_id, "no-data")
    if _refreshed.get("reason"):
        for account in accounts:
            account.details.append(f"manual refresh failed ({_refreshed['reason']}), showing the last snapshot")
    result = build_unavailable(provider_id, "no-credentials")
    result.accounts = accounts
    return result


def manual_refresh(sweep):
    """Run ``sweep`` after asking the proxy for a new snapshot at proxy_usage.refresh_path.

    A failed refresh falls back to the normal read of the proxy's last snapshot.
    """
    url = _usage_url(_config(), "refresh_path")
    if url:
        payload, reason = _read_usage(url, _REFRESH_TIMEOUT_S)
        _refreshed.update(payload=payload, reason=reason)
    try:
        return sweep()
    finally:
        _refreshed.clear()


from .registry import register as _register  # noqa: E402

for _provider_id in FAMILIES:
    _register(_provider_id)(lambda _pid=_provider_id: fetch_cli_proxy(_pid))


def _request(method: str, url: str, body: Optional[dict[str, Any]] = None) -> Any:
    key = _usage_key()
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    data = json.dumps(body).encode() if body is not None else None
    if data:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urlopen_no_redirect(request, timeout=_TIMEOUT_S) as response:
        return json.loads(response.read(_MAX_BYTES))


def patch_account(account_id: str, name: Optional[str] = None, enabled: Optional[bool] = None,
                  draining: Optional[bool] = None) -> Any:
    url = _usage_url(_config(), "accounts_path")
    if not url:
        raise ValueError("proxy_usage.url or proxy_usage.accounts_path is not configured")
    # The cache lowercases ids; the broker's own id is the one to PATCH.
    listed = _request("GET", url).get("accounts") or []
    real = next((a["id"] for a in listed if str(a.get("id", "")).lower() == account_id.lower()), None)
    if real is None:
        raise ValueError("unknown account")
    body = {k: v for k, v in (("name", name), ("enabled", enabled), ("draining", draining)) if v is not None}
    return _request("PATCH", f"{url}/{quote(real, safe='')}", body)


def login(provider_id: str, stage: Optional[str] = None, callback_url: Optional[str] = None) -> Any:
    """Start a browser login for ``provider_id``, or finish ``stage`` with the pasted callback URL.

    The broker replaces the account that needs reauthorization when the same login comes back.
    """
    url = _usage_url(_config(), "accounts_path")
    if not url:
        raise ValueError("proxy_usage.url or proxy_usage.accounts_path is not configured")
    if provider_id not in FAMILIES:
        raise ValueError("unknown provider")
    if stage is None:
        return _request("POST", f"{url}/login", {"family": FAMILIES[provider_id]})
    return _request("POST", f"{url}/login/{quote(stage, safe='')}/callback", {"callback_url": callback_url or ""})
