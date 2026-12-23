import { Component, inject } from '@angular/core';
import { CommonModule } from '@angular/common';
import { FormsModule } from '@angular/forms';
import { CaseApiService } from './case-api.service';

type Category = 'caseProfile' | 'soldQuote' | 'employeeCensus' | 'supportingGuidance';
interface UploadCard { key: Category; title: string; subtitle: string; hint: string; required: boolean; accept: string; icon: string; files: File[]; }

@Component({ selector: 'app-root', standalone: true, imports: [CommonModule, FormsModule], templateUrl: './app.component.html', styleUrl: './app.component.css' })
export class AppComponent {
  private api = inject(CaseApiService);
  page = 'upload'; product = 'VISION'; caseName = '';
  busy = false; notice = ''; noticeError = false; activeCaseId = ''; activeCaseName = '';
  cases: any[] = []; documents: any[] = []; validation: any = null; reviewData: any = null;
  comment = '';
  cards: UploadCard[] = [
    { key: 'caseProfile', title: 'Case Profile', subtitle: 'Digital onboarding and policy details', hint: 'PDF, DOCX · Max 10 MB', required: true, accept: '.pdf,.docx', icon: '▤', files: [] },
    { key: 'soldQuote', title: 'Sold Quote', subtitle: 'Vision rates, network and plan highlights', hint: 'PDF, DOCX · Max 10 MB', required: true, accept: '.pdf,.docx', icon: '▤', files: [] },
    { key: 'employeeCensus', title: 'Employee Census', subtitle: 'Employee states and census details', hint: 'XLSX, XLS, CSV · Max 10 MB', required: true, accept: '.xlsx,.xls,.csv', icon: '▦', files: [] },
    { key: 'supportingGuidance', title: 'Supporting Guidance', subtitle: 'RGO / RHO notes, UW and SIT guidance', hint: 'PDF, DOCX, XLSX · Max 10 MB each', required: false, accept: '.pdf,.docx,.xlsx,.xls', icon: '▧', files: [] }
  ];
  get selectedCount() { return this.cards.reduce((n, c) => n + c.files.length, 0); }
  get inProgressCount() { return this.cases.filter(c => c.status !== 'APPROVED' && c.status !== 'REJECTED').length; }
  get approvedCount() { return this.cases.filter(c => c.status === 'APPROVED').length; }
  get requiredReady() { return this.cards.filter(c => c.required).every(c => c.files.length > 0); }
  get currentCase() { return this.cases.find(c => c.caseId === this.activeCaseId); }
  get rejectedCount() { return this.cases.filter(c => c.status === 'REJECTED').length; }

  go(page: string) { this.page = page; this.notice = ''; if (page === 'dashboard') this.loadCases(); if (page === 'validation' && this.activeCaseId) this.loadValidation(); if (page === 'review' && this.activeCaseId) this.loadReview(); }
  pick(event: Event, card: UploadCard) { const input = event.target as HTMLInputElement; this.addFiles(card, Array.from(input.files || [])); input.value = ''; }
  drop(event: DragEvent, card: UploadCard) { event.preventDefault(); this.addFiles(card, Array.from(event.dataTransfer?.files || [])); }
  addFiles(card: UploadCard, files: File[]) {
    const max = 10 * 1024 * 1024;
    for (const file of files) {
      if (file.size > max) { this.show(`File ${file.name} exceeds 10 MB.`, true); continue; }
      const ext = '.' + (file.name.split('.').pop() || '').toLowerCase();
      if (!card.accept.split(',').includes(ext)) { this.show(`File type ${ext} is not supported for ${card.title}.`, true); continue; }
      if (card.key !== 'supportingGuidance') card.files = [file]; else card.files.push(file);
    }
  }
  remove(card: UploadCard, index: number) { card.files.splice(index, 1); }
  upload() {
    if (!this.caseName.trim() || !this.requiredReady) { this.show('Enter a case name and add all three required documents.', true); return; }
    this.busy = true; this.notice = '';
    const byKey = (key: Category) => this.cards.find(c => c.key === key)!.files;
    this.api.upload({ caseName: this.caseName, product: this.product, caseProfile: byKey('caseProfile')[0], soldQuote: byKey('soldQuote')[0], employeeCensus: byKey('employeeCensus')[0], supportingGuidance: byKey('supportingGuidance') }).subscribe({
      next: r => { this.busy = false; this.activeCaseId = r.data.caseId; this.activeCaseName = r.data.caseName; this.cards.forEach(c => c.files = []); this.caseName = ''; this.show('Case and documents uploaded successfully.'); this.loadCases(); this.page = 'dashboard'; },
      error: e => { this.busy = false; this.show(e.error?.message || 'Upload failed. Check backend and Azure configuration.', true); }
    });
  }
  loadCases() { this.api.cases().subscribe({ next: r => this.cases = r.data || [], error: e => this.show(e.error?.message || 'Could not load cases.', true) }); }
  openCase(c: any) { this.activeCaseId = c.caseId; this.activeCaseName = c.caseName; this.api.documents(c.caseId).subscribe({ next: r => this.documents = r.data || [] }); this.page = 'case'; }
  runValidation() { if (!this.activeCaseId) return; this.busy = true; this.api.validate(this.activeCaseId).subscribe({ next: r => { this.busy = false; this.show(r.data.message); this.loadValidation(); this.page = 'validation'; }, error: e => { this.busy = false; this.show(e.error?.message || 'Validation could not start.', true); } }); }
  loadValidation() { this.api.validation(this.activeCaseId).subscribe({ next: r => this.validation = r.data, error: e => this.show(e.error?.message || 'Could not load validation.', true) }); }
  loadReview() { this.api.review(this.activeCaseId).subscribe({ next: r => this.reviewData = r.data, error: e => this.show(e.error?.message || 'Could not load review.', true) }); }
  decide(action: 'approve' | 'reject') { if (!this.activeCaseId) return; this.busy = true; const call = action === 'approve' ? this.api.approve(this.activeCaseId, this.comment) : this.api.reject(this.activeCaseId, this.comment); call.subscribe({ next: r => { this.busy = false; this.show(`Case ${r.data.status.toLowerCase()}.`); this.comment = ''; this.loadReview(); this.loadCases(); }, error: e => { this.busy = false; this.show(e.error?.message || 'Could not save decision.', true); } }); }
  show(message: string, error = false) { this.notice = message; this.noticeError = error; }
  statusClass(value: string) { return (value || '').toLowerCase().replaceAll('_', '-'); }
  formatSize(size: number) { return size < 1024 * 1024 ? `${Math.max(1, Math.round(size / 1024))} KB` : `${(size / 1024 / 1024).toFixed(1)} MB`; }
}
