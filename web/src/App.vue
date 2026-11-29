<script setup lang="ts">
import { onMounted, ref } from 'vue'

type Product = { sku: string; name: string; price_cents: number; target_quantity: number; brand?: string | null }
type Alert = { sku: string; name: string; kind: string; code?: string; version?: number }
type Stock = { ledger_quantity: number; version: number; status: string; estimated_quantity: number | null }
type Plan = { total_cents: number; items: { sku: string; name: string; quantity: number }[] }

const labels: Record<string, string> = {
  EXPIRED: '已过期', EXPIRING: '临期', COUNT_REQUIRED: '需要盘点', BELOW_TARGET: '低于目标',
  RECENT_COUNT: '近期盘点', ESTIMATED: '估计库存', UNKNOWN: '实际库存未知',
}
const products = ref<Product[]>([])
const alerts = ref<Alert[]>([])
const sku = ref('')
const stock = ref<Stock | null>(null)
const count = ref<number | ''>('')
const budget = ref(3000)
const plan = ref<Plan | null>(null)
const status = ref('')
const busy = ref(false)
const money = new Intl.NumberFormat('zh-CN', { style: 'currency', currency: 'CNY' })

async function request<T>(path: string, payload?: object): Promise<T> {
  const response = await fetch('/api/v1' + path, payload === undefined ? undefined : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  })
  const data = await response.json()
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : '请检查输入后再试。')
  return data as T
}
async function work(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  status.value = ''
  try {
    await action()
  } catch (error) {
    status.value = error instanceof Error ? error.message : '操作失败。'
  } finally {
    busy.value = false
  }
}
async function refresh() {
  const [catalog, report] = await Promise.all([
    request<Product[]>('/products'), request<{ alerts: Alert[] }>('/alerts'),
  ])
  products.value = catalog
  alerts.value = report.alerts
}
async function selectStock(selected: string) {
  sku.value = selected
  stock.value = null
  count.value = ''
  if (selected) stock.value = await request<Stock>('/inventory/' + encodeURIComponent(selected) + '/estimate')
}
async function reconcile() {
  const quantity = count.value
  const current = stock.value
  const selected = sku.value
  if (!selected || !current || typeof quantity !== 'number' || !Number.isInteger(quantity) || quantity < 0) return
  await request('/inventory/events', {
    sku: selected, kind: 'RECONCILE', quantity, expected_version: current.version,
    idempotency_key: crypto.randomUUID(),
  })
  status.value = '盘点已保存。'
  await Promise.all([selectStock(selected), refresh()])
}
async function shop() {
  plan.value = await request<Plan>('/shopping/plan', { budget_cents: budget.value })
}
onMounted(() => work(refresh))
</script>

<template>
  <header>
    <div><span>HomeStock</span><h1>家庭库存</h1></div>
    <a href="/">打开完整操作台</a>
  </header>
  <main>
    <div class="toolbar"><p role="status">{{ status }}</p><button :disabled="busy" @click="work(refresh)">刷新库存</button></div>
    <div class="columns">
      <section>
        <h2>库存提醒</h2>
        <p v-if="!alerts.length && !busy">暂无库存提醒。</p>
        <ul>
          <li v-for="alert in alerts" :key="JSON.stringify([alert.kind, alert.sku, alert.version])">
            <div><strong>{{ alert.name }}</strong><small>{{ labels[alert.kind] }}{{ alert.code ? ' · 批次 ' + alert.code : '' }}</small></div>
            <button :disabled="busy" @click="work(() => selectStock(alert.sku))">查看</button>
          </li>
        </ul>
      </section>
      <section>
        <h2>库存与盘点</h2>
        <label>商品
          <select :value="sku" :disabled="busy" @change="work(() => selectStock(($event.target as HTMLSelectElement).value))">
            <option value="">请选择商品</option>
            <option v-for="product in products" :key="product.sku" :value="product.sku">{{ product.name }} · {{ product.sku }}</option>
          </select>
        </label>
        <div v-if="stock">
          <p class="amount">{{ stock.ledger_quantity }} 件</p>
          <p>账面库存 · {{ labels[stock.status] }}</p>
          <form @submit.prevent="work(reconcile)">
            <label>实际盘点数量 <input v-model.number="count" type="number" min="0" required></label>
            <button :disabled="busy || count === ''">提交盘点</button>
          </form>
        </div>
      </section>
      <section>
        <h2>预算采购</h2>
        <form @submit.prevent="work(shop)">
          <label>预算（分） <input v-model.number="budget" type="number" min="0" max="100000" required></label>
          <button :disabled="busy">生成建议</button>
        </form>
        <div v-if="plan">
          <p class="amount">{{ money.format(plan.total_cents / 100) }}</p>
          <p v-if="!plan.items.length">暂无符合条件的采购建议。</p>
          <ul><li v-for="item in plan.items" :key="item.sku">{{ item.name }} <strong>{{ item.quantity }} 件</strong></li></ul>
        </div>
      </section>
    </div>
  </main>
</template>

<style>
:root { font-family: "Microsoft YaHei", system-ui, sans-serif; color: #183832; background-color: #edf3ef; }
* { box-sizing: border-box; }
body { margin: 0; }
header { background: #163b33; color: #f3f9f5; padding: 2rem max(1.25rem, calc((100vw - 1152px) / 2)); display: flex; align-items: center; justify-content: space-between; gap: 1rem; }
header span { color: #b2d9c3; font-weight: 700; }
h1 { margin: .2rem 0 0; font-size: clamp(1.8rem, 5vw, 3rem); }
header a { color: #f3f9f5; }
main { max-width: 1200px; padding: 1rem 1.5rem 3rem; margin: auto; }
.toolbar { display: flex; align-items: center; justify-content: space-between; gap: .75rem; min-height: 4rem; }
.columns { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 1rem; align-items: start; }
section { background: white; border: 1px solid #cbded1; border-radius: 1rem; padding: 1.25rem; overflow-wrap: anywhere; }
h2 { margin: 0 0 1rem; font-size: 1.25rem; }
ul { list-style: none; margin: 0; padding: 0; }
li { display: flex; gap: .75rem; align-items: center; justify-content: space-between; padding: .8rem 0; border-bottom: 1px solid #e4eee8; }
small { display: block; color: #46645a; margin-top: .25rem; }
form { display: flex; align-items: end; gap: .55rem; }
label { display: grid; gap: .3rem; min-width: 0; flex: 1; }
input, select, button { font: inherit; padding: .55rem .65rem; border: 1px solid #a6beb1; border-radius: .45rem; }
input, select { width: 100%; color: inherit; background: white; }
button { color: white; background: #1d5848; cursor: pointer; flex-shrink: 0; }
button:disabled { opacity: .65; cursor: default; }
.amount { font-size: 1.9rem; font-weight: 750; margin-bottom: 0; }
@media (max-width: 850px) { .columns { grid-template-columns: 1fr; } }
</style>
