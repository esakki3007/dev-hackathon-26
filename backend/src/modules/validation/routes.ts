import { FastifyInstance } from 'fastify';
import { randomUUID } from 'node:crypto';
import { db, sql } from '../../plugins/database.js';
import { screeningService } from '../../services/screening.service.js';

export async function validationRoutes(app: FastifyInstance) {
  app.post<{ Params: { caseId: string } }>('/api/cases/:caseId/validate', async (req, reply) => {
    const caseId = req.params.caseId;
    const caseRow = await db().request().input('id', sql.UniqueIdentifier, caseId).query(`SELECT CaseId,Status FROM Cases WHERE CaseId=@id`);
    if (!caseRow.recordset[0]) return reply.code(404).send({ success: false, message: 'Case not found' });
    const docs = await db().request().input('id', sql.UniqueIdentifier, caseId).query(`SELECT Category FROM CaseDocuments WHERE CaseId=@id`);
    const categories = new Set(docs.recordset.map((x: any) => x.Category));
    const required = ['caseProfile', 'soldQuote', 'employeeCensus'];
    const missing = required.filter(x => !categories.has(x));
    const runId = randomUUID();
    const status = missing.length ? 'BLOCKED' : 'REVIEW_REQUIRED';
    const tx = new sql.Transaction(db()); await tx.begin();
    try {
      // await new sql.Request(tx).input('id', sql.UniqueIdentifier, runId).input('caseId', sql.UniqueIdentifier, caseId).input('status', sql.VarChar(30), status).input('mode', sql.VarChar(30), 'DEMO_STUB').query(`INSERT INTO ValidationRuns(ValidationRunId,CaseId,Status,ExecutionMode) VALUES(@id,@caseId,@status,@mode)`);
      // const results = [
      //   { rule: 'DOC-001', title: 'Required documents present', result: missing.length ? 'FAIL' : 'PASS', detail: missing.length ? `Missing: ${missing.join(', ')}` : 'Required upload categories are present.' },
      //   { rule: 'AI-001', title: 'Sold plan extraction', result: 'PENDING', detail: 'Awaiting Python extraction service integration.' },
      //   { rule: 'CFG-001', title: 'Phoenix / Zeus configuration comparison', result: 'PENDING', detail: 'Awaiting structured extraction and reference configuration.' },
      //   { rule: 'STATE-001', title: 'State-specific requirements', result: 'PENDING', detail: 'Awaiting census extraction and applicable state rules.' }
      // ];
      // for (const item of results) await new sql.Request(tx).input('run', sql.UniqueIdentifier, runId).input('rule', sql.VarChar(50), item.rule).input('title', sql.NVarChar(200), item.title).input('result', sql.VarChar(20), item.result).input('detail', sql.NVarChar(sql.MAX), item.detail).query(`INSERT INTO ValidationResults(ValidationRunId,RuleCode,Title,Result,Details) VALUES(@run,@rule,@title,@result,@detail)`);
      // if (missing.length) for (const item of missing) await new sql.Request(tx).input('caseId', sql.UniqueIdentifier, caseId).input('run', sql.UniqueIdentifier, runId).input('title', sql.NVarChar(200), 'Required document missing').input('severity', sql.VarChar(20), 'BLOCKER').input('description', sql.NVarChar(sql.MAX), `Upload the required ${item} document.`).query(`INSERT INTO Exceptions(CaseId,ValidationRunId,Title,Severity,Description,Status) VALUES(@caseId,@run,@title,@severity,@description,'OPEN')`);
      // await new sql.Request(tx).input('caseId', sql.UniqueIdentifier, caseId).input('status', sql.VarChar(40), status).query(`UPDATE Cases SET Status=@status,UpdatedAt=SYSUTCDATETIME() WHERE CaseId=@caseId`);
      // await new sql.Request(tx).input('caseId', sql.UniqueIdentifier, caseId).input('event', sql.NVarChar(100), 'VALIDATION_STARTED').input('details', sql.NVarChar(sql.MAX), JSON.stringify({ runId, executionMode: 'DEMO_STUB' })).query(`INSERT INTO AuditLogs(CaseId,EventType,Details) VALUES(@caseId,@event,@details)`);
      // await tx.commit();
      const result: any = await screeningService.validateCase(caseId);
      if (result) {
        return { success: true, data: { validationRunId: result?.validationRunId, status: result.status, executionMode: result.executionMode, message: 'Demo validation completed. Document extraction and business-rule checks are completed by our AI agent.' } };
      }
    } catch (e) { await tx.rollback(); throw e; }
  });

  app.get<{ Params: { caseId: string } }>('/api/cases/:caseId/validation', async (req) => {
    const run = await db().request().input('id', sql.UniqueIdentifier, req.params.caseId).query(`SELECT TOP 1 ValidationRunId as validationRunId,Status as status,ExecutionMode as executionMode,CreatedAt as createdAt FROM ValidationRuns WHERE CaseId=@id ORDER BY CreatedAt DESC`);
    if (!run.recordset[0]) return { success: true, data: null };
    const results = await db().request().input('run', sql.UniqueIdentifier, run.recordset[0].validationRunId).query(`SELECT RuleCode as ruleCode,Title as title,Result as result,Details as details FROM ValidationResults WHERE ValidationRunId=@run ORDER BY ValidationResultId`);
    const exceptions = await db().request().input('id', sql.UniqueIdentifier, req.params.caseId).query(`SELECT ExceptionId as exceptionId,Title as title,Severity as severity,Description as description,Status as status FROM Exceptions WHERE CaseId=@id ORDER BY CreatedAt DESC`);
    return { success: true, data: { ...run.recordset[0], results: results.recordset, exceptions: exceptions.recordset } };
  });
}
