<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import {
  apiMergeRoles,
  apiRolePersonas,
  apiRoles,
  apiSessionBindings,
  apiSetRoleAlias,
  apiUpdateSessionBindings,
  type DefaultProbe,
  type RolePersonaRow,
  type RoleRow,
  type SessionBindingRow,
} from "../api";
import { app, bootstrap, notify } from "../state";
import { timeAgo } from "../lib/format";

const roles = ref<RoleRow[]>([]);
const personas = ref<RolePersonaRow[]>([]);
const busy = ref(false);
const editing = ref<string>("");
const draftName = ref("");
const mergeSource = ref<RoleRow | null>(null);
const mergeTarget = ref("");
const mergeVisible = ref(false);
const onlyInUse = ref(true);
const defaultPersona = ref("");
const defaultSource = ref("");
const probes = ref<DefaultProbe[]>([]);
const bindings = ref<SessionBindingRow[]>([]);
const bindingsLoading = ref(false);
const selectedUmos = ref<string[]>([]);
const bindTarget = ref("");
const bindVisible = ref(false);
const bindingMode = ref<"default" | "custom">("default");
const bindOptions = computed(() =>
  personas.value
    .map((p) => p.persona_id)
    .filter((p) => p !== "[%None]")
    .concat(defaultPersona.value ? [defaultPersona.value] : [])
    .filter((p, i, arr) => arr.indexOf(p) === i),
);
const sourceStale = computed(() => {
  const s = defaultSource.value;
  return (
    !!s &&
    s !== "context.get_config" &&
    s !== "persona_manager.get_default_persona_v3 (核心 API)"
  );
});

async function load() {
  busy.value = true;
  try {
    const [roleRes, personaRes] = await Promise.all([apiRoles(), apiRolePersonas()]);
    roles.value = roleRes.items;
    personas.value = personaRes.items;
    defaultPersona.value = roleRes.default_persona || "";
    defaultSource.value = roleRes.default_persona_source || "";
    probes.value = roleRes.default_persona_probes || [];
    await loadBindings();
  } catch (e: any) {
    notify(e?.message || String(e), true);
  } finally {
    busy.value = false;
  }
}

async function loadBindings() {
  bindingsLoading.value = true;
  try {
    const res = await apiSessionBindings();
    bindings.value = res.items || [];
    selectedUmos.value = [];
    if (!bindTarget.value && res.default_persona) bindTarget.value = res.default_persona;
  } catch (e: any) {
    notify(e?.message || String(e), true);
  } finally {
    bindingsLoading.value = false;
  }
}

const filteredBindings = computed(() =>
  bindingMode.value === "default"
    ? bindings.value.filter((b) => b.persona_id !== defaultPersona.value)
    : bindings.value,
);

function openBindDialog(target: string) {
  if (!selectedUmos.value.length) {
    notify("请先勾选要改绑的会话", true);
    return;
  }
  bindTarget.value = target || defaultPersona.value;
  bindVisible.value = true;
}

async function commitBindings() {
  if (!selectedUmos.value.length || !bindTarget.value) return;
  try {
    const res = await apiUpdateSessionBindings(selectedUmos.value, bindTarget.value);
    notify(
      `已改绑 ${res.updated} 个会话${res.failed ? `，失败 ${res.failed} 个：${res.errors.join("；")}` : ""}`,
      !!res.failed,
    );
    bindVisible.value = false;
    await load();
    await bootstrap(true);
  } catch (e: any) {
    notify(e?.message || String(e), true);
  }
}

const rolesView = computed(() =>
  onlyInUse.value ? roles.value.filter((role) => role.in_use) : roles.value,
);
const personasView = computed(() =>
  onlyInUse.value ? personas.value.filter((item) => item.in_use) : personas.value,
);
const unusedRoles = computed(() => roles.value.filter((role) => !role.in_use).length);
const unusedPersonas = computed(() => personas.value.filter((item) => !item.in_use).length);

function startAlias(role: RoleRow) {
  editing.value = role.role_id;
  draftName.value = role.alias || "";
}

async function commitAlias(role: RoleRow) {
  const alias = draftName.value.trim();
  if (alias === (role.alias || "")) {
    editing.value = "";
    return;
  }
  try {
    await apiSetRoleAlias(role.role_id, alias);
    notify(alias ? `别名已设为「${alias}」` : "已清除别名");
    editing.value = "";
    await load();
    await bootstrap(true);
  } catch (e: any) {
    notify(e?.message || String(e), true);
  }
}

const roleTitle = (role: RoleRow) => role.alias || role.display_name || role.role_id;

function startMerge(role: RoleRow) {
  mergeSource.value = role;
  mergeTarget.value = roles.value.find((r) => r.role_id !== role.role_id)?.role_id || "";
  mergeVisible.value = true;
}

async function commitMerge() {
  if (!mergeSource.value || !mergeTarget.value) return;
  try {
    const res = await apiMergeRoles(mergeTarget.value, mergeSource.value.role_id);
    notify(`已合并：移动 ${res.moved} 人，合并同人 ${res.merged} 份（取最高）`);
    mergeVisible.value = false;
    mergeSource.value = null;
    await bootstrap(true);
    await load();
  } catch (e: any) {
    notify(e?.message || String(e), true);
  }
}

const personaCount = (roleId: string) => personas.value.filter((p) => p.role_id === roleId).length;

const systemRoleIds = computed(
  () => new Set(personas.value.filter((p) => p.persona_kind === "none").map((p) => p.role_id)),
);

function mergeSystemRole(role: RoleRow) {
  const target = roles.value.find((r) => r.is_default && r.role_id !== role.role_id);
  if (!target) {
    notify("没找到当前默认角色，请用「并入其它角色」手动选择目标", true);
    return;
  }
  mergeSource.value = role;
  mergeTarget.value = target.role_id;
  mergeVisible.value = true;
}

const targetOptions = computed(() =>
  roles.value
    .filter((role) => role.role_id !== mergeSource.value?.role_id)
    .map((role) => ({
      label: `${roleTitle(role)}${role.in_use ? "" : "（未使用）"}`,
      value: role.role_id,
    })),
);

onMounted(load);
</script>

<template>
  <div class="card">
    <div class="card-h">
      <div class="card-t">角色</div>
      <n-tag size="small" round :bordered="false">使用中 {{ roles.length - unusedRoles }}</n-tag>
      <n-tag v-if="unusedRoles" size="small" round :bordered="false" type="warning">
        未使用 {{ unusedRoles }}
      </n-tag>
      <div class="spacer"></div>
      <div class="row">
        <n-switch v-model:value="onlyInUse" size="small" />
        <span class="muted">只看使用中</span>
      </div>
    </div>

    <p class="faint" style="margin: 0 0 12px">
      当前 AstrBot 默认人格：<span class="mono">{{ defaultPersona || "—" }}</span>
      <span v-if="defaultSource"> · 读取来源：{{ defaultSource }}</span>
      （带「默认」标签的角色就是它，改默认人格会实时跟着变，不用重启）。别名会用在指令输出和控制台里；
      没设别名时，指令退回显示 QQ 昵称。「使用中」= 当前默认人格、有会话绑定到该人格、或已有分数记录；
      三者都没有的空壳不算，关掉上面的开关可以看到全部。
    </p>

    <div v-if="sourceStale" class="card" style="margin: 0 0 12px; padding: 10px 12px">
      <div class="card-h" style="margin: 0 0 6px">
        <div class="card-t">默认人格读取诊断</div>
        <n-tag size="tiny" round :bordered="false" type="warning">没能从配置读到</n-tag>
      </div>
      <p class="faint" style="margin: 0 0 6px">
        现在用的是回退值，可能与 AstrBot WebUI 里刚改的默认人格不一致。下面是逐条读取结果：
      </p>
      <div v-for="(p, i) in probes" :key="i" class="mono faint">
        {{ p.source }} → {{ p.error || p.persona_id || "空" }}<template v-if="p.runtime"> · runtime={{ p.runtime }}</template>
        <div v-if="p.shape" style="padding-left: 12px">
          类型={{ p.shape.type }} · 顶层键={{ (p.shape.top_keys || []).join(", ") }}
          <template v-if="p.shape.agent_keys && p.shape.agent_keys.length">
            · agent 键={{ p.shape.agent_keys.join(", ") }}
          </template>
        </div>
      </div>
    </div>

    <p class="faint" style="margin: 0 0 12px">
      「无自定义人格」对应 AstrBot 的 <span class="mono">[%None]</span> 哨兵值：某个会话明确不使用任何人格
      （多为旧版本迁移遗留）。它<strong>不是脏数据</strong>：那一行有会话绑定与真实的好感记录，
      插件不会自动删有数据的角色；下方映射表里标为「系统值」。不想单独留，就在该行点
      「并入默认角色」，把这份数据按取最高并进当前默认人格的角色，系统角色随即消失（不可撤销）。
    </p>

    <table>
      <thead>
        <tr>
          <th>角色</th>
          <th style="width: 90px">人格数</th>
          <th style="width: 80px">会话</th>
          <th style="width: 80px">用户数</th>
          <th style="width: 110px">最近活跃</th>
          <th style="width: 210px"></th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="role in rolesView" :key="role.role_id">
          <td>
            <div v-if="editing === role.role_id" class="row">
              <n-input v-model:value="draftName" size="small" style="width: 180px" placeholder="留空 = 使用 QQ 昵称" />
              <n-button size="small" type="primary" @click="commitAlias(role)">保存</n-button>
              <n-button size="small" quaternary @click="editing = ''">取消</n-button>
            </div>
            <div v-else>
              <div class="row" style="gap: 6px">
                <span style="font-weight: 550">{{ roleTitle(role) }}</span>
                <n-tag v-if="role.is_default" size="tiny" round :bordered="false" type="success">默认</n-tag>
                <n-tag v-if="role.alias" size="tiny" round :bordered="false" type="info">别名</n-tag>
                <n-tag v-if="!role.in_use" size="tiny" round :bordered="false" type="warning">未使用</n-tag>
              </div>
              <div class="faint">
                {{ role.role_id }}<template v-if="role.alias && role.display_name"> · {{ role.display_name }}</template>
              </div>
            </div>
          </td>
          <td class="mono">{{ personaCount(role.role_id) }}</td>
          <td class="mono">{{ role.bound_sessions }}</td>
          <td class="mono">{{ role.users }}</td>
          <td class="faint">{{ role.last_active_at ? timeAgo(role.last_active_at) : "—" }}</td>
          <td>
            <div class="row" v-if="editing !== role.role_id">
              <n-button size="small" quaternary @click="startAlias(role)">设置别名</n-button>
              <n-button
                v-if="systemRoleIds.has(role.role_id)"
                size="small"
                quaternary
                type="warning"
                :disabled="roles.length < 2"
                @click="mergeSystemRole(role)"
              >
                并入默认角色
              </n-button>
              <n-button size="small" quaternary :disabled="roles.length < 2" @click="startMerge(role)">
                并入其它角色
              </n-button>
            </div>
          </td>
        </tr>
        <tr v-if="!rolesView.length">
          <td colspan="5">
            <div class="empty">
              {{ busy ? "加载中…" : onlyInUse ? "还没有使用中的角色（先让机器人聊几句）" : "还没有角色" }}
            </div>
          </td>
        </tr>
      </tbody>
    </table>
  </div>

  <div class="card" style="margin-top: 12px">
    <div class="card-h">
      <div class="card-t">会话人格绑定</div>
      <n-tag size="small" round :bordered="false">{{ filteredBindings.length }} 个会话</n-tag>
      <div class="spacer"></div>
      <div class="row">
        <n-switch v-model:value="bindingMode" size="small" />
        <span class="muted">{{ bindingMode === "default" ? "只看非默认" : "全部" }}</span>
      </div>
      <n-button
        size="small"
        type="primary"
        :disabled="!selectedUmos.length"
        @click="openBindDialog(bindTarget || defaultPersona)"
      >
        改绑到{{ bindTarget || defaultPersona || "默认人格" }}
      </n-button>
    </div>

    <p class="faint" style="margin: 0 0 12px">
      这里列出 AstrBot 里<strong>显式绑定了人格</strong>的会话（含 <span class="mono">[%None]</span> 系统值）。
      勾选后点「改绑」即可把这些会话统一切到指定人格，不用逐群发 <span class="mono">/persona</span> 命令。
      <strong>改的是 AstrBot 会话配置</strong>，改完后这些会话的新互动才会记到新人格对应的角色；
      旧角色上的历史分数仍需用上面的「并入默认角色」搬迁。
    </p>

    <div class="field" style="margin: 0 0 12px; max-width: 320px">
      <label>目标人格</label>
      <n-select
        v-model:value="bindTarget"
        size="small"
        filterable
        :options="bindOptions.map((p) => ({ label: p, value: p }))"
      />
    </div>

    <table>
      <thead>
        <tr>
          <th style="width: 36px"></th>
          <th>会话</th>
          <th style="width: 160px">当前人格</th>
          <th style="width: 160px">归属角色</th>
          <th style="width: 130px">绑定来源</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in filteredBindings" :key="row.umo">
          <td><n-checkbox v-model:checked="selectedUmos" :value="row.umo" /></td>
          <td>
            <div>{{ row.title || "（无标题对话）" }}</div>
            <div class="mono faint" style="font-size: 12px">{{ row.umo }}</div>
          </td>
          <td class="mono">
            {{ row.persona_id }}
            <n-tag v-if="row.is_system" size="tiny" round :bordered="false" type="info">系统值</n-tag>
          </td>
          <td>{{ row.role_name || row.role_id || "—" }}</td>
          <td class="faint">
            {{ row.source === "both" ? "会话 + 会话级覆盖" : row.source === "session_config" ? "会话级覆盖" : "对话绑定" }}
            <template v-if="row.session_config_persona && row.session_config_persona !== row.persona_id">
              <div class="mono" style="font-size: 12px">覆盖值：{{ row.session_config_persona }}</div>
            </template>
          </td>
        </tr>
        <tr v-if="!filteredBindings.length">
          <td colspan="5">
            <div class="empty">
              {{ bindingsLoading ? "加载中…" : bindingMode === "default" ? "没有非默认人格的绑定会话" : "没有显式绑定人格的会话（都在走全局默认）" }}
            </div>
          </td>
        </tr>
      </tbody>
    </table>
  </div>

  <div class="card">
    <div class="card-h">
      <div class="card-t">人格 → 角色</div>
      <div class="spacer"></div>
      <div class="card-s">
        人格删掉后映射仍保留，分数不会丢
        <template v-if="unusedPersonas"> · 另有 {{ unusedPersonas }} 个人格未使用</template>
      </div>
    </div>
    <table>
      <thead>
        <tr>
          <th>人格</th>
          <th style="width: 100px">人格状态</th>
          <th style="width: 110px">使用情况</th>
          <th>归属角色</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="item in personasView" :key="item.persona_id">
          <td class="mono">
            {{ item.persona_id }}
            <n-tag v-if="item.is_default" size="tiny" round :bordered="false" type="success">默认</n-tag>
          </td>
          <td>
            <n-tag v-if="item.persona_kind === 'none'" size="small" round :bordered="false" type="info">
              系统值
            </n-tag>
            <n-tag v-else size="small" round :bordered="false" :type="item.persona_exists ? 'success' : 'warning'">
              {{ item.persona_exists ? "存在" : "已移除" }}
            </n-tag>
          </td>
          <td>
            <n-tag v-if="item.in_use" size="small" round :bordered="false">
              {{ item.bound_sessions }} 会话 · {{ item.users }} 人
            </n-tag>
            <n-tag v-else size="small" round :bordered="false" type="warning">未使用</n-tag>
          </td>
          <td>{{ item.role_name }}</td>
        </tr>
        <tr v-if="!personasView.length">
          <td colspan="4"><div class="empty">还没有人格映射</div></td>
        </tr>
      </tbody>
    </table>
  </div>

  <n-modal v-model:show="mergeVisible">
    <div class="dialog">
      <div class="card-h" style="margin: 0"><div class="card-t">合并角色</div></div>
      <p class="muted" style="margin: 0">
        把「{{ mergeSource?.display_name || mergeSource?.role_id }}」并入下面选中的角色。
        同一用户两份分数取最高，被并入角色的数据会整体移走，操作不可撤销。
      </p>
      <div class="field">
        <label>并入到</label>
        <n-select v-model:value="mergeTarget" :options="targetOptions" />
      </div>
      <div class="row" style="justify-content: flex-end">
        <n-button quaternary @click="mergeVisible = false">取消</n-button>
        <n-button type="primary" @click="commitMerge">确认合并</n-button>
      </div>
    </div>
  </n-modal>

  <n-modal v-model:show="bindVisible">
    <div class="dialog">
      <div class="card-h" style="margin: 0"><div class="card-t">批量改绑会话人格</div></div>
      <p class="muted" style="margin: 0">
        把选中的 <strong>{{ selectedUmos.length }}</strong> 个会话统一改绑到
        <span class="mono">{{ bindTarget || defaultPersona }}</span>。
        这会同时修改 AstrBot 的会话配置与会话级人格覆盖，改完立即生效，<strong>操作不可撤销</strong>。
        旧人格角色上的历史分数不会自动搬，需另外用「并入默认角色」处理。
      </p>
      <div class="row" style="justify-content: flex-end; margin-top: 12px">
        <n-button quaternary @click="bindVisible = false">取消</n-button>
        <n-button type="primary" @click="commitBindings">确认改绑</n-button>
      </div>
    </div>
  </n-modal>
</template>
