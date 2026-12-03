<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue';
import { ElMessage } from 'element-plus';
import {
  api,
  request,
  type Definition,
  type EvaluatorDetail,
  type EvaluatorSummary,
} from '../../../api/evaluations';
import CodeRuleEditor from './CodeRuleEditor.vue';
import EvaluatorVersions from './EvaluatorVersions.vue';
import EvaluatorTaskHistory from './EvaluatorTaskHistory.vue';
import { traceBuiltinRuleCode } from '../utils/code-rule-templates';

const props = defineProps<{
  initialId?: string;
  initialPreset?: EvaluatorSummary;
}>();
const emit = defineEmits<{
  close: [];
  changed: [];
  launch: [id: string];
  dirtyChange: [value: boolean];
}>();
const detail = ref<EvaluatorDetail | null>(null),
  historical = ref<Definition | null>(null);
const name = ref(''),
  description = ref(''),
  busy = ref(false),
  error = ref(''),
  baseline = ref('');
const value = ref<Definition>({
  kind: 'rule',
  dimension: 'tool_use',
  metric: `custom_code_${crypto.randomUUID().replaceAll('-', '')}`,
  severity: 'standard',
  implementation_id: 'code_rule',
  implementation_version: '1',
  children: [],
  combination: null,
  config: {
    language: 'python-subset-v1',
    input_format: 'trace-v1',
    pass_threshold: 1,
    source: `def exec_evaluation(trace):
    # 替换为 Agent 实际上报的必需工具名
    required_tool_name = "credit_inquiry"
    spans = trace["spans"]
    matched = [s for s in spans if s.get("operation_type") == "tool" and s.get("name") == required_tool_name]
    if len(matched) > 0:
        return EvalOutput(score=1, reason="已调用必需工具", span_ids=[s["span_id"] for s in matched])
    return EvalOutput(score=0, reason="未调用必需工具：" + required_tool_name)
`,
  },
});
const readOnly = computed(() => !!historical.value || (!!detail.value && !detail.value.draft));
const templateReady = ref(!props.initialPreset);
const showForm = computed(() => templateReady.value && (!props.initialId || !!detail.value));
function snapshot() {
  return JSON.stringify([name.value, description.value, value.value]);
}
const dirty = computed(() => !readOnly.value && snapshot() !== baseline.value);
watch([dirty, busy], ([d, b]) => emit('dirtyChange', d || b));
function selectVersion(version: Definition | null) {
  historical.value = version;
  const source = version ?? detail.value?.draft ?? detail.value?.latest;
  if (source) value.value = JSON.parse(JSON.stringify(source));
  baseline.value = snapshot();
}
async function load(id: string) {
  detail.value = await api.evaluator(id);
  name.value = detail.value.evaluator.name;
  description.value = detail.value.evaluator.description;
  selectVersion(null);
}
async function loadPreset(preset: EvaluatorSummary) {
  const template = await api.evaluator(preset.id);
  const { evaluator } = template;
  const custom = evaluator.source === 'user';
  const source = custom ? (template.draft ?? template.latest) : template.latest;
  if (source?.kind !== 'rule' || evaluator.archived || evaluator.owner_evaluator_id)
    throw new Error('该规则模板已不可用，请重新选择。');
  if (custom) {
    value.value = {
      ...value.value,
      dimension: source.dimension,
      severity: source.severity,
      implementation_id: source.implementation_id,
      implementation_version: source.implementation_version,
      config: structuredClone(source.config),
    };
    name.value = evaluator.name.slice(0, 124) + '（副本）';
  } else {
    value.value = {
      ...value.value,
      dimension: source.dimension,
      severity: source.severity,
      config: { ...value.value.config, source: traceBuiltinRuleCode([source.implementation_id]) },
    };
    name.value = preset.name;
  }
  description.value = evaluator.description;
  baseline.value = snapshot();
  templateReady.value = true;
}
async function action(work: () => Promise<void>) {
  if (busy.value) return;
  busy.value = true;
  error.value = '';
  try {
    await work();
  } catch (e) {
    error.value = String(e);
  } finally {
    busy.value = false;
  }
}
async function refresh() {
  if (!detail.value) return;
  // Version controls own their mutation lock; refresh must not skip because of it.
  try {
    await load(detail.value.evaluator.id);
    emit('changed');
  } catch (e) {
    error.value = String(e);
  }
}
async function save() {
  await action(async () => {
    if (!name.value.trim() || !value.value.metric.trim()) throw new Error('请填写名称和指标标识。');
    const {
      kind,
      dimension,
      metric,
      severity,
      implementation_id,
      implementation_version,
      config,
      children,
      combination,
    } = value.value;
    const draft = {
      kind,
      dimension,
      metric,
      severity,
      implementation_id,
      implementation_version,
      config,
      children,
      combination,
    };
    if (!detail.value) {
      const created = await request<EvaluatorDetail>('/evaluators', 'POST', {
        name: name.value.trim(),
        description: description.value,
        draft,
      });
      // Retain the identity even if the following refresh fails; retries never create duplicates.
      detail.value = { ...created, latest: null };
    } else {
      const path = '/evaluators/' + encodeURIComponent(detail.value.evaluator.id);
      await request(path, 'PATCH', { name: name.value.trim(), description: description.value });
      await request(path + '/drafts/current', 'PUT', draft);
    }
    await load(detail.value.evaluator.id);
    emit('changed');
    ElMessage.success('草稿已保存，发布并启用后可在评测任务中选用');
  });
}
async function publish() {
  await action(async () => {
    if (!detail.value || dirty.value) throw new Error('请先保存草稿');
    const id = detail.value.evaluator.id,
      path = '/evaluators/' + encodeURIComponent(id);
    await request(path + '/drafts/publish', 'POST');
    await load(id);
    emit('changed');
    await request(path, 'PATCH', { enabled: true });
    await load(id);
    emit('changed');
    ElMessage.success('已发布并启用，可在评测任务中选择此评估器');
  });
}
async function toggle() {
  await action(async () => {
    if (!detail.value) return;
    const id = detail.value.evaluator.id;
    await request('/evaluators/' + encodeURIComponent(id), 'PATCH', {
      enabled: !detail.value.evaluator.enabled,
    });
    await load(id);
    emit('changed');
  });
}
function close() {
  if (busy.value || (dirty.value && !window.confirm('放弃未保存的规则修改？'))) return;
  emit('close');
}
function beforeUnload(event: BeforeUnloadEvent) {
  if (dirty.value || busy.value) {
    event.preventDefault();
    event.returnValue = '';
  }
}
onMounted(async () => {
  baseline.value = snapshot();
  window.addEventListener('beforeunload', beforeUnload);
  const preset = props.initialPreset;
  if (props.initialId) await action(() => load(props.initialId!));
  else if (preset) await action(() => loadPreset(preset));
});
onUnmounted(() => {
  window.removeEventListener('beforeunload', beforeUnload);
  emit('dirtyChange', false);
});
</script>

<template>
  <el-dialog
    class="code-rule-dialog"
    :model-value="true"
    :title="initialId ? '规则评估器' : '新建规则评估器'"
    width="min(1280px,96vw)"
    :before-close="close"
    :close-on-click-modal="false"
    :close-on-press-escape="!busy"
    :show-close="!busy"
  >
    <p v-if="error" role="alert" class="notice error">{{ error }}</p>
    <template v-if="showForm">
      <EvaluatorTaskHistory
        :evaluator-id="detail?.evaluator.id ?? ''"
        :latest-version="detail?.latest?.version"
        :current-version="historical?.version"
        :enabled="!!detail"
        divider
      >
        <p v-if="detail" class="muted">
          {{
            historical
              ? 'v' + historical.version + ' · 只读'
              : detail.draft
                ? '当前草稿'
                : 'v' + detail.latest?.version + ' · 已发布'
          }}
          ·
          {{
            detail.evaluator.enabled ? '已启用' : '未启用'
          }}。任务冻结发布版本，修改草稿不影响历史结果。
        </p>
        <EvaluatorVersions
          v-if="detail"
          :key="
            detail.evaluator.id +
            String(detail.draft?.content_sha256) +
            String(detail.latest?.version)
          "
          :item="detail"
          :allow-create="true"
          :unsaved="dirty"
          :disabled="busy"
          :active-version="historical?.version"
          @select="selectVersion"
          @busy="busy = $event"
          @refresh="refresh"
          @removed="
            emit('changed');
            emit('close');
          "
        />
        <fieldset :disabled="busy" class="code-fields">
          <div class="form-grid">
            <label class="field full"
              >名称<input
                class="input"
                v-model="name"
                aria-label="规则评估器名称"
                maxlength="128"
                :readonly="readOnly"
            /></label>
            <label class="field full"
              >描述<textarea
                class="input"
                v-model="description"
                aria-label="规则评估器描述"
                rows="2"
                :readonly="readOnly"
              />
            </label>
          </div>
          <CodeRuleEditor
            v-if="value.implementation_id === 'code_rule'"
            v-model="value"
            :disabled="readOnly || busy"
          />
          <p v-else>
            规则实现：{{ value.implementation_id }} · v{{ value.implementation_version }}
          </p>
        </fieldset>
      </EvaluatorTaskHistory>
    </template>
    <template #footer>
      <button class="secondary" :disabled="busy" @click="close">关闭</button>
      <button v-if="showForm && !readOnly" class="secondary" :disabled="busy" @click="save">
        保存草稿
      </button>
      <button
        v-if="detail?.draft && !historical"
        class="primary"
        :disabled="busy || dirty"
        @click="publish"
      >
        发布并启用
      </button>
      <button v-if="detail?.latest" class="secondary" :disabled="busy || dirty" @click="toggle">
        {{ detail.evaluator.enabled ? '停用' : '启用' }}
      </button>
      <button
        v-if="detail?.latest && detail.evaluator.enabled && !historical"
        class="primary"
        :disabled="busy || dirty"
        @click="emit('launch', detail.evaluator.id)"
      >
        打开测评配置
      </button>
    </template>
  </el-dialog>
</template>

<style scoped>
.code-fields {
  border: 0;
  padding: 0;
  margin-top: 16px;
  min-width: 0;
}
</style>

<style>
.el-overlay .el-dialog.code-rule-dialog:not(.is-fullscreen) {
  margin-top: 3vh;
  max-height: 94vh;
}
.el-overlay .el-dialog.code-rule-dialog:not(.is-fullscreen) .el-dialog__body {
  max-height: calc(94vh - 140px);
}
</style>
