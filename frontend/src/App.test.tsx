import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import axios from 'axios'
import { expect, it, vi } from 'vitest'
import App from './App'

vi.mock('axios', async (importOriginal) => {
  const actual = await importOriginal<typeof import('axios')>()
  return { default: { ...actual.default, get: vi.fn() } }
})

it('keeps navigation available while loading routes and preserves cluster context', async () => {
  window.history.replaceState({}, '', '/')
  vi.mocked(axios.get).mockImplementation(async (url) => {
    if (url === '/api/cluster/contexts') {
      return { data: { contexts: ['test-cluster'], active_context: 'test-cluster', read_only: true } }
    }
    return { data: {} }
  })
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const user = userEvent.setup()
  render(<QueryClientProvider client={client}><App /></QueryClientProvider>)

  expect(await screen.findByText('Cluster Dashboard')).toBeInTheDocument()
  expect(await screen.findByText('Read-only mode')).toBeInTheDocument()
  await user.click(screen.getByRole('link', { name: 'Workloads' }))
  expect(await screen.findByRole('heading', { name: 'Workloads' })).toBeInTheDocument()
  expect(screen.getByRole('link', { name: 'Dashboard' })).toBeInTheDocument()
  expect(screen.getByText('Read-only mode')).toBeInTheDocument()
})

it('shows normal events by default and restores them after filtering warnings', async () => {
  window.history.replaceState({}, '', '/')
  vi.mocked(axios.get).mockImplementation(async (url) => {
    if (!url.startsWith('/api/cluster/events?')) return { data: {} }
    const type = new URL(url, window.location.origin).searchParams.get('type')
    const events = [
      { type: 'Normal', reason: 'Scheduled' },
      { type: 'Warning', reason: 'BackOff' },
    ]
    return { data: { events: events.filter(e => !type || type === '_all' || e.type === type) } }
  })
  const user = userEvent.setup()
  render(<QueryClientProvider client={new QueryClient()}><App /></QueryClientProvider>)

  expect(await screen.findByText('Scheduled')).toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: 'Warnings Only' }))
  expect(await screen.findByText('BackOff')).toBeInTheDocument()
  expect(screen.queryByText('Scheduled')).not.toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: 'All Events' }))
  expect(await screen.findByText('Scheduled')).toBeInTheDocument()
})
