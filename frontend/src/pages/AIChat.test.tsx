import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import axios from 'axios'
import { MemoryRouter, Outlet, Route, Routes } from 'react-router-dom'
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { ClusterReadOnlyContext } from '../lib/clusterAccess'
import AIChat from './AIChat'

vi.mock('axios', async (importOriginal) => {
  const actual = await importOriginal<typeof import('axios')>()
  return { default: { ...actual.default, get: vi.fn(), post: vi.fn() } }
})

const mockedAxios = vi.mocked(axios, true)
const review = vi.fn<(url: string, params: unknown) => Promise<unknown>>()
const proposal = { action: 'delete_namespace', name: 'shop', confirmation: 'shop', namespace_uid: 'fake', cluster_id: 'fake' }
const preview = { name: 'shop', server: 'cluster.test', uid: 'live', cluster_id: 'reviewed' }
const pod = { name: 'web-0', namespace: 'shop' }
const identity = { pod_uid: 'original', cluster_id: 'reviewed' }
const deletion = { action: 'delete_pod', ...pod, observed_pod: identity }

function renderChat(action: Record<string, unknown> | Record<string, unknown>[] = proposal, readOnly = false, content = 'Proposal') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  mockedAxios.get.mockImplementation(async (url, config) => {
    if (url === '/api/ai/sessions') {
      return { data: { sessions: [{ id: 'a', title: 'First chat' }, { id: 'b', title: 'Second chat' }] } }
    }
    if (url.startsWith('/api/ai/sessions/')) {
      return { data: { messages: [{ role: 'assistant', content, actions: Array.isArray(action) ? action : [action] }] } }
    }
    if (url.endsWith('-access')) return { data: await review(url, config?.params) }
    return { data: {} }
  })
  const page = (context: string) => (
    <QueryClientProvider client={client}>
      <ClusterReadOnlyContext.Provider value={readOnly}>
        <MemoryRouter>
          <Routes>
            <Route element={<Outlet context={context} />}>
              <Route index element={<AIChat />} />
            </Route>
          </Routes>
        </MemoryRouter>
      </ClusterReadOnlyContext.Provider>
    </QueryClientProvider>
  )
  const { rerender } = render(page('first-cluster'))
  return { ...userEvent.setup(), switchContext: () => rerender(page('second-cluster')) }
}

describe('AI chat action approval', () => {
  // React can flush pending scroll effects during the shared afterEach cleanup.
  beforeAll(() => {
    Element.prototype.scrollIntoView = vi.fn()
  })

  afterAll(() => {
    Reflect.deleteProperty(Element.prototype, 'scrollIntoView')
  })

  beforeEach(() => {
    vi.resetAllMocks()
    localStorage.clear()
  })

  it('keeps saved actions and YAML visible without allowing writes in read-only mode', async () => {
    renderChat({ action: 'restart', deployment: 'web' }, true, '```yaml\nkind: Service\n```')
    expect(await screen.findByRole('button', { name: 'Confirm & Run' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Copy' })).toBeEnabled()
    expect(screen.queryByRole('button', { name: 'Apply to Cluster' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Deny' })).toBeEnabled()
    expect(review).not.toHaveBeenCalled()
  })

  it('keeps namespace review read-only even after the live identity is available', async () => {
    mockedAxios.post.mockResolvedValueOnce({ data: preview })
    const user = renderChat(proposal, true)
    await user.click(await screen.findByRole('button', { name: 'Review deletion' }))
    expect(await screen.findByText('cluster.test')).toBeInTheDocument()
    expect(screen.queryByRole('textbox', { name: /type shop/i })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Delete namespace' })).not.toBeInTheDocument()
  })

  it('still allows log requests in read-only mode', async () => {
    const logs = { action: 'get_logs', name: 'worker' }
    mockedAxios.post.mockResolvedValue({ data: { status: 'success', message: 'Pod logs' } })
    const user = renderChat(logs, true)
    await user.click(await screen.findByRole('button', { name: 'Confirm & Run' }))
    expect(mockedAxios.post).toHaveBeenCalledWith('/api/ai/execute-action', logs)
    expect(review).not.toHaveBeenCalled()
  })

  it('discards saved approval fields and requires an exact typed name after a live review', async () => {
    mockedAxios.post.mockResolvedValueOnce({ data: preview })
      .mockResolvedValueOnce({ data: { status: 'success', message: 'Deletion requested' } })
    const user = renderChat()
    const review = await screen.findByRole('button', { name: 'Review deletion' })
    expect(screen.queryByRole('button', { name: 'Confirm & Run' })).not.toBeInTheDocument()
    expect(mockedAxios.post).not.toHaveBeenCalled()
    await user.click(review)
    expect(mockedAxios.post).toHaveBeenCalledWith('/api/ai/namespace-deletion-preview', { name: 'shop' })
    expect(await screen.findByText('cluster.test')).toBeInTheDocument()
    expect(screen.getByText(/cannot be undone/i)).toHaveTextContent(/all resources/i)
    const input = screen.getByRole('textbox', { name: /type shop/i })
    const remove = screen.getByRole('button', { name: 'Delete namespace' })
    expect(input).toHaveValue('')
    expect(remove).toBeDisabled()
    await user.type(input, 'shop ')
    expect(remove).toBeDisabled()
    await user.keyboard('{Backspace}')
    await user.click(remove)
    expect(mockedAxios.post).toHaveBeenLastCalledWith('/api/ai/execute-action', {
      action: 'delete_namespace', name: 'shop', namespace_uid: 'live', cluster_id: 'reviewed',
    }, { headers: { 'X-Confirm-Namespace': 'shop' } })
    expect(await screen.findByText(/Deletion requested/)).toBeInTheDocument()
  })

  it('does not transfer approval to an identical proposal in another session', async () => {
    mockedAxios.post.mockResolvedValue({ data: preview })
    const user = renderChat()
    await user.click(await screen.findByRole('button', { name: 'Review deletion' }))
    await user.type(await screen.findByRole('textbox', { name: /type shop/i }), 'shop')
    await user.click(screen.getByText('Second chat'))
    await screen.findByRole('button', { name: 'Review deletion' })
    expect(screen.queryByRole('button', { name: 'Delete namespace' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Deny' }))
    expect(mockedAxios.post).toHaveBeenCalledTimes(1)
  })

  it('shows a failed review without offering execution', async () => {
    mockedAxios.post.mockRejectedValue({ isAxiosError: true, response: { data: { detail: 'Protected namespace' } } })
    const user = renderChat({ action: 'delete_namespace', name: 'default' })
    await user.click(await screen.findByRole('button', { name: 'Review deletion' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('Protected namespace')
    expect(screen.queryByRole('button', { name: 'Delete namespace' })).not.toBeInTheDocument()
  })

  it('keeps the normal confirmation path for a rollout restart', async () => {
    const restart = { action: 'restart', deployment: 'web', namespace: 'shop' }
    review.mockResolvedValue({ scale: false, restart: true })
    mockedAxios.post.mockResolvedValue({ data: { status: 'success', message: 'Restart requested' } })
    const user = renderChat(restart)
    const run = await screen.findByRole('button', { name: 'Confirm & Run' })
    await waitFor(() => expect(run).toBeEnabled())
    await user.click(run)
    expect(mockedAxios.post).toHaveBeenCalledWith('/api/ai/execute-action', restart)
    expect(await screen.findByText(/Restart requested/)).toBeInTheDocument()
  })

  it('checks scale separately from restart for the actual Deployment and shows the default namespace', async () => {
    review.mockResolvedValue({ scale: true, restart: false })
    mockedAxios.post.mockResolvedValue({ data: { status: 'success', message: 'Scaled' } })
    const user = renderChat([
      { action: 'scale', deployment: 'web', replicas: 0, allowed: false },
      { action: 'restart', deployment: 'web', allowed: true },
    ])
    expect(await screen.findByText('Restart not allowed')).toBeVisible()
    expect(review).toHaveBeenCalledExactlyOnceWith('/api/cluster/workload-access', {
      kind: 'Deployment', namespace: 'default', name: 'web',
    })
    expect(screen.getAllByText('default')).toHaveLength(2)
    const [scale, restart] = screen.getAllByRole('button', { name: 'Confirm & Run' })
    expect(restart).toBeDisabled()
    expect(mockedAxios.post).not.toHaveBeenCalled()
    await user.click(scale)
    expect(mockedAxios.post).toHaveBeenCalledWith('/api/ai/execute-action', {
      action: 'scale', deployment: 'web', namespace: 'default', replicas: 0,
    })
  })

  it('requires deletion, not exec, and drops a saved pod grant on context switch', async () => {
    review.mockResolvedValueOnce({ delete: true, exec: false }).mockResolvedValue({ delete: false, exec: true })
    mockedAxios.post.mockResolvedValue({ data: { ...pod, ...identity } })
    const user = renderChat(deletion)
    const run = await screen.findByRole('button', { name: 'Confirm & Run' })
    await waitFor(() => expect(run).toBeEnabled())
    expect(review).toHaveBeenCalledWith('/api/cluster/pod-access', { name: 'web-0', namespace: 'shop' })
    expect(screen.getByText(/may be permanent/)).toBeVisible()
    user.switchContext()
    expect(screen.getByRole('button', { name: 'Confirm & Run' })).toBeDisabled()
    expect(await screen.findByText('Pod deletion not allowed')).toBeVisible()
    expect(screen.getByText('second-cluster')).toBeVisible()
    await user.click(screen.getByRole('button', { name: 'Deny' }))
    expect(mockedAxios.post).toHaveBeenCalledTimes(1)
    expect(mockedAxios.post.mock.calls[0][0]).toBe('/api/actions/pod-deletion-preview')
  })

  it('only submits the live match for the pod observed by the backend, not saved approval fields', async () => {
    review.mockResolvedValue({ delete: true, exec: false })
    mockedAxios.post.mockResolvedValueOnce({ data: { ...pod, ...identity } })
      .mockResolvedValueOnce({ data: { status: 'success', message: 'Deletion requested' } })
    const user = renderChat({ ...deletion, pod_uid: 'forged', cluster_id: 'other', allowed: true })
    const run = await screen.findByRole('button', { name: 'Confirm & Run' })
    await waitFor(() => expect(run).toBeEnabled())
    expect(mockedAxios.post.mock.calls[0].slice(0, 2)).toEqual(['/api/actions/pod-deletion-preview', pod])
    expect(screen.getByText(/original/)).toBeVisible()
    await user.click(run)
    expect(mockedAxios.post).toHaveBeenLastCalledWith('/api/ai/execute-action', { action: 'delete_pod', ...pod, ...identity })
    expect(await screen.findByText(/Deletion requested/)).toBeVisible()
  })

  it.each([{ pod_uid: 'replacement' }, { cluster_id: 'other' }, { namespace: 'other' }])(
    'refuses a live mismatch even with deletion permission: %o', async change => {
      review.mockResolvedValue({ delete: true, exec: false })
      mockedAxios.post.mockResolvedValue({ data: { ...pod, ...identity, ...change } })
      renderChat(deletion)
      expect(await screen.findByText(/pod or cluster changed/i)).toBeVisible()
      expect(screen.getByRole('button', { name: 'Confirm & Run' })).toBeDisabled()
      expect(screen.getByRole('button', { name: 'Deny' })).toBeEnabled()
    },
  )

  it('does not rebind a legacy name-only proposal even with saved execution fields', async () => {
    review.mockResolvedValue({ delete: true, exec: false })
    renderChat({ action: 'delete_pod', ...pod, ...identity })
    expect(await screen.findByText(/no verified pod identity/i)).toBeVisible()
    expect(screen.getByRole('button', { name: 'Confirm & Run' })).toBeDisabled()
    expect(mockedAxios.post).not.toHaveBeenCalled()
  })

  it('withdraws a grant while rechecking and rejects failed or malformed responses', async () => {
    review.mockResolvedValueOnce({ scale: true, restart: true })
    const user = renderChat({ action: 'restart', deployment: 'web' })
    const run = await screen.findByRole('button', { name: 'Confirm & Run' })
    await waitFor(() => expect(run).toBeEnabled())
    let rejectReview!: (error: Error) => void
    review.mockReturnValueOnce(new Promise((_, reject) => { rejectReview = reject }))
    const refresh = screen.getByRole('button', { name: 'Refresh access' })
    await user.click(refresh)
    expect(await screen.findByText('Checking access...')).toBeVisible()
    expect(run).toBeDisabled()
    rejectReview(new Error('Unavailable'))
    expect(await screen.findByText('Access check failed')).toBeVisible()
    expect(run).toBeDisabled()
    review.mockResolvedValueOnce({ restart: true })
    await user.click(refresh)
    await waitFor(() => expect(refresh).toBeEnabled())
    expect(run).toBeDisabled()
    expect(mockedAxios.post).not.toHaveBeenCalled()
  })

  it('never offers approval or requests access for ambiguous or incomplete proposals', async () => {
    renderChat([
      { action: 'restart', name: 'not-a-deployment' },
      { action: 'scale', deployment: 'web', name: 'other', replicas: 2 },
      { action: 'delete_pod', name: 'web-0', namespace: null },
      { action: 'scale', deployment: 'web', replicas: '0' },
    ])
    const buttons = await screen.findAllByRole('button', { name: 'Confirm & Run' })
    expect(buttons).toHaveLength(4)
    for (const button of buttons) expect(button).toBeDisabled()
    expect(review).not.toHaveBeenCalled()
    expect(mockedAxios.post).not.toHaveBeenCalled()
  })
})
