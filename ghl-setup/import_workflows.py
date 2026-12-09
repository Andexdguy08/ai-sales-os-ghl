"""Import the AI OS workflows into the TEST sub-account via the Workflows API (private beta).
Steps per workflow: resolve trigger type from step-types -> validate -> create (draft). Publish only with --publish.
Trigger filters (which form / pipeline / tag) are NOT set via API here (their shape varies per trigger); the build sheet
lists them, and the script prints them as a to-do. If the API is not enabled (403), it says so and points to BUILD-SHEET.md.

Usage:
  OS_PUBLIC_URL=https://xxx.trycloudflare.com OS_WEBHOOK_SECRET=... python3 ghl-setup/import_workflows.py [--dry-run] [--publish]
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from ghl import GHL, GHLError  # noqa: E402
from workflows import TRIGGERS, WORKFLOWS, definition  # noqa: E402

OUT = Path(__file__).parent / "out"; OUT.mkdir(exist_ok=True)
dry, publish = "--dry-run" in sys.argv, "--publish" in sys.argv
base = os.environ.get("OS_PUBLIC_URL", "https://REPLACE-WITH-TUNNEL-URL")
secret = os.environ.get("OS_WEBHOOK_SECRET", "REPLACE-WITH-SECRET")
g = GHL()
V = "v3"

try:
    st = g.get("/workflows/step-types", params={"locationId": g.loc}, version=V)
except GHLError as e:
    if "WORKFLOW_API_NOT_ENABLED" in e.body or e.status == 403:
        print("Workflows API is NOT enabled for this sub-account (private beta). Use ghl-setup/BUILD-SHEET.md instead.")
        sys.exit(2)
    raise
(OUT / "step-types.json").write_text(json.dumps(st, indent=1))
blob = json.dumps(st).lower()


def resolve(logical):
    for cand in TRIGGERS[logical][1]:
        if f'"{cand}"' in blob:
            return cand
    return None


report = []
for wf in WORKFLOWS:
    t = resolve(wf["trigger"]) or (resolve(wf["alt_trigger"]) if wf.get("alt_trigger") else None)
    if not t:
        report.append({"workflow": wf["name"], "result": "trigger type not found in step-types; build by hand", "candidates": TRIGGERS[wf["trigger"]][1]})
        continue
    d = definition(wf, t, base, secret)
    try:
        v = g.post("/workflows/definition/validate", d, params={"locationId": g.loc}, version=V)
    except GHLError as e:
        report.append({"workflow": wf["name"], "result": f"validate failed {e.status}", "error": e.body[:500]}); continue
    if dry:
        report.append({"workflow": wf["name"], "result": "validated (dry run)", "validation": v}); continue
    try:
        c = g.post("/workflows/", d, params={"locationId": g.loc}, version=V)
        wid = c.get("id") or c.get("workflowId") or (c.get("workflow") or {}).get("id")
        r = {"workflow": wf["name"], "result": "created (draft)", "id": wid, "warnings": c.get("warnings")}
        if publish and wid:
            g.put(f"/workflows/{wid}/status", {"status": "published"}, params={"locationId": g.loc}, version=V)
            r["result"] = "created + published"
        r["todo_in_builder"] = TRIGGERS[wf["trigger"]][2]
        report.append(r)
    except GHLError as e:
        report.append({"workflow": wf["name"], "result": f"create failed {e.status}", "error": e.body[:500]})

(OUT / "import-report.json").write_text(json.dumps(report, indent=1))
for r in report:
    print(f"- {r['workflow']}: {r['result']}" + (f" | to-do: {r['todo_in_builder']}" if r.get("todo_in_builder") else "") + (f" | {r.get('error', '')[:200]}" if r.get("error") else ""))
print("API calls:", g.calls, "| report:", OUT / "import-report.json")
