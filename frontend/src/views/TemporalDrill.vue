<template>
  <section class="page temporal-drill">
    <header class="page-head">
      <div>
        <h2>观测时间精度迁移演练</h2>
        <p class="page-desc">
          9 月 15 日川金丝猴观测双版本场景：日期粒度原记录签认全天评估并排入下一班复查，
          14:00 补录并发到达、重复回执幂等、上午到达证明核验。
        </p>
      </div>
      <button class="drill-run-btn" :disabled="running" @click="runDrill">
        {{ running ? '演练执行中…' : report ? '重新运行演练' : '运行迁移演练' }}
      </button>
    </header>

    <div v-if="loadError" class="error-text drill-error">{{ loadError }}</div>

    <!-- 旧接口并行对照 -->
    <section class="cross-section legacy-panel">
      <h3>新旧接口日期并行对照（同一条 legacy:observation:1）</h3>
      <div v-if="legacyLoading" class="loading">正在读取旧接口…</div>
      <div v-else class="legacy-grid">
        <div class="legacy-card">
          <span class="stat-label">旧通用接口 GET /api/observation/1</span>
          <strong class="legacy-date">{{ legacyOld?.['观测时间'] ?? '—' }}</strong>
          <span class="legacy-meta">{{ legacyOld?.['观测物种'] }} · {{ legacyOld?.['发现位置'] }}</span>
        </div>
        <div class="legacy-arrow">→</div>
        <div class="legacy-card">
          <span class="stat-label">新并行投影 GET /api/temporal/observations/…/legacy</span>
          <strong class="legacy-date">{{ legacyNew?.legacy?.['观测时间'] ?? '—' }}</strong>
          <span class="legacy-meta">SQLite 迁移快照，原日期粒度不变</span>
        </div>
      </div>
    </section>

    <div v-if="running" class="loading drill-loading">
      正在执行迁移、并发到达、核准与全部断言（含真实多线程）…
    </div>

    <template v-if="report">
      <!-- 总览横幅 -->
      <section class="drill-banner" :class="report.passed ? 'is-pass' : 'is-fail'">
        <div class="banner-main">
          <span class="banner-icon">{{ report.passed ? '✅' : '❌' }}</span>
          <div>
            <strong>{{ report.passed ? '演练全部通过' : '演练存在失败断言' }}</strong>
            <p>
              断言 {{ passedCount }}/{{ report.checks.length }} 通过 ·
              数据库 {{ report.db_path }} ·
              {{ report.started_at }} → {{ report.finished_at }}
            </p>
          </div>
        </div>
        <div v-if="report.thread_errors.length" class="banner-errors">
          并发线程异常：{{ report.thread_errors.join('；') }}
        </div>
      </section>

      <!-- 三个场景结论 -->
      <section class="cross-section">
        <h3>场景结论</h3>
        <div class="answer-grid">
          <article v-for="item in answerCards" :key="item.key" class="answer-card"
                   :class="item.ok ? 'is-ok' : 'is-no'">
            <span class="answer-mark">{{ item.ok ? '✓' : '✗' }}</span>
            <div>
              <h4>{{ item.title }}</h4>
              <p>{{ item.detail }}</p>
            </div>
          </article>
        </div>
        <ul class="verdict-lines">
          <li v-for="(line, idx) in verdictTexts" :key="idx">{{ line }}</li>
        </ul>
      </section>

      <!-- 步骤 -->
      <section class="cross-section">
        <h3>演练步骤（{{ report.steps.length }}）</h3>
        <ol class="step-list">
          <li v-for="step in report.steps" :key="step.title" class="step-item">
            <h4>{{ step.title }}</h4>
            <p v-for="(obs, i) in step.observations" :key="i" class="step-obs">{{ obs }}</p>
          </li>
        </ol>
      </section>

      <!-- 断言清单 -->
      <section class="cross-section">
        <h3>断言核对（{{ report.checks.length }}）</h3>
        <ul class="check-list">
          <li v-for="(check, idx) in report.checks" :key="idx"
              class="check-item" :class="check.passed ? 'is-pass' : 'is-fail'">
            <span class="check-badge">{{ check.passed ? 'PASS' : 'FAIL' }}</span>
            <span class="check-name">{{ String(idx + 1).padStart(2, '0') }} · {{ check.name }}</span>
            <span v-if="!check.passed" class="check-detail">
              期望 {{ formatValue(check.expected) }}；实际 {{ formatValue(check.actual) }}
              <template v-if="check.detail">（{{ check.detail }}）</template>
            </span>
          </li>
        </ul>
      </section>

      <!-- 原始文本报告 -->
      <details class="cross-section raw-report">
        <summary>查看终端文本报告</summary>
        <pre>{{ drillText }}</pre>
      </details>
    </template>

    <div v-else-if="!running && !loadError" class="loading">
      点击右上角「运行迁移演练」，或在后端执行 <code>make drill</code> /
      <code>python3 scripts/drill_migration.py</code>。
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  loadLegacyObservation,
  loadTemporalLegacyProjection,
  runTemporalDrill,
  type DrillReport,
} from '@/api/backend-service'
import type { EntryRow } from '@/data/types'

const OBS_KEY = 'legacy:observation:1'

const running = ref(false)
const loadError = ref('')
const report = ref<DrillReport | null>(null)
const drillText = ref('')

const legacyLoading = ref(true)
const legacyOld = ref<EntryRow | null>(null)
const legacyNew = ref<{ ok: boolean; legacy: EntryRow } | null>(null)

const passedCount = computed(() => report.value?.checks.filter((c) => c.passed).length ?? 0)

interface AnswerCard {
  key: string
  title: string
  ok: boolean
  detail: string
}

const answerCards = computed<AnswerCard[]>(() => {
  const answers = report.value?.outcomes.answers ?? {}
  const arrangement = String(answers.actual_recheck_arrangement ?? '下一班全天复查')
  return [
    {
      key: 'day',
      title: '全天评估按日粒度即可完成并排入复查',
      ok: Boolean(answers.all_day_assessment_can_finish_at_day_granularity_and_book_next_shift),
      detail: `确认不等待 14:00 核准；实际安排：${arrangement}`,
    },
    {
      key: 'morning-date',
      title: '旧日期值能否证明上午到达',
      ok: Boolean(answers.morning_arrival_provable_from_old_date),
      detail: '仅填日期时精度不足（PRECISION_INSUFFICIENT），不能判断上午',
    },
    {
      key: 'morning-1400',
      title: '14:00 补录能否证明上午到达',
      ok: Boolean(answers.morning_arrival_provable_from_1400),
      detail: '14:00 属于下午时段（OUT_OF_WINDOW），同样不能证明上午',
    },
    {
      key: 'immutable',
      title: '已签认版本与证据精度不可改写',
      ok: Boolean(answers.signed_version_immutable),
      detail: '快照冻结 v1/day；补录只追加 v2，触发器兜底',
    },
    {
      key: 'legacy',
      title: '旧接口日期保持原粒度',
      ok: String(answers.legacy_interface_date ?? '') === '2026-09-15',
      detail: `旧接口观测时间 = ${String(answers.legacy_interface_date ?? '2026-09-15')}`,
    },
  ]
})

const verdictTexts = computed<string[]>(() =>
  (report.value?.outcomes.verdict_lines ?? []).map((line) => line[1] ?? String(line)),
)

function formatValue(value: unknown): string {
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value)
  } catch {
    return String(value)
  }
}

async function runDrill(): Promise<void> {
  running.value = true
  loadError.value = ''
  try {
    const result = await runTemporalDrill()
    report.value = result.report
    drillText.value = result.text
  } catch (error) {
    loadError.value = error instanceof Error ? error.message : '演练执行失败'
  } finally {
    running.value = false
  }
}

async function loadLegacyComparison(): Promise<void> {
  legacyLoading.value = true
  try {
    const [oldRow, newProjection] = await Promise.all([
      loadLegacyObservation(1),
      loadTemporalLegacyProjection(OBS_KEY),
    ])
    legacyOld.value = oldRow
    legacyNew.value = newProjection
  } catch (error) {
    // 后端未启动时不阻塞演练面板；给出可读提示。
    loadError.value = error instanceof Error ? `旧接口对照读取失败：${error.message}` : '旧接口对照读取失败'
  } finally {
    legacyLoading.value = false
  }
}

onMounted(() => {
  void loadLegacyComparison()
})
</script>

<style scoped>
.drill-run-btn {
  background: #1f6feb;
  color: #fff;
  border: none;
  border-radius: 8px;
  padding: 10px 18px;
  font-size: 14px;
  cursor: pointer;
  white-space: nowrap;
}
.drill-run-btn:disabled { opacity: 0.6; cursor: wait; }
.drill-error { margin: 8px 0; }
.drill-loading { padding: 24px; text-align: center; }

.legacy-panel { margin-top: 12px; }
.legacy-grid { display: flex; align-items: stretch; gap: 12px; flex-wrap: wrap; }
.legacy-card {
  flex: 1; min-width: 260px; background: #fff; border: 1px solid var(--border);
  border-radius: 8px; padding: 12px 14px; display: flex; flex-direction: column; gap: 6px;
}
.legacy-date { font-size: 26px; color: #0f766e; font-variant-numeric: tabular-nums; }
.legacy-meta { color: var(--muted); font-size: 12px; }
.legacy-arrow { display: flex; align-items: center; font-size: 22px; color: var(--muted); }

.drill-banner {
  display: flex; justify-content: space-between; align-items: center; gap: 16px;
  border-radius: 10px; padding: 16px 18px; margin: 12px 0; border: 1px solid;
}
.drill-banner.is-pass { background: #ecfdf3; border-color: #abefc6; }
.drill-banner.is-fail { background: #fef3f2; border-color: #fecdca; }
.banner-main { display: flex; gap: 12px; align-items: center; }
.banner-icon { font-size: 28px; }
.banner-main strong { font-size: 17px; }
.banner-main p { margin: 4px 0 0; color: var(--muted); font-size: 12px; }
.banner-errors { color: #b42318; font-size: 13px; max-width: 40%; }

.answer-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 10px; }
.answer-card {
  display: flex; gap: 10px; background: #fff; border: 1px solid var(--border);
  border-radius: 8px; padding: 12px;
}
.answer-card.is-ok { border-left: 4px solid #12b76a; }
.answer-card.is-no { border-left: 4px solid #f04438; }
.answer-mark {
  width: 24px; height: 24px; border-radius: 50%; color: #fff; flex: none;
  display: inline-flex; align-items: center; justify-content: center; font-weight: 700;
}
.is-ok .answer-mark { background: #12b76a; }
.is-no .answer-mark { background: #f04438; }
.answer-card h4 { margin: 0 0 4px; font-size: 14px; }
.answer-card p { margin: 0; font-size: 12.5px; color: #475467; line-height: 1.5; }
.verdict-lines { margin: 12px 0 0; padding-left: 0; list-style: none; }
.verdict-lines li { font-size: 13px; line-height: 1.7; white-space: pre-wrap; }

.step-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 10px; }
.step-item { background: #fff; border: 1px solid var(--border); border-radius: 8px; padding: 10px 14px; }
.step-item h4 { margin: 0 0 6px; font-size: 14px; color: #1d4ed8; }
.step-obs { margin: 2px 0; font-size: 12.5px; color: #344054; line-height: 1.6; }

.check-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 6px; }
.check-item {
  background: #fff; border: 1px solid var(--border); border-radius: 6px;
  padding: 8px 12px; display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap;
}
.check-badge {
  font-size: 11px; font-weight: 700; letter-spacing: 0.5px; border-radius: 4px;
  padding: 2px 7px; color: #fff; flex: none;
}
.check-item.is-pass .check-badge { background: #12b76a; }
.check-item.is-fail .check-badge { background: #f04438; }
.check-name { font-size: 13px; }
.check-detail { font-size: 12px; color: #b42318; width: 100%; }

.raw-report summary { cursor: pointer; font-size: 14px; font-weight: 600; padding: 4px 0; }
.raw-report pre {
  background: #101828; color: #d1e9ff; border-radius: 8px; padding: 14px;
  font-size: 12px; line-height: 1.55; overflow-x: auto; white-space: pre;
}
code { background: #eef2f7; border-radius: 4px; padding: 1px 5px; font-size: 12px; }
</style>
