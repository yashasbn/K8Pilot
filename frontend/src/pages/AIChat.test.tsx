import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import axios from 'axios'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import AIChat from './AIChat'

vi.mock('axios', async (importOriginal) => {
  const actual = await importOriginal<typeof import('axios')>()
  return { default: { ...actual.default, get: vi.fn(), post: vi.fn() } }
})

const mockedAxios = vi.mocked(axios, true)
const proposal = { action: 'delete_namespace', name: 'shop', confirmation: 'shop', namespace_uid: 'fake', cluster_id: 'fake' }
const preview = { name: 'shop', server: 'cluster.test', uid: 'live', cluster_id: 'reviewed' }

function renderChat(action: Record<string, unknown> = proposal) {
  mockedAxios.get.mockImplementation(async (url) => {
    if (url === '/api/ai/sessions') {
      return { data: { sessions: [{ id: 'a', title: 'First chat' }, { id: 'b', title: 'Second chat' }] } }
    }
    if (url.startsWith('/api/ai/sessions/')) {
      return { data: { messages: [{ role: 'assistant', content: 'Proposal', actions: [action] }] } }
    }
    return { data: {} }
  })
  render(<MemoryRouter><AIChat /></MemoryRouter>)
  return userEvent.setup()
}

describe('AI chat action approval', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    localStorage.clear()
    Element.prototype.scrollIntoView = vi.fn()
  })

  afterEach(() => {
    Reflect.deleteProperty(Element.prototype, 'scrollIntoView')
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
