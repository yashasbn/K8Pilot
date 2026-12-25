import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import axios from 'axios'
import { MemoryRouter } from 'react-router-dom'
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { ClusterReadOnlyContext } from '../lib/clusterAccess'
import AIChat from './AIChat'

vi.mock('axios', async (importOriginal) => {
  const actual = await importOriginal<typeof import('axios')>()
  return { default: { ...actual.default, get: vi.fn(), post: vi.fn() } }
})

const mockedAxios = vi.mocked(axios, true)
const proposal = { action: 'delete_namespace', name: 'shop', confirmation: 'shop', namespace_uid: 'fake', cluster_id: 'fake' }
const preview = { name: 'shop', server: 'cluster.test', uid: 'live', cluster_id: 'reviewed' }

function renderChat(action: Record<string, unknown> = proposal, readOnly = false, content = 'Proposal') {
  mockedAxios.get.mockImplementation(async (url) => {
    if (url === '/api/ai/sessions') {
      return { data: { sessions: [{ id: 'a', title: 'First chat' }, { id: 'b', title: 'Second chat' }] } }
    }
    if (url.startsWith('/api/ai/sessions/')) {
      return { data: { messages: [{ role: 'assistant', content, actions: [action] }] } }
    }
    return { data: {} }
  })
  render(
    <ClusterReadOnlyContext.Provider value={readOnly}>
      <MemoryRouter><AIChat /></MemoryRouter>
    </ClusterReadOnlyContext.Provider>,
  )
  return userEvent.setup()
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
    mockedAxios.post.mockResolvedValue({ data: { status: 'success', message: 'Restart requested' } })
    const user = renderChat(restart)
    await user.click(await screen.findByRole('button', { name: 'Confirm & Run' }))
    expect(mockedAxios.post).toHaveBeenCalledWith('/api/ai/execute-action', restart)
    expect(await screen.findByText(/Restart requested/)).toBeInTheDocument()
  })
})
