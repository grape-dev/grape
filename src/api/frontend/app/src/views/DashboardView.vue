<template>
  <div class="dbv">
    <!-- Issue #7037：进入仓库后的托管不完整提示——列表信标进入干活语境不可见，
         同一 i18n 键与同一跳转（设置页该仓「仓库接入」）。 -->
    <div v-if="credHintVisible" class="dbv-credhint">
      <span>{{ hostHintText() }}</span>
      <a @click="openRepoAccessFromWorkspace">{{ G.I18N.t('settings.host.repo_access_title') }}</a>
    </div>
    <!-- ═══ 加载/错误态 ═══ -->
    <div v-if="loadError" class="error">{{ loadError }}</div>
    <TinyLoadingTip v-else-if="!loaded" :text="t('loading')" />

    <!-- ═══ 创建新场景模式 ═══ -->
    <template v-else-if="mode === 'create'">
      <AGBreadcrumb :items="createCrumbs" />
      <div class="cd dbv-headcard">
        <div class="dbv-headrow">
          <div
            class="dbv-scene-icon"
            style="cursor: pointer"
            @click="iconPickerOpen = !iconPickerOpen"
          >
            {{ createIcon }}
          </div>
          <div class="dbv-headfields">
            <input
              v-model="createName"
              class="dbv-name-input"
              :placeholder="t('scene_name_placeholder')"
            />
            <input v-model="createDesc" class="dbv-desc-input" :placeholder="t('desc_optional')" />
            <div v-if="iconPickerOpen" class="dbv-iconpicker">
              <span
                v-for="ic in CUSTOM_ICONS"
                :key="ic"
                :class="['dbv-iconpick', { on: ic === createIcon }]"
                @click="createIcon = ic"
                >{{ ic }}</span
              >
            </div>
          </div>
          <button class="ap-btn" style="margin-top: 4px" @click="saveCreateScene()">
            {{ t('save') }}
          </button>
        </div>
      </div>
      <div class="det-card-wrap">
        <div class="dbv-sechead">
          <h2>{{ t('execution_flow') }}</h2>
        </div>
        <!-- Issue #3508：健康查询失败兜底——可读错误 + 重试，不白屏 -->
        <div v-if="sceneEngineHealth.error" class="dbv-enghealth-err">
          ⚠️ {{ sceneEngineHealth.error }}
          <a @click="retrySceneEngineHealth">{{ t('retry') }}</a>
        </div>
        <div class="ap-grid">
          <template v-for="(node, i) in editNodes" :key="node.id">
            <div :class="['ap-nd', { off: node.enabled === false }]">
              <div class="ap-nd-top" :style="{ background: agentColor(node.id) }"></div>
              <div class="ap-nd-head">
                <span
                  class="ap-nd-num"
                  :style="{ background: agentColor(node.id) + '22', color: agentColor(node.id) }"
                  >{{ i + 1 }}</span
                >
                <template v-if="nodeInlineEditing === node.id + ':display_name'">
                  <span class="ap-nd-icon">{{ agentIcon(node.id) }}</span>
                  <input
                    v-model="nodeInlineVal"
                    class="ap-nd-name-input"
                    maxlength="50"
                    @click.stop
                    @keyup.enter="saveCreateNodeInline(node, 'display_name')"
                    @blur="saveCreateNodeInline(node, 'display_name')"
                  />
                </template>
                <span
                  v-else
                  class="ap-nd-name ap-nd-editable"
                  title="点击编辑名称"
                  @click.stop="enterNodeInline(node, 'display_name')"
                  >{{ agentIcon(node.id) }} {{ nodeDisplayName(node) }}</span
                >
                <span v-if="nodeSoulActive(node)" class="dbv-soul-badge soul-badge-btn"
                  :title="nodeSoulTitle(node)" @click.stop="openSoulModal(node.id)"
                  >Soul</span
                >
                <span
                  v-if="canToggle(node.id)"
                  class="ap-nd-toggle"
                  :style="{ color: node.enabled === false ? 'var(--g)' : 'var(--r)' }"
                  @click.stop="toggleAgent(node.id)"
                  >{{ node.enabled === false ? '✓' : '✕' }}</span
                >
              </div>
              <div v-if="node.enabled !== false" class="ap-nd-desc">
                <textarea
                  v-if="nodeInlineEditing === node.id + ':duty'"
                  v-model="nodeInlineVal"
                  class="ap-nd-duty-input"
                  maxlength="200"
                  rows="2"
                  @click.stop
                  @keyup.enter="saveCreateNodeInline(node, 'duty')"
                  @blur="saveCreateNodeInline(node, 'duty')"
                ></textarea>
                <span
                  v-else
                  class="ap-nd-editable"
                  title="点击编辑职责"
                  @click.stop="enterNodeInline(node, 'duty')"
                  >{{ nodeDuty(node) }}</span
                >
              </div>
              <div v-else class="ap-nd-off-lbl">{{ t('not_needed_in_scene') }}</div>
              <div class="ap-nd-hr"></div>
              <div class="ap-nd-skillbox">
                <div class="ap-nd-lbl">{{ t('label_skill') }}</div>
                <template v-if="node.enabled !== false">
                  <button
                    type="button"
                    class="ap-nd-engbtn dbv-skillbtn"
                    :class="{ 'is-unset': !(node.skill_display_name || node.skill) && !soulText(node) }"
                    :title="nodeSoulTitle(node)"
                    @click.stop="openSkillModal(node.id)"
                  >
                    <span class="dbv-skillbtn-t">{{
                      nodeSkillDisplay(node)
                    }}</span>
                  </button>
                  <span v-if="node.is_user_skill" class="dbv-skill-badge">{{
                    t('dv2.skill_user_badge', { owner: node.skill_owner || '-' })
                  }}</span>
                </template>
                <span v-else class="ap-nd-none">{{ t('agent_disabled') }}</span>
              </div>
              <div class="ap-nd-engbox">
                <div class="ap-nd-lbl">{{ t('label_engine') }}</div>
                <template v-if="node.enabled !== false">
                  <div v-html="engineBadgeHtml(node)"></div>
                  <!-- Issue #3508：引擎健康双指标（健康分 / 物理可达性 + 可读原因） -->
                  <div v-html="engineHealthChipHtml(node)"></div>
                  <button class="ap-nd-engbtn" @click.stop="openEngineModal(node.id)">
                    {{ t('select_engine') }}
                  </button>
                </template>
                <span v-else class="ap-nd-none">none</span>
              </div>
            </div>
            <span v-if="i < editNodes.length - 1" class="ap-arr">→</span>
          </template>
        </div>
      </div>
      <!-- PR 订阅 -->
      <div class="det-card-wrap dbv-prsub">
        <div style="flex: 1; min-width: 0">
          <div class="dbv-prsub-t">{{ t('pr_sub_title') }}</div>
          <div class="dbv-prsub-d">
            {{ t('pr_sub_desc') }}
          </div>
        </div>
        <span class="dbv-switch" :class="{ on: createPrSub }" @click="createPrSub = !createPrSub"
          ><span class="dbv-knob"></span
        ></span>
      </div>
      <!-- 高级选项 -->
      <div class="det-card-wrap">
        <div class="dbv-sechead">
          <h2>{{ t('advanced_options') }}</h2>
        </div>
        <div class="adv-row">
          <span class="adv-label">{{ t('work_branch') }}</span>
          <AGSearchSelect
            v-model="advWorkBranch"
            class="adv-branchsel"
            :options="branchOptions"
            :placeholder="t('branch_search_placeholder')"
            :loading="branchesLoading"
            :loading-text="t('branches_loading')"
            :error-text="branchesError ? t('branches_load_failed') : ''"
            :retry-text="t('retry')"
            :empty-text="t('branch_no_match')"
            @retry="retryBranches()"
            @open="onBranchMenuOpen"
          />
          <button class="ap-btn" @click="newBranchOpen = !newBranchOpen">
            {{ newBranchOpen ? t('cancel') : t('create_branch') }}
          </button>
        </div>
        <div v-if="newBranchOpen" class="dbv-newbranch">
          <input v-model="newBranchName" :placeholder="t('branch_name')" class="dbv-nb-input" />
          <AGSearchSelect
            v-model="newBranchRef"
            class="dbv-nb-sel"
            :options="branchOptions"
            :placeholder="t('branch_search_placeholder')"
            :loading="branchesLoading"
            :loading-text="t('branches_loading')"
            :error-text="branchesError ? t('branches_load_failed') : ''"
            :retry-text="t('retry')"
            :empty-text="t('branch_no_match')"
            @retry="retryBranches()"
            @open="onBranchMenuOpen"
          />
          <button class="ap-btn" @click="createNewBranch()">{{ t('create') }}</button>
        </div>
        <div class="dbv-advsec">
          <div class="dbv-advsec-t">{{ t('custom_config') }}</div>
          <div class="dbv-cflist">
            <div v-for="(f, i) in advPaged" :key="i" class="dbv-cfrow">
              <input
                v-model="f.name"
                class="dbv-cfkey"
                placeholder="name"
                :class="{ 'cf-invalid': nameError(f.name) }"
              />
              <input
                v-model="f.value"
                :type="f.show ? 'text' : 'password'"
                class="dbv-cfval"
                :placeholder="phHint(f)"
                @input="onFieldInput(f)"
              />
              <button class="dbv-cfeye" @click="f.keepValue ? openReveal(f) : (f.show = !f.show)">
                {{ f.show ? '🙈' : '👁' }}
              </button>
              <button class="dbv-cfdel" @click="removeAdvField(f)">×</button>
            </div>
          </div>
          <div class="dbv-cf-actions">
            <button
              class="ap-btn dbv-addbtn-sm"
              @click="addAdvField({ name: '', value: '', show: false })"
            >
              + {{ t('add_config') }}
            </button>
            <div v-if="advFields.length > ADV_PAGE_SIZE" class="dbv-cf-pager">
              <div class="dbv-pg-group">
                <button
                  class="dbv-pg-btn"
                  :disabled="advPageSafe <= 1"
                  :aria-label="t('prev_page')"
                  @click="advPage = advPageSafe - 1"
                >
                  <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor"
                       stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                    <polyline points="15 18 9 12 15 6" />
                  </svg>
                </button>
                <span class="dbv-pg-info"><b>{{ advPageSafe }}</b> / {{ advPageCount }}</span>
                <button
                  class="dbv-pg-btn"
                  :disabled="advPageSafe >= advPageCount"
                  :aria-label="t('next_page')"
                  @click="advPage = advPageSafe + 1"
                >
                  <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor"
                       stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                    <polyline points="9 18 15 12 9 6" />
                  </svg>
                </button>
              </div>
            </div>          </div>

        </div>
        <div class="dbv-advsec dbv-advsep">
          <div class="dbv-advsec-t">{{ t('linked_repo_title') }}</div>
          <div class="dbv-advsec-d">{{ t('linked_repo_hint') }}</div>
          <div class="dbv-cflist">
            <div v-for="(lr, i) in linkedRepos" :key="i" class="dbv-lrrow">
              <AGSearchSelect
                :model-value="lr.repoKey"
                class="dbv-lrrepo"
                :options="linkedRepoPickerOptions"
                :placeholder="t('linked_repo_select')"
                :empty-text="t('linked_repo_no_match')"
                @update:model-value="(v) => pickLinkedRepo(i, v)"
              />
              <select v-model="lr.branch" class="dbv-lrbranch">
                <option value="">{{ t('branch_default') }}</option>
                <option v-for="br in lr.branches" :key="br.name" :value="br.name">
                  {{ br.name }}{{ br.protected ? ' 🔒' : '' }}
                </option>
              </select>
              <button class="dbv-cfdel" @click="linkedRepos.splice(i, 1)">×</button>
            </div>
          </div>
          <button class="ap-btn dbv-addbtn-sm" @click="addLinkedRepo()">+ {{ t('linked_repo_add') }}</button>
        </div>
      </div>
    </template>

    <!-- ═══ 场景详情页 ═══ -->
    <template v-else-if="mode === 'detail'">
      <div v-if="detailError" class="error">{{ detailError }}</div>
      <TinyLoadingTip v-else-if="!detail" :text="t('loading')" />
      <template v-else>
        <AGBreadcrumb :items="detailCrumbs" />
        <!-- 名称/描述卡片（内联编辑） -->
        <div class="cd dbv-headcard">
          <div class="dbv-headrow">
            <div class="dbv-scene-icon">{{ detailIcon }}</div>
            <div class="dbv-headfields">
              <span v-if="detailUserSkillBadge" class="dbv-skill-badge">{{
                detailUserSkillBadge
              }}</span>
              <span v-if="detailSoulBadge" class="dbv-soul-badge">{{ detailSoulBadge }}</span>
              <div v-if="!inlineEdit" class="dbv-name-display" @click="enterInlineEdit('name')">
                {{ detail.display_name || detail.name }}
              </div>
              <input
                v-else
                v-model="inlineName"
                class="dbv-name-input"
                @keyup.enter="saveInlineEdit('name')"
                @blur="onInlineBlur('name')"
              />
              <div v-if="!inlineEditDesc" class="dbv-desc-display" @click="enterInlineEdit('desc')">
                <template v-if="detail.description">{{ detail.description }}</template>
                <span v-else class="dbv-desc-ph">{{ t('desc_optional') }}</span>
              </div>
              <input
                v-else
                v-model="inlineDesc"
                class="dbv-desc-input"
                @keyup.enter="saveInlineEdit('desc')"
                @blur="onInlineBlur('desc')"
              />
            </div>
            <div class="dbv-deployglobe">
              <template v-if="!deployUrlEdit">
                <a
                  v-if="deployUrl"
                  :href="deployUrl"
                  target="_blank"
                  rel="noopener"
                  class="dbv-globe-link"
                  :title="deployUrl"
                  @contextmenu.prevent="startDeployUrlEdit()"
                  @touchstart.passive="deployUrlPressStart()"
                  @touchend="deployUrlPressEnd()"
                  @touchmove="deployUrlPressEnd()"
                  >🔗</a
                >
                <button
                  v-else
                  class="dbv-globe-empty"
                  :title="t('dv2.reg_url_tip')"
                  @click="startDeployUrlEdit()"
                >
                  🌐
                </button>
              </template>
              <template v-else>
                <input
                  v-model="deployUrlDraft"
                  class="dbv-deployurl-input"
                  placeholder="https://..."
                  @keyup.enter="saveDeployUrl()"
                />
                <button class="ap-btn bt-mini" @click="saveDeployUrl()">{{ t('save') }}</button>
                <button class="ap-btn bt-mini" @click="cancelDeployUrlEdit()">
                  {{ t('cancel') }}
                </button>
              </template>
            </div>
            <button
              class="ap-btn"
              style="margin-top: 4px"
              :disabled="copyPersonal.busy"
              @click="copyToPersonal()"
            >
              {{ t('copy_to_personal') }}
            </button>
            <button class="ap-btn" style="margin-top: 4px" @click="copySceneFromDetail()">
              {{ t('copy_scene') }}
            </button>
            <button
              v-if="detail.scope !== 'official'"
              class="ap-btn ap-btn-d"
              style="margin-top: 4px"
              @click="confirmDeleteScene(detail.id, detail.display_name || detail.name)"
            >
              {{ t('delete') }}
            </button>
          </div>
        </div>
        <!-- 执行流程 -->
        <div class="det-card-wrap">
          <div class="dbv-sechead">
            <h2>{{ t('execution_flow') }}</h2>
            <div style="display: flex; gap: 8px">
              <template v-if="flowEditing">
                <button class="ap-btn" @click="saveSceneEdit()">{{ t('save') }}</button>
                <button class="ap-btn" @click="cancelSceneEdit()">{{ t('cancel') }}</button>
              </template>
              <button
                v-else-if="detail.scope !== 'official'"
                class="ap-btn"
                @click="enterFlowEdit()"
              >
                {{ t('edit') }}
              </button>
            </div>
          </div>
          
          <div class="ap-grid">
            <template
              v-for="(node, i) in flowEditing ? editNodes : viewNodes"
              :key="node.id + '-' + i"
            >
              <!-- off 判定用 === false：老场景 nodes 无 enabled 字段（null=启用），!node.enabled 会误判成全灰 -->
              <div
                :class="[
                  'ap-nd',
                  { off: node.enabled === false, 'scope-bad': !!scopeViolationOf(node) },
                ]"
              >
                <div
                  class="ap-nd-top"
                  :style="{ background: agentColor(node.tag || node.id) }"
                ></div>
                <div class="ap-nd-head">
                  <span
                    class="ap-nd-num"
                    :style="{
                      background: agentColor(node.tag || node.id) + '22',
                      color: agentColor(node.tag || node.id),
                    }"
                    >{{ i + 1 }}</span
                  >
                  <template v-if="nodeInlineEditing === node.id + ':display_name'">
                    <span class="ap-nd-icon">{{ agentIcon(node.tag || node.id) }}</span>
                    <input
                      v-model="nodeInlineVal"
                      class="ap-nd-name-input"
                      maxlength="50"
                      @click.stop
                      @keyup.enter="saveNodeInline(node, 'display_name')"
                      @blur="onNodeInlineBlur(node, 'display_name')"
                    />
                  </template>
                  <span
                    v-else
                    class="ap-nd-name"
                    :class="{ 'ap-nd-editable': flowEditing && node.enabled !== false }"
                    :title="flowEditing ? '点击编辑名称' : ''"
                    @click.stop="flowEditing && enterNodeInline(node, 'display_name')"
                    >{{ agentIcon(node.tag || node.id) }}
                    {{ nodeDisplayName(node) }}</span
                  >
                  <span
                    v-if="nodeRoleTag(node)"
                    class="ap-nd-role"
                    :style="{ color: agentColor(node.tag || node.id), borderColor: agentColor(node.tag || node.id) }"
                    >{{ nodeRoleTag(node) }}</span
                  >
                  <span v-if="nodeSoulActive(node)" class="dbv-soul-badge"
                    :class="{ 'soul-badge-btn': flowEditing }" :title="nodeSoulTitle(node)"
                    @click.stop="flowEditing && openSoulModal(node.id)">Soul</span
                  >
                  <span
                    v-if="flowEditing && canToggle(node.id)"
                    class="ap-nd-toggle"
                    :style="{ color: node.enabled === false ? 'var(--g)' : 'var(--r)' }"
                    @click.stop="toggleAgent(node.id)"
                    >{{ node.enabled === false ? '✓' : '✕' }}</span
                  >
                </div>
                <div v-if="node.enabled !== false" class="ap-nd-desc">
                  <textarea
                    v-if="nodeInlineEditing === node.id + ':duty'"
                    v-model="nodeInlineVal"
                    class="ap-nd-duty-input"
                    maxlength="200"
                    rows="2"
                    @click.stop
                    @keyup.enter="saveNodeInline(node, 'duty')"
                    @blur="onNodeInlineBlur(node, 'duty')"
                  ></textarea>
                  <span
                    v-else
                    :class="{ 'ap-nd-editable': flowEditing && node.enabled !== false }"
                    :title="flowEditing ? '点击编辑职责' : ''"
                    @click.stop="flowEditing && enterNodeInline(node, 'duty')"
                    >{{ nodeDuty(node) }}</span
                  >
                </div>
                <div v-else class="ap-nd-off-lbl">{{ t('not_needed_in_scene') }}</div>
                
                <div v-if="scopeViolationOf(node)" class="ap-nd-violation">
                  {{ scopeViolationHint(scopeViolationOf(node)) }}
                </div>
                <div class="ap-nd-hr"></div>
                <div class="ap-nd-skillbox">
                  <div class="ap-nd-lbl">{{ t('label_skill') }}</div>
                  <!-- enabled=null（老场景未存该字段）视为启用，与 off 判定一致 -->
                  <template v-if="node.enabled !== false">
                    <button
                      v-if="flowEditing"
                      type="button"
                      class="ap-nd-engbtn dbv-skillbtn"
                      :class="{ 'is-unset': !(node.skill_display_name || node.skill) && !soulText(node) }"
                      :title="nodeSoulTitle(node)"
                      @click.stop="openSkillModal(node.id)"
                    >
                      <span class="dbv-skillbtn-t">{{
                        nodeSkillDisplay(node)
                      }}</span>
                    </button>
                    <span v-else-if="nodeSkill(node)" class="dbv-skillname">{{
                      nodeSkill(node)
                    }}</span>
                    <span v-else class="ap-nd-none">none</span>
                  </template>
                  <span v-else class="ap-nd-none">{{
                    flowEditing ? t('agent_disabled') : 'none'
                  }}</span>
                </div>
                <!-- #3355 / #5461：节点插件行——编辑态可配置插件，标签 ✕ 直删 -->
                <div class="ap-nd-plugbox">
                  <div class="ap-nd-lbl">{{ t('label_plugins') }}</div>
                  <template v-if="node.enabled !== false">
                    <button
                      v-if="flowEditing"
                      type="button"
                      class="ap-nd-engbtn dbv-skillbtn"
                      :class="{ 'is-unset': !nodePlugins(node).length }"
                      @click.stop="openPluginModal(node.id)"
                    >
                      <span class="dbv-skillbtn-t">{{
                        nodePlugins(node).length
                          ? t('dv2.plugin_configure_count', { count: nodePlugins(node).length })
                          : t('dv2.plugin_configure')
                      }}</span>
                    </button>
                    <div v-if="nodePlugins(node).length" class="ap-nd-plugtags">
                      <span
                        v-for="pn in nodePlugins(node)"
                        :key="pn"
                        class="ap-nd-plugtag"
                        :class="{ 'is-pending': (node.plugin_pending || []).includes(pn) }"
                        :title="pn"
                        >🧩 {{ pluginLabel(pn) }}
                        <span
                          v-if="(node.plugin_pending || []).includes(pn)"
                          class="ap-nd-plugpending"
                          >{{ t('dv2.plugin_pending_badge') }}</span
                        >
                        <span
                          v-if="flowEditing"
                          class="ap-nd-plugdel"
                          :title="t('dv2.plugin_remove')"
                          @click.stop="removeNodePlugin(node, pn)"
                          >✕</span
                        ></span
                      >
                    </div>
                  </template>
                  <span v-else class="ap-nd-none">none</span>
                </div>
                <div class="ap-nd-engbox">
                  <div class="ap-nd-lbl">{{ t('label_engine') }}</div>
                  <template v-if="node.enabled !== false">
                    <!-- 已选引擎数量/命中徽章（基础功能，保留） -->
                    <div v-html="engineBadgeHtml(node)"></div>
                    <!-- 健康分/可达性芯片已按用户要求移除（太丑），健康去「引擎」页看 -->
                    <button
                      v-if="flowEditing"
                      class="ap-nd-engbtn"
                      @click.stop="openEngineModal(node.id)"
                    >
                      {{ t('select_engine') }}
                    </button>
                  </template>
                  <span v-else class="ap-nd-none">none</span>
                </div>
              </div>
              <span v-if="i < (flowEditing ? editNodes : viewNodes).length - 1" class="ap-arr"
                >→</span
              >
            </template>
            <div
              v-if="!(flowEditing ? editNodes : viewNodes).length"
              style="padding: 20px; text-align: center; color: var(--t3)"
            >
              {{ t('no_agent_nodes') }}
            </div>
          </div>
        </div>
        <!-- PR 订阅 -->
        <div class="det-card-wrap dbv-prsub">
          <div style="flex: 1; min-width: 0">
            <div class="dbv-prsub-t">{{ t('pr_sub_title') }}</div>
            <div class="dbv-prsub-d">
              {{ t('pr_sub_desc') }}
            </div>
          </div>
          <span class="dbv-switch" :class="{ on: detailPrSub }" @click="togglePrSubscription()"
            ><span class="dbv-knob"></span
          ></span>
        </div>
        <!-- 高级选项 -->
        <div class="det-card-wrap">
          <div class="dbv-sechead">
            <h2>{{ t('advanced_options') }}</h2>
            <button class="ap-btn" @click="saveAdvancedOptions()">{{ t('save') }}</button>
          </div>
          <div class="adv-row">
            <span class="adv-label">{{ t('work_branch') }}</span>
            <AGSearchSelect
              v-model="advWorkBranch"
              class="adv-branchsel"
              :options="branchOptions"
              :placeholder="t('branch_search_placeholder')"
              :loading="branchesLoading"
              :loading-text="t('branches_loading')"
              :error-text="branchesError ? t('branches_load_failed') : ''"
              :retry-text="t('retry')"
              :empty-text="t('branch_no_match')"
              @retry="retryBranches()"
              @open="onBranchMenuOpen"
            />
            <button class="ap-btn" @click="newBranchOpen = !newBranchOpen">
              {{ newBranchOpen ? t('cancel') : t('create_branch') }}
            </button>
          </div>
          <div v-if="newBranchOpen" class="dbv-newbranch">
            <input v-model="newBranchName" :placeholder="t('branch_name')" class="dbv-nb-input" />
            <AGSearchSelect
              v-model="newBranchRef"
              class="dbv-nb-sel"
              :options="branchOptions"
              :placeholder="t('branch_search_placeholder')"
              :loading="branchesLoading"
              :loading-text="t('branches_loading')"
              :error-text="branchesError ? t('branches_load_failed') : ''"
              :retry-text="t('retry')"
              :empty-text="t('branch_no_match')"
              @retry="retryBranches()"
              @open="onBranchMenuOpen"
            />
            <button class="ap-btn" @click="createNewBranch()">{{ t('create') }}</button>
          </div>
          <div class="dbv-advsec">
            <div class="dbv-advsec-hd">
              <div class="dbv-advsec-t">{{ t('custom_config') }}</div>
            </div>
            <div class="dbv-advsec-d">
              {{ t('custom_config_hint') }}<a class="dbv-hint-link" @click="goCredentials">{{ t('custom_config_hint_entry') }}</a>{{ t('custom_config_hint_tail') }}
            </div>
            <div class="dbv-cflist">
              <div v-for="(f, i) in advPaged" :key="i" class="dbv-cfrow">
                <template v-if="!f.preset">
                  <input
                    v-model="f.name"
                    class="dbv-cfkey"
                    placeholder="name"
                    :class="{ 'cf-invalid': nameError(f.name) }"
                  />
                </template>
                <template v-else>
                  <span class="dbv-cfkey-static">{{ f.name }}</span>
                </template>
                <input
                  v-model="f.value"
                  :type="f.show ? 'text' : 'password'"
                  class="dbv-cfval"
                  :placeholder="phHint(f)"
                  @input="onFieldInput(f)"
                />
                <button class="dbv-cfeye" @click="f.keepValue ? openReveal(f) : (f.show = !f.show)">
                  {{ f.show ? '🙈' : '👁' }}
                </button>
                <span v-if="!f.preset" class="dbv-cfscope">
                  <label
                    v-for="sc in ['all', 'vod', 'issue', 'coding', 'qa', 'sre']"
                    :key="sc"
                    class="dbv-scope-lbl"
                  >
                    <input
                      v-model="f.scope"
                      type="checkbox"
                      :value="sc"
                      @change="onScopeToggle(f, sc)"
                    />{{ sc }}
                  </label>
                </span>
                <button v-if="!f.preset" class="dbv-cfdel" @click="removeAdvField(f)">
                  ×
                </button>
              </div>
            </div>
            <div class="dbv-cf-actions">
              <button class="ap-btn dbv-detect-btn" :disabled="cfgDetecting" @click="detectConfigItems()">
                {{ cfgDetecting ? t('ai_detect_busy') : t('ai_detect_config') }}
              </button>
              <button
                class="ap-btn dbv-addbtn-sm"
                @click="addAdvField({ name: '', value: '', show: false, scope: ['all'] })"
              >
                + {{ t('add_config') }}
              </button>
            <div v-if="advFields.length > ADV_PAGE_SIZE" class="dbv-cf-pager">
                <div class="dbv-pg-group">
                  <button
                    class="dbv-pg-btn"
                    :disabled="advPageSafe <= 1"
                    :aria-label="t('prev_page')"
                    @click="advPage = advPageSafe - 1"
                  >
                    <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor"
                         stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                      <polyline points="15 18 9 12 15 6" />
                    </svg>
                  </button>
                  <span class="dbv-pg-info"><b>{{ advPageSafe }}</b> / {{ advPageCount }}</span>
                  <button
                    class="dbv-pg-btn"
                    :disabled="advPageSafe >= advPageCount"
                    :aria-label="t('next_page')"
                    @click="advPage = advPageSafe + 1"
                  >
                    <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor"
                         stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">
                      <polyline points="9 18 15 12 9 6" />
                    </svg>
                  </button>
                </div>
              </div>            </div>

          </div>
          <div class="dbv-advsec dbv-advsep">
            <div class="dbv-advsec-t">{{ t('linked_repo_title') }}</div>
            <div class="dbv-advsec-d">{{ t('linked_repo_hint') }}</div>
            <div class="dbv-cflist">
              <div v-for="(lr, i) in linkedRepos" :key="i" class="dbv-lrrow">
                <AGSearchSelect
                  :model-value="lr.repoKey"
                  class="dbv-lrrepo"
                  :options="linkedRepoPickerOptions"
                  :placeholder="t('linked_repo_select')"
                  :empty-text="t('linked_repo_no_match')"
                  @update:model-value="(v) => pickLinkedRepo(i, v)"
                />
                <select v-model="lr.branch" class="dbv-lrbranch">
                  <option value="">{{ t('branch_default') }}</option>
                  <option v-for="br in lr.branches" :key="br.name" :value="br.name">
                    {{ br.name }}{{ br.protected ? ' 🔒' : '' }}
                  </option>
                </select>
                <button class="dbv-cfdel" @click="linkedRepos.splice(i, 1)">×</button>
              </div>
            </div>
            <button class="ap-btn dbv-addbtn-sm" @click="addLinkedRepo()">+ {{ t('linked_repo_add') }}</button>
          </div>
        </div>
        <!-- 相关流水线 -->
        <div class="det-card-wrap">
          <div class="dbv-sechead">
            <h2>{{ t('related_pipeline') }}</h2>
            <div style="display: flex; gap: 8px">
              <div class="pl-stat">
                <div class="v" style="color: #34c759">{{ scenePipeActive }}</div>
                <div class="l">{{ t('stat_active') }}</div>
              </div>
              <div class="pl-stat">
                <div class="v" style="color: var(--r)">{{ scenePipeFailed }}</div>
                <div class="l">{{ t('stat_failed') }}</div>
              </div>
              <div class="pl-stat">
                <div class="v" style="color: #0071e3">{{ scenePipeTotal }}</div>
                <div class="l">{{ t('stat_total') }}</div>
              </div>
            </div>
          </div>
          <div
            v-if="pipesLoading"
            style="text-align: center; padding: 24px; color: var(--t3); font-size: 13px"
          >
            {{ t('loading') }}
          </div>
          <div
            v-else-if="!scenePipes.length"
            style="text-align: center; padding: 24px; color: var(--t3); font-size: 13px"
          >
            {{ t('no_issues') }}
          </div>
          <template v-else>
            <table class="pl-table">
              <tr>
                <th>{{ t('th_issue') }}</th>
                <th>{{ t('th_title') }}</th>
                <th>{{ t('th_duration') }}</th>
                <th>{{ t('th_agents') }}</th>
                <th>{{ t('th_stage') }}</th>
                <th>{{ t('th_owner') }}</th>
              </tr>
              <tr
                v-for="p in scenePipePage"
                :key="p.issue_id"
                class="dbv-piperow"
                @click="jumpFromScenePipeline(p)"
              >
                <td>
                  <b>{{ p.issue_id || '?' }}</b>
                  <span
                    v-if="p.executing"
                    class="tg tg-c"
                    style="color: var(--on-accent); background: var(--g-fill)"
                    >⚡</span
                  >
                </td>
                <td>
                  <a
                    :href="pipeIssueUrl(p)"
                    target="_blank"
                    rel="noopener"
                    style="color: var(--a); text-decoration: underline; font-size: 11px"
                    >{{ (p.title || '—').substring(0, 40) }}</a
                  >
                </td>
                <td>{{ pipeDuration(p) }}</td>
                <td>
                  <span
                    v-for="(at, j) in ['vod', 'issue', 'coding', 'qa', 'sre']"
                    :key="at"
                    :class="['tg', ['tg-v', 'tg-i', 'tg-c', 'tg-q', 'tg-s'][j]]"
                    :style="pipeAgentStyle(p, j)"
                    @click.stop="pipeAgentClick(p, j)"
                    >{{ at.charAt(0).toUpperCase() }}</span
                  >
                </td>
                <td>
                  <span
                    :style="{
                      fontSize: '11px',
                      color: p.stage === 'done' ? 'var(--g)' : 'var(--t3)',
                    }"
                    >{{ stageLabel(p.stage) }}</span
                  >
                </td>
                <td>{{ p.current_owner || '—' }}</td>
              </tr>
            </table>
            <div v-if="pipeTotalPages > 1" class="dbv-pipepager">
              <span>{{ t('page_info', { cur: pipePage + 1, total: pipeTotalPages }) }}</span>
              <button
                class="bt bt-o bt-s"
                :disabled="pipePage <= 0"
                @click="loadScenePipePage(detail && detail.id, pipePage - 1)"
              >
                {{ t('prev_page') }}
              </button>
              <button
                class="bt bt-o bt-s"
                :disabled="pipePage >= pipeTotalPages - 1"
                @click="loadScenePipePage(detail && detail.id, pipePage + 1)"
              >
                {{ t('next_page') }}
              </button>
            </div>
          </template>
        </div>
      </template>
    </template>

    <!-- ═══ 场景中心主页 ═══ -->
    <template v-else>
      <Teleport to="#wbLoopHeader">
        <button type="button" class="ap-btn wb-loop-create" @click="enterCreateMode()">+ {{ t('add_scene') }}</button>
      </Teleport>
      <!-- host banner -->
      <div v-if="hostBanner" :class="['dbv-hostbanner', { error: hostBanner.error }]">
        ⚠️ {{ hostBanner.text }}
        <button @click="hostBanner.action === 'rebind' ? rebindCredential() : repairHost()">
          {{ hostBanner.btn }}
        </button>
      </div>
      <!-- Hero -->
      <div class="ap-hero">
        <div class="ap-hero-row">
          <div class="ap-hero-icon">■</div>
          <div style="flex: 1">
            <div class="ap-hero-title">
              {{ dashOwner }}/{{ dashName }}
              <span v-if="vcsTip" class="dbv-vcs-wrap dbv-vcs-wrap-pill">
                <span :class="['dbv-rolepill', 'is-tip', vcsAccess.status !== 'known' ? 'is-muted' : '']" tabindex="0" :aria-describedby="vcsTipIdPill">{{ vcsRoleLabel }}<span class="dbv-tipmark" aria-hidden="true">ⓘ</span></span>
                <span :id="vcsTipIdPill" class="dbv-vcs-tip" role="tooltip">
                  <span class="dbv-vcs-tip-row"><b>{{ t('hero_vcs_tip_meaning_label') }}</b>{{ vcsTip.meaning }}</span>
                  <span class="dbv-vcs-tip-row"><b>{{ t('hero_vcs_tip_how_label') }}</b>{{ vcsTip.how }}</span>
                </span>
              </span>
              <span v-else :class="['dbv-rolepill', vcsAccess.status !== 'known' ? 'is-muted' : '']">{{ vcsRoleLabel }}</span>
            </div>
            <div class="ap-hero-sub">
              <span v-if="vcsTip" class="dbv-vcs-wrap dbv-vcs-subwrap">
                <span class="dbv-vcs-hot" tabindex="0" :aria-describedby="vcsTipIdSub">{{ vcsRoleLabel }}</span>
                <span :id="vcsTipIdSub" class="dbv-vcs-tip" role="tooltip">
                  <span class="dbv-vcs-tip-row"><b>{{ t('hero_vcs_tip_meaning_label') }}</b>{{ vcsTip.meaning }}</span>
                  <span class="dbv-vcs-tip-row"><b>{{ t('hero_vcs_tip_how_label') }}</b>{{ vcsTip.how }}</span>
                </span>
              </span>
              <template v-else>{{ vcsRoleLabel }}</template>
              ·
              {{ webhookLabel }}
              <button
                class="bt bt-o bt-s"
                style="margin-left: 8px"
                :disabled="vcsRefreshing"
                @click="refreshVcsRole"
              >
                {{ vcsRefreshing ? t('hero_vcs_refreshing') : t('hero_vcs_refresh') }}
              </button>
            </div>
          </div>
          <div class="ap-stats">
            <div class="ap-stat">
              <div class="v" style="color: #34c759">{{ metrics.active_agents || 0 }}</div>
              <div class="l">{{ t('stat_active') }}</div>
            </div>
            <div class="ap-stat">
              <div class="v" style="color: var(--r)">{{ metrics.failed_events || 0 }}</div>
              <div class="l">{{ t('stat_failed') }}</div>
            </div>
            <div class="ap-stat">
              <div class="v" style="color: #0071e3">{{ metrics.total_issues || 0 }}</div>
              <div class="l">{{ t('stat_total') }}</div>
            </div>
          </div>
        </div>
      </div>
      <!-- 场景中心介绍 -->
      <div class="apple-card dbv-marketcard">
        <div class="dbv-marketrow">
          <div class="dbv-loop-icon" aria-hidden="true">
            <svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="m15.5 8.5-2 5-5 2 2-5z"/></svg>
          </div>
          <div style="flex: 1; min-width: 0">
            <div class="dbv-market-t">{{ t('market_intro_title') }}</div>
            <div class="dbv-market-d">{{ t('market_intro_desc') }}</div>
          </div>
          <button class="ap-btn" @click="G.app.nav('scene-market')">
            <span>{{ t('goto_market') }}</span>
            <svg class="wb-btn-arrow" viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12h14M13 6l6 6-6 6" /></svg>
          </button>
        </div>
      </div>
      <!-- 场景列表 -->
      <div class="dbv-scenecard wb-loop-scenes">
          <div class="cd-h dbv-scenehead">
            <div class="dbv-scenehead-left">
              <div class="dbv-sceneseg">
                <button :class="{ on: sceneScope === 'all' }" @click="switchSceneScope('all')">
                  {{ t('scene_scope_all') }} <span class="dbv-sceneseg-cnt">{{ sceneAllTotal }}</span>
                </button>
                <button :class="{ on: sceneScope === 'mine' }" @click="switchSceneScope('mine')">
                  {{ t('scene_scope_mine') }}
                  <span v-if="sceneMineTotal !== null" class="dbv-sceneseg-cnt">{{ sceneMineTotal }}</span>
                </button>
              </div>
            </div>
            <div class="dbv-scenehead-right">
              <div class="dbv-scenesearch">
                <input
                  v-model="sceneQuery"
                  class="dbv-scenesearch-input"
                  :placeholder="t('scene_search_placeholder')"
                  @input="onSceneSearchInput"
                  @keyup.enter="commitSceneSearch()"
                />
                <button v-if="sceneQuery" class="dbv-scenesearch-clear" @click="clearSceneSearch()">
                  ✕
                </button>
              </div>
              <button class="ap-btn" @click="openSceneRecommendModal()">
                {{ t('scene_recommend_rules') }}
              </button>
              <button
                class="ap-btn"
                :disabled="!(dashOwner && dashName)"
                @click="auditAndRepairSceneSkillScope()"
              >
                {{ t('dv2.skill_scope_audit') }}
              </button>
              <div class="dbv-sceneseg wb-loop-viewseg">
                <button :class="{ on: sceneView === 'card' }" @click="sceneView = 'card'">
                  <svg viewBox="0 0 24 24" aria-hidden="true">
                    <rect x="3" y="3" width="8" height="8" rx="1.5" />
                    <rect x="13" y="3" width="8" height="8" rx="1.5" />
                    <rect x="3" y="13" width="8" height="8" rx="1.5" />
                    <rect x="13" y="13" width="8" height="8" rx="1.5" />
                  </svg>
                  {{ t('scene_view_card') }}
                </button>
                <button :class="{ on: sceneView === 'table' }" @click="sceneView = 'table'">
                  <svg viewBox="0 0 24 24" aria-hidden="true">
                    <rect x="3" y="4" width="18" height="16" rx="1.5" />
                    <path d="M3 10h18M3 15h18M9 4v16" />
                  </svg>
                  {{ t('scene_view_table') }}
                </button>
              </div>
            </div>
          </div>
          <div v-if="scenes.length && sceneView === 'card'" class="scn-list wb-loop-grid">
            <div
              v-for="s in scenes"
              :key="s.id"
              :class="['scn-row', 'wb-loop-card', { 'is-default': devScene && s.id === devScene }]"
              @click="G.app.nav('scene-detail-local', s.id)"
            >
              <div class="wb-loop-head">
                <div class="wb-loop-ttl">
                  <h3 class="wb-loop-title" :title="s.display_name || s.name">
                    {{ s.display_name || s.name }}
                  </h3>
                  <span v-if="devScene && s.id === devScene" class="dbv-default-badge">
                    {{ t('current_default') }}
                  </span>
                </div>
                <button
                  class="scn-pin-toggle wb-loop-pin"
                  :class="{ on: s.is_pinned }"
                  type="button"
                  :title="s.is_pinned ? t('scene_unpin') : t('scene_pin')"
                  :aria-label="s.is_pinned ? t('scene_unpin') : t('scene_pin')"
                  :aria-pressed="s.is_pinned ? 'true' : 'false'"
                  :disabled="!(dashOwner && dashName)"
                  @click.stop="toggleScenePin(s)"
                >
                  <svg viewBox="0 0 24 24" aria-hidden="true">
                    <path
                      d="M16 9V4h1c.55 0 1-.45 1-1s-.45-1-1-1H7c-.55 0-1 .45-1 1s.45 1 1 1h1v5c0 1.66-1.34 3-3 3v2h5.97v7l1 1 1-1v-7H19v-2c-1.66 0-3-1.34-3-3z"
                    />
                  </svg>
                </button>
              </div>
              <p class="wb-loop-desc" :title="s.description || undefined">{{ s.description }}</p>
              <!-- 三阶段环图：节点数据仍来自 sceneChain(s)，只改呈现 -->
              <div class="wb-loop-ring" v-html="loopRingHtmlById[s.id]"></div>
              <div class="wb-loop-foot">
                <div
                  v-if="s.created_by && loopStatById[s.id]"
                  class="wb-loop-stat"
                  :title="t('loop_stat_summary', { total: loopStatById[s.id].total, rate: loopStatById[s.id].rate })"
                >
                  <span class="k">{{ t('loop_stat_issue') }}</span><b class="v">{{ loopStatById[s.id].total }}</b>
                  <span class="vsep"></span>
                  <b class="v rate" :title="t('loop_stat_rate_title', { rate: loopStatById[s.id].rate })"
                    >{{ loopStatById[s.id].rate }}<i>%</i></b
                  >
                </div>
                <span v-if="sceneHasSoulById[s.id]" class="dbv-soul-badge">{{ t('soul_mode_soul') }}</span>
                <span
                  v-for="(n, ni) in loopExtraNodesById[s.id] || []"
                  :key="'extra-' + ni"
                  class="scn-tag wb-loop-extra"
                  :style="chainTagStyle(n)"
                  >{{ chainTagLabel(n) }}</span
                >
                
                <span
                  class="wb-loop-owner"
                  :title="t('scene_owner_title', { owner: s.created_by || 'system' })"
                  >{{ s.created_by || 'system' }}</span
                >
              </div>
            </div>
          </div>
          <div v-if="scenes.length && sceneView === 'table'" class="loop-table wb-loop-table">
            <div
              v-for="s in scenes"
              :key="s.id"
              class="lp-row"
              :class="{ pinned: s.is_pinned }"
              @click="G.app.nav('scene-detail-local', s.id)"
            >
              <div class="lp-left">
                <span class="lp-ic" aria-hidden="true">
                  <svg v-if="s.scene_type === 'org'" viewBox="0 0 24 24">
                    <path d="M4 10v4a1 1 0 0 0 1 1h2l1 4h2l-1-4h2l7 3V6l-7 3H5a1 1 0 0 0-1 1z" />
                    <path d="M18 9.5a3 3 0 0 1 0 5" />
                  </svg>
                  <svg v-else viewBox="0 0 24 24">
                    <path d="M12 3l7.5 4.3v9.4L12 21l-7.5-4.3V7.3z" />
                    <path d="M4.5 7.3L12 11.6l7.5-4.3M12 11.6V21" />
                  </svg>
                </span>
                <div class="lp-main">
                  <div class="lp-tit">
                    <b :title="s.display_name || s.name">{{ s.display_name || s.name }}</b>
                    <button
                      class="lp-pin"
                      :class="{ on: s.is_pinned }"
                      type="button"
                      :title="s.is_pinned ? t('scene_unpin') : t('scene_pin')"
                      :aria-label="s.is_pinned ? t('scene_unpin') : t('scene_pin')"
                      :aria-pressed="s.is_pinned ? 'true' : 'false'"
                      :disabled="!(dashOwner && dashName)"
                      @click.stop="toggleScenePin(s)"
                    >
                      <svg
                        viewBox="0 0 24 24"
                        :fill="s.is_pinned ? 'currentColor' : 'none'"
                        stroke="currentColor"
                        stroke-width="2"
                        stroke-linecap="round"
                        stroke-linejoin="round"
                        aria-hidden="true"
                      >
                        <path d="M12 17v5" />
                        <path
                          d="M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z"
                        />
                      </svg>
                    </button>
                    <span v-if="s.pr_subscription_enabled" class="dbv-pr-badge lp-pr">{{
                      t('pr_subscription_enabled_badge')
                    }}</span>
                  </div>
                  <p v-if="s.description" class="lp-desc" :title="s.description">{{ s.description }}</p>
                </div>
              </div>
              <div class="lp-flow">
                <template v-if="(sceneChainById[s.id] || []).length">
                  <template v-for="(n, ni) in sceneChainById[s.id] || []" :key="ni">
                    <span v-if="ni" class="arr">→</span>
                    <span class="node">{{ chainTagLabel(n) }}</span>
                  </template>
                </template>
                <span v-else class="lp-empty">—</span>
              </div>
              <span
                v-if="s.created_by && loopStatById[s.id]"
                class="lp-stat"
                :title="t('loop_stat_summary', { total: loopStatById[s.id].total, rate: loopStatById[s.id].rate })"
              >
                <span class="k">{{ t('loop_stat_issue') }}</span><b class="v">{{ loopStatById[s.id].total }}</b>
                <span class="vsep"></span>
                <b class="v rate" :title="t('loop_stat_rate_title', { rate: loopStatById[s.id].rate })"
                  >{{ loopStatById[s.id].rate }}<i>%</i></b
                >
              </span>
              <span v-else class="lp-stat lp-empty">—</span>
              <span
                class="lp-branch"
                :title="t('scene_branch_running', { branch: s.work_branch || 'main' })"
              >
                <svg viewBox="0 0 24 24" aria-hidden="true">
                  <circle cx="6.5" cy="5" r="2.3" />
                  <circle cx="6.5" cy="19" r="2.3" />
                  <circle cx="17.5" cy="8.5" r="2.3" />
                  <path d="M6.5 7.3v9.4" />
                  <path d="M17.5 10.8c0 4-5 4.7-11 4.7" />
                </svg>
                <span class="br">{{ s.work_branch || 'main' }}</span>
              </span>
              <span
                class="lp-owner"
                :title="t('scene_owner_title', { owner: s.created_by || 'system' })"
                >{{ s.created_by || 'system' }}</span
              >
            </div>
          </div>
          <!-- 场景分页：卡片 / 表格共用同一服务端分页口径 -->
          <div
            v-if="scenePagerVisible"
            class="tiny-pager tiny-pager__number"
            role="navigation"
            :aria-label="pt('nav')"
          >
            <div class="tiny-pager__group tiny-pager__pull-left">
              <div class="tiny-pager__total">
                <span>{{ pt('total') }}</span>
                <span class="tiny-pager__total-num">{{ scenePagerTotal }}</span>
              </div>
            </div>
            <div class="tiny-pager__group tiny-pager__sizes">
              <select
                class="tiny-pager__size-select"
                :value="scenePageSize"
                :aria-label="pt('size')"
                :title="pt('size')"
                @change="sceneOnPageSizeChange"
              >
                <option v-for="s in PAGE_SIZES" :key="s" :value="s">{{ s }}</option>
              </select>
            </div>
            <button
              type="button"
              class="tiny-pager__btn-prev"
              :title="pt('prev')"
              :aria-label="pt('prev')"
              :disabled="scenePage <= 1"
              @click="scenePrevPage"
            >
              <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
                <path
                  d="M5.42 7.42c-.31.32-.31.83 0 1.14l4.1 4.1c.23.23.62.23.85 0a.61.61 0 0 0 0-.85L6.56 8l3.81-3.83c.21-.2.23-.53.06-.76-.23-.24-.67-.3-.91-.08l-4.1 4.09Z"
                ></path>
              </svg>
            </button>
            <div class="tiny-pager__group">
              <ul class="tiny-pager__pages">
                <template v-for="(pn, i) in scenePageNums" :key="i">
                  <li v-if="pn === '…'" class="is-ellipsis">…</li>
                  <li
                    v-else
                    role="button"
                    tabindex="0"
                    :class="{ 'is-active': pn === scenePage }"
                    :aria-label="pt('page_label', { page: pn })"
                    :aria-current="pn === scenePage ? 'page' : undefined"
                    @click="sceneGoToPage(pn)"
                    @keydown.enter.prevent="sceneGoToPage(pn)"
                  >
                    {{ pn }}
                  </li>
                </template>
              </ul>
            </div>
            <button
              type="button"
              class="tiny-pager__btn-next"
              :title="pt('next')"
              :aria-label="pt('next')"
              :disabled="scenePage >= sceneTotalPages"
              @click="sceneNextPage"
            >
              <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true">
                <path
                  d="M10.56 7.43c.32.31.32.82 0 1.13l-4.1 4.1c-.23.24-.61.24-.85 0a.61.61 0 0 1 0-.85L9.43 8 5.61 4.18a.607.607 0 0 1-.06-.78l.06-.07c.24-.24.62-.24.85 0l4.1 4.1Z"
                ></path>
              </svg>
            </button>
            <div class="tiny-pager__group">
              <div class="tiny-pager__goto">
                <span class="tiny-pager__goto-text">{{ pt('goto') }}</span>
                <input
                  v-model="sceneGotoDraft"
                  type="text"
                  inputmode="numeric"
                  :aria-label="pt('goto_page')"
                  @change="sceneApplyGoto"
                  @keydown.enter.prevent="sceneApplyGoto"
                />
                <span class="tiny-pager__goto-text tiny-pager__goto-text-sufix">{{ pt('unit') }}</span>
              </div>
            </div>
          </div>
        </div>
      <!-- 空场景 -->
      <template v-if="!scenes.length">
        <EmptyState
          class="dbv-emp"
          :kind="sceneQuery.trim() ? 'search' : 'empty'"
          :title="sceneQuery.trim() ? t('scene_search_no_match') : t('no_scene_title')"
          :desc="sceneQuery.trim() ? t('scene_search_desc') : t('no_scene_desc')"
        >
          <button v-if="sceneQuery.trim()" type="button" class="tsk-btn tsk-btn-ghost" @click="clearSceneSearch()">
            {{ t('scene_search_clear') }}
          </button>
          <button v-else class="ap-btn wb-loop-create" @click="enterCreateMode()">+ {{ t('no_scene_create') }}</button>
        </EmptyState>
      </template>
    </template>

    <!-- ═══ 技能选择弹窗（2026-11-18 · 保时捷/香奈儿式排版：结构细线 + 字距 + 单一强调色；含来源筛选与右侧 SKILL.md 预览） ═══ -->
    <div v-if="skillPanel.open" class="rtv-modal-ov" @click.self="closeSkillModal()">
      <div
        class="dbv-skillmodal"
        :class="{ 'dbv-skillmodal--wide': skillPanel.mode === 'skills' }"
      >
        <div class="skm-head">
          <div class="skm-kicker">{{ t('skill_kicker') }}</div>
          <h3 class="skm-title">{{ t('select_skill') }}</h3>
          <div class="skm-sub">
            <span class="skm-agent">{{ agentLabel(skillPanel.agentType) }}</span>
            <template v-if="skillPanel.mode === 'skills'">
              <span class="skm-dash">—</span>
              <span class="skm-count">{{ skillFilteredCount }}</span>
              <span class="skm-unit">{{ t('skill_unit') }}</span>
            </template>
          </div>
        </div>

        <div v-if="skillPanel.mode === 'skills'" class="skm-toolbar">
          <div class="skm-search">
            <input
              v-model="skillPanel.q"
              class="skm-input"
              :placeholder="t('skill_search_placeholder')"
            />
            <span v-if="skillPanel.q" class="skm-qclear" @click="skillPanel.q = ''">✕</span>
          </div>
          <div class="skm-tabs" role="tablist" :aria-label="t('dv2.skill_scope_filter_aria')">
            <button
              v-for="tab in skillScopeTabs"
              :key="tab.key"
              type="button"
              role="tab"
              class="skm-tab"
              :class="{ on: skillPanel.scopeFilter === tab.key }"
              :aria-selected="skillPanel.scopeFilter === tab.key"
              @click="skillPanel.scopeFilter = tab.key"
            >
              <span>{{ tab.label }}</span>
              <span class="skm-tab-count">{{ tab.count }}</span>
            </button>
          </div>
        </div>

        <div v-if="skillPanel.mode === 'soul'" class="skm-soul-editor">
          <div class="skm-soul-hint">{{ t('soul_edit_hint') }}</div>
          <textarea
            v-model="skillPanel.soulDraft"
            class="skm-soul-input dbv-soul-input skm-soul-input--grow"
            :placeholder="t('soul_placeholder')"
          ></textarea>
          <div class="dbv-soul-count" :class="{ over: skillPanel.soulDraft.length > SOUL_MAX_LEN }">
            {{ skillPanel.soulDraft.length }} / {{ SOUL_MAX_LEN }}
          </div>
          <div v-if="skillPanel.soulDraft.length > SOUL_MAX_LEN" class="dbv-soul-error">
            {{ t('soul_too_long') }}
          </div>
        </div>

        <div v-if="skillPanel.mode === 'skills'" class="skm-well skm-split">
          <div class="skm-list">
            <!-- Issue #6525 终版口径（2026-12-10）：「不绑定技能」与「自定义 Soul」
                 合并为一个选项；点击后弹窗内容区原地变输入框（可编辑可拖高）。 -->
            <button
              type="button"
              class="skm-row skm-row--soul"
              :class="{ on: (!skillPanel.current && !skillPanel.currentKey) || !!skillPanel.soulDraft.trim() }"
              @click="enterSoulMode()"
            >
              <span class="skm-num">✦</span>
              <span class="skm-body">
                <span class="skm-name">{{ t('soul_unbind_option') }}</span>
                <span class="skm-desc">{{ t('soul_option_desc') }}</span>
              </span>
              <span class="skm-tick"></span>
            </button>
            <template v-if="skillGroups.length">
              <template v-for="g in skillGroups" :key="g.key">
                <div class="skm-group">
                  <span class="skm-glabel">{{ g.label }}</span>
                  <i class="skm-gline"></i>
                  <span class="skm-gcount">{{ String(g.items.length).padStart(2, '0') }}</span>
                </div>
                <div v-if="g.key === 'user'" class="skm-risk">{{ t('dv2.skill_user_risk') }}</div>
                <button
                  v-for="(s, si) in g.items"
                  :key="skillKeyOf(s)"
                  type="button"
                  class="skm-row"
                  :class="{ on: skillIsSelected(s) }"
                  @click="selectSkill(s.skill_name, skillKeyOf(s))"
                >
                  <span class="skm-num">{{ String(si + 1).padStart(2, '0') }}</span>
                  <span class="skm-body">
                    <span class="skm-line1">
                      <span class="skm-name">{{ s.display_name || s.skill_name }}</span>
                      <span
                        v-if="s.display_name && s.skill_name && s.display_name !== s.skill_name"
                        class="skm-alias"
                        >{{ s.skill_name }}</span
                      >
                      <span
                        class="skm-scope-pill"
                        :class="'skm-scope-pill--' + normalizedSkillScope(s)"
                        >{{ skillScopeLabel(s.scope) }}</span
                      >
                      <span v-if="s.scope === 'user' && s.owner_id" class="skm-badge">{{
                        t('dv2.skill_user_badge', { owner: s.owner_id || '-' })
                      }}</span>
                    </span>
                    <span v-if="s.description" class="skm-desc">{{ s.description }}</span>
                  </span>
                  <span class="skm-tick"></span>
                </button>
              </template>
            </template>
            <div v-else class="skm-empty">{{ t('skill_no_match') }}</div>
          </div>

          <aside class="skm-preview" :aria-label="t('dv2.skill_preview_aria')">
            <template v-if="activePreviewSkill">
              <div class="skm-pv-head">
                <div class="skm-pv-title-row">
                  <span class="skm-pv-title">{{
                    activePreviewSkill.display_name || activePreviewSkill.skill_name
                  }}</span>
                  <span
                    class="skm-scope-pill"
                    :class="'skm-scope-pill--' + normalizedSkillScope(activePreviewSkill)"
                    >{{ skillScopeLabel(activePreviewSkill.scope) }}</span
                  >
                </div>
                <div class="skm-pv-id">{{ activePreviewSkill.skill_name }}</div>
                <div class="skm-pv-meta">
                  <span v-if="activePreviewSkill.agent_type" class="skm-pv-chip"
                    >{{ activePreviewSkill.agent_type }}</span
                  >
                  <span
                    v-if="skillPanel.previewDetail && skillPanel.previewDetail.version"
                    class="skm-pv-chip"
                    >v{{ skillPanel.previewDetail.version }}</span
                  >
                  <span
                    v-if="
                      skillPanel.previewDetail &&
                      Array.isArray(skillPanel.previewDetail.scenes) &&
                      skillPanel.previewDetail.scenes.length
                    "
                    class="skm-pv-chip"
                    >{{
                      t('dv2.skill_preview_scene_refs', {
                        count: skillPanel.previewDetail.scenes.length,
                      })
                    }}</span
                  >
                  <span
                    v-if="normalizedSkillScope(activePreviewSkill) === 'user' && activePreviewSkill.owner_id"
                    class="skm-pv-chip"
                    >{{
                      t('dv2.skill_preview_owner', { owner: activePreviewSkill.owner_id })
                    }}</span
                  >
                </div>
                <p v-if="activePreviewSkill.description" class="skm-pv-desc">
                  {{ activePreviewSkill.description }}
                </p>
              </div>
              <div class="skm-pv-body">
                <div class="skm-pv-section-label">{{ t('dv2.skill_preview_title') }}</div>
                <div v-if="skillPanel.previewLoading" class="skm-pv-state">
                  {{ t('dv2.skill_preview_loading') }}
                </div>
                <div v-else-if="skillPanel.previewDetail && skillPanel.previewDetail.content" class="skm-pv-md-wrap">
                  <!-- eslint-disable-next-line vue/no-v-html — renderSkillPreviewHtml escapes frontmatter and delegates body to window.renderMarkdown (XSS-escaped before marked.parse) -->
                  <div class="skm-pv-md skm-pv-md--rendered" v-html="renderedSkillPreviewHtml"></div>
                </div>
                <div v-else-if="skillPanel.previewError" class="skm-pv-state skm-pv-state--muted">
                  {{ skillPanel.previewError }}
                </div>
                <div v-else class="skm-pv-state skm-pv-state--muted">
                  {{ t('dv2.skill_preview_empty_md') }}
                </div>
              </div>
            </template>
            <div v-else class="skm-pv-empty">
              <div class="skm-pv-empty-icon">✦</div>
              <div class="skm-pv-empty-text">{{ t('dv2.skill_preview_placeholder') }}</div>
            </div>
          </aside>
        </div>

        <div class="skm-foot">
          <button type="button" class="skm-ghost" @click="closeSkillModal()">
            {{ t('cancel') }}
          </button>
          <button
            type="button"
            class="skm-cta"
            @click="skillPanel.mode === 'soul' ? confirmSoulPick() : confirmSkillPick()"
          >
            {{ t('confirm') }}
          </button>
        </div>
      </div>
    </div>

    <!-- ═══ Issue #5461：插件选择弹窗（对标技能弹窗：分组 + 搜索 + 确定才落草稿） ═══ -->
    <div v-if="pluginPanel.open" class="rtv-modal-ov" @click.self="closePluginModal()">
      <div class="dbv-skillmodal">
        <div class="skm-head">
          <div class="skm-kicker">{{ t('dv2.plugin_kicker') }}</div>
          <h3 class="skm-title">{{ t('dv2.plugin_select_title') }}</h3>
          <div class="skm-sub">
            <span class="skm-agent">{{ agentLabel(pluginPanel.agentType) }}</span>
            <span class="skm-dash">—</span>
            <span class="skm-count">{{ pluginPanel.selected.length }}</span>
            <span class="skm-unit">{{ t('dv2.plugin_unit') }}</span>
          </div>
        </div>
        <div class="skm-search">
          <input
            v-model="pluginPanel.q"
            class="skm-input"
            :placeholder="t('dv2.plugin_search_placeholder')"
          />
          <span v-if="pluginPanel.q" class="skm-qclear" @click="pluginPanel.q = ''">✕</span>
        </div>
        <div class="skm-well">
          <div class="skm-list">
            <template v-if="pluginGroups.length">
              <template v-for="g in pluginGroups" :key="g.key">
                <div class="skm-group">
                  <span class="skm-glabel">{{ g.label }}</span>
                  <i class="skm-gline"></i>
                  <span class="skm-gcount">{{ String(g.items.length).padStart(2, '0') }}</span>
                </div>
                <div v-if="g.key === 'user'" class="skm-risk">
                  {{ t('dv2.plugin_user_risk') }}
                </div>
                <button
                  v-for="(p, pi) in g.items"
                  :key="pluginKeyOf(p)"
                  type="button"
                  class="skm-row"
                  :class="{ on: pluginIsSelected(p) }"
                  @click="togglePluginPick(p)"
                >
                  <span class="skm-num">{{ String(pi + 1).padStart(2, '0') }}</span>
                  <span class="skm-body">
                    <span class="skm-line1">
                      <span class="skm-name">{{ p.display_name || p.plugin_name }}</span>
                      <span
                        v-if="p.display_name && p.display_name !== p.plugin_name"
                        class="skm-alias"
                        >{{ p.plugin_name }}</span
                      >
                      <span v-if="p.installed" class="skm-badge">{{
                        t('dv2.plugin_installed_badge')
                      }}</span>
                      <span v-if="p.scope === 'user'" class="skm-badge">{{
                        t('dv2.plugin_user_badge', { owner: p.owner_id || '-' })
                      }}</span>
                    </span>
                    <span v-if="p.description" class="skm-desc">{{ p.description }}</span>
                  </span>
                  <span class="skm-tick"></span>
                </button>
              </template>
            </template>
            <div v-else class="skm-empty">{{ t('dv2.plugin_no_match') }}</div>
          </div>
        </div>
        <div class="skm-foot">
          <button type="button" class="skm-ghost" @click="closePluginModal()">
            {{ t('cancel') }}
          </button>
          <button type="button" class="skm-cta" @click="confirmPluginPick()">
            {{ t('confirm') }}
          </button>
        </div>
      </div>
    </div>

    <!-- 个人插件绑定二次确认（Issue #5461） -->
    <div v-if="pluginConfirm.open" class="rtv-modal-ov" @click.self="cancelPersonalPlugin()">
      <div class="dbv-copymodal">
        <h3>{{ t('dv2.plugin_user_confirm_title') }}</h3>
        <p class="dbv-copy-hint">
          {{ t('dv2.plugin_user_confirm_hint', { names: pluginConfirm.names }) }}
        </p>
        <div class="dbv-copy-btns">
          <button class="ap-btn" @click="cancelPersonalPlugin()">{{ t('cancel') }}</button>
          <button class="ap-btn" @click="confirmPersonalPlugin()">{{ t('confirm') }}</button>
        </div>
      </div>
    </div>

    <!-- ═══ 引擎选择弹窗 ═══ -->
    <div v-if="engineModal.open" class="rtv-modal-ov" @click.self="closeEngineModal()">
      <div class="dbv-engmodal">
        <h3>{{ t('select_engine') }} — {{ agentLabel(engineModal.agentType) }}</h3>
        <div class="dbv-eng-sub">
          {{
            t('engines_available', { count: (agentEngines[engineModal.agentType] || []).length })
          }}
          <div v-if="engineModal.mode === 'engine'" class="dbv-engprio-hint">
            {{ t('engine_priority_hint') }}
          </div>
        </div>
        <div v-if="engineDetachHint" v-html="engineDetachHint"></div>
        <!-- Issue #1208：两模式 radio——切换只换内容，互不清空、互不派生（用户口径 2026-11-09） -->
        <div class="dbv-engmodes">
          <label :class="{ on: engineModal.mode === 'engine' }">
            <input type="radio" value="engine" v-model="engineModal.mode" @change="onModeSwitch" />
            {{ t('selector_mode_engine') }}
          </label>
          <label :class="{ on: engineModal.mode === 'tag' }">
            <input type="radio" value="tag" v-model="engineModal.mode" @change="onModeSwitch" />
            {{ t('selector_mode_tag') }}
          </label>
        </div>
        <!-- ══ 标签模式面板 ══ -->
        <div v-if="engineModal.mode === 'tag'" class="dbv-selpanel">
          <div class="dbv-selhint">{{ t('selector_tag_hint') }}</div>
          <div class="dbv-selsummary" :style="selSummaryStyle">{{ selSummaryText }}</div>
          <div v-for="g in selGroups" :key="'sg' + g.prefix" class="dbv-selgroup">
            <div class="dbv-selgroup-t">{{ g.title }}</div>
            <div class="dbv-selgroup-chips">
              <label
                v-for="v in g.values"
                :key="g.prefix + ':' + v"
                :class="{ on: engineModal.selTags.includes(g.prefix + ':' + v) }"
                class="dbv-selchip"
                ><input
                  type="checkbox"
                  :checked="engineModal.selTags.includes(g.prefix + ':' + v)"
                  @change="toggleSelTag(g.prefix + ':' + v)"
                />{{ g.label(v) }}</label
              >
            </div>
          </div>
          <div v-if="engineModal.selTags.length" class="dbv-selclearrow">
            <span class="dbv-selclear" @click="clearSelTags()"
              >{{ t('selector_clear_tags') }} · {{ engineModal.selTags.length }}</span
            >
          </div>
          <!-- Issue #1208 修复：标签模式下搜索框上移至「命中预览」标题上方（原在弹窗最底部） -->
          <input
            v-if="engineModal.mode === 'tag'"
            v-model="engineModal.q"
            class="dbv-engsearch"
            :placeholder="t('dv2.engine_search_ph')"
          />
          <div class="dbv-selprevtitle">{{ t('selector_hit_preview') }}</div>
          <div v-if="!previewShown.length" class="dbv-selprevempty">
            {{ t('selector_preview_empty') }}
          </div>
          <template v-for="sec in previewSections" v-else :key="'sec' + sec.key">
            <div
              v-if="sec.list.length"
              class="dbv-secwrap"
              :class="sec.key"
            >
              <div
                class="dbv-sechead2"
                :style="{ borderBottom: engineModal.collapse[sec.key] ? 'none' : '1px solid ' + sec.border }"
                @click="engineModal.collapse[sec.key] = !engineModal.collapse[sec.key]"
              >
                <span class="dbv-secarrow" :style="{ background: engineModal.collapse[sec.key] ? '#e8e8ed' : 'rgba(0,0,0,.06)' }" :title="engineModal.collapse[sec.key] ? t('dv2.expand_group') : t('dv2.collapse_group')">{{ engineModal.collapse[sec.key] ? '▶' : '▼' }}</span>
                <span class="dbv-sectitle" :class="sec.key">{{ sec.title }}</span>
                <span v-if="engineModal.collapse[sec.key]" class="dbv-seccollapsed">{{ t('selector_collapsed') }}</span>
                <span class="dbv-seccount">{{ t('selector_unit_count', { count: sec.list.length }) }}</span>
              </div>
              <div v-if="!engineModal.collapse[sec.key]" class="dbv-secbody">
                <div
                  v-for="(grp, gi) in sec.groups"
                  :key="sec.key + '-g' + gi"
                >
                  <div class="dbv-secgroupt" :class="sec.key">
                    {{ grp.label }} ({{ grp.list.length }})
                  </div>
                  <div
                    v-for="p in grp.list"
                    :key="sec.key + '-' + p.engine.id"
                    class="dbv-prevrow"
                    :class="{ off: sec.key === 'offline', hit: sec.key === 'hit' }"
                  >
                    <div class="dbv-prevbody">
                      <div class="dbv-prevname">
                        {{ p.engine.alias || p.engine.name }}
                        <span v-if="p.engine.alias" class="dbv-prevalias">({{ p.engine.name }})</span>
                        <span
                          v-for="tg in plainTags(p.engine)"
                          :key="'pt' + tg"
                          class="dbv-engtag"
                          :style="{ background: ENG_TAG_COLORS[tg] || '#999' }"
                          >{{ tg === 'all' ? 'All' : tg.charAt(0).toUpperCase() + tg.slice(1) }}</span
                        >
                        <span
                          v-for="st in p.engine.scene_tags || []"
                          :key="'ps' + st"
                          class="dbv-engtag"
                          :style="{ background: ENG_SCENE_COLORS[st] || '#10b981' }"
                          >{{ engSceneDisplayName(st) }}</span
                        >
                        <span
                          class="dbv-engtag"
                          :style="{ background: SCOPE_COLORS_ALL[p.engine.scope] || '#999' }"
                          >{{ (SCOPE_LABELS_ALL[p.engine.scope] && SCOPE_LABELS_ALL[p.engine.scope]()) || p.engine.scope }}</span
                        >
                      </div>
                      <div class="dbv-prevmeta">
                        {{ p.engine.device || '' }}{{ p.engine.cred_name ? ' · ' + p.engine.cred_name : '' }}
                      </div>
                    </div>
                    <span class="dbv-prevstatus" :style="{ color: engStatusColor(p.engine.status) }">{{
                      engStatusLabel(p.engine.status)
                    }}</span>
                    <span v-if="sec.key === 'hit'" class="dbv-prevmark hit">{{
                      t('selector_hit')
                    }}</span>
                    <template v-else-if="sec.key === 'offline'">
                      <span class="dbv-prevmark off">⚠ {{ reasonLabel(p.reason) }}</span>
                      <span class="dbv-prevmarkoff">{{ t('selector_recover_accept') }}</span>
                    </template>
                    <template v-else>
                      <span
                        class="dbv-prevmark miss"
                        :style="{ color: reasonColor(p.reason) }">✗ {{ reasonLabel(p.reason) }}</span>
                      <span
                        class="dbv-prevhelp"
                        title=""
                        @mouseenter="showReasonTip($event, missReasonDetail(p))"
                        @mouseleave="hideReasonTip()"
                        >?</span>
                    </template>
                  </div>
                </div>
              </div>
            </div>
          </template>
        </div>
        <!-- ══ 实例模式面板 ══ -->
        <template v-else>
          <div class="dbv-selhint">{{ t('selector_engine_hint') }}</div>
          <!-- 筛选 -->
          <div class="dbv-engfilters">
            <span v-if="engModalAvailTypes.length" class="dbv-enggrp">{{ t('fgrp_type') }}</span>
            <span
              v-for="ty in engModalAvailTypes"
              :key="'et' + ty"
              :class="{ on: engineModal.filterType === ty }"
              @click="engineModal.filterType = engineModal.filterType === ty ? '' : ty"
              >{{ ty }}</span
            >
            <span v-if="engModalAvailScopes.length" class="dbv-engsep"></span>
            <span v-if="engModalAvailScopes.length" class="dbv-enggrp">{{ t('fgrp_scope') }}</span>
            <span
              v-for="s in engModalAvailScopes"
              :key="'es' + s"
              :class="{ on: engineModal.filterScope === s }"
              @click="engineModal.filterScope = engineModal.filterScope === s ? '' : s"
              >{{ (SCOPE_LABELS_ALL[s] && SCOPE_LABELS_ALL[s]()) || s }}</span
            >
            <!-- 场景多选筛选（Issue #198 旧版口径回归：新版实例面板遗漏，用户 2026-11-18 要求补回） -->
            <span v-if="engModalAvailScenes.length" class="dbv-engsep"></span>
            <div v-if="engModalAvailScenes.length" class="dbv-ddwrap">
              <span
                class="dbv-engdd"
                :class="{ on: engineModal.filterScene.length }"
                @click.stop="engineModal.sceneDd = !engineModal.sceneDd"
                >{{ t('engine_filter_scene') }}{{ engineModal.filterScene.length ? '(' + engineModal.filterScene.length + ')' : ''
                }}<span class="dbv-ddcaret">▼</span></span
              >
              <div v-if="engineModal.sceneDd" class="dbv-ddpane">
                <label v-for="sn in engModalAvailScenes" :key="'fs' + sn" class="dbv-dditem">
                  <input
                    type="checkbox"
                    :checked="engineModal.filterScene.includes(sn)"
                    :style="{ accentColor: ENG_SCENE_COLORS[sn] || '#10b981' }"
                    @change="toggleEngFilterScene(sn)"
                  />
                  <span class="dbv-engtag" :style="{ background: ENG_SCENE_COLORS[sn] || '#10b981' }">{{
                    engSceneDisplayName(sn)
                  }}</span>
                </label>
              </div>
            </div>
            <span class="dbv-engspacer"></span>
            <span class="dbv-engclear" @click="engCurIds = []">{{ t('selector_clear_all') }}</span>
          </div>
        </template>
        <input
          v-if="engineModal.mode === 'engine'"
          v-model="engineModal.q"
          class="dbv-engsearch"
          :placeholder="t('dv2.engine_search_ph')"
        />
        <div v-if="engineModal.mode === 'engine'" class="dbv-englist">
          <div
            v-if="!engModalFiltered.length"
            style="padding: 20px 0; text-align: center; color: var(--t3); font-size: 13px"
          >
            {{ t('no_engine_broadcast') }}
          </div>
          <template v-for="s in SCOPE_ORDER2" :key="'eg' + s">
            <template v-if="engModalByScope[s]">
              <div class="dbv-enggroup">
                {{ SCOPE_LABELS_ALL[s] && SCOPE_LABELS_ALL[s]() }} ({{ engModalByScope[s].length }})<span
                  v-if="s === 'user'"
                  class="dbv-engpersonalhint"
                  >{{ t('engine_personal_scope_hint') }}</span
                >
              </div>
              <label
                v-for="e in engModalByScope[s]"
                :key="e.id"
                :class="['dbv-engitem', { on: engCurIds.includes(e.id) }]"
              >
                <input
                  type="checkbox"
                  :checked="engCurIds.includes(e.id)"
                  :disabled="e.broadcast_admissible === false && !engCurIds.includes(e.id)"
                  @change="toggleEngineId(e.id)"
                />
                <div class="dbv-engbody">
                  <div class="dbv-engname">
                    {{ e.alias || engineDisplayName(e) }}
                    <span v-if="e.alias" class="dbv-engalias">({{ engineDisplayName(e) }})</span>
                    <span
                      v-if="e.broadcast_admissible === false"
                      class="dbv-engtag"
                      :title="e.broadcast_disabled_reason || t('selector_broadcast_disabled')"
                      :style="{ background: '#ef4444' }"
                      >{{ t('selector_broadcast_disabled') }}</span
                    >
                    <span
                      v-for="tg in plainTags(e)"
                      :key="tg"
                      class="dbv-engtag"
                      :style="{ background: ENG_TAG_COLORS[tg] || '#999' }"
                      >{{ tg === 'all' ? 'All' : tg.charAt(0).toUpperCase() + tg.slice(1) }}</span
                    >
                    <span
                      v-for="st in e.scene_tags || []"
                      :key="st"
                      class="dbv-engtag"
                      :style="{ background: ENG_SCENE_COLORS[st] || '#10b981' }"
                      >{{ engSceneDisplayName(st) }}</span
                    >
                    <span
                      class="dbv-engtag"
                      :style="{ background: SCOPE_COLORS_ALL[e.scope] || '#999' }"
                      >{{ (SCOPE_LABELS_ALL[e.scope] && SCOPE_LABELS_ALL[e.scope]()) || e.scope }}</span
                    >
                  </div>
                  <div class="dbv-engmeta">
                    {{ e.device || '' }}{{ e.cred_name ? ' · ' + e.cred_name : '' }}
                  </div>
                </div>
<span
                  class="dbv-engstatus"
                  :style="{ color: engStatusColor(e.status) }"
                >
                  {{ engStatusLabel(e.status) }}
                  <!-- Issue #3508：双指标健康标签（健康分 / 物理可达性） -->
                  <span
                    class="dbv-engstatus-health"
                    v-html="engineModalHealthChip(e)"
                  ></span>
                </span>
                <select
                  v-if="engCurIds.includes(e.id)"
                  class="dbv-engprio"
                  :value="enginePriority(e.id)"
                  :title="t('engine_priority')"
                  @click.stop
                  @change="setEnginePriority(e.id, $event.target.value)"
                >
                  <option value="">{{ t('engine_priority_unset') }}</option>
                  <option value="1">{{ t('engine_priority_high') }}</option>
                  <option value="5">{{ t('engine_priority_mid') }}</option>
                  <option value="9">{{ t('engine_priority_low') }}</option>
                </select>
              </label>
            </template>
          </template>
        </div>
        <div class="dbv-engfoot">
          <button class="ap-btn" @click="closeEngineModal()">{{ t('cancel') }}</button>
          <button class="ap-btn" @click="confirmEnginePick()">{{ t('confirm') }}</button>
        </div>
      </div>
    </div>
    <!-- 未命中原因自绘浮层（原生 title 不换行，长文本溢出——用户裁定改自绘） -->
    <div v-if="reasonTip.show" class="dbv-reasontip" :style="{ left: reasonTip.x + 'px', top: reasonTip.y + 'px' }">{{ reasonTip.text }}</div>

    <!-- ═══ 复制场景弹窗 ═══ -->
    <div v-if="copyDlg.open" class="rtv-modal-ov" @click.self="copyDlg.open = false">
      <div class="dbv-copymodal">
        <h3>{{ t('confirm_copy_scene') }}</h3>
        <p class="dbv-copy-hint">{{ t('copy_scene_hint') }}</p>
        <label class="dbv-copy-lbl">{{ t('copy_scene_name_label') }}</label>
        <input v-model="copyDlg.name" maxlength="40" class="dbv-copy-input" />
        <div class="dbv-copy-btns">
          <button class="ap-btn" @click="copyDlg.open = false">{{ t('cancel') }}</button>
          <button class="ap-btn" @click="doCopyScene()">{{ t('copy_scene') }}</button>
        </div>
      </div>
    </div>

    <!-- ═══ 删除场景确认 ═══ -->
    <div v-if="deleteDlg.open" class="rtv-modal-ov" @click.self="deleteDlg.open = false">
      <div class="dbv-copymodal">
        <h3>{{ t('confirm_delete_scene') }}</h3>
        <p class="dbv-copy-hint">{{ deleteDlg.name }}</p>
        <div class="dbv-copy-btns">
          <button class="ap-btn" @click="deleteDlg.open = false">{{ t('cancel') }}</button>
          <button class="ap-btn ap-btn-d" @click="doDeleteScene()">{{ t('delete') }}</button>
        </div>
      </div>
    </div>

    <!-- ═══ 个人技能绑定二次确认（Issue #4041） ═══ -->
    <div v-if="skillConfirm.open" class="rtv-modal-ov" @click.self="cancelPersonalSkill()">
      <div class="dbv-copymodal">
        <h3>{{ t('dv2.skill_user_confirm_title') }}</h3>
        <p class="dbv-copy-hint">
          {{
            t('dv2.skill_user_confirm_hint', {
              name: skillConfirm.name,
              owner: skillConfirm.owner,
            })
          }}
        </p>
        <div class="dbv-copy-btns">
          <button class="ap-btn" @click="cancelPersonalSkill()">{{ t('cancel') }}</button>
          <button class="ap-btn" @click="confirmPersonalSkill()">{{ t('confirm') }}</button>
        </div>
      </div>
    </div>

    <!-- ═══ 未保存改动的离开确认（2026-11-19） ═══ -->
    <div v-if="leaveDlg.open" class="rtv-modal-ov" @click.self="stayEditing()">
      <div class="dbv-copymodal">
        <h3>{{ t('leave_unsaved_title') }}</h3>
        <p class="dbv-copy-hint">{{ t('leave_unsaved_hint') }}</p>
        <div class="dbv-copy-btns">
          <button class="ap-btn" @click="stayEditing()">{{ t('stay_editing') }}</button>
          <button class="ap-btn ap-btn-d" @click="confirmLeaveDirty()">
            {{ t('discard_and_leave') }}
          </button>
        </div>
      </div>
    </div>

    <!-- ═══ 密钥明文取回（#885，密码二次确认） ═══ -->
    <div v-if="revealDlg.open" class="rtv-modal-ov" @click.self="closeReveal()">
      <div class="dbv-copymodal">
        <h3>{{ t('reveal_title_prefix') }}{{ revealDlg.name }}</h3>
        <p class="dbv-copy-hint">{{ t('reveal_hint') }}</p>
        <input
          v-model="revealDlg.password"
          type="password"
          class="dbv-copy-input"
          :placeholder="t('dv2.grape_password')"
          @keyup.enter="submitReveal()"
        />
        <div v-if="revealDlg.error" class="dbv-reveal-err">{{ revealDlg.error }}</div>
        <div class="dbv-copy-btns">
          <button class="ap-btn" @click="closeReveal()">{{ t('cancel') }}</button>
          <button class="ap-btn" :disabled="revealDlg.busy" @click="submitReveal()">
            {{ t('confirm') }}
          </button>
        </div>
      </div>
    </div>

    <!-- ═══ 智能推荐规则弹窗 ═══ -->
    <div v-if="recDlg.open" class="rtv-modal-ov" @click.self="recDlg.open = false">
      <div class="dbv-recmodal">
        <div class="dbv-rec-head">
          <h2>{{ t('scene_recommend_rules') }}</h2>
          <button type="button" class="dbv-rec-close" @click="recDlg.open = false">×</button>
        </div>
<div class="dbv-rec-body">
          <div class="dbv-rec-field">
            <label class="dbv-rec-label">{{ t('recommend_fallback') }}</label>
            <select v-model="recDlg.fallback" class="dbv-rec-sel">
              <option v-if="!recDlg.scenes.length" value="">{{ t('loading') }}</option>
              <option v-for="s in recDlg.scenes" :key="s.id" :value="s.id">
                {{ s.display_name || s.name || s.id }}
              </option>
            </select>
          </div>
          <div class="dbv-rec-hint dbv-rec-muted">{{ t('recommend_fallback_hint') }}</div>
          <label class="dbv-rec-toggle">
            <input v-model="recDlg.useFallbackAsDefault" type="checkbox" />
            <span>{{ t('recommend_use_fallback_default') }}</span>
          </label>
          <div class="dbv-rec-hint dbv-rec-muted">{{ t('recommend_use_fallback_default_hint') }}</div>
          <div class="dbv-rec-sec">
            <div class="dbv-rec-t">{{ t('recommend_rules') }}</div>
            <div class="dbv-rec-rules">
              <div v-for="(r, i) in recDlg.rules" :key="i" class="dbv-rec-row">
                <select v-model="r.scene_id" class="dbv-rec-rowsel">
                  <option v-for="s in recDlg.scenes" :key="s.id" :value="s.id">
                    {{ s.display_name || s.name || s.id }}
                  </option>
                </select>
                <input
                  v-model="r.condition"
                  :placeholder="t('recommend_condition_value')"
                  class="dbv-rec-rowinput"
                />
                <button type="button" class="dbv-rec-del" @click="recDlg.rules.splice(i, 1)">×</button>
              </div>
            </div>
            <button
              type="button"
              class="dbv-rec-add"
              :disabled="!recDlg.loaded"
              @click="recDlg.rules.push({ scene_id: '', condition: '' })"
            >
              + {{ t('recommend_add_rule') }}
            </button>
            <div class="dbv-rec-hint">{{ t('recommend_rules_hint') }}</div>
          </div>
        </div>
        <div class="dbv-rec-foot">
          <button type="button" class="dbv-rec-btn" @click="recDlg.open = false">{{ t('cancel') }}</button>
          <button
            type="button"
            class="dbv-rec-btn dbv-rec-btn-p"
            :disabled="!recDlg.loaded"
            @click="saveSceneRecommend()"
          >
            {{ t('save') }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { providerFromRepoKey } from '../lib/repo-provider.js'
import {
  SKILL_PREVIEW_CACHE_MAX_ENTRIES,
  buildSkillPickerView,
  createSkillPreviewCache,
  createSkillPreviewLoader,
  normalizedSkillScope,
  renderSkillPreviewHtml,
} from '../lib/skillPicker.js'
import { RING_ARCS, taperedArcPath } from '../lib/ringArc.js'
import { stripRepoPrefix as stripRepoPrefixShared } from '../lib/repo-key.js'
import { reconcileBranchSelection } from '../lib/branchFilter.js'
import AGSearchSelect from '../components/AGSearchSelect.vue'
import { pluginsEnabled, uiConfig } from '../lib/features.js'
import { CREDENTIAL_HOST_STATUS, PUSH_HEALTH } from '../lib/credential-health.js'
import { isRepoManaged } from '../lib/repos-managed.js'
import { stashCurrentRepo, stashReposBind } from '../lib/repos-bind-handoff.js'
import { toLegacy, toRole, agentText } from '../lib/roles.js'
import {
  NAMING_PRESETS,
  applyNamingPreset as applyNamingPresetToNodes,
  getNamingPreset,
  resolveNamingPresetAction,
  resolveNodeDisplayName,
  resolveNodeDuty,
} from '../lib/naming-presets.js'
import {
  linkedRepoDisplayName,
  linkedRepoOptionFor as findLinkedRepoOption,
  linkedRepoBranchFallback,
  normalizeLinkedRepoKey,
  sceneCreatePayload,
  sceneCreateDoneTarget,
} from '../lib/linked-repo.js'
import { ref, reactive, computed, onMounted, onBeforeUnmount, watch, nextTick } from 'vue'
import AGBreadcrumb from '@/components/ui/AGBreadcrumb.vue'
import TinyLoadingTip from '@/components/ui/TinyLoadingTip.vue'
import EmptyState from '@/components/ui/EmptyState.vue'

const G = globalThis

// ═══ 常量 ═══
const AGENT_META = {
  vod: { icon: '🔍', label: 'Aligner', color: '#ff2d92' },
  issue: { icon: '📋', label: 'Planner', color: 'var(--r)' },
  coding: { icon: '💻', label: 'Generator', color: 'var(--a-text)' },
  qa: { icon: '🧪', label: 'Validator', color: '#af52de' },
  sre: { icon: '⚙️', label: 'Releaser', color: '#ff9f0a' },
  chat: { icon: '💬', label: 'Chat', color: 'var(--g)' },
}
const SCENE_ICONS = {
  default: '⚙',
  harmony: '🍃',
  iac: '☁',
  'cloud-native': '☁',
  'skill-dev': '🔧',
  'api-skill-dev': '🔧',
  'agent-dev': '🤖',
  'blog-publish': '📝',
}
const CUSTOM_ICONS = [
  '📦',
  '🚀',
  '🎨',
  '🔬',
  '🏗️',
  '🛠️',
  '📊',
  '🎮',
  '🌐',
  '💡',
  '🔧',
  '⚡',
  '🎯',
  '🌱',
  '🔥',
  '⭐',
]
const morandiColors = ['#8B9DB0', '#A8B8A0', '#C4A882', '#B0A0B8', '#9BB0C4', '#C49B9B']
const tagColors = {
  vod: '#B07A8B',
  issue: '#B8857A',
  coding: '#7A92B0',
  qa: '#9A85A8',
  sre: '#B89B6A',
}
const ENG_TAG_COLORS = {
  all: '#6366f1',
  vod: '#ec4899',
  issue: '#ef4444',
  coding: '#3b82f6',
  qa: '#a855f7',
  sre: '#f59e0b',
}
const SCOPE_COLORS_ALL = { global: '#6366f1', user: 'var(--g)', repo: '#f59e0b', local: 'var(--t3)' }
const SCOPE_LABELS_ALL = { global: () => t('dv2.scope_global'), user: () => t('dv2.scope_user'), repo: () => t('dv2.scope_repo'), local: () => t('dv2.scope_local') }
const SCOPE_ORDER2 = ['user', 'repo', 'global', 'local']
const ENG_SCENE_COLORS = {
  default: '#10b981',
  'cloud-native': '#3b82f6',
  iac: '#f59e0b',
  'agent-dev': '#8b5cf6',
  'skill-dev': '#ec4899',
  'api-skill-dev': '#06b6d4',
  'blog-publish': '#ef4444',
}
const ALL_AGENTS = ['vod', 'issue', 'coding', 'qa', 'sre']

// ═══ props / 状态 ═══
const props = defineProps({
  initialData: { type: Object, default: null },
  initialDetailId: { type: String, default: '' },
})
const loaded = ref(false)
const loadError = ref('')
// 主页
const dashData = ref(null)
const scenes = ref([])
const devScene = computed(() =>
  String((dashData.value || {}).dev_scene || '').trim()
)
// Issue #501：场景列表分页/检索（页码与检索词以 window._sceneList* 为准，app.js loadDash 读取）
const sceneTotal = ref(0)
const scenePage = ref(1)
const sceneQuery = ref('')
// 「个人」作用域：按创建人过滤（后端 created_by 参数），条数随响应带回，切页不再额外请求
const sceneScope = ref('all')
// 数据刷新会重建本组件，展示形态挂 window 才能在刷新/切每页条数后保持当前卡片或表格
const sceneView = ref(G.window._sceneView === 'table' ? 'table' : 'card')
watch(sceneView, function (v) {
  G.window._sceneView = v
})
const sceneMineTotal = ref(null)
const sceneAllTotal = ref(0)
let sceneSearchTimer = null
const _UI = uiConfig()
const PAGE_SIZES = _UI.pageSizes
const PAGER_FALLBACK = {
  nav: '分页',
  total: '总条数：',
  size: '每页显示条数',
  prev: '上一页',
  next: '下一页',
  page_label: '第 {{page}} 页',
  goto: '跳至',
  goto_page: '跳至页码',
  unit: '页',
}
// 与需求页共用 tasks.pager 文案键；语言包缺失时回退中文默认值
function pt(key, params) {
  const full = 'tasks.pager.' + key
  const v = G.I18N && typeof G.I18N.t === 'function' ? G.I18N.t(full, params) : ''
  if (v && v !== full) return v
  return String(PAGER_FALLBACK[key] || key).replace(/\{\{(\w+)\}\}/g, function (_, k) {
    return params && params[k] != null ? params[k] : ''
  })
}
const initialScenePageSize = Number(G.window._sceneListPageSize)
const scenePageSize = ref(PAGE_SIZES.includes(initialScenePageSize) ? initialScenePageSize : _UI.pageSizeDefault)
const sceneGotoDraft = ref(String(scenePage.value))
const scenePagerTotal = computed(() =>
  Number(sceneTotal.value || 0) > 0 ? Number(sceneTotal.value) : scenes.value.length
)
const scenePagerVisible = computed(
  () => scenePagerTotal.value > 0 && PAGE_SIZES.length > 0 && scenePageSize.value != null
)
const sceneTotalPages = computed(() => {
  const size = scenePageSize.value
  if (size == null) return 1
  return Math.max(1, Math.ceil(scenePagerTotal.value / size))
})
const scenePageNums = computed(() => {
  const tp = sceneTotalPages.value
  const cur = scenePage.value
  if (tp <= 7) {
    const all = []
    for (let i = 1; i <= tp; i++) all.push(i)
    return all
  }
  const wanted = [1, tp, cur - 1, cur, cur + 1]
    .filter((n) => n >= 1 && n <= tp)
    .sort((a, b) => a - b)
  const nums = []
  let prev = 0
  for (const n of wanted) {
    if (n === prev) continue
    if (prev && n - prev > 1) nums.push('…')
    nums.push(n)
    prev = n
  }
  return nums
})
watch(scenePage, (p) => {
  sceneGotoDraft.value = String(p)
})
function currentSceneOwner() {
  try {
    const u = JSON.parse(G.localStorage.getItem('user') || 'null')
    return (u && u.username) || ''
  } catch (e) {
    return ''
  }
}
function switchSceneScope(scope) {
  if (sceneScope.value === scope) return
  sceneScope.value = scope
  G.window._sceneListOwner = scope === 'mine' ? currentSceneOwner() : ''
  G.window._sceneListPage = 1
  reloadSceneList()
}
function onSceneSearchInput() {
  clearTimeout(sceneSearchTimer)
  sceneSearchTimer = setTimeout(commitSceneSearch, 300)
}
function commitSceneSearch() {
  clearTimeout(sceneSearchTimer)
  const q = (sceneQuery.value || '').trim()
  if (q === (G.window._sceneListQ || '')) return
  G.window._sceneListQ = q
  G.window._sceneListPage = 1
  reloadSceneList()
}
function clearSceneSearch() {
  sceneQuery.value = ''
  commitSceneSearch()
}
function sceneGoToPage(n) {
  const target = Math.min(Math.max(1, Math.floor(Number(n) || 1)), sceneTotalPages.value)
  if (target === scenePage.value) {
    sceneGotoDraft.value = String(scenePage.value)
    return
  }
  scenePage.value = target
  G.window._sceneListPage = target
  reloadSceneList()
}
function scenePrevPage() {
  if (scenePage.value > 1) sceneGoToPage(scenePage.value - 1)
}
function sceneNextPage() {
  if (scenePage.value < sceneTotalPages.value) sceneGoToPage(scenePage.value + 1)
}
function sceneApplyGoto() {
  const digits = String(sceneGotoDraft.value == null ? '' : sceneGotoDraft.value).replace(/\D/g, '')
  if (!digits) {
    sceneGotoDraft.value = String(scenePage.value)
    return
  }
  sceneGoToPage(parseInt(digits, 10))
}
function sceneOnPageSizeChange(ev) {
  const size = Number(ev.target.value)
  if (!PAGE_SIZES.includes(size) || size === scenePageSize.value) return
  scenePageSize.value = size
  G.window._sceneListPageSize = size
  G.window._sceneListPage = 1
  scenePage.value = 1
  reloadSceneList()
}
// Toggle the repo-shared pin flag of a scene. Pinned scenes sort first (is_pinned desc,
// pinned_at desc), so the list is re-sorted locally after a successful update.
function toggleScenePin(s) {
  if (!s || !s.id || !dashOwner.value || !dashName.value) return
  const next = !(s.is_pinned || 0)
  API()
    .post(
      '/scenes/' + encodeURIComponent(s.id) + '/pin?repo=' +
        encodeURIComponent(dashOwner.value + '/' + dashName.value),
      { pinned: next }
    )
    .then(function () {
      s.is_pinned = next ? 1 : 0
      s.pinned_at = next ? new Date().toISOString() : ''
      scenes.value = scenes.value.slice().sort(function (a, b) {
        const d = (b.is_pinned || 0) - (a.is_pinned || 0)
        if (d) return d
        return String(b.pinned_at || '').localeCompare(String(a.pinned_at || ''))
      })
      app().showToast(next ? t('scene_pinned') : t('scene_unpinned'))
    })
    .catch(function (e) {
      app().showToast(t('scene_pin_failed', { msg: (e && e.message) || '' }))
    })
}
function reloadSceneList() {
  // 与 app.js 的局部重载契约对接：切走页面时不得把用户拉回 dash
  if (typeof G.window._sceneReload === 'function' && G.window._currentView === 'dash') {
    G.window._sceneReload()
  } else if (G.window._currentView === 'dash') {
    G.app.nav('dash')
  }
}
const scenePipelines = ref({})
// 场景维度的需求量与闭环率：由仓库需求全量列表按 scene_id 聚合
const loopStats = ref({})
let loopStatsReq = 0
const dashOwner = ref('')
const dashName = ref('')
// 同名仓跨平台隔离：仓库级 GET/PUT 统一带上当前仓库的平台，后端据此精确落到那一行
function dashProviderQuery() {
  let _rk = ''
  try {
    _rk = (currentRepo() || {}).repoKey || ''
  } catch (e) {
    /* ignore */
  }
  const _p = providerFromRepoKey(_rk)
  return _p ? '?provider=' + encodeURIComponent(_p) : ''
}
const platformLabelOf = (p) => {
  const q = String(p || '').toLowerCase()
  if (typeof window !== 'undefined' && typeof window.platformLabel === 'function') return window.platformLabel(q)
  return q || 'GitCode'
}
const role = ref('Member')
const vcsAccess = ref({ status: 'unknown', role: '', provider: '', reason: '' })
const vcsLoading = ref(false)
const vcsTipIdPill = 'dbv-vcs-tip-pill'
const vcsTipIdSub = 'dbv-vcs-tip-sub'
const vcsRoleLabel = computed(() => {
  const p = String(vcsAccess.value.provider || '').toLowerCase()
  const provider = platformLabelOf(p)
  if (vcsLoading.value) return provider + ' · ' + t('hero_vcs_checking')
  const status = String(vcsAccess.value.status || 'unknown')
  if (status === 'none') return provider + ' ' + t('hero_vcs_unauthorized')
  if (status !== 'known') return provider + ' ' + t('hero_vcs_unknown')
  const r = String(vcsAccess.value.role || '')
  const key = r === 'admin' ? 'hero_vcs_admin'
    : r === 'maintainer' ? 'hero_vcs_maintainer'
      : r === 'developer' ? 'hero_vcs_developer'
        : 'hero_vcs_read'
  return provider + ' ' + t(key)
})
const vcsTip = computed(() => {
  if (vcsLoading.value) return null
  const a = vcsAccess.value || {}
  const status = String(a.status || 'unknown')
  if (status === 'known') return null
  const p = String(a.provider || '').toLowerCase()
  const provider = platformLabelOf(p)
  if (status === 'none') {
    const reason = String(a.reason || '')
    if (reason === 'NO_USER_CREDENTIAL') {
      return {
        meaning: t('hero_vcs_tip_no_credential_meaning', { provider: provider }),
        how: t('hero_vcs_tip_no_credential_how', { provider: provider }),
      }
    }
    return {
      meaning: t('hero_vcs_tip_denied_meaning', { provider: provider }),
      how: t('hero_vcs_tip_denied_how', { provider: provider }),
    }
  }
  return {
    meaning: t('hero_vcs_tip_unknown_meaning', { provider: provider }),
    how: t('hero_vcs_tip_unknown_how', { provider: provider }),
  }
})
async function loadVcsRole(owner, name) {
  if (!owner || !name) return
  vcsLoading.value = true
  try {
    const d = await G.API.get('/repos/' + encodeURIComponent(owner) + '/' + encodeURIComponent(name)
      + '/vcs-role' + dashProviderQuery())
    vcsAccess.value = { status: d.vcs_status || 'unknown', role: d.vcs_role || '', provider: d.provider || '', reason: d.reason || '' }
  } catch (e) {
    vcsAccess.value = { status: 'unknown', role: '', provider: '', reason: 'REQUEST_FAILED' }
  } finally {
    vcsLoading.value = false
  }
}
const vcsRefreshing = ref(false)
async function refreshVcsRole() {
  const owner = dashOwner.value
  const name = dashName.value
  if (!owner || !name || vcsRefreshing.value) return
  vcsRefreshing.value = true
  try {
    await G.API.post('/repos/' + encodeURIComponent(owner) + '/' + encodeURIComponent(name)
      + '/vcs-role/refresh' + dashProviderQuery())
    await loadVcsRole(owner, name)
    if (app() && app().showToast) app().showToast(t('hero_vcs_refreshed'))
  } catch (e) {
    if (app() && app().showToast) app().showToast(t('hero_vcs_refresh_failed'))
  } finally {
    vcsRefreshing.value = false
  }
}
const metrics = ref({})
// 模式：'list' | 'create' | 'detail'
const mode = ref('list')
// 详情
const detail = ref(null)
const detailError = ref('')
const viewNodes = ref([])
const agents = ref([])
const agentEngines = ref({})
// Issue #3508：场景引擎健康（双指标：health_score / reachability + reason），
// 由 /scenes/{id}/engine-status 按需加载，失败可重试（不白屏）
const sceneEngineHealth = ref({ loading: false, error: '', data: null })
// Issue #3508：候选引擎健康（machine-health，供换绑弹窗未绑定引擎的健康标签）
const machineHealthMap = ref({})
const pipesLoading = ref(false)
const scenePipes = ref([])
const pipePage = ref(0)
const detailPrSub = ref(false)
// 编辑/创建共用
const editNodes = ref([])
const flowEditing = ref(false)
const namingPresetId = ref(NAMING_PRESETS[0].id)
const editNaming = ref({})
// 创建
const createName = ref('')
const createDesc = ref('')
const createIcon = ref('📦')
const createPrSub = ref(false)
const iconPickerOpen = ref(false)
// 内联编辑
const inlineEdit = ref(false)
const inlineEditDesc = ref(false)
const inlineName = ref('')
const inlineDesc = ref('')
// 高级选项
const branches = ref([])
// 分支列表异步加载态：列表没回来时搜索框在过滤 0 条数据，必须显式告知，
// 否则用户会认为「搜索框没作用」（只看到下拉里一个兜底分支）。
const branchesLoading = ref(false)
const branchesError = ref('')
// Issue #5137：搜索框收进下拉面板，这里只准备选项（label 带受保护标记，name 供面板内匹配）
const branchOptions = computed(() =>
  branches.value
    .filter((br) => br && br.name)
    .map((br) => ({
      value: String(br.name),
      name: String(br.name),
      label: String(br.name) + (br.protected ? ' 🔒' : ''),
    }))
)
const advWorkBranch = ref('main')
const detailWorkBranch = ref('')
const newBranchOpen = ref(false)
const newBranchName = ref('')
const newBranchRef = ref('main')
// Issue #4372：分支列表变化后对账选中值，不提交已不存在的旧分支。
// Issue #5137：搜索收进面板内部、关面板即失效，所以对账只认完整列表。
watch(
  [branches, advWorkBranch],
  ([list, selected]) => {
    if (!branches.value.length) return
    const next = reconcileBranchSelection(selected, list)
    if (next !== selected) advWorkBranch.value = next
  },
  { immediate: true }
)
watch(
  [branches, newBranchRef],
  ([list, selected]) => {
    if (!branches.value.length) return
    const next = reconcileBranchSelection(selected, list)
    if (next !== selected) newBranchRef.value = next
  },
  { immediate: true }
)
// 点开分支下拉时，列表没回来（或上次失败）就顺手重拉，避免面板里空着
function onBranchMenuOpen() {
  if (!branches.value.length && !branchesLoading.value) retryBranches()
}
const advFields = ref([])
const cfgDetecting = ref(false)
// 自定义配置项分页：每页 10 条，翻页放右下角
// 每页 10 条：与配置项卡片高度匹配，超过一屏半即分页（产品定稿值）
const ADV_PAGE_SIZE = 10
const advPage = ref(1)
const advPageCount = computed(() => Math.max(1, Math.ceil((advFields.value.length || 0) / ADV_PAGE_SIZE)))
const advPageSafe = computed(() => Math.min(Math.max(1, advPage.value), advPageCount.value))
const advStart = computed(() => (advPageSafe.value - 1) * ADV_PAGE_SIZE)
const advPaged = computed(() => advFields.value.slice(advStart.value, advStart.value + ADV_PAGE_SIZE))
function addAdvField(row) {
  advFields.value.push(row)
  advPage.value = advPageCount.value
}
function removeAdvField(f) {
  const i = advFields.value.indexOf(f)
  if (i >= 0) advFields.value.splice(i, 1)
  if (advPage.value > advPageCount.value) advPage.value = advPageCount.value
}
const linkedRepos = ref([])
const linkedRepoOptions = ref([])
// Issue #3943 复审：区分「选项已就绪但仓库确认未托管」与「选项尚未加载」，
// 后者不得按未托管降级并弹提示（/repos/member 失败时会误伤已托管仓库）。
const linkedRepoOptionsReady = ref(false)
// Issue #4962：关联仓库下拉支持按名称搜索 + 关注优先
// Issue #5137：关联仓库下拉改成与工作台左上角同款——点开才搜，按平台分组、组内关注优先，
// 每条前面带平台图标，用户能看出这条仓库来自 GitCode / GitHub / Gitee / GitLab。
const linkedRepoPickerOptions = computed(() => {
  const win = (typeof window !== 'undefined' && window) || {}
  const labelOf = (p) => (typeof win.platformLabel === 'function' ? win.platformLabel(p) : p || '')
  const iconOf = (p) => (typeof win.platformIcon === 'function' ? win.platformIcon(p, 13) : '')
  const rows = (linkedRepoOptions.value || [])
    .slice()
    .sort((a, b) => {
      if (!!a.is_favorite !== !!b.is_favorite) return a.is_favorite ? -1 : 1
      if (a.is_favorite && b.is_favorite) {
        const ta = String(a.favorite_at || '')
        const tb = String(b.favorite_at || '')
        if (ta !== tb) return ta < tb ? 1 : -1
      }
      return 0
    })
  const byProvider = {}
  rows.forEach((r) => {
    const provider = providerFromRepoKey(r.repo_key || '') || String(r.provider || '')
    ;(byProvider[provider] = byProvider[provider] || []).push(r)
  })
  const out = []
  Object.keys(byProvider).forEach((p) => {
    byProvider[p].forEach((r) => {
      const value = r.repo_key || r.full_name
      if (!value) return
      out.push({
        value,
        name: String(r.full_name || value),
        label: (r.is_favorite ? '★ ' : '') + linkedRepoLabel(r),
        group: labelOf(p),
        icon: iconOf(p),
      })
    })
  })
  return out
})
function pickLinkedRepo(i, value) {
  const lr = linkedRepos.value[i]
  if (!lr) return
  lr.repoKey = value
  loadLinkedBranches(i)
}// 技能选择弹窗
const skillPanel = reactive({
  open: false,
  agentType: '',
  mode: 'skills',
  soulDraft: '',
  current: '',
  currentId: 0,
  currentKey: '',
  nameCounts: {},
  q: '',
  scopeFilter: 'all',
  skills: [],
  previewLoading: false,
  previewError: '',
  previewDetail: null,
})
const skillPickCache = {}
const renderedSkillPreviewHtml = computed(() =>
  renderSkillPreviewHtml(
    skillPanel.previewDetail && skillPanel.previewDetail.content,
    G.window && G.window.renderMarkdown
  )
)
const skillPreviewLoader = createSkillPreviewLoader({
  cache: createSkillPreviewCache(SKILL_PREVIEW_CACHE_MAX_ENTRIES),
  fetchDetail(skill, repoName) {
    const qs = repoName ? '?repo=' + encodeURIComponent(repoName) : ''
    return API().get('/skills/by-id/' + encodeURIComponent(String(skill.skill_id)) + qs)
  },
})
function skillScopeLabel(scope) {
  const s = normalizedSkillScope({ scope })
  if (s === 'repo') return t('dv2.skill_scope_repo_short')
  if (s === 'user') return t('dv2.skill_scope_user_short')
  return t('dv2.skill_scope_official_short')
}
// Issue #978：下拉选择以唯一键（skill_id 优先，回退 scope:skill_name）为标识，
// 官方/仓库/个人三档可同名，裸 skill_name 会互相覆盖显示名与勾选态
function skillKeyOf(s) {
  return s.skill_id || (s.scope || 'official') + ':' + s.skill_name
}
function skillIsSelected(s) {
  if (skillPanel.currentKey && skillKeyOf(s) === skillPanel.currentKey) return true
  return (
    !!skillPanel.current &&
    skillPanel.current === s.skill_name &&
    (skillPanel.nameCounts[s.skill_name] || 0) === 1
  )
}
// ═══ Issue #5461：场景节点插件选择弹窗 ═══
const pluginPanel = reactive({
  open: false,
  agentType: '',
  q: '',
  plugins: [],
  selected: [],
})
const pluginPickCache = {}
const pluginConfirm = reactive({ open: false, names: '' })
function pluginKeyOf(p) {
  return (p.scope || 'official') + ':' + p.plugin_name
}
function pluginKeyName(key) {
  const sep = (key || '').indexOf(':')
  return sep >= 0 ? key.slice(sep + 1) : (key || '')
}
function pluginIsSelected(p) {
  return pluginPanel.selected.includes(pluginKeyOf(p))
}
const pluginGroups = computed(() => {
  const q = pluginPanel.q.toLowerCase().trim()
  const list = q
    ? pluginPanel.plugins.filter((p) =>
        [p.plugin_name, p.display_name, p.description].join(' ').toLowerCase().includes(q)
      )
    : pluginPanel.plugins.slice()
  const groups = [
    { key: 'installed', label: t('dv2.plugin_installed') },
    { key: 'official', label: t('dv2.plugin_official') },
    { key: 'repo', label: t('dv2.plugin_repo') },
    { key: 'user', label: t('dv2.plugin_user') },
  ]
  return groups
    .map(function (g) {
      return {
        key: g.key,
        label: g.label,
        items: list.filter((p) => (p.scope || 'official') === g.key),
      }
    })
    .filter((g) => g.items.length)
})
// 引擎弹窗
// 两模式弹窗同尺寸几何在 CSS .dbv-engmodal（640×min(90vh,760)），切换只换内容不跳尺寸
const engineModal = reactive({
  open: false,
  agentType: '',
  q: '',
  filterType: '',
  filterScope: '',
  // 场景多选筛选 + 下拉展开态（旧版 Issue #198 口径；用户 2026-11-18 要求补回）
  filterScene: [],
  sceneDd: false,
  // Issue #1208：两模式（标签 selector / 实例 engine）——打开时按已配形态初始化，
  // 切换互不清空、互不派生（用户口径 2026-11-09）；两侧选择只活在前端内存，
  // 确定只写当前模式字段、另一侧按 D7 清空。
  mode: 'engine',
  selTags: [],
  collapse: { hit: false, offline: false, miss: false },
  serverPreview: null, // 服务端权威 hit/reason map（id→{hit,reason}），失败降级本地匹配
})
let _previewSeq = 0
let _previewTimer = null
// 未命中原因自绘浮层（title="" 禁用原生 tooltip）
const reasonTip = reactive({ show: false, x: 0, y: 0, text: '' })
function showReasonTip(ev, text) {
  if (!text) return
  reasonTip.text = text
  reasonTip.show = true
  // 先显示再量尺寸（display:none 时 offsetWidth=0）
  requestAnimationFrame(function () {
    const w = 320
    let x = (ev && ev.clientX ? ev.clientX : 0) + 12
    let y = (ev && ev.clientY ? ev.clientY : 0) + 14
    const el = document.querySelector('.dbv-reasontip')
    const tw = el ? el.offsetWidth || w : w
    const th = el ? el.offsetHeight || 40 : 40
    if (x + tw > window.innerWidth - 8) x = Math.max(8, window.innerWidth - tw - 8)
    if (y + th > window.innerHeight - 8) y = Math.max(8, (ev && ev.clientY ? ev.clientY : 0) - th - 10)
    reasonTip.x = x
    reasonTip.y = y
  })
}
function hideReasonTip() {
  reasonTip.show = false
}

// ── Issue #1208：selector 标签模式前端纯函数（与服务端 engine_select._selector_match
// 同语义：组内 OR + 组间 AND，D14）。#902 后服务端默认不限角色，本地降级匹配同样只认
// 显式 role_tags；类型→展示名映射仅用于 UI 文案（标签值仍按内部名）。
const ENG_DEFAULT_ROLES = {}
const ENG_TYPE_LABELS = { hwcloud: 'aishell' }
function engEngineTypeOf(e) {
  // 云四段名子串误判修复（2026-11-12）：冒号首段整段匹配，防 opencode:hermes-… 被派 engine:hermes
  const raw = String(e.engine_type || e.name || '').toLowerCase()
  const first = raw.split(':')[0]
  const keys = ['hermes', 'opencode', 'codearts', 'codex']
  for (let i = 0; i < keys.length; i++) {
    if (first === keys[i] || raw === keys[i]) return keys[i]
  }
  return first || raw
}
function engDeriveTags(e) {
  // scope 以 e.tags 的权威 scope: 行为准；e.scope 字段仅在无行时兜底（双写不一致时防假命中）
  const tags = (e.tags || []).slice()
  const et = engEngineTypeOf(e)
  if (et) tags.push('engine:' + et)
  const hasScopeRow = tags.some(function (t) {
    return String(t || '').indexOf('scope:') === 0
  })
  if (!hasScopeRow && e.scope) tags.push('scope:' + e.scope)
  ;(e.scene_tags || []).forEach(function (s) {
    if (s) tags.push('scene:' + s)
  })
  return tags.map(function (t) {
    return String(t || '').toLowerCase()
  })
}
function engSelectorMatchEngine(selTags, e) {
  if (!selTags || !selTags.length) return true
  const groups = {}
  selTags.forEach(function (t) {
    const s = String(t || '').toLowerCase()
    if (!s) return
    const p = s.split(':', 1)[0]
    ;(groups[p] = groups[p] || []).push(s)
  })
  const engineTags = engDeriveTags(e)
  return Object.keys(groups).every(function (p) {
    return groups[p].some(function (t) {
      return engineTags.indexOf(t) >= 0
    })
  })
}
function engSelectorPreview(engines, selTags, agentType) {
  // 命中预览分层标注：selector 排除 / 角色排除 / 健康排除 / 命中
  return (engines || []).map(function (e) {
    if (!engSelectorMatchEngine(selTags, e)) return { engine: e, hit: false, reason: 'selector' }
    const roles = e.role_tags && e.role_tags.length ? e.role_tags : ENG_DEFAULT_ROLES[engEngineTypeOf(e)] || null
    if (roles && agentType && roles.indexOf(agentType) < 0) {
      return { engine: e, hit: false, reason: 'role' }
    }
    if (e.status && e.status !== 'online' && e.status !== 'about_to_gc') {
      return { engine: e, hit: false, reason: 'offline' }
    }
    if (e.broadcast_admissible === false) {
      return { engine: e, hit: false, reason: 'broadcast_disabled' }
    }
    return { engine: e, hit: true, reason: '' }
  })
}
function engSelectorTagLabel(tag) {
  const s = String(tag || '')
  const i = s.indexOf(':')
  const p = i >= 0 ? s.slice(0, i) : ''
  const v = i >= 0 ? s.slice(i + 1) : s
  if (p === 'engine') return ENG_TYPE_LABELS[v] || v
  if (p === 'scope') return ({ global: t('dv2.scope_global'), user: t('dv2.scope_user'), repo: t('dv2.scope_repo'), local: t('dv2.scope_local') })[v] || v
  if (p === 'scene') return engSceneDisplayName(v)
  return s
}
function reasonLabel(reason) {
  const k = {
    selector: 'selector_reason_selector',
    role: 'selector_reason_role',
    offline: 'selector_reason_offline',
    stale: 'selector_reason_stale',
    scope: 'selector_reason_scope',
    capability: 'selector_reason_capability',
    broadcast_disabled: 'selector_reason_broadcast_disabled',
  }[reason]
  return (k && t(k)) || reason || ''
}
function reasonColor(reason) {
  return {
    selector: '#8e8e93',
    role: '#f59e0b',
    offline: '#ff3b30',
    stale: '#ff3b30',
    scope: '#8e8e93',
    capability: '#8e8e93',
    broadcast_disabled: '#ff3b30',
  }[reason] || '#8e8e93'
}
function plainTags(e) {
  // 展示层过滤派生冒号行（engine:/scope:/scene: 只给匹配底座消费，不进能力徽章）
  return (e.tags || []).filter(function (tg) {
    return String(tg || '').indexOf(':') < 0
  })
}
function missReasonDetail(p) {
  const e = p.engine || {}
  const reason = p.reason || ''
  const agentType = engineModal.agentType
  const selTags = engineModal.selTags
  const tags = engDeriveTags(e)
  const byPrefix = {}
  ;(tags || []).forEach(function (tt) {
    const i = String(tt).indexOf(':')
    const p2 = i >= 0 ? String(tt).slice(0, i) : ''
    if (!p2) return
    ;(byPrefix[p2] = byPrefix[p2] || []).push(String(tt))
  })
  const vals = function (arr) {
    return arr.map(function (tt) { return engSelectorTagLabel(tt) }).join('、') || t('dv2.none')
  }
  if (reason === 'selector') {
    const fails = []
    const groups = {}
    selTags.forEach(function (tt) {
      const i = String(tt).indexOf(':')
      if (i > 0) (groups[String(tt).slice(0, i)] = groups[String(tt).slice(0, i)] || []).push(tt)
    })
    Object.keys(groups).forEach(function (g) {
      const hit = (groups[g] || []).some(function (tt) {
        return (tags || []).indexOf(String(tt).toLowerCase()) >= 0
      })
      if (!hit) fails.push(t('dv2.reason_tag_dim') + vals(groups[g]) + t('dv2.reason_tag_have') + vals(byPrefix[g] || []))
    })
    return t('dv2.reason_tag') + (fails.length ? fails.join('；') : t('dv2.reason_tag_nointer'))
  }
  if (reason === 'role') {
    const roles = e.role_tags && e.role_tags.length ? e.role_tags.join('、') : t('dv2.no_role_declared')
    return t('dv2.reason_role') + (agentType || t('dv2.unknown')) + t('dv2.reason_role_decl') + roles
  }
  if (reason === 'offline' || reason === 'stale') {
    return t('dv2.reason_health') + (e.status || t('dv2.unknown')) + t('dv2.reason_health_hint')
  }
  if (reason === 'scope') {
    return t('dv2.reason_scope') + ((SCOPE_LABELS_ALL[e.scope] && SCOPE_LABELS_ALL[e.scope]()) || e.scope) + t('dv2.reason_scope_suffix')
  }
  if (reason === 'capability') {
    return t('dv2.reason_cap') + vals((e.tags || []).filter(function (tt) { return String(tt).indexOf(':') < 0 })) + t('dv2.reason_cap_suffix') + (agentType || t('dv2.cur_role')) + t('dv2.reason_cap_none_all')
  }
  if (reason === 'broadcast_disabled') {
    return e.broadcast_disabled_reason || t('selector_reason_broadcast_disabled')
  }
  return ''
}
// selector 弹窗标签组（三组：engine/scope/scene；scope 选项从派生标签推导——本机直连引擎
// e.scope='local' 的权威行是 scope:global，按字段筛会漏；场景组按市场注册序，未登记排末尾）
const SEL_SCOPE_LABELS = { global: t('dv2.sel_scope_global'), user: t('dv2.sel_scope_user'), repo: t('dv2.sel_scope_repo') }
const selGroups = computed(function () {
  const vis = engModalAll.value
  const types = []
  vis.forEach(function (e) {
    const ty = engEngineTypeOf(e)
    if (ty && types.indexOf(ty) < 0) types.push(ty)
  })
  types.sort()
  const scopes = ['global', 'user', 'repo'].filter(function (s) {
    return vis.some(function (e) {
      return engDeriveTags(e).indexOf('scope:' + s) >= 0
    })
  })
  const scenes = []
  vis.forEach(function (e) {
    ;(e.scene_tags || []).forEach(function (s) {
      if (s && scenes.indexOf(s) < 0) scenes.push(s)
    })
  })
  if (sceneTagsCache.value && sceneTagsCache.value.length) {
    const order = {}
    sceneTagsCache.value.forEach(function (x, i) {
      if (x && x.name) order[x.name] = i
    })
    scenes.sort(function (a, b) {
      const ia = Object.prototype.hasOwnProperty.call(order, a) ? order[a] : 1e9
      const ib = Object.prototype.hasOwnProperty.call(order, b) ? order[b] : 1e9
      return ia - ib
    })
  }
  return [
    {
      prefix: 'engine',
      title: t('selector_group_engine'),
      values: types,
      label: function (v) { return ENG_TYPE_LABELS[v] || v },
    },
    {
      prefix: 'scope',
      title: t('selector_group_scope'),
      values: scopes,
      label: function (v) { return SEL_SCOPE_LABELS[v] || v },
    },
    {
      prefix: 'scene',
      title: t('selector_group_scene'),
      values: scenes,
      label: function (v) { return engSceneDisplayName(v) },
    },
  ]
})
function toggleSelTag(tag) {
  const i = engineModal.selTags.indexOf(tag)
  if (i >= 0) engineModal.selTags.splice(i, 1)
  else engineModal.selTags.push(tag)
}
function clearSelTags() {
  engineModal.selTags = []
}
function onModeSwitch() {
  // 用户口径：切换只重渲染，不清另一侧、不派生（断言见 tests/js）
}
// 标签变更：丢弃旧服务端命中 map（本地匹配即时反馈），250ms 防抖对齐后端
watch(
  function () { return engineModal.selTags.slice().sort().join(',') + '|' + engineModal.mode },
  function () {
    if (!engineModal.open) return
    if (engineModal.mode !== 'tag') return
    engineModal.serverPreview = null
    if (_previewTimer) clearTimeout(_previewTimer)
    _previewTimer = setTimeout(requestServerPreview, 250)
  }
)
function requestServerPreview() {
  const seq = ++_previewSeq
  if (!engineModal.selTags.length) {
    engineModal.serverPreview = null
    return
  }
  const payload = {
    tags: engineModal.selTags.slice(),
    agent_type: engineModal.agentType,
    repo: dashOwner.value && dashName.value ? dashOwner.value + '/' + dashName.value : '',
  }
  API()
    .post('/scenes/engine-selector-preview', payload)
    .then(function (d) {
      if (seq !== _previewSeq) return
      engineModal.serverPreview = (d && d.engines) || null
    })
    .catch(function () {
      if (seq !== _previewSeq) return
      engineModal.serverPreview = null
    })
}
function selectorPreviewData() {
  const vis = engModalAll.value
  const selTags = engineModal.selTags
  if (selTags.length && engineModal.serverPreview) {
    return vis.map(function (e) {
      const s = engineModal.serverPreview[String(e.id)]
      if (!s) return { engine: e, hit: false, reason: 'selector' }
      return { engine: e, hit: !!s.hit, reason: s.reason || '' }
    })
  }
  return engSelectorPreview(vis, selTags, engineModal.agentType)
}
// 搜索框只过滤展示，不影响命中计算；命中前置、组内按名称排序
const previewShown = computed(function () {
  const q = (engineModal.q || '').toLowerCase().trim()
  const list = selectorPreviewData().slice()
  const shown = q
    ? list.filter(function (p) {
        return [p.engine.name, p.engine.alias].join(' ').toLowerCase().indexOf(q) >= 0
      })
    : list
  shown.sort(function (a, b) {
    if (a.hit !== b.hit) return a.hit ? -1 : 1
    const an = (a.engine.alias || a.engine.name || '').toLowerCase()
    const bn = (b.engine.alias || b.engine.name || '').toLowerCase()
    return an < bn ? -1 : an > bn ? 1 : 0
  })
  return shown
})
const previewSections = computed(function () {
  const shown = previewShown.value
  const hits = shown.filter(function (p) { return p.hit })
  const off = shown.filter(function (p) { return !p.hit && (p.reason === 'offline' || p.reason === 'stale') })
  const miss = shown.filter(function (p) { return !p.hit && p.reason !== 'offline' && p.reason !== 'stale' })
  const mkGroups = function (list) {
    const groups = {}
    list.forEach(function (p) {
      const sc = p.engine.scope || 'global'
      ;(groups[sc] = groups[sc] || []).push(p)
    })
    return ['user', 'repo', 'global', 'local']
      .filter(function (sc) { return groups[sc] && groups[sc].length })
      .map(function (sc) { return { label: (SCOPE_LABELS_ALL[sc] && SCOPE_LABELS_ALL[sc]()) || sc, list: groups[sc] } })
  }
  // 2026-11-18：配色从内联样式搬到 CSS 状态类（.dbv-secwrap/.dbv-sectitle/.dbv-secgroupt + sec.key），
  // 否则暗色模式下三组命中预览仍是浅色底（用户报「没有暗夜模式」）。
  return [
    { key: 'hit', title: t('selector_preview_hit_group'), list: hits, groups: mkGroups(hits) },
    { key: 'offline', title: t('selector_preview_offline_group'), list: off, groups: mkGroups(off) },
    { key: 'miss', title: t('selector_preview_miss_group'), list: miss, groups: mkGroups(miss) },
  ]
})
const selSummaryText = computed(function () {
  const preview = selectorPreviewData()
  const hitCount = preview.filter(function (p) { return p.hit }).length
  const offCount = preview.filter(function (p) { return !p.hit && (p.reason === 'offline' || p.reason === 'stale') }).length
  const hasTags = engineModal.selTags.length
  const total = hitCount + offCount
  if (!total) return t('selector_zero_hit')
  const head = hasTags
    ? t('selector_hit_count', { count: total })
    : t('selector_broadcast') + ' ' + t('engine_count', { count: total })
  return head + ' · ' + t('selector_online_count', { count: hitCount }) + (offCount ? ' · ' + t('selector_offline_count', { count: offCount }) : '') + t('selector_hit_note')
})
const selSummaryStyle = computed(function () {
  const preview = selectorPreviewData()
  const hitCount = preview.filter(function (p) { return p.hit }).length
  const offCount = preview.filter(function (p) { return !p.hit && (p.reason === 'offline' || p.reason === 'stale') }).length
  return {
    // D2（PR #3058）：语义色走主题令牌（成功/警告/危险），深浅主题各自映射
    color: hitCount ? 'var(--chart-success, #15803d)'
      : offCount ? 'var(--chart-warn, #b45309)' : 'var(--c-danger, #d32f2f)',
  }
})
function closeEngineModal() {
  hideReasonTip()
  engineModal.open = false
}
const engCurIds = ref([])
// Issue #3564：实例绑定优先级（仅引擎绑定弹窗内编辑，{engine_id: 1|5|9} 空=未配置）
const engPriorities = ref({})
const engineDetachHint = ref('')
// 场景标签缓存（显示名）
const sceneTagsCache = ref(null)
// 复制/删除/推荐弹窗
const copyDlg = reactive({ open: false, name: '' })
// 复制到个人 Loop 仓库：官方市场技能保持引用，非官方技能补同名个人技能（幂等）
const copyPersonal = reactive({ busy: false })
const deleteDlg = reactive({ open: false, id: '', name: '' })
// Issue #4041：选中个人（user 档）技能落库前二次确认（全仓共享个人资产风险）
const skillConfirm = reactive({ open: false, name: '', owner: '', key: '' })
const recDlg = reactive({ open: false, fallback: '', scenes: [], rules: [], useFallbackAsDefault: false, loaded: false })
// Issue #885: 密钥字段明文按需取回（密码二次确认）
const revealDlg = reactive({
  open: false,
  field: null,
  name: '',
  password: '',
  busy: false,
  error: '',
})
// Issue #461: 场景级访问地址（详情页复制场景按钮前的地球仪，三态）
const deployUrl = ref('')
const deployUrlEdit = ref(false)
const deployUrlDraft = ref('')
let deployUrlPressTimer = null

// ═══ 工具 ═══
const API = () => G.API
const app = () => G.app
function t(key, vars) {
  const v = G.I18N.t('dashboard.' + key, vars)
  if (v && v !== 'dashboard.' + key) return v
  const pv = G.I18N.t('pipeline.' + key, vars)
  if (pv && pv !== 'pipeline.' + key) return pv
  const cv = G.I18N.t('common.' + key, vars)
  if (cv && cv !== 'common.' + key) return cv
  const map = {
    loading: '加载中...',
    save: '保存',
    cancel: '取消',
    confirm: '确认',
    delete: '删除',
    edit: '编辑',
    create: '创建',
    scene_center_title: 'Loop',
    execution_flow: '执行流程',
    advanced_options: '高级选项',
    stat_active: '活跃',
    stat_failed: '失败',
    stat_total: '总数',
    th_issue: 'Issue',
    th_title: '标题',
    th_duration: '耗时',
    th_agents: 'Agent',
    th_stage: '阶段',
    th_owner: '负责人',
    page_info: '第 {cur}/{total} 页',
    prev_page: '上一页',
    next_page: '下一页',
    related_pipeline: '相关流水线',
    no_issues: '暂无 Issue',
    work_branch: '工作分支',
    create_branch: '新建分支',
    branch_name: '分支名',
    branch_search_placeholder: '搜索分支（名称包含，忽略大小写）',
    branch_no_match: '无匹配分支',
    branches_loading: '分支列表加载中...',
    branches_load_failed: '分支列表加载失败',
    branch_match_count: '命中 {n} / {total} 个分支',
    custom_config: '自定义配置',
    custom_config_hint:
      '若该 Loop 含有自定义配置，运行前请先补齐对应配置项。用户设置支持配置全局华为云 AK/SK，',
    custom_config_hint_entry: '去通用设置 / 仓库凭据',
    custom_config_hint_tail: '；如果已经配置，可以无需在这里填写 AK/SK。',
    ai_detect_config: '配置项智能识别',
    ai_detect_busy: '识别中…',
    ai_detect_none: '未识别到需要新增的配置项',
    ai_detect_exists: '已存在同名配置项，无需重复添加',
    prev_page: '上一页',
    next_page: '下一页',
    please_fill: '请填入：',
    value_suffix: '的值',
    config_value: '配置值',
    ai_detect_done: '已新增 %s 个配置项',
    add_config: '添加配置项',
    label_skill: '技能',
    label_plugins: '插件',
    label_engine: '引擎',
    select_skill: '选择技能',
    select_engine: '选择引擎',
    skill_unbind: '不绑定技能',
    skill_kicker: '技能绑定',
    skill_unit: '项',
    leave_unsaved_title: '有未保存的改动',
    leave_unsaved_hint:
      '这个 Loop 的编辑还没保存，离开后刚才对技能、引擎和节点启用状态的修改会被丢弃，并退出编辑模式。',
    stay_editing: '继续编辑',
    discard_and_leave: '放弃并离开',
    skill_no_match: '无匹配技能',
    skill_search_placeholder: '搜索技能名称/描述',
    not_needed_in_scene: '此 Loop 下不需要',
    agent_disabled: '已停用',
    hero_maintainer: '管理员',
    hero_member: '成员',
    hero_vcs_checking: '权限检测中…',
    hero_vcs_unauthorized: '未授权',
    hero_vcs_unknown: '权限未知',
    hero_vcs_admin: '管理员',
    hero_vcs_maintainer: '维护者',
    hero_vcs_developer: '开发者',
    hero_vcs_read: '只读',
    hero_vcs_refresh: '刷新权限',
    hero_vcs_refreshing: '刷新中…',
    hero_vcs_refreshed: '权限已刷新',
    hero_vcs_refresh_failed: '权限刷新失败',
    webhook_ok: 'Webhook 配置正常',
    market_intro_title: '探索 Loop',
    market_intro_desc:
      '探索 Loop 提供官方模板，涵盖云原生、IaC、Agent 开发等多种类型，一键应用到你的项目',
    goto_market: 'Loop 市场',
    no_scene_title: '暂无 Loop',
    no_scene_desc: '还没有配置任何 Loop',
    no_scene_create: '创建新 Loop',
    scene_search_placeholder: '搜索 Loop 名称/描述',
    scene_search_no_match: '没有匹配的 Loop',
    scene_search_clear: '清除搜索',
    add_scene: '添加 Loop',
    scene_name_placeholder: '请输入 Loop 名称',
    desc_optional: '描述（可选）',
    scene_recommend_rules: '智能推荐规则',
    scene_view_card: '卡片',
    scene_view_table: '表格',
    loop_kind_rd_name: '研发',
    loop_kind_rd_tag: 'LOOP',
    scene_branch_running: '当前在跑分支：{branch}',
    copy_scene: '复制 Loop',
    confirm_copy_scene: '复制 Loop',
    copy_scene_hint: '将复制该 Loop 的完整配置为可编辑副本，源 Loop 不受影响。',
    copy_scene_name_label: '副本名称',
    confirm_delete_scene: '确认删除 Loop',
    recommend_fallback: '兜底 Loop',
    recommend_fallback_hint: '当任务无法精确匹配任何规则时，走此 Loop',
    recommend_rules: 'Loop 功能',
    recommend_add_rule: '添加规则',
    recommend_rules_hint: 'key 从当前仓库已应用的 Loop 中选择，value 描述什么情况下推荐使用该 Loop',
    recommend_condition_value: '推荐条件',
recommend_fallback_required: '兜底 Loop 不能为空',
    recommend_use_fallback_default: '新 issue 默认使用兜底 Loop',
    recommend_use_fallback_default_hint: '开启后，未显式选择 Loop 的新 issue 直接进入兜底 Loop，跳过智能推荐；显式选择的 Loop 不受影响。',
    recommend_rule_dup: '同一 Loop 不能有多条规则',
    no_engine_broadcast: '暂无可用引擎，将使用广播模式',
    engines_available: '已注册引擎: {count}',
    engine_personal_scope_hint: '个人级引擎仅创建者可用',
    online: '在线',
  }
  let out = map[key] || key
  if (vars)
    Object.keys(vars).forEach((k) => {
      out = String(out).replace('{' + k + '}', vars[k])
    })
  return out
}
function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}
// Issue #1310: 引擎显示名统一「引擎名（凭据名）」，worker-name.js 提供唯一实现
function engineDisplayName(e) {
  const fn = G.window.engineDisplayName
  if (typeof fn === 'function') return fn(e)
  const en = String(
    (e && (e.display_name || e.engine_name || e.name || e.instance_name)) || ''
  ).trim()
  const wn = String((e && e.worker_name) || '').trim() || t('unnamed_device')
  return en ? en + '（' + wn + '）' : wn
}
function currentRepo() {
  return app().currentRepo ? app().currentRepo() : null
}
function stripRepoPrefix(rk) {
  // 统一走 lib/repo-key.js（平台目录驱动，gitee/gitlab 前缀同样剥离）；
  // 此前这里自留一份 `^(gitcode|github):` 实现，把壳里的通用版本遮掉了。
  return stripRepoPrefixShared(rk)
}
// Issue #3943: 关联仓库选择面拓展为全量可操作仓库，选项显式标注托管状态
// （托管标识以 in_managed 为准、is_hosted 是凭据齐备的兼容字段；
//   历史裸键的回显匹配与规范化见 lib/linked-repo.js）
function linkedRepoLabel(r) {
  return linkedRepoDisplayName(r, t)
}
// Issue #393fc76e9：分支接口显式携带平台（repo_key），避免同名仓被 user_repos 的
// github: 记录带偏（托管仓被误判 → 分支只剩 main）。仅在当前仓库与查询 owner/repo
// 一致时携带，跨仓页面不会注入错误平台。
function repoKeyQS(repoKey) {
  const rk = String(repoKey || '').trim()
  return rk.indexOf(':') > 0 ? '?repo_key=' + encodeURIComponent(rk) : ''
}
function branchQS(owner, name) {
  try {
    const rk = (currentRepo() || {}).repoKey || ''
    if (rk && rk.indexOf(':') > 0) {
      const bare = stripRepoPrefix(rk)
      if (!owner || !name || bare === owner + '/' + name) {
        return repoKeyQS(rk)
      }
    }
  } catch (e) {
    /* ignore */
  }
  return ''
}
function resolveOwnerName(data) {
  let owner = ''
  let name = ''
  try {
    const cr = currentRepo()
    if (cr) {
      owner = cr.owner
      name = cr.name
    }
  } catch (e) {
    /* ignore */
  }
  if (!owner || !name) {
    const parts = stripRepoPrefix((data || {}).repo || '').split('/')
    owner = parts[0] || ''
    name = parts[1] || ''
  }
  return [owner, name]
}
function agentColor(tag) {
  return (AGENT_META[tag] || {}).color || tagColors[tag] || 'var(--a-text)'
}
function agentIcon(tag) {
  return (AGENT_META[tag] || {}).icon || '◈'
}
function agentLabel(tag) {
  // 2026-12-28 用户拍板：新建场景节点默认显示角色名（vod→Aligner），用户可改
  const role = toRole(tag)
  return role.charAt(0).toUpperCase() + role.slice(1)
}
function agentDesc(tag) {
  const role = toRole(tag)
  const localized = agentText(
    function (key) {
      return G.I18N.t(key)
    },
    role,
    'desc'
  )
  return localized || t('desc_' + toLegacy(role))
}
function namingT(key, params) {
  if (!G.I18N || typeof G.I18N.t !== 'function') return key
  return G.I18N.t(key, params)
}
function namingPresetLabel(preset) {
  const p = typeof preset === 'string' ? getNamingPreset(preset) : preset
  if (!p) return ''
  const text = namingT(p.labelKey)
  return text && text !== p.labelKey ? text : p.id
}
function nodeDisplayName(node) {
  const tag = node && (node.tag || node.id) ? node.tag || node.id : ''
  return resolveNodeDisplayName(node, namingT, function () {
    return agentLabel(tag)
  })
}
function nodeRoleTag(node) {
  const tag = node && (node.tag || node.id) ? node.tag || node.id : ''
  return agentLabel(tag)
}
function nodeDuty(node) {
  const tag = node && (node.tag || node.id) ? node.tag || node.id : ''
  return resolveNodeDuty(node, namingT, function () {
    return agentDesc(tag)
  })
}
function canToggle(tag) {
  // 2026-11-27：全放开——场景编辑/新建场景里所有角色（含 VOD、Issue）都可取消。
  // 原实现把这两个角色钉死为必选，用户无法按需去掉；后端无必选校验，放开即可。
  void tag
  return true
}
function sceneIcon(s) {
  return SCENE_ICONS[s.id] || SCENE_ICONS[s.name] || s.icon || (s.scope === 'official' ? '⚙' : '📦')
}
const detailIcon = computed(() => {
  const s = detail.value || {}
  return SCENE_ICONS[s.id] || SCENE_ICONS[s.name] || (s.scope === 'official' ? '⚙' : '📦')
})
// Issue #4041：场景卡「个人技能·所有者」徽标（只要场景含 user 档节点即提示）
const detailUserSkillBadge = computed(() => {
  const nodes = (detail.value && detail.value.nodes) || []
  const owners = []
  nodes.forEach(function (n) {
    if (n && n.is_user_skill) {
      const o = n.skill_owner || '-'
      if (owners.indexOf(o) < 0) owners.push(o)
    }
  })
  if (!owners.length) return ''
  return t('dv2.skill_user_badge', { owner: owners.join(', ') })
})
// Issue #5999：场景详情卡「自定义 Soul」徽标
const detailSoulBadge = computed(() => {
  const nodes = (detail.value && detail.value.nodes) || []
  return nodes.some(function (n) {
    return n && !String(n.skill || '').trim() && String(n.soul || '').trim()
  })
    ? t('soul_mode_soul')
    : ''
})
// Issue #5999：场景列表/详情技能列——存在自定义 Soul 节点时以「自定义 Soul」回显
function sceneHasSoul(s) {
  return sceneChain(s).some(function (n) {
    return n && !String(n.skill || '').trim() && String(n.soul || '').trim()
  })
}
// 配置项智能识别：读取场景各节点技能的 SKILL.md，提取自定义变量（{{VAR}} / ${VAR} / 环境变量表），
// 按节点对应的 agent 生成配置行（值留空，作用域=该 agent），已存在的同名配置跳过。
async function detectConfigItems() {
  if (cfgDetecting.value) return
  var sceneId = (detail.value && detail.value.id) || ''
  var repo = dashOwner.value && dashName.value ? dashOwner.value + '/' + dashName.value : ''
  if (!sceneId) {
    detectConfigItemsLocal()
    return
  }
  var existing = {}
  ;(advFields.value || []).forEach(function (f) {
    if (f && f.name) existing[String(f.name).toUpperCase()] = true
  })
  cfgDetecting.value = true
  try {
    var lang = encodeURIComponent((G.I18N && G.I18N.getLang && G.I18N.getLang()) || 'zh')
    var detectBase = '/scenes/' + encodeURIComponent(sceneId) + '/custom-env/detect?repo=' +
      encodeURIComponent(repo) + '&lang=' + lang
    var start = await G.API.post(detectBase)
    var jobId = start && start.job_id
    if (!jobId) throw new Error('detect job not started')
    var r = null
    for (var tick = 0; tick < 120; tick++) {
      await new Promise(function (res) { setTimeout(res, 1200) })
      var st = await G.API.get('/scenes/' + encodeURIComponent(sceneId) +
        '/custom-env/detect/jobs/' + encodeURIComponent(jobId) + '?repo=' + encodeURIComponent(repo))
      if (st && st.status === 'done') { r = st; break }
      if (st && st.status === 'error') throw new Error(st.error || 'detect failed')
    }
    if (!r) throw new Error('detect timeout')
    var items = (r && r.items) || []
    var added = 0
    items.forEach(function (it) {
      var key = String(it.name || '').toUpperCase()
      if (!key || existing[key]) return
      existing[key] = true
      advFields.value.push({
        name: it.name,
        value: '',
        show: false,
        keepValue: false,
        preset: false,
        hint: it.fill || '',
        example: it.example || '',
        scope: it.scope && it.scope.length ? it.scope : ['all'],
      })
      added++
    })
    if (added) {
      G.app.showToast((t('ai_detect_done') || '已新增 %s 个配置项').replace('%s', String(added)))
    } else if (items.length) {
      G.app.showToast(t('ai_detect_exists') || '已存在同名配置项，无需重复添加')
    } else {
      G.app.showToast(t('ai_detect_none'))
    }
  } catch (e) {
    cfgDetecting.value = false
    detectConfigItemsLocal()   // 后端不可用：回退本地正则
    return
  }
  cfgDetecting.value = false
}

function goCredentials() {
  try {
    if (G && G.app && typeof G.app.nav === 'function') {
      G.app.nav('account', 'credentials')
      return
    }
  } catch (e) { /* ignore */ }
  window.location.hash = '#account-credentials'
}

function detectConfigItemsLocal() {
  if (cfgDetecting.value) return
  var nodes = flowEditing.value ? editNodes.value : viewNodes.value
  var ids = (nodes || [])
    .map(function (n) { return { id: n.id, skill_id: n.skill_id || 0, skill: n.skill || '' } })
    .filter(function (n) { return n.skill_id })
  if (!ids.length) {
    G.app.showToast(t('ai_detect_none'))
    return
  }
  cfgDetecting.value = true
  var found = {}
  var existing = {}
  ;(advFields.value || []).forEach(function (f) {
    if (f && f.name) existing[String(f.name).toUpperCase()] = true
  })
  var platformSkip = /^(PATH|HOME|USER|SHELL|PWD|LANG|TZ|TMPDIR|HTTP_PROXY|HTTPS_PROXY|NO_PROXY|REPO_[A-Z_]+|ISSUE_NUMBER|PR_NUMBER|ACCOUNT|AGENT_NAME|BOT_USERNAME|CODEOWNERS|WORK_BRANCH|HUAWEICLOUD_SDK_[A-Z]+|DEVOPS_[A-Z_]+|GRAPE_[A-Z_]+)$/
  function collect(text, agent) {
    if (!text) return
    var descMap = {}
    // 环境变量表：| `NAME` | 说明 | 用法 |
    var rowRe = /\|\s*`?([A-Z][A-Z0-9_]{2,})`?\s*\|\s*([^|\n]{2,80}?)\s*\|/g
    var rm
    while ((rm = rowRe.exec(text)) !== null) {
      var dn = rm[1]
      var dd = String(rm[2]).replace(/`/g, '').replace(/\*\*/g, '').trim()
      if (dn && dd && !descMap[dn]) descMap[dn] = dd
    }
    // 未命中的变量：用所在小节的标题作为说明（比空着强，且不编造内容）
    var sectionByLine = []
    var curSec = ''
    var sline = text.split('\n')
    for (var si = 0; si < sline.length; si++) {
      var hm = /^#{2,4}\s+(.+?)\s*$/.exec(sline[si])
      if (hm) curSec = hm[1].replace(/^#+\s*/, '').replace(/^[0-9.]+\s*/, '').trim()
      sectionByLine.push(curSec)
    }
    // 赋值行：取上方最近注释作说明
    var dlines = text.split('\n')
    for (var li = 0; li < dlines.length; li++) {
      var am = /^\s*(?:export\s+)?([A-Z][A-Z0-9_]{2,})=/.exec(dlines[li])
      if (!am || descMap[am[1]]) continue
      var secHint = sectionByLine[li] || ''
      for (var k = li - 1; k >= Math.max(0, li - 3); k--) {
        var cm = /^\s*#\s*(.+?)\s*$/.exec(dlines[k])
        if (cm && cm[1] && !/^(set|export|if|fi|then|else|done)$/.test(cm[1])) {
          descMap[am[1]] = cm[1].replace(/^#+\s*/, '').replace(/^[0-9.]+\s*/, '').slice(0, 60)
          break
        }
      }
      if (!descMap[am[1]] && secHint && !/^[#\s]/.test(secHint)) descMap[am[1]] = secHint.slice(0, 40)
    }
    var re = /\{\{\s*([A-Z][A-Z0-9_]{2,})\s*\}\}|\$\{([A-Z][A-Z0-9_]{2,})\}|\$([A-Z][A-Z0-9_]{2,})\b/g
    var m
    while ((m = re.exec(text)) !== null) {
      var name = m[1] || m[2] || m[3]
      if (!name || platformSkip.test(name)) continue
      if (existing[name.toUpperCase()] || found[name.toUpperCase()]) continue
      found[name.toUpperCase()] = { name: name, agent: agent, hint: descMap[name] || '' }
    }
    // 环境变量表 / 赋值行：| `NAME` | ... 或 NAME=...
    var lineRe = /(?:^|\n)\s*(?:\|\s*`?([A-Z][A-Z0-9_]{2,})`?\s*\||(?:export\s+)?([A-Z][A-Z0-9_]{2,})=)/g
    var lm
    while ((lm = lineRe.exec(text)) !== null) {
      var n2 = lm[1] || lm[2]
      if (!n2 || platformSkip.test(n2) || n2.indexOf('GRAPE_') === 0) continue
      if (existing[n2.toUpperCase()] || found[n2.toUpperCase()]) continue
      found[n2.toUpperCase()] = { name: n2, agent: agent, hint: descMap[n2] || '' }
    }
  }
  var jobs = ids.map(function (n) {
    return G.API.get('/skills/by-id/' + encodeURIComponent(n.skill_id))
      .then(function (d) { collect(d && d.content, n.id) })
      .catch(function () {})
  })
  Promise.all(jobs).then(function () {
    var list = Object.keys(found).map(function (k) { return found[k] })
    if (!list.length) {
      G.app.showToast(t('ai_detect_none'))
      return
    }
    list.forEach(function (it) {
      advFields.value.push({
        name: it.name,
        value: '',
        show: false,
        keepValue: false,
        preset: false,
        hint: it.hint || '',
        scope: it.agent ? [it.agent] : ['all'],
      })
    })
    G.app.showToast((t('ai_detect_done') || '已新增 %s 个配置项').replace('%s', String(list.length)))
  }).finally(function () {
    cfgDetecting.value = false
  })
}

function nameError(name) {
  if (!name) return ''
  const fn = G.window._cfNameError
  return fn ? fn(name) : ''
}
function computeIsSecret(name, isSecret) {
  const fn = G.window._cfComputeIsSecret
  return fn ? fn(name, isSecret) : !!isSecret
}
function collectFields(fields) {
  for (const f of fields) {
    if (f.preset) continue
    const err = nameError(f.name)
    if (err) return { error: err }
  }
  return {
    fields: fields
      .filter((f) => (f.name || '').trim())
      .map((f) => {
        const sec = computeIsSecret(f.name, f.show === false)
        const out = {
          name: f.name.trim(),
          value: (f.value || '').trim(),
          is_secret: sec,
          scope: f.scope && f.scope.length ? f.scope : ['all'],
          preset: !!f.preset,
        }
        // Issue #885: 已配置未改动的密钥 → 服务端保留旧值，不回传明文
        if (sec && f.keepValue) out.keep_value = true
        return out
      }),
  }
}
function onScopeToggle(f, sc) {
  // all 与具体 agent 互斥
  if (sc === 'all' && f.scope.includes('all')) {
    f.scope = ['all']
  } else if (sc !== 'all') {
    const i = f.scope.indexOf('all')
    if (i >= 0) f.scope.splice(i, 1)
  }
}
// Issue #885: 用户改动密钥输入框 → 取消 keep_value 占位语义
function phHint(f) {
  if (!f) return ''
  if (f.keepValue) return '********'
  var h = String(f.hint || '').trim()
  if (!h) h = f.name ? (f.name + ' ' + t('value_suffix')) : t('config_value')
  return h.indexOf(t('please_fill')) === 0 ? h : t('please_fill') + h
}
function onFieldInput(f) {
  f.keepValue = false
}
function openReveal(f) {
  revealDlg.field = f
  revealDlg.name = f.name
  revealDlg.password = ''
  revealDlg.error = ''
  revealDlg.busy = false
  revealDlg.open = true
}
function closeReveal() {
  revealDlg.open = false
  revealDlg.field = null
  revealDlg.password = ''
}
function submitReveal() {
  const f = revealDlg.field
  if (!f) return
  const sceneId = detail.value ? detail.value.id : ''
  if (!sceneId) {
    revealDlg.error = t('reveal_err_unsupported')
    return
  }
  revealDlg.busy = true
  revealDlg.error = ''
  API()
    .post(
      '/scenes/' +
        encodeURIComponent(sceneId) +
        '/advanced-options/reveal?repo=' +
        encodeURIComponent(dashOwner.value + '/' + dashName.value),
      { name: revealDlg.name, password: revealDlg.password }
    )
    .then(function (d) {
      f.value = (d && d.value) || ''
      f.show = true
      f.keepValue = false
      revealDlg.busy = false
      revealDlg.open = false
    })
    .catch(function (e) {
      revealDlg.busy = false
      const dd = (e && e.detail) || {}
      if (dd.need_set_password) {
        revealDlg.error = t('reveal_err_no_password')
        return
      }
      revealDlg.error = dd.message || dd.detail || (e && e.message) || t('reveal_err_failed')
    })
}
// 场景标签显示名
function ensureSceneTags(cb) {
  if (sceneTagsCache.value) {
    if (cb) cb()
    return
  }
  API()
    .get('/runtime/scene-tags')
    .then(function (d) {
      sceneTagsCache.value = d.scenes || []
      if (cb) cb()
    })
    .catch(function () {
      sceneTagsCache.value = []
      if (cb) cb()
    })
}
function engSceneDisplayName(name) {
  if (sceneTagsCache.value) {
    const s = sceneTagsCache.value.find((x) => x.name === name)
    if (s) return s.display_name
  }
  return name
}

// ═══ 引擎三态徽章（Issue #249 等价：如实呈现绑定状态） ═══
function engineBadgeState(engineIds, agentType) {
  const ids = engineIds || []
  if (!ids.length) return { total: 0, offline: 0 }
  const ae = agentEngines.value || {}
  if (!ae[agentType] || !ae[agentType].length) {
    // Issue #3396：SRE 特例已删——引擎行缺失与其它角色同口径（不额外判全离线）
    return { total: ids.length, offline: 0 }
  }
  const availMap = {}
  const availUidMap = {}
  ae[agentType].forEach((e) => {
    if (e.status === 'online' || e.status === 'recently_lost') {
      availMap[e.id] = true
      // Issue #1208：uid 形态节点传 uid 字符串进来也要按 engine_uid 匹配（否则 uid 恒判离线）
      if (e.engine_uid) availUidMap[String(e.engine_uid).toLowerCase()] = true
    }
  })
  const offline = ids.filter(
    (id) => !(availMap[id] || (typeof id === 'string' && availUidMap[String(id).toLowerCase()]))
  ).length
  return { total: ids.length, offline }
}
function engineBadgeHtml(node) {
  // ── Issue #1208：selector 标签模式徽章（空的 tags 数组=广播，不落回实例徽章）──
  const selTags = ((node && node.engine_selector) || {}).tags || []
  const selModeSaved = !!(node && node.engine_selector && Array.isArray(node.engine_selector.tags))
  const hasInstances =
    (((node && node.engine_runtime_uids) || []).length + ((node && node.engine_runtime_ids) || []).length) > 0
  if (selTags.length || (selModeSaved && !hasInstances)) {
    const agentType = node.tag || node.id
    const ae = agentEngines.value || {}
    // 兼容 map（按角色索引）与数组两种形态（dashboard agent_engines 是 map）
    const engs = Array.isArray(ae) ? ae : ae[agentType] || []
    let hit = 0
    let off = 0
    let miss = 0
    if (engs.length) {
      engSelectorPreview(engs, selTags, agentType).forEach(function (p) {
        if (p.hit) hit += 1
        else if (p.reason === 'offline' || p.reason === 'stale') off += 1
        else miss += 1
      })
    }
    // 后端同源（2026-11-12 用户裁定）：进页面从 /scenes/engine-selector-preview 权威加载，
    // 本地近似仅首帧兜底（role/capability 真值本地不可知）
    const key = agentType + '|' + selTags.slice().sort().join(',') + '|' + selHitRepo.value
    // 空 selector = 广播：后端 preview 对空 selector 返回空集合（语义上「不做约束」，
    // 由前端全命中处理）。拿它覆盖本地全量近似，会把徽章清成「广播 · 0 个引擎 · 0 在线」，
    // 与弹窗里看到的引擎数矛盾——广播只认本地全量近似，不读也不写后端缓存。
    const cached = selTags.length ? selHitCache[key] : null
    if (cached) {
      hit = cached.hit
      off = cached.off
      miss = cached.miss || miss
    } else if (selTags.length) {
      fetchSelHit(key, agentType, selTags.slice().sort())
    }
    const total = hit + off
    const txt = !selTags.length
      ? t('dv2.sum_broadcast', { total: total, hit: hit }) + (off ? t('dv2.sum_offline', { off: off }) : '')
      : total
        ? t('dv2.sum_tag_hit', { total: total, hit: hit }) + (off ? t('dv2.sum_offline', { off: off }) : '')
        : t('dv2.sum_zero')
    const labels = selTags.map(engSelectorTagLabel)
    const tip =
      (selTags.length ? '' : t('dv2.sum_broadcast_note')) +
      t('dv2.sum_hit_take', { hit: hit }) + (off ? t('dv2.sum_hit_off', { off: off }) : '') +
      (miss ? t('dv2.sum_hit_miss', { miss: miss }) : '') +
      (labels.length ? t('dv2.sum_labels') + labels.join('、') : '')
    // 2026-11-18 暗色修正：徽章配色改由 CSS 状态类承载（原先内联浅色背景在暗色下过亮）。
    // hit=命中(绿) / off=仅离线(琥珀) / zero=零命中(灰)；浅色与暗色各一套，见样式区。
    const state = hit ? 'hit' : off ? 'off' : 'zero'
    return `<span class="dbv-engbadge ${state}" data-selkey="${esc(key)}" title="${esc(tip)}">${esc(txt)}</span>`
  }
  const tag = node.tag || node.id
  // Issue #1208：uid 形态优先（D11 uid 输出后徽章按 uid 匹配），旧数据/uid 缺失回退 ids
  const uids = node.engine_runtime_uids || []
  const ids = uids.length ? uids : node.engine_runtime_ids || []
  const st = engineBadgeState(ids, tag)
  if (!st.total) {
    // Issue #3396：SRE 空绑定与其它角色同口径（广播模式），灰色"不支持广播"徽章已删
    return `<span class="dbv-engbadge green">${esc(t('dv2.broadcast_fb'))}</span>`
  }
  if (st.offline > 0) {
    const label =
      st.offline < st.total
        ? t('engine_offline_partial', { total: st.total, offline: st.offline })
        : t('engine_offline_all')
    return `<span class="dbv-engbadge red">${esc(label)}</span>`
  }
  return `<span class="dbv-engbadge blue">${esc(t('engine_count', { count: st.total }))}</span>`
}

// ═══ Issue #3508：引擎健康双指标（健康分 + 物理可达性）═══
// 徽章只区分在线/离线；这里按 engine-status 的结构化条目
// （{id, name, health_score, reachability, reason}）逐台展示双指标与可读原因。
function loadMachineHealth() {
  // Issue #3508：一次性拉全部引擎健康（候选换绑引擎也需要双指标标签）
  API()
    .get('/runtime/admin/machine-health')
    .then(function (d) {
      const m = {}
      ;((d && d.engines) || []).forEach(function (x) {
        if (x && x.runtime_id != null) m[x.runtime_id] = x
      })
      machineHealthMap.value = m
    })
    .catch(function () {
      // 降级：候选引擎无健康标签，不影响选引擎与保存
      machineHealthMap.value = {}
    })
}
function loadSceneEngineHealth(sceneId) {
  if (!sceneId || !dashOwner.value || !dashName.value) return
  sceneEngineHealth.value = { loading: true, error: '', data: sceneEngineHealth.value.data }
  API()
    .get(
      '/scenes/' +
        encodeURIComponent(sceneId) +
        '/engine-status?repo=' +
        encodeURIComponent(dashOwner.value + '/' + dashName.value)
    )
    .then(function (d) {
      if (d && d.degraded) {
        // 接口错误兜底：可读错误 + 可重试，不白屏
        sceneEngineHealth.value = {
          loading: false,
          error: d.error || t('engine_health_error'),
          data: null,
        }
        return
      }
      sceneEngineHealth.value = { loading: false, error: '', data: d }
    })
    .catch(function (e) {
      sceneEngineHealth.value = {
        loading: false,
        error:
          t('engine_health_error_prefix') +
          ((e && e.detail && e.detail.message) || (e && e.message) || t('retry_later')),
        data: null,
      }
    })
}
function retrySceneEngineHealth() {
  const sid = detail.value ? detail.value.id : ''
  if (sid) loadSceneEngineHealth(sid)
}
function engineHealthEntriesFor(node) {
  // Issue #955/#3508：与后端 node_agent_role 同口径——id 优先、tag 兜底
  const tag = node.id || node.tag
  const d = sceneEngineHealth.value.data
  if (!d || !d.engines) return []
  return d.engines.filter(function (e) {
    return e.node === tag
  })
}
// Issue #3508：原因码集合（后端 health_reason 结构化字段，不按中文文案反推）
const REASON_CODES = [
  'low_score',
  'consecutive_failures',
  'heartbeat_lost',
  'probe_failed',
  'heartbeat_expired',
]
// Issue #6501：引擎侧接活原因码（后端 dispatch_block_reason，与认领链同尺子）。
// 异常类用「拒派中」，容量/并发与执行器未就绪用「暂不可派」。
const DISPATCH_BLOCK_ANOMALY = ['low_score', 'consecutive_failures', 'heartbeat_lost']
const DISPATCH_BLOCK_UNAVAILABLE = ['health_unavailable', 'engine_missing']
const DISPATCH_BLOCK_EXECUTOR = ['executor_unverified']
const DISPATCH_BLOCK_CAPACITY = ['engine_saturated', 'provider_at_capacity', 'worker_saturated']
function dispatchBlockCategory(h) {
  if (!h || h.dispatch_blocked !== true) return ''
  const r = h.dispatch_block_reason || ''
  if (DISPATCH_BLOCK_EXECUTOR.indexOf(r) >= 0) return 'executor'
  if (DISPATCH_BLOCK_CAPACITY.indexOf(r) >= 0) return 'capacity'
  if (DISPATCH_BLOCK_UNAVAILABLE.indexOf(r) >= 0) return 'unavailable'
  if (DISPATCH_BLOCK_ANOMALY.indexOf(r) >= 0) return 'anomaly'
  return 'anomaly'
}
function dispatchBlockLabel(h) {
  const cat = dispatchBlockCategory(h)
  if (cat === 'executor') return t('engine_blocked_executor')
  if (cat === 'capacity') return t('engine_blocked_capacity')
  if (cat === 'unavailable') return t('engine_blocked_unavailable')
  return t('engine_blocked_anomaly')
}
function dispatchBlockDetailText(h) {
  const d = (h && h.dispatch_block_detail) || {}
  const r = (h && h.dispatch_block_reason) || ''
  if (r === 'engine_saturated')
    return t('engine_block_detail_concurrency', {
      active: d.active != null ? d.active : '-',
      max: d.max_concurrent != null ? d.max_concurrent : '-',
    })
  if (r === 'provider_at_capacity')
    return t('engine_block_detail_capacity', {
      active: d.active != null ? d.active : '-',
      max: d.max_sandboxes != null ? d.max_sandboxes : '-',
    })
  if (r === 'worker_saturated')
    return t('engine_block_detail_worker', {
      active: d.active != null ? d.active : '-',
      max: d.max_concurrent != null ? d.max_concurrent : '-',
    })
  if (r === 'heartbeat_lost') {
    const hb = d.heartbeat || {}
    return t('engine_block_detail_heartbeat', {
      age: hb.age_seconds != null ? hb.age_seconds : '-',
      timeout: hb.timeout_seconds != null ? hb.timeout_seconds : '-',
    })
  }
  if (r === 'low_score')
    return t('engine_block_detail_low_score', {
      score: d.health_score != null ? d.health_score : '-',
      threshold: d.threshold != null ? d.threshold : '-',
    })
  if (r === 'consecutive_failures')
    return t('engine_block_detail_consecutive', {
      count: d.consecutive_failures != null ? d.consecutive_failures : '-',
      threshold: d.threshold != null ? d.threshold : '-',
    })
  if (r === 'executor_unverified')
    return t('engine_block_detail_executor', { probe: d.probe_status || '-' })
  return ''
}
function engineReasonText(h) {
  // Issue #5208：优先展示后端同口径门槛差距文案（含实际值/阈值/gap），
  // 回退到结构化 reason_code 的本地词条。
  if (h && h.reason) return h.reason
  const code = h && h.health_reason
  return code ? t('engine_reason_' + code) : ''
}
// Issue #3508：健康分类单一函数（徽章/弹窗共用，避免两处重复判定）
function classifyEngineHealth(h) {
  if (!h) return { unreachable: false, lowScore: false, blocked: false, cls: 'green' }
  const unreachable = h.reachability === 'unreachable'
  const blocked = h.dispatch_blocked === true
  const lowScore =
    !unreachable &&
    h.reachability === 'reachable' &&
    (h.health_abnormal === true || REASON_CODES.indexOf(h.health_reason) >= 0)
  return {
    unreachable,
    lowScore,
    blocked,
    cls: unreachable ? 'red' : blocked || lowScore ? 'yellow' : 'green',
  }
}
const engineHealthMap = computed(function () {
  const m = {}
  const d = sceneEngineHealth.value.data
  if (d && d.engines) d.engines.forEach((e) => (m[e.id] = e))
  return m
})
// 候选引擎（含未绑定）：machine-health 提供健康分/异常原因，agent_engines 状态提供可达性
function candidateEngineHealth(e) {
  if (!e) return null
  const mh = machineHealthMap.value[e.id]
  if (!mh && e.health_score == null) return null
  const reachable = e.status === 'online' || e.status === 'recently_lost'
  const hr = (mh && mh.health_reason) || ''
  let reason = ''
  if (!reachable) reason = t('engine_unreachable_reason')
  else if (hr === 'low_score') reason = t('engine_low_score')
  else if (hr === 'consecutive_failures') reason = t('engine_consecutive_failures')
  else if (hr === 'heartbeat_lost') reason = t('engine_heartbeat_lost')
  else if (hr === 'probe_failed') reason = t('engine_probe_failed')
  else if (hr === 'heartbeat_expired') reason = t('engine_heartbeat_expired')
  else if (hr === 'engine_unhealthy') reason = t('engine_reason_engine_unhealthy')
  return {
    id: e.id,
    name: (mh && mh.engine_name) || '',
    health_score: mh && mh.health_score != null ? mh.health_score : e.health_score,
    health_abnormal: !!(mh && mh.health_abnormal),
    reachability: reachable ? 'reachable' : 'unreachable',
    reason: reason,
    dispatch_blocked: !!(mh && mh.dispatch_blocked),
    dispatch_block_reason: (mh && mh.dispatch_block_reason) || '',
    dispatch_block_detail: (mh && mh.dispatch_block_detail) || {},
  }
}
function engineHealthChipHtml(node) {
  const entries = engineHealthEntriesFor(node)
  if (!entries.length) return ''
  const chips = entries.map(function (e) {
    const c = classifyEngineHealth(e)
    const label = c.unreachable
      ? t('engine_unreachable')
      : c.blocked
        ? dispatchBlockLabel(e)
        : c.lowScore
          ? t('engine_low_score') + (e.health_score != null ? ' ' + t('engine_score', { score: e.health_score }) : '')
          : t('engine_ok') + (e.health_score != null ? ' ' + t('engine_score', { score: e.health_score }) : '')
    const _rt = engineReasonText(e)
    const _bd = c.blocked ? dispatchBlockDetailText(e) : ''
    const tip = esc((e.name || '') + (_rt ? ': ' + _rt : '') + (_bd ? ' · ' + _bd : ''))
    return `<span class="dbv-engbadge ${c.cls}" title="${tip}">${esc(e.name || '')} · ${esc(label)}</span>`
  })
  return `<div class="dbv-enghealth">${chips.join(' ')}</div>`
}
function engineModalHealthChip(e) {
  // 已绑定引擎优先用 engine-status 结构化数据；换绑候选回退 machine-health + 在线状态
  const h = engineHealthMap.value[e.id] || candidateEngineHealth(e)
  if (!h) return ''
  const c = classifyEngineHealth(h)
  const label = c.unreachable
    ? t('engine_unreachable')
    : c.blocked
      ? dispatchBlockLabel(h)
      : c.lowScore
        ? t('engine_low_score')
        : t('engine_ok')
  const _bd = c.blocked ? dispatchBlockDetailText(h) : ''
  const _tip = (engineReasonText(h) || '') + (_bd ? ' · ' + _bd : '')
  return `<span class="dbv-engbadge ${c.cls}" title="${esc(_tip)}">${esc(label)}${h.health_score != null ? ' ' + t('engine_score', { score: h.health_score }) : ''}</span>`
}

// ═══ 场景链（卡片上的技能链展示） ═══
function sceneChain(s) {
  const pipeline = scenePipelines.value[s.id] || {}
  return pipeline.nodes || []
}
// Loop 卡环图：研发三阶段与智能体的归位关系，未列入的节点由 loopExtraNodes 兜底展示
const LOOP_PHASES = [
  { key: 'understand', slot: 't', agents: ['vod', 'issue'] },
  { key: 'implement', slot: 'r', agents: ['coding'] },
  { key: 'verify', slot: 'l', agents: ['sre', 'qa'] },
]
let loopRingSeq = 0
function loopNodeTag(n) {
  return String((n && (n.tag || n.id)) || '').toLowerCase()
}
function loopExtraNodes(s) {
  const known = new Set(LOOP_PHASES.flatMap((p) => p.agents))
  return sceneChain(s).filter((n) => !known.has(loopNodeTag(n)))
}
// 弧段与三阶段同位：该阶段存在节点时按顺时针深→浅渐变点亮，否则画整段灰弧
function loopRingHtml(nodes) {
  const phases = LOOP_PHASES.map((p) => ({
    ...p,
    label: t('loop_phase_' + p.key),
    nodes: nodes.filter((n) => p.agents.includes(loopNodeTag(n))),
  }))
  const stages = phases
    .map((p) => {
      const tags = p.nodes
        .map((n) => `<span class="wb-lr-tag">${esc(nodeDisplayName(n))}</span>`)
        .join('')
      return (
        `<div class="wb-lr-stage ${p.slot}${p.nodes.length ? '' : ' off'}">` +
        `<div class="wb-lr-name">${esc(p.label)}</div>` +
        `<div class="wb-lr-skills">${tags}</div></div>`
      )
    })
    .join('')
  const ringUid = ++loopRingSeq
  const defs = RING_ARCS.map((g, i) => {
    const on = phases[i].nodes.length > 0
    return (
      `<linearGradient id="lp-ring-${ringUid}-${i}" gradientUnits="userSpaceOnUse" x1="${g.x1}" y1="${g.y1}" x2="${g.x2}" y2="${g.y2}">` +
      `<stop offset="0" stop-color="${on ? 'var(--loop-ring-on-1)' : 'var(--loop-ring-off-1)'}"/>` +
      `<stop offset="1" stop-color="${on ? 'var(--loop-ring-on-2)' : 'var(--loop-ring-off-2)'}"/></linearGradient>`
    )
  }).join('')
  const arcs = RING_ARCS.map(
    (g, i) => `<path d="${taperedArcPath(g.start)}" fill="url(#lp-ring-${ringUid}-${i})"/>`
  ).join('')
  return (
    `<div class="wb-lr">` +
    `<div class="wb-lr-gauge"><svg viewBox="0 0 132 132"><defs>${defs}</defs>${arcs}</svg>` +
    `<div class="wb-lr-center"><b>${esc(t('loop_kind_rd_name'))}</b><span>${esc(t('loop_kind_rd_tag'))}</span></div></div>${stages}</div>`
  )
}
// Issue #4041：场景中心列表卡「个人技能·所有者」徽标（与节点/详情卡同口径）
function sceneUserSkillBadge(s) {
  const nodes = sceneChain(s)
  const owners = []
  nodes.forEach(function (n) {
    if (n && n.is_user_skill) {
      const o = n.skill_owner || '-'
      if (owners.indexOf(o) < 0) owners.push(o)
    }
  })
  if (!owners.length) return ''
  return t('dv2.skill_user_badge', { owner: owners.join(', ') })
}
const sceneChainById = computed(() => {
  const out = {}
  scenes.value.forEach((s) => {
    out[s.id] = sceneChain(s)
  })
  return out
})
const loopStatById = computed(() => {
  const out = {}
  scenes.value.forEach((s) => {
    out[s.id] = loopStat(s)
  })
  return out
})
const loopRingHtmlById = computed(() => {
  const out = {}
  scenes.value.forEach((s) => {
    out[s.id] = loopRingHtml(sceneChainById.value[s.id] || [])
  })
  return out
})
const loopExtraNodesById = computed(() => {
  const out = {}
  scenes.value.forEach((s) => {
    out[s.id] = loopExtraNodes(s)
  })
  return out
})
const sceneUserSkillBadgeById = computed(() => {
  const out = {}
  scenes.value.forEach((s) => {
    out[s.id] = sceneUserSkillBadge(s)
  })
  return out
})
const sceneHasSoulById = computed(() => {
  const out = {}
  scenes.value.forEach((s) => {
    out[s.id] = sceneHasSoul(s)
  })
  return out
})
// Issue #6499：存量场景技能 scope 体检 + 一键修复（个人技能复制为仓库技能）。
function auditAndRepairSceneSkillScope() {
  if (!dashOwner.value || !dashName.value) {
    app().showToast(t('dv2.pick_repo_first'))
    return
  }
  const repo = encodeURIComponent(dashOwner.value + '/' + dashName.value)
  API()
    .get('/scenes/skill-scope-audit?repo=' + repo)
    .then(function (d) {
      const count = (d && d.total_conflicts) || 0
      if (!count) {
        app().showToast(t('dv2.skill_scope_audit_ok'))
        return null
      }
      if (!G.confirm(t('dv2.skill_scope_repair_confirm', { count: count }))) return null
      return API()
        .post('/scenes/skill-scope-repair?repo=' + repo + '&mode=copy', {})
        .then(function (r) {
          const fixed = (r && r.total_actions) || 0
          app().showToast(t('dv2.skill_scope_repair_done', { count: fixed }))
          G.window.location.reload()
        })
    })
    .catch(function (e) {
      app().showToast(
        t('dv2.skill_scope_audit_failed') +
          ((e && e.detail && e.detail.message) || (e && e.message) || '')
      )
    })
}
function chainTagLabel(n) {
  const tag = n.tag || n.id || ''
  return (AGENT_META[tag] || {}).label || tag
}
function chainTagStyle(n) {
  const tag = n.tag || n.id || ''
  const c = tagColors[tag] || '#B0B0B0'
  return { background: c + '1A', color: c }
}
const SOUL_MAX_LEN = 20000
function soulLen(node) {
  return node && typeof node.soul === 'string' ? node.soul.length : 0
}
function soulText(node) {
  return String((node && node.soul) || '').trim()
}
function nodeConfigured(node) {
  return !!(String((node && node.skill) || '').trim() || soulText(node))
}
function nodeSoulActive(node) {
  return !!soulText(node)
}
function nodeSoulTitle(node) {
  const firstLine = soulText(node).split(/\r?\n/)[0] || ''
  if (firstLine) return firstLine.length > 60 ? firstLine.slice(0, 60) + '…' : firstLine
  return String((node && node.soul_name) || '').trim() || t('soul_mode_soul')
}

// Issue #6525：节点卡技能位显示——soul 节点显示 Soul 标识（非默认技能名/空占位）。
function nodeSkillDisplay(node) {
  if (soulText(node) && !String((node && node.skill) || '').trim()) {
    return '✦ ' + t('soul_mode_soul')
  }
  return (node && (node.skill_display_name || node.skill)) || t('select_skill')
}

function nodeSkill(node) {
  const tag = node.tag || node.id
  // Issue #6525：soul-only 节点（skill 空、soul 非空）优先显示 Soul 标识——
  // 服务端回读的残留 skill_display_name / agents 默认技能名都不得覆盖它。
  if (soulText(node) && !String((node && node.skill) || '').trim()) {
    return '✦ ' + t('soul_mode_soul')
  }
  const explicit = node.skill_display_name || node.skill || ''
  if (explicit) return explicit
  const ag = agents.value.find((a) => a.agent_type === tag) || {}
  return ag.skill_display_name || ag.skill || ''
}

// ═══ #3355：场景节点插件标签（display_name 展示，缺失回落 name）═══
const pluginNameMap = ref({})

function nodePlugins(node) {
  return (node && node.plugins) || []
}

function pluginLabel(name) {
  return pluginNameMap.value[name] || name
}

function applyPluginNames(list) {
  const next = Object.assign({}, pluginNameMap.value)
  ;(list || []).forEach(function (p) {
    if (p && p.name && !next[p.name]) next[p.name] = p.display_name || p.name
  })
  pluginNameMap.value = next
}

// 中文名映射：installed 清单优先，市场列表补齐缺失（两级拉取互不阻塞）
// Issue #3395：flag=0（插件入口关闭）时短路——不发任何 /api/plugins 请求（QA 低危项收口）
function loadPluginNameMap() {
  if (!pluginsEnabled()) return
  API()
    .get('/plugins/installed')
    .then(function (d) {
      applyPluginNames((d && d.plugins) || [])
    })
    .catch(function () {})
    .then(function () {
      return API().get('/plugins?page=1&page_size=100')
    })
    .then(function (m) {
      applyPluginNames((m && m.plugins) || [])
    })
    .catch(function () {})
}

// ═══ host banner（托管自愈） ═══
// Issue #4241：hero 副标题的 webhook 标签按三态渲染——地址漂移/未建立时不能再显示「正常」
const webhookLabel = computed(() => {
  const st = (dashData.value || {}).webhook_state || ''
  if (st === 'stale') return t('dv2.hero_webhook_stale')
  if (st === 'absent') return t('dv2.hero_webhook_absent')
  return t('webhook_ok')
})
const hostBanner = computed(() => {
  const d = dashData.value || {}
  const hs = d.host_status || ''
  // Issue #6677：上游 401/403 的凭据结论只能靠重新绑定修复——「重检修复」不做上游校验，
  // 按钮必须触达补绑（与列表页同一入口）。凭据投影优先于 host_status：托管拓扑诊断
  // （webhook/bot）不会因为凭据失效而被改写，只看 host_status 会把失效藏起来。
  // 原因文案不用 host_error：后端 detail 是中文原文，英文界面会中西混排。
  const ph = d.push_credential_health || ''
  if (!hs && !ph) return null
  const err =
    d.host_error && (!G.I18N.getLang || G.I18N.getLang() !== 'en') ? '：' + d.host_error : ''
  const stage = d.host_step ? ' [' + d.host_step + ']' : ''
  if (ph === PUSH_HEALTH.EXPIRED || hs === CREDENTIAL_HOST_STATUS.EXPIRED)
    return {
      error: true,
      text: t('dv2.host_credential_expired'),
      btn: t('dv2.host_rebind'),
      action: 'rebind',
    }
  if (ph === PUSH_HEALTH.DENIED || hs === CREDENTIAL_HOST_STATUS.DENIED)
    return {
      error: true,
      text: t('dv2.host_credential_denied'),
      btn: t('dv2.host_rebind'),
      action: 'rebind',
    }
  // 凭据健康非失效（valid/unknown/临期提示）不是托管失败：没有 host_status 时不出 banner。
  if (!hs) return null
  if (hs === 'bot_missing')
    return {
      error: true,
      text: t('dv2.host_bot_missing') + stage,
      btn: t('dv2.host_recheck'),
    }
  if (hs === 'webhook_missing')
    return { error: true, text: t('dv2.host_webhook_missing') + err + stage, btn: t('dv2.host_recheck') }
  // Issue #4241：三态之一——webhook 注册地址与当前权威地址漂移，托管实际已失效
  if (hs === 'webhook_stale')
    return { error: true, text: t('dv2.host_webhook_stale') + err + stage, btn: t('dv2.host_recheck') }
  // Issue #5374：库内验签密钥与上游 hook 不一致。这里不拼 host_error——后端 detail 是
  // 中文原文，英文界面会中西混排；原因文案由 dv2.host_webhook_mismatch 承担。
  if (hs === 'webhook_mismatch')
    return { error: true, text: t('dv2.host_webhook_mismatch'), btn: t('dv2.host_recheck') }
  return { error: false, text: t('dv2.host_flow_incomplete') + err + stage, btn: t('dv2.host_recheck') }
})
function repairHost() {
  let owner = ''
  let name = ''
  try {
    const cr = currentRepo()
    if (cr) {
      owner = cr.owner
      name = cr.name
    }
  } catch (e) {
    /* ignore */
  }
  if (!owner || !name) return
  // 同名仓跨平台隔离：带上当前仓库的平台，避免修复到另一个平台的同名仓
  let _prov = ''
  try {
    _prov = providerFromRepoKey((currentRepo() || {}).repoKey || '')
  } catch (e) {
    /* ignore */
  }
  const _provQ = _prov ? '?provider=' + encodeURIComponent(_prov) : ''
  API()
    .post('/repos/' + owner + '/' + name + '/repair-host' + _provQ, {})
    .then(function (d) {
      if (d && d.status === 'ok') {
        app().showToast(t('dv2.host_fixed'))
        G.window.location.reload()
      } else {
        app().showToast((d && d.message) || t('dv2.host_fix_failed'))
      }
    })
    .catch(function (e) {
      app().showToast(t('dv2.host_fix_req_failed') + (e.detail?.message || e.message || t('dv2.unknown')))
    })
}

// Issue #6677：凭据失效/无权限的修复入口是「补绑」，不是 repair-host（后者只重查
// webhook/bot）。补绑表单只在项目列表里有一份——这里置深链标记后切过去，由列表
// 装载完成后按 repo_key 打开，避免第二份 token 表单与两套校验口径。
function rebindCredential() {
  let rk = ''
  try {
    rk = (currentRepo() || {}).repoKey || ''
  } catch (e) {
    /* ignore */
  }
  // Issue #6677：跨视图交接走 lib/repos-bind-handoff（sessionStorage，键名单源，CS5-16）
  stashReposBind(rk)
  try {
    if (G && G.app && typeof G.app.nav === 'function') {
      G.app.nav('repos')
      return
    }
  } catch (e) {
    /* ignore */
  }
  window.location.hash = '#repos'
}

// ═══ 主入口：renderDashboard(data) ═══
function renderDash(data) {
  dashData.value = data
  scenes.value = data._scenes || []
  // Issue #501：分页总数（老后端无 total 时回退当前页条数）与页码/检索词回填
  sceneTotal.value = typeof data._scenesTotal === 'number' ? data._scenesTotal : scenes.value.length
  // 作用域回填：个人过滤响应的 total 即个人条数；「全部」条数由后端在同一响应里
  // 对称 COUNT 带回（_scenesAllTotal）。切作用域会整视图重挂，组件 ref 不跨重挂存活。
  const _scopeOwner = (G.window._sceneListOwner || '').trim()
  sceneScope.value = _scopeOwner ? 'mine' : 'all'
  if (_scopeOwner) {
    sceneMineTotal.value = sceneTotal.value
    if (typeof data._scenesAllTotal === 'number') sceneAllTotal.value = data._scenesAllTotal
  } else {
    sceneAllTotal.value = sceneTotal.value
    sceneMineTotal.value =
      typeof data._scenesMineTotal === 'number' ? data._scenesMineTotal : null
  }
  scenePage.value = G.window._sceneListPage || 1
  sceneQuery.value = G.window._sceneListQ || ''
  role.value = data.role || 'Member'
  metrics.value = data.metrics || {}
  const [owner, name] = resolveOwnerName(data)
  dashOwner.value = owner
  dashName.value = name
  loadVcsRole(owner, name)
  // 同步 window 全局（app.js 编辑守卫引用 _dashboardEditing）
  G.window._dashboardData = data
  G.window._dashOwner = owner
  G.window._dashName = name
  mode.value = 'list'
  loaded.value = true
  loadError.value = ''
  // Issue #f5c6b25b9：进仓库后无引擎 → 引导添加设备（app.js 时序链）
  try {
    if (app()._checkEngineBanner) app()._checkEngineBanner()
  } catch (e) {
    /* ignore */
  }
  // 卡片技能链：app.js 的 with-pipeline 单一来源已带 _pipelines（Issue #501 A 方案），
  // 缺失时才回退单独拉取，避免同表数据双请求
  if (data._pipelines) scenePipelines.value = data._pipelines
  else loadScenePipelines(owner, name)
  loadLoopStats(owner, name)
  // Issue #407: 创建模式自动恢复
  const autoEdit = getDashEditMode()
  if (autoEdit && autoEdit.mode === 'create' && owner && name) {
    clearDashEditMode()
    enterCreateMode()
  }
}
function loadScenePipelines(owner, name) {
  if (!owner || !name) return
  API()
    .get('/scenes/with-pipeline?repo=' + encodeURIComponent(owner + '/' + name))
    .then(function (d) {
      const m = {}
      ;(d.scenes || []).forEach(function (s) {
        m[s.id] = s.pipeline || {}
      })
      scenePipelines.value = m
    })
    .catch(function () {
      scenePipelines.value = {}
    })
}
// 取全量列表而非分页 total：分页 total 计入 PR 订阅伪卡片，只有全量返回的是真实需求；闭环口径为 status=completed。
function loadLoopStats(owner, name) {
  const req = ++loopStatsReq
  loopStats.value = {}
  if (!owner || !name) return
  API()
    .get('/issues/' + encodeURIComponent(owner) + '/' + encodeURIComponent(name) + '?per_page=0')
    .then(function (d) {
      if (req !== loopStatsReq) return
      const acc = {}
      ;(d.issues || []).forEach(function (it) {
        const sid = it.scene_id
        if (!sid) return
        const row = acc[sid] || (acc[sid] = { total: 0, closed: 0 })
        row.total += 1
        if (it.status === 'completed') row.closed += 1
      })
      const out = {}
      Object.keys(acc).forEach(function (sid) {
        const row = acc[sid]
        out[sid] = { total: row.total, rate: Math.round((row.closed / row.total) * 100) }
      })
      loopStats.value = out
    })
    .catch(function () {
      if (req === loopStatsReq) loopStats.value = {}
    })
}
function loopStat(s) {
  return (s && loopStats.value[s.id]) || null
}

// ═══ Issue #407: 草稿持久化（1小时过期） ═══
function draftKey(owner, name, mode, sceneId) {
  return 'dashDraft_' + owner + '/' + name + '_' + mode + (sceneId ? '_' + sceneId : '')
}
function saveDashDraft(owner, name, mode, sceneId, data) {
  try {
    if (data && typeof data === 'object' && data.ts === undefined) data.ts = Date.now()
    G.sessionStorage.setItem(draftKey(owner, name, mode, sceneId), JSON.stringify(data))
  } catch (e) {
    /* ignore */
  }
}
function restoreDashDraft(owner, name, mode, sceneId) {
  try {
    const raw = G.sessionStorage.getItem(draftKey(owner, name, mode, sceneId))
    if (!raw) return null
    const o = JSON.parse(raw)
    if (!o || typeof o !== 'object') {
      G.sessionStorage.removeItem(draftKey(owner, name, mode, sceneId))
      return null
    }
    if (o.ts && Date.now() - o.ts > 3600000) {
      G.sessionStorage.removeItem(draftKey(owner, name, mode, sceneId))
      return null
    }
    return o
  } catch (e) {
    return null
  }
}
function clearDashDraft(owner, name, mode, sceneId) {
  try {
    G.sessionStorage.removeItem(draftKey(owner, name, mode, sceneId))
  } catch (e) {
    /* ignore */
  }
}
function saveDashEditMode(mode, sceneId) {
  try {
    G.sessionStorage.setItem(
      'dashEditMode',
      JSON.stringify({ mode: mode, sceneId: sceneId || null, ts: Date.now() })
    )
  } catch (e) {
    /* ignore */
  }
}
function getDashEditMode() {
  try {
    const raw = G.sessionStorage.getItem('dashEditMode')
    if (!raw) return null
    const o = JSON.parse(raw)
    if (o.ts && Date.now() - o.ts > 3600000) {
      G.sessionStorage.removeItem('dashEditMode')
      return null
    }
    return o
  } catch (e) {
    return null
  }
}
function clearDashEditMode() {
  try {
    G.sessionStorage.removeItem('dashEditMode')
  } catch (e) {
    /* ignore */
  }
}
// 节点精简序列化（草稿用；#3355：携带 plugins 防草稿恢复丢插件）
function serializeNodes(nodes) {
  return nodes.map(function (n) {
    return {
      id: n.id,
      tag: n.tag,
      skill: n.skill,
      skill_id: n.skill_id || 0,
      soul: n.soul || '',
      soul_name: n.soul_name || '',
      skill_display_name: n.skill_display_name,
      is_user_skill: !!n.is_user_skill,
      skill_owner: n.skill_owner || '',
      mode: n.mode,
      next: n.next,
      handoff: n.handoff,
      skip: n.skip,
      enabled: n.enabled,
      engine_runtime_ids: n.engine_runtime_ids,
      plugins: n.plugins || [],
      plugin_pending: n.plugin_pending || [],
      plugin_user_confirmed: n.plugin_user_confirmed || [],
      // Issue #1208：草稿全量透传三模式字段（uids/selector），引擎选择确认后 F5 不丢
      engine_runtime_uids: n.engine_runtime_uids || [],
      engine_selector: n.engine_selector || {},
      engine_priorities: n.engine_priorities || {},
      display_name: n.display_name || '',
      duty: n.duty || '',
    }
  })
}
function applyDraftNodes(draft) {
  if (!draft || !draft.nodes) return false
  editNodes.value.forEach(function (en) {
    const dn = draft.nodes.find(function (n) {
      return n.id === en.id
    })
    if (dn) {
      en.enabled = dn.enabled
      en.skill = dn.skill || ''
      en.skill_id = dn.skill_id || 0
      en.soul = dn.soul || ''
      en.soul_name = dn.soul_name || ''
      en.skill_display_name = dn.skill_display_name || ''
      en.is_user_skill = !!dn.is_user_skill
      en.skill_owner = dn.skill_owner || ''
      en.engine_runtime_ids = dn.engine_runtime_ids || []
      en.plugins = dn.plugins || []
      en.plugin_pending = dn.plugin_pending || []
      en.plugin_user_confirmed = dn.plugin_user_confirmed || []
      en.engine_runtime_uids = dn.engine_runtime_uids || []
      en.engine_selector = dn.engine_selector || {}
      en.engine_priorities = dn.engine_priorities || {}
      en.display_name = dn.display_name || ''
      en.duty = dn.duty || ''
    }
  })
  return true
}
function saveEditDraft(sceneId) {
  saveDashDraft(dashOwner.value, dashName.value, 'edit', sceneId, {
    nodes: serializeNodes(editNodes.value),
  })
}
function saveCreateDraft() {
  saveDashDraft(dashOwner.value, dashName.value, 'create', null, {
    sceneName: createName.value,
    sceneDesc: createDesc.value,
    icon: createIcon.value,
    nodes: serializeNodes(editNodes.value),
    prSubEnabled: createPrSub.value,
  })
}

// ═══ 创建模式 ═══
function enterCreateMode() {
  const data = dashData.value || {}
  const [owner, name] = resolveOwnerName(data)
  dashOwner.value = owner
  dashName.value = name
  agents.value = data.agents || []
  agentEngines.value = data.agent_engines || {}
  // 默认全部启用，skill 为空
  editNodes.value = ALL_AGENTS.map((at) => ({
    id: at,
    tag: at,
    // 2026-12-28 用户拍板：新建场景节点默认显示角色名（vod→Aligner），用户可改
    display_name: toRole(at).charAt(0).toUpperCase() + toRole(at).slice(1),
    duty: '',
    skill: '',
    skill_id: 0,
    soul: '',
    soul_name: '',
    skill_display_name: '',
    is_user_skill: false,
    skill_owner: '',
    mode: 'emit',
    next: 'done',
    handoff: 'a2a',
    skip: [],
    enabled: true,
    engine_runtime_ids: [],
    engine_runtime_uids: [],
    engine_selector: {},
    engine_priorities: {},
  }))
  createName.value = ''
  createDesc.value = ''
  createIcon.value = '📦'
  createPrSub.value = false
  iconPickerOpen.value = false
  flowEditing.value = false
  mode.value = 'create'
  G.window._dashboardEditing = true
  saveDashEditMode('create')
  // Issue #407: 恢复草稿
  const draft = restoreDashDraft(owner, name, 'create')
  if (draft) {
    if (draft.sceneName) createName.value = draft.sceneName
    if (draft.sceneDesc) createDesc.value = draft.sceneDesc
    if (draft.icon) createIcon.value = draft.icon
    if (draft.prSubEnabled) createPrSub.value = true
    applyDraftNodes(draft)
  }
  // Issue #307/#3943: 加载当前用户可操作的全部仓库（含未托管）
  linkedRepoOptionsReady.value = false
  API()
    .get('/repos/member')
    .then(function (d) {
      linkedRepoOptions.value = (d && d.repos) || []
      linkedRepoOptionsReady.value = true
    })
    .catch(function () {
      linkedRepoOptions.value = []
    })
  // 分支列表
  loadBranches(owner, name)
  // 高级选项默认
  advFields.value = []
  linkedRepos.value = []
  advWorkBranch.value = 'main'
  // Issue #5137：新建分支面板/草稿/搜索词不能跨页面残留（场景详情 ↔ 新建场景共用一份状态，
  // 不重置会让另一处一进来就是展开态，看着像「新建分支常驻开启」）。
  resetNewBranchState()
}
function resetNewBranchState() {
  newBranchOpen.value = false
  newBranchName.value = ''
  newBranchRef.value = 'main'
}
function validateSoulNodes(nodes) {
  ;(nodes || []).forEach(function (n) {
    if (typeof n.soul === 'string') n.soul = n.soul.trim()
    if (typeof n.soul_name === 'string') n.soul_name = n.soul_name.trim()
  })
  const over = (nodes || []).filter(function (n) {
    return n.enabled && soulLen(n) > SOUL_MAX_LEN
  })
  if (over.length) {
    const name = agentLabel(over[0].id)
    return t('soul_too_long_warning', { agent: name, len: soulLen(over[0]), max: SOUL_MAX_LEN })
  }
  const empty = (nodes || []).filter(function (n) {
    return n.enabled && !nodeConfigured(n)
  })
  if (empty.length) {
    const names = empty.map(function (n) { return agentLabel(n.id) }).join('、')
    return t('skill_or_soul_empty_warning', { agents: names })
  }
  return ''
}
function exitCreateMode() {
  G.window._dashboardEditing = false
  clearDashEditMode()
  clearDashDraft(dashOwner.value, dashName.value, 'create')
  app().nav('dash')
}
const createCrumbs = computed(function () {
  return [
    { label: 'Loop', onClick: exitCreateMode },
    { label: t('add_scene') },
  ]
})
const detailCrumbs = computed(function () {
  return [
    { label: 'Loop', onClick: function () { app().nav('dash') } },
    { label: t('loop_detail') },
  ]
})
function saveCreateScene() {
  if (!createName.value.trim()) {
    app().showToast(t('please_input_scene_name'))
    return
  }
  // Issue #5999：保存前 trim；启用节点必须 skill 或 Soul 至少其一
  const soulErr = validateSoulNodes(editNodes.value)
  if (soulErr) {
    app().showToast(soulErr)
    return
  }
  const nodesPayload = buildNodesPayload(editNodes.value)
  // 高级选项先本地校验，避免场景创建成功后因配置项非法而留下孤儿场景。
  const wb = advWorkBranch.value || 'main'
  const cf = collectFields(advFields.value)
  if (cf.error) {
    app().showToast(cf.error)
    return
  }
  const lr = collectLinkedRepos()
  const createPayload = sceneCreatePayload({
    name: createName.value.trim(),
    description: createDesc.value.trim(),
    nodes: nodesPayload,
    icon: createIcon.value,
    prSubscriptionEnabled: createPrSub.value,
    // Issue #5083：linked_repos 随 create 一并落库（create 路径已做权限/上限校验），
    // 避免「场景已建、关联仓库丢失」；首个创建请求即携带，重试不会产生重复场景。
    linkedRepos: lr,
  })
  API()
    .post('/scenes?repo=' + encodeURIComponent(dashOwner.value + '/' + dashName.value), createPayload)
    .then(function (r) {
      G.window._dashboardEditing = false
      clearDashEditMode()
      clearDashDraft(dashOwner.value, dashName.value, 'create')
      // 关联仓库已随 create 写入，这里补工作分支/自定义字段。仍全量携带
      // linked_repos，因为 advanced-options 是整体覆盖语义。
      const advPromise =
        wb || cf.fields.length
          ? API().put(
              '/scenes/' +
                encodeURIComponent(r.scene_id) +
                '/advanced-options?repo=' +
                encodeURIComponent(dashOwner.value + '/' + dashName.value),
              { work_branch: wb, custom_fields: cf.fields, linked_repos: lr }
            )
          : Promise.resolve()
      advPromise
        .then(function () {
          const done = sceneCreateDoneTarget(r.scene_id, true)
          app().showToast(t('scene_created'))
          app().nav(done.view, done.sceneId || undefined)
        })
        .catch(function (e) {
          // 场景已经创建成功：高级选项失败时跳转到已创建场景，禁止停留在新建页
          // 重试再 POST 生成重复/孤儿场景。linked_repos 已随 create 落库，不会丢失。
          app().showToast(t('save_failed', { msg: e?.detail?.message || e?.message || '' }))
          const done = sceneCreateDoneTarget(r.scene_id, false)
          app().nav(done.view, done.sceneId)
        })
    })
    .catch((e) => {
      // Issue #1564：技能 scope 冲突 → 按后端 400 violations[] 对节点标红，就地修正
      const viols = (e && e.detail && e.detail.violations) || []
      if (viols.length) {
        resetScopeViolations(viols)
        app().showToast(
          (e.detail && e.detail.message) ||
            t('skill_scope_mismatch') ||
            t('dv2.skill_scope_fix')
        )
        return
      }
      app().showToast(t('save_failed', { msg: e.detail?.message || e.message }))
    })
}
// Issue #1564：violations[] → 节点索引（node_id 优先，回退 node_tag）
const scopeViolations = reactive({})
function resetScopeViolations(list) {
  Object.keys(scopeViolations).forEach(function (k) {
    delete scopeViolations[k]
  })
  ;(list || []).forEach(function (v) {
    const k = (v && (v.node_id || v.node_tag)) || ''
    if (k) scopeViolations[k] = v
  })
}
// Issue #6525：Soul 编辑入口收敛进技能选择弹窗（弹窗内容区原地切换，UI 单选语义）
function enterSoulMode() {
  skillPanel.mode = 'soul'
  // 自动聚焦并给足初始高度（可继续向下拖高）
  nextTick(function () {
    const el = document.querySelector('.skm-soul-input--grow')
    if (el) {
      el.focus()
      el.style.height = Math.max(240, Math.min(560, 26 * (String(skillPanel.soulDraft || '').split('\n').length + 5))) + 'px'
    }
  })
}
function openSoulModal(agentType) {
  openSkillModal(agentType, 'soul')
}
function confirmSoulPick() {
  const node = editNodes.value.find((n) => n.id === skillPanel.agentType)
  if (!node) {
    skillPanel.open = false
    return
  }
  const text = String(skillPanel.soulDraft || '').trim()
  if (text.length > SOUL_MAX_LEN) {
    app().showToast(t('soul_too_long'))
    return
  }
  node.soul = text
  // UI 单选：选 Soul 即清技能；空文本确定等同解绑
  node.skill = ''
  node.skill_id = 0
  node.skill_display_name = ''
  node.is_user_skill = false
  node.skill_owner = ''
  if (scopeViolations[node.id || '']) delete scopeViolations[node.id]
  skillPanel.open = false
  if (mode.value === 'create') saveCreateDraft()
  else if (flowEditing.value) saveEditDraft(detail.value ? detail.value.id : '')
}
function scopeViolationOf(node) {
  if (!node) return null
  return scopeViolations[node.id || ''] || scopeViolations[node.tag || ''] || null
}
function scopeViolationHint(v) {
  if (!v) return ''
  const skill = v.skill || ''
  const actual = v.actual_scope || ''
  const expected = v.expected_scope || 'repo'
  return (
    t('skill_scope_mismatch') +
    '：' +
    skill +
    '（' +
    actual +
    ' → ' +
    expected +
    '）'
  )
}
function buildNodesPayload(nodes) {
  return nodes
    .filter((n) => n.enabled && nodeConfigured(n))
    .map(function (n, i, arr) {
      const row = {
        id: n.id,
        tag: n.tag,
        skill: String(n.skill || '').trim(),
        skill_id: n.skill_id || 0,
        soul: soulText(n),
        soul_name: String(n.soul_name || '').trim(),
        mode: n.mode || 'emit',
        next: i < arr.length - 1 ? arr[i + 1].id : 'done',
        handoff: i < arr.length - 1 ? 'a2a' : 'complete',
        skip: n.skip || [],
        enabled: true,
        plugins: n.plugins || [],
        plugin_pending: n.plugin_pending || [],
        plugin_user_confirmed: n.plugin_user_confirmed || [],
        // uids 与 selector 互斥随 node 全量透传；已绑 ids 且全部有 uid 时按 D11 输出 uids 清 ids
        engine_runtime_ids: (n.engine_runtime_uids || []).length ? [] : (n.engine_runtime_ids || []),
        engine_runtime_uids: n.engine_runtime_uids || [],
        engine_selector: n.engine_selector || {},
        engine_priorities: n.engine_priorities || {},
      }
      const dn = String(n.display_name || '').trim()
      const duty = String(n.duty || '').trim()
      if (dn) row.display_name = dn
      if (duty) row.duty = duty
      return row
    })
}
function collectLinkedRepos() {
  return linkedRepos.value
    .filter((lr) => lr.repoKey)
    .map((lr) => ({ repo_key: lr.repoKey, branch: lr.branch || 'main' }))
}
function loadBranches(owner, name) {
  if (!owner || !name) return
  branchesLoading.value = true
  branchesError.value = ''
  API()
    .get('/scenes/branches/' + owner + '/' + name + branchQS(owner, name))
    .then(function (b) {
      branches.value = (b && b.branches) || []
    })
    .catch(function () {
      branches.value = []
      branchesError.value = 'load_failed'
    })
    .then(function () {
      branchesLoading.value = false
    })
}
function retryBranches() {
  const [owner, name] = resolveOwnerName(dashData.value || {})
  loadBranches(dashOwner.value || owner, dashName.value || name)
}
function createNewBranch() {
  if (!newBranchName.value.trim()) {
    app().showToast(t('branch_name_empty'))
    return
  }
  if (!newBranchRef.value) {
    app().showToast(t('branch_ref_required'))
    return
  }
  API()
    .post(
      '/scenes/branches/' +
        dashOwner.value +
        '/' +
        dashName.value +
        branchQS(dashOwner.value, dashName.value),
      {
        branch_name: newBranchName.value.trim(),
        refs: newBranchRef.value,
      }
    )
    .then(function () {
      app().showToast(t('branch_created'))
      return API().get(
        '/scenes/branches/' +
          dashOwner.value +
          '/' +
          dashName.value +
          branchQS(dashOwner.value, dashName.value)
      )
    })
    .then(function (b) {
      branches.value = (b && b.branches) || []
      advWorkBranch.value = newBranchName.value.trim()
      newBranchName.value = ''
      newBranchOpen.value = false
    })
    .catch(function (e) {
      app().showToast(e.detail?.message || e.message || t('create_failed'))
    })
}
function addLinkedRepo() {
  linkedRepos.value.push({ repoKey: '', branch: '', branches: [] })
}
function loadLinkedBranches(i) {
  const lr = linkedRepos.value[i]
  if (!lr || !lr.repoKey) return
  const opt = findLinkedRepoOption(lr.repoKey, linkedRepoOptions.value)
  // Issue #3943: 历史裸键统一规范化为带平台前缀的 repo_key，分支接口才能解析平台
  const repoKey = normalizeLinkedRepoKey(lr.repoKey, linkedRepoOptions.value)
  const parts = stripRepoPrefixShared(repoKey).split('/')
  if (parts.length < 2) return
  // qs 来自 /repos/member 选项；选项未就绪（历史裸键未规范化）时用 branchQS
  // 兜底同仓同名跨平台的 repo_key，避免分支请求丢失平台上下文。
  const qs = repoKeyQS(repoKey) || branchQS(parts[0], parts[1])
  // 只有「选项已就绪且确认未托管」才降级 main 并提示；选项缺失/未就绪时静默，
  // 避免 /repos/member 失败时把已托管仓库误降级为未托管。降级决策收敛在纯函数内，
  // 便于行为级测试覆盖分支降级（Issue #5083 Acceptance 6）。
  API()
    .get(
      '/scenes/branches/' +
        encodeURIComponent(parts[0]) +
        '/' +
        encodeURIComponent(parts[1]) +
        qs
    )
    .then(function (b) {
      lr.branches = (b && b.branches) || []
    })
    .catch(function () {
      const fb = linkedRepoBranchFallback(linkedRepoOptionsReady.value, opt)
      lr.branches = fb.branches
      if (fb.fallbackBranch && !lr.branch) lr.branch = fb.fallbackBranch
      if (fb.toastKey) app().showToast(t(fb.toastKey))
    })
}

// ═══ 编辑操作（创建/编辑共用） ═══
function toggleAgent(agentType) {
  const node = editNodes.value.find((n) => n.id === agentType)
  if (!node) return
  node.enabled = !node.enabled
  // Issue #406：禁用时 skill/display 同清；#3355 复审：plugins 绑定保留——
  // 禁用态会写入草稿/载荷，清空后重启用将永久丢失插件绑定（Spec 未要求清插件）
  if (!node.enabled) {
    node.skill = ''
    node.skill_id = 0
    node.skill_display_name = ''
    node.engine_runtime_ids = []
    node.engine_runtime_uids = []
    node.engine_selector = {}
    // Issue #3564：禁用时同清孤儿优先级，防启用后未重开引擎弹窗带旧键保存触发 strict 400
    node.engine_priorities = {}
    // 停掉 VOD 时解除它给 SRE 打的「技能已内置」锁，避免 SRE 被永久留在关闭态
    if (toRole(node.tag || node.id) === 'aligner') {
      const sreNode = editNodes.value.find((n) => toRole(n.tag || n.id) === 'releaser')
      if (sreNode) sreNode.lockedByVodSkill = false
    }
  }
  if (mode.value === 'create') saveCreateDraft()
  else if (flowEditing.value) saveEditDraft(detail.value ? detail.value.id : '')
}

// ═══ 技能选择弹窗（Issue #292 分组+搜索） ═══
// 2026-11-18：由「跟随点击定位的浮层下拉」改为与引擎选择同构的居中弹窗（用户口径），
// 交互也随之对齐：点选只改高亮，确定才落库。
function openSkillModal(agentType, initialMode) {
  skillPanel.agentType = agentType
  const node = editNodes.value.find((n) => n.id === agentType)
  // Issue #6525 AC2：soul-only 节点默认入口（无显式 initialMode）重开即落 Soul 编辑态。
  const _soulOnly = !!(node && String(node.soul || '').trim() && !String(node.skill || '').trim())
  skillPanel.mode = initialMode === 'soul' || (!initialMode && _soulOnly) ? 'soul' : 'skills'
  skillPanel.soulDraft = node ? String(node.soul || '') : ''
  skillPanel.current = node ? node.skill || '' : ''
  // Issue #979/#2324-followup：节点自带 skill_id 是用户实际选中的档位，回显优先用它
  skillPanel.currentId = node ? node.skill_id || 0 : 0
  skillPanel.currentKey = ''
  skillPanel.q = ''
  skillPanel.scopeFilter = 'all'
  skillPanel.previewLoading = false
  skillPanel.previewError = ''
  skillPanel.previewDetail = null
  skillPreviewLoader.reset()
  skillPanel.skills = []
  skillPanel.open = true
  // 加载技能
  const repo = currentRepo()
  const repoParam =
    '?page_size=100' + (repo && repo.fullName ? '&repo=' + encodeURIComponent(repo.fullName) : '')
  API()
    .get('/scenes/skills/' + agentType + repoParam)
    .then(function (r) {
      skillPanel.skills = r.skills || []
      // Issue #978：缓存唯一键 → {name, display}；同名计数用于旧裸名回显兜底
      const cache = (skillPickCache[agentType] = {})
      const counts = {}
      skillPanel.skills.forEach(function (s) {
        cache[skillKeyOf(s)] = {
          name: s.skill_name,
          id: s.skill_id || 0,
          display: s.display_name || s.skill_name,
          scope: s.scope || 'official',
          owner: s.owner_id || '',
        }
        counts[s.skill_name] = (counts[s.skill_name] || 0) + 1
      })
      skillPanel.nameCounts = counts
      // 回显顺序：节点 skill_id 精确命中 → 同名唯一才用名字；三档同名且无 id 不勾选
      let picked = null
      if (skillPanel.currentId) {
        picked =
          skillPanel.skills.filter(function (s) {
            return Number(s.skill_id) === Number(skillPanel.currentId)
          })[0] || null
      }
      if (!picked) {
        const hits = skillPanel.skills.filter(function (s) {
          return s.skill_name === (skillPanel.current || '')
        })
        picked = hits.length === 1 ? hits[0] : null
      }
      skillPanel.currentKey = picked ? skillKeyOf(picked) : ''
      if (picked) loadSkillPreview(picked)
    })
    .catch(function () {
      skillPanel.skills = []
      app().showToast(t('skill_load_failed') || '技能列表加载失败')
    })
}
const activePreviewSkill = computed(() => {
  if (!skillPanel.skills.length) return null
  if (skillPanel.currentKey) {
    const exact = skillPanel.skills.find((s) => skillKeyOf(s) === skillPanel.currentKey)
    if (exact) return exact
  }
  if (skillPanel.current) {
    const hits = skillPanel.skills.filter((s) => s.skill_name === skillPanel.current)
    if (hits.length === 1) return hits[0]
  }
  return null
})
function loadSkillPreview(skill) {
  const repo = currentRepo()
  const repoName = repo && repo.fullName ? repo.fullName : ''
  return skillPreviewLoader.load(skill, repoName, {
    onState({ loading, detail, errorKey }) {
      skillPanel.previewLoading = loading
      skillPanel.previewDetail = detail
      skillPanel.previewError = errorKey ? t(errorKey) : ''
    },
  })
}
const skillPickerView = computed(() =>
  buildSkillPickerView(skillPanel.skills, skillPanel.q, skillPanel.scopeFilter)
)
const skillScopeTabs = computed(() => {
  const counts = skillPickerView.value.counts
  return [
    { key: 'all', label: t('dv2.skill_scope_all'), count: counts.all },
    { key: 'official', label: t('dv2.skill_scope_official_short'), count: counts.official },
    { key: 'repo', label: t('dv2.skill_scope_repo_short'), count: counts.repo },
    { key: 'user', label: t('dv2.skill_scope_user_short'), count: counts.user },
  ]
})
const skillFilteredCount = computed(() => skillPickerView.value.filteredCount)
const skillGroups = computed(() => {
  const labels = {
    official: t('dv2.skill_official'),
    repo: t('dv2.skill_repo'),
    user: t('dv2.skill_user'),
  }
  return skillPickerView.value.groups.map((g) => ({
    key: g.key,
    label: labels[g.key] || g.key,
    items: g.items,
  }))
})
// Issue #406：VOD 选「开发者声音分析（CLI 版）」这类技能时，SRE 能力已内置 →
// 自动关闭 SRE 节点，避免 VOD 场景误配 SRE 引擎。
const VOD_SKILL_LOCKS_SRE = /开发者声音分析|sound[-_ ]?analysis.*cli|cli.*sound[-_ ]?analysis/i
function applySreLockForVodSkill(node, skillName) {
  const tag = node && (node.tag || node.id)
  if (toRole(tag) !== 'aligner') return
  const sre = editNodes.value.find(function (n) {
    return toRole(n.tag || n.id) === 'releaser'
  })
  if (!sre) return
  const lock = VOD_SKILL_LOCKS_SRE.test(skillName || '')
  if (lock && sre.enabled !== false) {
    sre.enabled = false
    sre.lockedByVodSkill = true
    app().showToast(t('sre_locked_by_vod_skill'))
  } else if (!lock && sre.lockedByVodSkill) {
    sre.enabled = true
    sre.lockedByVodSkill = false
  }
}
function pickSkill(skillName, skillKey) {
  const node = editNodes.value.find((n) => n.id === skillPanel.agentType)
  if (node) {
    node.skill = skillName || ''
    // 清空时同步清 id，避免旧 id 残留指向已不存在的档位
    node.skill_id = 0
    // Issue #6525：UI 单选——选技能即清 Soul
    node.soul = ''
    if (scopeViolations[node.id || '']) delete scopeViolations[node.id]
    applySreLockForVodSkill(node, skillName)
    const cache = skillPickCache[skillPanel.agentType] || {}
    // Issue #978：优先按唯一键命中缓存；无 key 时按 name 兜底（同名三档不再覆盖）
    let entry = skillKey ? cache[skillKey] : null
    if (!entry && skillName) {
      const hit = Object.keys(cache).find(function (k) {
        return cache[k] && cache[k].name === skillName
      })
      entry = hit ? cache[hit] : null
    }
    if (entry && entry.id) node.skill_id = entry.id
    node.skill_display_name = skillName ? (entry && entry.display) || skillName : ''
    // Issue #4041：「个人技能·所有者」徽标的节点级投影（与 detail 返回字段同口径）
    node.is_user_skill = !!(entry && entry.scope === 'user' && skillName)
    node.skill_owner = node.is_user_skill ? entry.owner || '' : ''
  }
  skillPanel.open = false
  if (mode.value === 'create') saveCreateDraft()
  else if (flowEditing.value) saveEditDraft(detail.value ? detail.value.id : '')
}
// 关闭引擎弹窗内的场景筛选下拉（技能面板改弹窗后，技能不再需要 outside-click 关闭）
function onDocClick(e) {
  if (engineModal.sceneDd && !e.target.closest('.dbv-ddwrap')) engineModal.sceneDd = false
}
// 2026-11-18：技能弹窗内点选只改高亮（current/currentKey），确定才调用 pickSkill 落库
function selectSkill(skillName, skillKey) {
  skillPanel.current = skillName || ''
  skillPanel.currentKey = skillKey || ''
  // 手工改选后旧 id 不再可信，交由 pickSkill 按唯一键从缓存重新解析
  skillPanel.currentId = 0
  const hit = skillPanel.skills.find((s) => skillKeyOf(s) === skillKey) || null
  loadSkillPreview(hit)
}
function confirmSkillPick() {
  // Issue #4041：选中个人（user 档）技能时先二次确认「全仓共享个人资产」风险。
  const key = skillPanel.currentKey
  const cache = skillPickCache[skillPanel.agentType] || {}
  const entry = key ? cache[key] : null
  if (entry && entry.scope === 'user') {
    skillConfirm.open = true
    skillConfirm.name = entry.display || entry.name || ''
    skillConfirm.owner = entry.owner || '-'
    skillConfirm.key = key
    return
  }
  pickSkill(skillPanel.current, skillPanel.currentKey)
}
function confirmPersonalSkill() {
  skillConfirm.open = false
  pickSkill(skillPanel.current, skillConfirm.key)
}
function cancelPersonalSkill() {
  skillConfirm.open = false
  skillConfirm.name = ''
  skillConfirm.owner = ''
  skillConfirm.key = ''
}
function closeSkillModal() {
  skillPanel.open = false
  skillPanel.previewLoading = false
  skillPanel.previewDetail = null
  skillPanel.previewError = ''
  skillPreviewLoader.reset()
}

function closePluginModal() {
  pluginPanel.open = false
}
function openPluginModal(agentType) {
  pluginPanel.agentType = agentType
  pluginPanel.selected = []
  pluginPanel.q = ''
  pluginPanel.plugins = []
  pluginPanel.open = true
  const repo = currentRepo()
  const repoParam =
    '?page_size=100' + (repo && repo.fullName ? '&repo=' + encodeURIComponent(repo.fullName) : '')
  API()
    .get('/scenes/plugins/' + agentType + repoParam)
    .then(function (r) {
      pluginPanel.plugins = r.plugins || []
      pluginPanel.plugins.forEach(function (p) {
        pluginPickCache[pluginKeyOf(p)] = {
          name: p.plugin_name,
          display: p.display_name || p.plugin_name,
          scope: p.scope || 'official',
          owner: p.owner_id || '',
          installed: !!p.installed,
        }
      })
      applyPluginNames(pluginPanel.plugins)
      _restorePluginSelection(agentType)
    })
    .catch(function () {
      pluginPanel.plugins = []
      _restorePluginSelection(agentType)
      app().showToast(t('dv2.plugin_load_failed') || '插件列表加载失败')
    })
}
function _restorePluginSelection(agentType) {
  const node = editNodes.value.find((n) => n.id === agentType)
  const names = (node && node.plugins) || []
  const confirmed = (node && node.plugin_user_confirmed) || []
  const selected = []
  names.forEach(function (name) {
    const matches = pluginPanel.plugins.filter(function (p) {
      return p.plugin_name === name
    })
    if (!matches.length) {
      const pendingKey = 'pending:' + name
      if (!selected.includes(pendingKey)) selected.push(pendingKey)
      return
    }
    let pick = null
    if (confirmed.includes(name)) {
      pick = matches.find(function (p) { return p.scope === 'user' }) || null
    }
    if (!pick) {
      pick = matches.find(function (p) { return p.scope !== 'user' }) || matches[0]
    }
    const key = pluginKeyOf(pick)
    if (!selected.includes(key)) selected.push(key)
  })
  pluginPanel.selected = selected
}
function togglePluginPick(p) {
  const key = pluginKeyOf(p)
  const idx = pluginPanel.selected.indexOf(key)
  if (idx >= 0) pluginPanel.selected.splice(idx, 1)
  else pluginPanel.selected.push(key)
}
function _selectedUserPlugins() {
  const node = editNodes.value.find((n) => n.id === pluginPanel.agentType)
  const confirmed = (node && node.plugin_user_confirmed) || []
  const out = []
  pluginPanel.selected.forEach(function (key) {
    const entry = pluginPickCache[key]
    if (!entry || entry.scope !== 'user') return
    if (confirmed.includes(entry.name)) return
    if (!out.includes(entry.name)) out.push(entry.name)
  })
  return out
}
function confirmPluginPick() {
  const needConfirm = _selectedUserPlugins()
  if (needConfirm.length) {
    pluginConfirm.open = true
    pluginConfirm.names = needConfirm.join('、')
    return
  }
  applyPluginPick([])
}
function cancelPersonalPlugin() {
  pluginConfirm.open = false
  pluginConfirm.names = ''
}
function confirmPersonalPlugin() {
  const needConfirm = _selectedUserPlugins()
  pluginConfirm.open = false
  applyPluginPick(needConfirm)
}
function applyPluginPick(userNames) {
  const node = editNodes.value.find((n) => n.id === pluginPanel.agentType)
  if (node) {
    const names = []
    pluginPanel.selected.forEach(function (key) {
      const entry = pluginPickCache[key]
      const name = entry ? entry.name : pluginKeyName(key)
      if (name && !names.includes(name)) names.push(name)
    })
    node.plugins = names
    const confirmed = (node.plugin_user_confirmed || []).slice()
    ;(userNames || []).forEach(function (name) {
      if (!confirmed.includes(name)) confirmed.push(name)
    })
    node.plugin_user_confirmed = confirmed.filter(function (name) {
      return node.plugins.includes(name)
    })
    // 选择列表中不存在的插件 → 标 plugin_pending（后端保存时会再判定一次）
    const knownNames = {}
    ;(pluginPanel.plugins || []).forEach(function (p) {
      if (p && p.plugin_name) knownNames[p.plugin_name] = true
    })
    const pending = (node.plugin_pending || []).filter(function (name) {
      return node.plugins.includes(name)
    })
    node.plugins.forEach(function (name) {
      const known = !!knownNames[name]
      if (!known && !pending.includes(name)) pending.push(name)
      if (known) {
        const pi = pending.indexOf(name)
        if (pi >= 0) pending.splice(pi, 1)
      }
    })
    node.plugin_pending = pending
    if (!node.plugin_pending.length) delete node.plugin_pending
    if (!node.plugin_user_confirmed.length) delete node.plugin_user_confirmed
  }
  pluginPanel.open = false
  pluginConfirm.open = false
  if (mode.value === 'create') saveCreateDraft()
  else if (flowEditing.value) saveEditDraft(detail.value ? detail.value.id : '')
}
function removeNodePlugin(node, name) {
  node.plugins = (node.plugins || []).filter(function (x) {
    return x !== name
  })
  node.plugin_pending = (node.plugin_pending || []).filter(function (x) {
    return x !== name
  })
  node.plugin_user_confirmed = (node.plugin_user_confirmed || []).filter(function (x) {
    return x !== name
  })
  if (!node.plugin_pending.length) delete node.plugin_pending
  if (!node.plugin_user_confirmed.length) delete node.plugin_user_confirmed
  if (mode.value === 'create') saveCreateDraft()
  else if (flowEditing.value) saveEditDraft(detail.value ? detail.value.id : '')
}

// ═══ 未保存改动的离开守卫（2026-11-19）═══
// 场景编辑态下的改动只在前端 + 本地草稿，直接点侧栏/返回离开既不落库也不提示，
// 用户会以为「改了没生效」。这里包一层 app.nav：有未保存改动先弹确认；
// 确认离开则丢弃草稿并退出编辑态（= 用户口径「自动清空改动退出编辑模式」）。
const leaveDlg = reactive({ open: false, nextView: '', nextParam: undefined })
const editBaseline = ref('')
let _origNav = null
let _leaveBypass = false

function editNodesSnapshot() {
  return JSON.stringify(serializeNodes(editNodes.value))
}
function hasUnsavedEdit() {
  return (
    !!flowEditing.value && editBaseline.value !== '' && editNodesSnapshot() !== editBaseline.value
  )
}
function installNavGuard() {
  const a = G.app
  if (!a || typeof a.nav !== 'function' || _origNav) return
  _origNav = a.nav
  a.nav = function (view, param) {
    if (_leaveBypass) return _origNav.apply(a, arguments)
    if (flowEditing.value && editBaseline.value !== '') {
      if (hasUnsavedEdit()) {
        // 有未保存改动 → 先确认，不拦就直接跳会静默丢改动
        leaveDlg.nextView = view
        leaveDlg.nextParam = param
        leaveDlg.open = true
        return
      }
      // 没改动 → 默认按「取消编辑」离开：退出编辑态并清掉草稿，再正常跳转（用户口径 2026-11-19）
      discardUnsavedEdit()
    }
    return _origNav.apply(a, arguments)
  }
}
function uninstallNavGuard() {
  if (_origNav && G.app) {
    G.app.nav = _origNav
    _origNav = null
  }
}
function stayEditing() {
  leaveDlg.open = false
}
function discardUnsavedEdit() {
  flowEditing.value = false
  G.window._dashboardEditing = false
  syncNamingPresetFromSaved()
  clearDashEditMode()
  clearDashDraft(dashOwner.value, dashName.value, 'edit', detail.value ? detail.value.id : '')
  editBaseline.value = ''
  // 关掉可能开着的选择弹窗，避免它挂到下一个页面
  skillPanel.open = false
  pluginPanel.open = false
  pluginConfirm.open = false
  engineModal.open = false
}
function confirmLeaveDirty() {
  const v = leaveDlg.nextView
  const p = leaveDlg.nextParam
  leaveDlg.open = false
  discardUnsavedEdit()
  if (!v || !_origNav) return
  _leaveBypass = true
  try {
    _origNav(v, p)
  } finally {
    _leaveBypass = false
  }
}

// ═══ 引擎选择弹窗 ═══
// Issue #1208：卡片徽章命中数后端同源缓存（key=agentType|tags|repo；本地近似首帧兜底）
const selHitCache = reactive({})
const selHitInflight = {}
const selHitRepo = computed(function () {
  return dashOwner.value && dashName.value ? dashOwner.value + '/' + dashName.value : ''
})
function fetchSelHit(key, agentType, tags) {
  // 广播（空 tags）不请求后端：preview 对空 selector 返回空集合，写进缓存会把徽章清零
  if (!key || !tags || !tags.length || selHitInflight[key]) return
  selHitInflight[key] = true
  API()
    .post('/scenes/engine-selector-preview', { repo: selHitRepo.value, agent_type: agentType || '', tags: tags || [] })
    .then(function (d) {
      const hit = (d.matched || []).length
      let off = 0
      let miss = 0
      ;(d.dropped || []).forEach(function (x) {
        const r = (x && x.reason) || ''
        if (r === 'offline' || r === 'stale') off += 1
        else miss += 1
      })
      selHitCache[key] = { hit: hit, off: off, miss: miss }
      delete selHitInflight[key]
    })
    .catch(function () {
      delete selHitInflight[key]
    })
}
function openEngineModal(agentType) {
  engineModal.open = true
  engineModal.agentType = agentType
  if (!Object.keys(machineHealthMap.value).length) loadMachineHealth()
  engineModal.q = ''
  engineModal.filterType = ''
  engineModal.filterScope = ''
  engineModal.filterScene = []
  engineModal.sceneDd = false
  engineModal.serverPreview = null
  engineModal.collapse = { hit: false, offline: false, miss: false }
  engineDetachHint.value = ''
  const node = editNodes.value.find((n) => n.id === agentType)
  const selTagsRaw = ((node && node.engine_selector) || {}).tags
  const selTags = selTagsRaw || []
  // Issue #1208：打开按已配形态初始化模式——已配 selector → 标签；其余（已绑实例或全新）→ 实例。
  // 实例模式是改造前的原始默认形态，用户裁定放第一页并作为缺省。
  // 广播（已存 selector 但 tags 为空数组）同样是标签模式：不能因长度 0 就掉回实例面板
  // （#1208 broadcast 口径，用户 2026-11-18 报「广播模式重新点选择引擎会跳到指定引擎实例」）。
  const boundUids = (node && node.engine_runtime_uids) || []
  engineModal.mode = Array.isArray(selTagsRaw) ? 'tag' : 'engine'
  engineModal.selTags = selTags.slice()
  // Issue #3396：SRE 不再只显示个人/仓库档（空绑定=广播，global 引擎可绑定）
  const visible = (agentEngines.value[agentType] || []).slice()
  const visibleIds = new Set(visible.map((e) => e.id))
  // 打开即剔除不可见引擎勾选
  engCurIds.value = ((node && node.engine_runtime_ids) || []).filter((id) => visibleIds.has(id))
  // uid 形态回显：uids 非空 → 按引擎 uid 预勾（D11 输出 uid，前端无感）
  if (boundUids.length) {
    const uidSet = new Set(boundUids.map((u) => String(u || '').toLowerCase()))
    visible.forEach(function (e) {
      if (e.engine_uid && uidSet.has(String(e.engine_uid).toLowerCase()) && !engCurIds.value.includes(e.id)) {
        engCurIds.value.push(e.id)
      }
    })
  }
  // Issue #3564：只保留当前可见且已勾选引擎的优先级，避免孤儿键
  const prioSrc = (node && node.engine_priorities) || {}
  const prioNext = {}
  engCurIds.value.forEach(function (id) {
    const v = prioSrc[String(id)] || prioSrc[id]
    if (v) prioNext[String(id)] = v
  })
  engPriorities.value = prioNext
  // 异步拉 detached 引擎提示
  if (dashOwner.value && dashName.value) {
    API()
      .get('/agents/' + agentType + '/' + dashOwner.value + '/' + dashName.value)
      .then(function (d) {
        const hints = d.detached_engines || []
        const mine = hints.filter(function (h) {
          return !h.node_tag || h.node_tag === agentType
        })
        // Issue #3909：解绑提示查询失败（runtime 域不可达）→ 显式降级文案，
        // 不与「没有引擎被解绑」同形
        if (!mine.length) {
          if (d.detached_engines_degraded) {
            engineDetachHint.value =
              '<div class="dbv-detach">' + t('dv2.stale_unavailable') + '</div>'
          }
          return
        }
        const names = mine.map(function (h) {
          return (h.runtime_name || 'engine') + '#' + h.runtime_id
        })
        const uniq = names.filter(function (v, i) {
          return names.indexOf(v) === i
        })
        engineDetachHint.value =
          '<div class="dbv-detach">' +
          t('dv2.stale_removed_prefix') +
          '<b>' +
          esc(uniq.join('、')) +
          '</b>' +
          t('dv2.stale_removed_suffix') +
          '</div>'
      })
      .catch(function () {})
  }
  ensureSceneTags()
}
const engModalAll = computed(() => (agentEngines.value[engineModal.agentType] || []).slice())
const engModalAvailTypes = computed(() => {
  // [B6 尾/C08-A2] 类型归并读后端 annotate 的 page_type（insight agent_engines 单源派生），前端零引擎名判定
  const types = []
  engModalAll.value.forEach(function (e) {
    const tn = e.page_type || ''
    if (tn && !types.includes(tn)) types.push(tn)
  })
  return types
})
const engModalAvailScenes = computed(() => [
  ...new Set(engModalAll.value.flatMap((e) => e.scene_tags || [])),
].filter(Boolean))
function toggleEngFilterScene(sn) {
  const i = engineModal.filterScene.indexOf(sn)
  if (i >= 0) engineModal.filterScene.splice(i, 1)
  else engineModal.filterScene.push(sn)
}
const engModalAvailScopes = computed(() => [
  ...new Set(engModalAll.value.map((e) => e.scope || 'global')),
])
const engModalFiltered = computed(() => {
  const q = engineModal.q.toLowerCase().trim()
  return engModalAll.value.filter(function (e) {
    if (q) {
      // Issue #1310：搜索引擎名/凭据名/设备名，与列表显示口径一致
      const hay = [
        engineDisplayName(e),
        e.name,
        e.alias,
        e.worker_name || '',
        e.engine_name || '',
        e.scope_label,
        (e.tags || []).join(' '),
      ]
        .join(' ')
        .toLowerCase()
      if (!hay.includes(q)) return false
    }
    if (engineModal.filterType && (e.page_type || '') !== engineModal.filterType) return false
    if (engineModal.filterScope && (e.scope || 'global') !== engineModal.filterScope) return false
    if (engineModal.filterScene.length) {
      const stags = e.scene_tags || []
      if (!engineModal.filterScene.some((s) => stags.includes(s))) return false
    }
    return true
  })
})
const engModalByScope = computed(() => {
  const groups = {}
  engModalFiltered.value.forEach(function (e) {
    const s = e.scope || 'global'
    if (!groups[s]) groups[s] = []
    groups[s].push(e)
  })
  return groups
})
function toggleEngineId(id) {
  const i = engCurIds.value.indexOf(id)
  if (i >= 0) {
    engCurIds.value.splice(i, 1)
    delete engPriorities.value[String(id)]
  } else {
    const eng = (agentEngines.value[engineModal.agentType] || []).find(function (e) {
      return e.id === id
    })
    if (eng && eng.broadcast_admissible === false) return
    engCurIds.value.push(id)
  }
}
function setEnginePriority(id, p) {
  if (p) engPriorities.value[String(id)] = Number(p)
  else delete engPriorities.value[String(id)]
}
function enginePriority(id) {
  return engPriorities.value[String(id)] || ''
}
function engStatusColor(st) {
  return (
    { online: 'var(--g)', recently_lost: '#f59e0b', offline: 'var(--t3)', about_to_gc: 'var(--r)' }[
      st
    ] || 'var(--t3)'
  )
}
function engStatusLabel(st) {
  return (
    { online: t('online'), recently_lost: t('dv2.st_recently_lost'), offline: t('dv2.st_offline'), about_to_gc: t('dv2.st_gc') }[st] ||
    t('dv2.st_offline')
  )
}
function confirmEnginePick() {
  const node = editNodes.value.find((n) => n.id === engineModal.agentType)
  if (node) {
    // Issue #1208：两模式确认——标签模式写 engine_selector（实例两池清空）；
    // 实例模式清 selector，选中引擎全部有 uid → 按 D11 提交 uids 清 ids
    // （旧数据/uid 缺失回退 ids）；uid 回显经预勾后自然输出 uid。
    if (engineModal.mode === 'tag') {
      node.engine_selector = { tags: engineModal.selTags.slice().sort() }
      node.engine_runtime_ids = []
      node.engine_runtime_uids = []
    } else {
      node.engine_selector = {}
      const visible = engModalAll.value
      const selEngines = visible.filter((e) => engCurIds.value.indexOf(e.id) >= 0)
      const selUids = selEngines.map((e) => String(e.engine_uid || ''))
      if (selEngines.length && selUids.every((u) => u)) {
        node.engine_runtime_uids = selUids.map((u) => u.toLowerCase())
        node.engine_runtime_ids = []
      } else {
        node.engine_runtime_ids = engCurIds.value.slice()
        node.engine_runtime_uids = []
      }
    }
    if (engineModal.mode === 'tag' || (node.engine_runtime_uids || []).length) {
      // Issue #3564：engine_priorities 仅对 engine_runtime_ids 生效。标签模式与
      // uid 绑定模式（D11 全 uid 提交会清空 ids）的优先级池恒为空，必须同清，
      // 否则后端 strict 校验（键须属 engine_runtime_ids）会以 400 拒绝保存。
      node.engine_priorities = {}
    } else {
      // Issue #3564：只保存已勾选引擎的优先级（空对象 = 未配置 = 旧行为）
      const prio = {}
      engCurIds.value.forEach(function (id) {
        const v = engPriorities.value[String(id)]
        if (v) prio[String(id)] = Number(v)
      })
      node.engine_priorities = prio
    }
  }
  closeEngineModal()
  // Issue #407 R1: 引擎确认后同步保存草稿
  if (mode.value === 'create') saveCreateDraft()
  else if (flowEditing.value) saveEditDraft(detail.value ? detail.value.id : '')
}

// ═══ 场景详情页 ═══
function loadSceneDetail(sceneId) {
  mode.value = 'detail'
  loaded.value = true // 组件重新 mount 后 loading 态复位（否则 !loaded 抢先渲染）
  detail.value = null
  detailError.value = ''
  flowEditing.value = false
  // Issue #5137：进场景详情也复位「新建分支」展开态与搜索词，避免上一处残留。
  resetNewBranchState()
  const data = dashData.value || {}
  const [owner, name] = resolveOwnerName(data)
  dashOwner.value = owner
  dashName.value = name
  // 恒请求权威 dashboard（不复用快照——陈旧快照会误判场景不存在）
  const dashPromise = API().get('/dashboard/' + owner + '/' + name)
  const pipeCfgPromise = API().get(
    '/scenes/with-pipeline?repo=' + encodeURIComponent(owner + '/' + name)
  )
  Promise.all([dashPromise, pipeCfgPromise])
    .then(function (results) {
      const [dashData2, scenesData] = results
      // 场景判定「新鲜优先」
      const scenesList =
        scenesData.scenes && scenesData.scenes.length
          ? // Issue #1566：整行透传（白名单会丢新字段，别再改回逐字段挑拣）
            scenesData.scenes.map((s) => Object.assign({}, s, { scope: 'repo' }))
          : dashData2._scenes || []
      const scene = scenesList.find(function (s) {
        return s.id === sceneId
      })
      if (!scene) {
        detailError.value = t('dv2.scene_not_found')
        return
      }
      const scenePipeline = (scenesData.scenes || []).find(function (s) {
        return s.id === sceneId
      })
      const pipeline = scenePipeline ? scenePipeline.pipeline : scenePipelines.value[sceneId] || {}
      detail.value = scene
      viewNodes.value = (pipeline && pipeline.nodes) || []
      syncNamingPresetFromSaved()
      agents.value = dashData2.agents || []
      agentEngines.value = dashData2.agent_engines || {}
      // Issue #3508：加载场景引擎健康双指标（独立兜底，失败不阻塞详情渲染）
      loadSceneEngineHealth(sceneId)
      detailPrSub.value = !!scene.pr_subscription_enabled
      dashData.value = dashData2
      G.window._dashboardData = dashData2
      // 高级选项加载
      loadAdvancedOptions(sceneId, owner, name)
      // Issue #461: 场景级访问地址（地球仪三态）
      loadSceneDeployUrl(sceneId)
      // 延迟加载相关流水线（Issue #1077-S：按场景独立查询 + 服务端分页，
      // 不再从整仓最近 50 条里前端过滤——仓越忙本场景越容易看不全）
      loadScenePipePage(sceneId, 0)
      // Issue #407: 编辑模式自动恢复
      const autoEdit = getDashEditMode()
      if (autoEdit && autoEdit.mode === 'edit' && autoEdit.sceneId === sceneId) {
        clearDashEditMode()
        enterFlowEdit()
      } else if (autoEdit && autoEdit.mode === 'edit') {
        clearDashEditMode()
      }
    })
    .catch(function (e) {
      detailError.value = t('load_failed') + ': ' + (e.message || '')
    })
}
function loadAdvancedOptions(sceneId, owner, name) {
  // Issue #3943: 选项列表与高级选项串行汇总后再回填——避免高级选项先到、
  // linkedRepoOptions 尚未就绪时 loadLinkedBranches 把未托管仓库误判为托管。
  linkedRepoOptionsReady.value = false
  const reposReq = API()
    .get('/repos/member')
    .then(function (d) {
      return (d && d.repos) || []
    })
    .catch(function () {
      return null
    })
  const optionsReq = API()
    .get('/scenes/' + sceneId + '/advanced-options?repo=' + encodeURIComponent(owner + '/' + name))
    .catch(function () {
      return null
    })
  // 分支
  loadBranches(owner, name)
  Promise.all([reposReq, optionsReq]).then(function (res) {
    linkedRepoOptions.value = res[0] || []
    linkedRepoOptionsReady.value = res[0] != null
    const d = res[1]
    if (!d) return
    detailWorkBranch.value = d.work_branch || 'main'
    advWorkBranch.value = d.work_branch || 'main'
    advFields.value = (d.custom_fields || []).map(function (f) {
      const sec = computeIsSecret(f.name, f.is_secret)
      return {
        name: f.name || '',
        value: f.value || '',
        show: !sec,
        scope: f.scope || ['all'],
        preset: !!f.preset,
        description: f.description || '',
        // Issue #885: 服务端对密钥只给占位（value:"" + has_value），标记 keepValue 后
        // 保存时提交 keep_value 由服务端保留旧值；用户输入即清除
        hasValue: !!f.has_value,
        keepValue: !!(sec && f.has_value && !f.value),
      }
    })
    linkedRepos.value = (d.linked_repos || []).map(function (lr) {
      // 历史裸键规范化为带前缀键，保证 select 回显与分支平台解析一致
      return {
        repoKey: normalizeLinkedRepoKey(lr.repo_key, linkedRepoOptions.value),
        branch: lr.branch || '',
        branches: [],
      }
    })
    // 预填关联仓库分支
    linkedRepos.value.forEach(function (lr, i) {
      if (lr.repoKey) loadLinkedBranches(i)
    })
  })
}
function saveAdvancedOptions() {
  if (!advWorkBranch.value) {
    app().showToast(t('branch_required'))
    return
  }
  const cf = collectFields(advFields.value)
  if (cf.error) {
    app().showToast(cf.error)
    return
  }
  API()
    .put(
      '/scenes/' +
        encodeURIComponent(detail.value.id) +
        '/advanced-options?repo=' +
        encodeURIComponent(dashOwner.value + '/' + dashName.value),
      {
        work_branch: advWorkBranch.value,
        custom_fields: cf.fields,
        linked_repos: collectLinkedRepos(),
      }
    )
    .then(function () {
      app().showToast(t('adv_options_saved'))
    })
    .catch(function (e) {
      app().showToast(e.detail?.message || e.message || t('save_failed'))
    })
}
// 内联编辑（名称/描述）
// Save on blur: clicking outside the editor commits the value, same as Enter.
// Enter already clears the editing flag, so the blur handler returns early and
// never issues a second PUT for the same edit.
function onInlineBlur(field) {
  if (field === 'name') {
    if (!inlineEdit.value) return
  } else if (!inlineEditDesc.value) return
  const val = (field === 'name' ? inlineName.value : inlineDesc.value).trim()
  // A scene name may not be empty: discard the edit silently instead of
  // submitting an invalid value or nagging the user with a toast on blur.
  if (field === 'name' && !val) {
    inlineEdit.value = false
    return
  }
  saveInlineEdit(field)
}
// ── 节点级原位编辑（仿场景名/描述模式）：点击变输入框，点外面/回车即保存 ──
const nodeInlineEditing = ref('')

// 退出编辑模式时，若节点内联编辑还开着（如 QA 标题正在编辑），一并关闭
watch(flowEditing, function (on) {
  if (!on) {
    nodeInlineEditing.value = ''
    nodeInlineVal.value = ''
    nodeInlineNodeId.value = ''
  }
})
const nodeInlineVal = ref('')
const nodeInlineNodeId = ref('')

// 新建场景模式：内联编辑只写回本地 editNodes（点创建时随 nodes payload 一次提交）
function saveCreateNodeInline(node, field) {
  if (nodeInlineEditing.value !== node.id + ':' + field) return
  const trimmed = String(nodeInlineVal.value || '').trim()
  nodeInlineEditing.value = ''
  if (field === 'display_name' && !trimmed) return
  const target = editNodes.value.find(function (n) { return n.id === node.id })
  if (target) target[field] = trimmed
}

function enterNodeInline(node, field) {
  nodeInlineEditing.value = node.id + ':' + field
  nodeInlineNodeId.value = node.id
  nodeInlineVal.value =
    field === 'display_name'
      ? node.display_name || nodeDisplayName(node) || ''
      : node.duty || nodeDuty(node) || ''
}

function onNodeInlineBlur(node, field) {
  if (nodeInlineEditing.value !== node.id + ':' + field) return
  saveNodeInline(node, field)
}

function saveNodeInline(node, field) {
  const trimmed = String(nodeInlineVal.value || '').trim()
  const editing = nodeInlineEditing.value
  nodeInlineEditing.value = ''
  if (editing !== node.id + ':' + field) return
  if (field === 'display_name' && !trimmed) return
  // 写回本地节点对象
  const target = (flowEditing.value ? editNodes.value : viewNodes.value).find(
    function (n) { return n.id === node.id }
  )
  if (target) target[field] = trimmed
  // 走既有场景更新（不新增端点）：把改后的 display_name/duty 放进 nodes payload 提交
  API()
    .put(
      '/scenes/' +
        encodeURIComponent(detail.value.id) +
        '?repo=' +
        encodeURIComponent(dashOwner.value + '/' + dashName.value),
      { nodes: buildNodesPayload(flowEditing.value ? editNodes.value : viewNodes.value) }
    )
    .then(function () {
      app().showToast(t('saved_ok') || '已保存')
    })
    .catch(function (e) {
      app().showToast(e.detail?.message || e.message || (t('save_failed') || '保存失败'))
    })
}

function enterInlineEdit(field) {
  if (field === 'name') {
    inlineName.value = detail.value.display_name || detail.value.name || ''
    inlineEdit.value = true
  } else {
    inlineDesc.value = detail.value.description || ''
    inlineEditDesc.value = true
  }
}
function saveInlineEdit(field) {
  const trimmed = (field === 'name' ? inlineName.value : inlineDesc.value).trim()
  if (field === 'name' && !trimmed) {
    app().showToast(t('please_input_scene_name'))
    return
  }
  if (field === 'name') inlineEdit.value = false
  else inlineEditDesc.value = false
  // 先取权威 pipeline nodes
  API()
    .get('/scenes/with-pipeline?repo=' + encodeURIComponent(dashOwner.value + '/' + dashName.value))
    .then(function (d) {
      const sc = (d.scenes || []).find(function (s) {
        return s.id === detail.value.id
      })
      const pipeNodes = ((sc && sc.pipeline && sc.pipeline.nodes) || []).filter(function (n) {
        return n.enabled !== false
      })
      const payload = { nodes: pipeNodes }
      if (field === 'name') payload.name = trimmed
      else payload.description = trimmed
      API()
        .put(
          '/scenes/' +
            encodeURIComponent(detail.value.id) +
            '?repo=' +
            encodeURIComponent(dashOwner.value + '/' + dashName.value),
          payload
        )
        .then(function () {
          app().showToast(t('scene_saved'))
          if (field === 'name') detail.value.display_name = trimmed
          else detail.value.description = trimmed
        })
        .catch(function (err) {
          app().showToast(t('save_failed', { msg: err.detail?.message || err.message }))
        })
    })
    .catch(function (err) {
      app().showToast(t('dv2.load_scene_failed') + (err.message || ''))
    })
}
// PR 订阅
function togglePrSubscription() {
  const newOn = !detailPrSub.value
  detailPrSub.value = newOn
  API()
    .put(
      '/scenes/' +
        encodeURIComponent(detail.value.id) +
        '?repo=' +
        encodeURIComponent(dashOwner.value + '/' + dashName.value),
      { pr_subscription_enabled: newOn }
    )
    .then(function () {
      app().showToast(newOn ? t('dv2.pr_sub_on') : t('dv2.pr_sub_off'))
      if (detail.value) detail.value.pr_subscription_enabled = newOn
    })
    .catch(function (e) {
      detailPrSub.value = !newOn
      app().showToast(t('dv2.save_failed_prefix') + (e.detail?.message || e.message))
    })
}
// 流程编辑
function enterFlowEdit() {
  // 进入编辑态前先给可见反馈：依赖请求失败时原来被空 catch 吞掉，
  // 用户只看到「点了编辑没反应」（本次线上就是被 39s 的 pipeline 查询拖住）。
  const _fail = function (e) {
    console.error('[enterFlowEdit] 进入编辑态失败', e)
    app().showToast((e && e.message) || t('load_failed') || '加载失败，请重试', 5000)
  }
  if (app() && app().showToast) app().showToast(t('loading') || '加载中...', '', 1200)
  // 获取权威 dashData + pipeline nodes
  API()
    .get('/dashboard/' + dashOwner.value + '/' + dashName.value)
    .then(function (dashData2) {
      G.window._dashboardData = dashData2
      agents.value = dashData2.agents || []
      agentEngines.value = dashData2.agent_engines || {}
      // Issue #3508：进入流程编辑时刷新引擎健康双指标
      if (detail.value && detail.value.id) loadSceneEngineHealth(detail.value.id)
      API()
        .get(
          '/scenes/with-pipeline?repo=' + encodeURIComponent(dashOwner.value + '/' + dashName.value)
        )
        .then(function (pipeData) {
          const sc = (pipeData.scenes || []).find(function (s) {
            return s.id === detail.value.id
          })
          const originalNodes = (sc && sc.pipeline && sc.pipeline.nodes) || []
          buildEditNodes(originalNodes, agents.value)
          editNaming.value = normalizeNamingMeta(detail.value && detail.value.naming)
          // 基线 = 服务端当前形态；若随后恢复了草稿，diff 自然为「有未保存改动」
          editBaseline.value = editNodesSnapshot()
          flowEditing.value = true
          G.window._dashboardEditing = true
          saveDashEditMode('edit', detail.value.id)
          // Issue #407: 恢复编辑草稿
          const draft = restoreDashDraft(dashOwner.value, dashName.value, 'edit', detail.value.id)
          if (draft) applyDraftNodes(draft)
        })
        .catch(function (e2) {
          // 流程数据取不到仍允许进编辑态（用空节点兜底），但要留痕
          console.warn('[enterFlowEdit] 流程节点加载失败，进入空编辑态', e2)
          buildEditNodes(null, agents.value)
          editNaming.value = normalizeNamingMeta(detail.value && detail.value.naming)
          editBaseline.value = editNodesSnapshot()
          flowEditing.value = true
          G.window._dashboardEditing = true
        })
    })
    .catch(_fail)
}
function buildEditNodes(originalNodes, ags) {
  const sceneNodes = originalNodes || (dashData.value || {}).scene_nodes || []
  editNodes.value = ALL_AGENTS.map(function (at) {
    const node = sceneNodes.find(function (n) {
      return (n.tag || n.id) === at
    })
    const a =
      ags.find(function (x) {
        return x.agent_type === at
      }) || {}
    if (node) {
      // Issue #5999：soul-only 节点不得被 agents 默认技能补成「两者」。
      const _nodeHasSoul = !!(node.soul && String(node.soul).trim())
      const _display = _nodeHasSoul
        ? (node.skill_display_name || node.soul_name || t('soul_mode_soul'))
        : (node.skill_display_name || a.skill_display_name || '')
      return {
        id: at,
        tag: at,
        skill: node.skill || (_nodeHasSoul ? '' : (a.skill || a.skill_display_name || '')),
        skill_id: node.skill_id || 0,
        soul: node.soul || '',
        soul_name: node.soul_name || '',
        skill_display_name: _display,
        is_user_skill: !!node.is_user_skill,
        skill_owner: node.skill_owner || '',
        mode: node.mode || 'emit',
        next: node.next || 'done',
        handoff: node.handoff || 'a2a',
        skip: node.skip || [],
        enabled: node.enabled !== false,
        engine_runtime_ids: node.engine_runtime_ids || a.engine_runtime_ids || [],
        plugins: node.plugins || [],
        plugin_pending: node.plugin_pending || [],
        plugin_user_confirmed: node.plugin_user_confirmed || [],
        engine_runtime_uids: node.engine_runtime_uids || a.engine_runtime_uids || [],
        engine_selector: node.engine_selector || a.engine_selector || {},
        engine_priorities: node.engine_priorities || {},
        display_name: node.display_name || '',
        duty: node.duty || '',
      }
    }
    return {
      id: at,
      tag: at,
      skill: '',
      skill_id: 0,
      soul: '',
      soul_name: '',
      skill_display_name: '',
      mode: 'emit',
      next: 'done',
      handoff: 'a2a',
      skip: [],
      enabled: false,
      engine_runtime_ids: [],
      plugins: [],
      plugin_pending: [],
      plugin_user_confirmed: [],
      engine_runtime_uids: [],
      engine_selector: {},
      engine_priorities: {},
      display_name: '',
      duty: '',
    }
  })
}
function persistSceneNaming(nodes, naming, onSuccess) {
  const sceneId = detail.value && detail.value.id
  if (!sceneId) return
  API()
    .put(
      '/scenes/' +
        encodeURIComponent(sceneId) +
        '?repo=' +
        encodeURIComponent(dashOwner.value + '/' + dashName.value),
      { nodes: nodes, naming: naming }
    )
    .then(function () {
      if (detail.value) detail.value.naming = naming
      if (typeof onSuccess === 'function') onSuccess()
      app().showToast(t('scene_saved'))
    })
    .catch(function (e) {
      app().showToast(t('save_failed', { msg: (e.detail && e.detail.message) || e.message }))
    })
}
function normalizeNamingMeta(naming) {
  return naming && typeof naming === 'object' && !Array.isArray(naming) ? naming : {}
}
function syncNamingPresetFromSaved() {
  const saved =
    detail.value && detail.value.naming && typeof detail.value.naming === 'object'
      ? detail.value.naming.preset
      : ''
  namingPresetId.value = NAMING_PRESETS.some((p) => p.id === saved)
    ? saved
    : NAMING_PRESETS[0].id
  editNaming.value = {}
}
function applyNamingPresetToSelection(presetId, restoreDefault) {
  const action = resolveNamingPresetAction(presetId, restoreDefault)
  namingPresetId.value = action.presetId
  if (flowEditing.value) {
    editNodes.value = applyNamingPresetToNodes(editNodes.value, action.presetId, namingT)
    editNaming.value = restoreDefault ? {} : action.meta
    return
  }
  const current = (detail.value && detail.value.nodes) || viewNodes.value || []
  const next = applyNamingPresetToNodes(current, action.presetId, namingT)
  const meta = restoreDefault ? {} : action.meta
  persistSceneNaming(next, meta, function () {
    viewNodes.value = next
    if (detail.value) detail.value.nodes = next
  })
}
function applySceneNaming(presetId) {
  applyNamingPresetToSelection(presetId, false)
}
function restoreDefaultNaming() {
  applyNamingPresetToSelection(NAMING_PRESETS[0].id, true)
}
function saveSceneEdit() {
  // Issue #5999：保存前 trim；启用节点必须 skill 或 Soul 至少其一
  const soulErr = validateSoulNodes(editNodes.value)
  if (soulErr) {
    app().showToast(soulErr)
    return
  }
  const namingMeta = normalizeNamingMeta(editNaming.value)
  API()
    .put(
      '/scenes/' +
        encodeURIComponent(detail.value.id) +
        '?repo=' +
        encodeURIComponent(dashOwner.value + '/' + dashName.value),
      { nodes: buildNodesPayload(editNodes.value), naming: namingMeta }
    )
    .then(function () {
      G.window._dashboardEditing = false
      flowEditing.value = false
      editBaseline.value = ''
      clearDashEditMode()
      clearDashDraft(dashOwner.value, dashName.value, 'edit', detail.value.id)
      app().showToast(t('scene_saved'))
      // 重新加载详情（查看模式）
      loadSceneDetail(detail.value.id)
      // #3355：保存后 1.5s 自动 reload——防后端缺 plugins 字段回包时插件标签
      // 渲染丢失（对齐老版线 dashboard.js 终态行为）
      setTimeout(function () {
        G.window.location.reload()
      }, 1500)
    })
    .catch(function (e) {
      // Issue #1564：技能 scope 冲突 → 按后端 400 violations[] 对节点标红，就地修正
      const viols = (e && e.detail && e.detail.violations) || []
      if (viols.length) {
        resetScopeViolations(viols)
        app().showToast(
          (e.detail && e.detail.message) ||
            t('skill_scope_mismatch') ||
            t('dv2.skill_scope_fix')
        )
        return
      }
      app().showToast(t('save_failed', { msg: e.detail?.message || e.message }))
    })
}
function cancelSceneEdit() {
  G.window._dashboardEditing = false
  flowEditing.value = false
  editBaseline.value = ''
  syncNamingPresetFromSaved()
  clearDashEditMode()
  clearDashDraft(dashOwner.value, dashName.value, 'edit', detail.value.id)
}
// 复制场景（Issue #402）
function copyToPersonal() {
  const d = detail.value || {}
  if (!d.id || copyPersonal.busy) return
  const rk = (currentRepo() || {}).repoKey || ''
  const repo = rk.indexOf(':') >= 0 ? rk.split(':').slice(1).join('/') : rk
  copyPersonal.busy = true
  G.API.post('/scenes/' + encodeURIComponent(d.id) + '/copy-to-personal', { repo: repo })
    .then(function (r) {
      const sk = (r && r.skills) || {}
      // 重名时后端返回 renamed + suffix_key，后缀由当前语言拼装（不落中文进展示名）
      let copiedName = (r && r.display_name) || ''
      if (r && r.renamed) {
        const sfx = G.I18N.t('skills.apply_scene_copy_suffix')
        if (sfx && sfx.indexOf('skills.') !== 0) copiedName += sfx
      }
      G.app.showToast(
        t('copy_to_personal_ok', {
          name: copiedName,
          copied: (sk.copied || []).length,
          skipped: (sk.skipped || []).length,
          official: (sk.official || []).length,
        })
      )
    })
    .catch(function (e) {
      G.app.showToast((e && e.message) || t('copy_to_personal_failed'))
    })
    .finally(function () {
      copyPersonal.busy = false
    })
}
function copySceneFromDetail() {
  const sn = detail.value.display_name || detail.value.name || ''
  copyDlg.name = (sn + '-copy').slice(0, 40)
  copyDlg.open = true
}
function generateCopySceneName(want, existing) {
  want = String(want || '')
    .trim()
    .slice(0, 40)
  let finalName = want
  if (existing[finalName]) {
    for (let i = 2; i < 100; i++) {
      const suf = String(i)
      finalName = want.slice(0, 40 - suf.length) + suf
      if (!existing[finalName]) break
    }
  }
  return finalName
}
function doCopyScene() {
  const scene = detail.value
  const srcList = (dashData.value && dashData.value._scenes) || []
  let src = srcList.find(function (s) {
    return s && s.id === scene.id
  })
  if (!src) {
    src = {
      description: scene.description || '',
      icon: '',
      nodes: viewNodes.value || [],
      pr_subscription_enabled: scene.pr_subscription_enabled ? 1 : 0,
      linked_repos: [],
    }
  }
  // 引擎清洗
  const okEng = {}
  Object.keys(agentEngines.value || {}).forEach(function (ty) {
    okEng[ty] = (agentEngines.value[ty] || []).map(function (e) {
      return e && e.id
    })
  })
  const copyNodes = JSON.parse(JSON.stringify(src.nodes || []))
  let dropped = false
  copyNodes.forEach(function (n) {
    const tag = n.tag || n.id || ''
    const ok = okEng[tag] || []
    const eids = (n.engine_runtime_ids || []).filter(function (eid) {
      return ok.some(function (oid) {
        return oid == eid
      })
    })
    if (eids.length !== (n.engine_runtime_ids || []).length) dropped = true
    n.engine_runtime_ids = eids
    const eidKeys = {}
    eids.forEach(function (eid) {
      eidKeys[String(eid)] = 1
    })
    const keptPrio = {}
    Object.keys(n.engine_priorities || {}).forEach(function (k) {
      if (eidKeys[String(k)]) keptPrio[k] = n.engine_priorities[k]
    })
    n.engine_priorities = keptPrio
  })
  // 名称冲突处理
  const existing = {}
  srcList.forEach(function (s) {
    existing[(s.name || '').trim()] = 1
    existing[(s.display_name || s.name || '').trim()] = 1
  })
  const want = (copyDlg.name || '').trim() || (scene.display_name || scene.name) + '-copy'
  const finalName = generateCopySceneName(want.slice(0, 40), existing)
  API()
    .post('/scenes?repo=' + encodeURIComponent(dashOwner.value + '/' + dashName.value), {
      name: finalName,
      description: src.description || '',
      scope: 'repo',
      nodes: copyNodes,
      icon: src.icon || '',
      pr_subscription_enabled: !!src.pr_subscription_enabled,
      linked_repos: src.linked_repos || [],
    })
    .then(function (r) {
      copyDlg.open = false
      let msg = t('scene_copied')
      if (dropped) msg += t('dv2.dropped_note')
      app().showToast(msg)
      app().nav('scene-detail-local', r.scene_id)
    })
    .catch(function (e) {
      app().showToast(t('copy_failed', { msg: e.detail?.message || e.message }))
    })
}
// 删除场景
function confirmDeleteScene(sceneId, sceneName) {
  deleteDlg.id = sceneId
  deleteDlg.name = sceneName
  deleteDlg.open = true
}
function doDeleteScene() {
  API()
    .del(
      '/scenes/' +
        encodeURIComponent(deleteDlg.id) +
        '?repo=' +
        encodeURIComponent(dashOwner.value + '/' + dashName.value)
    )
    .then(function () {
      G.window._dashboardEditing = false
      deleteDlg.open = false
      app().showToast(t('scene_deleted'))
      app().nav('dash')
    })
    .catch(function (e) {
      deleteDlg.open = false
      app().showToast(t('delete_failed', { msg: e.detail?.message || e.message }))
    })
}
// ═══ Issue #461: 场景级访问地址（地球仪三态） ═══
function loadSceneDeployUrl(sceneId) {
  if (!sceneId) return
  API()
    .get(
      '/scenes/' +
        encodeURIComponent(sceneId) +
        '/deploy-url?repo=' +
        encodeURIComponent(dashOwner.value + '/' + dashName.value)
    )
    .then(function (d) {
      deployUrl.value = (d && d.deploy_url) || ''
    })
    .catch(function () {
      deployUrl.value = ''
    })
}
function startDeployUrlEdit() {
  deployUrlDraft.value = deployUrl.value || ''
  deployUrlEdit.value = true
}
function cancelDeployUrlEdit() {
  deployUrlEdit.value = false
}
function saveDeployUrl() {
  const v = (deployUrlDraft.value || '').trim()
  if (v && !/^https?:\/\//i.test(v)) {
    app().showToast(t('dv2.url_scheme_invalid'))
    return
  }
  const sceneId = detail.value ? detail.value.id : ''
  if (!sceneId) return
  API()
    .put(
      '/scenes/' +
        encodeURIComponent(sceneId) +
        '/deploy-url?repo=' +
        encodeURIComponent(dashOwner.value + '/' + dashName.value),
      { deploy_url: v }
    )
    .then(function () {
      deployUrl.value = v
      deployUrlEdit.value = false
      app().showToast(t('save'))
    })
    .catch(function (e) {
      app().showToast((e && e.detail && e.detail.message) || (e && e.message) || t('save_failed'))
    })
}
// 长按 600ms 进入编辑（桌面右键同样触发）
function deployUrlPressStart() {
  clearTimeout(deployUrlPressTimer)
  deployUrlPressTimer = setTimeout(startDeployUrlEdit, 600)
}
function deployUrlPressEnd() {
  clearTimeout(deployUrlPressTimer)
}
// ═══ 相关流水线（服务端按场景分页，Issue #1077-S） ═══
const PIPE_SIZE = 10
const scenePipeTotal = ref(0)
const scenePipeActiveN = ref(0)
const scenePipeFailedN = ref(0)
const scenePipeHasMore = ref(false)
const scenePipeErr = ref('')
const scenePipeSeq = ref(0)
const pipeTotalPages = computed(() =>
  Math.max(1, Math.ceil((scenePipeTotal.value || 0) / PIPE_SIZE))
)
const scenePipePage = computed(() => scenePipes.value)
const scenePipeActive = computed(
  () => scenePipeActiveN.value || scenePipes.value.filter((p) => p.executing).length
)
const scenePipeFailed = computed(
  () =>
    scenePipeFailedN.value ||
    scenePipes.value.filter((p) => p.statuses && p.statuses.some((s) => s === 3)).length
)
function loadScenePipePage(sceneId, page) {
  if (!sceneId) return
  const repo = (dashData.value && dashData.value.repo) || ''
  const bare = stripRepoPrefix(repo)
  // 同名仓跨平台隔离：把带前缀的 repo_key 一并传给后端（缺省=历史合并行为）
  const rkQs = String(repo).indexOf(':') > 0 ? '&repo_key=' + encodeURIComponent(repo) : ''
  if (bare.indexOf('/') < 0) return
  const p = Math.max(0, parseInt(page, 10) || 0)
  pipePage.value = p
  pipesLoading.value = true
  scenePipeErr.value = ''
  const seq = ++scenePipeSeq.value
  API()
    .get(
      '/pipeline/' +
        bare +
        '?scene_id=' +
        encodeURIComponent(sceneId) +
        '&history_limit=' +
        PIPE_SIZE +
        '&history_offset=' +
        p * PIPE_SIZE +
        rkQs
    )
    .then(function (d) {
      if (seq !== scenePipeSeq.value) return // 场景已切换
      pipesLoading.value = false
      let rows = (d.history || []).slice()
      if (d.active && p === 0) rows = [d.active].concat(rows)
      scenePipes.value = rows
      scenePipeTotal.value = (d.history_total || 0) + (d.active ? 1 : 0)
      scenePipeHasMore.value = !!d.history_has_more
      scenePipeActiveN.value = d.active_count || 0
      scenePipeFailedN.value = d.failed_count || 0
    })
    .catch(function (e) {
      if (seq !== scenePipeSeq.value) return
      pipesLoading.value = false
      if (e && e.name === 'AbortError' && e.silent) return
      scenePipes.value = []
      scenePipeTotal.value = 0
      scenePipeErr.value = (e && e.message) || ''
    })
}
function stageLabel(stage) {
  const map = { vod: 'Aligner', issue: 'Planner', coding: 'Generator', qa: 'Validator', sre: 'Releaser', done: t('dv2.stage_done') }
  return map[stage] || stage
}
function pipeDuration(p) {
  const d = p.duration
  return d ? (d >= 60 ? Math.floor(d / 60) + 'm ' + Math.round(d % 60) + 's' : d + 's') : '—'
}
function pipeIssueUrl(p) {
  const num = String(p.issue_id || '').replace(/^#/, '')
  const data = dashData.value || {}
  const repo = data.repo || ''
  const prov = providerFromRepoKey(repo)
  const repoPath = stripRepoPrefix(repo)
  if (!num || !repoPath) return '#'
  if (typeof window.platformVcsUrl === 'function') {
    const url = window.platformVcsUrl(prov, repoPath, '/issues/' + num)
    if (url) return url
  }
  return '#'
}
function pipeAgentStyle(p, j) {
  const hasAgent = p.statuses && p.statuses[j] > 0
  const evSeq =
    (p.stages && p.stages[j] && p.stages[j].latest_event && p.stages[j].latest_event.seq) || ''
  return hasAgent && evSeq ? { cursor: 'pointer' } : { opacity: '0.3', cursor: 'default' }
}
function pipeAgentClick(p, j) {
  const hasAgent = p.statuses && p.statuses[j] > 0
  const evSeq =
    (p.stages && p.stages[j] && p.stages[j].latest_event && p.stages[j].latest_event.seq) || ''
  if (hasAgent && evSeq) app().nav('event', evSeq)
}
// Issue #166: 场景流水线 → 跳转任务中心对应需求详情
function jumpFromScenePipeline(p) {
  const issueNum = String(p.issue_id || '').replace(/^#/, '')
  let latestSeq = ''
  if (p.stages) {
    for (let si = p.stages.length - 1; si >= 0; si--) {
      if (p.statuses && p.statuses[si] > 0) {
        const ev = p.stages[si] && p.stages[si].latest_event
        if (ev && ev.seq) {
          latestSeq = ev.seq
          break
        }
      }
    }
  }
  if (!issueNum) {
    if (latestSeq) app().nav('event', latestSeq)
    return
  }
  G.window._pendingIssueNumber = String(issueNum).replace(/^#/, '')
  G.window._taskDetailFromScene = {
    sceneId: detail.value ? detail.value.id : '',
    latestSeq: latestSeq || '',
  }
  app().nav('tasks')
}
// ═══ 智能推荐规则 ═══
function openSceneRecommendModal() {
  recDlg.open = true
  recDlg.loaded = false
  recDlg.fallback = ''
  recDlg.rules = []
  recDlg.useFallbackAsDefault = false
  recDlg.scenes = []
  API()
    .get('/scenes/with-pipeline?repo=' + encodeURIComponent(dashOwner.value + '/' + dashName.value))
    .then(function (d) {
      const scenes = (d && d.scenes) || []
      recDlg.scenes = scenes
      return API().get(
        '/repos/' + dashOwner.value + '/' + dashName.value + '/scene-recommend-config' + dashProviderQuery()
      )
    })
    .then(function (cfg) {
      if (!cfg) cfg = { fallback_scene: '', rules: [] }
      if (cfg.fallback_scene) recDlg.fallback = cfg.fallback_scene
      else if (devScene.value && recDlg.scenes.some((s) => s.id === devScene.value))
        recDlg.fallback = devScene.value
      recDlg.rules = (cfg.rules || []).map(function (r) {
        return { scene_id: r.scene_id, condition: r.condition }
      })
      recDlg.useFallbackAsDefault = !!cfg.use_fallback_as_default
      recDlg.loaded = true // Issue #487：场景列表就绪前禁用添加/保存，避免空选项静默丢规则
    })
    .catch(function (e) {
      app().showToast(t('dv2.load_recommend_failed') + (e.message || ''))
    })
}
function saveSceneRecommend() {
  if (!recDlg.fallback) {
    app().showToast(t('recommend_fallback_required'))
    return
  }
  const rules = []
  const seen = {}
  for (const r of recDlg.rules) {
    if (r.scene_id && (r.condition || '').trim()) {
      if (seen[r.scene_id]) {
        app().showToast(t('recommend_rule_dup'))
        return
      }
      seen[r.scene_id] = true
      rules.push({ scene_id: r.scene_id, condition: r.condition.trim() })
    }
  }
  API()
    .put('/repos/' + dashOwner.value + '/' + dashName.value + '/scene-recommend-config' + dashProviderQuery(), {
      fallback_scene: recDlg.fallback,
      rules: rules,
      use_fallback_as_default: !!recDlg.useFallbackAsDefault,
    })
    .then(function () {
      app().showToast(t('dv2.recommend_saved'))
      recDlg.open = false
    })
    .catch(function (e) {
      app().showToast(e.detail?.message || e.message || t('save_failed'))
    })
}

// ═══ Issue #7037：托管不完整提示（工作区顶部）═══
// 单一判定来自 /repos/member 的 missing（后端 credential_state_fields，全量缺项，
// 含 webhook 未建）；兼容字段 credential_missing 只覆盖「webhook 已建但凭据不全」那一段，
// 不能单独用。前端不另算凭据完整性。
const credHintVisible = ref(false)
function hostHintText() {
  return G.I18N.t('settings.host.half_hosted_hint')
}
function openRepoAccessFromWorkspace() {
  const repo = currentRepo()
  if (!repo) return
  // 交接形状与写库兜底收在 lib/repos-bind-handoff.js，与列表页共用同一实现。
  stashCurrentRepo({ owner: repo.owner, name: repo.name, repoKey: repo.repoKey })
  if (app().nav) app().nav('settings')
}
// 顶部提示只需一行仓库状态，不为此单独拉一次全量 /repos/member：复用已有两条来源
//   1) 已加载的成员仓库清单（linkedRepoOptions）直接用；
//   2) 同一时刻的并发调用共享一个在途请求（in-flight 去重）。
// 一次挂载最多一个请求，且不做跨挂载缓存——不存在陈旧时间窗。
const _memberReposInflight = { current: null }
function _memberRepos() {
  if (linkedRepoOptionsReady.value && linkedRepoOptions.value.length) {
    return Promise.resolve(linkedRepoOptions.value)
  }
  if (_memberReposInflight.current) return _memberReposInflight.current
  _memberReposInflight.current = API()
    .get('/repos/member')
    .then(function (d) {
      _memberReposInflight.current = null
      return (d && d.repos) || []
    })
    .catch(function () {
      _memberReposInflight.current = null
      return []
    })
  return _memberReposInflight.current
}
function loadCredentialHint() {
  const repo = currentRepo()
  if (!repo || !repo.owner || !repo.name) {
    credHintVisible.value = false
    return
  }
  const fullName = repo.owner + '/' + repo.name
  _memberRepos()
    .then(function (rows) {
      const row =
        rows.find(function (r) {
          return repo.repoKey && r.repo_key === repo.repoKey
        }) ||
        rows.find(function (r) {
          return r.full_name === fullName
        })
      // 存在性判定与卡片/排序共用同一实现（lib/repos-managed）。
      const managed = isRepoManaged(row)
      // 缺项读全量 missing（兼容字段 credential_missing 只覆盖「webhook 已建」那一段）。
      const incomplete = !!(row && ((row.missing || []).length
        || (row.credential_missing_fields || []).length || row.credential_missing))
      credHintVisible.value = !!(managed && incomplete)
    })
    .catch(function () {
      credHintVisible.value = false
    })
}

// ═══ 生命周期 ═══
// 切仓（app.js switchRepo）会广播 grape:repo-change：顶部「托管凭据未补全」提示必须
// 跟着当前仓库重算，否则提示会停在旧仓的结论上。
function _onRepoChange() {
  loadCredentialHint()
}
onMounted(function () {
  loadCredentialHint()
  window.addEventListener('grape:repo-change', _onRepoChange)
  // 引擎弹窗内的场景筛选下拉靠 outside-click 收起（技能面板已改弹窗，不再由这里关闭）
  document.addEventListener('click', onDocClick)
  // #3355：节点插件中文名映射（installed ∪ 市场）
  loadPluginNameMap()
  installNavGuard()
  if (props.initialData) {
    // renderDashboard(data) 契约：app.js 加载数据后注入
    renderDash(props.initialData)
  } else if (props.initialDetailId) {
    // renderSceneDetailLocal(id) 契约：自加载
    G.window._currentView = 'scene-detail-local'
    loadSceneDetail(props.initialDetailId)
  } else {
    // 兜底：自加载 dashboard（通常 app.js 已注入 data）
    loadError.value = ''
    loaded.value = false
    const repo = currentRepo()
    if (repo) {
      Promise.all([
        API().get('/dashboard/' + repo.owner + '/' + repo.name),
        API().get('/scenes?repo=' + encodeURIComponent(repo.owner + '/' + repo.name)),
      ])
        .then(function (results) {
          const [dashData2, scenesData] = results
          dashData2._scenes = scenesData.scenes || []
          renderDash(dashData2)
        })
        .catch(function (e) {
          loadError.value = t('load_failed') + ': ' + (e.message || '')
          loaded.value = true
        })
    } else {
      loadError.value = t('dv2.pick_repo_first')
      loaded.value = true
    }
  }
})
onBeforeUnmount(function () {
  uninstallNavGuard()
  window.removeEventListener('grape:repo-change', _onRepoChange)
  document.removeEventListener('click', onDocClick)
  G.window._dashboardEditing = false
})
</script>

<style scoped>
.dbv {
  min-height: 100%;
}
.dbv .loading,
.dbv .error {
  padding: 40px;
  text-align: center;
}
/* Issue #7037：工作区顶部托管不完整提示（细条，不抢主内容） */
.dbv-credhint {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 12px;
  margin-bottom: 10px;
  border-radius: 8px;
  font-size: 12px;
  color: var(--r);
  background: color-mix(in srgb, var(--r) 8%, transparent);
  border: 1px solid color-mix(in srgb, var(--r) 24%, transparent);
}
.dbv-credhint a {
  cursor: pointer;
  text-decoration: underline;
  color: inherit;
}
/* 按钮 */
.ap-btn {
  padding: 7px 18px;
  border-radius: 10px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.2s ease;
  background: var(--c);
  border: 1px solid var(--b);
  color: var(--t);
  font-family: inherit;
}
.ap-btn:hover {
  background: color-mix(in srgb, var(--t) 6%, var(--c));
  border-color: color-mix(in srgb, var(--t) 16%, var(--b));
  color: var(--t);
}
.ap-btn-d {
  border: 1px solid color-mix(in srgb, var(--r) 55%, transparent);
  color: var(--r);
}
.ap-btn-d:hover {
  background: var(--r);
  border-color: var(--r);
  color: var(--on-accent);
}
/* Hero */
.ap-hero {
  background: var(--glass-hero);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border: none;
  border-radius: 18px;
  padding: 24px 32px;
  margin-bottom: 16px;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.04);
}
.ap-hero-row {
  display: flex;
  align-items: center;
  gap: 16px;
}
.ap-hero-icon {
  width: 44px;
  height: 44px;
  border-radius: 12px;
  background: linear-gradient(135deg, #5ac8fa, #0071e3);
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--on-accent);
  font-size: 22px;
  flex-shrink: 0;
}
.ap-hero-title {
  font-size: 17px;
  font-weight: 600;
  color: var(--t);
  letter-spacing: -0.3px;
}
.ap-hero-sub {
  font-size: 12px;
  color: var(--t3);
  margin-top: 3px;
}
.ap-stats {
  display: flex;
  gap: 8px;
  margin-left: auto;
}
.ap-stat {
  text-align: center;
  padding: 8px 18px;
  background: var(--bg);
  border-radius: 12px;
  min-width: 64px;
}
.ap-stat .v {
  font-size: 20px;
  font-weight: 700;
  line-height: 1.1;
}
.ap-stat .l {
  font-size: 10px;
  color: var(--t3);
  margin-top: 2px;
}
.dbv-rolepill {
  display: inline-block;
  white-space: nowrap;
  font-size: 10px;
  font-weight: 500;
  color: var(--a-text);
  background: color-mix(in srgb, var(--a) 16%, transparent);
  padding: 2px 8px;
  border-radius: 999px;
  vertical-align: middle;
  margin-left: 4px;
}
.dbv-rolepill.is-muted {
  color: var(--t2);
  background: var(--bg);
  border: 1px solid var(--b);
}
.dbv-vcs-wrap { position: relative; display: inline-flex; align-items: center; }
.dbv-vcs-wrap-pill { margin-left: 4px; }
.dbv-vcs-wrap-pill .dbv-rolepill { margin-left: 0; }
.dbv-rolepill.is-tip { cursor: help; transition: background .15s ease, box-shadow .15s ease, color .15s ease; }
.dbv-rolepill.is-tip:hover, .dbv-rolepill.is-tip:focus-visible { background: color-mix(in srgb, var(--a) 24%, transparent); box-shadow: 0 0 0 2px color-mix(in srgb, var(--a) 30%, transparent); outline: none; }
.dbv-tipmark { margin-left: 4px; font-size: 10px; opacity: .75; }
.dbv-vcs-hot { cursor: help; border-bottom: 1px dotted var(--t3); outline: none; }
.dbv-vcs-hot:hover, .dbv-vcs-hot:focus-visible { color: var(--t); border-bottom-color: var(--t2); }
.dbv-vcs-tip { position: absolute; top: calc(100% + 8px); left: 0; z-index: 60; display: flex; flex-direction: column; gap: 6px; width: max-content; max-width: min(380px, 80vw); padding: 10px 12px; border-radius: 10px; border: 1px solid var(--b); background: var(--bg); color: var(--t); box-shadow: 0 8px 28px rgba(0,0,0,.18); font-size: 12px; line-height: 1.6; font-weight: 400; opacity: 0; visibility: hidden; pointer-events: none; transition: opacity .15s ease, transform .15s ease; transform: translateY(-3px); }
.dbv-vcs-wrap:hover .dbv-vcs-tip, .dbv-vcs-wrap:focus-within .dbv-vcs-tip { opacity: 1; visibility: visible; transform: translateY(0); }
.dbv-vcs-tip-row b { display: block; color: var(--a-text); font-size: 11px; }
/* host banner */
.dbv-hostbanner {
  display: flex;
  align-items: center;
  gap: 10px;
  background: color-mix(in srgb, var(--y) 14%, transparent);
  backdrop-filter: blur(8px);
  border: none;
  border-radius: 14px;
  padding: 10px 14px;
  margin-bottom: 12px;
  font-size: 13px;
  color: var(--y);
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.04);
}
.dbv-hostbanner.error {
  background: color-mix(in srgb, var(--r) 12%, transparent);
  color: var(--r);
}
.dbv-hostbanner button {
  margin-left: auto;
  background: color-mix(in srgb, var(--y) 15%, transparent);
  color: var(--y);
  border: 1px solid color-mix(in srgb, var(--y) 30%, transparent);
  border-radius: 10px;
  padding: 6px 16px;
  cursor: pointer;
  font-size: 12px;
  font-weight: 600;
}
.dbv-hostbanner button:hover {
  background: var(--y);
  color: var(--on-accent);
}
.dbv-hostbanner.error button {
  color: var(--r);
  border-color: color-mix(in srgb, var(--r) 45%, transparent);
  background: color-mix(in srgb, var(--r) 10%, transparent);
}
.dbv-hostbanner.error button:hover {
  background: var(--r);
  color: var(--on-accent);
}
/* 市场卡 */
.dbv-marketcard {
  margin-bottom: 16px;
  background: color-mix(in srgb, var(--c) 62%, transparent);
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
  border: none;
  border-radius: 18px;
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.05);
}
.dbv-marketrow {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 20px;
}
.dbv-market-t {
  font-size: 14px;
  font-weight: 600;
  color: var(--t);
  margin-bottom: 4px;
}
.dbv-market-d {
  font-size: 12px;
  color: var(--t3);
  line-height: 1.5;
}
/* 场景卡 */
.dbv-scenecard {
  background: color-mix(in srgb, var(--c) 62%, transparent);
  backdrop-filter: blur(16px);
  -webkit-backdrop-filter: blur(16px);
  border: none;
  border-radius: 18px;
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.05);
}
.dbv-scenehead {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 14px;
}
.dbv-scenehead-left {
  display: flex;
  align-items: center;
  gap: 12px;
}
/* 作用域分段：全部 / 个人（个人 = 我创建的 Loop，切档即重拉第一页） */
.dbv-sceneseg {
  display: inline-flex;
  gap: 2px;
  padding: 2px;
  border-radius: 8px;
  background: var(--bg);
}
.dbv-sceneseg button {
  padding: 4px 12px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  font-family: inherit;
  font-size: 12px;
  font-weight: 500;
  color: var(--t2);
  cursor: pointer;
}
.dbv-sceneseg button.on {
  background: var(--c);
  color: var(--t);
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.08);
}
.dbv-sceneseg-cnt {
  margin-left: 2px;
  font-size: 11px;
  color: var(--t3);
}
.dbv-sceneseg button.on .dbv-sceneseg-cnt {
  color: var(--t2);
}
.dbv-scene-count {
  font-size: 10px;
  font-weight: 400;
  color: var(--t2);
  background: var(--bg);
  padding: 2px 8px;
  border-radius: 999px;
  margin-left: 4px;
}
.scn-list {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.scn-row {
  display: flex;
  align-items: center;
  gap: 16px;
  padding: 16px 20px;
  background: color-mix(in srgb, var(--c) 62%, transparent);
  backdrop-filter: blur(16px);
  border: none;
  border-radius: 18px;
  cursor: pointer;
  transition: all 0.25s ease;
  position: relative;
  overflow: hidden;
  box-shadow: 0 1px 4px rgba(0, 0, 0, 0.05);
}
.scn-row:hover {
  background: color-mix(in srgb, var(--c) 82%, transparent);
  box-shadow: 0 3px 16px rgba(0, 0, 0, 0.08);
}
.scn-row.is-default {
  box-shadow: inset 3px 0 0 var(--a), 0 1px 4px rgba(0, 0, 0, 0.05);
}
.dbv-default-badge {
  font-size: 10px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  background: color-mix(in srgb, var(--a) 12%, transparent);
  color: var(--a-text);
  border: 1px solid color-mix(in srgb, var(--a) 35%, transparent);
  white-space: nowrap;
}
.scn-row-icon {
  width: 36px;
  height: 36px;
  border-radius: 10px;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 16px;
  flex-shrink: 0;
  color: var(--on-accent);
  font-weight: 600;
}
.scn-row-name {
  font-size: 15px;
  font-weight: 600;
  color: var(--t);
  white-space: nowrap;
  letter-spacing: -0.2px;
}
.dbv-scene-owner {
  font-size: 10px;
  color: var(--t3);
}
/* Repo-shared pin toggle on the row. */
.scn-pin-toggle {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  padding: 0;
  border-radius: 7px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--t3);
  cursor: pointer;
  transition:
    color 0.15s,
    background 0.15s,
    border-color 0.15s;
}
.scn-pin-toggle:hover {
  color: var(--t);
  background: rgba(127, 127, 127, 0.12);
  border-color: var(--line, rgba(0, 0, 0, 0.12));
}
.scn-pin-toggle.on {
  color: #c77b00;
  background: rgba(255, 159, 10, 0.1);
  border-color: rgba(255, 159, 10, 0.3);
}
.scn-pin-toggle:disabled {
  opacity: 0.4;
  cursor: default;
}
.scn-row-mid {
  flex: 0 1 30%;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.scn-row-desc {
  font-size: 12px;
  color: var(--t3);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-weight: 400;
}
.dbv-scene-descrow {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.scn-row-chain {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  flex: 1 1 auto;
  min-width: 0;
  padding: 0 16px;
}
.scn-row-chain .scn-tag {
  font-size: 12px;
  font-weight: 500;
  padding: 4px 14px;
  border-radius: 999px;
  letter-spacing: 0.1px;
}
.scn-row-chain .scn-arr {
  font-size: 12px;
  color: var(--t3);
  font-weight: 400;
  margin: 0 1px;
}
.scn-branch-tag {
  font-size: 11px;
  font-weight: 500;
  padding: 3px 12px;
  border-radius: 999px;
  background: rgba(142, 142, 147, 0.1);
  color: #8e8e93;
  letter-spacing: 0.1px;
  flex-shrink: 0;
}
.scn-row-right {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-shrink: 0;
}
.dbv-pr-badge {
  font-size: 10px;
  font-weight: 500;
  padding: 3px 10px;
  border-radius: 999px;
  background: rgba(175, 82, 222, 0.1);
  color: #af52de;
  border: 1px solid rgba(175, 82, 222, 0.2);
}
/* 空态 */
.dbv-emp {
  margin-bottom: 16px;
}
/* 头卡（创建/详情） */
.dbv-headcard {
  padding: 20px 24px;
  margin-bottom: 16px;
}
.dbv-headrow {
  display: flex;
  align-items: flex-start;
  gap: 16px;
}
.dbv-scene-icon {
  width: 40px;
  height: 40px;
  border-radius: 10px;
  font-size: 18px;
  background: #8b9db0;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  color: var(--on-accent);
  font-weight: 600;
}
.dbv-headfields {
  flex: 1;
  min-width: 0;
}
.dbv-name-display {
  font-size: 20px;
  font-weight: 700;
  cursor: text;
  padding: 2px 6px;
  margin: -2px -6px 4px;
  border-radius: 6px;
  transition: background 0.15s;
}
.dbv-name-display:hover {
  background: rgba(0, 0, 0, 0.04);
}
.dbv-desc-display {
  font-size: 13px;
  color: var(--t3);
  cursor: text;
  padding: 2px 6px;
  margin: -2px -6px;
  border-radius: 6px;
  transition: background 0.15s;
}
.dbv-desc-display:hover {
  background: rgba(0, 0, 0, 0.04);
}
.dbv-desc-ph {
  color: var(--t3);
  font-style: italic;
}
.dbv-name-input {
  width: 100%;
  font-size: 20px;
  font-weight: 700;
  padding: 4px 8px;
  border: 1px solid #d2d2d7;
  border-radius: 6px;
  outline: none;
  background: var(--c);
  margin-bottom: 6px;
  font-family: inherit;
  color: var(--t);
}
.dbv-desc-input {
  width: 100%;
  font-size: 13px;
  padding: 4px 8px;
  border: 1px solid #d2d2d7;
  border-radius: 6px;
  outline: none;
  background: var(--c);
  color: var(--t3);
  font-family: inherit;
}
.dbv-iconpicker {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
  padding: 8px;
  background: var(--bg);
  border-radius: 10px;
}
.dbv-iconpick {
  font-size: 20px;
  width: 36px;
  height: 36px;
  border-radius: 8px;
  display: flex;
  align-items: center;
  justify-content: center;
  cursor: pointer;
  transition: all 0.15s;
  background: var(--bg);
}
.dbv-iconpick.on {
  background: var(--a);
  color: var(--on-accent);
}
/* 详情卡 */
.det-card-wrap {
  /* 2026-11-16：原为 62% 玻璃 + blur16。场景详情页背景就是 --bg，
     62% 白叠上去与背景几乎同色 → 区块内的 Agent 卡片/相关需求表全都“没有轮廓”。
     改为实心亮面(--c) + 发丝描边，卡片才有可立界的父面。 */
  background: var(--c);
  border: 1px solid var(--hairline);
  border-radius: 18px;
  padding: 24px;
  margin-bottom: 16px;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.06);
}
.dbv-sechead {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 14px;
}
.dbv-sechead h2 {
  font-size: 15px;
  font-weight: 600;
  margin: 0;
}
/* 流程卡 */
.ap-grid {
  display: flex;
  gap: 12px;
  padding: 0;
  overflow-x: auto;
  min-height: 280px;
}
.ap-nd.scope-bad {
  border: 1.5px solid var(--r);
  box-shadow: 0 0 0 3px rgba(255, 59, 48, 0.12);
}
.ap-nd-violation {
  font-size: 10px;
  line-height: 1.4;
  color: var(--r);
  margin-top: 6px;
  text-align: left;
  width: 100%;
}
.ap-nd {
  flex: 1 1 0;
  min-width: 0;
  max-width: 260px;
  min-height: 260px;
  /* 2026-11-16（第二轮，按验收意见）：卡片干脆**无边框**——靠「父面实心 --c、
     卡片回落 --bg」的层次 + 一层软阴影立起来，不再用 1px 描边，避免边缘割裂。
     查看态/编辑态共用同一个 .ap-nd。 */
  /* 2026-11-16（第四轮）：底色再往背景色靠——62% 亮面 + 38% 背景，与面板只差 4~5 级，
     仍可分辨；抬升感留给 hover 的阴影/位移（不动布局）。 */
  background: color-mix(in srgb, var(--c) 62%, var(--bg));
  border: none;
  border-radius: 18px;
  padding: 18px;
  display: flex;
  flex-direction: column;
  transition: all 0.25s ease;
  position: relative;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04);
}
.ap-nd:hover {
  /* 2026-11-16（第三轮）：hover 不再跳到 --c —— 那等于跟父面板同色，卡片直接消失。
     底色只提亮一小档（始终与面板保持可见差值），抬升感交给阴影 + 上浮。 */
  background: color-mix(in srgb, var(--c) 80%, var(--bg));
  box-shadow:
    0 14px 32px rgba(0, 0, 0, 0.14),
    0 3px 8px rgba(0, 0, 0, 0.08);
  transform: translateY(-3px);
}
.ap-nd.off {
  opacity: 0.35;
  filter: grayscale(1);
}
.ap-nd-top {
  width: 36px;
  height: 4px;
  border-radius: 2px;
  margin-bottom: 12px;
}
.ap-nd-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.ap-nd-num {
  width: 22px;
  height: 22px;
  border-radius: 6px;
  font-size: 11px;
  font-weight: 700;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.ap-nd-name {
  font-size: 14px;
  font-weight: 600;
  color: var(--t);
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ap-nd-toggle {
  cursor: pointer;
  font-size: 14px;
  margin-left: auto;
  padding: 2px 6px;
}
.ap-nd-desc {
  font-size: 11px;
  color: var(--t3);
  line-height: 1.5;
  margin-bottom: 10px;
  font-weight: 400;
}
.ap-nd-off-lbl {
  font-size: 10px;
  color: var(--t3);
  margin-bottom: 8px;
}
.ap-nd-hr {
  height: 1px;
  background: var(--hairline);
  margin: 8px 0;
}
.ap-nd-skillbox,
.ap-nd-engbox {
  background: var(--c);
  border: 1px solid var(--hairline);
  border-radius: 10px;
  padding: 8px 10px;
  display: flex;
  flex-direction: column;
  align-items: center;
}
.ap-nd-skillbox {
  margin-bottom: 8px;
}
.ap-nd-engbox {
  flex: 1;
  justify-content: center;
  gap: 6px;
}
.ap-nd-lbl {
  font-size: 8px;
  color: var(--t3);
  text-transform: uppercase;
  letter-spacing: 0.8px;
  margin-bottom: 3px;
}
.ap-nd-none {
  font-size: 11px;
  color: var(--t3);
}
/* #3355：节点插件标签 */
.ap-nd-plugbox {
  flex: 1;
  justify-content: center;
  gap: 6px;
  background: var(--c);
  border: 1px solid var(--hairline);
  border-radius: 10px;
  padding: 8px 10px;
  display: flex;
  flex-direction: column;
  align-items: center;
  margin-bottom: 8px;
}
.ap-nd-plugtags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  justify-content: center;
}
.ap-nd-plugtag {
  font-size: 10px;
  color: var(--a);
  background: rgba(49, 104, 224, 0.08);
  border-radius: 999px;
  padding: 2px 8px;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ap-nd-plugtag.is-pending {
  color: var(--chart-warn, #b45309);
  background: var(--chart-warn-soft, rgba(245, 158, 11, 0.12));
}
.ap-nd-plugpending {
  margin-left: 4px;
  font-size: 9px;
}
.ap-nd-plugdel {
  margin-left: 4px;
  cursor: pointer;
  opacity: 0.6;
}
.ap-nd-plugdel:hover {
  opacity: 1;
}
.dbv-skillname {
  font-size: 11px;
  font-weight: 500;
  color: var(--t);
}
/* 技能触发按钮（2026-11-19 用户口径：不再用下拉框样式，改成跟「选择引擎」同款的文字按钮）。
 * 外观完全复用 .ap-nd-engbtn（透明底 + hairline 描边 + 999px 药丸 + hover 转强调色），
 * 这里只补：随内容变宽、超长省略、未选态更淡。 */
.dbv-skillbtn {
  max-width: 100%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-width: 0;
}
.dbv-skillbtn-t {
  min-width: 0;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.dbv-skillbtn.is-unset {
  color: var(--t3);
}
/* Issue #4041：个人技能「个人技能·所有者」徽标 + 风险条 */
.dbv-skill-badge {
  display: inline-block;
  margin-left: 6px;
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 10px;
  line-height: 16px;
  color: var(--g);
  border: 1px solid var(--g);
  white-space: nowrap;
  vertical-align: middle;
}
/* Issue #5999/#6525：场景节点 Soul —— 弹窗内编辑区、徽标 */

/* ═══ Issue #6525 终版：合并「不绑定技能+自定义 Soul」选项 · 原地大输入框 ═══ */
.skm-soul-input--grow {
  width: 100%;
  min-height: 220px;
  max-height: 60vh;
  resize: vertical;
  font-family: var(--mono, ui-monospace, 'SF Mono', Menlo, Consolas, monospace);
  font-size: 13px;
  line-height: 1.7;
  padding: 14px 16px;
  border: 1px solid var(--line, #ddd);
  border-radius: 10px;
  background: var(--bg, #fafafa);
  color: var(--ink, #222);
  outline: none;
}
.skm-soul-input--grow:focus {
  border-color: var(--r, #b5654d);
  box-shadow: 0 0 0 3px rgba(181, 101, 77, 0.08);
}
.skm-soul-editor {
  display: flex;
  flex-direction: column;
  gap: 8px;
  flex: 1;
  min-height: 0;
}
.skm-soul-editor .dbv-soul-count {
  margin-top: 2px;
}
.skm-row--soul .skm-num {
  color: var(--r, #b5654d);
}

.dbv-soul-input {
  width: 100%;
  box-sizing: border-box;
  border: 1px solid var(--hairline);
  border-radius: 8px;
  background: var(--bg);
  color: var(--t);
  font-size: 11px;
  padding: 6px 8px;
  min-height: 88px;
  resize: vertical;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  line-height: 1.45;
}
.dbv-soul-count {
  font-size: 10px;
  color: var(--t3);
  text-align: right;
}
.dbv-soul-count.over,
.dbv-soul-error {
  color: var(--r);
}
.dbv-soul-error {
  font-size: 10px;
}
.ap-nd-role {
  display: inline-block;
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 10px;
  line-height: 16px;
  border: 1px solid currentColor;
  white-space: nowrap;
  vertical-align: middle;
  flex-shrink: 0;
}
.dbv-soul-badge {
  display: inline-block;
  margin-left: 6px;
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 10px;
  line-height: 16px;
  color: var(--a);
  border: 1px solid var(--a);
  white-space: nowrap;
  vertical-align: middle;
}
.dbv-soul-badge.soul-badge-btn {
  cursor: pointer;
}
.dbv-soul-badge.soul-badge-btn:hover {
  background: color-mix(in srgb, var(--a) 12%, transparent);
}
.skm-soul-editor {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin: 14px 32px 0;
}
.skm-soul-hint {
  font-size: 11.5px;
  color: var(--t3);
  line-height: 1.45;
}
.skm-soul-input {
  flex: 1;
  min-height: 180px;
  max-height: 46vh;
}
.skm-badge {
  display: inline-block;
  margin-left: 8px;
  padding: 0 8px;
  border-radius: 999px;
  font-size: 10px;
  line-height: 16px;
  color: var(--g);
  border: 1px solid var(--g);
  white-space: nowrap;
}
.skm-risk {
  margin: 2px 8px 6px;
  padding: 8px 10px;
  border-radius: 8px;
  font-size: 11px;
  line-height: 1.5;
  color: var(--t2);
  background: color-mix(in srgb, var(--g) 8%, transparent);
  border: 1px solid color-mix(in srgb, var(--g) 35%, transparent);
}
.ap-nd-engbtn {
  font-size: 12px;
  padding: 3px 12px;
  border: 1px solid var(--b);
  border-radius: 10px;
  background: var(--c);
  font-weight: 600;
  color: var(--t);
  cursor: pointer;
}
.ap-nd-engbtn:hover {
  background: color-mix(in srgb, var(--t) 6%, var(--c));
  border-color: color-mix(in srgb, var(--t) 16%, var(--b));
  color: var(--t);
}
.ap-arr {
  font-size: 18px;
  color: var(--a-text);
  font-weight: 700;
  align-self: center;
  margin: 0 4px;
  flex-shrink: 0;
}
/* 引擎徽章 —— :deep 必须：徽章是 v-html 注入的裸 span，无 scope 属性，
   scoped 规则 .dbv-engbadge[data-v-xxx] 匹配不上会退化为纯黑文本（胶囊丢失） */
:deep(.dbv-engbadge) {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11px;
  font-weight: 600;
  padding: 4px 12px;
  border-radius: 999px;
}
:deep(.dbv-engbadge.green) {
  /* 原写法 `var(--g-fill)14` 是无效语法（变量后直接拼两位十六进制），浏览器整条丢弃 → 无底色；
     统一改成 color-mix 派生（浅色 12% / 暗色同值），与 red/gray 口径一致 */
  background: color-mix(in srgb, var(--g) 12%, transparent);
  color: var(--g);
}
:deep(.dbv-engbadge.blue) {
  background: color-mix(in srgb, var(--a) 10%, transparent);
  color: var(--a-text);
}
:deep(.dbv-engbadge.red) {
  background: color-mix(in srgb, var(--r) 8%, transparent);
  color: var(--r);
}
:deep(.dbv-engbadge.gray) {
  background: #86868b14;
  color: var(--t3);
}
/* selector 摘要徽章（广播 · N 个引擎 · M 离线）三态：浅色/暗色各一套。
   浅色值沿用原内联口径（#f0fdf4/#fffbeb/#f5f5f7），暗色换成同色系低透明度底 + 提亮字。 */
:deep(.dbv-engbadge.hit) {
  background: #f0fdf4;
  color: var(--chart-success, #15803d);
}
:deep(.dbv-engbadge.off) {
  background: #fffbeb;
  color: var(--chart-warn, #b45309);
}
:deep(.dbv-engbadge.zero) {
  background: #f5f5f7;
  color: #6b7280;
}
/* 暗色：用整段 :global(...) 包裹（:global 与 :deep 叠用会产出不可控选择器） */
:global([data-theme-mode='dark'] .dbv-engbadge.hit) {
  background: rgba(48, 209, 88, 0.18);
  color: #30d158;
}
:global([data-theme-mode='dark'] .dbv-engbadge.off) {
  background: rgba(255, 159, 10, 0.18);
  color: #ff9f0a;
}
:global([data-theme-mode='dark'] .dbv-engbadge.zero) {
  background: rgba(235, 235, 245, 0.1);
  color: #aeaeb2;
}
@media (prefers-color-scheme: dark) {
  :global([data-theme-mode='auto'] .dbv-engbadge.hit) {
    background: rgba(48, 209, 88, 0.18);
    color: #30d158;
  }
  :global([data-theme-mode='auto'] .dbv-engbadge.off) {
    background: rgba(255, 159, 10, 0.18);
    color: #ff9f0a;
  }
  :global([data-theme-mode='auto'] .dbv-engbadge.zero) {
    background: rgba(235, 235, 245, 0.1);
    color: #aeaeb2;
  }
}
/* Issue #3508：健康分不足（介于健康与不可达之间的黄色告警档） */
:deep(.dbv-engbadge.yellow) {
  background: color-mix(in srgb, var(--c-warning) 10%, transparent);
  color: var(--c-warning);
}
/* Issue #3508：节点引擎健康双指标行 */
:deep(.dbv-enghealth) {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 4px;
}
/* Issue #3508：健康加载失败兜底（可重试，不白屏） */
.dbv-enghealth-err {
  font-size: 12px;
  color: var(--r);
  margin-top: 4px;
  display: flex;
  align-items: center;
  gap: 8px;
}
.dbv-enghealth-err a {
  color: var(--a-text);
  cursor: pointer;
  text-decoration: underline;
}
/* PR 订阅 */
.dbv-prsub {
  padding: 16px 24px;
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.dbv-prsub-t {
  font-size: 13px;
  font-weight: 600;
  color: var(--t);
}
.dbv-prsub-d {
  font-size: 11px;
  color: var(--t3);
  margin-top: 3px;
  line-height: 1.5;
}
.dbv-switch {
  width: 44px;
  height: 26px;
  border-radius: 999px;
  background: var(--hairline);
  cursor: pointer;
  transition: background 0.2s;
  position: relative;
  flex-shrink: 0;
  margin-left: 16px;
  display: inline-block;
}
.dbv-switch.on {
  background: var(--g-fill);
}
.dbv-knob {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  /* 旋钮固定白：暗色下要压在浅色轨道上才看得见（不随 --c 翻转） */
  background: var(--on-accent);
  position: absolute;
  top: 2px;
  left: 2px;
  transition: left 0.2s;
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.2);
}
.dbv-switch.on .dbv-knob {
  left: 20px;
}
/* 高级选项 */
.adv-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--s-3);
  padding: var(--s-3) 0;
  border-bottom: 1px solid rgba(0, 0, 0, 0.04);
}
.adv-label {
  font-size: 12px;
  font-weight: 600;
  color: var(--t3);
  min-width: 80px;
  flex-shrink: 0;
}
.adv-select {
  flex: 1;
  max-width: 280px;
  padding: 7px 12px;
  border: 1px solid var(--hairline);
  border-radius: 10px;
  font-size: 13px;
  background: var(--bg);
  color: var(--t);
  outline: none;
  cursor: pointer;
  font-family: inherit;
}

.dbv-newbranch {
  padding: var(--s-2) 0 var(--s-1) 92px;
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--s-2);
}
.dbv-nb-input {
  flex: 1 1 var(--s-6);
  min-width: 0;
  padding: var(--s-2) var(--s-3);
  border: 1px solid var(--hairline);
  border-radius: var(--r-control);
  font-size: var(--f-body);
  outline: none;
  background: var(--bg);
  font-family: inherit;
  color: var(--t);
}
.dbv-branch-searchwrap,
.dbv-nb-searchwrap {
  position: relative;
  display: flex;
  align-items: center;
  flex: 1 1 var(--s-6);
  min-width: 0;
}
.dbv-branch-search,
.dbv-nb-search {
  width: 100%;
  min-width: 0;
  padding: var(--s-2) var(--s-5) var(--s-2) var(--s-3);
  border: 1px solid var(--hairline);
  border-radius: var(--r-control);
  font-size: var(--f-body);
  outline: none;
  background: var(--bg);
  font-family: inherit;
  color: var(--t);
}
.dbv-branch-search-clear,
.dbv-nb-search-clear {
  position: absolute;
  right: var(--s-1);
  top: 50%;
  transform: translateY(-50%);
  border: none;
  background: transparent;
  cursor: pointer;
  color: var(--t3);
  font-size: var(--f-caption);
  line-height: 1;
}
.dbv-nb-sel {
  width: 120px;
  padding: 7px 12px;
  border: 1px solid var(--hairline);
  border-radius: 10px;
  font-size: 13px;
  background: var(--bg);
  outline: none;
  cursor: pointer;
  font-family: inherit;
}
@media (max-width: 720px) {
  .dbv-newbranch {
    padding-left: 0;
  }
  .dbv-branch-searchwrap,
  .dbv-nb-searchwrap {
    flex-basis: 100%;
  }
  .adv-select {
    max-width: none;
  }
}
.dbv-advsec {
  padding: 12px 0 4px;
}
.dbv-advsep {
  border-top: 1px solid rgba(0, 0, 0, 0.04);
  margin-top: 12px;
}
.dbv-advsec-hd {
  display: flex;
  align-items: center;
  justify-content: flex-start;
  gap: 8px;
  margin-bottom: 4px;
}
.dbv-detect-btn {
  font-size: 12px;
  padding: 4px 12px;
  border-radius: 10px;
  white-space: nowrap;
}

.dbv-cf-pager {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  margin-left: auto;
}
.dbv-pg-group {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border-radius: 999px;
  background: var(--c);
  border: 1px solid var(--b);
  box-shadow: 0 1px 2px rgba(16, 23, 36, 0.05);
}
.dbv-pg-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  padding: 0;
  border: 0;
  border-radius: 999px;
  background: transparent;
  color: var(--t2);
  cursor: pointer;
  transition: background 0.16s ease, color 0.16s ease;
}
.dbv-pg-btn:hover:not(:disabled) {
  background: var(--bg);
  color: var(--a);
}
.dbv-pg-btn:active:not(:disabled) {
  background: var(--b);
}
.dbv-pg-btn:disabled {
  opacity: 0.3;
  cursor: not-allowed;
}
.dbv-pg-info {
  padding: 0 8px;
  font-size: 12px;
  color: var(--t3);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.dbv-pg-info b {
  color: var(--t);
  font-weight: 600;
}
.dbv-cf-actions {
  display: flex;
  align-items: center;
  justify-content: flex-start;
  gap: 8px;
  margin-top: 8px;
}
/* 两个按钮同高同基线，避免一高一低 */
.dbv-cf-actions .dbv-detect-btn,
.dbv-cf-actions .dbv-addbtn-sm {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 32px;
  margin: 0;
  padding: 0 12px;
  line-height: 1;
}
.dbv-advsec-t {
  font-size: 12px;
  font-weight: 600;
  color: var(--t3);
  margin-bottom: 8px;
}
.dbv-hint-link { color: var(--a-text); cursor: pointer; text-decoration: underline; text-underline-offset: 2px; }
.dbv-hint-link:hover { color: var(--ah); }
.dbv-advsec-d {
  font-size: 11px;
  color: #a1a1a6;
  margin-bottom: 8px;
  line-height: 1.5;
}
.dbv-cflist {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.dbv-cfrow {
  display: flex;
  gap: 8px;
  align-items: center;
  flex-wrap: wrap;
}
.dbv-cfkey {
  flex: 0 0 140px;
  padding: 7px 12px;
  border: 1px solid var(--hairline);
  border-radius: 10px;
  font-size: 12px;
  outline: none;
  background: var(--bg);
  font-family: inherit;
  color: var(--t);
}
.dbv-cfkey-static {
  flex: 0 0 140px;
  font-weight: 600;
  color: var(--t);
  font-size: 12px;
}
.dbv-cfval {
  flex: 1;
  padding: 7px 12px;
  border: 1px solid var(--hairline);
  border-radius: 10px;
  font-size: 12px;
  outline: none;
  background: var(--bg);
  font-family: inherit;
  color: var(--t);
}
.cf-invalid {
  border-color: var(--r, #dc3545) !important;
}
.dbv-cfeye {
  border: 1px solid var(--hairline);
  background: var(--bg);
  border-radius: 999px;
  width: 28px;
  height: 28px;
  padding: 0;
  font-size: 14px;
  cursor: pointer;
  color: var(--t3);
  flex-shrink: 0;
}
.dbv-cfdel {
  width: 28px;
  height: 28px;
  border-radius: 999px;
  border: none;
  background: rgba(255, 59, 48, 0.08);
  color: var(--r);
  cursor: pointer;
  font-size: 14px;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.dbv-cfdel:hover {
  background: rgba(255, 59, 48, 0.15);
}
.dbv-cfscope {
  display: inline-flex;
  gap: 2px 8px;
  align-items: center;
  flex-wrap: wrap;
}
.dbv-scope-lbl {
  font-size: 11px;
  color: var(--t3);
  display: inline-flex;
  align-items: center;
  gap: 2px;
  white-space: nowrap;
  cursor: pointer;
}
.dbv-addbtn-sm {
  margin-top: 8px;
  font-size: 11px;
}
/* 关联仓库 */
/* Issue #4962：项目名称搜索框 + 关注优先选项 */
.dbv-lrsearchwrap {
  position: relative;
  display: flex;
  align-items: center;
  margin-bottom: 8px;
}
.dbv-lrsearch {
  width: 100%;
  min-width: 0;
  padding: 8px 32px 8px 12px;
  border: 1px solid var(--hairline);
  border-radius: 10px;
  font-size: 12px;
  outline: none;
  background: var(--bg);
  font-family: inherit;
  color: var(--t);
}
.dbv-lrrow {
  display: flex;
  gap: 8px;
  align-items: center;
}
/* 关联仓库下拉：沿用下拉组件的浮层，但行内宽度固定，不抢分支下拉的位置 */
.dbv-lrrow .dbv-lrrepo.agss {
  flex: 0 0 220px;
  max-width: 220px;
}
.dbv-lrrepo {
  flex: 0 0 200px;
  padding: 8px 12px;
  border: 1px solid var(--hairline);
  border-radius: 10px;
  font-size: 12px;
  background: var(--bg);
  color: var(--t);
  outline: none;
  cursor: pointer;
  font-family: inherit;
}
.dbv-lrbranch {
  flex: 1;
  padding: 8px 12px;
  border: 1px solid var(--hairline);
  border-radius: 10px;
  font-size: 12px;
  background: var(--bg);
  color: var(--t);
  outline: none;
  cursor: pointer;
  font-family: inherit;
}
/* 流水线表 */
.pl-stat {
  text-align: center;
  padding: 8px 16px;
  background: var(--bg);
  border: 1px solid var(--b);
  border-radius: 14px;
  min-width: 64px;
}
.pl-stat .v {
  font-size: 18px;
  font-weight: 700;
  line-height: 1.1;
}
.pl-stat .l {
  font-size: 10px;
  color: var(--t3);
  margin-top: 2px;
}
.pl-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
}
.pl-table th {
  text-align: left;
  padding: 10px 14px;
  font-weight: 500;
  color: var(--t3);
  border-bottom: 1px solid var(--hairline);
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 0.4px;
}
.pl-table td {
  padding: 10px 14px;
  border-bottom: 1px solid var(--hairline);
}
.dbv-piperow {
  cursor: pointer;
  transition: background 0.12s;
}
.dbv-piperow:hover td {
  background: rgba(0, 0, 0, 0.02);
}
.dbv-pipepager {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 0;
  font-size: 12px;
  color: var(--t3);
}
/* ═══ 技能选择弹窗（2026-11-18 · 保时捷/香奈儿式排版 + 明确的可点框）═══
 * 三层底色，一眼看清「哪里能点」：
 *   ① 弹窗面板 var(--c) 实心面（不再透出页面，避免底色发灰）
 *   ② 列表底槽 var(--bg) + 内描边 hairline，框住可滚动区域
 *   ③ 每一行是 var(--c) 的圆角小卡 + 1px 描边；hover 描边转强调色，选中再加 3px 左缘实心条
 * 排版仍是编辑式：微字距小标 + 负字距大标题 + tabular 规格行 + 单一实心 CTA。
 * 滚动条与全局同一几何（6px / 圆角 3px），只是把颜色换成主题感知的 t3 透明度，
 * 避免全局 rgba(0,0,0,.15) 在暗色玻璃上几乎看不见。 */
.dbv-skillmodal {
  width: min(620px, calc(100vw - 32px));
  max-height: min(88vh, 780px);
  display: flex;
  flex-direction: column;
  background: var(--c);
  border: 1px solid var(--hairline);
  border-radius: 18px;
  box-shadow:
    0 32px 80px rgba(0, 0, 0, 0.32),
    0 2px 10px rgba(0, 0, 0, 0.14);
  overflow: hidden;
}
.dbv-skillmodal--wide {
  width: min(980px, calc(100vw - 32px));
}
.skm-toolbar {
  display: flex;
  flex-direction: column;
  gap: 10px;
  flex-shrink: 0;
}
.skm-tabs {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 0 32px;
  flex-wrap: wrap;
}
.skm-tab {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 11px;
  border-radius: 999px;
  border: 1px solid var(--hairline);
  background: transparent;
  color: var(--t3);
  font-size: 11.5px;
  font-family: inherit;
  cursor: pointer;
  transition: all 0.15s ease;
}
.skm-tab:hover {
  color: var(--t);
  border-color: color-mix(in srgb, var(--a) 35%, var(--hairline));
}
.skm-tab.on {
  color: var(--a-text);
  border-color: color-mix(in srgb, var(--a) 55%, transparent);
  background: color-mix(in srgb, var(--a) 10%, var(--c));
  font-weight: 600;
}
.skm-tab-count {
  font-size: 10.5px;
  opacity: 0.78;
  font-variant-numeric: tabular-nums;
}
.skm-well.skm-split {
  display: grid;
  grid-template-columns: minmax(0, 1.05fr) minmax(0, 0.95fr);
  grid-template-rows: minmax(0, 1fr);
  gap: 0;
  min-height: 0;
}
.skm-well.skm-split > .skm-list,
.skm-well.skm-split > .skm-preview {
  min-width: 0;
  min-height: 0;
  height: 100%;
  box-sizing: border-box;
}
.skm-preview {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  border-left: 1px solid var(--hairline);
  background: color-mix(in srgb, var(--t) 2.5%, var(--c));
  padding: 18px 22px;
  overflow: hidden;
  box-sizing: border-box;
}
.skm-pv-head {
  flex-shrink: 0;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--hairline);
}
.skm-pv-title-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.skm-pv-title {
  font-size: 15px;
  font-weight: 600;
  color: var(--t);
}
.skm-pv-id {
  margin-top: 3px;
  font-size: 11.5px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  color: var(--t3);
}
.skm-pv-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 10px;
}
.skm-pv-chip {
  font-size: 10.5px;
  padding: 2px 8px;
  border-radius: 6px;
  background: color-mix(in srgb, var(--t) 6%, transparent);
  color: var(--t2, var(--t));
}
.skm-pv-desc {
  margin: 10px 0 0;
  font-size: 12px;
  line-height: 1.55;
  color: var(--t2, var(--t));
}
.skm-pv-body {
  display: flex;
  flex-direction: column;
  flex: 1;
  min-height: 0;
  margin-top: 12px;
}
.skm-pv-section-label {
  flex-shrink: 0;
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.14em;
  text-transform: uppercase;
  color: var(--t3);
  margin-bottom: 8px;
}
.skm-pv-md-wrap {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  border: 1px solid var(--hairline);
  border-radius: 10px;
  background: var(--c);
  padding: 12px;
}
.skm-pv-md {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--t);
  word-break: break-word;
}
.skm-pv-md--rendered :deep(h1),
.skm-pv-md--rendered :deep(h2),
.skm-pv-md--rendered :deep(h3),
.skm-pv-md--rendered :deep(h4) {
  margin: 12px 0 6px;
  font-weight: 600;
  line-height: 1.35;
  color: var(--t);
}
.skm-pv-md--rendered :deep(h1) {
  font-size: 14px;
}
.skm-pv-md--rendered :deep(h2) {
  font-size: 13px;
}
.skm-pv-md--rendered :deep(h3),
.skm-pv-md--rendered :deep(h4) {
  font-size: 12px;
}
.skm-pv-md--rendered :deep(p) {
  margin: 6px 0;
}
.skm-pv-md--rendered :deep(ul),
.skm-pv-md--rendered :deep(ol) {
  margin: 6px 0;
  padding-left: 18px;
}
.skm-pv-md--rendered :deep(li) {
  margin: 3px 0;
}
.skm-pv-md--rendered :deep(code) {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 11px;
  padding: 1px 4px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--t) 7%, transparent);
}
.skm-pv-md--rendered :deep(pre) {
  margin: 8px 0;
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid var(--hairline);
  background: color-mix(in srgb, var(--t) 4%, var(--c));
  overflow-x: auto;
}
.skm-pv-md--rendered :deep(pre code) {
  padding: 0;
  background: transparent;
}
.skm-pv-md--rendered :deep(blockquote) {
  margin: 8px 0;
  padding: 4px 10px;
  border-left: 2px solid var(--hairline);
  color: var(--t2, var(--t));
}
.skm-pv-md--rendered :deep(a) {
  color: var(--a-text);
}
.skm-pv-md--rendered :deep(table) {
  width: 100%;
  border-collapse: collapse;
  margin: 8px 0;
  font-size: 11.5px;
}
.skm-pv-md--rendered :deep(th),
.skm-pv-md--rendered :deep(td) {
  border: 1px solid var(--hairline);
  padding: 5px 8px;
  text-align: left;
  vertical-align: top;
}
.skm-pv-md--rendered :deep(th) {
  background: color-mix(in srgb, var(--t) 5%, transparent);
  color: var(--t2, var(--t));
  font-weight: 600;
}
.skm-pv-md--rendered :deep(.skm-pv-fm th) {
  width: 110px;
  white-space: nowrap;
}
.skm-pv-md-raw {
  margin: 0;
  font-size: 11.5px;
  line-height: 1.55;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  white-space: pre-wrap;
  word-break: break-word;
}
.skm-pv-state {
  font-size: 12px;
  color: var(--t3);
  padding: 16px 0;
}
.skm-pv-state--muted {
  opacity: 0.85;
}
.skm-pv-empty {
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  color: var(--t3);
  text-align: center;
  padding: 20px;
}
.skm-pv-empty-icon {
  font-size: 20px;
  opacity: 0.45;
}
.skm-pv-empty-text {
  font-size: 12px;
  line-height: 1.5;
  max-width: 220px;
}
.skm-scope-pill {
  flex-shrink: 0;
  font-size: 10px;
  font-weight: 600;
  line-height: 1;
  padding: 3px 6px;
  border-radius: 999px;
  border: 1px solid transparent;
}
.skm-scope-pill--official {
  color: var(--t2, var(--t));
  background: color-mix(in srgb, var(--t) 6%, transparent);
  border-color: var(--hairline);
}
.skm-scope-pill--repo {
  color: var(--a-text);
  background: color-mix(in srgb, var(--a) 10%, transparent);
  border-color: color-mix(in srgb, var(--a) 30%, transparent);
}
.skm-scope-pill--user {
  color: var(--chart-warn);
  background: var(--chart-warn-soft);
  border-color: color-mix(in srgb, var(--chart-warn) 35%, transparent);
}
@media (max-width: 820px) {
  .skm-well.skm-split {
    grid-template-columns: 1fr;
    grid-template-rows: minmax(0, 1fr) minmax(180px, 38%);
  }
  .skm-preview {
    border-left: none;
    border-top: 1px solid var(--hairline);
  }
}
.skm-head {
  padding: 30px 32px 0;
  flex-shrink: 0;
}
.skm-kicker {
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.34em;
  color: var(--t3);
  text-transform: uppercase;
}
.skm-title {
  margin: 13px 0 0;
  font-size: 26px;
  font-weight: 600;
  letter-spacing: -0.9px;
  line-height: 1.1;
  color: var(--t);
}
.skm-sub {
  display: flex;
  align-items: baseline;
  gap: 8px;
  margin-top: 10px;
  font-size: 12px;
  color: var(--t3);
}
.skm-agent {
  font-weight: 500;
  color: var(--t2, var(--t));
  letter-spacing: 0.02em;
}
.skm-dash {
  opacity: 0.45;
}
.skm-count {
  font-size: 15px;
  font-weight: 600;
  color: var(--t);
  font-variant-numeric: tabular-nums;
  letter-spacing: -0.02em;
}
.skm-unit {
  font-size: 10px;
  letter-spacing: 0.2em;
  color: var(--t3);
}
.skm-search {
  position: relative;
  margin: 18px 32px 0;
  flex-shrink: 0;
}
.skm-search::after {
  content: '';
  position: absolute;
  left: 0;
  right: 0;
  bottom: 0;
  height: 1px;
  background: var(--hairline);
  transition: background 0.2s ease;
}
.skm-search:focus-within::after {
  background: var(--a);
}
.skm-input {
  width: 100%;
  box-sizing: border-box;
  border: 1px solid var(--hairline);
  border-radius: 10px;
  background: var(--bg);
  color: var(--t);
  font-family: inherit;
  font-size: 13px;
  letter-spacing: 0.01em;
  padding: 10px 28px 10px 12px;
  outline: none;
}
.skm-input::placeholder {
  color: var(--t3);
  letter-spacing: 0.06em;
}
.skm-search:focus-within .skm-input {
  border-color: var(--a);
  background: var(--c);
}
.skm-qclear {
  position: absolute;
  right: 10px;
  top: 50%;
  transform: translateY(-50%);
  font-size: 11px;
  line-height: 1;
  color: var(--t3);
  cursor: pointer;
  padding: 3px;
}
.skm-qclear:hover {
  color: var(--t);
}
/* 底槽：把可滚动区域框出来 */
.skm-well {
  flex: 1;
  min-height: 0;
  display: flex;
  margin: 14px 32px 0;
  border: 1px solid var(--hairline);
  border-radius: 14px;
  background: var(--bg);
  overflow: hidden;
}
.skm-list {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 8px 8px 14px;
  scrollbar-width: thin;
  scrollbar-color: color-mix(in srgb, var(--t3) 45%, transparent) transparent;
}
.skm-list::-webkit-scrollbar {
  width: 6px;
}
.skm-list::-webkit-scrollbar-track {
  background: transparent;
}
.skm-list::-webkit-scrollbar-thumb {
  background: color-mix(in srgb, var(--t3) 45%, transparent);
  border-radius: 3px;
}
.skm-list::-webkit-scrollbar-thumb:hover {
  background: color-mix(in srgb, var(--t3) 68%, transparent);
}
/* 每一行 = 明确可点的小卡 */
.skm-row {
  width: 100%;
  display: flex;
  align-items: flex-start;
  gap: 14px;
  padding: 12px 14px;
  margin: 0 0 8px;
  border: 1px solid var(--hairline);
  border-radius: 12px;
  background: var(--c);
  text-align: left;
  cursor: pointer;
  font-family: inherit;
  transition:
    border-color 0.16s ease,
    background 0.16s ease,
    box-shadow 0.16s ease;
}
.skm-row:last-child {
  margin-bottom: 0;
}
.skm-row:hover {
  border-color: color-mix(in srgb, var(--a) 40%, var(--hairline));
  background: var(--hover-card, var(--c));
}
.skm-row:focus-visible {
  outline: 2px solid var(--a);
  outline-offset: 2px;
}
.skm-row.on {
  border-color: color-mix(in srgb, var(--a) 62%, transparent);
  background: color-mix(in srgb, var(--a) 7%, var(--c));
  box-shadow: inset 3px 0 0 var(--a);
}
.skm-row--none {
  background: transparent;
  border-style: dashed;
}
.skm-row--none:hover {
  background: var(--hover-card, var(--c));
}
.skm-num {
  flex-shrink: 0;
  width: 22px;
  font-size: 10px;
  letter-spacing: 0.08em;
  color: var(--t3);
  font-variant-numeric: tabular-nums;
}
.skm-body {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 3px;
}
.skm-line1 {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px 8px;
  min-width: 0;
}
.skm-name {
  font-size: 13.5px;
  font-weight: 500;
  letter-spacing: -0.1px;
  color: var(--t);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  transition: color 0.16s ease;
}
.skm-row.on .skm-name {
  font-weight: 600;
  color: var(--a-text);
}
.skm-alias {
  flex-shrink: 0;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 9.5px;
  letter-spacing: 0.12em;
  text-transform: uppercase;
  color: var(--t3);
}
.skm-desc {
  font-size: 11.5px;
  color: var(--t3);
  line-height: 1.45;
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  overflow: hidden;
  overflow-wrap: anywhere;
}
.skm-tick {
  flex-shrink: 0;
  width: 16px;
  text-align: right;
  font-size: 12px;
  font-weight: 700;
  color: var(--a-text);
}
.skm-row.on .skm-tick::after {
  content: '✓';
}
.skm-group {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 14px 8px 8px;
}
.skm-group:first-child {
  padding-top: 6px;
}
.skm-glabel {
  flex-shrink: 0;
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.28em;
  color: var(--t3);
}
.skm-gline {
  flex: 1;
  height: 1px;
  background: var(--hairline);
}
.skm-gcount {
  flex-shrink: 0;
  font-size: 10px;
  letter-spacing: 0.12em;
  color: var(--t3);
  font-variant-numeric: tabular-nums;
}
.skm-empty {
  padding: 44px 0;
  text-align: center;
  font-size: 11.5px;
  letter-spacing: 0.16em;
  color: var(--t3);
}
.skm-foot {
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  padding: 16px 32px 20px;
}
.skm-ghost {
  border: 1px solid var(--b);
  background: var(--c);
  color: var(--t);
  font-family: inherit;
  font-size: 12.5px;
  font-weight: 600;
  letter-spacing: 0.06em;
  padding: 9px 16px;
  border-radius: 10px;
  cursor: pointer;
  transition:
    color 0.16s ease,
    background 0.16s ease,
    border-color 0.16s ease;
}
.skm-ghost:hover {
  color: var(--t);
  border-color: color-mix(in srgb, var(--t) 16%, var(--b));
  background: color-mix(in srgb, var(--t) 6%, var(--c));
}
.skm-cta {
  border: none;
  background: var(--t);
  color: var(--c);
  font-family: inherit;
  font-size: 12.5px;
  font-weight: 600;
  letter-spacing: 0.1em;
  padding: 10px 28px;
  border-radius: 10px;
  cursor: pointer;
  box-shadow: none;
  transition:
    transform 0.16s ease,
    box-shadow 0.16s ease,
    background 0.16s ease;
}
.skm-cta:hover {
  background: color-mix(in srgb, var(--t) 82%, var(--c));
  transform: translateY(-1px);
  box-shadow: none;
}
.skm-cta:active {
  transform: translateY(0) scale(0.99);
}
@media (max-width: 640px) {
  .skm-head {
    padding: 24px 20px 0;
  }
  .skm-search {
    margin: 14px 20px 0;
  }
  .skm-well {
    margin: 12px 20px 0;
  }
  .skm-foot {
    padding: 14px 20px 18px;
  }
  .skm-title {
    font-size: 22px;
  }
}
@media (prefers-reduced-motion: reduce) {
  .skm-row,
  .skm-name,
  .skm-cta,
  .skm-ghost,
  .skm-search::after {
    transition: none !important;
  }
}
/* 引擎弹窗 */
.rtv-modal-ov {
  position: fixed;
  inset: 0;
  z-index: 1001;
  background: rgba(0, 0, 0, 0.4);
  display: flex;
  align-items: center;
  justify-content: center;
}

/* ── Issue #1208 selector 两模式弹窗 ── */
.dbv-engmodes {
  display: flex;
  gap: 18px;
  align-items: center;
  flex-shrink: 0;
  margin-bottom: 10px;
  padding: 10px 12px;
  background: var(--bg, #f5f5f7);
  border-radius: 12px;
}
.dbv-engmodes label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  font-size: 12px;
  font-weight: 400;
  color: var(--t1, var(--t, #1d1d1f));
}
.dbv-engmodes label.on {
  font-weight: 600;
  color: var(--a, #0071e3);
}
.dbv-engmodes input {
  accent-color: var(--a, #0071e3);
}
.dbv-selpanel {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
}
.dbv-selhint {
  font-size: 11.5px;
  color: var(--t3, #86868b);
  line-height: 1.6;
  margin-bottom: 8px;
  flex-shrink: 0;
}
.dbv-selsummary {
  font-size: 12.5px;
  font-weight: 600;
  margin-bottom: 8px;
}
.dbv-selgroup {
  margin-bottom: 8px;
}
.dbv-selgroup-t {
  font-size: 12px;
  color: var(--t3, #86868b);
  letter-spacing: 0.5px;
  margin-bottom: 6px;
}
.dbv-selgroup-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.dbv-selchip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 5px 12px;
  border-radius: 999px;
  font-size: 12.5px;
  cursor: pointer;
  /* 2026-11-18：浅色保持原值不动，暗色另给覆盖块（暗色下不再是一排亮白药丸） */
  border: 1px solid #e8e8ed;
  color: var(--t1, var(--t, #1d1d1f));
  background: #f5f5f7;
  font-weight: 500;
}
/* 暗色：实例/标签面板的选项药丸跟随暗色卡片（浅色值上面一条保持原样） */
:global([data-theme-mode='dark'] .dbv-selchip) {
  border-color: #3a3a3c;
  background: #1e1e20;
  color: #fff;
}
@media (prefers-color-scheme: dark) {
  :global([data-theme-mode='auto'] .dbv-selchip) {
    border-color: #3a3a3c;
    background: #1e1e20;
    color: #fff;
  }
}
.dbv-selchip.on {
  border-color: #5e5ce6;
  color: #fff;
  background: #5e5ce6;
}
.dbv-selchip input {
  display: none;
}
.dbv-selclearrow {
  display: flex;
  justify-content: flex-end;
  margin: 2px 0 6px;
}
.dbv-selclear {
  cursor: pointer;
  font-size: 11.5px;
  padding: 3px 10px;
  border-radius: 999px;
  border: 1px solid #e8e8ed;
  color: var(--t3, #86868b);
  background: #f5f5f7;
  font-weight: 500;
}
.dbv-selclear:hover {
  color: #d32f2f;
}
/* 暗色：清除已选标签药丸（浅色值上面保持原样）——浅底在暗色弹窗里过亮、灰字看不清 */
:global([data-theme-mode='dark'] .dbv-selclear) {
  border-color: #3a3a3c;
  background: rgba(255, 255, 255, 0.06);
  color: #d1d1d6;
}
:global([data-theme-mode='dark'] .dbv-selclear:hover) {
  color: #ff453a;
  border-color: rgba(255, 69, 58, 0.45);
}
@media (prefers-color-scheme: dark) {
  :global([data-theme-mode='auto'] .dbv-selclear) {
    border-color: #3a3a3c;
    background: rgba(255, 255, 255, 0.06);
    color: #d1d1d6;
  }
  :global([data-theme-mode='auto'] .dbv-selclear:hover) {
    color: #ff453a;
    border-color: rgba(255, 69, 58, 0.45);
  }
}
.dbv-selprevtitle {
  margin-top: 8px;
  margin-bottom: 4px;
  font-size: 12px;
  color: var(--t3, #86868b);
  letter-spacing: 0.5px;
}
.dbv-selprevempty {
  padding: 12px 0;
  text-align: center;
  color: var(--t3, #86868b);
  font-size: 12px;
}
.dbv-secwrap {
  border: 1px solid #e8e8ed;
  border-radius: 12px;
  margin-top: 10px;
  overflow: hidden;
}
.dbv-sechead2 {
  display: flex;
  align-items: center;
  gap: 8px;
  cursor: pointer;
  user-select: none;
  padding: 8px 12px;
}
.dbv-secarrow {
  width: 24px;
  height: 24px;
  border-radius: 50%;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 15px;
  line-height: 1;
  flex-shrink: 0;
  color: var(--t1, var(--t, #1d1d1f));
  font-weight: 700;
}
.dbv-sectitle {
  font-size: 12.5px;
  font-weight: 600;
}
.dbv-seccollapsed {
  font-size: 11.5px;
  color: var(--t3, #86868b);
}
.dbv-seccount {
  margin-left: auto;
  font-size: 11.5px;
  color: var(--t3, #86868b);
}
.dbv-secbody {
  padding: 2px 10px 8px;
}
.dbv-secgroupt {
  margin-top: 12px;
  margin-bottom: 4px;
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0.5px;
}
.dbv-prevrow {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 12px 16px;
  border-radius: 14px;
  background: #f5f5f7;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
  margin-bottom: 4px;
}
.dbv-prevrow.off {
  background: #fffbeb;
  border: 1px solid #fde68a;
}
.dbv-prevrow.hit .dbv-prevname {
  color: var(--t1, var(--t, #1d1d1f));
}
/* 三组命中预览：状态类承载配色（浅色值与原内联值逐字一致） */
.dbv-secwrap.hit {
  border-color: #bbf7d0;
  background: #f0fdf4;
}
.dbv-secwrap.offline {
  border-color: #fde68a;
  background: #fffbeb;
}
.dbv-secwrap.miss {
  border-color: #e8e8ed;
  background: #fafafa;
}
.dbv-sectitle.hit {
  color: var(--chart-success, #15803d);
}
.dbv-sectitle.offline {
  color: var(--chart-warn, #b45309);
}
.dbv-sectitle.miss {
  color: #6b7280;
}
.dbv-secgroupt.hit {
  color: #34c759;
}
.dbv-secgroupt.offline {
  color: var(--chart-warn, #b45309);
}
.dbv-secgroupt.miss {
  color: #86868b;
}
/* 暗色档：三组预览与行卡片（用户 2026-11-18：暗色下这三组没有暗夜效果） */
:global([data-theme-mode='dark'] .dbv-secwrap.hit) {
  border-color: rgba(48, 209, 88, 0.32);
  background: rgba(48, 209, 88, 0.1);
}
:global([data-theme-mode='dark'] .dbv-secwrap.offline) {
  border-color: rgba(255, 159, 10, 0.32);
  background: rgba(255, 159, 10, 0.1);
}
:global([data-theme-mode='dark'] .dbv-secwrap.miss) {
  border-color: rgba(235, 235, 245, 0.16);
  background: rgba(235, 235, 245, 0.05);
}
:global([data-theme-mode='dark'] .dbv-sectitle.hit),
:global([data-theme-mode='dark'] .dbv-secgroupt.hit) {
  color: #30d158;
}
:global([data-theme-mode='dark'] .dbv-sectitle.offline),
:global([data-theme-mode='dark'] .dbv-secgroupt.offline),
:global([data-theme-mode='dark'] .dbv-prevmarkoff) {
  color: #ff9f0a;
}
:global([data-theme-mode='dark'] .dbv-sectitle.miss),
:global([data-theme-mode='dark'] .dbv-secgroupt.miss) {
  color: #aeaeb2;
}
:global([data-theme-mode='dark'] .dbv-prevrow) {
  background: rgba(255, 255, 255, 0.04);
  box-shadow: none;
}
:global([data-theme-mode='dark'] .dbv-prevrow.off) {
  background: rgba(255, 159, 10, 0.1);
  border-color: rgba(255, 159, 10, 0.3);
}
@media (prefers-color-scheme: dark) {
  :global([data-theme-mode='auto'] .dbv-secwrap.hit) {
    border-color: rgba(48, 209, 88, 0.32);
    background: rgba(48, 209, 88, 0.1);
  }
  :global([data-theme-mode='auto'] .dbv-secwrap.offline) {
    border-color: rgba(255, 159, 10, 0.32);
    background: rgba(255, 159, 10, 0.1);
  }
  :global([data-theme-mode='auto'] .dbv-secwrap.miss) {
    border-color: rgba(235, 235, 245, 0.16);
    background: rgba(235, 235, 245, 0.05);
  }
  :global([data-theme-mode='auto'] .dbv-sectitle.hit),
  :global([data-theme-mode='auto'] .dbv-secgroupt.hit) {
    color: #30d158;
  }
  :global([data-theme-mode='auto'] .dbv-sectitle.offline),
  :global([data-theme-mode='auto'] .dbv-secgroupt.offline),
  :global([data-theme-mode='auto'] .dbv-prevmarkoff) {
    color: #ff9f0a;
  }
  :global([data-theme-mode='auto'] .dbv-sectitle.miss),
  :global([data-theme-mode='auto'] .dbv-secgroupt.miss) {
    color: #aeaeb2;
  }
  :global([data-theme-mode='auto'] .dbv-prevrow) {
    background: rgba(255, 255, 255, 0.04);
    box-shadow: none;
  }
  :global([data-theme-mode='auto'] .dbv-prevrow.off) {
    background: rgba(255, 159, 10, 0.1);
    border-color: rgba(255, 159, 10, 0.3);
  }
}
.dbv-prevbody {
  flex: 1;
  min-width: 0;
}
.dbv-prevname {
  font-weight: 600;
  font-size: 14px;
  color: var(--t3, #86868b);
  display: flex;
  align-items: center;
  flex-wrap: wrap;
}
.dbv-prevrow.off .dbv-prevname,
.dbv-prevrow.miss .dbv-prevname {
  color: var(--t3, #86868b);
}
.dbv-prevalias {
  font-size: 11px;
  color: var(--t3, #86868b);
  font-weight: 400;
  margin-left: 4px;
}
.dbv-prevmeta {
  font-size: 12px;
  color: var(--t3, #86868b);
  margin-top: 3px;
}
.dbv-prevstatus {
  font-size: 12px;
  font-weight: 500;
  flex-shrink: 0;
}
.dbv-prevmark {
  font-size: 11.5px;
  font-weight: 600;
  flex-shrink: 0;
}
.dbv-prevmark.hit {
  color: #34c759;
}
.dbv-prevmark.off {
  color: var(--chart-warn, #b45309);
}
.dbv-prevmarkoff {
  font-size: 11.5px;
  color: var(--chart-warn, #b45309);
  flex-shrink: 0;
}
.dbv-prevhelp {
  width: 15px;
  height: 15px;
  border-radius: 50%;
  border: 1px solid #c7c7cc;
  color: var(--t3, #86868b);
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 10px;
  font-weight: 600;
  cursor: help;
  flex-shrink: 0;
}
/* 未命中原因自绘浮层（跟随鼠标、越界内收、可换行） */
.dbv-reasontip {
  position: fixed;
  z-index: 10050;
  max-width: 320px;
  white-space: normal;
  word-break: break-word;
  background: #1d1d1f;
  color: #fff;
  font-size: 11.5px;
  line-height: 1.65;
  padding: 8px 10px;
  border-radius: 8px;
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.25);
  pointer-events: none;
}

.dbv-engmodal {
  background: var(--glass-hero-strong);
  backdrop-filter: blur(20px);
  border-radius: 18px;
  padding: 28px;
  /* Issue #1208 用户口径 2026-11-09：两模式同尺寸（640×min(90vh,760)），切换只换内容不跳尺寸 */
  width: min(640px, calc(100vw - 32px));
  height: min(90vh, 760px);
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.12);
  display: flex;
  flex-direction: column;
}
.dbv-engmodal h3 {
  margin: 0 0 4px;
  font-size: 17px;
  font-weight: 600;
  color: var(--t);
  letter-spacing: -0.3px;
}
.dbv-eng-sub {
  font-size: 12px;
  color: var(--t3);
  margin-bottom: 12px;
}
.dbv-detach {
  background: rgba(255, 59, 48, 0.08);
  border: 1px solid rgba(255, 59, 48, 0.18);
  border-radius: 12px;
  padding: 10px 14px;
  margin-bottom: 12px;
  font-size: 11px;
  color: var(--r);
  line-height: 1.6;
}
.dbv-engfilters {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 10px;
  flex-shrink: 0;
  align-items: center;
}
.dbv-engfilters > span {
  cursor: pointer;
  font-size: 11px;
  padding: 3px 10px;
  border-radius: 999px;
  border: 1px solid var(--hairline);
  color: var(--t);
  background: var(--bg);
  font-weight: 500;
}
.dbv-engfilters > span.on {
  border-color: var(--a-text);
  color: var(--on-accent);
  background: var(--a);
}
.dbv-engsep {
  width: 1px;
  height: 14px;
  background: var(--hairline);
  margin: 0 4px;
  padding: 0 !important;
  border: none !important;
  cursor: default !important;
}
/* 右侧弹簧：`.dbv-engfilters > span` 的胶囊样式会给空 span 画出长条，必须整类摘掉 */
.dbv-engspacer {
  flex: 1;
  border: none !important;
  background: none !important;
  padding: 0 !important;
  cursor: default !important;
}
/* 分组标题（类型 / 归属）：不能被 `.dbv-engfilters > span` 的胶囊样式收编 */
/* 选择器必须带 .dbv-engfilters 前缀提高优先级：`.dbv-engfilters > span` 也是 (0,1,1)，
   只写 .dbv-enggrp 会被它的胶囊字色/字重盖掉（只有 !important 的几何生效） */
.dbv-engfilters > .dbv-enggrp {
  font-size: 11px;
  color: var(--t2);
  font-weight: 600;
  white-space: nowrap;
  border: none !important;
  background: none !important;
  padding: 0 !important;
  margin-right: 2px;
  cursor: default !important;
}
/* 场景多选下拉（实例面板） */
.dbv-engfilters .dbv-ddwrap {
  position: relative;
  display: inline-block;
}
.dbv-engfilters .dbv-engdd {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  cursor: pointer;
  font-size: 11px;
  padding: 3px 10px;
  border-radius: 999px;
  border: 1px solid var(--hairline);
  color: var(--t);
  background: var(--bg);
  font-weight: 500;
}
.dbv-engfilters .dbv-engdd.on {
  border-color: var(--a-text);
  color: var(--on-accent);
  background: var(--a);
}
.dbv-ddcaret {
  font-size: 8px;
  opacity: 0.6;
}
.dbv-ddpane {
  position: absolute;
  top: calc(100% + 4px);
  left: 0;
  z-index: 1200;
  min-width: 170px;
  max-height: 240px;
  overflow-y: auto;
  padding: 6px;
  background: var(--c);
  border: 1px solid var(--hairline);
  border-radius: 10px;
  box-shadow: 0 6px 20px rgba(0, 0, 0, 0.12);
}
.dbv-dditem {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px 8px;
  border-radius: 6px;
  cursor: pointer;
  font-size: 12px;
}
.dbv-dditem:hover {
  background: var(--bg);
}
.dbv-dditem input {
  width: 13px;
  height: 13px;
  cursor: pointer;
}
.dbv-engclear {
  color: var(--t3) !important;
}
.dbv-engsearch {
  width: 100%;
  padding: 8px 12px;
  border: none;
  border-radius: 12px;
  font-size: 13px;
  background: var(--bg);
  color: var(--t);
  outline: none;
  margin-bottom: 12px;
  flex-shrink: 0;
  font-family: inherit;
}
.dbv-englist {
  display: flex;
  flex-direction: column;
  gap: 4px;
  flex: 1;
  overflow-y: auto;
  min-height: 0;
}
.dbv-enggroup {
  margin-top: 12px;
  margin-bottom: 4px;
  font-size: 11px;
  font-weight: 600;
  color: var(--t3);
  text-transform: uppercase;
}
.dbv-engpersonalhint {
  font-size: 10px;
  color: var(--t3);
  font-weight: 400;
  margin-left: 6px;
  text-transform: none;
}
.dbv-engitem {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 12px 16px;
  border: none;
  border-radius: 14px;
  cursor: pointer;
  background: var(--bg);
  transition: all 0.2s ease;
}
.dbv-engitem.on {
  background: color-mix(in srgb, var(--a) 10%, transparent);
}
.dbv-engitem input {
  width: 18px;
  height: 18px;
  cursor: pointer;
  accent-color: var(--a-text);
}
.dbv-engbody {
  flex: 1;
  min-width: 0;
}
.dbv-engname {
  font-weight: 600;
  font-size: 13px;
  color: var(--t);
  display: flex;
  align-items: center;
  flex-wrap: wrap;
}
.dbv-engalias {
  font-size: 10px;
  color: var(--t3);
  font-weight: 400;
  margin-left: 4px;
}
.dbv-engmeta {
  font-size: 10px;
  color: var(--t3);
  margin-top: 3px;
}
.dbv-engtag {
  font-size: 9px;
  padding: 2px 7px;
  border-radius: 999px;
  color: var(--on-accent);
  margin-left: 4px;
  font-weight: 500;
}
.dbv-engstatus {
  font-size: 11px;
  font-weight: 500;
  flex-shrink: 0;
}
/* Issue #3564：实例绑定优先级（仅勾选后出现，空=未配置最低档） */
.dbv-engprio {
  margin-left: 8px;
  flex-shrink: 0;
  font-size: 11px;
  padding: 3px 6px;
  border-radius: 8px;
  border: 1px solid var(--bd);
  background: var(--c);
  color: var(--t2);
  cursor: pointer;
}
.dbv-engprio-hint {
  margin-top: 4px;
  font-size: 11px;
  color: var(--t3);
}
.dbv-engfoot {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 16px;
  flex-shrink: 0;
}
/* 复制/删除弹窗 */
.dbv-copymodal {
  background: var(--c);
  border-radius: 18px;
  padding: 28px;
  min-width: 320px;
  max-width: 400px;
  box-shadow: 0 12px 48px rgba(0, 0, 0, 0.15);
}
.dbv-copymodal h3 {
  margin: 0 0 12px;
  font-size: 17px;
  font-weight: 600;
  color: var(--t);
}
.dbv-copy-hint {
  margin: 0 0 12px;
  font-size: 13px;
  color: var(--t3);
  line-height: 1.5;
}
.dbv-copy-lbl {
  display: block;
  font-size: 12px;
  font-weight: 600;
  color: var(--t3);
  margin-bottom: 6px;
}
.dbv-copy-input {
  width: 100%;
  padding: 8px 12px;
  border: 1px solid var(--hairline);
  border-radius: 12px;
  font-size: 13px;
  outline: none;
  background: var(--bg);
  margin-bottom: 20px;
  box-sizing: border-box;
  font-family: inherit;
  color: var(--t);
}
.dbv-copy-btns {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
.dbv-reveal-err {
  color: var(--r);
  font-size: 12px;
  margin: -8px 0 12px;
  line-height: 1.4;
}
/* Issue #501: 场景列表检索 + 分页 */
.dbv-scenehead-right {
  display: flex;
  gap: 8px;
  align-items: center;
}
.dbv-scenesearch {
  position: relative;
}
.dbv-scenesearch-input {
  width: 180px;
  padding: 7px 26px 7px 12px;
  border: 1px solid var(--hairline);
  border-radius: 999px;
  background: var(--bg);
  font-size: 12px;
  outline: none;
  color: var(--t);
  font-family: inherit;
}
.dbv-scenesearch-input:focus {
  border-color: var(--a-text);
  background: var(--c);
}
.dbv-scenesearch-clear {
  position: absolute;
  right: 6px;
  top: 50%;
  transform: translateY(-50%);
  border: none;
  background: transparent;
  cursor: pointer;
  color: var(--t3);
  font-size: 12px;
  line-height: 1;
}
/* ═══ 列表分页（对齐工作台原型 TinyVUE pager 样式） ═══ */
.tiny-pager {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  padding: 12px 0;
  font-size: 14px;
  color: #1d1d1f;
  row-gap: 8px;
}
.tiny-pager__group {
  display: inline-flex;
  align-items: center;
  min-width: 0;
}
.tiny-pager__pull-left {
  margin-right: auto;
}
.tiny-pager__total {
  display: inline-flex;
  align-items: center;
  font-size: 14px;
  line-height: 32px;
  white-space: nowrap;
  color: #1d1d1f;
}
.tiny-pager__total-num {
  margin-left: 8px;
  font-variant-numeric: tabular-nums;
}
.tiny-pager__sizes {
  display: inline-flex;
  align-items: center;
  margin-right: 16px;
  font-size: 14px;
  line-height: 32px;
  white-space: nowrap;
}
.tiny-pager__size-select {
  height: 32px;
  min-width: 70px;
  padding: 0 26px 0 12px;
  border: 1px solid #e3e3e7;
  border-radius: 6px;
  background-color: #fff;
  background-image: url("data:image/svg+xml;charset=utf-8,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20viewBox='0%200%2016%2016'%20fill='%23595959'%3E%3Cpath%20d='M3.16%205.36a.61.61%200%200%201%20.79-.07l.09.07L8%209.32l3.96-3.96a.61.61%200%200%201%20.79-.07l.09.07c.22.22.24.55.07.79l-.07.09-4.4%204.4a.61.61%200%200%201-.79.07l-.09-.07-4.4-4.4a.628.628%200%200%201%200-.88z'/%3E%3C/svg%3E");
  background-repeat: no-repeat;
  background-position: right 9px center;
  background-size: 12px;
  box-shadow: none;
  font-size: 14px;
  color: #1d1d1f;
  outline: none;
  cursor: pointer;
  appearance: none;
  -webkit-appearance: none;
  font-variant-numeric: tabular-nums;
  transition: border-color 0.15s;
}
.tiny-pager__size-select:hover {
  border-color: #c2c2c2;
}
.tiny-pager__size-select:focus {
  border-color: #1d1d1f;
  box-shadow: none;
}
.tiny-pager__btn-prev,
.tiny-pager__btn-next {
  width: 22px;
  height: 32px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0;
  border: none;
  border-radius: 0;
  background: none;
  color: #c2c2c2;
  flex: none;
  transition: color 0.15s;
}
.tiny-pager__btn-prev {
  margin-left: 6px;
}
.tiny-pager__btn-next {
  margin-left: 10px;
  margin-right: 10px;
}
.tiny-pager__btn-prev:hover:not(:disabled),
.tiny-pager__btn-next:hover:not(:disabled) {
  background: none;
  color: #1d1d1f;
}
.tiny-pager__btn-prev svg,
.tiny-pager__btn-next svg {
  width: 16px;
  height: 16px;
  display: block;
  fill: currentColor;
}
.tiny-pager__btn-prev:disabled,
.tiny-pager__btn-next:disabled {
  color: #e0e0e0;
  cursor: not-allowed;
  background: none;
}
.tiny-pager__pages {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  margin: 0;
  padding: 0;
  list-style: none;
}
.tiny-pager__pages li {
  min-width: 32px;
  height: 32px;
  padding: 0 9px;
  margin-right: 2px;
  border-radius: 999px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-size: 14px;
  line-height: 1;
  color: #595959;
  font-variant-numeric: tabular-nums;
  cursor: pointer;
  user-select: none;
  transition: background 0.15s, color 0.15s;
}
.tiny-pager__pages li:last-child {
  margin-right: 0;
}
.tiny-pager__pages li:hover {
  background: #f5f5f5;
  color: #1d1d1f;
}
.tiny-pager__pages li.is-ellipsis {
  cursor: default;
  color: #a1a1a6;
}
.tiny-pager__pages li.is-ellipsis:hover {
  background: none;
  color: #a1a1a6;
}
.tiny-pager__pages li.is-active {
  background: #f0f0f0;
  color: #1d1d1f;
  font-weight: 700;
}
.tiny-pager__pages li.is-active:hover {
  background: #f0f0f0;
  color: #1d1d1f;
}
.tiny-pager__goto {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  line-height: 32px;
  white-space: nowrap;
  color: #1d1d1f;
}
.tiny-pager__goto input {
  width: 44px;
  height: 32px;
  padding: 0 6px;
  border: 1px solid #e3e3e7;
  border-radius: 6px;
  background: #fff;
  box-shadow: none;
  font-size: 14px;
  line-height: 30px;
  text-align: center;
  color: #1d1d1f;
  outline: none;
  font-variant-numeric: tabular-nums;
  transition: border-color 0.15s;
}
.tiny-pager__goto input:hover {
  border-color: #c2c2c2;
}
.tiny-pager__goto input:focus {
  border-color: #1d1d1f;
  box-shadow: none;
}
@media (max-width: 760px) {
  .tiny-pager {
    padding: 12px 0 4px;
    justify-content: center;
  }
  .tiny-pager__pull-left {
    margin-right: 0;
    width: 100%;
    justify-content: center;
  }
  .tiny-pager__sizes {
    width: 100%;
    justify-content: center;
    margin-right: 0;
  }
  .tiny-pager__goto {
    margin-left: 0;
  }
  .tiny-pager__btn-prev {
    margin-left: 0;
  }
  .tiny-pager__btn-next {
    margin-right: 0;
  }
}
/* Issue #461: 场景访问地址地球仪三态 */
.dbv-deployglobe {
  margin-top: 4px;
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
.dbv-globe-link {
  font-size: 16px;
  line-height: 29px;
  text-decoration: none;
  cursor: pointer;
}
.dbv-globe-empty {
  border: 1px solid var(--hairline);
  background: var(--bg);
  border-radius: 999px;
  width: 29px;
  height: 29px;
  padding: 0;
  cursor: pointer;
  color: var(--t3);
  font-size: 14px;
  line-height: 1;
}
.dbv-globe-empty:hover {
  color: var(--t3);
  border-color: var(--t3);
}
.dbv-deployurl-input {
  width: 200px;
  padding: 5px 10px;
  border: 1px solid var(--hairline);
  border-radius: 10px;
  background: var(--bg);
  font-size: 12px;
  outline: none;
  font-family: inherit;
  color: var(--t);
}
.dbv-deployurl-input:focus {
  border-color: var(--a-text);
  background: var(--c);
}
.bt-mini {
  padding: 2px 10px;
  font-size: 11px;
}
/* 推荐规则弹窗：头部 / 内容 / 底部，对齐原型弹框布局 */
.rtv-modal-ov .dbv-recmodal {
  width: 520px;
  max-width: 92vw;
  max-height: 86vh;
  overflow-y: auto;
  padding: 0;
  background: var(--c, #fff) !important;
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
  border: none !important;
  border-radius: 14px !important;
  box-shadow: 0 24px 60px -20px rgba(0, 0, 0, 0.4) !important;
  color: var(--t, #1d1d1f);
}
.dbv-rec-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 16px 20px;
  border-bottom: 1px solid var(--hairline, #ececee);
}
.dbv-rec-head h2 {
  margin: 0;
  font-size: 15px;
  font-weight: 700;
  line-height: 1.5;
  color: var(--t, #1d1d1f);
}
.dbv-rec-close {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  padding: 0;
  border: none;
  border-radius: 50%;
  background: #f2f2f4;
  color: var(--t, #1d1d1f);
  font-family: inherit;
  font-size: 14px;
  line-height: 1;
  cursor: pointer;
  transition: background 0.16s ease;
}
.dbv-rec-close:hover {
  background: #e8e8ec;
}
.dbv-rec-body {
  padding: 18px 20px;
}
.dbv-rec-field {
  margin-bottom: 14px;
}
.dbv-rec-label {
  display: block;
  margin-bottom: 5px;
  font-size: 12px;
  font-weight: 600;
  line-height: 1.55;
  color: var(--t2, #6e6e73);
}
.dbv-rec-sel,
.dbv-rec-rowsel,
.dbv-rec-rowinput {
  border: 1px solid var(--b, #e3e3e7);
  border-radius: 8px;
  background: var(--c, #fff);
  color: var(--t, #1d1d1f);
  font-family: inherit;
  line-height: 1.55;
  outline: none;
}
.dbv-rec-sel {
  width: 100%;
  padding: 9px 11px;
  font-size: 13px;
  cursor: pointer;
}
.dbv-rec-t {
  margin-bottom: 8px;
  font-size: 13px;
  font-weight: 700;
  line-height: 1.55;
  color: var(--t, #1d1d1f);
}
.dbv-rec-hint {
  margin-top: 8px;
  font-size: 12px;
  line-height: 1.55;
  color: var(--t3, #86868b);
}
.dbv-rec-muted {
  margin: -8px 0 16px;
}
.dbv-rec-sec {
  margin: 0;
}
.dbv-rec-toggle {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 12px;
  font-size: 13px;
  color: var(--t);
  cursor: pointer;
}
.dbv-rec-toggle input {
  width: 16px;
  height: 16px;
  cursor: pointer;
}
.dbv-rec-rules {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 8px;
}
.dbv-rec-row {
  display: flex;
  align-items: center;
  gap: 8px;
}
.dbv-rec-rowsel {
  flex: none;
  width: 150px;
  padding: 8px 10px;
  font-size: 12.5px;
  cursor: pointer;
}
.dbv-rec-rowinput {
  flex: 1;
  min-width: 0;
  padding: 8px 10px;
  font-size: 12.5px;
}
.dbv-rec-del {
  flex: none;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  padding: 0;
  border: none;
  border-radius: 50%;
  background: #fdecec;
  color: #ff3b30;
  font-family: inherit;
  font-size: 12px;
  line-height: 1;
  cursor: pointer;
  transition: background 0.16s ease;
}
.dbv-rec-del:hover {
  background: #fbdede;
}
.dbv-rec-add {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 32px;
  padding: 0 10px;
  border: 1px solid var(--hairline, #ececee);
  border-radius: 10px;
  background: var(--c, #fff);
  color: var(--t, #1d1d1f);
  font-family: inherit;
  font-size: 12px;
  font-weight: 600;
  line-height: 1;
  cursor: pointer;
  transition: background 0.16s ease, border-color 0.16s ease;
}
.dbv-rec-add:hover:not(:disabled) {
  background: var(--bg, #ececee);
  border-color: var(--hairline, #ececee);
}
.dbv-rec-foot {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  padding: 14px 20px;
  border-top: 1px solid var(--hairline, #ececee);
}
.dbv-rec-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  height: 32px;
  padding: 0 14px;
  border: 1px solid var(--hairline, #ececee);
  border-radius: 10px;
  background: var(--c, #fff);
  color: var(--t, #1d1d1f);
  font-family: inherit;
  font-size: 13px;
  font-weight: 600;
  line-height: 1;
  cursor: pointer;
  transition: background 0.16s ease, border-color 0.16s ease, color 0.16s ease;
}
.dbv-rec-btn:hover:not(:disabled) {
  background: var(--bg, #ececee);
  border-color: var(--hairline, #ececee);
}
.dbv-rec-btn-p {
  border-color: var(--t, #1d1d1f);
  background: var(--t, #1d1d1f);
  color: var(--c, #fff);
}
.dbv-rec-btn-p:hover:not(:disabled) {
  border-color: color-mix(in srgb, var(--t, #1d1d1f) 88%, var(--c, #fff));
  background: color-mix(in srgb, var(--t, #1d1d1f) 88%, var(--c, #fff));
  color: var(--c, #fff);
}
.dbv-rec-add:disabled,
.dbv-rec-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

/* ═══ 引擎选择弹窗：视觉与技能弹窗同步（2026-11-18）═══
 * 只改配色/描边/字体，不动结构、尺寸、两模式、筛选、分组折叠与底部按钮。
 * 层级同技能弹窗：实心面板 → var(--bg) 底槽 → 每行 var(--c) 小卡。
 * §23 全局「弹窗统一」用 !important 把 .dbv-engmodal 压成玻璃，这里用「遮罩>面板」双类 + !important 夺回控制权。 */
.rtv-modal-ov .dbv-engmodal {
  background: var(--c) !important;
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
  border: 1px solid var(--hairline) !important;
  border-radius: 18px !important;
  box-shadow:
    0 32px 80px rgba(0, 0, 0, 0.32),
    0 2px 10px rgba(0, 0, 0, 0.14) !important;
}
.rtv-modal-ov .dbv-engmodal h3 {
  font-size: 26px;
  font-weight: 600;
  letter-spacing: -0.9px;
  margin: 0 0 2px;
}
.dbv-eng-sub {
  margin-bottom: 14px;
  letter-spacing: 0.01em;
}
/* 两模式切换：细线分段控件（radio 仍可见，交互不变） */
.dbv-engmodes {
  background: var(--bg);
  border: 1px solid var(--hairline);
  border-radius: 10px;
  padding: 3px 4px;
  gap: 2px;
}
.dbv-engmodes label {
  padding: 6px 12px;
  border-radius: 8px;
  transition: background 0.16s ease;
}
.dbv-engmodes label.on {
  background: var(--c);
  color: var(--a-text);
  box-shadow: 0 1px 3px rgba(0, 0, 0, 0.08);
}
/* 列表底槽：把可滚区框出来 */
.dbv-englist,
.dbv-selpanel {
  background: var(--bg);
  border: 1px solid var(--hairline);
  border-radius: 14px;
}
.dbv-englist {
  gap: 8px;
  padding: 8px;
}
.dbv-selpanel {
  padding: 10px 8px 8px;
}
/* 每行 = 明确可点的小卡 */
.dbv-engitem {
  background: var(--c);
  border: 1px solid var(--hairline);
  border-radius: 12px;
  transition:
    border-color 0.16s ease,
    background 0.16s ease,
    box-shadow 0.16s ease;
}
.dbv-engitem:hover {
  border-color: color-mix(in srgb, var(--a) 40%, var(--hairline));
  background: var(--hover-card, var(--c));
}
.dbv-engitem.on {
  border-color: color-mix(in srgb, var(--a) 62%, transparent);
  background: color-mix(in srgb, var(--a) 7%, var(--c));
  box-shadow: inset 3px 0 0 var(--a);
}
/* 分组小标：同一套字距 */
.dbv-enggroup,
.dbv-selgroup-t,
.dbv-selprevtitle {
  font-size: 10px;
  letter-spacing: 0.28em;
  color: var(--t3);
}
.dbv-enggroup {
  margin: 12px 8px 6px;
}
.dbv-selgroup-t {
  margin: 0 8px 6px;
}
.dbv-selprevtitle {
  margin: 14px 8px 6px;
}
/* 搜索框：灰底细描边，聚焦转强调色 */
.dbv-engsearch {
  border: 1px solid var(--hairline);
  border-radius: 10px;
  padding: 10px 12px;
  transition:
    border-color 0.16s ease,
    background 0.16s ease;
}
.dbv-engsearch:focus {
  border-color: var(--a);
  background: var(--c);
}
/* 标签模式：命中预览行同步小卡；Chip 选中收敛到唯一强调色 */
.dbv-prevrow {
  background: var(--c);
  border: 1px solid var(--hairline);
  border-radius: 12px;
  box-shadow: none;
}
.dbv-prevrow.off {
  background: color-mix(in srgb, var(--y) 8%, var(--c));
  border-color: color-mix(in srgb, var(--y) 40%, transparent);
}
.dbv-selchip {
  background: var(--c);
  border: 1px solid var(--hairline);
}
.dbv-selchip:hover {
  border-color: color-mix(in srgb, var(--a) 40%, var(--hairline));
}
.dbv-selchip.on {
  background: var(--a);
  border-color: var(--a);
  color: var(--on-accent);
}
.dbv-selhint,
.dbv-selsummary {
  letter-spacing: 0.02em;
}
/* 底部：一条细线收口，按钮本身不动 */
.dbv-engfoot {
  border-top: 1px solid var(--hairline);
  margin-top: 12px;
  padding-top: 16px;
}
.dbv-namingbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin: 8px 0 12px;
}
.dbv-namingbar-t {
  font-size: 12px;
  color: var(--t2);
}
.dbv-naming-select,
.dbv-naming-input {
  border: 1px solid var(--hairline);
  border-radius: 8px;
  background: var(--bg2);
  color: var(--t1);
  font-size: 12px;
  padding: 4px 8px;
}

/* 原位编辑：节点名/职责（编辑模式点击即改） */

/* 节点原位点击编辑（编辑模式下） */
.ap-nd-editable {
  cursor: text;
  padding: 1px 5px;
  margin: -1px -5px;
  border-radius: 6px;
  transition: background 0.15s;
}
.ap-nd-editable:hover {
  background: var(--bg2, rgba(0, 0, 0, 0.04));
}
.ap-nd-name-input {
  flex: 1;
  min-width: 0;
  font-size: 13px;
  font-weight: 600;
  padding: 2px 6px;
  border: 1px solid var(--line, rgba(127,127,127,.3));
  border-radius: 6px;
  background: var(--bg2, rgba(127,127,127,.08));
  color: inherit;
  outline: none;
}
.ap-nd-name-input:focus {
  border-color: var(--a-text, #4c7ef1);
  background: var(--bg2, rgba(127,127,127,.14));
}
.ap-nd-icon { flex: none; }
.ap-nd-duty-input {
  width: 100%;
  font-size: 12px;
  line-height: 1.4;
  padding: 4px 6px;
  border: 1px solid var(--line, rgba(127,127,127,.3));
  border-radius: 6px;
  background: var(--bg2, rgba(127,127,127,.08));
  color: inherit;
  outline: none;
  resize: vertical;
  font-family: inherit;
}
.ap-nd-duty-input:focus {
  border-color: var(--a-text, #4c7ef1);
  background: var(--bg2, rgba(127,127,127,.14));
}
.ap-nd-naming {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 8px;
}
.dbv-naming-input {
  width: 100%;
  box-sizing: border-box;
}

</style>
