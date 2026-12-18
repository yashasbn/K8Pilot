import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import axios from 'axios'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import ManifestModal from './ManifestModal'

vi.mock('axios', async (importOriginal) => {
  const actual = await importOriginal<typeof import('axios')>()
  return { default: { ...actual.default, get: vi.fn(), post: vi.fn() } }
})

const mockedAxios = vi.mocked(axios, true)

function renderModal() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <ManifestModal isOpen onClose={() => {}} kind="Deployment" name="web" namespace="shop" />
    </QueryClientProvider>,
  )
}

describe('ManifestModal', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    mockedAxios.get.mockResolvedValue({ data: { yaml: 'apiVersion: apps/v1\nkind: Deployment\n' } })
  })

  it('sends a dry-run for the edited manifest and shows the server result', async () => {
    mockedAxios.post.mockResolvedValue({ data: { message: 'Dry-run succeeded' } })
    const user = userEvent.setup()
    renderModal()

    await user.click(await screen.findByRole('button', { name: /edit yaml/i }))
    await user.click(screen.getByRole('button', { name: /dry-run/i }))

    expect(await screen.findByText('Dry-run succeeded')).toBeInTheDocument()
    expect(mockedAxios.post).toHaveBeenCalledWith('/api/actions/apply-yaml', {
      manifest: 'apiVersion: apps/v1\nkind: Deployment\n',
      namespace: 'shop',
      dry_run: true,
    })
  })

  it('surfaces the API error detail when apply validation fails', async () => {
    mockedAxios.post.mockRejectedValue({ response: { data: { detail: 'Invalid YAML: mapping values' } } })
    const user = userEvent.setup()
    renderModal()

    await user.click(await screen.findByRole('button', { name: /edit yaml/i }))
    await user.click(screen.getByRole('button', { name: /dry-run/i }))

    expect(await screen.findByText('Invalid YAML: mapping values')).toBeInTheDocument()
  })
})
