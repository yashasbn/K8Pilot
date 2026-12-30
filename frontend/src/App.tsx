import { lazy } from 'react'
import { BrowserRouter, Routes, Route } from 'react-router-dom'
import Layout from './components/Layout'

const Dashboard = lazy(() => import('./pages/Dashboard'))
const Pods = lazy(() => import('./pages/Pods'))
const Workloads = lazy(() => import('./pages/Workloads'))
const Networking = lazy(() => import('./pages/Networking'))
const AuditLogs = lazy(() => import('./pages/AuditLogs'))
const Incidents = lazy(() => import('./pages/Incidents'))
const AIChat = lazy(() => import('./pages/AIChat'))

function App() {
  return (
    <BrowserRouter>
      <Routes>
        <Route path="/" element={<Layout />}>
          <Route index element={<Dashboard />} />
          <Route path="pods" element={<Pods />} />
          <Route path="workloads" element={<Workloads />} />
          <Route path="networking" element={<Networking />} />
          <Route path="incidents" element={<Incidents />} />
          <Route path="audit" element={<AuditLogs />} />
          <Route path="ai" element={<AIChat />} />
        </Route>
      </Routes>
    </BrowserRouter>
  )
}

export default App
