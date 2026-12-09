"""Probe the TEST GHL sub-account: does the token work, which scopes/endpoints are usable, is the Workflows API (private beta) enabled?
READ-ONLY: only GET requests (plus POST /workflows/definition/validate with a harmless definition, which creates nothing).
Writes ghl-setup/out/probe.json. Never prints the token.
Usage: python3 ghl-setup/probe.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from ghl import GHL, GHLError  # noqa: E402

OUT = Path(__file__).parent / "out"; OUT.mkdir(exist_ok=True)
g = GHL()
L = g.loc
checks = [
    ("location", "GET", f"/locations/{L}", None, "2021-07-28"),
    ("custom_fields", "GET", f"/locations/{L}/customFields", None, "2021-07-28"),
    ("custom_values", "GET", f"/locations/{L}/customValues", None, "2021-07-28"),
    ("tags", "GET", f"/locations/{L}/tags", None, "2021-07-28"),
    ("users", "GET", "/users/", {"locationId": L}, "2021-07-28"),
    ("contacts", "GET", "/contacts/", {"locationId": L, "limit": 1}, "2021-07-28"),
    ("pipelines", "GET", "/opportunities/pipelines", {"locationId": L}, "2021-07-28"),
    ("calendars", "GET", "/calendars/", {"locationId": L}, "2021-04-15"),
    ("conversations", "GET", "/conversations/search", {"locationId": L, "limit": 1}, "2021-04-15"),
    ("forms", "GET", "/forms/", {"locationId": L}, "2021-07-28"),
    ("surveys", "GET", "/surveys/", {"locationId": L}, "2021-07-28"),
    ("payments_transactions", "GET", "/payments/transactions", {"altId": L, "altType": "location", "limit": 1}, "2021-07-28"),
    ("payments_orders", "GET", "/payments/orders", {"altId": L, "altType": "location", "limit": 1}, "2021-07-28"),
    ("invoices", "GET", "/invoices/", {"altId": L, "altType": "location", "limit": 1, "offset": 0}, "2021-07-28"),
    ("voice_ai_call_logs", "GET", "/voice-ai/dashboard/call-logs", {"locationId": L}, "2021-04-15"),
    ("workflows_list_v1", "GET", "/workflows/", {"locationId": L}, "2021-07-28"),
    ("workflows_step_types_v3", "GET", "/workflows/step-types", {"locationId": L}, "v3"),
]
res = {}
for name, m, p, params, ver in checks:
    try:
        r = g.request(m, p, params=params, version=ver)
        summary = {k: (len(v) if isinstance(v, list) else (v if isinstance(v, (int, str, bool)) else type(v).__name__)) for k, v in r.items()} if isinstance(r, dict) else type(r).__name__
        res[name] = {"ok": True, "summary": summary}
        if name in ("users", "calendars", "pipelines", "forms", "surveys", "custom_fields"):
            (OUT / f"{name}.json").write_text(json.dumps(r, indent=1))
        if name == "workflows_step_types_v3":
            (OUT / "step-types.json").write_text(json.dumps(r, indent=1))
    except GHLError as e:
        res[name] = {"ok": False, "status": e.status, "error": e.body[:300]}
    print(f"{name:26} {'OK ' if res[name]['ok'] else 'ERR'} {res[name].get('status', '')} {str(res[name].get('summary', res[name].get('error', '')))[:140]}")

wf_beta = res.get("workflows_step_types_v3", {})
res["_workflows_api_enabled"] = bool(wf_beta.get("ok"))
res["_workflows_api_note"] = ("enabled" if wf_beta.get("ok") else
                              ("NOT enabled for this sub-account (private beta)" if "WORKFLOW_API_NOT_ENABLED" in str(wf_beta.get("error", "")) else f"unknown: {wf_beta.get('status')} {wf_beta.get('error', '')[:120]}"))
(OUT / "probe.json").write_text(json.dumps(res, indent=1))
print("\nWorkflows API:", res["_workflows_api_note"], "| API calls:", g.calls, "| saved", OUT / "probe.json")
