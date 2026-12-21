import { FastifyInstance } from 'fastify';
import { randomUUID } from 'node:crypto';
import { db, sql } from '../../plugins/database.js';
import { container } from '../../plugins/blob-storage.js';
import { env } from '../../config/env.js';

const allowed: Record<string, string[]> = {
  caseProfile: ['.pdf', '.docx'],
  soldQuote: ['.pdf', '.docx'],
  employeeCensus: ['.xlsx', '.xls', '.csv'],
  supportingGuidance: ['.pdf', '.docx', '.xlsx', '.xls']
};

export async function caseRoutes(app: FastifyInstance) {
  app.post('/api/cases', async (request, reply) => {
    const caseId = randomUUID();
    const blobs: string[] = [];
    const docs: any[] = [];
    const fields: Record<string, string> = {};
    try {
      for await (const part of request.parts()) {
        if (part.type === 'field') { fields[part.fieldname] = String(part.value); continue; }
        const category = part.fieldname;
        if (!allowed[category]) throw new Error(`Unexpected document field: ${category}`);
        const ext = `.${(part.filename.split('.').pop() || '').toLowerCase()}`;
        if (!allowed[category].includes(ext)) throw new Error(`File type ${ext} is not allowed for ${category}`);
        const documentId = randomUUID();
        const blobName = `${caseId}/${category}/${documentId}${ext}`;
        const blob = container.getBlockBlobClient(blobName);
        await blob.uploadStream(part.file, 4 * 1024 * 1024, 4, { blobHTTPHeaders: { blobContentType: part.mimetype } });
        if (part.file.truncated) throw new Error(`${part.filename} exceeds the upload limit`);
        blobs.push(blobName);
        docs.push({ documentId, category, fileName: part.filename, contentType: part.mimetype, fileSize: part.file.bytesRead, blobName });
      }
      if (!fields.caseName?.trim()) throw new Error('Case name is required');
      if (!['VISION', 'DENTAL', 'ALL'].includes((fields.product || '').toUpperCase())) throw new Error('Product must be VISION or DENTAL');
      for (const required of ['caseProfile', 'soldQuote', 'employeeCensus']) {
        if (!docs.some(d => d.category === required)) throw new Error(`Required document missing: ${required}`);
      }
      const tx = new sql.Transaction(db()); await tx.begin();
      try {
        await new sql.Request(tx).input('id', sql.UniqueIdentifier, caseId).input('name', sql.NVarChar(200), fields.caseName).input('product', sql.VarChar(20), fields.product.toUpperCase()).query(`INSERT INTO Cases(CaseId, CaseName, Product, Status) VALUES(@id,@name,@product,'UPLOADED')`);
        for (const d of docs) {
          await new sql.Request(tx).input('id', sql.UniqueIdentifier, d.documentId).input('caseId', sql.UniqueIdentifier, caseId).input('category', sql.VarChar(40), d.category).input('name', sql.NVarChar(255), d.fileName).input('type', sql.NVarChar(150), d.contentType).input('size', sql.BigInt, d.fileSize).input('blob', sql.NVarChar(700), d.blobName).query(`INSERT INTO CaseDocuments(DocumentId,CaseId,Category,FileName,ContentType,FileSize,BlobName) VALUES(@id,@caseId,@category,@name,@type,@size,@blob)`);
        }
        await new sql.Request(tx).input('caseId', sql.UniqueIdentifier, caseId).input('event', sql.NVarChar(100), 'CASE_UPLOADED').input('details', sql.NVarChar(sql.MAX), JSON.stringify({ documentCount: docs.length })).query(`INSERT INTO AuditLogs(CaseId,EventType,Details) VALUES(@caseId,@event,@details)`);
        await tx.commit();
      } catch (e) { await tx.rollback(); throw e; }
      return reply.code(201).send({ success: true, data: { caseId, caseName: fields.caseName, product: fields.product.toUpperCase(), status: 'UPLOADED', documents: docs.map(({ documentId, category, fileName, fileSize }) => ({ documentId, category, fileName, fileSize })) } });
    } catch (e: any) {
      await Promise.allSettled(blobs.map(b => container.deleteBlob(b)));
      return reply.code(400).send({ success: false, message: e.message || 'Upload failed' });
    }
  });

  app.get('/api/cases', async () => {
    const r = await db().request().query(`SELECT c.CaseId as caseId,c.CaseName as caseName,c.Product as product,c.Status as status,c.CreatedAt as createdAt,COUNT(d.DocumentId) as documentCount FROM Cases c LEFT JOIN CaseDocuments d ON d.CaseId=c.CaseId GROUP BY c.CaseId,c.CaseName,c.Product,c.Status,c.CreatedAt ORDER BY c.CreatedAt DESC`);
    return { success: true, data: r.recordset };
  });
  app.get<{ Params: { caseId: string } }>('/api/cases/:caseId', async (req, reply) => {
    const r = await db().request().input('id', sql.UniqueIdentifier, req.params.caseId).query(`SELECT CaseId as caseId,CaseName as caseName,Product as product,Status as status,CreatedAt as createdAt FROM Cases WHERE CaseId=@id`);
    if (!r.recordset[0]) return reply.code(404).send({ success: false, message: 'Case not found' });
    return { success: true, data: r.recordset[0] };
  });
  app.get<{ Params: { caseId: string } }>('/api/cases/:caseId/documents', async (req) => {
    const r = await db().request().input('id', sql.UniqueIdentifier, req.params.caseId).query(`SELECT DocumentId as documentId,Category as category,FileName as fileName,ContentType as contentType,FileSize as fileSize,UploadedAt as uploadedAt FROM CaseDocuments WHERE CaseId=@id ORDER BY UploadedAt`);
    return { success: true, data: r.recordset };
  });
}
