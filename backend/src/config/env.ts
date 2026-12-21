import 'dotenv/config';

export const env = {
  port: Number(process.env.PORT || 3000),
  frontendOrigin: process.env.FRONTEND_ORIGIN || 'http://localhost:4200',
  sqlServer: process.env.SQL_SERVER || '',
  sqlDatabase: process.env.SQL_DATABASE || '',
  sqlUser: process.env.SQL_USER || '',
  sqlPassword: process.env.SQL_PASSWORD || '',
  storageConnectionString: process.env.AZURE_STORAGE_CONNECTION_STRING || '',
  storageAccountUrl: process.env.AZURE_STORAGE_ACCOUNT_URL || '',
  storageContainer: process.env.AZURE_STORAGE_CONTAINER || 'plan-build-documents',
  maxFileSize: Number(process.env.MAX_FILE_SIZE_MB || 10) * 1024 * 1024
};
