import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { taskKeys } from '@/api/hooks/keys';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { DemoSourceUpload } from './DemoSourceUpload';
import { useTask } from '@/api/hooks';
import { getTask, parseSubmissions } from '@/api/tasks';
import { getGradingSetup } from '@/api/gradingSetup';
import { preflightProblemSource, startQuestionPreparation } from '@/api/problemSources';
import { fixtureFile } from '@/lib/frontierFixtures';
import { useWorkflowInput } from '@/api/workflowInputs';
import { beginFrontierSession, setFrontierExitPending } from '@/lib/frontierSession';
const state = vi.hoisted(() => ({ locale: 'en-US', language: 'en' as string | null }));
vi.mock('@/api/hooks', () => ({ useTask: vi.fn() }));
vi.mock('@/api/tasks', () => ({ getTask: vi.fn(), parseSubmissions: vi.fn() }));
vi.mock('@/api/gradingSetup', () => ({ getGradingSetup: vi.fn() }));
vi.mock('@/api/problemSources', () => ({ preflightProblemSource: vi.fn(), startQuestionPreparation: vi.fn() }));
vi.mock('@/api/workflowInputs', () => ({ useWorkflowInput: vi.fn() }));
vi.mock('@/lib/frontierFixtures', async original => ({ ...await original<object>(), fixtureFile: vi.fn() }));
vi.mock('@/i18n/I18nProvider', () => ({ useI18n: () => ({ locale: state.locale }) }));
vi.mock('@/components/new-task/NewTaskStepper', () => ({ NewTaskStepper: () => null }));
vi.mock('@/hooks/useTaskContentLanguage', () => ({ useTaskContentLanguage: () => ({ language: state.language, error: null, retry: vi.fn() }) }));
function mount(stage: 'questions' | 'submissions') {
  const queries = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  for (const key of [taskKeys.detail('demo'), taskKeys.state('demo')]) {
    queries.setQueryData(key, { status: stage === 'questions' ? 'draft' : 'problems_ready' });
  }
  return { queries, ...render(<QueryClientProvider client={queries}><MemoryRouter initialEntries={['/tasks/demo/upload']}><Routes>
    <Route path='/tasks/:taskId/upload' element={<DemoSourceUpload stage={stage} />} />
    <Route path='/tasks/:taskId/:stage/progress' element={<p>Recognition progress</p>} />
    <Route path='/tasks/:taskId/submissions' element={<p>Submission review</p>} />
  </Routes></MemoryRouter></QueryClientProvider>) };
}
describe('fixed Demo uploads', () => {
  beforeEach(() => {
    vi.clearAllMocks(); state.locale = 'en-US'; state.language = 'en';
    beginFrontierSession('synthetic-token', 'synthetic-owner'); setFrontierExitPending(false);
    vi.mocked(useTask).mockReturnValue({ data: { status: 'problems_ready', workflow_revision: 7, problem_count: 4, student_count: 0 } } as any);
    vi.mocked(getTask).mockResolvedValue({ workflow_revision: 7 } as any);
    vi.mocked(getGradingSetup).mockResolvedValue({ available_experts: [{ provider_id: 'shared', enabled: true }] } as any);
    vi.mocked(fixtureFile).mockResolvedValue(new File(['synthetic'], 'source.zip'));
    vi.mocked(preflightProblemSource).mockResolvedValue({ source_token: 'source', workflow_revision: 8 } as any);
    vi.mocked(parseSubmissions).mockResolvedValue({ status: 'started' } as any);
    vi.mocked(startQuestionPreparation).mockResolvedValue({ status: 'started' } as any);
    vi.mocked(useWorkflowInput).mockReturnValue({ data: { input: null } } as any);
  });
  it.each(['en-US', 'zh-CN'])('preloads fixed submissions, then uses the normal recognition API (%s)', async locale => {
    state.locale = locale; const { container, queries } = mount('submissions');
    expect(screen.getByText('submissions_raw.zip')).toBeVisible();
    expect(container.querySelector('input[type=file]')).toBeNull();
    expect(screen.getByRole('button', { name: /cannot be replaced|不可替换/ })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: /Recognize Submissions|开始识别作答/ }));
    await screen.findByText('Recognition progress');
    expect(queries.getQueryData(taskKeys.detail('demo'))).toMatchObject({ status: 'parsing_submissions' });
    expect(queries.getQueryData(taskKeys.state('demo'))).toMatchObject({ status: 'parsing_submissions' });
    expect(vi.mocked(parseSubmissions).mock.calls[0][0]).toEqual(expect.objectContaining({ taskId: 'demo', identityMode: 'filename', recognitionProviderId: 'shared', expectedWorkflowRevision: 7 }));
  });
  it('preflights the fixed question file with an explicit score policy', async () => {
    vi.mocked(useTask).mockReturnValue({ data: { status: 'draft', problem_count: 0 } } as any);
    mount('questions'); fireEvent.click(screen.getByRole('button', { name: 'Prepare Questions' }));
    await screen.findByText('Recognition progress');
    expect(vi.mocked(startQuestionPreparation).mock.calls[0][0]).toEqual(expect.objectContaining({ sourceTokens: ['source'], expectedWorkflowRevision: 8, scorePolicy: { mode: 'per_question', perQuestionText: expect.stringContaining('Q4: 10') } }));
  });
  it('keeps already recognized answers and never uploads them again', async () => {
    vi.mocked(useTask).mockReturnValue({ data: { status: 'submissions_ready', problem_count: 4, student_count: 4 } } as any);
    mount('submissions'); fireEvent.click(screen.getByRole('button', { name: 'Review Submissions' }));
    await screen.findByText('Submission review'); expect(parseSubmissions).not.toHaveBeenCalled(); expect(fixtureFile).not.toHaveBeenCalled();
  });
  it.each(['questions', 'submissions'] as const)('opens a paused %s run without starting over or waiting for defaults', async stage => {
    state.language = null;
    const task = stage === 'questions' ? { status: 'problems_paused', extract_job_id: 'run' }
      : { status: 'submissions_paused', parse_job_id: 'run', problem_count: 4 };
    vi.mocked(useTask).mockReturnValue({ data: { ...task, last_failed_job_id: 'run' } } as any);
    mount(stage);
    fireEvent.click(screen.getByRole('button', { name: 'View recognition and recovery' }));
    await screen.findByText('Recognition progress');
    expect(fixtureFile).not.toHaveBeenCalled();
    expect(getGradingSetup).not.toHaveBeenCalled();
  });
  it('shows the submitted generation language when returning to prepared questions', () => {
    vi.mocked(useTask).mockReturnValue({ data: { status: 'problems_ready', problem_count: 4, extract_job_id: 'prepared' } } as any);
    vi.mocked(useWorkflowInput).mockReturnValue({ data: { input: { generation_language: 'zh' } } } as any);
    mount('questions');
    expect(screen.getByRole('combobox', { name: 'Generation language' })).toHaveValue('zh');
    expect(screen.getByRole('combobox', { name: 'Generation language' })).toBeDisabled();
    expect(useWorkflowInput).toHaveBeenCalledWith('demo', 'problems', true);
  });
  it('does not launch recognition after the guest exits during setup', async () => {
    let finish!: (value: any) => void;
    vi.mocked(getGradingSetup).mockReturnValue(new Promise(resolve => { finish = resolve; }));
    mount('submissions'); fireEvent.click(screen.getByRole('button', { name: 'Recognize Submissions' }));
    await waitFor(() => expect(getGradingSetup).toHaveBeenCalled());
    setFrontierExitPending(true); finish({ available_experts: [{ provider_id: 'shared', enabled: true }] });
    await waitFor(() => expect(screen.getByRole('button', { name: 'Recognize Submissions' })).toBeEnabled());
    expect(parseSubmissions).not.toHaveBeenCalled(); expect(fixtureFile).not.toHaveBeenCalled();
  });
});
