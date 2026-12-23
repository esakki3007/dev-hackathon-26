# Local document validation demo

A one-page browser demo of the Vision plan build validation. Upload a Case Profile PDF (and, for
a full validation, the other case documents), click **Validate Document**, and see the result.

This folder is separate from the main application. It changes no project file. It imports the
existing engine and runs it as it is:

- Python extraction (`app.extraction`)
- one Azure AI Foundry GPT-5.4 call with evidence, then grounding (`app.agent`)
- pre-checks PRE-01..18 and the 14 Vision rules VIS-R01..R14 (`app.validation`)
- the existing BuildOutput JSON

Nothing is read from or written to Azure SQL or Azure Blob. The uploaded files are held in memory
for the request only. The model key stays on the server (read from the project `.env`); the
browser never calls Azure.

## Files

| File | What it is |
|---|---|
| `document_validation_demo.html` | The page (HTML, CSS and JavaScript in one file) |
| `server.py` | Small FastAPI demo backend: serves the page and `POST /api/validate` |
| `ui_check.py` | Optional browser test of the page against a running server |

## Start

From the project folder (where `.env` is). `AI_ENABLED=true` must be set in `.env`.

```
uv run --with python-multipart uvicorn server:app --app-dir local_demo --host 127.0.0.1 --port 8100
```

`--with python-multipart` loads the form-upload package for this run only. The project's
`pyproject.toml` and `uv.lock` are not changed.

Then open **http://127.0.0.1:8100/** in a browser. Opening `document_validation_demo.html`
straight from disk also works while the server runs.

Stop the server with Ctrl+C.

## Use

1. Choose the Case Profile PDF (required).
2. For a full validation, open **Add the other documents** and add:
   - the Sold Quote PDF
   - the Phoenix/Zeus pre-fill workbook (XLSX with `Phoenix_CPs`, `Phoenix_VISBEN`, `Zeus_Current`
     sheets) as Supporting Guidance
   - optional: the Employee Census (XLSX or CSV) and the case name
3. Click **Validate Document**. A run takes about 10 to 40 seconds.

Sample files: `local/mock_run/PB-001/inputs/` (`profile.pdf`, `quote.pdf`, `census.xlsx`,
`prefill_workbook.xlsx`). The reference mocks are also in `docs/reference/`.

## What you get

| Upload | Result |
|---|---|
| All required documents | **Full validation**: outcome, every rule with its explanation, proposed field changes, matching, extracted facts with quoted evidence, the full JSON |
| Case Profile PDF only | **Partial result**: the missing documents are named, facts extracted from the PDF are shown with evidence, no rules are run and no outcome is given |
| A file that cannot be read | **Document extraction failure** with the file name |
| `AI_ENABLED=false` or a model error | **AI model error** with the reason |

The demo never reports success unless the engine completed the validation.

## API

`POST /api/validate` (multipart/form-data)

| Field | Required | Type |
|---|---|---|
| `case_profile` | yes | PDF |
| `sold_quote` | no | PDF |
| `census` | no | XLSX or CSV |
| `supporting` | no, up to 5 | PDF, DOCX or XLSX |
| `case_name` | no | text |

Checks: file type by extension, PDF signature, size up to `MAX_DOCUMENT_MB` (default 20 MB).
Errors: 415 wrong type, 413 too large, 400 empty file, 422 missing Case Profile, 429 busy
(two validations at once).

Response: `mode` (FULL, PARTIAL, FAILED or ERROR), `status`, `files` (with the extraction summary),
`missing_documents`, `output` (the BuildOutput JSON), `partial` (facts when documents are missing),
`error`, `notes`.

`GET /api/config` returns the model name, the size limit and whether AI is on. No secrets.

## Browser test (optional)

With the server running:

```
uv run --with playwright python local_demo/ui_check.py
```

It uses the installed Google Chrome and checks: no file, wrong file type, a single PDF (partial
result) and the full PB-001 set (completed). Screenshots go to `local/demo_ui/`.

## Limitations

- Product is fixed to VISION for the demo.
- The rules need the Phoenix/Zeus pre-fill workbook. Without it there is no full validation.
- A PDF that starts like a PDF but is corrupt ends as a technical error (`PdfiumError`) instead
  of the PRE-08 pre-check failure. This comes from the existing engine's page-rendering fallback;
  the demo labels it "Document extraction failure".
- Local use only: the server listens on 127.0.0.1 and has no login.
