import { Injectable, inject } from '@angular/core';
import { HttpClient } from '@angular/common/http';
import { Observable } from 'rxjs';

// const API = 'http://localhost:3000/api';
const API = 'https://ca-hackathon-api.wonderfulbush-bc79da49.westus2.azurecontainerapps.io/api';
@Injectable({ providedIn: 'root' })
export class CaseApiService {
  private http = inject(HttpClient);
  upload(payload: { caseName: string; product: string; caseProfile: File; soldQuote: File; employeeCensus: File; supportingGuidance: File[] }) {
    const form = new FormData();
    form.append('caseName', payload.caseName);
    form.append('product', payload.product);
    form.append('caseProfile', payload.caseProfile);
    form.append('soldQuote', payload.soldQuote);
    form.append('employeeCensus', payload.employeeCensus);
    payload.supportingGuidance.forEach(f => form.append('supportingGuidance', f));
    return this.http.post<any>(`${API}/cases`, form);
  }
  cases(): Observable<any> { return this.http.get<any>(`${API}/cases`); }
  documents(id: string): Observable<any> { return this.http.get<any>(`${API}/cases/${id}/documents`); }
  validate(id: string): Observable<any> { return this.http.post<any>(`${API}/cases/${id}/validate`, {}); }
  validation(id: string): Observable<any> { return this.http.get<any>(`${API}/cases/${id}/validation`); }
  review(id: string): Observable<any> { return this.http.get<any>(`${API}/cases/${id}/review`); }
  approve(id: string, comment: string): Observable<any> { return this.http.post<any>(`${API}/cases/${id}/approve`, { comment }); }
  reject(id: string, comment: string): Observable<any> { return this.http.post<any>(`${API}/cases/${id}/reject`, { comment }); }
}
