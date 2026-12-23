# Plan Build Agent – E2E starter

Angular + Fastify + Azure Blob Storage + Azure SQL +  Python 

## What is included
- Angular single-page workspace with Upload Case, Case Dashboard, Validation & Exceptions, and Review & Build screens.
- Upload UI follows the supplied screenshot: four document cards (Case Profile, Sold Quote, Employee Census, Supporting Guidance), drag/drop and browse, selected-file states.
- Fastify REST API for case upload/list/detail/documents, validation run/results, review and approval/rejection.
- Azure Blob Storage streaming uploads, case-wise blob paths.
- Azure SQL schema: Cases, CaseDocuments, ValidationRuns, ValidationResults, Exceptions, ReviewActions, AuditLogs.
- Validation endpoint is a clearly labelled demo/stub. It checks required document categories and creates illustrative results; it does NOT extract or understand documents.
- Python integration contract in `docs/python-integration-contract.md`.

## Prerequisites
- Node.js 20+ and npm
- Angular CLI (`npm install -g @angular/cli`)
- Azure Storage Account and container permissions
- Azure SQL logical server/database

## 1. Configure Azure SQL
Run `backend/src/database/schema.sql` against your Azure SQL database.

## 2. Configure backend
```bash
cd backend
cp .env.example .env
npm install
npm run dev
```
Set real values in `.env`. For local development SQL username/password is shown. For production, prefer Managed Identity. Blob supports connection string locally or Managed Identity in Azure.

## 3. Configure Angular
```bash
cd frontend
npm install
npm start
```
Open http://localhost:4200. Backend defaults to http://localhost:3000.

## Upload rules
- Case Profile: PDF or DOCX, required
- Sold Quote: PDF or DOCX, required
- Employee Census: XLSX, XLS or CSV, required
- Supporting Guidance: PDF, DOCX or XLSX, optional, multiple files
- Default maximum: 10 MB per file. Configure backend limits to match your needs.

## API summary
- `POST /api/cases` multipart: `caseName`, `product` (`VISION` or `DENTAL`), `caseProfile`, `soldQuote`, `employeeCensus`, optional repeated `supportingGuidance`
- `GET /api/cases`
- `GET /api/cases/:caseId`
- `GET /api/cases/:caseId/documents`
- `POST /api/cases/:caseId/validate`
- `GET /api/cases/:caseId/validation`
- `GET /api/cases/:caseId/review`
- `POST /api/cases/:caseId/approve`
- `POST /api/cases/:caseId/reject`

## Important implementation notes
- SQL transactions cannot include Blob Storage operations. The API uploads blobs first, writes metadata in a SQL transaction, and attempts compensating blob deletes if SQL fails. Production systems should add idempotency keys, retry/reconciliation and malware scanning.
- The demo validation endpoint only checks the required document categories and creates illustrative statuses. Replace the stub with a call to your Python extraction service and deterministic rule validation before using real cases.
- Do not expose storage connection strings or SQL credentials to Angular. Keep `.env` out of source control.

## Drop Tables

BEGIN TRANSACTION;

-- Child tables first
DELETE FROM dbo.Exceptions;
DELETE FROM dbo.ValidationResults;
DELETE FROM dbo.ReviewActions;

-- Validation runs
DELETE FROM dbo.ValidationRuns;

-- Other dependent tables
DELETE FROM dbo.CaseDocuments;
DELETE FROM dbo.AuditLogs;

-- Parent table last
DELETE FROM dbo.Cases;

COMMIT TRANSACTION;

