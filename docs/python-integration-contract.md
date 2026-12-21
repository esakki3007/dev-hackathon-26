# Python extraction service integration contract

Python extraction is intentionally not included in this ZIP. The Fastify validation endpoint currently records `ExecutionMode = DEMO_STUB` and returns placeholder `PENDING` results for AI extraction, Phoenix/Zeus comparison and state-specific validation.

## Suggested integration
1. Angular uploads files to Fastify.
2. Fastify stores each file in Azure Blob Storage and metadata in `CaseDocuments`.
3. Fastify calls Python with `caseId` and the list of blob names (or short-lived read-only SAS URLs generated server-side).
4. Python reads the files, extracts structured information and returns JSON. Do not send storage account keys to Python or Angular.
5. Fastify validates the response against a versioned JSON schema, persists extracted fields/results, runs deterministic business rules, and writes `ValidationResults` and `Exceptions`.
6. Angular polls or refreshes `GET /api/cases/:caseId/validation` and `GET /api/cases/:caseId/review`.

## Example request from Fastify to Python
```json
{
  "caseId": "<case-guid>",
  "product": "VISION",
  "documents": [
    { "category": "caseProfile", "blobName": "<case-guid>/caseProfile/<id>.pdf" },
    { "category": "soldQuote", "blobName": "<case-guid>/soldQuote/<id>.pdf" },
    { "category": "employeeCensus", "blobName": "<case-guid>/employeeCensus/<id>.xlsx" }
  ]
}
```

## Example Python response
```json
{
  "caseId": "<case-guid>",
  "extractionStatus": "COMPLETED",
  "extractedData": {
    "effectiveDate": null,
    "visionNetwork": null,
    "benefits": [],
    "employeeStates": []
  },
  "warnings": [],
  "requiresHumanReview": true
}
```

The example is a contract illustration only; actual fields must be agreed from your source documents, workbook data dictionary and SOP. The model must not invent missing plan values. Exact Phoenix/Zeus and state-rule checks should be deterministic backend logic.
