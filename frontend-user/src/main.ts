import './style.css';

const logoUrl = '/app/bojxona-logo.png';

declare global {
  interface Window {
    Telegram?: {
      WebApp: {
        initData: string;
        initDataUnsafe?: { user?: { id: number; first_name?: string; last_name?: string; username?: string } };
        colorScheme: 'light' | 'dark';
        themeParams: Record<string, string>;
        ready(): void;
        expand(): void;
        close(): void;
        BackButton: { show(): void; hide(): void; onClick(cb: () => void): void; offClick(cb: () => void): void };
        HapticFeedback?: { notificationOccurred(type: 'success' | 'error' | 'warning'): void };
        openTelegramLink?(url: string): void;
        shareMessage?(message: string): void;
      };
    };
  }
}

type TestItem = { id: number; name: string; test_mode: 'exam' | 'classifier'; time_limit_minutes: number; total_questions: number };
type Answer = { id: number; text: string; correct?: boolean };
type AttemptQuestion = {
  id: number;
  question_id: number;
  attempt_question_id: number;
  order_index: number;
  question_text: string;
  explanation?: string | null;
  answers: Answer[];
  selected_answer_id: number | null;
  is_correct: boolean | null;
  checking_answer_id?: number | null;
};
type Attempt = {
  id: number;
  test_id: number;
  test_name: string;
  test_mode: 'exam' | 'classifier';
  feedback_mode: 'practice' | 'exam';
  started_at: string;
  finished_at: string | null;
  total_questions: number;
  correct_count: number;
  time_limit_minutes: number;
  remaining_seconds: number | null;
  deadline_at: string | null;
  questions: AttemptQuestion[];
};
type ActiveAttemptSummary = {
  id: number; test_id: number; test_name: string; test_mode: 'exam' | 'classifier';
  feedback_mode: 'practice' | 'exam'; started_at: string; total_questions: number;
  answered_count: number; remaining_seconds: number | null; deadline_at: string | null;
};
type AttemptHistoryItem = {
  id: number; test_name: string; finished_at: string; total_questions: number;
  correct_count: number; percentage: number; spent_seconds: number;
};
type Result = {
  attempt_id: number; test_name: string; total: number; answered: number; correct: number;
  incorrect: number; unanswered: number; percentage: number; spent_seconds: number;
  test_mode?: 'exam' | 'classifier';
  topic_stats?: Array<{ topic: string; total: number; correct: number; percentage: number }>;
  review?: ReviewItem[];
};
type ReviewItem = { question_id?: number | null; order_index: number; question_text: string; answers: Answer[]; selected_answer_id: number | null; correct_answer_id: number | null; is_correct: boolean | null; explanation?: string | null };
type UserSummary = { id?: number; full_name: string };
type Preferences = { feedbackMode: 'practice' | 'exam'; questionCount: number; autoAdvanceSeconds: number };

const app = document.querySelector<HTMLDivElement>('#app')!;
const modalRoot = document.querySelector<HTMLDivElement>('#modal-root')!;
const toastElement = document.querySelector<HTMLDivElement>('#toast')!;
const tg = window.Telegram?.WebApp;
let token = sessionStorage.getItem('user_token') || '';
let currentAttempt: Attempt | null = null;
let currentIndex = 0;
let timerId: number | null = null;
let autoAdvanceTimerId: number | null = null;
let backHandler: (() => void) | null = null;
let currentUser: UserSummary | null = null;
let preferences: Preferences = loadPreferences();

function loadPreferences(): Preferences {
  try {
    return { feedbackMode: 'practice', questionCount: 0, autoAdvanceSeconds: 3, ...JSON.parse(localStorage.getItem('test_preferences') || '{}') };
  } catch {
    return { feedbackMode: 'practice', questionCount: 0, autoAdvanceSeconds: 3 };
  }
}

function savePreferences(): void { localStorage.setItem('test_preferences', JSON.stringify(preferences)); }

function escapeHtml(value: unknown): string {
  return String(value ?? '').replace(/[&<>'"]/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' }[char]!));
}

function toast(message: string): void {
  toastElement.textContent = message;
  toastElement.classList.add('show');
  window.setTimeout(() => toastElement.classList.remove('show'), 3000);
}

function setBack(handler?: () => void): void {
  if (!tg) return;
  if (backHandler) tg.BackButton.offClick(backHandler);
  backHandler = handler || null;
  if (handler) {
    tg.BackButton.show();
    tg.BackButton.onClick(handler);
  } else {
    tg.BackButton.hide();
  }
}

async function api<T>(path: string, options: RequestInit = {}): Promise<T> {
  const headers = new Headers(options.headers || {});
  if (!(options.body instanceof FormData)) headers.set('Content-Type', 'application/json');
  if (token) headers.set('Authorization', `Bearer ${token}`);
  const response = await fetch(path, { ...options, headers });
  const data = await response.json().catch(() => ({ detail: "Server javobi noto'g'ri" }));
  if (!response.ok) {
    const detail = typeof data.detail === 'string' ? data.detail : (data.detail?.message || JSON.stringify(data.detail));
    throw new Error(detail || `HTTP ${response.status}`);
  }
  return data as T;
}

function applyTelegramTheme(): void {
  tg?.ready();
  tg?.expand();
  document.documentElement.dataset.theme = tg?.colorScheme || 'light';
  const params = tg?.themeParams || {};
  const map: Record<string, string> = {
    bg_color: '--tg-bg', text_color: '--tg-text', hint_color: '--tg-muted',
    button_color: '--tg-button', button_text_color: '--tg-button-text', secondary_bg_color: '--tg-card',
  };
  Object.entries(map).forEach(([key, css]) => { if (params[key]) document.documentElement.style.setProperty(css, params[key]); });
}

async function waitForTelegramInitData(): Promise<string> {
  for (let attempt = 0; attempt < 20; attempt += 1) {
    const initData = window.Telegram?.WebApp?.initData || '';
    if (initData) return initData;
    await new Promise(resolve => window.setTimeout(resolve, 100));
  }
  return '';
}

async function authenticate(): Promise<void> {
  if (token) {
    try { currentUser = await api<UserSummary>('/api/me'); return; } catch { token = ''; sessionStorage.removeItem('user_token'); }
  }
  const params = new URLSearchParams(location.search);
  const webappToken = params.get('tg_login') || '';
  const loginWithWebappToken = async (): Promise<void> => {
    const result = await api<{ access_token: string; user: UserSummary }>('/api/auth/telegram', { method: 'POST', body: JSON.stringify({ webapp_token: webappToken }) });
    token = result.access_token; sessionStorage.setItem('user_token', token);
    currentUser = result.user;
    history.replaceState(null, '', `${location.pathname}${location.hash}`);
  };
  const initData = await waitForTelegramInitData();
  if (!initData) {
    if (webappToken) {
      await loginWithWebappToken();
      return;
    }
    if (params.get('dev') === '1') {
      const result = await api<{ access_token: string; user: UserSummary }>('/api/auth/dev', { method: 'POST', body: JSON.stringify({}) });
      token = result.access_token; currentUser = result.user; sessionStorage.setItem('user_token', token); return;
    }
    throw new Error("Telegram initData kelmadi. Mini App'ni botdagi 'Testlarni boshlash' tugmasi yoki BotFather Menu Button orqali oching; oddiy link sifatida ochilsa foydalanuvchi aniqlanmaydi.");
  }
  try {
    const result = await api<{ access_token: string; user: UserSummary }>('/api/auth/telegram', {
      method: 'POST', body: JSON.stringify({ init_data: initData }),
    });
    token = result.access_token;
    currentUser = result.user;
    sessionStorage.setItem('user_token', token);
  } catch (error) {
    if (!webappToken) throw error;
    await loginWithWebappToken();
  }
}

function loading(text = 'Yuklanmoqda...'): void {
  app.innerHTML = `<div class="splash"><div class="spinner"></div><p>${escapeHtml(text)}</p></div>`;
}

function showFatal(error: unknown): void {
  const message = error instanceof Error ? error.message : String(error);
  app.innerHTML = `<main class="page center-page"><div class="error-card"><div class="big-icon">!</div><h1>Kirish amalga oshmadi</h1><p>${escapeHtml(message)}</p><button class="primary" id="retry">Qayta urinish</button></div></main>`;
  document.querySelector('#retry')?.addEventListener('click', () => location.reload());
}

function modal(title: string, body: string, confirmText = 'Tasdiqlash'): Promise<boolean> {
  return new Promise((resolve) => {
    modalRoot.innerHTML = `<div class="modal-backdrop"><div class="modal"><h3>${escapeHtml(title)}</h3><div class="modal-body">${body}</div><div class="modal-actions"><button class="ghost" data-action="cancel">Bekor qilish</button><button class="primary" data-action="confirm">${escapeHtml(confirmText)}</button></div></div></div>`;
    const close = (value: boolean) => { modalRoot.innerHTML = ''; resolve(value); };
    modalRoot.querySelector('[data-action="cancel"]')?.addEventListener('click', () => close(false));
    modalRoot.querySelector('[data-action="confirm"]')?.addEventListener('click', () => close(true));
    modalRoot.querySelector('.modal-backdrop')?.addEventListener('click', (event) => { if (event.target === event.currentTarget) close(false); });
  });
}

async function showHome(): Promise<void> {
  clearTimer(); clearAutoAdvance(); setBack(); loading();
  try {
    const [tests, activeAttempt, historyItems] = await Promise.all([
      api<TestItem[]>('/api/tests'),
      api<ActiveAttemptSummary | null>('/api/attempts/active'),
      api<AttemptHistoryItem[]>('/api/attempts/history'),
    ]);
    const me = currentUser || { full_name: 'Foydalanuvchi' };
    const resume = activeAttempt ? `<section class="resume-card"><div><span class="badge warning">Tugallanmagan</span><h2>${escapeHtml(activeAttempt.test_name)}</h2><p>${activeAttempt.answered_count}/${activeAttempt.total_questions} ta belgilangan · ${activeAttempt.answered_count < activeAttempt.total_questions ? activeAttempt.answered_count + 1 : activeAttempt.total_questions}-savoldan davom etadi</p></div><button class="primary" id="resume-attempt">Davom etish</button></section>` : '';
    const history = historyItems.length ? `<section><div class="section-title"><h2>So‘nggi natijalar</h2><span>${historyItems.length} ta</span></div><div class="test-grid">${historyItems.slice(0, 6).map(item => `<article class="test-card"><div class="test-icon">${item.percentage}%</div><div class="test-info"><h3>${escapeHtml(item.test_name)}</h3><p>${item.correct_count}/${item.total_questions} to‘g‘ri · ${new Date(item.finished_at).toLocaleDateString('uz-UZ')}</p></div></article>`).join('')}</div></section>` : '';
    app.innerHTML = `<main class="page home-page">
      <header class="welcome"><div><p class="eyebrow">Testlar</p><h1>Salom, ${escapeHtml(me.full_name)}!</h1><p>Kerakli testni tanlang, yakunda natijangizni ko'rasiz.</p></div><div class="avatar"><img src="${logoUrl}" alt="Davlat bojxona xizmati logosi"></div></header>
      ${resume}<details class="test-settings"><summary>Test sozlamalari</summary><div class="settings-grid"><label>Rejim<select id="feedback-mode"><option value="practice" ${preferences.feedbackMode === 'practice' ? 'selected' : ''}>Mashq: javob darhol ko‘rinadi</option><option value="exam" ${preferences.feedbackMode === 'exam' ? 'selected' : ''}>Imtihon: natija oxirida</option></select></label><label>Savollar soni<select id="question-count"><option value="0" ${preferences.questionCount === 0 ? 'selected' : ''}>Testdagi barchasi</option><option value="10" ${preferences.questionCount === 10 ? 'selected' : ''}>10 ta</option><option value="20" ${preferences.questionCount === 20 ? 'selected' : ''}>20 ta</option><option value="50" ${preferences.questionCount === 50 ? 'selected' : ''}>50 ta</option></select></label><label>Keyingi savol<select id="auto-advance"><option value="0" ${preferences.autoAdvanceSeconds === 0 ? 'selected' : ''}>Avtomatik o‘tmasin</option><option value="3" ${preferences.autoAdvanceSeconds === 3 ? 'selected' : ''}>3 soniyada</option><option value="5" ${preferences.autoAdvanceSeconds === 5 ? 'selected' : ''}>5 soniyada</option></select></label></div></details>
      <section><div class="section-title"><h2>Faol testlar</h2><span>${tests.length} ta</span></div><div class="test-grid">${tests.length ? tests.map(test => `
        <article class="test-card" data-test-id="${test.id}"><div class="test-icon">${test.test_mode === 'classifier' ? 'A' : 'T'}</div><div class="test-info"><h3>${escapeHtml(test.name)}</h3><p>${test.test_mode === 'classifier' ? 'Savollarni ajratish sinovi' : `${test.total_questions} ta savol`}${test.time_limit_minutes ? `, ${test.time_limit_minutes} daqiqa` : ', vaqt cheklanmagan'}</p></div><button class="circle-button" aria-label="Boshlash">›</button></article>`).join('') : '<div class="empty">Hozircha faol test mavjud emas.</div>'}</div></section>
      ${history}
    </main>`;
    document.querySelector('#resume-attempt')?.addEventListener('click', () => activeAttempt && openAttempt(activeAttempt.id));
    document.querySelector('#feedback-mode')?.addEventListener('change', event => { preferences.feedbackMode = (event.target as HTMLSelectElement).value as Preferences['feedbackMode']; savePreferences(); });
    document.querySelector('#question-count')?.addEventListener('change', event => { preferences.questionCount = Number((event.target as HTMLSelectElement).value); savePreferences(); });
    document.querySelector('#auto-advance')?.addEventListener('change', event => { preferences.autoAdvanceSeconds = Number((event.target as HTMLSelectElement).value); savePreferences(); });
    document.querySelectorAll<HTMLElement>('[data-test-id]').forEach(card => card.addEventListener('click', () => startTest(Number(card.dataset.testId), tests.find(t => t.id === Number(card.dataset.testId))!)));
  } catch (error) { showFatal(error); }
}

async function startTest(testId: number, test: TestItem): Promise<void> {
  const plannedCount = preferences.questionCount > 0 ? Math.min(preferences.questionCount, test.total_questions) : test.total_questions;
  const description = test.test_mode === 'classifier'
    ? `<p>Har bir savol bo'yicha u o'tgan yili tushgan yoki tushmaganligini belgilang.</p>`
    : `<p>${plannedCount} ta savol, ${preferences.feedbackMode === 'practice' ? 'mashq' : 'imtihon'} rejimi${test.time_limit_minutes ? `, ${test.time_limit_minutes} daqiqa` : ''}.</p>`;
  const accepted = await modal('Testni boshlaysizmi?', `<p><strong>${escapeHtml(test.name)}</strong></p>${description}`, 'Boshlash');
  if (!accepted) return;
  clearAutoAdvance();
  loading('Test tayyorlanmoqda...');
  try {
    const requestedCount = preferences.questionCount > 0 ? plannedCount : null;
    currentAttempt = await api<Attempt>('/api/attempts', { method: 'POST', body: JSON.stringify({ test_id: testId, question_count: requestedCount, feedback_mode: preferences.feedbackMode }) });
    currentIndex = 0; renderAttempt();
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error);
    toast(message); await showHome();
  }
}

async function openAttempt(attemptId: number): Promise<void> {
  loading('Test yuklanmoqda...');
  try {
    currentAttempt = await api<Attempt>(`/api/attempts/${attemptId}`);
    const firstUnanswered = currentAttempt.questions.findIndex(item => item.selected_answer_id === null);
    currentIndex = firstUnanswered >= 0 ? firstUnanswered : Math.max(0, currentAttempt.questions.length - 1);
    renderAttempt();
  }
  catch (error) { toast(error instanceof Error ? error.message : String(error)); await showHome(); }
}

function clearTimer(): void { if (timerId !== null) { window.clearInterval(timerId); timerId = null; } }
function clearAutoAdvance(): void { if (autoAdvanceTimerId !== null) { window.clearTimeout(autoAdvanceTimerId); autoAdvanceTimerId = null; } }
function formatTime(seconds: number): string { const m = Math.floor(seconds / 60); const s = seconds % 60; return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`; }

function startTimer(initial: number | null, deadlineAt: string | null): void {
  clearTimer(); if (initial === null || !currentAttempt) return;
  const deadlineMs = deadlineAt ? new Date(deadlineAt).getTime() : Date.now() + initial * 1000;
  const update = () => {
    const element = document.querySelector<HTMLElement>('#timer');
    if (!element) return;
    const safeRemaining = Math.max(0, Math.ceil((deadlineMs - Date.now()) / 1000));
    if (currentAttempt) currentAttempt.remaining_seconds = safeRemaining;
    element.textContent = formatTime(safeRemaining);
    element.classList.toggle('danger', safeRemaining <= 300);
    if (safeRemaining <= 0) { clearTimer(); void finishTest(true); }
  };
  update(); timerId = window.setInterval(update, 1000);
}

function renderAttempt(): void {
  if (!currentAttempt) return;
  if (currentAttempt.test_mode === 'classifier') {
    renderClassifierAttempt();
    return;
  }
  setBack(() => void confirmLeave());
  const question = currentAttempt.questions[currentIndex];
  const answered = currentAttempt.questions.filter(q => q.selected_answer_id !== null).length;
  const isLocked = question.selected_answer_id !== null || question.checking_answer_id != null;
  const explanation = currentAttempt.feedback_mode === 'practice' && question.selected_answer_id !== null && question.explanation ? `<div class="answer-explanation"><strong>Tushuntirish</strong><p>${escapeHtml(question.explanation)}</p></div>` : '';
  app.innerHTML = `<main class="test-page">
    <header class="test-header"><div class="test-title"><img class="test-logo" src="${logoUrl}" alt=""><div><span class="eyebrow">Test</span><h1>${escapeHtml(currentAttempt.test_name)}</h1></div></div>${currentAttempt.remaining_seconds !== null ? `<div class="timer" id="timer">${formatTime(currentAttempt.remaining_seconds)}</div>` : '<div class="timer">Cheksiz</div>'}</header>
    <details class="question-picker"><summary><span>${question.order_index}-savol / ${currentAttempt.total_questions}</span><b>Savollar ro'yxati</b></summary><nav class="question-nav" id="question-nav">${currentAttempt.questions.map((item, index) => `<button class="q-dot ${index === currentIndex ? 'current' : ''} ${item.is_correct === true ? 'correct' : item.is_correct === false ? 'wrong' : ''}" data-index="${index}">${index + 1}</button>`).join('')}</nav></details>
    <section class="question-wrap"><div class="progress-line"><span>${question.order_index}-savol / ${currentAttempt.total_questions}</span><span>${answered} ta javob</span></div><article class="question-card"><h2>${escapeHtml(question.question_text)}</h2><div class="answers">${question.answers.map((answer, index) => {
      let cls = '';
      if (question.selected_answer_id !== null) {
        if (currentAttempt?.feedback_mode === 'exam') cls = answer.id === question.selected_answer_id ? 'selected' : '';
        else if (answer.correct) cls = 'correct';
        else if (answer.id === question.selected_answer_id) cls = 'wrong';
        else cls = 'dimmed';
      } else if (question.checking_answer_id === answer.id) {
        cls = 'checking';
      }
      return `<button class="answer ${cls}" data-answer-id="${answer.id}" ${isLocked ? 'disabled' : ''}><span>${String.fromCharCode(65 + index)}</span><b>${escapeHtml(answer.text)}</b></button>`;
    }).join('')}</div>${explanation}<button class="report-question" id="report-question" type="button">Savolda muammo bor</button></article><div class="pager"><button class="ghost" id="prev" ${currentIndex === 0 ? 'disabled' : ''}>Oldingi</button><button class="ghost" id="next" ${currentIndex === currentAttempt.questions.length - 1 ? 'disabled' : ''}>Keyingi</button></div><div class="finish-row"><button class="finish finish-inline" id="finish">Testni yakunlash</button></div></section>
  </main>`;
  startTimer(currentAttempt.remaining_seconds, currentAttempt.deadline_at);
  document.querySelectorAll<HTMLElement>('[data-index]').forEach(button => button.addEventListener('click', () => { currentIndex = Number(button.dataset.index); renderAttempt(); }));
  document.querySelectorAll<HTMLButtonElement>('[data-answer-id]').forEach(button => button.addEventListener('click', () => answerCurrent(Number(button.dataset.answerId))));
  document.querySelector('#report-question')?.addEventListener('click', () => reportCurrentQuestion(question));
  document.querySelector('#prev')?.addEventListener('click', () => { currentIndex--; renderAttempt(); });
  document.querySelector('#next')?.addEventListener('click', () => { currentIndex++; renderAttempt(); });
  document.querySelector('#finish')?.addEventListener('click', () => finishTest(false));
  window.setTimeout(() => document.querySelector('.q-dot.current')?.scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' }), 50);
}

function renderClassifierAttempt(): void {
  if (!currentAttempt) return;
  setBack(() => void confirmLeave());
  const question = currentAttempt.questions[currentIndex];
  const answered = currentAttempt.questions.filter(q => q.selected_answer_id !== null).length;
  const isLocked = question.selected_answer_id !== null || question.checking_answer_id != null;
  const appearedSelected = question.selected_answer_id === 1;
  const missedSelected = question.selected_answer_id === 0;
  app.innerHTML = `<main class="test-page classifier-page">
    <header class="test-header"><div class="test-title"><img class="test-logo" src="${logoUrl}" alt=""><div><span class="eyebrow">Ajratish sinovi</span><h1>${escapeHtml(currentAttempt.test_name)}</h1></div></div>${currentAttempt.remaining_seconds !== null ? `<div class="timer" id="timer">${formatTime(currentAttempt.remaining_seconds)}</div>` : '<div class="timer">Cheksiz</div>'}</header>
    <details class="question-picker"><summary><span>${question.order_index}-savol / ${currentAttempt.total_questions}</span><b>Savollar ro'yxati</b></summary><nav class="question-nav" id="question-nav">${currentAttempt.questions.map((item, index) => `<button class="q-dot ${index === currentIndex ? 'current' : ''} ${item.is_correct === true ? 'correct' : item.selected_answer_id === 0 ? 'wrong' : ''}" data-index="${index}">${index + 1}</button>`).join('')}</nav></details>
    <section class="question-wrap"><div class="progress-line"><span>${question.order_index}-savol / ${currentAttempt.total_questions}</span><span>${answered} ta belgilandi</span></div><article class="question-card classifier-card"><h2>${escapeHtml(question.question_text)}</h2>${question.answers.length ? `<div class="readonly-answers">${question.answers.map((answer, index) => `<div><span>${String.fromCharCode(65 + index)}</span><b>${escapeHtml(answer.text)}</b></div>`).join('')}</div>` : ''}<div class="classifier-actions"><button class="appeared ${appearedSelected ? 'selected' : ''}" id="appeared" ${isLocked ? 'disabled' : ''}>Tushgan</button><button class="missed ${missedSelected ? 'selected' : ''}" id="missed" ${isLocked ? 'disabled' : ''}>Tushmagan</button></div>${question.checking_answer_id != null ? '<p class="classifier-note">Belgilanmoqda...</p>' : question.selected_answer_id !== null ? '<p class="classifier-note">Qaroringiz saqlandi</p>' : '<p class="classifier-note">Savol o‘tgan yili tushgan deb o‘ylasangiz “Tushgan”ni bosing.</p>'}</article><div class="pager"><button class="ghost" id="prev" ${currentIndex === 0 ? 'disabled' : ''}>Oldingi</button><button class="ghost" id="next" ${currentIndex === currentAttempt.questions.length - 1 ? 'disabled' : ''}>Keyingi</button></div><div class="finish-row"><button class="finish finish-inline" id="finish">Sinovni yakunlash</button></div></section>
  </main>`;
  startTimer(currentAttempt.remaining_seconds, currentAttempt.deadline_at);
  document.querySelectorAll<HTMLElement>('[data-index]').forEach(button => button.addEventListener('click', () => { currentIndex = Number(button.dataset.index); renderAttempt(); }));
  document.querySelector('#appeared')?.addEventListener('click', () => classifyCurrent(true));
  document.querySelector('#missed')?.addEventListener('click', () => classifyCurrent(false));
  document.querySelector('#prev')?.addEventListener('click', () => { currentIndex--; renderAttempt(); });
  document.querySelector('#next')?.addEventListener('click', () => { currentIndex++; renderAttempt(); });
  document.querySelector('#finish')?.addEventListener('click', () => finishTest(false));
  window.setTimeout(() => document.querySelector('.q-dot.current')?.scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' }), 50);
}

function reportCurrentQuestion(question: AttemptQuestion): void {
  if (!currentAttempt) return;
  modalRoot.innerHTML = `<div class="modal-backdrop"><form class="modal report-modal" id="question-report-form"><h3>Savoldagi muammo</h3><div class="modal-body"><p>Xatolik bo'yicha izohingizni yozing.</p><textarea name="message" rows="5" minlength="3" maxlength="2000" placeholder="Masalan: to'g'ri javob noto'g'ri belgilangan..." required></textarea><div class="form-error" id="report-error"></div></div><div class="modal-actions"><button class="ghost" type="button" data-action="cancel">Bekor qilish</button><button class="primary" type="submit">Yuborish</button></div></form></div>`;
  const close = () => { modalRoot.innerHTML = ''; };
  modalRoot.querySelector('[data-action="cancel"]')?.addEventListener('click', close);
  modalRoot.querySelector('.modal-backdrop')?.addEventListener('click', event => { if (event.target === event.currentTarget) close(); });
  modalRoot.querySelector<HTMLFormElement>('#question-report-form')!.addEventListener('submit', async event => {
    event.preventDefault();
    const form = new FormData(event.currentTarget as HTMLFormElement);
    const message = String(form.get('message') || '').trim();
    const button = (event.currentTarget as HTMLFormElement).querySelector<HTMLButtonElement>('button[type=submit]')!;
    if (message.length < 3) {
      document.querySelector('#report-error')!.textContent = "Izoh kamida 3 ta belgidan iborat bo'lishi kerak";
      return;
    }
    button.disabled = true;
    try {
      await api(`/api/questions/${question.question_id}/reports`, {
        method: 'POST',
        body: JSON.stringify({ message, attempt_id: currentAttempt?.id }),
      });
      close();
      toast('Xabaringiz adminga yuborildi');
      tg?.HapticFeedback?.notificationOccurred('success');
    } catch (error) {
      document.querySelector('#report-error')!.textContent = error instanceof Error ? error.message : String(error);
      button.disabled = false;
      tg?.HapticFeedback?.notificationOccurred('error');
    }
  });
}

async function answerCurrent(answerId: number): Promise<void> {
  if (!currentAttempt) return;
  const question = currentAttempt.questions[currentIndex];
  if (question.selected_answer_id !== null || question.checking_answer_id != null) return;
  clearAutoAdvance();
  const answeredIndex = currentIndex;
  question.checking_answer_id = answerId;
  renderAttempt();
  try {
    const result = await api<{ accepted: boolean; is_correct?: boolean; correct_answer_id?: number; selected_answer_id: number; explanation?: string | null }>(`/api/attempts/${currentAttempt.id}/answer`, {
      method: 'POST', body: JSON.stringify({ question_id: question.attempt_question_id, answer_id: answerId }),
    });
    question.selected_answer_id = result.selected_answer_id;
    question.is_correct = result.is_correct ?? null;
    question.checking_answer_id = null;
    question.explanation = result.explanation || question.explanation;
    if (result.correct_answer_id != null) question.answers = question.answers.map(answer => ({ ...answer, correct: answer.id === result.correct_answer_id }));
    tg?.HapticFeedback?.notificationOccurred(result.is_correct == null ? 'success' : result.is_correct ? 'success' : 'error');
    renderAttempt();
    clearAutoAdvance();
    if (preferences.autoAdvanceSeconds <= 0) return;
    autoAdvanceTimerId = window.setTimeout(() => {
      autoAdvanceTimerId = null;
      if (!currentAttempt) return;
      if (currentIndex !== answeredIndex) return;
      const next = currentAttempt.questions.findIndex((item, index) => index > answeredIndex && item.selected_answer_id === null);
      const previous = currentAttempt.questions.map((item, index) => ({ item, index })).reverse().find(row => row.index < answeredIndex && row.item.selected_answer_id === null)?.index ?? -1;
      const destination = next >= 0 ? next : previous;
      if (destination >= 0) { currentIndex = destination; renderAttempt(); }
    }, preferences.autoAdvanceSeconds * 1000);
  } catch (error) { question.checking_answer_id = null; toast(error instanceof Error ? error.message : String(error)); renderAttempt(); }
}

async function classifyCurrent(appeared: boolean): Promise<void> {
  if (!currentAttempt) return;
  const question = currentAttempt.questions[currentIndex];
  if (question.selected_answer_id !== null || question.checking_answer_id != null) return;
  clearAutoAdvance();
  const answeredIndex = currentIndex;
  question.checking_answer_id = appeared ? 1 : 0;
  renderAttempt();
  try {
    const result = await api<{ selected_answer_id: number; appeared: boolean; appeared_count: number; promoted: boolean }>(`/api/attempts/${currentAttempt.id}/classification`, {
      method: 'POST',
      body: JSON.stringify({ question_id: question.attempt_question_id, appeared }),
    });
    question.selected_answer_id = result.selected_answer_id;
    question.is_correct = result.appeared;
    question.checking_answer_id = null;
    tg?.HapticFeedback?.notificationOccurred('success');
    if (result.promoted) toast("Savol 'Haqiqiy tushgan' manbasiga qo'shildi");
    renderAttempt();
    if (preferences.autoAdvanceSeconds <= 0) return;
    autoAdvanceTimerId = window.setTimeout(() => {
      autoAdvanceTimerId = null;
      if (!currentAttempt || currentIndex !== answeredIndex) return;
      const next = currentAttempt.questions.findIndex((item, index) => index > answeredIndex && item.selected_answer_id === null);
      const previous = currentAttempt.questions.map((item, index) => ({ item, index })).reverse().find(row => row.index < answeredIndex && row.item.selected_answer_id === null)?.index ?? -1;
      const destination = next >= 0 ? next : previous;
      if (destination >= 0) { currentIndex = destination; renderAttempt(); }
    }, preferences.autoAdvanceSeconds * 1000);
  } catch (error) {
    question.checking_answer_id = null;
    toast(error instanceof Error ? error.message : String(error));
    renderAttempt();
  }
}

async function confirmLeave(): Promise<void> {
  const accepted = await modal('Testdan chiqasizmi?', '<p>Testlar sahifasiga qaytasiz. Yangi test boshlanganda eski tugallanmagan urinish tozalanadi.</p>', 'Chiqish');
  if (accepted) await showHome();
}

async function finishTest(auto: boolean): Promise<void> {
  if (!currentAttempt) return;
  const answered = currentAttempt.questions.filter(q => q.selected_answer_id !== null).length;
  if (!auto) {
    const accepted = await modal('Testni yakunlaysizmi?', `<p>Javob berilgan: <strong>${answered}</strong> ta</p><p>Javob berilmagan: <strong>${currentAttempt.total_questions - answered}</strong> ta</p>`, 'Ha, yakunlash');
    if (!accepted) return;
  }
  clearTimer(); clearAutoAdvance(); loading(auto ? 'Vaqt tugadi. Natija hisoblanmoqda...' : 'Natija hisoblanmoqda...');
  try { const result = await api<Result>(`/api/attempts/${currentAttempt.id}/finish`, { method: 'POST' }); showResult(result); }
  catch (error) { toast(error instanceof Error ? error.message : String(error)); renderAttempt(); }
}

function evaluation(percentage: number): string {
  if (percentage >= 90) return 'Ajoyib natija!';
  if (percentage >= 70) return 'Yaxshi natija!';
  if (percentage >= 50) return 'Yomon emas!';
  return "Ko'proq mashq qiling";
}

function showResult(result: Result): void {
  setBack(() => void showHome());
  const minutes = Math.floor(result.spent_seconds / 60); const seconds = result.spent_seconds % 60;
  const isClassifier = result.test_mode === 'classifier';
  const topics = result.topic_stats?.length ? `<div class="topic-results">${result.topic_stats.map(item => `<div><span>${escapeHtml(item.topic)}</span><b>${item.correct}/${item.total} (${item.percentage}%)</b></div>`).join('')}</div>` : '';
  app.innerHTML = `<main class="page result-page"><section class="result-card"><div class="result-emoji">${isClassifier ? 'OK' : result.percentage >= 70 ? 'OK' : '!'}</div><h1>${escapeHtml(result.test_name)}</h1><div class="score-ring" style="--score:${result.percentage}"><div><strong>${isClassifier ? result.answered : `${result.percentage}%`}</strong><span>${isClassifier ? 'belgilandi' : 'natija'}</span></div></div><h2>${isClassifier ? 'Ajratish yakunlandi' : evaluation(result.percentage)}</h2><div class="result-stats"><div><span>T</span><strong>${result.correct}</strong><small>${isClassifier ? 'Tushgan' : "To'g'ri"}</small></div><div><span>N</span><strong>${result.incorrect}</strong><small>${isClassifier ? 'Tushmagan' : "Noto'g'ri"}</small></div><div><span>J</span><strong>${result.unanswered}</strong><small>Javobsiz</small></div><div><span>V</span><strong>${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}</strong><small>Vaqt</small></div></div>${isClassifier ? '' : topics}<div class="result-actions">${!isClassifier && result.review?.length ? '<button class="secondary" id="review-result">Javoblarni ko‘rish</button>' : ''}${!isClassifier && result.incorrect + result.unanswered > 0 ? '<button class="primary" id="retry-mistakes">Xatolarni qayta ishlash</button>' : ''}<button class="secondary" id="share-result">Natijani rasm qilish</button><button class="primary" id="retry-test">Qayta ishlash</button><button class="ghost" id="home">Bosh sahifa</button></div></section></main>`;
  document.querySelector('#review-result')?.addEventListener('click', () => showReviewItems(result.review || []));
  document.querySelector('#share-result')?.addEventListener('click', () => shareResultImage(result));
  document.querySelector('#retry-mistakes')?.addEventListener('click', async () => {
    loading('Xato savollar tayyorlanmoqda...');
    try {
      currentAttempt = await api<Attempt>(`/api/attempts/${result.attempt_id}/mistakes`, { method: 'POST' });
      currentIndex = 0;
      renderAttempt();
    } catch (error) {
      toast(error instanceof Error ? error.message : String(error));
      showResult(result);
    }
  });
  document.querySelector('#retry-test')?.addEventListener('click', async () => {
    if (!currentAttempt) return; const tests = await api<TestItem[]>('/api/tests'); const test = tests.find(item => item.id === currentAttempt!.test_id); if (test) await startTest(test.id, test);
  });
  document.querySelector('#home')?.addEventListener('click', () => showHome());
}

async function shareResultImage(result: Result): Promise<void> {
  const canvas = document.createElement('canvas');
  canvas.width = 1080; canvas.height = 1350;
  const ctx = canvas.getContext('2d')!;
  const gradient = ctx.createLinearGradient(0, 0, canvas.width, canvas.height);
  gradient.addColorStop(0, '#2563eb'); gradient.addColorStop(1, '#7c3aed');
  ctx.fillStyle = gradient; ctx.fillRect(0, 0, canvas.width, canvas.height);
  ctx.fillStyle = 'rgba(255,255,255,.12)';
  for (let i = 0; i < 9; i += 1) { ctx.beginPath(); ctx.arc(120 + i * 120, 180 + (i % 3) * 120, 52, 0, Math.PI * 2); ctx.fill(); }
  ctx.fillStyle = '#ffffff'; roundRect(ctx, 90, 120, 900, 1110, 42); ctx.fill();
  ctx.fillStyle = '#0f172a'; ctx.font = '800 48px Inter, Arial'; ctx.fillText('Bojxona toifa testlari', 150, 210);
  ctx.fillStyle = '#64748b'; ctx.font = '500 30px Inter, Arial'; ctx.fillText(result.test_name, 150, 265);
  ctx.fillStyle = '#2563eb'; ctx.font = '900 150px Inter, Arial'; ctx.textAlign = 'center'; ctx.fillText(`${result.percentage}%`, 540, 500);
  ctx.fillStyle = '#0f172a'; ctx.font = '800 42px Inter, Arial'; ctx.fillText(evaluation(result.percentage), 540, 575);
  ctx.textAlign = 'left';
  const stats = [['To‘g‘ri', result.correct], ['Noto‘g‘ri', result.incorrect], ['Javobsiz', result.unanswered], ['Jami', result.total]];
  stats.forEach((item, index) => {
    const x = 150 + (index % 2) * 390; const y = 690 + Math.floor(index / 2) * 145;
    ctx.fillStyle = '#f1f5f9'; roundRect(ctx, x, y, 330, 105, 22); ctx.fill();
    ctx.fillStyle = '#64748b'; ctx.font = '500 26px Inter, Arial'; ctx.fillText(item[0] as string, x + 28, y + 38);
    ctx.fillStyle = '#0f172a'; ctx.font = '900 42px Inter, Arial'; ctx.fillText(String(item[1]), x + 28, y + 82);
  });
  ctx.fillStyle = '#334155'; ctx.font = '500 28px Inter, Arial'; ctx.fillText('Natija rasmi Mini App orqali yaratildi', 150, 1080);
  ctx.fillStyle = '#94a3b8'; ctx.font = '500 24px Inter, Arial'; ctx.fillText(new Date().toLocaleString('uz-UZ'), 150, 1124);
  const blob = await new Promise<Blob | null>(resolve => canvas.toBlob(resolve, 'image/png', .95));
  if (!blob) return toast('Rasm yaratib bo‘lmadi');
  const file = new File([blob], 'test-natija.png', { type: 'image/png' });
  if (navigator.canShare?.({ files: [file] })) {
    await navigator.share({ title: 'Test natijam', text: `${result.test_name}: ${result.percentage}%`, files: [file] });
    return;
  }
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a'); link.href = url; link.download = 'test-natija.png'; link.click();
  URL.revokeObjectURL(url);
  toast('Natija rasmi yuklandi');
}

function roundRect(ctx: CanvasRenderingContext2D, x: number, y: number, w: number, h: number, r: number): void {
  ctx.beginPath(); ctx.moveTo(x + r, y); ctx.arcTo(x + w, y, x + w, y + h, r); ctx.arcTo(x + w, y + h, x, y + h, r); ctx.arcTo(x, y + h, x, y, r); ctx.arcTo(x, y, x + w, y, r); ctx.closePath();
}

function showReviewItems(review: ReviewItem[]): void {
  setBack(() => void showHome());
  app.innerHTML = `<main class="page review-page"><header class="section-title"><h1>Javoblar tahlili</h1><span>${review.length} ta</span></header><div class="review-list">${review.map(item => `<article class="review-card ${item.is_correct ? 'ok' : 'bad'}"><div class="review-number">${item.order_index}</div><h3>${escapeHtml(item.question_text)}</h3>${item.answers.map(answer => `<div class="review-answer ${answer.correct ? 'correct' : answer.id === item.selected_answer_id ? 'wrong' : ''}">${answer.correct ? 'To‘g‘ri:' : answer.id === item.selected_answer_id ? 'Siz tanlagan:' : '-'} ${escapeHtml(answer.text)}</div>`).join('')}${item.explanation ? `<p class="review-explanation">${escapeHtml(item.explanation)}</p>` : ''}</article>`).join('')}</div><button class="primary wide" id="review-home">Bosh sahifaga qaytish</button></main>`;
  document.querySelector('#review-home')?.addEventListener('click', () => showHome());
}

async function bootstrap(): Promise<void> {
  applyTelegramTheme();
  try { await authenticate(); await showHome(); }
  catch (error) { showFatal(error); }
}

void bootstrap();
