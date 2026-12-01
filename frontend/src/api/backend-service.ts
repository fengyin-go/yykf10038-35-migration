import { fetchJson, request } from './client'
import { moduleMeta } from '@/data/modules'
import type { ActionResult, EntryRow, OverviewResult, PageResult } from '@/data/types'

export { moduleMeta }

export async function listEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<PageResult> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}?${query}`)
  if (!response.ok) throw new Error('业务数据读取失败')
  return await response.json()
}

export async function createEntry(
  key: string,
  values: Record<string, string>,
): Promise<ActionResult> {
  const response = await request(`/api/${key}`, {
    method: 'POST',
    body: JSON.stringify({ values }),
  })
  return await response.json()
}

export async function runAction(
  key: string,
  id: number,
  action: string,
): Promise<ActionResult> {
  const response = await request(`/api/${key}/${id}/actions`, {
    method: 'POST',
    body: JSON.stringify({ action }),
  })
  return await response.json()
}

export async function downloadEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<void> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}/export?${query}`)
  if (!response.ok) throw new Error('业务数据导出失败')
  const url = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `${key}.csv`
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

export async function loadOverview(): Promise<OverviewResult> {
  const response = await request('/api/overview')
  if (!response.ok) throw new Error('运营概览读取失败')
  return await response.json()
}

// --- 跨模块联动 API ---

export async function loadCrossDashboard(): Promise<any> {
  const response = await request('/api/cross/dashboard')
  if (!response.ok) throw new Error('跨模块看板读取失败')
  return await response.json()
}

export async function loadRouteObservations(routeId: number): Promise<any> {
  const response = await request(`/api/cross/route/${routeId}/observations`)
  if (!response.ok) throw new Error('路线关联观测加载失败')
  return await response.json()
}

export async function loadRouteIllegalClues(routeId: number): Promise<any> {
  const response = await request(`/api/cross/route/${routeId}/illegal-clues`)
  if (!response.ok) throw new Error('路线关联线索加载失败')
  return await response.json()
}

export async function loadReportSummary(reportId: number): Promise<any> {
  const response = await request(`/api/cross/report/${reportId}/summary`)
  if (!response.ok) throw new Error('报告汇总加载失败')
  return await response.json()
}

// --- 观测时间精度迁移演练 ---

export interface DrillCheck {
  name: string
  passed: boolean
  expected: unknown
  actual: unknown
  detail: string
}

export interface DrillStep {
  title: string
  observations: string[]
}

export interface DrillReport {
  db_path: string
  started_at: string
  finished_at: string
  passed: boolean
  thread_errors: string[]
  steps: DrillStep[]
  checks: DrillCheck[]
  outcomes: {
    credential_id?: string
    day_assessment_id?: string
    morning_assessment_id?: string
    observation_key?: string
    original_version_id?: string
    supplement_version_id?: string
    full_day_schedule_id?: string
    period_schedule_id?: string
    legacy_date?: string
    answers?: Record<string, boolean | string>
    verdict_lines?: Array<[string, string]>
  }
}

export interface TemporalDrillResponse {
  ok: boolean
  passed: boolean
  check_total: number
  check_passed: number
  report: DrillReport
  text: string
}

export async function runTemporalDrill(): Promise<TemporalDrillResponse> {
  const response = await request('/api/temporal/drill/run', { method: 'POST' })
  if (!response.ok) throw new Error('迁移演练执行失败，请确认后端已启动（make backend）')
  return (await response.json()) as TemporalDrillResponse
}

export async function loadLegacyObservation(id: number): Promise<EntryRow> {
  return await fetchJson<EntryRow>(`/api/observation/${id}`)
}

export async function loadTemporalLegacyProjection(
  obsKey: string,
): Promise<{ ok: boolean; legacy: EntryRow }> {
  return await fetchJson<{ ok: boolean; legacy: EntryRow }>(
    `/api/temporal/observations/${obsKey}/legacy`,
  )
}
