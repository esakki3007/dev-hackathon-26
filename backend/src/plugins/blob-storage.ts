import { BlobServiceClient } from '@azure/storage-blob';
import { DefaultAzureCredential } from '@azure/identity';
import { env } from '../config/env.js';

const service = env.storageConnectionString
  ? BlobServiceClient.fromConnectionString(env.storageConnectionString)
  : new BlobServiceClient(env.storageAccountUrl, new DefaultAzureCredential());
export const container = service.getContainerClient(env.storageContainer);
export async function initializeBlobStorage() {
  if (!env.storageConnectionString && !env.storageAccountUrl) {
    throw new Error('Set AZURE_STORAGE_CONNECTION_STRING or AZURE_STORAGE_ACCOUNT_URL');
  }
  await container.createIfNotExists();
}
