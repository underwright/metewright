# Reset-time extraction

`metewright.reset_times.extract_reset_at(text, now=None)` is the shared library for extracting future quota reset timestamps from provider error text, HTTP 429 bodies/header text, and CLI usage screens.

The implementation ports and extends the reset parsing portion of Underwright's `provider-health.ts` rather than introducing a conflicting parser. It supports:

- machine-readable `reset_at` / `resets_at` / `resetAt` fields;
- ISO-8601 timestamps in reset context;
- Unix epoch rate-limit reset fields;
- HTTP IMF dates;
- numeric `Retry-After` seconds;
- relative reset text such as `resets in 2 hours` and `resets in 3h 12m`;
- clock-time reset text with IANA zones or UTC/GMT/US zone abbreviations;
- explicit tomorrow and month/date clock forms.

A successful extraction returns only structured metadata:

```json
{
  "reset_at": "2026-12-03T13:50:00Z",
  "confidence": "medium",
  "provenance": {
    "kind": "inferred",
    "source": "reset-text-extractor/v1",
    "detail": "parsed-from-error:clock-reset"
  }
}
```

The provenance is deliberately distinct from official API data: even a high-confidence machine timestamp is labeled as parsed-from-error inference. Raw provider text is never copied into the extraction result. Unparseable, vague, malformed, unrelated, or past input returns `None`; the library does not guess.

Probe failure observations use this library when provider detail contains reset evidence. The observation's `facts.reset_at` remains `null` when extraction fails. When extraction succeeds, `facts.reset_at_extraction` carries the confidence and parser provenance.

The sanitized corpus in [`examples/reset-times/corpus.json`](../examples/reset-times/corpus.json) covers twelve real-world provider error/CLI output shapes. Validate positive extraction, null-on-unknown behavior, provenance, and observation integration with:

```bash
python scripts/validate_reset_times.py
```
