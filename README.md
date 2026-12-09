# AI Sales OS for GoHighLevel (demo build)

An AI sales operations system I built as a fast-track demo: it scores sales conversations against a rubric with quoted evidence, grades and routes applications, attributes revenue without double counting, and runs a compliance-checked AI phone setter. The theme throughout is **evaluation you can audit**: every score cites its evidence, every decision is recorded with the candidates it considered, and every page says whether its data is live, sandbox, simulated or mocked.

One app, four modules, one shared event log:

1. **Closer intelligence and QC**: scores closer conversations with quoted evidence, finds overdue follow-ups, drafts replies that a human approves.
2. **Application grading, allocation and calendars**: grades applications, picks the best eligible closer, books a slot atomically.
3. **Revenue and metrics**: dispositions, payments, attribution, show rate, reconciliation, CSV.
4. **AI phone setter**: campaign engine with compliance rules on a simulated dialler, plus a live browser conversation with the voice agent.

What is real and what is not: [docs/STATUS.md](docs/STATUS.md). Every page carries a LIVE, SANDBOX, SIMULATED or MOCKED badge.

## Run it

```bash
make venv        # once: virtualenv with pytest (FastAPI, uvicorn, Jinja2, PyYAML, httpx, cryptography come from the system)
make demo        # WIPES the database, loads the deterministic seed, starts http://127.0.0.1:8091
make run         # starts the app and keeps the current data
make test        # 140 tests, always mocked/simulated, never touches a real API
```

`make demo` deletes the event log. Once real GHL events are arriving, use `make run`. The Settings page refuses to reset while real events are in the log.

With no credentials the app runs fully mocked and simulated. Credentials are read from files or the environment only: see [.env.example](.env.example).

## Where things are

| Path | What |
|---|---|
| `app/main.py` | Pages, JSON API, SSE stream |
| `app/webhooks.py` | `/webhooks/ghl` and `/webhooks/ghl/workflow` |
| `app/events.py` | Append-only event store, idempotent ingestion, replay |
| `app/modules/qc.py` | Module 1 |
| `app/modules/grading.py`, `allocation.py`, `calendar.py` | Module 2 |
| `app/modules/revenue.py` | Module 3 |
| `app/modules/dialer.py` | Module 4 |
| `app/adapters/` | GHL (mock, live), LLM (rules, Gemini), voice (simulator, ElevenLabs, Retell) |
| `app/scenarios.py` | Demo scenarios A to E |
| `app/seed.py` | Deterministic demo data |
| `config/*.yaml` | Business rules: rubric, grading, allocation, dispositions, attribution, dialler |
| `tests/` | pytest suite |
| `docs/` | [STATUS](docs/STATUS.md), [API](docs/API.md), [DEMO-WALKTHROUGH](docs/DEMO-WALKTHROUGH.md) |
| `ghl-setup/` | GHL provisioning and workflow import scripts |

## Safety rules built in

- Campaign dialling is simulated. The real outbound adapter can dial `TEST_CALL_NUMBER` only.
- Simulated contacts use fictional 555-01xx numbers.
- No message is sent without a human approval. Live sending is off unless `ALLOW_LIVE_SEND=1`.
- Seeded and simulated records are never written to a real GHL account.
- Secrets are never stored, logged or rendered. The webhook secret is stripped from every stored body.
- The dashboard has no login, so anything arriving through a tunnel can only reach the webhook receivers.

## License

MIT. See [LICENSE](LICENSE). Built by Anderson Ntuk.
