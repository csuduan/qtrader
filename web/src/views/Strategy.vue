<template>
  <div class="strategy">
    <el-card shadow="hover">
      <template #header>
        <div class="card-header">
          <span>策略管理</span>
          <el-space>
            <el-button type="primary" @click="handleReplayAll" :loading="replayAllLoading">
              <el-icon><VideoPlay /></el-icon>
              回播
            </el-button>
            <el-button @click="loadStrategies" :loading="loading">
              <el-icon><Refresh /></el-icon>
              刷新
            </el-button>
          </el-space>
        </div>
      </template>

      <div class="table-wrapper">
        <el-table :data="strategies" stripe v-loading="loading" table-layout="fixed" :size="isMobile ? 'small' : 'default'">
          <template #empty>
            <el-empty description="暂无策略" />
          </template>
          <el-table-column prop="strategy_id" label="策略ID" :width="isMobile ? 100 : 180" />
          <el-table-column prop="symbol" label="合约" width="80" />
          <el-table-column v-if="!isMobile" prop="config.bar" label="K线" width="100">
            <template #default="{ row }">
              <el-tag size="small" type="info">{{ row.config.bar || '-' }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="启用状态" :width="isMobile ? 70 : 100">
            <template #default="{ row }">
              <el-switch
                v-model="row.enabled"
                @change="handleToggleEnabled(row.strategy_id, row.enabled)"
                :loading="row.toggleLoading"
              />
            </template>
          </el-table-column>
          <el-table-column label="停开" :width="isMobile ? 50 : 80">
            <template #default="{ row }">
              <el-checkbox
                v-model="row.opening_paused"
                :class="{ 'checkbox-paused': row.opening_paused }"
                @change="handleToggleOpeningPaused(row.strategy_id, row.opening_paused)"
              />
            </template>
          </el-table-column>
          <el-table-column label="停平" :width="isMobile ? 50 : 80">
            <template #default="{ row }">
              <el-checkbox
                v-model="row.closing_paused"
                :class="{ 'checkbox-paused': row.closing_paused }"
                @change="handleToggleClosingPaused(row.strategy_id, row.closing_paused)"
              />
            </template>
          </el-table-column>
          <el-table-column label="持仓" :width="isMobile ? 80 : 100" align="center">
            <template #default="{ row }">
              <el-tooltip v-if="isPositionMismatch(row)" placement="left" :show-after="200">
                <template #content>
                  <div>净持仓与信号净头寸不一致，台账与持仓可能脱节</div>
                  <div>净持仓: {{ row.pos_long - row.pos_short }}</div>
                  <div>信号净头寸: {{ row.signal_pos_net }}</div>
                </template>
                <div class="position-info">
                  <span class="pos-long">{{ row.pos_long }}</span>
                  <span class="pos-separator">|</span>
                  <span class="pos-short">{{ row.pos_short }}</span>
                  <el-icon class="mismatch-icon"><Warning /></el-icon>
                </div>
              </el-tooltip>
              <div v-else class="position-info">
                <span class="pos-long">{{ row.pos_long }}</span>
                <span class="pos-separator">|</span>
                <span class="pos-short">{{ row.pos_short }}</span>
              </div>
            </template>
          </el-table-column>
          <el-table-column label="信号" :width="isMobile ? 70 : 100" align="center">
            <template #default="{ row }">
              <el-tooltip v-if="row.signal && row.signal.side !== 0" placement="left" :show-after="200">
                <template #content>
                  <div class="signal-detail">
                    <div>方向: <span :class="row.signal.side > 0 ? 'text-long' : 'text-short'">{{ row.signal.side > 0 ? '多头' : '空头' }}</span></div>
                    <div v-if="row.signal.entry_price">入场价: {{ row.signal.entry_price.toFixed(2) }}</div>
                    <div v-if="row.signal.entry_time">入场时间: {{ row.signal.entry_time }}</div>
                    <div v-if="row.signal.entry_volume">目标手数: {{ row.signal.entry_volume }}</div>
                    <div v-if="row.signal.pos_volume">持仓手数: {{ row.signal.pos_volume }}</div>
                    <div v-if="row.signal.pos_price">持仓均价: {{ row.signal.pos_price.toFixed(2) }}</div>
                    <div v-if="row.signal.exit_time" class="exit-info">
                      <div>退出价: {{ row.signal.exit_price?.toFixed(2) || '-' }}</div>
                      <div>退出时间: {{ row.signal.exit_time }}</div>
                      <div>退出原因: {{ getExitReasonText(row.signal.exit_reason) }}</div>
                    </div>
                  </div>
                </template>
                <el-tag :type="getSignalTagType(row.signal)" size="small">
                  {{ row.signal.side > 0 ? '多' : '空' }}
                </el-tag>
              </el-tooltip>
              <span v-else class="text-empty">-</span>
            </template>
          </el-table-column>
          <el-table-column v-if="!isMobile" label="交易状态" width="100" align="center">
            <template #default="{ row }">
              <el-tag v-if="row.trading_status" :type="getTradingStatusType(row.trading_status)" size="small">
                {{ row.trading_status }}
              </el-tag>
              <span v-else class="text-empty">-</span>
            </template>
          </el-table-column>
          <el-table-column label="操作" :width="isMobile ? 60 : undefined">
            <template #default="{ row }">
              <el-button
                type="primary"
                :size="isMobile ? 'small' : 'default'"
                @click="navigateToDetails(row.strategy_id)"
              >
                详情
              </el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </el-card>
  </div>
</template>

<script setup lang="ts">
import { ref, watch, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useStore } from '@/stores'
import { strategyApi } from '@/api'
import type { StrategyRes, StrategySignalData } from '@/types'

// 扩展 StrategyRes 类型，添加 toggleLoading 属性
interface StrategyWithLoading extends StrategyRes {
  toggleLoading?: boolean
}

const router = useRouter()
const store = useStore()
const loading = ref(false)
const strategies = ref<StrategyWithLoading[]>([])
const replayAllLoading = ref(false)
const isMobile = ref(false)

const updateIsMobile = () => {
  isMobile.value = window.innerWidth <= 768
}

onMounted(async () => {
  updateIsMobile()
  window.addEventListener('resize', updateIsMobile)
  loadStrategies()
})

onUnmounted(() => {
  window.removeEventListener('resize', updateIsMobile)
})

function navigateToDetails(strategyId: string) {
  router.push(`/strategy/${strategyId}`)
}

function isPositionMismatch(row: StrategyRes): boolean {
  return (row.pos_long - row.pos_short) !== (row.signal_pos_net ?? 0)
}

function getSignalTagType(signal: StrategySignalData): string {
  // 已完结信号显示为灰色
  if (signal.status === '已结束') return 'info'
  return signal.side > 0 ? 'danger' : 'primary'
}

function getExitReasonText(reason: string | undefined): string {
  const reasonMap: Record<string, string> = {
    'TP': '止盈',
    'SL': '止损',
    'FORCE': '强制平仓'
  }
  return reasonMap[reason || ''] || reason || '-'
}

function getTradingStatusType(status: string | undefined): string {
  const typeMap: Record<string, string> = {
    '无': 'info',
    '开仓中': 'primary',
    '平仓中': 'warning',
    '持仓': 'success'
  }
  return typeMap[status || ''] || 'info'
}

async function loadStrategies() {
  loading.value = true
  try {
    strategies.value = await strategyApi.getStrategies(store.selectedAccountId || undefined)
  } catch (error: any) {
    ElMessage.error(`加载策略失败: ${error.message}`)
  } finally {
    loading.value = false
  }
}

async function handleToggleEnabled(strategyId: string, enabled: boolean) {
  const strategy = strategies.value.find(s => s.strategy_id === strategyId)
  if (strategy) {
    strategy.toggleLoading = true
  }
  try {
    if (enabled) {
      await strategyApi.enableStrategy(strategyId, store.selectedAccountId || undefined)
      ElMessage.success('策略已启用')
    } else {
      await strategyApi.disableStrategy(strategyId, store.selectedAccountId || undefined)
      ElMessage.success('策略已禁用')
    }
    await loadStrategies()
  } catch (error: any) {
    ElMessage.error(`操作失败: ${error.message}`)
    if (strategy) {
      strategy.toggleLoading = false
    }
  }
}

async function handleToggleOpeningPaused(strategyId: string, paused: boolean) {
  try {
    await strategyApi.setTradingStatus(
      strategyId,
      { opening_paused: paused },
      store.selectedAccountId || undefined
    )
    ElMessage.success(paused ? '已暂停开仓' : '已恢复开仓')
    await loadStrategies()
  } catch (error: any) {
    ElMessage.error(`操作失败: ${error.message}`)
  }
}

async function handleToggleClosingPaused(strategyId: string, paused: boolean) {
  try {
    await strategyApi.setTradingStatus(
      strategyId,
      { closing_paused: paused },
      store.selectedAccountId || undefined
    )
    ElMessage.success(paused ? '已暂停平仓' : '已恢复平仓')
    await loadStrategies()
  } catch (error: any) {
    ElMessage.error(`操作失败: ${error.message}`)
  }
}

async function handleReplayAll() {
  try {
    await ElMessageBox.confirm(
      '当前只支持回播当日bar，流程：暂停策略 -> 重置策略 -> 回播当日bar -> 恢复策略。\n已停用的策略不回播，保持停用。\n是否继续？',
      '确认回播当日bar',
      {
        confirmButtonText: '确认回播',
        cancelButtonText: '取消',
        type: 'warning',
      }
    )
  } catch {
    return
  }

  replayAllLoading.value = true
  try {
    const result = await strategyApi.replayAllStrategies(store.selectedAccountId || undefined)
    const skipped = result.skipped_count ? `，跳过停用策略 ${result.skipped_count} 个` : ''
    ElMessage.success(`回播完成，共回播 ${result.replayed_count} 个策略${skipped}`)
    await loadStrategies()
  } catch (error: any) {
    ElMessage.error(`回播策略失败: ${error.message}`)
  } finally {
    replayAllLoading.value = false
  }
}

// 监听账户切换，重新加载策略
watch(() => store.selectedAccountId, (newId) => {
  if (newId) {
    loadStrategies()
  }
})

</script>

<style scoped>
.strategy {
  padding: 0;
  width: 100%;
}

.el-table {
  width: 100%;
}

.table-wrapper {
  width: 100%;
  overflow-x: auto;
}

.card-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.signal-detail {
  font-size: 12px;
  line-height: 1.8;
  min-width: 150px;
}

.signal-detail > div {
  display: block;
}

.signal-detail .exit-info {
  margin-top: 8px;
  padding-top: 8px;
  border-top: 1px solid var(--el-border-color);
}

.text-long {
  color: var(--el-color-danger);
  font-weight: 500;
}

.text-short {
  color: var(--el-color-primary);
  font-weight: 500;
}

.unit-label {
  margin-left: 8px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.position-info {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 4px;
}

.pos-separator {
  color: var(--el-text-color-secondary);
  margin: 0 2px;
}

.pos-long {
  color: var(--el-color-danger);
  font-weight: 500;
}

.pos-short {
  color: var(--el-color-success);
  font-weight: 500;
}

.mismatch-icon {
  color: var(--el-color-warning);
}

.pos-price {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.text-empty {
  color: var(--el-text-color-placeholder);
}

/* 勾选状态的 checkbox 显示红色 */
.checkbox-paused :deep(.el-checkbox__input.is-checked .el-checkbox__inner) {
  background-color: var(--el-color-danger);
  border-color: var(--el-color-danger);
}

.checkbox-paused :deep(.el-checkbox__input.is-checked + .el-checkbox__label) {
  color: var(--el-color-danger);
}

/* 移动端适配 */
@media (max-width: 768px) {
  .card-header {
    flex-direction: column;
    align-items: stretch;
  }

  .card-header .el-space {
    width: 100%;
    justify-content: flex-start;
  }
}
</style>
