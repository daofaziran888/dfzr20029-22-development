<template>
  <section class="page" data-module="batch-triage">
    <header class="page-head">
      <div>
        <h2>批次受理</h2>
        <p class="page-desc">
          按原输入行送审：已经保存的预测、未受理的短文本与各自下一步逐行核对；
          受理结果同步到班次交接清单。单条预测仍在旧工作台办理。
        </p>
      </div>
      <div class="page-actions">
        <a class="btn ghost" href="/desk/index.html">旧工作台（单条预测）</a>
        <button class="btn" data-testid="new-batch" type="button" @click="resetBatch">新开批次</button>
      </div>
    </header>

    <form class="batch-form" @submit.prevent="submit">
      <label class="batch-input-label" for="batch-input">送审文本（每行一条，按原输入行受理）</label>
      <textarea
        id="batch-input"
        v-model="draft"
        data-testid="batch-input"
        rows="5"
        :disabled="busy"
        placeholder="每行一条舆情原文；只有一个字的行会被退回，可修正后单独补发"
      ></textarea>
      <div class="page-actions">
        <button class="btn primary" data-testid="submit-batch" type="submit" :disabled="busy || !draft.trim()">
          {{ busy ? '送审中…' : receipt ? '重试原请求' : '提交批次' }}
        </button>
        <button class="btn" data-testid="check-receipt" type="button" :disabled="busy || !batchKey" @click="recover">
          核对回执
        </button>
      </div>
      <p class="batch-meta">
        批次键：{{ batchKey || '（首次提交时生成）' }}
        <template v-if="receipt"> · 批次号 #{{ receipt.batch_id }} · {{ receipt.status }}</template>
      </p>
    </form>

    <p v-if="notice" class="notice-text" data-testid="notice">{{ notice }}</p>
    <p v-if="errorMessage" class="error-text" data-testid="error">{{ errorMessage }}</p>

    <template v-if="receipt">
      <div class="stat-row">
        <article class="stat-card"><span class="stat-label">原输入行</span><strong class="stat-value">{{ receipt.total }}</strong></article>
        <article class="stat-card"><span class="stat-label">已受理</span><strong class="stat-value">{{ receipt.accepted }}</strong></article>
        <article class="stat-card"><span class="stat-label">未受理</span><strong class="stat-value">{{ receipt.rejected }}</strong></article>
        <article class="stat-card">
          <span class="stat-label">补办名额</span>
          <strong class="stat-value">{{ receipt.makeup.remaining ? '剩 1' : '已用完' }}</strong>
        </article>
      </div>

      <section class="line-group">
        <h3>已经保存的预测</h3>
        <div class="table-scroll">
          <table class="data-table" data-testid="accepted-table">
            <thead>
              <tr><th>行号</th><th>原文</th><th>预测编号</th><th>预测情感</th><th>复核</th><th>下一步</th></tr>
            </thead>
            <tbody>
              <tr v-for="line in acceptedLines" :key="line.line_no" :data-testid="`accepted-${line.line_no}`">
                <td>第 {{ line.line_no }} 行</td>
                <td class="line-text">{{ line.text }}</td>
                <td>#{{ line.id }}</td>
                <td>{{ line.suggested ?? '待人工判断' }}</td>
                <td>{{ line.reviewed ?? '证据待补' }}</td>
                <td>{{ line.next_step }}</td>
              </tr>
              <tr v-if="!acceptedLines.length">
                <td colspan="6" class="empty-state">本批暂无已保存的预测</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section class="line-group">
        <h3>未受理的短文本</h3>
        <div class="table-scroll">
          <table class="data-table" data-testid="rejected-table">
            <thead>
              <tr><th>行号</th><th>原文</th><th>未受理原因</th><th>下一步</th><th>修正补发</th></tr>
            </thead>
            <tbody>
              <tr v-for="line in rejectedLines" :key="line.line_no" :data-testid="`rejected-${line.line_no}`">
                <td>第 {{ line.line_no }} 行</td>
                <td class="line-text">{{ line.text }}</td>
                <td>{{ line.reason ?? '—' }}</td>
                <td>
                  {{ line.next_step }}
                  <span v-if="line.deferred" class="deferred-tag">责任人：{{ line.owner }}</span>
                </td>
                <td>
                  <template v-if="line.resubmittable && !line.deferred">
                    <input
                      v-model="corrections[line.line_no]"
                      :data-testid="`correction-${line.line_no}`"
                      :placeholder="`修正第 ${line.line_no} 行文本`"
                    />
                    <button
                      class="link"
                      type="button"
                      :data-testid="`resubmit-${line.line_no}`"
                      :disabled="busy"
                      @click="resubmit(line.line_no)"
                    >
                      提交修正
                    </button>
                  </template>
                  <span v-else-if="line.deferred">本轮名额已用完，转入下一轮</span>
                  <span v-else>—</span>
                </td>
              </tr>
              <tr v-if="!rejectedLines.length">
                <td colspan="5" class="empty-state">本批全部行均已受理</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>

      <section class="line-group">
        <h3>补办名额</h3>
        <p v-if="receipt.makeup.remaining" class="makeup-free">
          本批还剩一个赶在截点前进入复评的补办名额：可先补全已受理预测的依据，或先交未受理行的修正文，两者不能都占。
        </p>
        <template v-else>
          <p>
            名额已用完，实际采纳的反馈号：<strong data-testid="adopted-id">#{{ receipt.makeup.adopted_feedback_id }}</strong>
            （{{ receipt.makeup.used_by === 'review' ? '补全依据' : '补交修正文' }}）。
          </p>
          <ul v-if="receipt.makeup.deferred.length" class="deferred-list">
            <li v-for="item in receipt.makeup.deferred" :key="`${item.line_no}-${item.feedback_id}`">
              第 {{ item.line_no }} 行{{ item.feedback_id ? `（预测 #${item.feedback_id}）` : '' }}转入下一轮，
              责任人：{{ item.owner }}
            </li>
          </ul>
        </template>
      </section>

      <section class="line-group">
        <h3>班次交接清单</h3>
        <div class="table-scroll">
          <table class="data-table" data-testid="handover-table">
            <thead>
              <tr><th>行号</th><th>受理结果</th><th>预测编号</th><th>可否重复提交</th><th>下一步</th><th>登记时间</th></tr>
            </thead>
            <tbody>
              <tr v-for="item in handover" :key="item.id">
                <td>第 {{ item.line_no }} 行</td>
                <td>{{ item.result }}</td>
                <td>{{ item.feedback_id ? `#${item.feedback_id}` : '—' }}</td>
                <td>{{ item.resubmittable ? '可重复提交' : '不可重复提交' }}</td>
                <td>
                  {{ item.next_step }}
                  <span v-if="item.owner">（责任人：{{ item.owner }}）</span>
                </td>
                <td>{{ item.created_at }}</td>
              </tr>
              <tr v-if="!handover.length">
                <td colspan="6" class="empty-state">本批尚未登记交接记录</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </template>

    <footer class="page-foot">
      <span>原请求重试只返回回执，不产生重复预测；新开批次不会接管前轮回执。</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  fetchBatchByKey,
  fetchHandover,
  resubmitBatch,
  submitBatch,
  type BatchReceipt,
  type HandoverItem,
} from '@/api/triage'

const STORAGE_KEY = 'triage-batch-key'
const STORAGE_DRAFT = 'triage-batch-draft'

const draft = ref('')
const batchKey = ref('')
const receipt = ref<BatchReceipt | null>(null)
const handover = ref<HandoverItem[]>([])
const corrections = ref<Record<number, string>>({})
const busy = ref(false)
const notice = ref('')
const errorMessage = ref('')

const acceptedLines = computed(() => receipt.value?.accepted_predictions ?? [])
const rejectedLines = computed(() => receipt.value?.rejected_lines ?? [])

function inputLines(): string[] {
  // 保留中间的空行，让行号始终对应原输入行；只去掉末尾的空行。
  const lines = draft.value.replace(/\r/g, '').split('\n')
  while (lines.length > 1 && lines[lines.length - 1].trim() === '') lines.pop()
  return lines
}

function persist() {
  localStorage.setItem(STORAGE_KEY, batchKey.value)
  localStorage.setItem(STORAGE_DRAFT, draft.value)
}

async function refreshHandover() {
  if (!receipt.value) return
  handover.value = await fetchHandover(receipt.value.batch_id)
}

async function applyReceipt(data: BatchReceipt, source: string) {
  receipt.value = data
  corrections.value = {}
  notice.value = data.replayed
    ? `${source}：回执对应批次 #${data.batch_id}，未产生重复预测`
    : `${source}：批次 #${data.batch_id} 已受理 ${data.accepted}/${data.total} 行`
  persist()
  await refreshHandover()
}

async function submit() {
  const texts = inputLines()
  if (!texts.length) return
  if (!batchKey.value) {
    batchKey.value = `web-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`
  }
  busy.value = true
  notice.value = ''
  errorMessage.value = ''
  try {
    const data = await submitBatch(batchKey.value, texts)
    await applyReceipt(data, data.replayed ? '原请求重试完成' : '送审完成')
  } catch (error) {
    // 受理通知迟到或丢失：第一行可能已落库，按批次键找回回执而不是盲目重发。
    errorMessage.value = `受理通知未送达：${error instanceof Error ? error.message : '网络异常'}，正在按批次键核对回执…`
    await recover()
  } finally {
    busy.value = false
  }
}

async function recover() {
  if (!batchKey.value) return
  busy.value = true
  try {
    const data = await fetchBatchByKey(batchKey.value)
    if (data) {
      await applyReceipt(data, '已按原批次回执恢复')
      errorMessage.value = ''
    } else if (!receipt.value) {
      errorMessage.value = '回执尚未落库，可直接重试原请求（同一批次键不会重复受理）'
    }
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '回执核对失败'
  } finally {
    busy.value = false
  }
}

async function resubmit(lineNo: number) {
  if (!receipt.value) return
  const text = (corrections.value[lineNo] ?? '').trim()
  if (!text) {
    errorMessage.value = `请先填写第 ${lineNo} 行的修正文本`
    return
  }
  busy.value = true
  notice.value = ''
  errorMessage.value = ''
  try {
    // 补办只发送尚未受理的行；已受理原文不随请求再次发送。
    const data = await resubmitBatch(receipt.value.batch_id, [{ line_no: lineNo, text }])
    const line = data.resubmit_results?.find((item) => item.line_no === lineNo)
    await applyReceipt(data, line?.status === '转入下一轮' ? '名额已占用，本行转入下一轮' : '补办完成')
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '补办失败'
    await recover()
  } finally {
    busy.value = false
  }
}

function resetBatch() {
  // 新开批次使用全新批次键：内容相同也不会接管前一轮的回执。
  batchKey.value = ''
  receipt.value = null
  handover.value = []
  corrections.value = {}
  notice.value = ''
  errorMessage.value = ''
  persist()
}

onMounted(async () => {
  batchKey.value = localStorage.getItem(STORAGE_KEY) ?? ''
  draft.value = localStorage.getItem(STORAGE_DRAFT) ?? ''
  if (batchKey.value) await recover()
})
</script>

<style scoped>
.batch-form {
  background: #fff;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 14px;
  margin-bottom: 14px;
}
.batch-input-label {
  display: block;
  font-size: 12px;
  color: var(--muted);
  margin-bottom: 6px;
}
.batch-form textarea {
  width: 100%;
  font: inherit;
  border: 1px solid #9eafa4;
  border-radius: 6px;
  padding: 8px;
  margin-bottom: 10px;
}
.batch-meta {
  font-size: 12px;
  color: var(--muted);
  margin: 8px 0 0;
}
.notice-text {
  color: #175849;
  font-size: 13px;
}
.line-group {
  margin: 18px 0;
}
.line-group h3 {
  margin: 0 0 8px;
  font-size: 16px;
}
.line-text {
  max-width: 320px;
  word-break: break-all;
}
.line-group input {
  font: inherit;
  border: 1px solid #9eafa4;
  border-radius: 6px;
  padding: 6px 8px;
  margin-right: 8px;
  max-width: 220px;
}
.deferred-tag {
  color: #b42318;
  font-size: 12px;
  margin-left: 6px;
}
.deferred-list {
  margin: 6px 0;
  padding-left: 20px;
  font-size: 13px;
}
.makeup-free {
  font-size: 13px;
  color: var(--muted);
}
.page-actions {
  display: flex;
  gap: 8px;
  align-items: center;
}
</style>
