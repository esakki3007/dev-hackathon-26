import Fastify from 'fastify';
import cors from '@fastify/cors';
import multipart from '@fastify/multipart';
import { env } from './config/env.js';
import { connectDatabase } from './plugins/database.js';
import { initializeBlobStorage } from './plugins/blob-storage.js';
import { caseRoutes } from './modules/cases/routes.js';
import { validationRoutes } from './modules/validation/routes.js';
import { reviewRoutes } from './modules/review/routes.js';

const app = Fastify({ logger: true, bodyLimit: 2 * 1024 * 1024 });
app.get('/health', async () => ({ status: 'ok' }));
async function start() {
  await app.register(cors, { origin: env.frontendOrigin });
  await app.register(multipart, { limits: { files: 20, fileSize: env.maxFileSize, fields: 10 } });
  await connectDatabase();
  await initializeBlobStorage();
  await app.register(caseRoutes);
  await app.register(validationRoutes);
  await app.register(reviewRoutes);
  await app.listen({ port: env.port, host: '0.0.0.0' });
}
start().catch(err => { app.log.error(err); process.exit(1); });
