
import { request } from 'undici';

const BASE_URL =
  'https://ca-hackathon-screening.wonderfulbush-bc79da49.westus2.azurecontainerapps.io';

const TIMEOUT_MS = 60_000;

export class ScreeningService {
  async validateCase(id: string): Promise<unknown> {
    const url = `${BASE_URL}/cases/${encodeURIComponent(id)}/validate`;

    try {
      const response = await request(url, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          Accept: 'application/json',
        },
        body: JSON.stringify({}),
        headersTimeout: TIMEOUT_MS,
        bodyTimeout: TIMEOUT_MS,
        signal: AbortSignal.timeout(TIMEOUT_MS),
      });

      const responseBody = await response.body.text();

      if (response.statusCode < 200 || response.statusCode >= 300) {
        throw new Error(
          `Screening API failed. Status: ${response.statusCode}, Response: ${responseBody}`
        );
      }

      return responseBody ? JSON.parse(responseBody) : {};
    } catch (error) {
      if (error instanceof Error) {
        throw new Error(`Case validation failed: ${error.message}`);
      }
      throw error;
    }
  }
}

export const screeningService = new ScreeningService();
