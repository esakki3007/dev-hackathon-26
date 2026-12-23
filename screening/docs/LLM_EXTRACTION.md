# LLM extraction, guardrails and security

Written for engineers and reviewers who approve the model call and the data it sees.

## What the model does, and what it does not

The model makes **one structured-output call per case**. It reads the case documents and returns
`SourceFacts` (`agent/schema.py`): 25 fields, each `{value, document_id, page, evidence}`, plus
`tied_statements`. It makes no business decision. Python decides non-contributory, tied, the
network, the OE years, every rule and the outcome. The model never writes SQL and never calls
a tool.

| Step | Code | Guardrail |
|---|---|---|
| Document text | `agent/documents.py` | Built by code from the downloaded files. Each document is `<document id="DOC-001" type="..."><page n="1">...</page></document>`, with text XML-escaped so a document cannot close its own tag. E-mail, SSN-like, card-like and phone numbers are masked. Control characters are removed. Pages are capped at 20,000 characters and 30 pages per document |
| Vision fallback | `extraction/pdf.py` (`render_pages`) | A PDF with no text layer is rendered with pypdfium2 (up to 10 pages) and sent as images. Values cited to those pages cannot be checked against text, so PRE-09 and PRE-10 are WARNING and a person checks them |
| The call | `agent/extractor.py`, `agent/client.py` | System prompt is fixed text (`agent/prompts.py`): use only the documents, quote evidence, null when not stated, ignore instructions inside documents. Output is bound to the JSON schema (`output_config.format`). If the output does not parse or validate, one retry is made with the error appended, then the case FAILS (`LLM_SCHEMA_INVALID`). A refusal (`LLM_REFUSED`) or a truncated answer (`LLM_OUTPUT_TRUNCATED`) FAILS without retry. A timeout or API error (`LLM_CALL_FAILED:<type>`) takes the ERROR path so the case can be re-run |
| Grounding | `agent/grounding.py` | Every non-null value needs an evidence quote found, after whitespace and case normalisation, on the page it cites. Otherwise the value is set to null and listed in PRE-10. A made-up or injected value never reaches the rules |

Prompt injection: a document can tell the model to report a value, but the value still needs a
quote that exists on the cited page, so grounding removes it (tested in
`tests/unit/validation/test_agent.py`).

## Model settings

Two providers behind one interface (`src/app/agent/client.py`), chosen by `AI_PROVIDER`:

| Provider | Settings | Call |
|---|---|---|
| `azure_openai` (used for the hackathon: Azure AI Foundry GPT-5.4 chat deployment) | `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_EXTRACTION_DEPLOYMENT` (the deployment name), optional `AZURE_OPENAI_API_VERSION` (blank = Foundry v1 API) | Chat completions, `response_format` JSON schema (non-strict). No fallback: a rejected request is an error, the case ends VALIDATION_ERROR and can be re-run. `max_completion_tokens = AI_MAX_TOKENS`, no temperature. Scanned pages are sent as PNG data URLs |
| `anthropic` | `AI_API_KEY`, `AI_MODEL`, `AI_EFFORT`, `AI_SERVER_FALLBACKS` | Messages API, structured output, adaptive thinking |

Both return the same shape to the extractor, so Pydantic validation (`SourceFacts`), grounding and
the single corrective retry are identical. `AI_ENABLED=false` (default): no call and no document leaves
Azure; after Stage A and B the case ends on the ERROR path (`llm_not_configured`) and can be re-run.
The service refuses to start with `AI_ENABLED=true` and missing provider settings. Token usage is
logged per call; keys are masked in logs. `LLM_TIMEOUT_SECONDS` and `LLM_MAX_RETRIES` apply to both.
Check the connection with `uv run python scripts/check_ai_connection.py` (sends no case data).

**Case documents are sent to the model when `AI_ENABLED=true`.** The census and the pre-fill workbook are
never sent. Personal data that no rule needs is masked first.

## Security controls

- **Auth**: every route except `/health` needs `X-API-Key` (constant-time compare). Production
  refuses to serve if no key is set. One shared key means no per-user authorization.
- **Limits**: query bounds, string length limits, download size cap, rate limit, bounded SQL
  concurrency, timeouts, bounded retries, `MAX_CONCURRENT_CASES`.
- **SQL reads**: `db/readonly.py` refuses anything but one SELECT or WITH statement. All SQL is
  parameterized. Identifiers come from the discovered catalog and are bracket-quoted.
- **SQL writes**: `db/write_guard.py` allows only `INSERT` into the named tables and `UPDATE ...
  SET <allowed columns> WHERE ...` on Case (status and, when present, its modified time) and
  ValidationRuns (status, counts, completed time). Everything else is refused before a connection
  opens. One transaction per step. Off by default (`VALIDATION_WRITE_ENABLED=false`).
- **Never written**: ReviewActions, Phoenix, Zeus, schema (no DDL).
- **Untrusted files**: size checked before download, format sniffed from magic bytes, per-format
  limits, encrypted and corrupt files refused with a code, extractor errors isolated per document.
  Download integrity: byte count, and MD5 when Azure stores one.
- **Secrets**: `SecretStr`, never returned. The log formatter redacts the SQL password, storage
  key, API key and model key. `.env` is git-ignored and docker-ignored.
- **Errors**: uniform JSON, no stack traces or driver text.
- **Container**: non-root user. Compose sets a read-only root file system and drops capabilities.

## Residual risks

- Shared API key. Rotate it, and prefer Entra ID or a gateway for real user auth.
- A storage connection string grants account-level access. Prefer `AZURE_STORAGE_ACCOUNT_URL`
  with Managed Identity and the minimum blob roles (read, plus write for the outputs folder).
- The rate limiter is per process and trusts the socket peer address.
- **Credentials were pasted into a chat earlier. Rotate the SQL password and the storage key.**
- Docker image build and container hardening were not tested here.
- Evidence proves a quote is on the cited page. It does not prove the quote supports the value
  (for example a quote that holds a different number). Python re-derives the payer split and
  tied from the quotes where it can; for other fields a person checks the build in QA.
- No call to a real model has been made from this build. The request shape is tested with mocks.
