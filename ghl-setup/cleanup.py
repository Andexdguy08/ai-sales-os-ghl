"""Delete every contact tagged 'ai-os-mock' in the TEST sub-account (mock data cleanup). Asks for confirmation unless --yes."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent))
from ghl import GHL  # noqa: E402
g = GHL()
ids, page = [], 1
while True:
    r = g.post("/contacts/search", {"locationId": g.loc, "page": page, "pageLimit": 100,
                                     "filters": [{"field": "tags", "operator": "contains", "value": "ai-os-mock"}]})
    batch = [c["id"] for c in r.get("contacts", [])]
    ids += batch
    if len(batch) < 100: break
    page += 1
print(f"{len(ids)} mock contacts found")
if ids and ("--yes" in sys.argv or input("delete them? type yes: ") == "yes"):
    for i in ids: g.delete(f"/contacts/{i}")
    print("deleted", len(ids))
