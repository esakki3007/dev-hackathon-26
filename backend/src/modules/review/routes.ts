import { FastifyInstance } from 'fastify';
import { db, sql } from '../../plugins/database.js';

export async function reviewRoutes(app: FastifyInstance) {
  app.get<{ Params: { caseId: string } }>('/api/cases/:caseId/review', async (req, reply) => {
    const c = await db().request().input('id', sql.UniqueIdentifier, req.params.caseId).query(`SELECT CaseId as caseId,CaseName as caseName,Product as product,Status as status FROM Cases WHERE CaseId=@id`);
    if (!c.recordset[0]) return reply.code(404).send({ success: false, message: 'Case not found' });
    const exceptions = await db().request().input('id', sql.UniqueIdentifier, req.params.caseId).query(`SELECT ExceptionId as exceptionId,Title as title,Severity as severity,Description as description,Status as status FROM Exceptions WHERE CaseId=@id ORDER BY CreatedAt DESC`);
    const validation = await db().request().input('id', sql.UniqueIdentifier, req.params.caseId).query(`SELECT TOP 1 Status as validationStatus,ExecutionMode as executionMode FROM ValidationRuns WHERE CaseId=@id ORDER BY CreatedAt DESC`);
    return { success: true, data: { ...c.recordset[0], validation: validation.recordset[0] || null, exceptions: exceptions.recordset, proposedConfiguration: null, note: 'Proposed plan configuration will be populated after Python extraction and deterministic rule evaluation.' } };
  });
  const decision = async (req: any, reply: any, action: 'APPROVED' | 'REJECTED') => {
    const caseId = req.params.caseId;
    const body = req.body || {};
    const c = await db().request().input('id', sql.UniqueIdentifier, caseId).query(`SELECT CaseId FROM Cases WHERE CaseId=@id`);
    if (!c.recordset[0]) return reply.code(404).send({ success: false, message: 'Case not found' });
    const tx = new sql.Transaction(db()); await tx.begin();
    try {
      await new sql.Request(tx).input('caseId', sql.UniqueIdentifier, caseId).input('action', sql.VarChar(20), action).input('comment', sql.NVarChar(1000), body.comment || null).input('actor', sql.NVarChar(200), body.actor || 'local-user').query(`INSERT INTO ReviewActions(CaseId,Action,Comment,Actor) VALUES(@caseId,@action,@comment,@actor)`);
      await new sql.Request(tx).input('caseId', sql.UniqueIdentifier, caseId).input('status', sql.VarChar(40), action).query(`UPDATE Cases SET Status=@status,UpdatedAt=SYSUTCDATETIME() WHERE CaseId=@caseId`);
      await new sql.Request(tx).input('caseId', sql.UniqueIdentifier, caseId).input('event', sql.NVarChar(100), action).input('details', sql.NVarChar(sql.MAX), JSON.stringify({ comment: body.comment || null, actor: body.actor || 'local-user' })).query(`INSERT INTO AuditLogs(CaseId,EventType,Details) VALUES(@caseId,@event,@details)`);
      await tx.commit();
      return { success: true, data: { caseId, status: action } };
    } catch (e) { await tx.rollback(); throw e; }
  };
  app.post<{ Params: { caseId: string } }>('/api/cases/:caseId/approve', (req, reply) => decision(req, reply, 'APPROVED'));
  app.post<{ Params: { caseId: string } }>('/api/cases/:caseId/reject', (req, reply) => decision(req, reply, 'REJECTED'));
}
