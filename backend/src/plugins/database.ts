import sql from 'mssql';
import { env } from '../config/env.js';

let pool: sql.ConnectionPool;
export async function connectDatabase() {
  if (!env.sqlServer || !env.sqlDatabase) throw new Error('Set SQL_SERVER and SQL_DATABASE in backend/.env');
  pool = await new sql.ConnectionPool({
    server: env.sqlServer,
    database: env.sqlDatabase,
    user: env.sqlUser,
    password: env.sqlPassword,
    options: { encrypt: true, trustServerCertificate: false },
    pool: { max: 10, min: 0, idleTimeoutMillis: 30000 },
    connectionTimeout: 30000,
    requestTimeout: 30000
  }).connect();
  return pool;
}
export function db() {
  if (!pool) throw new Error('Database is not connected');
  return pool;
}
export { sql };
