<script setup lang="ts">
import { computed, h, onBeforeUnmount, ref, watch } from "vue";
import { useRoute, useRouter } from "vue-router";
import { NAlert, NButton, NButtonGroup, NDataTable, NPagination, NSelect, NTag, type DataTableColumns } from "naive-ui";
import { getJson, type LimitBoardData, type LimitBoardSource, type LimitBoardStock, type LimitBoardTheme } from "../api";
import PageState from "../components/PageState.vue";
import { localTime, message, number, numeric, stockLink } from "../components/presentation";

const props = defineProps<{ section: "themes" | "ladders" }>();
const route = useRoute();
const router = useRouter();
const data = ref<LimitBoardData | null>(null);
const loading = ref(true);
const error = ref("");
const themePage = ref(1);
const themePageSize = 4;
const stockPagination = { pageSize: 10, pageSlot: 5 };
const rankingMode = ref<"sealed" | "relay">("sealed");
const amountSorted = ref<Record<number, boolean>>({});
let controller: AbortController | undefined;
const requestedDate = computed(() => typeof route.query.date === "string" ? route.query.date : undefined);
const selectedDate = computed(() => requestedDate.value || data.value?.date || null);
const dates = computed(() => [...new Set([
  ...(data.value?.dates || []),
  ...(selectedDate.value ? [selectedDate.value] : []),
])].sort().reverse().map(date => ({ label: date, value: date })));
const sourceUrl = computed(() => `/api/limit-board${selectedDate.value ? `?date=${encodeURIComponent(selectedDate.value)}` : ""}`);
const highest = computed(() => Math.max(0, ...(data.value?.ladders || []).map(row => row.height)));
const rankingLabel = computed(() => rankingMode.value === "relay" ? "二板及以上" : "全部封板");
function rankingCount(theme: LimitBoardTheme) { return rankingMode.value === "relay" ? theme.relay : theme.count; }
const rankedThemes = computed(() => (data.value?.themes || []).filter(theme => rankingCount(theme) > 0).slice().sort((a, b) =>
  rankingCount(b) - rankingCount(a) || b.count - a.count || (b.highest_board || 0) - (a.highest_board || 0) || a.key.localeCompare(b.key)));
const topTheme = computed(() => rankedThemes.value[0]);
const themePageOffset = computed(() => (themePage.value - 1) * themePageSize);
const displayedThemes = computed(() => rankedThemes.value.slice(themePageOffset.value, themePageOffset.value + themePageSize));
const touchEvidence = computed(() => data.value?.coverage?.source === "eastmoney.push2ex"
  ? "来源为同日收盘后的东财炸板池，已核对日期与名单完整性；不能据此推断全部盘中封板次数或开板过程。"
  : "按已核验日线最高价与收盘价区分，不能据此推断盘中封板次数或开板过程。");
const leadingThemes = computed(() => topTheme.value ? rankedThemes.value.filter(theme => rankingCount(theme) === rankingCount(topTheme.value!)) : []);
const leadingThemeLabel = computed(() => {
  const names = leadingThemes.value.slice(0, 3).map(theme => theme.name).join(" / ");
  return names ? names + (leadingThemes.value.length > 3 ? ` 等 ${leadingThemes.value.length} 个题材` : "") : "暂无归因";
});
const gapNames: Record<string, string> = {
  awaiting_published_archive: "等待该日连板归档发布。",
  awaiting_market_bars: "等待同日收盘行情。",
  market_coverage_incomplete: "当日行情覆盖不足，当前名单不能代表完整市场。",
  missing_or_invalid_quotes: "部分证券缺少有效的同日行情。",
  unverified_snapshot_coverage: "行情覆盖记录尚未核验。",
  after_close_snapshot_unverified: "收盘时点尚未核验。",
  concept_membership_unavailable: "缺少可信概念成分，题材暂未归因。",
  calendar_unverified: "交易日历尚未核验，连续板数不可确认。",
  no_requested_trading_day: "该日期暂无交易日记录。",
  no_trading_day_data: "暂无可用交易日。",
  source_pool_unavailable: "当日涨停池未取得，现有结果仅使用可核验的本地日线。",
  source_archive_identity_invalid: "上游归档日期或收盘时点未通过校验。",
  sealed_source_pool_unverified: "收盘涨停池完整性尚未核验。",
  broken_source_pool_unverified: "触板未封池完整性尚未核验。",
  touch_pool_unavailable: "未取得可信触板未封名单，不能将缺失解读为零家。",
  partial_rule_coverage: "本地规则仅覆盖具备完整依据的证券，结果不是全市场名单。",
  after_close_or_calendar_unverified: "收盘时点或交易日历尚未核验。",
  exchange_calendar_unavailable: "缺少完整交易日历，连续交易日复核不可用。",
  source_local_streak_disagreement: "来源连板数与本地复核不一致，逐股保留差异。",
  unknown_streak_count: "部分封板股票的连续板数未知，已单列且不计作首板。",
  invalid_archive_identity: "归档日期或版本不匹配，暂不展示统计。",
  conflicting_sealed_broken_pools: "封板与触板源名单冲突，本次不采信触板池。",
};
const reasonNames: Record<string, string> = {
  insufficient_calendar_history: "交易日历历史不足",
  unsupported_market: "该市场制度未核验",
  risk_warning_regime_unverified: "风险警示交易制度未核验",
  outside_verified_rule_period: "超出已核验制度时期",
  first_five_sessions_not_excluded: "未证实已过上市前五个交易日",
  history_boundary: "已到历史边界，无法确认起板日",
  source_streak_unavailable: "来源未提供有效连板数",
  source_local_streak_disagreement: "来源连板数与本地复核不一致",
  previous_complete_list_unavailable: "缺少可信且覆盖口径一致的上日名单",
};
function sourceLabel(sources: LimitBoardSource[]) {
  return [...new Set(sources.map(source => `${source.source || "来源未记录"} · ${source.observed_at || "日期未记录"}`))].join("；");
}
function sealAmount(value: number | null | undefined) {
  const amount = numeric(value);
  if (amount === null) return "缺数";
  return amount >= 100_000_000 ? `${number(amount / 100_000_000)} 亿元` : `${number(amount / 10_000)} 万元`;
}
function selectDate(date: string) {
  router.replace({ path: route.path, query: { ...route.query, date } });
}
function sectionLink(section: "themes" | "ladders") {
  return { path: `/limit-board/${section}`, query: { ...route.query, ...(selectedDate.value ? { date: selectedDate.value } : {}) } };
}
function ladderStocks(height: number, stocks: LimitBoardStock[]) {
  if (!amountSorted.value[height]) return stocks;
  return stocks.slice().sort((a, b) => {
    const left = numeric(a.seal_amount_yuan), right = numeric(b.seal_amount_yuan);
    if (left === null && right === null) return a.code.localeCompare(b.code);
    if (left === null) return 1;
    if (right === null) return -1;
    return right - left || a.code.localeCompare(b.code);
  });
}
function stockEvidence(row: LimitBoardStock) {
  const notes: string[] = [];
  if (row.streak === null && row.streak_lower_bound) notes.push(`连续板数未知，已观察至少 ${row.streak_lower_bound} 板`);
  if (row.reason === "source_local_streak_disagreement") notes.push(`来源报告 ${row.source_streak ?? row.streak} 板；本地复核 ${row.verified_streak ?? "未知"} 板`);
  if (row.reason) notes.push(reasonNames[row.reason] || row.reason);
  return notes;
}
function themeTag(theme: LimitBoardStock["themes"][number]) {
  return h("div", { key: theme.key }, [
    h(NTag, { size: "small", bordered: false }, { default: () => theme.name }),
    h("span", { class: "data-note theme-source" }, sourceLabel(theme.sources)),
  ]);
}
async function load() {
  controller?.abort();
  const current = new AbortController();
  controller = current;
  loading.value = true;
  error.value = "";
  try {
    const result = await getJson<LimitBoardData>("/api/limit-board", { date: requestedDate.value }, current.signal);
    if (!current.signal.aborted) {
      data.value = result;
      themePage.value = 1;
      if (!requestedDate.value && result.date) {
        await router.replace({ path: route.path, query: { ...route.query, date: result.date } });
      }
    }
  } catch (e) {
    if (!current.signal.aborted) error.value = message(e);
  } finally {
    if (!current.signal.aborted) loading.value = false;
  }
}
const columns: DataTableColumns<LimitBoardStock> = [
  {
    title: "股票", key: "symbol", width: 175,
    render: row => h("div", [
      stockLink({ ...row, url: row.xueqiu_url }),
      stockEvidence(row).length ? h("details", { class: "stock-evidence" }, [
        h("summary", "数据依据"),
        ...stockEvidence(row).map(note => h("p", { class: "data-note", key: note }, note)),
      ]) : null,
    ]),
  },
  {
    title: "题材 · 成分来源", key: "themes", minWidth: 260,
    render: row => row.themes.length
      ? h("div", { class: "stock-themes" }, [
        ...row.themes.slice(0, 3).map(themeTag),
        row.themes.length > 3 ? h("details", { class: "more-stock-themes" }, [
          h("summary", `其余 ${row.themes.length - 3} 个题材（共 ${row.themes.length} 个）`),
          h("div", { class: "stock-themes" }, row.themes.slice(3).map(themeTag)),
        ]) : null,
      ])
      : h("span", { class: "data-note" }, "未归因"),
  },
  {
    title: "收盘 / 涨停价", key: "close", width: 140,
    render: row => h("span", { class: "tabular" }, `${number(row.close)} / ${number(row.limit_price)}`),
  },
  {
    title: "收盘后快照封单额", key: "seal_amount_yuan", width: 180,
    render: row => h("div", [
      h("span", { class: "tabular" }, sealAmount(row.seal_amount_yuan)),
      row.seal_amount_observed_at ? h("div", { class: "data-note" }, localTime(row.seal_amount_observed_at)) : null,
    ]),
  },
];
watch(requestedDate, date => {
  if (data.value && date === data.value.date) {
    controller?.abort();
    loading.value = false;
    error.value = "";
    return;
  }
  void load();
}, { immediate: true });
watch(rankingMode, () => { themePage.value = 1; });
onBeforeUnmount(() => controller?.abort());
</script>

<template>
  <div class="view-heading">
    <div>
      <h1 class="view-title">{{ props.section === "themes" ? "题材强度" : "收盘封板梯队" }}</h1>
      <p class="view-caption">连板追踪 · {{ props.section === "themes" ? "看封板题材的扩散、接力与封单金额。" : "从首板到最高板，查看完整名单与收盘后封单金额。" }}</p>
    </div>
    <div class="board-actions">
      <n-select :value="selectedDate" :options="dates" placeholder="选择交易日" aria-label="选择交易日"
        style="width: 160px" :disabled="!dates.length" @update:value="selectDate" />
      <n-button tag="a" :href="sourceUrl" target="_blank" rel="noopener noreferrer" secondary>查看数据</n-button>
    </div>
  </div>

  <page-state :loading="loading" :error="error" @retry="load">
    <template v-if="data">
      <n-alert v-if="!data.coverage?.complete || data.gaps.length" :type="data.status === 'waiting' ? 'info' : 'warning'" :show-icon="false" class="section">
        <strong>{{ data.status === "waiting" ? "该日归档尚未就绪" : data.coverage?.complete ? "封板名单已归档，部分配套证据待补充" : "当前为已核验样本，尚不能视为完整市场名单" }}</strong>
        <p v-if="data.latest_available_date && data.latest_available_date !== data.date" class="notice-line">
          最近归档：<router-link :to="{ path: route.path, query: { ...route.query, date: data.latest_available_date } }">{{ data.latest_available_date }}</router-link>
        </p>
        <p v-for="gap in data.gaps" :key="gap" class="notice-line">{{ gapNames[gap] || gap }}</p>
      </n-alert>

      <section v-if="data.coverage?.market_scope" class="panel board-coverage section" aria-label="数据覆盖">
        <div class="board-heading">
          <strong class="tabular">{{ data.date }} · 收盘封板</strong>
          <n-tag size="small" :bordered="false" :type="data.coverage.complete ? 'success' : 'warning'">
            {{ data.coverage.complete ? "所示范围覆盖完整" : "部分覆盖" }}
          </n-tag>
          <span class="data-note">更新于 {{ localTime(data.generated_at) }}</span>
        </div>
        <p class="data-note">{{ data.coverage.market_scope }} · 默认排除 SH688 科创板</p>
        <dl class="coverage-grid tabular">
          <div><dt>原始已观察 / 应覆盖</dt><dd>{{ data.coverage.observed }} / {{ data.coverage.expected ?? "未知" }}</dd></div>
          <div><dt>权限排除</dt><dd>{{ data.coverage.permission_excluded }} 只</dd></div>
          <div><dt>未支持范围排除</dt><dd>{{ data.coverage.unsupported_excluded ?? "未知" }} 只</dd></div>
          <div><dt>个人范围</dt><dd>{{ data.coverage.eligible }} 只</dd></div>
          <div><dt>封板状态已判定 / 未知</dt><dd>{{ data.coverage.classified }} / {{ data.coverage.unknown }}</dd></div>
        </dl>
        <p class="data-note">行情来源 {{ data.coverage.source || "待核验" }} · 观察于 {{ localTime(data.coverage.observed_at) }}</p>
        <p class="data-note">历史窗口 {{ data.coverage.history_start || "未知" }} 至 {{ data.coverage.history_end || "未知" }} · {{ data.coverage.calendar_verified ? "按已核验交易日连续计算" : "交易日历待核验" }}</p>
        <p class="data-note">收盘后快照封单额指涨停价买单队列金额，不是全天成交额；显示实际采集时点，不推定为精确 15:00 的盘口。</p>
      </section>

      <template v-if="data.publication_ready">
        <div class="board-metrics section">
          <div class="panel board-metric"><span>已确认收盘封板</span><strong>{{ data.counts.sealed }}<small>只</small></strong><p>其中 {{ data.counts.unknown_streak }} 只连续板数未知</p></div>
          <div class="panel board-metric"><span>最高已知连板</span><strong>{{ highest || "—" }}<small>板</small></strong><p>板数未知与来源差异单独提示</p></div>
          <div v-if="props.section === 'themes'" class="panel board-metric"><span>{{ rankingLabel }}最多的题材{{ leadingThemes.length > 1 ? "（并列）" : "" }}</span><strong class="theme-metric">{{ leadingThemeLabel }}</strong><p>{{ topTheme ? `各 ${rankingCount(topTheme)} 只 · ${rankingLabel}` : `暂无${rankingLabel}题材` }} · 封板名单 {{ data.counts.unattributed }} 只未归因</p></div>
          <div v-else class="panel board-metric"><span>触板未封</span><strong>{{ data.coverage?.broken_pool_verified ? data.counts.touched_not_sealed : "—" }}<small>只</small></strong><p>{{ data.coverage?.broken_pool_verified ? "与收盘封板名单分开统计" : "触板证据待补充" }}</p></div>
        </div>

        <section v-if="props.section === 'themes'" class="section" aria-label="题材排行">
          <p class="data-note">同一股票同一题材只计一次；多题材合计可大于股票数</p>
          <n-button-group aria-label="题材排行口径">
            <n-button size="small" :type="rankingMode === 'sealed' ? 'primary' : 'default'" :aria-pressed="rankingMode === 'sealed'" @click="rankingMode = 'sealed'">全部封板</n-button>
            <n-button size="small" :type="rankingMode === 'relay' ? 'primary' : 'default'" :aria-pressed="rankingMode === 'relay'" @click="rankingMode = 'relay'">二板及以上</n-button>
          </n-button-group>
          <p class="data-note">按{{ rankingLabel }}家数降序 · 共 {{ rankedThemes.length }} 个题材</p>
          <div v-if="rankedThemes.length" class="theme-grid">
            <article v-for="(theme, index) in displayedThemes" :key="theme.key" class="panel theme-card">
              <div class="board-heading"><span class="theme-rank tabular">{{ String(themePageOffset + index + 1).padStart(2, '0') }}</span><h3>{{ theme.name }}</h3><strong class="theme-count tabular">{{ rankingCount(theme) }} <small>只{{ rankingMode === 'relay' ? '二板以上' : '封板' }}</small></strong></div>
              <n-tag size="small" :bordered="false" :type="theme.strength.kind === 'relay_resonance' ? 'info' : 'default'">{{ theme.strength.label }}</n-tag>
              <dl class="theme-stats tabular">
                <div><dt>首板</dt><dd>{{ theme.first_board }}</dd></div><div><dt>二板以上</dt><dd>{{ theme.relay }}</dd></div>
                <div><dt>最高板</dt><dd>{{ theme.highest_board ?? "—" }}</dd></div><div><dt>板数未知</dt><dd>{{ theme.unknown_streak }}</dd></div>
              </dl>
              <p class="seal-total tabular">
                全部封板的收盘后快照封单额 · {{ theme.seal_amount_missing_count ? "已知部分" : "合计" }} {{ sealAmount(theme.seal_amount_known_yuan) }}
              </p>
              <p class="data-note">金额已知 {{ theme.seal_amount_known_count ?? 0 }} 只 · 缺失 {{ theme.seal_amount_missing_count ?? theme.count }} 只</p>
              <p v-for="evidence in theme.strength.evidence" :key="evidence" class="strength-evidence">{{ evidence }}</p>
              <div v-if="theme.anchors.length" class="anchor-row"><span class="data-note">锚点</span><a v-for="stock in theme.anchors" :key="stock.symbol" :href="stock.xueqiu_url" target="_blank" rel="noopener noreferrer">{{ stock.name }} <span class="tabular">{{ stock.code }}</span></a></div>
              <div v-if="theme.highest_seal_anchor" class="anchor-row"><span class="data-note">已知封单额最高</span><a :href="theme.highest_seal_anchor.xueqiu_url" target="_blank" rel="noopener noreferrer">{{ theme.highest_seal_anchor.name }} <span class="tabular">{{ theme.highest_seal_anchor.code }}</span></a><span class="tabular">{{ sealAmount(theme.highest_seal_anchor.seal_amount_yuan) }}</span></div>
              <p v-if="theme.previous?.status === 'verified'" class="data-note">较 {{ theme.previous.date }}：晋级 {{ theme.previous.promoted ?? "—" }} 只 · 掉队 {{ theme.previous.dropped ?? "—" }} 只</p>
              <p class="data-note theme-origin">成分依据 {{ sourceLabel(theme.sources) }}</p>
            </article>
          </div>
          <p v-else class="panel board-empty">当前口径暂无可归因题材。已确认股票可在<router-link :to="sectionLink('ladders')">收盘封板梯队</router-link>查看。</p>
          <nav v-if="rankedThemes.length > themePageSize" class="theme-pagination" aria-label="题材排行分页">
            <n-pagination v-model:page="themePage" :page-size="themePageSize" :item-count="rankedThemes.length" :page-slot="5" />
          </nav>
        </section>

        <section v-if="props.section === 'ladders'" class="section" aria-label="完整封板名单">
          <p class="data-note">从首板到最高板 · 点击股票打开雪球</p>
          <article v-for="ladder in data.ladders" :key="ladder.height" class="panel ladder-panel">
            <div class="ladder-heading"><h3>{{ ladder.height === 1 ? "首板" : `${ladder.height} 板` }}</h3><span class="tabular">{{ ladder.count }} 只</span>
              <n-button v-if="ladder.stocks.length > 1" size="small" :secondary="!amountSorted[ladder.height]" :type="amountSorted[ladder.height] ? 'primary' : 'default'" :aria-pressed="!!amountSorted[ladder.height]" @click="amountSorted[ladder.height] = !amountSorted[ladder.height]">本梯队封单额从高到低</n-button>
              <span v-if="amountSorted[ladder.height]" class="data-note">缺数排最后</span>
            </div>
            <n-data-table v-if="ladder.stocks.length" :key="amountSorted[ladder.height] ? 'amount' : 'archive'"
              :columns="columns" :data="ladderStocks(ladder.height, ladder.stocks)" :row-key="row => row.secid"
              :bordered="false" :scroll-x="760" :pagination="stockPagination" size="small" />
            <p v-else class="empty-ladder data-note">当日没有 {{ ladder.height }} 板股票。</p>
          </article>
          <p v-if="!data.ladders.length" class="panel board-empty">当前样本没有可确认连续板数的收盘封板股票。</p>
          <article v-if="data.unknown_streak.length" class="panel ladder-panel">
            <div class="ladder-heading"><h3>封板已确认 · 连续板数未知</h3><span>{{ data.unknown_streak.length }} 只</span></div>
            <n-data-table :columns="columns" :data="data.unknown_streak" :row-key="row => row.secid" :bordered="false" :scroll-x="760" :pagination="stockPagination" size="small" />
          </article>
        </section>

        <section v-if="props.section === 'ladders'" class="panel observations section" aria-labelledby="observations-heading">
          <h2 id="observations-heading">触板与缺口</h2>
          <details v-if="data.coverage?.broken_pool_verified">
            <summary>盘中触板、收盘未封 · {{ data.counts.touched_not_sealed }} 只</summary>
            <p class="data-note">{{ touchEvidence }}</p>
            <n-data-table :columns="columns" :data="data.touched_not_sealed" :row-key="row => row.secid" :bordered="false" :scroll-x="760" :pagination="stockPagination" size="small" />
          </details>
          <p v-else class="data-note">触板未封证据待补充，暂无可核验的家数。</p>
          <details v-if="data.unknown.length">
            <summary>封板状态未判定 · {{ data.unknown.length }} 只</summary>
            <p class="data-note">交易制度、价格或历史依据不足的证券保留为未知。</p>
            <n-data-table :columns="columns" :data="data.unknown" :row-key="row => row.secid" :bordered="false" :scroll-x="760" :pagination="stockPagination" size="small" />
          </details>
          <details v-if="data.previous?.status === 'verified'">
            <summary>较 {{ data.previous.date }} · 晋级 {{ data.previous.promoted.length }} 只 · 掉队 {{ data.previous.dropped.length }} 只</summary>
            <h3>晋级</h3><n-data-table :columns="columns" :data="data.previous.promoted" :row-key="row => row.secid" :bordered="false" :scroll-x="760" :pagination="stockPagination" size="small" />
            <h3>掉队</h3><n-data-table :columns="columns" :data="data.previous.dropped" :row-key="row => row.secid" :bordered="false" :scroll-x="760" :pagination="stockPagination" size="small" />
          </details>
          <p v-else class="data-note">上日名单或对照覆盖不足，暂不计算晋级与掉队。{{ reasonNames[data.previous?.reason || ""] || data.previous?.reason || "" }}</p>
        </section>
      </template>
      <div v-else class="panel board-empty">等待该日收盘证据归档后展示梯队和题材统计。</div>
      <footer class="board-footer data-note"><p v-for="note in data.notes" :key="note">{{ note }}</p><span>页面与收盘复盘使用同一份日期化数据 · 北京时间</span></footer>
    </template>
  </page-state>
</template>

<style scoped>
.board-actions, .board-heading, .anchor-row, .ladder-heading { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.board-heading h2, .board-heading h3, .ladder-heading h3, .observations h2 { margin: 0; }
.board-heading h2, .observations h2 { font-size: 17px; }
.board-heading h3, .ladder-heading h3 { font-size: 16px; }
.board-heading > .data-note:last-child { margin-left: auto; }
.board-coverage { padding: 20px 24px; }
.board-coverage p { margin: 8px 0 0; }
.coverage-grid, .theme-stats { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 16px; margin: 18px 0; }
.coverage-grid { grid-template-columns: repeat(5, minmax(0, 1fr)); }
dt { color: var(--color-text-muted); font-size: 12px; }
dd { margin: 4px 0 0; font-size: 18px; font-weight: 600; }
.board-metrics { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 16px; }
.board-metric { padding: 20px 24px; }
.board-metric > span, .board-metric p { color: var(--color-text-muted); font-size: 12px; }
.board-metric strong { display: block; font-size: 30px; line-height: 1.5; font-weight: 600; margin-top: 8px; }
.board-metric small { font-size: 13px; font-weight: 400; margin-left: 7px; }
.board-metric .theme-metric { font-size: 22px; min-height: 45px; display: flex; align-items: center; }
.board-metric p { margin: 6px 0 0; }
.theme-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; }
.theme-pagination { display: flex; justify-content: center; margin-top: 14px; }
.theme-card { padding: 22px 24px; }
.theme-card > .board-heading { margin-bottom: 12px; }
.theme-rank { color: var(--color-text-muted); font-size: 12px; }
.theme-count { margin-left: auto; font-size: 20px; }
.theme-count small { font-size: 12px; color: var(--color-text-muted); font-weight: 400; }
.theme-stats { border-top: 1px solid var(--color-border); padding-top: 14px; }
.theme-stats dd { font-size: 20px; }
.strength-evidence { margin: 7px 0; font-size: 13px; }
.seal-total { margin: 10px 0 3px; font-size: 13px; }
.anchor-row { margin-top: 13px; gap: 6px 14px; font-size: 12px; }
.anchor-row a span { margin-left: 4px; opacity: .75; }
.theme-origin { border-top: 1px solid var(--color-border); padding-top: 12px; margin-bottom: 0; overflow-wrap: anywhere; }
.ladder-panel { padding: 0; margin-bottom: 14px; overflow: hidden; }
.ladder-heading { padding: 16px 20px; border-bottom: 1px solid var(--color-border); }
.ladder-heading > span { color: var(--color-text-muted); font-size: 13px; }
.ladder-heading > .n-button { margin-left: auto; }
.empty-ladder { margin: 0; padding: 18px 20px; }
:deep(.stock-themes) { display: grid; gap: 6px; padding: 5px 0; }
:deep(.theme-source) { display: block; font-size: 10px; margin-top: 2px; overflow-wrap: anywhere; }
:deep(.more-stock-themes) { margin: 0; padding: 0; border: 0; }
:deep(.more-stock-themes > summary) { color: var(--color-accent); font-size: 12px; cursor: pointer; }
:deep(.stock-evidence) { margin-top: 6px; padding: 0; border: 0; }
:deep(.stock-evidence > summary) { color: var(--color-text-muted); font-size: 11px; cursor: pointer; }
:deep(.stock-evidence p) { margin: 4px 0; }
.observations { padding: 22px 24px; }
details { margin-top: 14px; border-top: 1px solid var(--color-border); padding-top: 14px; }
summary { cursor: pointer; font-weight: 500; }
details :deep(.n-data-table) { margin-top: 12px; }
.board-empty { padding: 30px 24px; color: var(--color-text-muted); }
.board-footer { padding-top: 6px; }
.notice-line { margin: 6px 0 0; }
@media (max-width: 960px) {
  .theme-grid { grid-template-columns: 1fr; }
  .board-metrics { gap: 10px; }
  .board-metric { padding: 16px; }
}
@media (max-width: 600px) {
  .board-actions { width: 100%; }
  .coverage-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .board-metrics { grid-template-columns: 1fr; }
  .board-coverage, .theme-card, .observations { padding: 18px; }
  .board-heading > .data-note:last-child { margin-left: 0; }
  .theme-stats { gap: 8px; }
}
</style>
