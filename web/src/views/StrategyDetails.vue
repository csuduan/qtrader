<template>
  <div class="strategy-details">
    <el-page-header @back="goBack" :title="`策略详情 - ${strategyId}`" class="header" />

    <el-skeleton v-if="loading" :rows="6" animated />

    <template v-else>
      <!-- 策略基本信息及操作 -->
      <el-card shadow="hover" class="section">
        <template #header>
          <span>基本信息</span>
        </template>
        <el-descriptions :column="descColumn" border v-if="strategy">
          <el-descriptions-item label="策略ID">{{ strategy.strategy_id }}</el-descriptions-item>
          <el-descriptions-item label="合约">{{ strategy.symbol || '-' }}</el-descriptions-item>
          <el-descriptions-item label="启用开关">
            <el-switch
              v-model="strategy.enabled"
              @change="handleToggleEnabled"
              :loading="actionLoading"
            />
          </el-descriptions-item>
          <el-descriptions-item label="交易控制">
            <el-space :size="20">
              <el-checkbox
                v-model="strategy.opening_paused"
                @change="handleTradingStatusChange"
              >
                暂停开仓
              </el-checkbox>
              <el-checkbox
                v-model="strategy.closing_paused"
                @change="handleTradingStatusChange"
              >
                暂停平仓
              </el-checkbox>
            </el-space>
          </el-descriptions-item>
        </el-descriptions>
      </el-card>

    <!-- 策略参数设置 -->
    <el-card shadow="hover" class="section">
      <template #header>
        <span>参数设置</span>
      </template>
      <el-form :model="paramsForm" label-width="140px" v-if="strategy">
        <!-- 基础参数 -->
        <el-divider content-position="left">基础参数</el-divider>
        <el-row :gutter="20">
          <el-col v-for="param in strategy.base_params" :key="param.key" :xs="24" :sm="12" :md="8">
            <el-form-item :label="param.label">
              <el-input v-if="param.type === 'string'" v-model="paramsForm[param.key]" style="width: 100%"/>
              <el-input-number
                v-else-if="param.type === 'int' || param.type === 'float'"
                v-model="paramsForm[param.key]"
                :step="param.type === 'float' ? 0.001 : 1"
                :precision="param.type === 'float' ? 4 : 0"
                style="width: 100%"
              />
              <el-switch v-else-if="param.type === 'bool'" v-model="paramsForm[param.key]" />
              <el-select v-else-if="param.type === 'select'" v-model="paramsForm[param.key]" style="width: 100%">
                <el-option
                  v-for="opt in param.options"
                  :key="String(opt.value)"
                  :label="opt.label"
                  :value="opt.value"
                />
              </el-select>
              <el-time-picker
                v-else-if="param.type === 'time'"
                v-model="paramsForm[param.key]"
                format="HH:mm:ss"
                value-format="HH:mm:ss"
                style="width: 100%"
              />
            </el-form-item>
          </el-col>
        </el-row>

        <!-- 扩展参数 -->
        <el-divider content-position="left">扩展参数</el-divider>
        <el-row :gutter="20" v-if="strategy.ext_params && strategy.ext_params.length > 0">
          <el-col v-for="param in strategy.ext_params" :key="param.key" :xs="24" :sm="12" :md="8">
            <el-form-item :label="param.label">
              <el-input v-if="param.type === 'string'" v-model="paramsForm[param.key]" style="width: 100%" />
              <el-input-number
                v-else-if="param.type === 'int' || param.type === 'float'"
                v-model="paramsForm[param.key]"
                :step="param.type === 'float' ? 0.001 : 1"
                :precision="param.type === 'float' ? 4 : 0"
                style="width: 100%"
              />
              <el-switch v-else-if="param.type === 'bool'" v-model="paramsForm[param.key]" />
              <el-select v-else-if="param.type === 'select'" v-model="paramsForm[param.key]" style="width: 100%">
                <el-option
                  v-for="opt in param.options"
                  :key="String(opt.value)"
                  :label="opt.label"
                  :value="opt.value"
                />
              </el-select>
              <el-time-picker
                v-else-if="param.type === 'time'"
                v-model="paramsForm[param.key]"
                format="HH:mm:ss"
                value-format="HH:mm:ss"
                style="width: 100%"
              />
            </el-form-item>
          </el-col>
        </el-row>

        <el-form-item>
          <el-space>
            <el-button type="primary" @click="handleSaveParams" :loading="saveLoading">保存参数</el-button>
            <el-button @click="handleInitStrategy" :loading="actionLoading">初始化策略</el-button>
          </el-space>
        </el-form-item>
      </el-form>
    </el-card>

    <!-- 策略信号设置 -->
    <el-card shadow="hover" class="section">
      <template #header>
        <span>信号与持仓</span>
      </template>
      <el-alert
        v-if="signalNetMismatch"
        type="warning"
        :closable="false"
        style="margin-bottom: 12px;"
        :title="`信号净头寸(${fmtNetVolume(signalNetTotal)})与持仓净头寸(${fmtNetVolume(posNetVolume)})不一致，请核对信号台账或持仓`"
      />
      <el-divider content-position="left">今日信号</el-divider>
      <div class="table-wrapper">
        <el-table
          :data="strategy?.signals || []"
          stripe
          empty-text="今日暂无有效信号"
          :size="isMobile ? 'small' : 'default'"
          style="margin-bottom: 20px;"
        >
          <el-table-column label="方向" width="70">
            <template #default="{ row }">
              <el-tag :type="row.side > 0 ? 'danger' : 'primary'" size="small">
                {{ row.side > 0 ? '多' : '空' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="symbol" label="合约" width="90" />
          <el-table-column label="建仓" min-width="150">
            <template #default="{ row }">
              {{ fmtSignalTime(row.entry_date, row.entry_time) }} @ {{ row.entry_price || '-' }} × {{ Math.abs(row.entry_volume || 0) }}
            </template>
          </el-table-column>
          <el-table-column label="状态" width="90">
            <template #default="{ row }">
              <el-tag :type="getSignalStatus(row).type" size="small">{{ getSignalStatus(row).text }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="净头寸" width="80">
            <template #default="{ row }">
              <span :class="signalNetVolume(row) > 0 ? 'profit-positive' : signalNetVolume(row) < 0 ? 'profit-negative' : ''">
                {{ fmtNetVolume(signalNetVolume(row)) }}
              </span>
            </template>
          </el-table-column>
          <el-table-column v-if="!isMobile" label="退出" min-width="150">
            <template #default="{ row }">
              <span v-if="row.exit_date">{{ fmtSignalTime(row.exit_date, row.exit_time) }} @ {{ row.exit_price || '-' }}</span>
              <span v-else>-</span>
            </template>
          </el-table-column>
          <el-table-column v-if="!isMobile" label="原因" min-width="140" show-overflow-tooltip>
            <template #default="{ row }">
              {{ [row.entry_reason, row.exit_reason].filter(Boolean).join(' / ') || '-' }}
            </template>
          </el-table-column>
          <el-table-column label="操作" :width="isMobile ? 110 : 130">
            <template #default="{ row }">
              <el-button type="primary" :size="isMobile ? 'small' : 'default'" text @click="handleEditSignal(row)">编辑</el-button>
              <el-button type="danger" :size="isMobile ? 'small' : 'default'" text @click="handleDeleteSignal(row)">删除</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
      <!-- 添加信号按钮 -->
      <el-button type="primary" style="margin-bottom: 20px;" @click="handleAddSignal">
        <el-icon><Plus /></el-icon> 添加信号
      </el-button>
      <el-divider content-position="left">当前持仓</el-divider>

      <!-- 多合约持仓表格（只读） -->
      <div class="table-wrapper">
        <el-table
          :data="editablePositions"
          stripe
          style="margin-bottom: 20px;"
          v-loading="positionLoading"
          :empty-text="positionLoading ? '加载中...' : '暂无持仓'"
          :size="isMobile ? 'small' : 'default'"
        >
          <el-table-column prop="symbol" label="合约" width="80" />
          <el-table-column label="多头持仓" :width="isMobile ? 70 : 160">
            <template #default="{ row }">
              <span>{{ row.pos_long }}<span v-if="!isMobile"> (今{{ row.pos_long_td }}/昨{{ row.pos_long_yd }})</span></span>
            </template>
          </el-table-column>
          <el-table-column label="空头持仓" :width="isMobile ? 70 : 160">
            <template #default="{ row }">
              <span>{{ row.pos_short }}<span v-if="!isMobile"> (今{{ row.pos_short_td }}/昨{{ row.pos_short_yd }})</span></span>
            </template>
          </el-table-column>
          <el-table-column v-if="!isMobile" label="多头均价" width="130">
            <template #default="{ row }">
              {{ row.hold_price_long?.toFixed(2) || '-' }}
            </template>
          </el-table-column>
          <el-table-column v-if="!isMobile" label="空头均价" width="130">
            <template #default="{ row }">
              {{ row.hold_price_short?.toFixed(2) || '-' }}
            </template>
          </el-table-column>
          <el-table-column label="平仓盈亏" width="90">
            <template #default="{ row }">
              <span :class="row.close_profit > 0 ? 'profit-positive' : row.close_profit < 0 ? 'profit-negative' : ''">
                {{ row.close_profit?.toFixed(2) || '0.00' }}
              </span>
            </template>
          </el-table-column>
          <el-table-column label="操作" :width="isMobile ? 100 : undefined">
            <template #default="{ row, $index }">
              <el-button type="primary" :size="isMobile ? 'small' : 'default'" text @click="handleEditPosition(row)">编辑</el-button>
              <el-button type="danger" :size="isMobile ? 'small' : 'default'" text @click="handleDeletePosition(row, $index)">删除</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
      <!-- 添加持仓按钮 -->
      <el-button type="primary" @click="handleAddPosition" :loading="savePositionLoading">
        <el-icon><Plus /></el-icon> 添加持仓
      </el-button>
    </el-card>

    <!-- 指标走势（解释信号产生原因） -->
    <StrategyIndicatorChart :strategy-id="strategyId" class="section" />

    <!-- 信号编辑对话框 -->
    <el-dialog
      v-model="signalDialogVisible"
      :title="signalDialogIsAdd ? '添加信号' : '编辑信号'"
      width="90%"
      style="max-width: 600px"
      :close-on-click-modal="false"
    >
      <el-form :model="signalForm" label-width="100px">
        <el-form-item label="净头寸">
          <span :class="signalDialogNet > 0 ? 'profit-positive' : signalDialogNet < 0 ? 'profit-negative' : ''">
            {{ fmtNetVolume(signalDialogNet) }}
          </span>
        </el-form-item>
        <el-form-item label="状态">
          <el-space>
            <el-tag :type="getSignalStatus(signalForm).type" size="small">
              {{ getSignalStatus(signalForm).text }}
            </el-tag>
            <el-tooltip placement="right" :show-after="100">
              <template #content>
                <div>入场中：建仓未成交完，建仓指令执行/重试中</div>
                <div>持仓中：建仓完成，等待退出触发</div>
                <div>退出中：已触发退出，退出指令执行/重试中</div>
                <div>已结束：退出完成（或无建仓成交作废），不再发单</div>
              </template>
              <el-icon><QuestionFilled /></el-icon>
            </el-tooltip>
          </el-space>
        </el-form-item>
        <el-form-item label="信号方向">
          <el-radio-group v-model="signalForm.side">
            <el-radio :label="1">多头</el-radio>
            <el-radio :label="-1">空头</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="入场日期">
          <el-date-picker
            v-model="signalForm.entry_date"
            type="date"
            value-format="YYYY-MM-DD"
            placeholder="选择日期"
            :clearable="false"
            style="width: 100%"
          />
        </el-form-item>
        <el-form-item label="入场时间">
          <el-time-picker
            v-model="signalForm.entry_time"
            format="HH:mm:ss"
            value-format="HH:mm:ss"
            placeholder="选择时间"
            style="width: 100%"
          />
        </el-form-item>
        <el-form-item label="入场价格">
          <el-input-number v-model="signalForm.entry_price" :min="0" :step="0.1" :precision="2" style="width: 100%" />
        </el-form-item>
        <el-form-item label="入场手数">
          <el-input-number v-model="signalForm.entry_volume" :min="1" :max="100" style="width: 100%" />
        </el-form-item>
        <el-form-item label="建仓成交手数">
          <el-input-number v-model="signalForm.entry_filled_volume" :min="0" :max="100" style="width: 100%" />
        </el-form-item>
        <el-form-item label="退场日期">
          <el-date-picker
            v-model="signalForm.exit_date"
            type="date"
            value-format="YYYY-MM-DD"
            placeholder="选择日期"
            style="width: 100%"
          />
        </el-form-item>
        <el-form-item label="退场时间">
          <el-time-picker
            v-model="signalForm.exit_time"
            format="HH:mm:ss"
            value-format="HH:mm:ss"
            placeholder="选择时间"
            style="width: 100%"
          />
        </el-form-item>
        <el-form-item label="退场价格">
          <el-input-number v-model="signalForm.exit_price" :min="0" :step="0.1" :precision="2" style="width: 100%" />
        </el-form-item>
        <el-form-item label="退场原因">
          <el-input v-model="signalForm.exit_reason" placeholder="退场原因" />
        </el-form-item>
        <el-form-item label="退出成交手数">
          <el-input-number v-model="signalForm.exit_filled_volume" :min="0" :max="100" style="width: 100%" />
        </el-form-item>
        <el-alert
          type="warning"
          :closable="false"
          title="成交手数与退场日期为台账修正（标记人工已完成的建仓/退出），不会触发实际报单"
        />
      </el-form>
      <template #footer>
        <el-button @click="signalDialogVisible = false">取消</el-button>
        <el-button type="primary" @click="handleSaveSignal" :loading="saveSignalLoading">保存</el-button>
      </template>
    </el-dialog>

    <!-- 添加/编辑持仓对话框 -->
    <el-dialog
      v-model="positionDialogVisible"
      :title="positionDialogTitle"
      width="90%"
      style="max-width: 600px"
      :close-on-click-modal="false"
    >
      <el-form :model="positionDialogForm" label-width="120px" ref="positionFormRef" :rules="positionFormRules">
        <el-form-item label="合约代码" prop="symbol">
          <el-input v-model="positionDialogForm.symbol" placeholder="如: IM2506" :disabled="positionDialogIsEdit" />
        </el-form-item>

        <el-divider content-position="left">多头持仓</el-divider>
        <el-row :gutter="20">
          <el-col :xs="24" :sm="12">
            <el-form-item label="今仓">
              <el-input-number v-model="positionDialogForm.pos_long_td" :min="0" :max="1000" style="width: 100%" />
            </el-form-item>
          </el-col>
          <el-col :xs="24" :sm="12">
            <el-form-item label="昨仓">
              <el-input-number v-model="positionDialogForm.pos_long_yd" :min="0" :max="1000" style="width: 100%" />
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item label="持仓均价">
          <el-input-number v-model="positionDialogForm.hold_price_long" :min="0" :step="0.01" :precision="2" style="width: 100%" />
        </el-form-item>
        <el-form-item label="平仓盈亏">
          <el-input-number v-model="positionDialogForm.close_profit_long" :step="0.01" :precision="2" style="width: 100%" />
        </el-form-item>

        <el-divider content-position="left">空头持仓</el-divider>
        <el-row :gutter="20">
          <el-col :xs="24" :sm="12">
            <el-form-item label="今仓">
              <el-input-number v-model="positionDialogForm.pos_short_td" :min="0" :max="1000" style="width: 100%" />
            </el-form-item>
          </el-col>
          <el-col :xs="24" :sm="12">
            <el-form-item label="昨仓">
              <el-input-number v-model="positionDialogForm.pos_short_yd" :min="0" :max="1000" style="width: 100%" />
            </el-form-item>
          </el-col>
        </el-row>
        <el-form-item label="持仓均价">
          <el-input-number v-model="positionDialogForm.hold_price_short" :min="0" :step="0.01" :precision="2" style="width: 100%" />
        </el-form-item>
                <el-form-item label="平仓盈亏">
          <el-input-number v-model="positionDialogForm.close_profit_short" :step="0.01" :precision="2" style="width: 100%" />
        </el-form-item>


      </el-form>
      <template #footer>
        <el-button @click="positionDialogVisible = false">取消</el-button>
        <el-button type="primary" @click="handleSavePositionDialog" :loading="savePositionLoading">保存</el-button>
      </template>
    </el-dialog>

    <!-- 报单指令历史 -->
    <el-card shadow="hover" class="section">
      <template #header>
        <div class="card-header">
          <span>报单指令历史</span>
          <div class="header-actions">
            <el-button type="primary" size="small" @click="showAddOrderCmdDialog">新增指令</el-button>
            <el-radio-group v-model="orderCmdFilter" @change="loadOrderCmds" size="small">
              <el-radio-button label="active">进行中</el-radio-button>
              <el-radio-button label="finished">已完成</el-radio-button>
              <el-radio-button label="all">全部</el-radio-button>
            </el-radio-group>
          </div>
        </div>
      </template>
      <div class="table-wrapper">
        <el-table :data="sortedOrderCmds" stripe v-loading="orderCmdsLoading" table-layout="auto" :size="isMobile ? 'small' : 'default'">
          <el-table-column v-if="!isMobile" prop="cmd_id" label="指令ID" width="120" show-overflow-tooltip/>
          <el-table-column prop="symbol" label="合约" width="80" />
          <el-table-column label="方向" :width="isMobile ? 50 : 80">
            <template #default="{ row }">
              <el-tag :type="row.direction === 'BUY' ? 'danger' : 'primary'" size="small">
                {{ row.direction === 'BUY' ? '买' : '卖' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="开平" :width="isMobile ? 60 : 80">
            <template #default="{ row }">
              <el-tag size="small">{{ getOffsetText(row.offset) }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column prop="remark" label="备注" :width="isMobile ? 120 : 150" show-overflow-tooltip>
            <template #default="{ row }">
              {{ row.remark || '-' }}
            </template>
          </el-table-column>
          <el-table-column prop="volume" label="目标手数" :width="isMobile ? 60 : 100" />
          <el-table-column prop="filled_volume" label="已成交" :width="isMobile ? 60 : 100" />
          <el-table-column prop="filled_price" label="成交均价" :width="isMobile ? 70 : 100">
            <template #default="{ row }">{{ row.filled_price?.toFixed(2) || '-' }}</template>
          </el-table-column>
          <el-table-column prop="status" label="状态" :width="isMobile ? 70 : 100">
            <template #default="{ row }">
              <el-tag :type="getStatusType(row.status)" size="small">
                {{ getStatusText(row.status) }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column v-if="!isMobile" prop="finish_reason" label="完成原因" width="180" show-overflow-tooltip/>
          <el-table-column v-if="!isMobile" prop="total_orders" label="报单次数" width="100"/>
          <el-table-column v-if="!isMobile" prop="created_at" label="创建时间" width="180">
            <template #default="{ row }">{{ formatDateTime(row.created_at) }}</template>
          </el-table-column>
        </el-table>
      </div>
    </el-card>
    </template>

    <!-- 新增指令对话框 -->
    <el-dialog v-model="addOrderCmdDialogVisible" title="新增报单指令" width="90%" style="max-width: 500px">
      <el-form :model="orderCmdForm" label-width="100px" :rules="orderCmdFormRules" ref="orderCmdFormRef">
        <el-form-item label="合约代码" prop="symbol">
          <el-input v-model="orderCmdForm.symbol" placeholder="如: IM2603" />
        </el-form-item>
        <el-form-item label="操作类型" prop="offset">
          <el-select v-model="orderCmdForm.offset" placeholder="请选择">
            <el-option label="开仓" value="OPEN" />
            <el-option label="平仓" value="CLOSE" />
            <el-option label="平今" value="CLOSETODAY" />
          </el-select>
        </el-form-item>
        <el-form-item label="方向" prop="direction">
          <el-radio-group v-model="orderCmdForm.direction">
            <el-radio label="BUY">买入</el-radio>
            <el-radio label="SELL">卖出</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="手数" prop="volume">
          <el-input-number v-model="orderCmdForm.volume" :min="1" :max="100" />
        </el-form-item>
        <el-form-item label="目标价格" prop="price">
          <el-input-number v-model="orderCmdForm.price" :min="0" :step="0.1" :precision="2" placeholder="0表示市价" />
          <div class="form-tip">设置为0表示市价单</div>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="addOrderCmdDialogVisible = false">取消</el-button>
        <el-button type="primary" @click="handleAddOrderCmd" :loading="addOrderCmdLoading">发送</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { ref, onMounted, onUnmounted, computed } from 'vue'
import { useRouter, useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { useStore } from '@/stores'
import { strategyApi } from '@/api'
import StrategyIndicatorChart from '@/components/StrategyIndicatorChart.vue'

const router = useRouter()
const route = useRoute()
const store = useStore()

const strategyId = route.params.strategyId as string
const strategy = ref<any>(null)
const loading = ref(false)
const actionLoading = ref(false)
const saveLoading = ref(false)
const saveSignalLoading = ref(false)
const savePositionLoading = ref(false)
const descColumn = ref(3)
const isMobile = ref(false)

const updateIsMobile = () => {
  isMobile.value = window.innerWidth <= 768
}

const paramsForm = ref<Record<string, any>>({
  symbol: '',
  bar: 'M1',
  volume_per_trade: 1,
  max_position: 5,
  take_profit_pct: 0.015,
  stop_loss_pct: 0.015,
  slippage: 0,
  force_exit_time: '14:55:00'
})

const signalDialogVisible = ref(false)
const signalDialogIsAdd = ref(false)
const signalForm = ref<any>({
  signal_id: '',
  side: 1,
  entry_date: '',
  entry_time: '',
  entry_price: 0,
  entry_volume: 1,
  entry_filled_volume: 0,
  exit_date: '',
  exit_time: '',
  exit_price: 0,
  exit_reason: '',
  exit_filled_volume: 0
})
// 弹窗净头寸随表单实时计算 = (建仓成交 - 退出成交) × 方向
const signalDialogNet = computed(
  () =>
    ((signalForm.value.entry_filled_volume || 0) - (signalForm.value.exit_filled_volume || 0)) *
    (signalForm.value.side || 0)
)

// 持仓净头寸 = 多头 - 空头
const posNetVolume = computed(() => (strategy.value?.pos_long || 0) - (strategy.value?.pos_short || 0))
// 信号净头寸合计（台账口径，前端按信号列表汇总）与持仓净头寸对账
const signalNetTotal = computed(
  () => ((strategy.value?.signals || []) as any[]).reduce((sum, s) => sum + signalNetVolume(s), 0)
)
const signalNetMismatch = computed(() => signalNetTotal.value !== posNetVolume.value)

const positionForm = ref<any>({
  pos_long: 0,
  pos_short: 0,
  pos_price: null
})

// 可编辑的持仓列表
const editablePositions = ref<any[]>([])
const positionLoading = ref(false)

// 原始持仓数据备份（用于取消编辑）
const originalPositions = ref<any[]>([])

const orderCmds = ref<any[]>([])
const orderCmdsLoading = ref(false)
const orderCmdFilter = ref<'all' | 'active' | 'finished'>('active')

// 按创建时间倒序排序的报单指令
const sortedOrderCmds = computed(() => {
  if (!orderCmds.value || orderCmds.value.length === 0) return []
  return [...orderCmds.value].sort((a, b) => {
    const timeA = a.created_at ? new Date(a.created_at).getTime() : 0
    const timeB = b.created_at ? new Date(b.created_at).getTime() : 0
    return timeB - timeA
  })
})

// 新增指令对话框
const addOrderCmdDialogVisible = ref(false)
const addOrderCmdLoading = ref(false)
const orderCmdFormRef = ref()
const orderCmdForm = ref({
  symbol: '',
  direction: 'BUY' as 'BUY' | 'SELL',
  offset: 'OPEN' as 'OPEN' | 'CLOSE' | 'CLOSETODAY',
  volume: 1,
  price: 0
})
const orderCmdFormRules = {
  symbol: [{ required: true, message: '请输入合约代码', trigger: 'blur' }],
  offset: [{ required: true, message: '请选择操作类型', trigger: 'change' }],
  direction: [{ required: true, message: '请选择方向', trigger: 'change' }],
  volume: [{ required: true, message: '请输入手数', trigger: 'blur' }]
}

// 持仓编辑对话框
const positionDialogVisible = ref(false)
const positionDialogTitle = computed(() => positionDialogIsEdit.value ? '编辑持仓' : '添加持仓')
const positionDialogIsEdit = ref(false)
const positionFormRef = ref()
const positionDialogForm = ref({
  symbol: '',
  pos_long_td: 0,
  pos_long_yd: 0,
  pos_short_td: 0,
  pos_short_yd: 0,
  hold_price_long: 0,
  hold_price_short: 0,
  close_profit_long: 0,
  close_profit_short: 0
})
const positionFormRules = {
  symbol: [{ required: true, message: '请输入合约代码', trigger: 'blur' }]
}

function goBack() {
  router.push('/strategy')
}

function formatDateTime(dateStr: string | undefined): string {
  if (!dateStr) return '-'
  const date = new Date(dateStr)
  return date.toLocaleString('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit'
  })
}

function fmtSignalTime(date?: string, time?: string | null): string {
  if (!date && !time) return '-'
  return [date, time].filter(Boolean).join(' ')
}

function getSignalStatus(sig: any): { text: string; type: string } {
  // 状态统一本地推导（入场中/持仓中/退出中/已结束，逻辑与后端Signal.status一致），
  // 列表与编辑弹窗共用同一口径，编辑表单改动时弹窗内实时联动
  const text = deriveSignalStatus(sig)
  const types: Record<string, string> = {
    入场中: 'info',
    持仓中: 'warning',
    退出中: 'primary',
    已结束: 'success'
  }
  return { text, type: types[text] || 'info' }
}

function deriveSignalStatus(sig: any): string {
  const vol = Math.abs(sig.entry_volume || 0)
  if (sig.exit_date) {
    const exitFilled = sig.exit_filled_volume || 0
    // 该退的都退了（含无建仓成交的作废信号）即结束
    return exitFilled >= vol || exitFilled >= (sig.entry_filled_volume || 0) ? '已结束' : '退出中'
  }
  return (sig.entry_filled_volume || 0) < vol ? '入场中' : '持仓中'
}

function signalNetVolume(sig: any): number {
  // 信号净头寸 = (建仓成交 - 退出成交) × 方向
  return ((sig.entry_filled_volume || 0) - (sig.exit_filled_volume || 0)) * (sig.side || 0)
}

function fmtNetVolume(net: number): string {
  if (net > 0) return `+${net}`
  return `${net}`
}

function todayStr(): string {
  const d = new Date()
  const m = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${d.getFullYear()}-${m}-${day}`
}

function getOffsetText(offset: string | undefined): string {
  const map: Record<string, string> = {
    'OPEN': '开',
    'CLOSE': '平',
    'CLOSETODAY': '平今'
  }
  return map[offset || ''] || offset || '-'
}

function getStatusType(status: string | undefined): string {
  const map: Record<string, string> = {
    'PENDING': 'info',
    'RUNNING': 'primary',
    'FINISHED': 'success'
  }
  return map[status || ''] || 'info'
}

function getStatusText(status: string | undefined): string {
  const map: Record<string, string> = {
    'PENDING': '待执行',
    'RUNNING': '执行中',
    'FINISHED': '已完成'
  }
  return map[status || ''] || status || '-'
}

async function loadStrategy() {
  loading.value = true
  try {
    strategy.value = await strategyApi.getStrategy(strategyId, store.selectedAccountId || undefined)

    // 从base_params和ext_params构建paramsForm
    if (strategy.value.base_params) {
      paramsForm.value = {}
      for (const param of [...strategy.value.base_params, ...(strategy.value.ext_params || [])]) {
        paramsForm.value[param.key] = param.value
      }
    } else {
      // 向后兼容：使用旧的params字段
      const params = strategy.value.params || {}
      const extParams = strategy.value.ext_params || {}
      paramsForm.value = {
        ...params,
        ...extParams
      }
    }

    // 初始化持仓表单（独立）
    positionForm.value = {
      pos_long: strategy.value.pos_long || 0,
      pos_short: strategy.value.pos_short || 0,
      pos_price: strategy.value.pos_price || null
    }

    // 初始化可编辑持仓列表
    initEditablePositions()
  } catch (error: any) {
    ElMessage.error(`加载策略失败: ${error.message}`)
    strategy.value = null
  } finally {
    loading.value = false
  }
}

async function loadOrderCmds() {
  orderCmdsLoading.value = true
  try {
    const status = orderCmdFilter.value === 'all' ? undefined : orderCmdFilter.value
    orderCmds.value = await strategyApi.getStrategyOrderCmds(strategyId, { status }, store.selectedAccountId || undefined)
  } catch (error: any) {
    ElMessage.error(`加载报单指令失败: ${error.message}`)
  } finally {
    orderCmdsLoading.value = false
  }
}

async function handleToggleEnabled(enabled: boolean) {
  actionLoading.value = true
  try {
    if (enabled) {
      await strategyApi.enableStrategy(strategyId, store.selectedAccountId || undefined)
      ElMessage.success('策略已启用')
    } else {
      await strategyApi.disableStrategy(strategyId, store.selectedAccountId || undefined)
      ElMessage.success('策略已禁用')
    }
    await loadStrategy()
  } catch (error: any) {
    ElMessage.error(`操作失败: ${error.message}`)
  } finally {
    actionLoading.value = false
  }
}

async function handleTradingStatusChange() {
  actionLoading.value = true
  try {
    await strategyApi.setTradingStatus(
      strategyId,
      {
        opening_paused: strategy.value.opening_paused,
        closing_paused: strategy.value.closing_paused
      },
      store.selectedAccountId || undefined
    )
    ElMessage.success('交易状态已更新')
  } catch (error: any) {
    ElMessage.error(`更新交易状态失败: ${error.message}`)
    await loadStrategy()
  } finally {
    actionLoading.value = false
  }
}

async function handleInitStrategy() {
  actionLoading.value = true
  try {
    await strategyApi.initStrategy(strategyId, store.selectedAccountId || undefined)
    ElMessage.success('策略初始化成功')
    await loadStrategy()
  } catch (error: any) {
    ElMessage.error(`初始化策略失败: ${error.message}`)
  } finally {
    actionLoading.value = false
  }
}

async function handleSaveParams() {
  saveLoading.value = true
  try {
    await strategyApi.updateStrategy(strategyId, paramsForm.value, store.selectedAccountId || undefined)
    ElMessage.success('参数保存成功')
    await loadStrategy()
  } catch (error: any) {
    ElMessage.error(`保存参数失败: ${error.message}`)
  } finally {
    saveLoading.value = false
  }
}

function handleEditSignal(row: any) {
  signalDialogIsAdd.value = false
  signalForm.value = {
    signal_id: row.signal_id || '',
    side: row.side > 0 ? 1 : -1,
    entry_date: row.entry_date || '',
    entry_time: row.entry_time || '',
    entry_price: row.entry_price || 0,
    entry_volume: Math.abs(row.entry_volume || 0) || 1,
    entry_filled_volume: row.entry_filled_volume || 0,
    exit_date: row.exit_date || '',
    exit_time: row.exit_time || '',
    exit_price: row.exit_price || 0,
    exit_reason: row.exit_reason || '',
    exit_filled_volume: row.exit_filled_volume || 0
  }
  signalDialogVisible.value = true
}

function handleAddSignal() {
  signalDialogIsAdd.value = true
  signalForm.value = {
    signal_id: '',
    side: 1,
    entry_date: todayStr(),
    entry_time: '',
    entry_price: 0,
    entry_volume: paramsForm.value.volume_per_trade || 1,
    entry_filled_volume: 0,
    exit_date: '',
    exit_time: '',
    exit_price: 0,
    exit_reason: '',
    exit_filled_volume: 0
  }
  signalDialogVisible.value = true
}

async function handleSaveSignal() {
  if ((signalForm.value.entry_filled_volume || 0) > (signalForm.value.entry_volume || 0)) {
    ElMessage.warning('建仓成交手数不能大于入场手数')
    return
  }
  if ((signalForm.value.exit_filled_volume || 0) > (signalForm.value.entry_filled_volume || 0)) {
    ElMessage.warning('退出成交手数不能大于建仓成交手数')
    return
  }
  if ((signalForm.value.exit_filled_volume || 0) > 0 && !signalForm.value.exit_date) {
    ElMessage.warning('设置退出成交手数前请先选择退场日期')
    return
  }
  saveSignalLoading.value = true
  try {
    const body: any = { ...signalForm.value, exit_date: signalForm.value.exit_date || '' }
    if (signalDialogIsAdd.value) body.add = true
    await strategyApi.updateStrategySignal(strategyId, body, store.selectedAccountId || undefined)
    ElMessage.success('信号保存成功')
    signalDialogVisible.value = false
    await loadStrategy()
  } catch (error: any) {
    ElMessage.error(`保存信号失败: ${error.message}`)
  } finally {
    saveSignalLoading.value = false
  }
}

async function handleDeleteSignal(row: any) {
  try {
    await ElMessageBox.confirm(
      `确定删除信号 ${row.signal_id}（${row.side > 0 ? '多' : '空'} ${Math.abs(row.entry_volume || 0)}手）？删除后不可恢复；未了结信号删除后其持仓将失去台账跟踪`,
      '删除信号',
      { confirmButtonText: '删除', cancelButtonText: '取消', type: 'warning' }
    )
  } catch {
    return
  }
  try {
    await strategyApi.deleteStrategySignal(strategyId, row.signal_id, store.selectedAccountId || undefined)
    ElMessage.success('信号已删除')
    await loadStrategy()
  } catch (error: any) {
    ElMessage.error(`删除信号失败: ${error.message}`)
  }
}

// ==================== 多合约持仓管理 ====================

function initEditablePositions() {
  // 从策略的 positions 初始化，如果没有则使用主合约持仓创建一个
  const positions = strategy.value?.positions || []

  if (positions.length > 0) {
    editablePositions.value = positions.map((p: any) => ({
      ...p,
      pos_long: p.pos_long || (p.pos_long_td || 0) + (p.pos_long_yd || 0),
      pos_short: p.pos_short || (p.pos_short_td || 0) + (p.pos_short_yd || 0),
      _editing: false
    }))
  } else if (strategy.value?.pos_long || strategy.value?.pos_short) {
    // 兼容旧数据：使用主合约持仓创建一条记录
    editablePositions.value = [{
      symbol: strategy.value?.symbol || '',
      pos_long: strategy.value.pos_long || 0,
      pos_long_td: strategy.value.pos_long || 0,
      pos_long_yd: 0,
      pos_short: strategy.value.pos_short || 0,
      pos_short_td: strategy.value.pos_short || 0,
      pos_short_yd: 0,
      pos_net: (strategy.value.pos_long || 0) - (strategy.value.pos_short || 0),
      hold_price_long: strategy.value.pos_price || 0,
      hold_price_short: strategy.value.pos_price || 0,
      position_profit: 0,
      close_profit: 0,
      _editing: false
    }]
  } else {
    editablePositions.value = []
  }

  // 备份原始数据
  originalPositions.value = JSON.parse(JSON.stringify(editablePositions.value))
}

function handleAddPosition() {
  // 打开添加持仓对话框
  positionDialogIsEdit.value = false
  positionDialogForm.value = {
    symbol: strategy.value?.symbol || '',
    pos_long_td: 0,
    pos_long_yd: 0,
    pos_short_td: 0,
    pos_short_yd: 0,
    hold_price_long: 0,
    hold_price_short: 0,
    close_profit_long: 0,
    close_profit_short: 0
  }
  positionDialogVisible.value = true
}

function handleEditPosition(row: any) {
  // 打开编辑持仓对话框
  positionDialogIsEdit.value = true
  positionDialogForm.value = {
    symbol: row.symbol,
    pos_long_td: row.pos_long_td || 0,
    pos_long_yd: row.pos_long_yd || 0,
    pos_short_td: row.pos_short_td || 0,
    pos_short_yd: row.pos_short_yd || 0,
    hold_price_long: row.hold_price_long || 0,
    hold_price_short: row.hold_price_short || 0,
    close_profit_long: row.close_profit_long || 0,
    close_profit_short: row.close_profit_short || 0
  }
  positionDialogVisible.value = true
}

async function handleSavePositionDialog() {
  await positionFormRef.value?.validate()
  savePositionLoading.value = true
  try {
    // 构建保存的持仓数据
    const positionData = {
      symbol: positionDialogForm.value.symbol,
      pos_long_td: positionDialogForm.value.pos_long_td || 0,
      pos_long_yd: positionDialogForm.value.pos_long_yd || 0,
      pos_short_td: positionDialogForm.value.pos_short_td || 0,
      pos_short_yd: positionDialogForm.value.pos_short_yd || 0,
      hold_price_long: positionDialogForm.value.hold_price_long || 0,
      hold_price_short: positionDialogForm.value.hold_price_short || 0,
      close_profit_long: positionDialogForm.value.close_profit_long || 0,
      close_profit_short: positionDialogForm.value.close_profit_short || 0
    }

    // 调用 API 保存持仓
    await strategyApi.updateStrategyPositionDetail(
      strategyId,
      positionData,
      store.selectedAccountId || undefined
    )

    ElMessage.success(positionDialogIsEdit.value ? '持仓更新成功' : '持仓添加成功')
    positionDialogVisible.value = false

    // 刷新策略数据
    await loadStrategy()
  } catch (error: any) {
    ElMessage.error(`保存持仓失败: ${error.message}`)
  } finally {
    savePositionLoading.value = false
  }
}

async function handleDeletePosition(row: any, index: number) {
  try {
    await ElMessageBox.confirm(
      `确定要删除 ${row.symbol || '该合约'} 的持仓吗？`,
      '确认删除',
      { confirmButtonText: '确定', cancelButtonText: '取消', type: 'warning' }
    )

    positionLoading.value = true
    try {
      // 调用 API 删除持仓（清空该合约持仓）
      await strategyApi.deleteStrategyPosition(
        strategyId,
        row.symbol,
        store.selectedAccountId || undefined
      )

      ElMessage.success('持仓已删除')
      editablePositions.value.splice(index, 1)
      originalPositions.value.splice(index, 1)

      // 刷新策略数据
      await loadStrategy()
    } catch (error: any) {
      ElMessage.error(`删除持仓失败: ${error.message}`)
    } finally {
      positionLoading.value = false
    }
  } catch {
    // 用户取消
  }
}

function showAddOrderCmdDialog() {
  // 预填充合约代码
  if (strategy.value?.symbol) {
    orderCmdForm.value.symbol = strategy.value.symbol
  }
  // 重置表单
  orderCmdForm.value.direction = 'BUY'
  orderCmdForm.value.offset = 'OPEN'
  orderCmdForm.value.volume = 1
  orderCmdForm.value.price = 0
  addOrderCmdDialogVisible.value = true
}

async function handleAddOrderCmd() {
  await orderCmdFormRef.value?.validate()
  addOrderCmdLoading.value = true
  try {
    const result = await strategyApi.sendStrategyOrderCmd(
      strategyId,
      {
        symbol: orderCmdForm.value.symbol,
        direction: orderCmdForm.value.direction,
        offset: orderCmdForm.value.offset,
        volume: orderCmdForm.value.volume,
        price: orderCmdForm.value.price
      },
      store.selectedAccountId || undefined
    )
    ElMessage.success(`报单指令已发送: ${result.cmd_id}`)
    addOrderCmdDialogVisible.value = false
    // 刷新报单指令列表
    await loadOrderCmds()
  } catch (error: any) {
    ElMessage.error(`发送报单指令失败: ${error.message}`)
  } finally {
    addOrderCmdLoading.value = false
  }
}

function updateDescColumn() {
  const width = window.innerWidth
  if (width <= 768) {
    descColumn.value = 1
  } else if (width <= 1200) {
    descColumn.value = 2
  } else {
    descColumn.value = 3
  }
}

onMounted(async () => {
  updateDescColumn()
  updateIsMobile()
  window.addEventListener('resize', updateDescColumn)
  window.addEventListener('resize', updateIsMobile)
  await loadStrategy()
  await loadOrderCmds()
})

onUnmounted(() => {
  window.removeEventListener('resize', updateDescColumn)
  window.removeEventListener('resize', updateIsMobile)
})
</script>

<style scoped>
.strategy-details {
  padding: 20px;
  max-width: 1400px;
  margin: 0 auto;
}

@media (max-width: 768px) {
  .strategy-details {
    padding: 12px;
  }
}

.header {
  margin-bottom: 20px;
}

.header :deep(.el-page-header__title) {
  color: #409eff;
}

.header :deep(.el-page-header__content) {
  color: #409eff;
}

.header :deep(.el-icon) {
  color: #409eff;
}

.section {
  margin-bottom: 20px;
}

.action-buttons {
  margin-top: 20px;
  padding-top: 20px;
  border-top: 1px solid var(--el-border-color);
}

.card-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.header-actions {
  display: flex;
  gap: 12px;
  align-items: center;
  flex-wrap: wrap;
}

.table-wrapper {
  width: 100%;
  overflow-x: auto;
}

.form-tip {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  margin-top: 4px;
}

.profit-positive {
  color: #f56c6c;
  font-weight: 500;
}

.profit-negative {
  color: #67c23a;
  font-weight: 500;
}
</style>
