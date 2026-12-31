<template>
  <div class="rtv">
    <div v-if="showSunsetBanner" class="rtv-sunset-banner" role="status">
      <span class="rtv-sunset-banner-ic" aria-hidden="true">!</span>
      <div class="rtv-sunset-banner-body">
        <div class="rtv-sunset-banner-title">{{ t('sunset_banner.title') }}</div>
        <div class="rtv-sunset-banner-text">{{ t('sunset_banner.text') }}</div>
      </div>
    </div>
    <!-- ═══ 顶部工具栏：tab + 刷新 + 搜索 + 添加设备 ═══ -->
    <div class="rtv-toolbar">
      <div class="wb-runtime-tabs">
        <button type="button" :aria-pressed="tab === 'engines'" @click="switchTab('engines')">{{ t('tab.engines') }}</button>
        <button type="button" :aria-pressed="tab === 'workers'" @click="switchTab('workers')">{{ t('tab.workers') }}</button>
      </div>
      <div class="sp"></div>
      <button class="bt bt-o" @click="refreshRuntimes()">⟳ {{ t('refresh') }}</button>
      <div class="rtv-searchgrp">
        <input
          v-model="searchDraft"
          class="rtv-search"
          :placeholder="t('search_placeholder')"
          @keydown.enter.exact.prevent="applySearch"
          @change="applySearch"
        />
        <button class="rtv-searchbtn" @click="applySearch">
          <svg
            width="16"
            height="16"
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            stroke-width="2"
            stroke-linecap="round"
            stroke-linejoin="round"
            style="display: block"
          >
            <circle cx="11" cy="11" r="8" />
            <path d="M21 21l-4.35-4.35" />
          </svg>
        </button>
      </div>
      <button class="rtv-addbtn" @click="openAddDevicePanel()">
        <svg
          width="16"
          height="16"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-width="2.5"
          stroke-linecap="round"
          stroke-linejoin="round"
          style="flex-shrink: 0"
        >
          <path d="M12 5v14M5 12h14" />
        </svg>
        {{ t('action.add_device') }}
      </button>
    </div>

    <!-- ═══ 加载/错误/空态 ═══ -->
    <div v-if="loadError" class="error">{{ loadError }}</div>
    <TinyLoadingTip v-else-if="!loaded" :text="tc('loading')" />
    <EmptyState v-else-if="isEmpty" :title="t('empty.no_engines_title')" :desc="t('empty.no_engines_sub')">
      <button class="rtv-addbtn" @click="openAddDevicePanel()">+ {{ t('action.add_device') }}</button>
    </EmptyState>

    <!-- ═══ 主内容 ═══ -->
    <template v-else>
      <!-- 筛选标签栏 -->
      <!-- 汇总统计栏（Issue #4952：总数/分布取服务端匹配结果集） -->
      <div v-if="summaryTotal > 0" class="wb-runtime-stats" :class="{ 'wb-runtime-stats--workers': tab === 'workers' }">
        <div class="wb-runtime-stat">
          <strong>{{ summaryTotal }}</strong>
          <span>{{ t(tab === 'engines' ? 'workbench.engine_total' : 'workbench.worker_total') }}</span>
        </div>
        <div v-for="c in workbenchSummaryCounts" :key="c.k" class="wb-runtime-stat">
          <strong>{{ c.n }}</strong>
          <span><i :style="{ background: HEALTH_BADGE[c.k].color }"></i>{{ t('health.' + c.k) }}</span>
        </div>
      </div>

      <section v-if="tab === 'engines' && availTypes.length" class="wb-runtime-distribution">
        <h2>{{ t('workbench.engine_distribution') }}</h2>
        <div>
          <button v-for="type in availTypes" :key="type" type="button" class="rtv-chip" :class="{ on: filterType === type }" :aria-pressed="filterType === type" @click="toggleType(type)">
            <span class="rtv-chip-dot" :style="{ background: ENGINE_DOT[type] || '#999' }"></span>{{ type }}
          </button>
        </div>
      </section>
      <div class="rtv-filters">
        <span class="rtv-filter-lbl">{{ t('filter_label') }}</span>
        <!-- 分组标题（用户 2026-11-18 裁定：范围 / 类型 / 归属 三组各带标题，只改文案不改行为） -->
        <span class="rtv-fgrp">{{ t('fgrp_range') }}</span>
        <!-- Issue #473：范围筛选（全部/仓库/个人） -->
        <span
          v-for="opt in RT_RANGE_OPTIONS"
          :key="'rg' + opt.key"
          :class="['rtv-chip', { on: rtRange === opt.key }]"
          @click="setRange(opt.key)"
          >{{ t(opt.labelKey) }}</span
        >
        <!-- 类型组/范围组 → 归属组：竖线按归属组自身渲染条件挂，不能挂在 availTypes 上
             （某些范围下没有已知类型档时，两根竖线会一起消失，两个「个人」就贴在一起了） -->
        <span v-if="availScopes.length" class="rtv-chip-sep"></span>
        <span v-if="availScopes.length" class="rtv-fgrp">{{ t('fgrp_scope') }}</span>
        <span
          v-for="s in availScopes"
          :key="'s' + s"
          :class="{ on: filterScope === s }"
          class="rtv-chip"
          @click="toggleScope(s)"
          >{{ scopeLabel(s) }}</span
        >
        <template v-if="tab === 'engines'">
          <span v-if="availScenes.length" class="rtv-chip-sep"></span>
          <div v-if="availScenes.length" class="rtv-ddwrap">
            <span
              :class="['rtv-chip', 'rtv-chip-multi', { on: filterScene.length }]"
              @click.stop="sceneDropdown = !sceneDropdown"
            >
              {{ t('label.scene') }}{{ filterScene.length ? '(' + filterScene.length + ')' : ''
              }}<span class="rtv-caret">▼</span>
            </span>
            <div v-if="sceneDropdown" class="rtv-dd">
              <label v-for="s in availScenes" :key="s" class="rtv-dd-item">
                <input
                  type="checkbox"
                  :checked="filterScene.includes(s)"
                  :style="{ accentColor: SCENE_TAG_COLORS[s] || '#0b7a55' }"
                  @change="toggleMulti('scene', s)"
                />
                <span
                  class="rtv-tagpill"
                  :style="{ '--tag': SCENE_TAG_COLORS[s] || 'var(--rtv-scn-default)' }"
                  >{{ sceneDisplayName(s) }}</span
                >
              </label>
            </div>
          </div>
          <div v-if="availTags.length" class="rtv-ddwrap">
            <span
              :class="['rtv-chip', 'rtv-chip-multi', { on: filterTag.length }]"
              :style="
                filterTag.length
                  ? {
                      borderColor: RT_TAG_COLORS[filterTag[0]] || '#999',
                      background: RT_TAG_COLORS[filterTag[0]] || '#999',
                      color: '#fff',
                    }
                  : {}
              "
              @click.stop="tagDropdown = !tagDropdown"
            >
              {{ t('label.role_tags') }}{{ filterTag.length ? '(' + filterTag.length + ')' : ''
              }}<span class="rtv-caret">▼</span>
            </span>
            <div v-if="tagDropdown" class="rtv-dd">
              <label v-for="tg in availTags" :key="tg" class="rtv-dd-item">
                <input
                  type="checkbox"
                  :checked="filterTag.includes(tg)"
                  :style="{ accentColor: RT_TAG_COLORS[tg] || '#666' }"
                  @change="toggleMulti('tag', tg)"
                />
                <span class="rtv-tagpill" :style="{ '--tag': RT_TAG_COLORS[tg] || 'var(--rtv-tg-all)' }">{{
                  rtTagLabel(tg)
                }}</span>
              </label>
            </div>
          </div>
        </template>
        <span
          v-if="
            filterType ||
            filterScope ||
            filterScene.length ||
            filterTag.length ||
            search ||
            (rtRange && rtRange !== 'all')
          "
          class="rtv-clear"
          @click="clearFilters"
          >✕ {{ t('clear') }}</span
        >
      </div>

      <!-- 图例 -->
      <div class="rtv-legend">
        <span class="rtv-legend-lbl">{{ t('devspace.legend_label') }}</span>
        <span v-for="(v, k) in HEALTH_NAMES" :key="k" class="rtv-legend-item">
          <span
            class="rtv-sum-dot"
            :style="{ background: (HEALTH_BADGE[k] || {}).color || 'var(--t3)' }"
          ></span>
          {{ t('health.' + v)
          }}{{ k === 'recently_lost' ? '(<5min)' : k === 'about_to_gc' ? '(>6d)' : '' }}
        </span>
      </div>

      <!-- Engines 卡片网格 -->
      <template v-if="tab === 'engines'">
        <div v-if="!filteredEngines.length">
          <EmptyState
            :kind="hasActiveFilters ? 'search' : 'empty'"
            :title="hasActiveFilters ? t('empty.search_title') : t('empty.no_engines_title')"
            :desc="hasActiveFilters ? t('empty.search_desc') : t('empty.no_engines_sub')"
          >
            <button v-if="hasActiveFilters" class="bt bt-o" @click="clearFilters">
              {{ t('empty.clear_filters') }}
            </button>
            <button v-else class="rtv-addbtn" @click="openAddDevicePanel()">
              + {{ t('action.add_device') }}
            </button>
          </EmptyState>
        </div>
        <div v-if="filteredEngines.length" class="rtv-grid wb-runtime-cards">
          <div
            v-for="rt in filteredEngines"
            :key="rt.id"
            class="rtv-ecard"
            :style="cardAlertStyle(rt)"
            @click="openEngineDetail(rt.id)"
          >
            <img
              v-if="engineWatermark(rt.page_type)"
              :src="engineWatermark(rt.page_type)"
              class="rtv-watermark"
              alt=""
            />
            <div class="rtv-ecard-head">
              <span class="rtv-ename">
                <span class="rtv-ename-b">{{ rt.alias || engineDisplayName(rt) || '—' }}</span>
                <span v-if="rt.alias" class="rtv-ename-s"
                  >({{ engineDisplayName(rt) || '—' }})</span
                >
                <svg
                  class="rtv-copy"
                  width="13"
                  height="13"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  stroke-width="2"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                  @click.stop="copyEngineName(rt)"
                >
                  <rect x="9" y="9" width="13" height="13" rx="2" ry="2" />
                  <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" />
                </svg>
              </span>
              <span :class="['rtv-hbadge', rt.health || 'offline']"
                ><span class="rtv-dot7"></span>{{ healthLabel(rt.health) }}</span
              ><span v-if="healthHintKey(rt)" class="rtv-hhelp" :title="t(healthHintKey(rt))"
                >?</span
              ><span
                v-if="workerVersionStale(rt)"
                class="rtv-vstale"
                :title="t('label.worker_version_stale_hint')"
                >⬆ {{ t('label.worker_version_stale') }}</span
              ><!-- B5：沙箱平台禁用徽标（红边框警示，不再新建沙箱） -->
              <span
                v-if="rt.is_sandbox && rt.platform_enabled === false"
                class="rtv-pdisabled"
                :title="t('label.platform_disabled_tip')"
                >⏸ {{ t('label.platform_disabled') }}</span
              ><!-- 角色标签全部停用：与「未分配」区分，否则会被误读成从未配置 -->
              <span
                v-if="rt.roles_disabled"
                class="rtv-rdisabled"
                :title="t('label.roles_disabled_tip')"
                >⏸ {{ t('label.roles_disabled') }}</span
              ><span
                v-if="rt.spawn_fail_degraded"
                class="rtv-degraded"
                :title="t('label.spawn_fail_degraded_hint')"
                >⚠ {{ t('label.spawn_fail_degraded') }}</span
              ><button
                v-if="rt.detached_from_scenes || rt.spawn_fail_degraded"
                class="rtv-readd"
                :title="t('label.readd_hint')"
                @click.stop="readdEngine(rt)"
              >
                ↩ {{ t('label.readd') }}
              </button>
              <span :class="['rtv-sbadge', scopeKey(rt)]">{{ scopeBadgeLabel(rt) }}</span>
            </div>
            <div class="rtv-ecard-grid">
              <div class="rtv-kv">
                <span class="rtv-k">{{ t('label.engine_type') }}</span> {{ rt.name }}
              </div>
              <div class="rtv-kv">
                <span class="rtv-k">{{ t('label.skills_label') }}</span>
                {{ t('label.skills_count', { count: (rt.local_skills || []).length }) }}
              </div>
              <div class="rtv-kv rtv-kv-wide">
                <span class="rtv-k">{{ t('label.version') }}</span> v{{ rt.version || '—' }}
              </div>
              <div class="rtv-kv rtv-kv-wide">
                <span class="rtv-k">{{ t('label.worker') }}</span>
                {{ rt.worker_name || (rt.is_local ? t('label.local') : '—') }}
              </div>
              <div class="rtv-kv rtv-kv-pills">
                <span class="rtv-k">{{ t('label.scene') }}</span>
                <span class="rtv-pills" v-html="sceneTagSummary(rt.scene_tags)"></span>
              </div>
              <div class="rtv-kv rtv-kv-tags">
                <span class="rtv-k">{{ t('label.tags') }}</span>
                <span class="rtv-pills" v-html="engineTagSummary(rt.agent_tags)"></span>
              </div>
              <!-- Issue #5326：网格卡片仅展示「参与广播」状态文本（只读），修改入口在详情弹窗 -->
              <div class="rtv-kv rtv-kv-statusrow">
                <span class="rtv-kv" :title="t('label.broadcast_enabled_hint')">
                  <span class="rtv-k">{{ t('label.broadcast_enabled') }}</span>
                  <span :class="isBroadcastEnabled(rt) ? 'rtv-bc-on' : 'rtv-bc-off'">{{
                    isBroadcastEnabled(rt) ? t('label.broadcast_on') : t('label.broadcast_off')
                  }}</span>
                </span>
                <span class="rtv-kv">
                  <span class="rtv-k">{{ t('label.installed') }}</span>
                  {{ installStateText(rt) }}
                </span>
                <span class="rtv-kv">
                  <span class="rtv-k">{{ t('health_score') }}</span>
                  <span v-html="healthScoreHtml(rt)"></span>
                </span>
              </div>
              <!-- Issue #865：模型（配置模型优先，回退最近使用；title 说明来源） -->
              <div class="rtv-kv rtv-kv-full" :title="engineModelTooltip(rt)">
                <span class="rtv-k">{{ t('label.model') }}</span>
                <span class="rtv-vellipsis">{{ engineModelDisplay(rt) }}</span>
              </div>
              <details v-if="(rt.sources || []).length > 1" class="rtv-sources rtv-kv-full" @click.stop>
                <summary>{{ t('label.merged_sources', { n: rt.sources.length }) }}</summary>
                <div v-for="s in rt.sources" :key="'src' + rt.id + '-' + s.id" class="rtv-source-item">
                  {{ sourceItemText(s) }}
                </div>
              </details>
            </div>
          </div>
        </div>
        <div
          v-if="filteredEngines.length && PAGE_SIZE_OPTIONS.length && enginePageSize"
          class="tiny-pager tiny-pager__number"
          role="navigation"
          :aria-label="t('pager.nav')"
        >
          <div class="tiny-pager__group tiny-pager__pull-left">
            <div class="tiny-pager__total">
              <span>{{ t('pager.total') }}</span
              ><span class="tiny-pager__total-num">{{ rtTotal }}</span>
            </div>
          </div>
          <div class="tiny-pager__group tiny-pager__sizes">
            <select
              :value="enginePageSize"
              class="tiny-pager__size-select"
              :aria-label="t('pager.size')"
              :title="t('pager.size')"
              @change="setEnginePageSize($event.target.value)"
            >
              <option v-for="n in PAGE_SIZE_OPTIONS" :key="n" :value="n">{{ n }}</option>
            </select>
          </div>
          <button
            type="button"
            class="tiny-pager__btn-prev"
            :title="t('pager.prev')"
            :aria-label="t('pager.prev')"
            :disabled="page <= 1"
            @click="goPage('engines', page - 1)"
          >
            <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M5.42 7.42c-.31.32-.31.83 0 1.14l4.1 4.1c.23.23.62.23.85 0a.61.61 0 0 0 0-.85L6.56 8l3.81-3.83c.21-.2.23-.53.06-.76-.23-.24-.67-.3-.91-.08l-4.1 4.09Z"></path></svg>
          </button>
          <div class="tiny-pager__group">
            <ul class="tiny-pager__pages">
              <li
                v-for="(n, i) in enginePageButtons"
                :key="'pg-' + i + '-' + n"
                :role="n === '…' ? undefined : 'button'"
                :tabindex="n === '…' ? undefined : 0"
                :class="{ 'is-active': n === page, 'is-ellipsis': n === '…' }"
                :aria-hidden="n === '…' ? 'true' : undefined"
                :aria-current="n === page ? 'page' : undefined"
                :aria-label="n === '…' ? undefined : t('pager.page_label', { page: n })"
                @click="n !== '…' && goPage('engines', n)"
                @keydown.enter.prevent="n !== '…' && goPage('engines', n)"
              >
                {{ n }}
              </li>
            </ul>
          </div>
          <button
            type="button"
            class="tiny-pager__btn-next"
            :title="t('pager.next')"
            :aria-label="t('pager.next')"
            :disabled="page >= Math.max(1, totalPages('engines'))"
            @click="goPage('engines', page + 1)"
          >
            <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M10.56 7.43c.32.31.32.82 0 1.13l-4.1 4.1c-.23.24-.61.24-.85 0a.61.61 0 0 1 0-.85L9.43 8 5.61 4.18a.607.607 0 0 1-.06-.78l.06-.07c.24-.24.62-.24.85 0l4.1 4.1Z"></path></svg>
          </button>
          <div class="tiny-pager__group">
            <div class="tiny-pager__goto">
              <span class="tiny-pager__goto-text">{{ t('pager.goto') }}</span>
              <input
                :value="page"
                type="text"
                inputmode="numeric"
                :aria-label="t('pager.goto_page')"
                @change="engineGoto($event.target.value, $event.target)"
                @keydown.enter.prevent="engineGoto($event.target.value, $event.target)"
              />
              <span class="tiny-pager__goto-text tiny-pager__goto-text-sufix">{{
                t('pager.unit')
              }}</span>
            </div>
          </div>
        </div>
      </template>

      <!-- Workers 卡片网格 -->
      <template v-else>
        <div v-if="needsReissue.length" class="rtv-reissue">
          <div class="rtv-reissue-title">{{ t('reissue.title') }}</div>
          <div
            v-for="it in needsReissue"
            :key="it.credential_id"
            class="rtv-reissue-row"
          >
            <span class="rtv-reissue-dot">!</span>
            <span class="rtv-reissue-name"
              >{{ it.device_name || it.name || t('reissue.unnamed') }}</span
            >
          </div>
        </div>

        <EmptyState
          v-if="!devices.length"
          :kind="hasActiveFilters ? 'search' : 'empty'"
          :title="hasActiveFilters ? t('empty.search_title') : t('empty.no_workers')"
          :desc="hasActiveFilters ? t('empty.search_desc') : t('empty.no_workers_sub')"
        >
          <button v-if="hasActiveFilters" class="bt bt-o" @click="clearFilters">
            {{ t('empty.clear_filters') }}
          </button>
          <button v-else class="rtv-addbtn" @click="openAddDevicePanel()">
            + {{ t('action.add_device') }}
          </button>
        </EmptyState>

        <div v-else class="rtv-grid">
          <div
            v-for="d in sortedDevices"
            :key="d.credential_id + '-' + workerDisplayName(d)"
            class="rtv-wcard"
            :style="cardAlertStyle(d)"
          >
            <div class="rtv-wcard-head">
              <span class="rtv-widentity">
                <span class="rtv-wname">{{ workerDisplayName(d) }}</span>
                <span v-if="d.worker_ip" class="rtv-wip">{{ d.worker_ip }}</span>
              </span>
              <span :class="['rtv-hbadge', d.health || 'offline']"
                ><span class="rtv-dot7"></span>{{ healthLabel(d.health)
                }}<span v-if="healthHintKey(d)" class="rtv-hhelp" :title="t(healthHintKey(d))"
                  >?</span
                >{{
                  d.credential_id
                    ? ' · ' + relTime(d.last_seen_at)
                    : ' · ' + t('label.local_direct')
                }}</span
              >
              <span
                v-if="platformDisabled(d)"
                class="rtv-pdisabled"
                :title="t('label.platform_disabled_tip')"
                >⏸ {{ t('label.platform_disabled') }}</span
              >
              <span :class="['rtv-sbadge', scopeKey(d)]">{{ scopeBadgeLabel(d) }}</span>
              <button v-if="canManage(d)" class="bt bt-o rtv-wbtn rtv-wbtn-scope" @click="openScopeSwitcher(d)">
                {{ scopeShort(d.scope) }}
              </button>
              <button
                v-if="d.credential_id && isOwner(d)"
                class="bt bt-o rtv-wbtn"
                @click="renameCredential(d.credential_id)"
              >
                {{ t('action.rename') }}
              </button>
              <button
                v-if="d.credential_id && isOwner(d)"
                class="bt bt-o rtv-wbtn"
                @click="setWorkerMaxConcurrent(d)"
              >
                {{ t('credential.max_concurrent') }}
              </button>
            </div>
            <div class="rtv-wcard-meta">
              <div class="rtv-wcard-cols">
                <div class="rtv-kv">
                  <span class="rtv-k">{{ t('label.owner') }}</span> {{ d.owner || '—' }}
                </div>
                <div class="rtv-kv">
                  <span class="rtv-k">{{ t('label.credential') }}</span>
                  <b
                    :style="{ color: d.credential_status === 'revoked' ? 'var(--r)' : 'var(--g)' }"
                    >{{ d.credential_status || '' }}</b
                  >
                </div>
                <div v-if="d.credential_id" class="rtv-kv">
                  <span class="rtv-k">{{ t('credential.max_concurrent') }}</span>
                  <span :title="t('credential.max_concurrent_desc')">{{ workerMaxLabel(d) }}</span>
                </div>
                <div v-if="(d.scope || 'global') === 'repo'" class="rtv-kv rtv-kv-repos">
                  <span class="rtv-k">{{ t('label.repo_keys') }}</span>
                  <span class="rtv-repo-chips">
                    <span
                      v-for="rk in repoKeysOf(d)"
                      :key="rk"
                      class="rtv-repo-chip"
                      :class="{ primary: rk === (d.repo_key || repoKeysOf(d)[0]) }"
                      :title="rk"
                    >
                      {{ repoLabel(d, rk) }}
                      <b
                        v-if="d.credential_id && isOwner(d) && repoKeysOf(d).length > 1"
                        class="rtv-repo-chip-x"
                        @click="unbindRepo(d, rk)"
                        >×</b
                      >
                    </span>
                  </span>
                  <span v-if="d.credential_id && isOwner(d)" class="rtv-repo-add">
                    <button class="bt bt-o rtv-repo-add-btn" @click="toggleRepoPicker(d)">
                      {{ t('label.repo_keys_add') }}
                    </button>
                  </span>
                  <div v-if="repoEditOpen[d.credential_id]" class="rtv-repo-picker">
                    <RepoPicker
                      v-model="repoEditSel[d.credential_id]"
                      v-model:primary="repoEditPrimary[d.credential_id]"
                      :cid="d.credential_id"
                    />
                    <button class="bt bt-p bt-s rtv-repo-add-btn" @click="saveRepos(d)">
                      {{ tc('confirm') }}
                    </button>
                  </div>
                </div>
              </div>
              <button
                v-if="d.credential_id && isOwner(d)"
                class="bt bt-r rtv-wbtn"
                @click="revokeCredential(d.credential_id)"
              >
                {{ t('action.revoke') }}
              </button>
            </div>
            <!-- B5：沙箱平台行（cred_type=sandbox）——平台名只读展示；进平台页走右侧「详情」按钮
                 （2026-11-18 用户裁定：去掉带 ↗ 的平台链接，点详情按钮即可，避免同一行两个入口） -->
            <div v-if="d.cred_type === 'sandbox' && d.platform" class="rtv-wcard-plat">
              <span class="rtv-k">{{ t('label.sandbox_platform') }}</span>
              <span class="rtv-plat-name">☁ {{ d.platform }}</span>
              <span v-if="!d.provider_id" class="rtv-plat-unbound">{{ t('credential.platform_unbound') }}</span>
              <button
                v-if="!!d.provider_id"
                class="bt bt-o bt-s rtv-plat-btn"
                :title="t('credential.platform_detail_btn_tip')"
                @click.stop="gotoProviderDetail(d.provider_id)"
                >📋 {{ t('credential.platform_detail_btn') }}</button
              >
            </div>
            <div class="rtv-wcard-engines">
              <span class="rtv-k">{{ t('label.hosted_engines') }}</span>
              <span class="rtv-wcard-clis">
                <template v-if="(d.runtimes || []).length">
                  <span
                    v-for="rt in hostedOnlineEngines(d)"
                    :key="rt.id"
                    class="rtv-cli"
                    @click.stop="openEngineDetail(rt.id)"
                    >{{ rt.alias || rt.name }} v{{ rt.version || ''
                    }}{{ _runtimeEffective(rt) ? ' ✓' : ' ✗' }}</span
                  >
                  <details
                    v-if="hostedOfflineEngines(d).length"
                    class="rtv-cli-offline"
                  >
                    <summary class="rtv-cli rtv-cli-off">
                      {{ t('label.offline_engines') }} {{ hostedOfflineEngines(d).length }}
                    </summary>
                    <span
                      v-for="rt in hostedOfflineEngines(d)"
                      :key="rt.id"
                      class="rtv-cli rtv-cli-off"
                      @click.stop="openEngineDetail(rt.id)"
                      >{{ rt.alias || rt.name }} v{{ rt.version || ''
                      }}{{ healthLabel(rt.health || rt.status || 'offline') }}</span
                    >
                  </details>
                </template>
                <template v-else>—</template>
              </span>
              <details v-if="deviceSourceRows(d).length > 1" class="rtv-cli-offline" @click.stop>
                <summary class="rtv-cli rtv-cli-off">{{ t('label.merged_sources', { n: deviceSourceRows(d).length }) }}</summary>
                <span v-for="s in deviceSourceRows(d)" :key="'ds' + d.credential_id + '-' + s.id" class="rtv-cli rtv-cli-off">
                  {{ sourceItemText(s) }}
                </span>
              </details>
            </div>
          </div>
        </div>
        <div
          v-if="sortedDevices.length && PAGE_SIZE_OPTIONS.length && devPageSize"
          class="tiny-pager tiny-pager__number"
          role="navigation"
          :aria-label="t('pager.nav')"
        >
          <div class="tiny-pager__group tiny-pager__pull-left">
            <div class="tiny-pager__total">
              <span>{{ t('pager.total') }}</span
              ><span class="tiny-pager__total-num">{{ devTotal }}</span>
            </div>
          </div>
          <div class="tiny-pager__group tiny-pager__sizes">
            <select
              :value="devPageSize"
              class="tiny-pager__size-select"
              :aria-label="t('pager.size')"
              :title="t('pager.size')"
              @change="setWorkerPageSize($event.target.value)"
            >
              <option v-for="n in PAGE_SIZE_OPTIONS" :key="n" :value="n">{{ n }}</option>
            </select>
          </div>
          <button
            type="button"
            class="tiny-pager__btn-prev"
            :title="t('pager.prev')"
            :aria-label="t('pager.prev')"
            :disabled="devPage <= 1"
            @click="goPage('workers', devPage - 1)"
          >
            <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M5.42 7.42c-.31.32-.31.83 0 1.14l4.1 4.1c.23.23.62.23.85 0a.61.61 0 0 0 0-.85L6.56 8l3.81-3.83c.21-.2.23-.53.06-.76-.23-.24-.67-.3-.91-.08l-4.1 4.09Z"></path></svg>
          </button>
          <div class="tiny-pager__group">
            <ul class="tiny-pager__pages">
              <li
                v-for="(n, i) in workerPageButtons"
                :key="'wpg-' + i + '-' + n"
                :role="n === '…' ? undefined : 'button'"
                :tabindex="n === '…' ? undefined : 0"
                :class="{ 'is-active': n === devPage, 'is-ellipsis': n === '…' }"
                :aria-hidden="n === '…' ? 'true' : undefined"
                :aria-current="n === devPage ? 'page' : undefined"
                :aria-label="n === '…' ? undefined : t('pager.page_label', { page: n })"
                @click="n !== '…' && goPage('workers', n)"
                @keydown.enter.prevent="n !== '…' && goPage('workers', n)"
              >
                {{ n }}
              </li>
            </ul>
          </div>
          <button
            type="button"
            class="tiny-pager__btn-next"
            :title="t('pager.next')"
            :aria-label="t('pager.next')"
            :disabled="devPage >= Math.max(1, totalPages('workers'))"
            @click="goPage('workers', devPage + 1)"
          >
            <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M10.56 7.43c.32.31.32.82 0 1.13l-4.1 4.1c-.23.24-.61.24-.85 0a.61.61 0 0 1 0-.85L9.43 8 5.61 4.18a.607.607 0 0 1-.06-.78l.06-.07c.24-.24.62-.24.85 0l4.1 4.1Z"></path></svg>
          </button>
          <div class="tiny-pager__group">
            <div class="tiny-pager__goto">
              <span class="tiny-pager__goto-text">{{ t('pager.goto') }}</span>
              <input
                :value="devPage"
                type="text"
                inputmode="numeric"
                :aria-label="t('pager.goto_page')"
                @change="workerGoto($event.target.value, $event.target)"
                @keydown.enter.prevent="workerGoto($event.target.value, $event.target)"
              />
              <span class="tiny-pager__goto-text tiny-pager__goto-text-sufix">{{
                t('pager.unit')
              }}</span>
            </div>
          </div>
        </div>
      </template>
    </template>

    <!-- ═══ 引擎详情弹窗 ═══ -->
    <div v-if="engineDetail" class="rtv-modal-ov" @click.self="closeEngineDetail()">
      <div class="rtv-engdetail" role="dialog" aria-modal="true" :aria-label="engineDetail.alias || engineDisplayName(engineDetail)">
        <div class="rtv-ed-head">
          <div class="rtv-ed-head-main">
            <span class="rtv-ed-name">{{
              engineDetail.alias || engineDisplayName(engineDetail)
            }}</span>
            <span v-if="engineDetail.alias" class="rtv-ename-s"
              >({{ engineDisplayName(engineDetail) }})</span
            >
            <span :class="['rtv-hbadge', engineDetail.health || 'offline']"
              ><span class="rtv-dot7"></span>{{ healthLabel(engineDetail.health) }}</span
            >
          </div>
          <div class="rtv-ed-head-actions">
            <span v-if="engineDetail.is_local" class="rtv-localpill">{{
              t('label.local_direct')
            }}</span>
            <button type="button" class="bt bt-o rtv-ed-alias" @click="editRuntimeAlias(engineDetail)">
              {{ t('action.edit_alias') }}
            </button>
            <button
              type="button"
              class="rtv-ed-close"
              :aria-label="t('action.close')"
              :title="t('action.close')"
              @click="closeEngineDetail()"
            >
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true">
                <path d="M18 6 6 18M6 6l12 12" />
              </svg>
            </button>
          </div>
        </div>
        <div class="rtv-ed-body">
        <div class="rtv-ed-grid">
          <div class="rtv-kv">
            <span class="rtv-k">{{ t('label.engine_type') }}</span>
            {{ engineDetail.name }}
          </div>
          <div class="rtv-kv">
            <span class="rtv-k">{{ t('label.version') }}</span> v{{
              engineDetail.version || '—'
            }}
          </div>
          <div class="rtv-kv">
            <span class="rtv-k">{{ t('label.health_status') }}</span>
            {{ engineDetail.healthy ? t('label.healthy') : t('label.unhealthy') }}
          </div>
          <div class="rtv-kv">
            <span class="rtv-k">{{ t('label.worker') }}</span>
            {{ engineDetail.worker_name || (engineDetail.is_local ? t('label.local') : '—') }}
          </div>
          <!-- Issue #865：配置模型 + 最后使用 -->
          <div class="rtv-kv">
            <span class="rtv-k">{{ t('label.model_configured') }}</span>
            <span :title="engineModelTooltip(engineDetail)" class="rtv-vellipsis">{{
              engineDetail.model_name || '—'
            }}</span>
          </div>
          <div class="rtv-kv">
            <span class="rtv-k">{{ t('label.model_last_used') }}</span>
            <span class="rtv-ts">{{
              recentModelList(engineDetail)[0]
                ? relTime(recentModelList(engineDetail)[0].last_used_at)
                : '—'
            }}</span>
          </div>
          <div class="rtv-kv">
            <span class="rtv-k">IP</span>
            {{ engineDetail.worker_ip || '—' }}
          </div>
          <!-- Issue #4349：engine_uid 比对结果（DB 行 uid vs 引擎上报 uid，stale 标记） -->
          <div class="rtv-kv">
            <span class="rtv-k">{{ t('label.engine_uid') }}</span>
            <span
              v-if="engineDetail.engine_uid_status === 'stale'"
              class="rtv-uid-stale"
              :title="engineUidStaleTitle(engineDetail)"
              >{{ engineDetail.engine_uid || '—' }} · {{ t('label.engine_uid_stale') }}</span
            >
            <span v-else :title="engineDetail.engine_uid || ''">{{
              engineDetail.engine_uid || '—'
            }}</span>
          </div>
          <div class="rtv-kv">
            <span class="rtv-k">{{ t('label.scope_label') }}</span>
            {{ scopeLabel(engineDetail.scope) }}
          </div>
          <div class="rtv-kv">
            <span class="rtv-k">{{ t('label.owner') }}</span>
            {{ engineDetail.owner || '—' }}
          </div>
          <div class="rtv-kv">
            <span class="rtv-k">{{ t('label.installed') }}</span>
            {{ engineDetail.installed ? t('label.yes') : t('label.no') }}
          </div>
          <div class="rtv-kv">
            <span class="rtv-k">{{ t('health_score') }}</span>
            <span v-html="healthScoreHtml(engineDetail)"></span>
            <button
              v-if="healthCanReset(engineDetail)"
              class="bt bt-o rtv-reset-btn"
              @click.stop="resetEngineHealth(engineDetail)"
            >
              {{ t('action.reset_health') }}
            </button>
          </div>
        </div>
        <!-- Issue #865：最近使用模型（按用量 Top 3，来源 agent_tasks 上报） -->
        <div class="rtv-ed-sec">
          <div class="rtv-ed-sechead">
            <span>{{ t('label.recent_models') }}</span>
            <span class="rtv-ts">{{ t('label.recent_models_desc') }}</span>
          </div>
          <div v-if="!recentModelList(engineDetail).length" class="rtv-muted">
            {{ t('label.recent_models_empty') }}
          </div>
          <div v-else class="rtv-models">
            <div v-for="m in recentModelList(engineDetail)" :key="m.model" class="rtv-model-row">
              <span class="rtv-vellipsis">{{ m.model }}</span>
              <span class="rtv-ts">{{ t('label.model_used_count', { count: m.count }) }}</span>
              <span class="rtv-ts"
                >{{ t('label.model_last_used') }}
                {{ m.last_used_at ? relTime(m.last_used_at) : '—' }}</span
              >
            </div>
          </div>
        </div>
        <!-- Issue #5326：引擎级「是否参与广播」开关（默认开；无权限只读回显）。
             裁定：开关只在详情弹窗内可改，网格卡片不再内嵌（卡片点击本身是打开详情，
             内嵌 checkbox 与「点卡片开详情」手势互相干扰）。 -->
        <div class="rtv-ed-sec">
          <div class="rtv-ed-sechead">
            <span>{{ t('label.broadcast_enabled') }}</span>
            <span class="rtv-ts">{{ t('label.broadcast_enabled_hint') }}</span>
          </div>
          <label
            class="rtv-broadcast rtv-ed-broadcast"
            :title="canEditTags(engineDetail) ? t('label.broadcast_enabled_hint') : t('label.broadcast_no_permission')"
          >
            <input
              type="checkbox"
              :checked="isBroadcastEnabled(engineDetail)"
              :disabled="!canEditTags(engineDetail)"
              @change="toggleBroadcast(engineDetail, $event)"
            />
            <span>{{ isBroadcastEnabled(engineDetail) ? t('label.broadcast_on') : t('label.broadcast_off') }}</span>
          </label>
        </div>
        <!-- 场景标签 -->
        <div class="rtv-ed-sec">
          <div class="rtv-ed-sechead">
            <span>{{ t('label.scene_tags') }}</span>
            <button class="bt bt-p" @click="saveSceneTags(engineDetail)">
              {{ t('action.save') }}
            </button>
          </div>
          <div v-if="!sceneTagsCache" class="rtv-muted">{{ t('empty.loading') }}</div>
          <div v-else-if="!sceneTagsCache.length" class="rtv-muted">{{ t('empty.no_scenes') }}</div>
          <div v-else class="rtv-ed-tags">
            <label v-for="s in sceneTagsCache" :key="s.name" class="rtv-ed-taglbl">
              <input
                v-model="edSceneTags"
                type="checkbox"
                :value="s.name"
                :style="{ accentColor: SCENE_TAG_COLORS[s.name] || '#0b7a55' }"
                @change="onEdSceneTagChange"
              />
              <span
                class="rtv-tagpill"
                :style="{ '--tag': SCENE_TAG_COLORS[s.name] || 'var(--rtv-scn-default)' }"
                >{{ s.display_name }}</span
              >
            </label>
          </div>
          <div class="rtv-muted rtv-ed-desc">{{ edSceneTagsDesc }}</div>
        </div>
        <!-- 角色标签 -->
        <div class="rtv-ed-sec">
          <div class="rtv-ed-sechead">
            <span>{{ t('label.role_tags') }}</span>
            <button
              class="bt bt-p"
              :disabled="!canEditTags(engineDetail)"
              :title="canEditTags(engineDetail) ? '' : t('label.tags_no_permission')"
              @click="saveEngineTags(engineDetail)"
            >
              {{ t('action.save_tags') }}
            </button>
          </div>
          <div class="rtv-ed-tags">
            <label
              v-for="tg in edTagOptions"
              :key="tg"
              class="rtv-ed-taglbl"
              :class="{ 'rtv-ed-taglbl-disabled': !canEditTags(engineDetail) }"
              :title="canEditTags(engineDetail) ? '' : t('label.tags_no_permission')"
            >
              <input
                type="checkbox"
                :value="tg"
                :checked="edTagChecked(tg)"
                :disabled="edTagDisabled(tg)"
                :style="{ accentColor: RT_TAG_COLORS[tg] }"
                @change="onEdTagChange(tg, $event)"
              />
              <span class="rtv-tagpill" :style="{ '--tag': RT_TAG_COLORS[tg] }">{{
                rtTagLabel(tg)
              }}</span>
              <span class="rtv-tagdesc">{{
                tg === 'all' ? t('tag.all_desc') : t('tag.single_desc', { label: rtTagLabel(tg) })
              }}</span>
            </label>
          </div>
        </div>
        <!-- 最大并发 -->
        <div class="rtv-ed-sec">
          <div class="rtv-ed-sechead">
            <span>{{ t('label.max_concurrent') }}</span>
            <button class="bt bt-p" @click="saveMaxConcurrent(engineDetail)">
              {{ t('action.save') }}
            </button>
          </div>
          <div class="rtv-mcrow">
            <input
              v-model.number="edMaxConcurrent"
              type="number"
              min="1"
              max="100"
              class="rtv-mc-input"
            />
            <span class="rtv-muted">{{ t('label.max_concurrent_desc') }}</span>
          </div>
        </div>
        <!-- 本地技能 -->
        <div class="rtv-ed-sec">
          <div class="rtv-ed-sechead">
            <span
              >{{ t('label.local_skill_list') }}
              <span class="rtv-skcount">{{
                t('label.skill_count_paren', { count: edSkillFiltered.length })
              }}</span></span
            >
            <button
              class="bt bt-o"
              :disabled="skillScanning"
              @click="refreshEngineSkills(engineDetail)"
            >
              {{ skillScanning ? '⟳ ' + t('toast.scanning') : t('action.refresh_skills') }}
            </button>
          </div>
          <input
            v-model="edSkillQuery"
            class="rtv-sksearch"
            :placeholder="t('skill.search_placeholder')"
          />
          <div class="rtv-sklist">
            <div v-if="!(engineDetail.local_skills || []).length" class="rtv-muted">
              {{ t('empty.no_local_skill') }}
            </div>
            <div v-else-if="!edSkillFiltered.length" class="rtv-muted">
              {{ t('skill.no_match') }}
            </div>
            <div
              v-for="s in edSkillFiltered"
              :key="s"
              class="rtv-skitem"
              @click="openSkillDetail(s)"
            >
              <div class="rtv-sk-name">{{ s }}</div>
              <div class="rtv-sk-desc">{{ edSkillDesc(s) }}</div>
            </div>
          </div>
        </div>
        <!-- Issue #3169 / #5490：插件面板（installed 启停 + desired 可编辑 + 缺件请求安装排队态） -->
                <div v-if="showPlugins" class="rtv-ed-sec rtv-ed-last">
                  <div class="rtv-ed-sechead">
                    <span>
                      {{ t('label.plugin_panel') }}
                      <span class="rtv-skcount">{{ t('label.plugin_count_paren', { count: rtvPluginInstalled.length }) }}</span>
                      <span
                        v-if="rtvPluginHealth && rtvPluginHealth.healthy"
                        class="rtv-plugin-badge rtv-plugin-badge--ok"
                        >✓ {{ t('label.plugin_selfcheck_ok') }}</span
                      >
                      <span
                        v-else-if="rtvPluginHealth && rtvPluginHealth.missing.length"
                        class="rtv-plugin-badge rtv-plugin-badge--miss"
                        >⚠ {{ t('label.plugin_missing', { count: rtvPluginHealth.missing.length }) }}</span
                      >
                    </span>
                    <button class="bt bt-o" :disabled="rtvPluginLoading" @click="loadRtPlugins(engineDetail)">
                      {{ rtvPluginLoading ? '⟳' : t('action.refresh') }}
                    </button>
                  </div>
                  <div v-if="rtvPluginLoading" class="rtv-muted">{{ t('empty.loading') }}</div>
                  <template v-else>
                    <div v-if="rtvPluginError === 'repo_required'" class="rtv-muted">
                      {{ t('empty.plugin_repo_required') }}
                    </div>
                    <div v-else-if="!rtvPluginInstalled.length" class="rtv-muted">
                      {{ t('empty.no_installed_plugin') }}
                    </div>
                    <div v-else class="rtv-plugin-list">
                      <div v-for="p in rtvPluginInstalled" :key="p.name" class="rtv-plugin-item">
                        <div class="rtv-plugin-name">
                          {{ p.name }}
                          <span class="rtv-plugin-ver">v{{ p.version || '—' }}</span>
                          <span
                            v-if="p.status === 'disabled'"
                            class="rtv-plugin-hbadge rtv-plugin-hbadge--off"
                            >{{ t('label.plugin_disabled') }}</span
                          >
                          <span
                            v-else
                            :class="['rtv-plugin-hbadge', p.health === 'ok' ? '--ok' : p.health === 'fail' ? '--fail' : '']"
                            >{{ p.health || 'unknown' }}</span
                          >
                          <span
                            v-if="p.global"
                            class="rtv-plugin-hbadge rtv-plugin-hbadge--global"
                            :title="t('label.plugin_global_hint')"
                            >{{ t('label.plugin_global_badge') }}</span
                          >
                          <label v-if="p.toggleable" class="rtv-plugin-toggle">
                            <input
                              type="checkbox"
                              :checked="p.status !== 'disabled'"
                              :disabled="rtvPluginSaving"
                              @change="toggleRtPlugin(p, $event)"
                            />
                            <span>{{
                              p.status === 'disabled' ? t('label.plugin_enable') : t('label.plugin_disable')
                            }}</span>
                          </label>
                        </div>
                        <div class="rtv-plugin-fp" :title="p.fingerprint || ''">
                          {{ p.fingerprint ? p.fingerprint.slice(0, 16) + '…' : '—' }}
                        </div>
                      </div>
                    </div>
                    <!-- desired_plugins 可编辑（整体覆盖 PUT） -->
                    <div class="rtv-plugin-desired">
                      <div class="rtv-plugin-desired-h">{{ t('label.plugin_desired') }}</div>
                      <span v-if="!rtvPluginDesired.length" class="rtv-muted">{{
                        t('label.plugin_desired_empty')
                      }}</span>
                      <span
                        v-for="d in rtvPluginDesired"
                        :key="d"
                        :class="['rtv-plugin-dpill', rtvPluginHealth && rtvPluginHealth.missing.includes(d) ? '--miss' : '--ok']"
                        :title="isSeedRtDesired(d) ? t('label.plugin_seed_hint') : ''"
                      >
                        {{ d }}
                        <span v-if="isSeedRtDesired(d)" class="rtv-plugin-seed">{{
                          t('label.plugin_seed_hint')
                        }}</span>
                        <span v-if="isPluginQueued(d)" class="rtv-plugin-queue">{{
                          t('label.plugin_queued')
                        }}</span>
                        <button
                          v-if="!isSeedRtDesired(d)"
                          class="rtv-plugin-remove"
                          :disabled="rtvPluginSaving"
                          :title="t('label.plugin_remove')"
                          @click="removeRtDesiredPlugin(d)"
                        >
                          ✕
                        </button>
                      </span>
                      <button
                        class="rtv-plugin-add"
                        :disabled="rtvPluginSaving"
                        @click="openRtPluginPicker"
                      >
                        {{ t('label.plugin_add') }}
                      </button>
                    </div>
                    <!-- 缺件请求安装（落队后显示排队态） -->
                    <div v-if="rtvPluginMissing.length" class="rtv-plugin-missing">
                      <span class="rtv-plugin-missing-h">{{
                        t('label.plugin_missing_hint', { count: rtvPluginMissing.length })
                      }}</span>
                      <button
                        class="rtv-plugin-request"
                        :disabled="rtvPluginSaving || !rtvPluginUnqueuedMissing.length"
                        @click="requestMissingPlugins"
                      >
                        {{
                          rtvPluginUnqueuedMissing.length
                            ? t('label.plugin_request_install')
                            : t('label.plugin_queued')
                        }}
                      </button>
                    </div>
                  </template>
                </div>
                </div>
              </div>
            </div>

            <!-- Issue #5490：期望插件选择弹窗（复用 #5461 分组/搜索/确定落库模式） -->
            <div v-if="rtvPluginPicker.open" class="rtv-modal-ov" @click.self="closeRtPluginPicker()">
              <div class="rtv-plugin-picker">
                <div class="rtv-plugin-picker-head">
                  <h3>{{ t('label.plugin_picker_title') }}</h3>
                  <span class="rtv-plugin-picker-count">{{ rtvPluginPicker.selected.length }}</span>
                </div>
                <div class="rtv-plugin-picker-selected">
                  <span v-if="!rtvPluginPicker.selected.length" class="rtv-muted">{{
                    t('label.plugin_desired_empty')
                  }}</span>
                  <span
                    v-for="n in rtvPluginPicker.selected"
                    :key="'sel-' + n"
                    class="rtv-plugin-dpill rtv-plugin-dpill--ok"
                  >
                    {{ n }}
                    <button class="rtv-plugin-remove" @click="toggleRtPluginPick(n)">✕</button>
                  </span>
                </div>
                <input
                  v-model="rtvPluginPicker.q"
                  class="rtv-plugin-picker-search"
                  :placeholder="t('label.plugin_picker_search')"
                />
                <div class="rtv-plugin-picker-list">
                  <button
                    v-for="p in rtvPluginPickerFiltered"
                    :key="'pk-' + p.plugin_name"
                    type="button"
                    class="rtv-plugin-picker-row"
                    :class="{ on: rtvPluginPicker.selected.includes(p.plugin_name) }"
                    @click="toggleRtPluginPick(p.plugin_name)"
                  >
                    <span class="rtv-plugin-picker-name">{{ p.display_name || p.plugin_name }}</span>
                    <span v-if="p.installed" class="rtv-plugin-hbadge rtv-plugin-hbadge--ok">{{
                      t('label.plugin_installed_badge')
                    }}</span>
                  </button>
                  <div v-if="!rtvPluginPickerFiltered.length" class="rtv-muted">{{
                    t('label.plugin_picker_empty')
                  }}</div>
                </div>
                <div class="rtv-plugin-picker-foot">
                  <button class="bt bt-o" @click="closeRtPluginPicker()">{{ tc('cancel') }}</button>
                  <button class="bt" :disabled="rtvPluginSaving" @click="confirmRtPluginPicker()">
                    {{ tc('confirm') }}
                  </button>
                </div>
              </div>
            </div>

    <!-- ═══ 技能详情弹窗 ═══ -->
    <div v-if="skillDetail" class="rtv-modal-ov" @click.self="skillDetail = null">
      <div class="rtv-skilldetail">
        <div class="rtv-sd-head">
          <span class="rtv-sd-name">{{ skillDetail.name }}</span>
          <button class="bt bt-o" style="margin-left: auto" @click="skillDetail = null">
            {{ t('action.close') }}
          </button>
        </div>
        <div class="rtv-sd-body">
        <div v-if="skillDetail.data" class="rtv-sd-grid">
          <div class="rtv-kv">
            <span class="rtv-k" style="min-width: 80px">{{ t('label.description') }}</span>
            {{ skillDetail.data.description || '—' }}
          </div>
          <div class="rtv-kv">
            <span class="rtv-k" style="min-width: 80px">{{ t('label.provider') }}</span>
            {{ skillDetail.data.provider || '—' }}
          </div>
          <div class="rtv-kv">
            <span class="rtv-k" style="min-width: 80px">{{ t('label.local_path') }}</span>
            <code class="rtv-sd-path">{{ skillDetail.data.path || '—' }}</code>
          </div>
          <div class="rtv-kv">
            <span class="rtv-k" style="min-width: 80px">{{ t('label.file_count') }}</span>
            {{ skillDetail.data.file_count || 0 }}
          </div>
        </div>
        <div v-else class="rtv-muted">{{ t('skill.detail_unavailable') }}</div>
        </div>
      </div>
    </div>

    <!-- ═══ scope 切换弹窗 ═══ -->
    <div v-if="scopeSwitcher.open" class="rtv-modal-ov" @click.self="scopeSwitcher.open = false">
      <div class="rtv-scopemodal">
        <div class="rtv-sm-title">{{ t('label.scope_short') }}</div>
        <label
          v-for="sc in ['repo', 'user']"
          :key="sc"
          class="rtv-sm-item"
          :class="{ on: scopeSwitcher.scope === sc }"
        >
          <input
            v-model="scopeSwitcher.scope"
            type="radio"
            :value="sc"
            name="scopeRadio"
            :disabled="sc === 'repo' && repoAvailable === false"
            :style="{ accentColor: 'var(--a)', width: '16px', height: '16px' }"
          />
          <span>{{ scopeShort(sc) }}</span>
        </label>
        <div v-if="scopeSwitcher.scope === 'repo'" class="rtv-sm-repo">
          <RepoPicker
            v-model="scopeSwitcher.repoKeys"
            v-model:primary="scopeSwitcher.primaryRepoKey"
            :cid="scopeSwitcher.cid"
          />
        </div>
        <div class="rtv-sm-btns">
          <button class="bt bt-o" @click="scopeSwitcher.open = false">
            {{ t('action.close') }}
          </button>
          <button class="bt bt-p" @click="confirmScopeSwitch()">{{ tc('confirm') }}</button>
        </div>
      </div>
    </div>

    <!-- ═══ 添加设备侧边栏 ═══ -->
    <div v-if="addPanel.open" class="rtv-side-ov" @click.self="closeAddDevicePanel()">
      <div class="rtv-sidebar">
        <div class="rtv-sb-head">
          <div class="rtv-sb-ic">
            <svg
              width="20"
              height="20"
              viewBox="0 0 24 24"
              fill="none"
              stroke="#fff"
              stroke-width="2.5"
              stroke-linecap="round"
              stroke-linejoin="round"
            >
              <path d="M12 5v14M5 12h14" />
            </svg>
          </div>
          <div class="rtv-sb-title">
            <h3>{{ t('action.add_device') }}</h3>
            <p>{{ t('devspace.sidebar_subtitle') }}</p>
          </div>
          <button class="rtv-sb-close" @click="closeAddDevicePanel()">✕</button>
        </div>
        <div class="rtv-sb-body">
          <!-- 选项一：生成凭据 -->
          <div class="rtv-sb-sec">
            <div class="rtv-sb-opt" @click="toggleCredSection">
              <div class="rtv-sb-opt-ic">
                <svg
                  width="22"
                  height="22"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="#2563eb"
                  stroke-width="2"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                >
                  <rect x="3" y="11" width="18" height="11" rx="2" ry="2" />
                  <path d="M7 11V7a5 5 0 0 1 10 0v4" />
                </svg>
              </div>
              <div class="rtv-sb-opt-body">
                <div class="rtv-sb-opt-t">{{ t('action.gen_credential') }}</div>
                <div class="rtv-sb-opt-d">{{ t('devspace.cred_hint') }}</div>
              </div>
              <svg
                class="rtv-sb-chev"
                :class="{ open: credExpanded }"
                width="18"
                height="18"
                viewBox="0 0 24 24"
                fill="none"
                stroke="var(--t3)"
                stroke-width="2.5"
                stroke-linecap="round"
                stroke-linejoin="round"
              >
                <path d="M6 9l6 6 6-6" />
              </svg>
            </div>
            <div v-if="credExpanded" class="rtv-sb-area">
              <!-- 凭据表单 / 生成结果 -->
              <template v-if="!credResult">
                <div class="rtv-credbox">
                  <div class="rtv-cred-t">{{ t('credential.gen_title') }}</div>
                  <div class="rtv-cred-fld">
                    <label>{{ t('label.cred_name') }}</label>
                    <input
                      v-model="credForm.name"
                      class="rtv-cred-input"
                      :placeholder="t('label.cred_name_placeholder')"
                    />
                  </div>
                  <div class="rtv-cred-fld">
                    <label>{{ t('credential.max_concurrent') }}</label>
                    <input
                      v-model.number="credForm.maxConcurrent"
                      type="number"
                      min="0"
                      class="rtv-cred-input"
                      :placeholder="t('credential.max_concurrent_desc')"
                    />
                  </div>
                  <div class="rtv-cred-fld">
                    <label>{{ t('label.owner_user') }}</label>
                    <input :value="currentUser" disabled class="rtv-cred-input rtv-cred-disabled" />
                  </div>
                  <div class="rtv-cred-fld">
                    <label>{{ t('label.scope') }}</label>
                    <select v-model="credForm.scope" class="rtv-cred-input">
                      <option value="user">{{ t('scope.user') }}</option>
                      <option value="repo" :disabled="repoAvailable === false">{{ t('scope.repo') }}</option>
                    </select>
                  </div>
                  <div v-if="credForm.scope === 'repo'" class="rtv-cred-fld">
                    <label>{{ t('label.repo_keys') }}</label>
                    <RepoPicker
                      v-model="credForm.repoKeys"
                      v-model:primary="credForm.primaryRepoKey"
                    />
                  </div>
                  <div class="rtv-cred-btns">
                    <button class="bt bt-p rtv-cred-gen" @click="doCreateCredential()">
                      {{ t('action.generate') }}
                    </button>
                    <button class="bt bt-o" @click="credExpanded = false">
                      {{ t('action.cancel') }}
                    </button>
                  </div>
                </div>
              </template>
              <TinyLoadingTip v-else-if="credResult.loading" :text="t('toast.refreshing')" />
              <template v-else>
                <div class="rtv-credbox">
                  <div class="rtv-cred-warn">
                    <svg
                      width="16"
                      height="16"
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="#d97706"
                      stroke-width="2"
                      stroke-linecap="round"
                      stroke-linejoin="round"
                      style="flex-shrink: 0; margin-top: 1px"
                    >
                      <path
                        d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"
                      />
                      <line x1="12" y1="9" x2="12" y2="13" />
                      <line x1="12" y1="17" x2="12.01" y2="17" />
                    </svg>
                    <span>{{
                      t('credential.token_warning', {
                        name: credResult.name,
                        scope: scopeLabel(credResult.scope),
                      })
                    }}</span>
                  </div>
                  <label class="rtv-cred-lbl">Token</label>
                  <code class="rtv-cred-code">{{ credResult.token }}</code>
                  <div class="rtv-cred-sub">🐧 {{ t('credential.install_hint') }}</div>
                  <code class="rtv-cred-code sm">{{ credResult.oneCmd }}</code>
                  <button class="bt bt-p rtv-cred-fullbtn" @click="copyText(credResult.oneCmd)">
                    {{ t('action.copy_one_cmd') }}
                  </button>
                  <div class="rtv-cred-desc">{{ t('credential.install_desc') }}</div>
                  <div class="rtv-cred-sub">{{ t('credential.win_install_hint') }}</div>
                  <code class="rtv-cred-code sm">{{ credResult.winCmd }}</code>
                  <button class="bt bt-p rtv-cred-fullbtn" @click="copyText(credResult.winCmd)">
                    {{ t('action.copy_win_cmd') }}
                  </button>
                  <div class="rtv-cred-desc">{{ t('credential.win_install_desc') }}</div>
                  <div class="rtv-cred-sub">{{ t('credential.manual_start') }}</div>
                  <code class="rtv-cred-code sm">{{ credResult.runCmd }}</code>
                  <button class="bt bt-o rtv-cred-fullbtn" @click="copyText(credResult.token)">
                    {{ t('action.copy_token') }}
                  </button>
                </div>
              </template>
            </div>
          </div>
          <!-- 选项二：生成沙箱凭据（沙箱平台 worker，B1 移植） -->
          <div class="rtv-sb-sec">
            <div class="rtv-sb-opt" @click="toggleSbSection">
              <div class="rtv-sb-opt-ic">
                <svg
                  width="22"
                  height="22"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="var(--on-accent)"
                  stroke-width="2"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                >
                  <rect x="3" y="11" width="18" height="11" rx="2" ry="2" />
                  <path d="M7 11V7a5 5 0 0 1 10 0v4" />
                </svg>
              </div>
              <div class="rtv-sb-opt-body">
                <div class="rtv-sb-opt-t">{{ t('credential.sandbox_gen_title') }}</div>
                <div class="rtv-sb-opt-d">{{ t('credential.sandbox_hint') }}</div>
              </div>
              <svg
                class="rtv-sb-chev"
                :class="{ open: sbExpanded }"
                width="18"
                height="18"
                viewBox="0 0 24 24"
                fill="none"
                stroke="var(--t3)"
                stroke-width="2.5"
                stroke-linecap="round"
                stroke-linejoin="round"
              >
                <path d="M6 9l6 6 6-6" />
              </svg>
            </div>
            <div v-if="sbExpanded" class="rtv-sb-area">
              <template v-if="!sbCredResult">
                <div class="rtv-credbox">
                  <div class="rtv-cred-t">{{ t('credential.sandbox_gen_title') }}</div>
                  <div class="rtv-cred-fld">
                    <label>{{ t('label.cred_name') }}</label>
                    <input
                      v-model="sbCredForm.name"
                      class="rtv-cred-input"
                      :placeholder="t('label.cred_name_placeholder')"
                    />
                  </div>
                  <div class="rtv-cred-fld">
                    <label>{{ t('label.owner_user') }}</label>
                    <input :value="currentUser" disabled class="rtv-cred-input rtv-cred-disabled" />
                  </div>
                  <div class="rtv-cred-fld">
                    <label>{{ t('label.scope') }}</label>
                    <select v-model="sbCredForm.scope" class="rtv-cred-input">
                      <option value="user">{{ t('scope.user') }}</option>
                      <option value="repo" :disabled="repoAvailable === false">{{ t('scope.repo') }}</option>
                    </select>
                  </div>
                  <div v-if="sbCredForm.scope === 'repo'" class="rtv-cred-fld">
                    <label>{{ t('label.repo_keys') }}</label>
                    <RepoPicker
                      v-model="sbCredForm.repoKeys"
                      v-model:primary="sbCredForm.primaryRepoKey"
                    />
                  </div>
                  <!-- 沙箱平台（后台注册表驱动，不硬编码） -->
                  <div class="rtv-cred-fld">
                    <label>{{ t('credential.sandbox_platform') }}</label>
                    <select v-model="sbCredForm.platform" class="rtv-cred-input">
                      <option value="">{{ t('credential.sandbox_platform_placeholder') }}</option>
                      <option v-for="p in sbVisiblePlatforms" :key="p.platform" :value="p.platform">
                        {{ p.display_name || p.platform }}
                      </option>
                    </select>
                  </div>
                  <!-- 平台连接信息：装完 worker 启动时自动上报 Provider（端点/凭据/证书） -->
                  <div class="rtv-cred-fld">
                    <label>{{ t('credential.sandbox_conn_title') }}</label>
                    <label class="rtv-cred-lbl2">API URL <span class="rtv-req">{{ t('credential.sandbox_conn_required') }}</span></label>
                    <input v-model="sbCredForm.endpoint" class="rtv-cred-input" :placeholder="'https://<' + (sbCredForm.platform || 'platform') + '-api-host>'" />
                    <div class="rtv-cred-desc">{{ t('credential.sandbox_endpoint_desc') }}</div>
                    <label class="rtv-cred-lbl2">API Key</label>
                    <input v-model="sbCredForm.apiKey" type="password" class="rtv-cred-input" autocomplete="new-password" :placeholder="t('credential.sandbox_key_ph')" />
                    <div class="rtv-cred-desc">{{ t('credential.sandbox_key_desc') }}</div>
                    <!-- [DevBox 对接] 平台差异字段按所选平台 ui_schema 渲染（注册表驱动，不硬编码）：
                         必填项/字段集随各平台 schema 声明（cubesandbox → SSL 证书；devbox → 网关/TLS 组） -->
                    <template v-for="grp in sbSchemaGroups" :key="grp.title_key || grp.title">
                      <div v-if="grp.title_key || grp.title" class="rtv-cred-desc" style="margin-top: 8px; font-weight: 600; color: var(--t2)">{{ resolveGroupTitle(grp) }}</div>
                      <template v-for="f in grp.fields" :key="f.name">
                        <template v-if="f.type === 'bool'">
                          <label class="rtv-cred-lbl2" style="display: flex; align-items: center; gap: 6px; font-weight: normal; cursor: pointer">
                            <input type="checkbox" v-model="sbCredForm.extra[f.name]" />
                            {{ resolveFieldLabel(f) }}
                          </label>
                        </template>
                        <template v-else>
                          <label class="rtv-cred-lbl2"
                            >{{ resolveFieldLabel(f) }}
                            <span class="rtv-req">{{ f.required ? t('credential.sandbox_conn_required') : t('credential.sandbox_conn_optional') }}</span>
                          </label>
                          <textarea
                            v-if="f.type === 'textarea'"
                            v-model="sbCredForm.extra[f.name]"
                            class="rtv-cred-input"
                            style="font-size: 11px; min-height: 56px; resize: vertical; font-family: inherit"
                            :placeholder="resolveFieldPlaceholder(f)"
                          ></textarea>
                          <input v-else v-model="sbCredForm.extra[f.name]" class="rtv-cred-input" :placeholder="resolveFieldPlaceholder(f)" />
                        </template>
                        <div v-if="f.help_key || f.help" class="rtv-cred-desc">{{ resolveFieldHelp(f) }}</div>
                      </template>
                    </template>
                    <div class="rtv-cred-desc">{{ t('credential.sandbox_conn_desc') }}</div>
                  </div>
                  <div class="rtv-cred-btns">
                    <button class="bt bt-p rtv-cred-gen" @click="doCreateSandboxCredential()">
                      {{ t('action.generate') }}
                    </button>
                    <button class="bt bt-o" @click="sbExpanded = false">
                      {{ t('action.cancel') }}
                    </button>
                  </div>
                </div>
              </template>
              <TinyLoadingTip v-else-if="sbCredResult.loading" :text="t('toast.refreshing')" />
              <template v-else>
                <div class="rtv-credbox">
                  <div class="rtv-cred-warn">
                    <svg
                      width="16"
                      height="16"
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="#d97706"
                      stroke-width="2"
                      stroke-linecap="round"
                      stroke-linejoin="round"
                      style="flex-shrink: 0; margin-top: 1px"
                    >
                      <path
                        d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"
                      />
                      <line x1="12" y1="9" x2="12" y2="13" />
                      <line x1="12" y1="17" x2="12.01" y2="17" />
                    </svg>
                    <span>{{
                      t('credential.sandbox_token_warning', {
                        name: sbCredResult.name,
                        scope: scopeLabel(sbCredResult.scope),
                        platform: sbCredResult.platform,
                      })
                    }}</span>
                  </div>
                  <label class="rtv-cred-lbl">Token</label>
                  <code class="rtv-cred-code">{{ sbCredResult.token }}</code>
                  <div class="rtv-cred-sub">🐧 {{ t('credential.sandbox_install_hint') }}</div>
                  <code class="rtv-cred-code sm">{{ sbCredResult.oneCmd }}</code>
                  <button class="bt bt-p rtv-cred-fullbtn" @click="copyText(sbCredResult.oneCmd)">
                    {{ t('action.copy_one_cmd') }}
                  </button>
                  <div class="rtv-cred-desc">{{ t('credential.sandbox_install_desc') }}</div>
                  <button class="bt bt-o rtv-cred-fullbtn" @click="copyText(sbCredResult.token)">
                    {{ t('action.copy_token') }}
                  </button>
                </div>
              </template>
            </div>
          </div>
          <!-- 选项三：AI Devspace -->
          <div class="rtv-sb-sec">
            <div class="rtv-sb-opt dev" @click="toggleDevSection">
              <div class="rtv-sb-opt-ic dev">
                <svg
                  width="22"
                  height="22"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="#fff"
                  stroke-width="2"
                  stroke-linecap="round"
                  stroke-linejoin="round"
                >
                  <path
                    d="M17.5 19a4.5 4.5 0 1 0-1.41-8.78 7 7 0 1 0-13.09 3.78A4.5 4.5 0 0 0 6.5 19z"
                  />
                </svg>
              </div>
              <div class="rtv-sb-opt-body">
                <div class="rtv-sb-opt-t">☁ AI Devspace</div>
                <div class="rtv-sb-opt-d">{{ t('devspace.devspace_hint') }}</div>
              </div>
              <svg
                class="rtv-sb-chev"
                :class="{ open: devExpanded }"
                width="18"
                height="18"
                viewBox="0 0 24 24"
                fill="none"
                stroke="var(--t3)"
                stroke-width="2.5"
                stroke-linecap="round"
                stroke-linejoin="round"
              >
                <path d="M6 9l6 6 6-6" />
              </svg>
            </div>
            <div v-if="devExpanded" class="rtv-sb-area">
              <div class="rtv-devbox">
                <div class="rtv-dev-head">
                  <svg
                    width="18"
                    height="18"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="#fff"
                    stroke-width="2"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                  >
                    <path
                      d="M17.5 19a4.5 4.5 0 1 0-1.41-8.78 7 7 0 1 0-13.09 3.78A4.5 4.5 0 0 0 6.5 19z"
                    />
                  </svg>
                  <span class="rtv-dev-title">{{ t('devspace.title') }}</span>
                  <span v-if="devspaceAuto" class="rtv-dev-auto">15s auto</span>
                  <button class="rtv-dev-create" @click="showCreateEnvForm()">
                    {{ t('devspace.create') }}
                  </button>
                  <button class="rtv-dev-refresh" @click="refreshDevspaceList()">↻</button>
                </div>
                <div class="rtv-dev-body">
                  <TinyLoadingTip v-if="devspaceLoading" :text="t('devspace.loading')" />
                  <div v-else-if="devspaceError" class="rtv-dev-err">
                    <div class="rtv-dev-err-t">{{ devspaceError.title }}</div>
                    <div class="rtv-dev-err-d">{{ devspaceError.detail }}</div>
                  </div>
                  <div v-else-if="!devspaces.length" class="rtv-dev-empty">
                    <div class="rtv-dev-empty-t">{{ t('devspace.empty') }}</div>
                    <div class="rtv-dev-empty-d">{{ t('devspace.empty_hint') }}</div>
                  </div>
                  <template v-else>
                    <div v-for="e in devspaces" :key="e.id" class="rtv-dev-row">
                      <span
                        class="rtv-dev-dot"
                        :style="{ background: devStatusColor(e.status) }"
                      ></span>
                      <div class="rtv-dev-main">
                        <div class="rtv-dev-rowhead">
                          <span class="rtv-dev-name">{{ e.name || e.id }}</span>
                          <span
                            class="rtv-dev-status"
                            :style="{
                              color: devStatusColor(e.status),
                              background: devStatusBg(e.status),
                            }"
                            >{{ devStatusLabel(e.status) }}</span
                          >
                        </div>
                        <div class="rtv-dev-spec">{{ devSpec(e) }}</div>
                        <div
                          v-if="e.status === 'cde.0002' && !e.worker_online"
                          class="rtv-dev-progress"
                        >
                          <div class="rtv-dev-progbar"><div class="rtv-dev-progfill"></div></div>
                        </div>
                      </div>
                      <div class="rtv-dev-acts">
                        <button
                          v-if="devCanStart(e)"
                          class="bt bt-p bt-s"
                          @click="devAction('start', e.id)"
                        >
                          {{ t('devspace.start') }}
                        </button>
                        <button
                          v-if="e.status === 'cde.0002'"
                          class="bt bt-o bt-s"
                          @click="devAction('stop', e.id)"
                        >
                          {{ t('devspace.stop') }}
                        </button>
                        <button
                          v-if="!devBusy(e)"
                          class="bt bt-r bt-s"
                          @click="devAction('delete', e.id)"
                        >
                          {{ t('devspace.delete') }}
                        </button>
                      </div>
                    </div>
                  </template>
                </div>
              </div>
            </div>
          </div>
          <!-- 选项四：DevBox 沙箱（admin 配置 devbox_relay_url 才渲染；AK/SK 自动换发 API Key） -->
          <div v-if="devboxAutoEnabled" class="rtv-sb-sec">
            <div class="rtv-sb-opt dev" @click="dbxExpanded = !dbxExpanded">
              <div class="rtv-sb-opt-ic dev"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="#fff" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="6" width="20" height="12" rx="2"/><path d="M6 12h4M18 9v6M16 9v6M8 9v2"/></svg></div>
              <div class="rtv-sb-opt-body">
                <div class="rtv-sb-opt-t">{{ t('devbox.card_title') }}</div>
                <div class="rtv-sb-opt-d">{{ t('devbox.card_hint') }}</div>
              </div>
              <svg class="rtv-sb-chev" :class="{ open: dbxExpanded }" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="var(--t3)" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>
            </div>
            <div v-if="dbxExpanded" class="rtv-sb-area">
              <!-- [LLM 凭据来源提示 12-04] 创建前/后都常驻：沙箱内引擎按用户级两级路由取模型凭据
                   （select_llm_cred：引擎专属→common），未配置黄底警示 + 深链 #account/llm。 -->
              <div
                class="rtv-llm-hint"
                :class="{ 'rtv-llm-hint--warn': dbxLlmReady === false }"
                :title="t('devbox.llm_route_hint')"
              >
                🤖 {{ t('devbox.llm_from') }}{{ t('devbox.llm_src_user') }}{{ dbxLlmReady === false ? t('devbox.llm_not_ready') : '' }}<a
                  v-if="dbxLlmReady === false"
                  href="#account/llm"
                  style="color: var(--a); margin-left: 6px"
                  :title="t('devbox.go_config')"
                >{{ t('devbox.go_config') }} ↗</a>
              </div>
              <!-- [DevBox 已生成态 12-03] 已有自动换发凭据时不再给生成表单（服务端 409 限一枚）：
                   展示已生成凭据 + 限一枚提示 + 管理/吊销位置（Workers 设备卡）。
                   生成成功当次仍优先展示 Token 结果（dbxResult），关闭后再展开走已生成视图。 -->
              <div v-if="dbxExisting && !dbxResult && !dbxInstall" class="rtv-credbox">
                <div class="rtv-cred-t">{{ t('devbox.existing_title') }}</div>
                <div class="rtv-cred-fld">
                  <label class="rtv-cred-lbl2">{{ t('credential.name') }}</label>
                  <code class="rtv-cred-code">{{ dbxExisting.name || '—' }}</code>
                  <div class="rtv-cred-desc">
                    {{ t('devbox.existing_scope', { scope: scopeLabel(dbxExisting.scope) }) }}
                  </div>
                  <div class="rtv-cred-sub">{{ t('devbox.existing_manage_hint') }}</div>
                  <label v-if="dbxExisting.relay_key_name" class="rtv-cred-lbl2">{{ t('devbox.existing_key_name') }}</label>
                  <code v-if="dbxExisting.relay_key_name" class="rtv-cred-code">{{ dbxExisting.relay_key_name }}</code>
                  <div v-if="dbxExisting.relay_key_name" class="rtv-cred-desc">{{ t('devbox.existing_key_desc') }}</div>
<!-- [凭据探测 12-22] 已有 appkey 的可用性来自 Worker list_templates
                       回报：pending/valid/invalid。invalid 时点「重新校验」会自动
                       回收旧 Key 再换发（无手工 API key 入口，AK/SK 见 General Settings）。
                       [P1-5] 展示 validation_status/validation_error/effective_state：
                       unknown（历史空态）绝不渲染成「可用」；effective_state 为
                       blocked_* 时优先按阻断态展示。 -->
                  <div
                    v-if="dbxExisting.validation_status || dbxExisting.validation_effective_state"
                    class="rtv-dbx-validation"
                  >
                    <DevboxValidationBadge
                      :visible="true"
                      :state="dbxValidationState(dbxExisting)"
                      :label="dbxValidationLabel(dbxExisting)"
                      :status="dbxExisting.validation_status || ''"
                      :effective-state="dbxExisting.validation_effective_state || ''"
                      :title="dbxExisting.validation_effective_state || ''"
                    />
                    <span class="rtv-cred-desc">{{ t('devbox.validation_label') }}</span>
                  </div>
                  <div v-if="dbxExisting.validation_error" class="rtv-cred-desc rtv-dbx-valerr">
                    {{ dbxExisting.validation_error }}
                  </div>
                  <div v-if="dbxExisting.validation_reason" class="rtv-cred-desc">{{ dbxExisting.validation_reason }}</div>
                  <div class="rtv-cred-btns" style="margin-top: 10px">
                    <button class="bt bt-o" :disabled="dbxBusy" @click="doDevboxRevalidate()">{{ t('devbox.revalidate') }}</button>
                    <button
                      v-if="dbxValidationState(dbxExisting) === 'invalid'"
                      class="bt bt-r rtv-dbx-regenerate"
                      :disabled="dbxBusy"
                      :title="t('devbox.existing_only_one')"
                      @click="doDevboxRegenerateAfterRevoke()"
                    >↻ {{ t('devbox.create') }} · {{ t('action.revoke') }}</button>
                  </div>
                  <div v-if="dbxError" class="rtv-cred-err">{{ dbxError.text }}</div>

                  <div class="rtv-cred-warn">
                    <svg
                      width="16"
                      height="16"
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="var(--rtv-warn)"
                      stroke-width="2"
                      stroke-linecap="round"
                      stroke-linejoin="round"
                      style="flex-shrink: 0; margin-top: 1px"
                    >
                      <path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z" />
                      <line x1="12" y1="9" x2="12" y2="13" />
                      <line x1="12" y1="17" x2="12.01" y2="17" />
                    </svg>
                    <span>{{ t('devbox.existing_only_one') }}</span>
                  </div>
                </div>
              </div>
              <!-- [DevBox 第四卡] 表单/结果同盒：结果态展示 Token + worker 一键安装命令 -->
              <!-- [二期 12-05] 一键安装轮询态最优先：排队后 5s 轮询 /api/devbox/credentials/install-status
                   （排队中/安装机安装中 → 成功进已生成视图 / 失败红字+吊销重建指引，无重试按钮 spec §〇-17）。 -->
              <div v-else class="rtv-credbox">
                <template v-if="dbxInstall">
                  <div class="rtv-cred-t">{{ t('devbox.auto_install_btn') }}</div>
                  <div class="rtv-cred-fld">
                    <div v-if="dbxInstall.status === 'succeeded'" class="rtv-cred-sub">
                      ✅ {{ t('devbox.install_succeeded', { name: dbxInstall.credential_name || dbxResult?.name || '—' }) }}
                    </div>
                    <div v-else-if="dbxInstall.status === 'failed' || dbxInstall.status === 'aborted'">
                      <div class="rtv-cred-err">{{ t('devbox.install_failed', { reason: dbxInstall.failure_reason || dbxInstall.status }) }}</div>
                      <!-- [12-07] 失败原因只是脚本末条 Error；完整 tail 折叠在这里，别让人
                           只能看到 "exit code 1" 去猜。无 tail 时不渲染。 -->
                      <details v-if="dbxInstall.log_excerpt" style="margin-top: 8px">
                        <summary class="rtv-cred-desc" style="cursor: pointer">{{ t('devbox.install_details') }}</summary>
                        <pre class="rtv-cred-log" style="margin-top: 6px; max-height: 220px; overflow: auto; white-space: pre-wrap; word-break: break-all; font-size: 11px; line-height: 1.5; padding: 8px; border-radius: 6px; background: var(--bg2, rgba(127,127,127,.08)); color: var(--t)">{{ dbxInstall.log_excerpt }}</pre>
                      </details>
                      <div class="rtv-cred-desc" style="margin-top: 6px">{{ t('devbox.install_abort_hint') }}</div>
                    </div>
                    <div v-else class="rtv-cred-sub">
                      <span class="rtv-spinner" style="display:inline-block;vertical-align:-2px"></span>
                      {{ dbxInstall.status === 'dispatched'
                          ? t('devbox.install_dispatched', { host: dbxInstall.host_name || '—' })
                          : t('devbox.install_pending') }}
                    </div>
                    <div class="rtv-cred-desc" style="margin-top: 6px">{{ t('devbox.install_poll_note') }}</div>
                    <div class="rtv-cred-btns" style="margin-top: 12px">
                      <button class="bt bt-o" @click="stopDbxInstallPoll(true)">{{ t('action.close') }}</button>
                    </div>
                  </div>
                </template>
                <template v-else-if="!dbxResult">
                  <div class="rtv-cred-t">{{ t('devbox.form_title') }}</div>
                  <div class="rtv-cred-fld">
                    <label class="rtv-cred-lbl2">{{ t('credential.name') }}</label>
                    <input v-model="dbxForm.name" class="rtv-cred-input" :placeholder="t('devbox.name_ph')" />
                    <label class="rtv-cred-lbl2" style="margin-top: 10px">{{ t('devbox.max_sandboxes') }}</label>
                    <input
                      v-model.number="dbxForm.maxSandbox"
                      type="number"
                      min="1"
                      :max="DBX_MAX_SANDBOXES || ''"
                      class="rtv-cred-input"
                      style="width: 120px"
                      :placeholder="t('devbox.max_sandboxes_ph')"
                    />
                    <div class="rtv-cred-desc">{{ t('devbox.max_sandboxes_desc') }}</div>
                    <div class="rtv-cred-desc">{{ t('devbox.form_desc') }}</div>
                    <div class="rtv-cred-btns" style="margin-top: 12px">
                      <!-- [二期 12-05] 池有健康安装机 → 主按钮即「一键安装」（凭据签发+自动排队装 worker）；
                           无机 → 维持原「生成」+ 手动装命令形态（spec §三-4）。 -->
                      <button class="bt bt-p" :disabled="dbxBusy" @click="doDevboxAutoCreate()">{{ dbxPoolOk ? t('devbox.auto_install_btn') : t('devbox.create') }}</button>
                      <button class="bt bt-o" @click="dbxExpanded = false">{{ t('action.cancel') }}</button>
                    </div>
                    <div v-if="dbxPoolOk === false" class="rtv-cred-desc" style="margin-top: 6px">{{ t('devbox.manual_install_hint') }}</div>
                    <!-- 生成失败就地展示（红字）——配额满等确定性错误转瞬即逝的 toast 留不住人；
                         detail 带 console_url 时把控制台字样渲染成新页签超链接 -->
                    <div v-if="dbxError" class="rtv-cred-err">
                      <template v-if="dbxError.url && dbxError.text.includes(DBX_CONSOLE_LABEL)">
                        {{ dbxError.text.split(DBX_CONSOLE_LABEL)[0] }}<a
                          :href="dbxError.url"
                          target="_blank"
                          rel="noopener"
                          class="rtv-cred-err-link"
                        >{{ DBX_CONSOLE_LABEL }}</a>{{ dbxError.text.split(DBX_CONSOLE_LABEL)[1] }}
                      </template>
                      <template v-else>{{ dbxError.text }}</template>
                    </div>
                  </div>
                </template>
                <template v-else>
                  <div class="rtv-cred-warn">
                    <svg
                      width="16"
                      height="16"
                      viewBox="0 0 24 24"
                      fill="none"
                      stroke="var(--rtv-warn)"
                      stroke-width="2"
                      stroke-linecap="round"
                      stroke-linejoin="round"
                      style="flex-shrink: 0; margin-top: 1px"
                    >
                      <path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z" />
                      <line x1="12" y1="9" x2="12" y2="13" />
                      <line x1="12" y1="17" x2="12.01" y2="17" />
                    </svg>
                    <span>{{ t('credential.sandbox_token_warning', { name: dbxResult.name, scope: scopeLabel(dbxResult.scope), platform: 'devbox' }) }}</span>
                  </div>
                  <label v-if="dbxResult.relay_key_name" class="rtv-cred-lbl2">{{ t('devbox.existing_key_name') }}</label>
                  <code v-if="dbxResult.relay_key_name" class="rtv-cred-code">{{ dbxResult.relay_key_name }}</code>
                  <div v-if="dbxResult.relay_key_name" class="rtv-cred-desc">{{ t('devbox.existing_key_desc') }}</div>
                  <label class="rtv-cred-lbl">Token</label>
                  <code class="rtv-cred-code">{{ dbxResult.token }}</code>
                  <div class="rtv-cred-sub">🐧 {{ t('devbox.result_install_hint') }}</div>
                  <code class="rtv-cred-code sm">{{ dbxResult.oneCmd }}</code>
                  <button class="bt bt-p rtv-cred-fullbtn" @click="copyText(dbxResult.oneCmd)">
                    {{ t('action.copy_one_cmd') }}
                  </button>
                  <div class="rtv-cred-desc">{{ t('devbox.result_install_desc') }}</div>
                  <div class="rtv-cred-btns" style="margin-top: 12px">
                    <button class="bt bt-o" @click="dbxResult = null; dbxForm.name = ''; dbxForm.maxSandbox = DBX_DEFAULT_SANDBOXES">{{ t('action.close') }}</button>
                  </div>
                </template>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import {
  initialRoles,
  visibleRoles,
  isChecked,
  toggle as toggleRoleTag,
  toPayload,
  droppedByScene,
} from './runtime-tag-link.js'
import {
  computeMissing as computeRtPluginMissing,
  computeHealth as computeRtPluginHealth,
  mergeInstalledRows as mergeRtPluginRows,
} from './runtime-plugin-scope.js'
import { ref, reactive, computed, onMounted, onBeforeUnmount, watch } from 'vue'
import { pluginsEnabled, isFeatureEnabled, uiConfig } from '@/lib/features'
import { engineWatermark, loadEngineMeta } from '@/lib/engineMeta.js'
import TinyLoadingTip from '@/components/ui/TinyLoadingTip.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import DevboxValidationBadge from './components/DevboxValidationBadge.vue'
import RepoPicker from '@/components/RepoPicker.vue'
import { useDevboxCredentials } from '../composables/useDevboxCredentials.js'
import {
  schemaFieldHelp as resolveFieldHelp,
  schemaFieldLabel as resolveFieldLabel,
  schemaFieldPlaceholder as resolveFieldPlaceholder,
  schemaGroupTitle as resolveGroupTitle,
} from '../composables/adminPlatformFields.js'
import {
  resolveRuntimesInitialTab,
  applyRuntimesTabHistory,
} from './runtime-tab-url.js'

const props = defineProps({ initialTab: { type: String, default: '' } })

const G = globalThis
const showSunsetBanner = Date.now() < Date.parse('2026-12-31T00:00:00+08:00')
// Issue #3395：插件市场前端入口开关（服务端注入 window.__FEATURES__，默认开）
const showPlugins = pluginsEnabled()

// ═══ 常量（与老代码一致） ═══
// 配色：Tailwind 600（亮色）/ 400（暗色）双档，全部走页面内 CSS 变量，
// 药丸只用「基色 14% 淡底 + 基色实字」，一个公式吃两主题。
const HEALTH_NAMES = {
  online: 'online',
  recently_lost: 'recently_lost',
  offline: 'offline',
  about_to_gc: 'about_to_gc',
}
// 徽章底色由 CSS 用 color-mix 现算（16% / 暗色 22%），这里只留一个基色给圆点用
const HEALTH_BADGE = {
  online: { color: 'var(--rtv-ok)', bg: 'var(--rtv-ok)' },
  recently_lost: { color: 'var(--rtv-warn)', bg: 'var(--rtv-warn)' },
  offline: { color: 'var(--t3)', bg: 'var(--t3)' },
  about_to_gc: { color: 'var(--rtv-bad)', bg: 'var(--rtv-bad)' },
}
const SCOPE_BADGE_CFG = {
  global: { color: 'var(--rtv-sc-global)', bg: 'var(--rtv-sc-global)' },
  repo: { color: 'var(--rtv-sc-repo)', bg: 'var(--rtv-sc-repo)' },
  user: { color: 'var(--rtv-sc-user)', bg: 'var(--rtv-sc-user)' },
  local: { color: 'var(--rtv-sc-local)', bg: 'var(--rtv-sc-local)' },
}
const ENGINE_DOT = {
  opencode: 'var(--rtv-en-opencode)',
  hermes: 'var(--rtv-en-hermes)',
  codearts: 'var(--rtv-en-codearts)',
  codex: 'var(--rtv-en-codex)',
  aishell: 'var(--rtv-en-aishell)',
}
const SCENE_TAG_COLORS = {
  default: 'var(--rtv-scn-default)',
  'cloud-native': 'var(--rtv-scn-cloud-native)',
  iac: 'var(--rtv-scn-iac)',
  'agent-dev': 'var(--rtv-scn-agent-dev)',
  'skill-dev': 'var(--rtv-scn-skill-dev)',
  'api-skill-dev': 'var(--rtv-scn-api-skill-dev)',
  'blog-publish': 'var(--rtv-scn-blog-publish)',
}
// Issue #3396：chat 进角色标签值域（与后端 AGENT_TAGS 对账锁定，6 角色）
const RT_TAG_COLORS = {
  all: 'var(--rtv-tg-all)',
  vod: 'var(--rtv-tg-vod)',
  issue: 'var(--rtv-tg-issue)',
  coding: 'var(--rtv-tg-coding)',
  qa: 'var(--rtv-tg-qa)',
  sre: 'var(--rtv-tg-sre)',
  chat: 'var(--rtv-tg-chat)',
}
const RT_TAG_OPTIONS = ['all', 'vod', 'issue', 'coding', 'qa', 'sre', 'chat']
// 不参与「场景可用角色」过滤的角色档（Issue #3396 复审 b 方案）：
// all = 互斥哨兵；chat = 对话助手能力位，不属于任何流水线场景（场景节点的 tag 只有
// vod/issue/coding/qa/sre），若让它参与场景过滤，绑了场景的引擎永远勾不上 Chat。
const SCENE_FILTER_EXEMPT_TAGS = ['all', 'chat']
const HEALTH_ORDER = { online: 0, recently_lost: 1, offline: 2, about_to_gc: 3 }
const DEV_STATUS_COLORS = {
  'cde.0000': '#64748b',
  'cde.0001': 'var(--rtv-sc-global)',
  'cde.0002': 'var(--rtv-ok)',
  'cde.0003': 'var(--rtv-sc-global)',
  'cde.0004': 'var(--rtv-ok)',
  'cde.0005': 'var(--rtv-warn)',
  'cde.0006': 'var(--rtv-bad)',
  'cde.0007': 'var(--rtv-warn)',
  'cde.0008': 'var(--rtv-warn)',
  'cde.0009': '#94a3b8',
  'cde.1001': 'var(--rtv-bad)',
  'cde.1002': 'var(--rtv-bad)',
  'cde.1003': 'var(--rtv-bad)',
  'cde.1004': 'var(--rtv-bad)',
}
const BUSY_STATES = ['cde.0001', 'cde.0003', 'cde.0005', 'cde.0006', 'cde.0007', 'cde.0008']
// B2 待定数值：分页档位只读服务端下发的 window.__FEATURES__.ui（src/api/frontend_flags.py），
// 未配置时为 <undecided: ...> 占位，前端不写入默认值/边界，此时一次拉取全部；登记见
// docs/10-design/grape-context/pending-values.md。
const _UI = uiConfig()
const PAGE_SIZE_OPTIONS = _UI.pageSizes

// ═══ 状态 ═══
const initialRuntimesTab = resolveRuntimesInitialTab(
  props.initialTab, G.window.location.hash,
)
const tab = ref(initialRuntimesTab)
const loaded = ref(false)
const loadError = ref('')
const runtimes = ref([])
const devices = ref([])
const needsReissue = ref([])
const rtTotal = ref(0)
const devTotal = ref(0)
// Issue #4952：统计口径改用服务端匹配结果集的健康分布（与分页解耦）
const rtHealthStats = ref(null)
const devHealthStats = ref(null)
// Issue #4952：筛选档位改为服务端 facets（q/scope/range 后全量去重，翻页/选中不漂移）
const rtFacets = ref(null)
const devFacets = ref(null)
const page = ref(1)
const devPage = ref(1)
const enginePageSize = ref(_UI.pageSizeDefault)
const devPageSize = ref(_UI.pageSizeDefault)
const search = ref('')
const searchDraft = ref('')
const filterType = ref('')
const filterScope = ref('')
const filterScene = ref([])
const filterTag = ref([])
// Issue #473：范围筛选（后端 range 参数 all/repo/user）——旧 runtimes.js _RT_RANGE_OPTIONS 移植
const rtRange = ref('all')
const RT_RANGE_OPTIONS = [
  { key: 'all', labelKey: 'rt_range_all' },
  { key: 'repo', labelKey: 'rt_range_repo' },
  { key: 'user', labelKey: 'rt_range_user' },
]
// Issue #1167：是否存在用户激活的筛选（与 clearFilters 重置范围保持一致）
const hasActiveFilters = computed(function () {
  return !!(
    filterScope.value ||
    filterType.value ||
    (Array.isArray(filterScene.value) ? filterScene.value.length : 0) ||
    (Array.isArray(filterTag.value) ? filterTag.value.length : 0) ||
    search.value ||
    (rtRange.value && rtRange.value !== 'all')
  )
})
// Issue #475/#498：健康帮助提示 key —— 后端口径（health_abnormal/health_reason）优先，
// 旧缓存无字段时回退派生信号推导（与旧 runtimes.js _healthHelpHint 完全同序）
function healthHintKey(rt) {
  if (!rt) return ''
  const h = rt.health || rt.status || 'offline'
  if (h === 'about_to_gc') return 'health.hint.about_to_gc'
  if (h === 'offline') return 'health.hint.offline'
  if (h === 'recently_lost') return 'health.hint.recently_lost'
  if (rt.health_reason) return 'health.hint.' + rt.health_reason
  if (rt.health_abnormal === false) return ''
  if ((rt.health_consecutive_failures || 0) > 0) return 'health.hint.consecutive_failures'
  if (rt.health_heartbeat_alive === false) return 'health.hint.heartbeat_lost'
  if (rt.health_score !== null && rt.health_score !== undefined && rt.health_score < 50)
    return 'health.hint.low_score'
  return ''
}
function isAbnormalEngine(rt) {
  if (!rt) return false
  const h = rt.health || rt.status || 'offline'
  if (h !== 'online') return true
  if (rt.health_abnormal !== undefined && rt.health_abnormal !== null)
    return rt.health_abnormal === true
  return (
    (rt.health_consecutive_failures || 0) > 0 ||
    rt.health_heartbeat_alive === false ||
    (rt.health_score !== null && rt.health_score !== undefined && rt.health_score < 50)
  )
}
function abnormalBorderColor(rt) {
  const h = rt.health || rt.status || 'offline'
  if (h === 'about_to_gc' || h === 'offline') return 'var(--bar-bad)'
  if (rt.health_abnormal !== undefined && rt.health_abnormal !== null) {
    return rt.health_abnormal === true ? 'var(--bar-bad)' : ''
  }
  if ((rt.health_consecutive_failures || 0) > 0 || rt.health_heartbeat_alive === false)
    return 'var(--bar-bad)'
  return ''
}
// Issue #498：worker 版本落后是独立提示（琥珀标签），不参与异常描边
function workerVersionStale(rt) {
  return !!(rt && rt.worker_version_stale)
}
const sceneDropdown = ref(false)
const tagDropdown = ref(false)
const devAvailScopes = ref([])
const devAvailTypes = ref([])
// 场景标签缓存（dashboard.js typeof 引用的契约——entry 桥到 window）
const sceneTagsCache = ref(null)
// 引擎多源索引（Issue #364）
const engineIndex = reactive({})
// 引擎详情
const engineDetail = ref(null)
const edSceneTags = ref([])
const edAgentTags = ref([])
const edMaxConcurrent = ref(20)
const edSkillQuery = ref('')
const skillScanning = ref(false)
const skillDetail = ref(null)
let skillScanDirty = false
// scope 切换
const scopeSwitcher = reactive({ open: false, cid: 0, scope: 'repo', repoKey: '', repoKeys: [], primaryRepoKey: '' })
// 添加设备侧边栏
const addPanel = reactive({ open: false })
const credExpanded = ref(false)
const devExpanded = ref(false)
// [DevBox 第四卡 12-02] admin 配置 devbox_relay_url 才渲染（feature flag 门控）
const devboxAutoEnabled = isFeatureEnabled('devbox_auto', false)
const {
  dbxExpanded, dbxBusy, dbxForm, dbxResult, dbxError, DBX_CONSOLE_LABEL,
  dbxExisting, dbxLlmReady, dbxPoolOk, dbxInstall,
  loadDevboxStatus, startDbxInstallPoll, stopDbxInstallPoll, doDevboxAutoCreate,
  checkDbxLlmReady,
  dbxValidationState, dbxValidationLabel, doDevboxRevalidate, doDevboxRegenerateAfterRevoke,
} = useDevboxCredentials({
  api: () => G.API,
  app: () => G.app,
  t,
  tc,
  reload: resetPageAndReload,
  revoke: revokeCredential,
  devboxAutoEnabled,
})
// DevBox 沙箱上限/默认值（五源：1.来源=后端 devbox 凭据约束 2.约束=单用户沙箱数帽
// 数值来源：env VITE_DEVBOX_MAX_SANDBOXES / VITE_DEVBOX_DEFAULT_SANDBOXES 覆盖
// F8: PLACEHOLDER 20/10 → null=功能禁用（同 1221-2 B2 终极配方：env 未设=null=禁用+console.info）
// 登记 docs/issue-6890/pending-values.md — 不得作为最终默认，仅占位待决策
const DBX_MAX_SANDBOXES = import.meta.env.VITE_DEVBOX_MAX_SANDBOXES ? Number(import.meta.env.VITE_DEVBOX_MAX_SANDBOXES) : null  // F8: null=禁用
const DBX_DEFAULT_SANDBOXES = import.meta.env.VITE_DEVBOX_DEFAULT_SANDBOXES ? Number(import.meta.env.VITE_DEVBOX_DEFAULT_SANDBOXES) : null  // F8: null=禁用
if (!import.meta.env.VITE_DEVBOX_MAX_SANDBOXES) {
  console.info('[RuntimesView] DBX_MAX_SANDBOXES not set (env VITE_DEVBOX_MAX_SANDBOXES); devbox sandbox limit disabled until backend constraint is confirmed')
}
const credForm = reactive({ name: '', scope: 'user', repoKey: '', repoKeys: [], primaryRepoKey: '', maxConcurrent: 0 })
// Issue #6713：无可用仓库时 repo scope 置灰，只保留个人 scope（不允许保存空集合）。
// null=未知（未加载/加载失败，保持可用，后端仍以 400 兜底）。
const repoAvailable = ref(null)
function loadRepoAvailability() {
  try {
    // 候选口径与 RepoPicker 一致：不传 org_id/project_id（仓库可跨项目/跨组织绑定，
    // 两者只作选择器内的视图过滤）。带当前组织收窄会把「当前团队项目下未加入任何
    // 仓库、但可见其它项目仓库」的用户误置灰，阻断合法绑定。
    API()
      .get('/settings/runtime-credentials/repo-options?org_id=&project_id=')
      .then(function (d) {
        const projects = (d && d.projects) || []
        repoAvailable.value = projects.some(function (p) {
          return (p.repos || []).length > 0
        })
      })
      .catch(function () {
        repoAvailable.value = null
      })
  } catch (e) {
    repoAvailable.value = null
  }
}
const credResult = ref(null)
// AI Devspace
const devspaces = ref([])
const devspaceLoading = ref(false)
const devspaceError = ref(null)
const devspaceAuto = ref(false)
let devspaceTimer = null
let grapeUsername = ''

const API = () => G.API
const app = () => G.app
function t(key, vars) {
  return G.I18N.t('runtimes.' + key, vars)
}
// 后端 warnings 只回稳定 code（不回异常原文）：文案在前端本地化，
// 未登记的 code 走兜底文案并把 code 带上，便于排查。
const WARN_I18N = {
  sandbox_provider_registration_failed: 'credential.warn_sandbox_provider_registration_failed',
}
function warnText(code) {
  const key = WARN_I18N[code]
  return key ? t(key) : t('credential.warn_unknown', { code: String(code) })
}
// Issue #4349：engine_uid 比对结果——引擎上报 uid 未命中平台记录（stale）时的
// 提示文案：列出近期失效上报的 uid 与次数，指向重新注册回填。
function engineUidStaleTitle(rt) {
  const reps = rt && rt.engine_uid_stale_reports ? rt.engine_uid_stale_reports : []
  const uids = reps
    .map(function (r) {
      return r.uid + ' ×' + r.count
    })
    .join(', ')
  return t('label.engine_uid_stale_tip', { uids: uids })
}
function tc(key) {
  const v = G.I18N.t('common.' + key)
  return v && v !== 'common.' + key
    ? v
    : key === 'loading'
      ? '加载中...'
      : key === 'confirm'
        ? '确认'
        : key
}
function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;')
}
const currentUser = computed(() => {
  try {
    const u = JSON.parse(G.localStorage.getItem('user') || 'null')
    return (u && (u.nickname || u.username)) || ''
  } catch (e) {
    return ''
  }
})
function currentRepo() {
  return app().currentRepo ? app().currentRepo() : null
}
function repoQs() {
  const repo = currentRepo()
  return repo && repo.fullName ? '?repo=' + encodeURIComponent(repo.fullName) : ''
}
// Issue #3169 P1-2：插件端点按 repo_key 鉴权（JWT 空 repo_key → 403），
// 与壳层 currentRepo 同源，不放宽后端作用域校验。
function repoKeyValue() {
  const repo = currentRepo()
  return repo ? repo.repoKey || repo.fullName || '' : ''
}
function healthLabel(h) {
  return t('health.' + (HEALTH_NAMES[h] || 'offline'))
}
function scopeLabel(s) {
  return t('scope.' + (s || 'global'))
}
function scopeShort(s) {
  return s === 'global'
    ? t('scope.global')
    : s === 'repo'
      ? t('scope.repo')
      : s === 'user'
        ? t('scope.user')
        : s
}
function scopeKey(rt) {
  return rt.is_local || rt.credential_id === 0 ? 'local' : rt.scope || 'global'
}
function scopeBadgeLabel(rt) {
  return t('scope.' + scopeKey(rt))
}
function rtTagLabel(tg) {
  return tg === 'all'
    ? t('tag.all')
    : { vod: 'Aligner', issue: 'Planner', coding: 'Generator', qa: 'Validator', sre: 'Releaser', chat: 'Chat' }[tg] || tg
}
function sceneDisplayName(name) {
  if (!sceneTagsCache.value) return name
  const s = sceneTagsCache.value.find((x) => x.name === name)
  return s ? s.display_name : name
}
function relTime(iso) {
  if (!iso) return t('time.not_online')
  try {
    const diff = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000)
    if (diff < 60) return t('time.seconds_ago', { n: Math.round(diff) })
    if (diff < 3600) return t('time.minutes_ago', { n: Math.round(diff / 60) })
    return t('time.hours_ago', { n: Math.round(diff / 3600) })
  } catch (e) {
    return iso
  }
}
// Issue #701：worker/设备显示名唯一来源 runtime_credentials.name；空名统一占位「未命名设备」，
// 不回退边端自报 device_name（#465 的回退口径已废弃，避免同一机器在不同页面叫不同名字）。
function workerDisplayName(wk) {
  const n = String((wk && wk.name) || '').trim()
  return n || tc('unnamed_worker')
}
// Issue #1310：引擎显示名统一「引擎名（凭据名）」——引擎名取 display_name/engine_name/name，
// instance_name 仅作最后兼容，避免展示设备派生名。
function engineDisplayName(rt) {
  if (!rt) return ''
  return rt.display_name || rt.engine_name || rt.name || rt.instance_name || ''
}
// Issue #865：模型展示——配置模型（worker 上报/本机配置）优先 → 最近使用模型 → —
function engineModelDisplay(rt) {
  const configured = (rt && rt.model_name) || ''
  if (configured) return configured
  const recent = ((rt && rt.recent_models) || [])[0]
  if (recent && recent.model) return recent.model + ' (' + t('label.model_recent_short') + ')'
  return '—'
}
function engineModelTooltip(rt) {
  const configured = (rt && rt.model_name) || ''
  if (configured) {
    const src =
      rt.model_source === 'local_config'
        ? t('label.model_source_local')
        : t('label.model_source_report')
    return configured + ' · ' + src
  }
  return t('label.model_fallback_hint')
}
function recentModelList(rt) {
  return (rt && rt.recent_models) || []
}
function copyText(txt) {
  try {
    G.navigator.clipboard.writeText(txt).then(() => app().showToast(t('credential.toast_copied')))
  } catch (e) {
    const ta = document.createElement('textarea')
    ta.value = txt
    document.body.appendChild(ta)
    ta.select()
    document.execCommand('copy')
    document.body.removeChild(ta)
    app().showToast(t('credential.toast_copied'))
  }
}
function healthScoreHtml(rt) {
  const s = rt.health_score
  if (s === null || s === undefined) return '—'
  const c = s === 0 ? 'var(--r)' : s < 50 ? 'var(--y)' : 'var(--g)'
  const hb = rt.health_heartbeat_alive === false ? esc(t('health_lost')) : ''
  const cf =
    rt.health_consecutive_failures > 0
      ? ` <span class="ts t3" style="font-size:11px">${esc(t('health_failures', { n: rt.health_consecutive_failures }))}</span>`
      : ''
  return (
    `<span style="color:${c};font-weight:600">${s}</span>${cf}` +
    (hb ? `<span class="ts t3" style="font-size:11px">${hb}</span>` : '')
  )
}
function engineTagSummary(tags) {
  // 引擎卡片标签行只展示能力标签；engine:/scope:/scene: 为派生匹配行（卡片上已有
  // 「引擎类型」「场景」「范围」行可读，口径同 DashboardView.plainTags），不重复显示
  const shown = (tags || []).filter(function (x) {
    return String(x || '').indexOf(':') < 0
  })
  if (!shown.length)
    return `<span style="color:var(--wb-subtle,var(--t3));font-size:11px">${t('empty.unassigned')}</span>`
  return shown
    .map((x) => {
      const color = RT_TAG_COLORS[x] || 'var(--rtv-tg-all)'
      return `<span style="font-size:11px;padding:2px 8px;border-radius:999px;font-weight:500;color:${color};background:color-mix(in srgb, ${color} 14%, transparent)">${esc(rtTagLabel(x)) || esc(x)}</span>`
    })
    .join('')
}
function sceneTagSummary(tags) {
  if (!tags || !tags.length)
    return `<span style="color:var(--wb-subtle,var(--t3));font-size:11px">${t('empty.unassigned')}</span>`
  return tags
    .map((x) => {
      const dn = sceneDisplayName(x)
      const color = SCENE_TAG_COLORS[x] || 'var(--rtv-scn-default)'
      return `<span style="font-size:11px;padding:2px 8px;border-radius:999px;font-weight:500;color:${color};background:color-mix(in srgb, ${color} 14%, transparent)">${esc(dn)}</span>`
    })
    .join('')
}
function gotoProviderDetail(providerId) {
  // B5：凭据卡「详情」→ #sandbox/provider/{id}（app.nav 触发视图切换+history）
  if (G.app && G.app.nav) G.app.nav('sandbox', 'provider/' + providerId)
}
function platformDisabled(x) {
  // B5：沙箱引擎卡看 is_sandbox，凭据卡看 cred_type（后端两路字段）
  return !!((x.cred_type === 'sandbox' || x.is_sandbox) && x.platform_enabled === false)
}
function cardAlertStyle(rt) {
  if (!rt) return undefined
  if (isAbnormalEngine(rt)) {
    const red = abnormalBorderColor(rt)
    if (red) return { borderColor: red }
  }
  if (platformDisabled(rt) || rt.roles_disabled) return { borderColor: 'var(--bar-bad)' }
  return undefined
}
function isOwner(d) {
  return !!(d.owner && grapeUsername && d.owner === grapeUsername)
}
function canManage(d) {
  return !!(d.credential_id && isOwner(d))
}

// ═══ 数据加载 ═══
// Issue #1167（MR 1008 口径）：空数据只在「无任何激活筛选」时才算真·空组织。
// 有筛选时保持主内容渲染（筛选栏 + ✕ 清除 + 列表区内联「暂无引擎」），
// 否则整条筛选栏会被居中空态顶掉，用户只能 F5 才能撤销筛选。
const isEmpty = computed(
  () =>
    loaded.value &&
    !loadError.value &&
    !runtimes.value.length &&
    !devices.value.length &&
    !hasActiveFilters.value
)
function pagedQuery(currentPage, pageSize) {
  return pageSize
    ? '?page=' + currentPage + '&page_size=' + pageSize
    : '?page_size=0'
}
function loadRuntimesData() {
  let qs = pagedQuery(page.value, enginePageSize.value)
  // Issue #4952：搜索条件下发服务端，在分页切片前对全量可见集匹配
  if (search.value) qs += '&q=' + encodeURIComponent(search.value)
  // Issue #4952：type/scene/tag 下发服务端，在分页切片前对全量可见集过滤
  if (filterType.value) qs += '&type=' + encodeURIComponent(filterType.value)
  if (filterScene.value.length) qs += '&scene=' + encodeURIComponent(filterScene.value.join(','))
  if (filterTag.value.length) qs += '&tag=' + encodeURIComponent(filterTag.value.join(','))
  if (filterScope.value) qs += '&scope=' + encodeURIComponent(filterScope.value)
  if (rtRange.value && rtRange.value !== 'all') qs += '&range=' + encodeURIComponent(rtRange.value)
  const repo = currentRepo()
  if (repo && repo.fullName) qs += '&repo=' + encodeURIComponent(repo.fullName)
  API()
    .get('/settings/agent-runtimes' + qs)
    .then(function (d) {
      if (G.window._currentView !== 'runtimes') return
      rtTotal.value = d.total || 0
      needsReissue.value = d.needs_reissue || []
      rtHealthStats.value = d.health_stats || null
      rtFacets.value = d.facets || null
      runtimes.value = (d && d.runtimes) || []
      devices.value = (d && d.devices) || devices.value
      loaded.value = true
      loadError.value = ''
      rebuildEngineIndex()
      ensureSceneTags()
    })
    .catch(function (e) {
      if (e.name === 'AbortError' && e.silent) return
      if (G.window._currentView !== 'runtimes') return
      loadError.value = (t('toast.load_failed') || '加载失败') + ': ' + (e.message || '')
      loaded.value = true
    })
}
// Issue #2133：场景解绑 / spawn_failed 降级的兜底入口——按解绑记录重建场景绑定
// 并做任务绑定对账（幂等，可重复点）。正式界面不暴露运维面板，只给这一颗按钮。
function readdEngine(rt) {
  G.app.showConfirm(t('label.readd_confirm'), function () {
    G.API.post('/settings/agent-runtimes/' + rt.id + '/readd' + repoQs(), {})
      .then(function (d) {
        app().showToast(
          t('label.readd_done', {
            b: (d.bindings || []).length,
            t: (d.terminalized || []).length + (d.released || []).length,
          })
        )
        loadRuntimesData()
      })
      .catch(function (e) {
        app().showToast((e && e.message) || t('label.readd_failed'))
      })
  })
}

function loadRuntimeDevices() {
  let qs = pagedQuery(devPage.value, devPageSize.value)
  if (filterScope.value) qs += '&scope=' + encodeURIComponent(filterScope.value)
  if (rtRange.value && rtRange.value !== 'all') qs += '&range=' + encodeURIComponent(rtRange.value)
  if (filterType.value) qs += '&type=' + encodeURIComponent(filterType.value)
  if (search.value) qs += '&q=' + encodeURIComponent(search.value)
  const repo = currentRepo()
  if (repo && repo.fullName) qs += '&repo=' + encodeURIComponent(repo.fullName)
  API()
    .get('/settings/runtime-devices' + qs)
    .then(function (d) {
      if (G.window._currentView !== 'runtimes') return
      devTotal.value = d.total || 0
      devHealthStats.value = d.health_stats || null
      devFacets.value = d.facets || null
      devAvailScopes.value = d.avail_scopes || []
      devAvailTypes.value = d.avail_types || []
      devices.value = d.devices || []
      loaded.value = true
      loadError.value = ''
      rebuildEngineIndex()
    })
    .catch(function (e) {
      if (e.name === 'AbortError' && e.silent) return
      if (G.window._currentView !== 'runtimes') return
      loadError.value = (t('toast.load_failed') || '加载失败') + ': ' + (e.message || '')
      loaded.value = true
    })
}
// Issue #364: 引擎多源索引
function rebuildEngineIndex() {
  runtimes.value.forEach(function (rt) {
    if (rt && rt.id !== undefined) engineIndex[rt.id] = rt
  })
  devices.value.forEach(function (d) {
    ;(d.runtimes || []).forEach(function (rt) {
      if (!rt || rt.id === undefined || engineIndex[rt.id]) return
      engineIndex[rt.id] = Object.assign({}, rt, {
        credential_id: d.credential_id,
        worker_name: workerDisplayName(d),
        worker_ip: d.worker_ip || '',
        scope: d.scope || 'global',
        owner: d.owner || '',
        is_local: d.credential_id === 0,
        _partial: true,
      })
    })
  })
}
function ensureSceneTags(cb) {
  if (sceneTagsCache.value) {
    if (cb) cb(sceneTagsCache.value)
    return
  }
  API()
    .get('/runtime/scene-tags')
    .then(function (d) {
      sceneTagsCache.value = d.scenes || []
      if (cb) cb(sceneTagsCache.value)
    })
    .catch(function () {
      sceneTagsCache.value = []
      if (cb) cb(sceneTagsCache.value)
    })
}

// ═══ 筛选/分页 ═══
function syncTabUrl(t, mode) {
  applyRuntimesTabHistory(G.window && G.window.history, t, mode)
}
function switchTab(t) {
  if (tab.value === t) return
  tab.value = t
  syncTabUrl(t, 'push')
  sceneDropdown.value = false
  tagDropdown.value = false
  if (t === 'workers') loadRuntimeDevices()
  else loadRuntimesData()
}
function applySearch() {
  search.value = searchDraft.value
  resetPageAndReload()
}
function toggleType(ty) {
  filterType.value = filterType.value === ty ? '' : ty
  resetPageAndReload()
}
function toggleScope(s) {
  filterScope.value = filterScope.value === s ? '' : s
  resetPageAndReload()
}
function toggleMulti(kind, val) {
  const arr = kind === 'scene' ? filterScene : filterTag
  const i = arr.value.indexOf(val)
  if (i >= 0) arr.value.splice(i, 1)
  else arr.value.push(val)
  resetPageAndReload()
}
function setRange(k) {
  if (rtRange.value === k) return
  rtRange.value = k
  resetPageAndReload()
}
function clearFilters() {
  rtRange.value = 'all'
  filterType.value = ''
  filterScope.value = ''
  filterScene.value = []
  filterTag.value = ''
  filterTag.value = []
  search.value = ''
  searchDraft.value = ''
  resetPageAndReload()
}
function resetPageAndReload() {
  if (tab.value === 'engines') {
    page.value = 1
    loadRuntimesData()
  } else {
    devPage.value = 1
    loadRuntimeDevices()
  }
}
function goPage(which, p) {
  if (which === 'engines') {
    page.value = Math.max(1, p)
    loadRuntimesData()
  } else {
    devPage.value = Math.max(1, p)
    loadRuntimeDevices()
  }
}
function totalPages(which) {
  const total = which === 'engines' ? rtTotal.value : devTotal.value
  const size = which === 'engines' ? enginePageSize.value : devPageSize.value
  if (!size) return 1
  return Math.ceil(total / size)
}
function pagerButtons(which) {
  const pages = Math.max(1, totalPages(which))
  const cur = which === 'engines' ? page.value : devPage.value
  if (pages <= 7) {
    const all = []
    for (let i = 1; i <= pages; i++) all.push(i)
    return all
  }
  const set = new Set([1, pages, cur - 1, cur, cur + 1].filter(function (n) {
    return n >= 1 && n <= pages
  }))
  const out = []
  let prev = 0
  Array.from(set)
    .sort(function (a, b) {
      return a - b
    })
    .forEach(function (n) {
      if (prev && n - prev > 1) out.push('…')
      out.push(n)
      prev = n
    })
  return out
}
// 引擎表格分页：首末固定 + 当前页前后各一页，其余折叠为省略号
const enginePageButtons = computed(function () {
  return pagerButtons('engines')
})
const workerPageButtons = computed(function () {
  return pagerButtons('workers')
})
function setEnginePageSize(v) {
  const n = parseInt(v, 10)
  if (!PAGE_SIZE_OPTIONS.includes(n) || n === enginePageSize.value) return
  enginePageSize.value = n
  page.value = 1
  loadRuntimesData()
}
function setWorkerPageSize(v) {
  const n = parseInt(v, 10)
  if (!PAGE_SIZE_OPTIONS.includes(n) || n === devPageSize.value) return
  devPageSize.value = n
  devPage.value = 1
  loadRuntimeDevices()
}
// 跳页输入：非数字回落到当前页码，越界夹到首末页
function engineGoto(raw, el) {
  const n = parseInt(String(raw == null ? '' : raw).replace(/[^\d]/g, ''), 10)
  if (!isNaN(n)) {
    const tp = Math.max(1, totalPages('engines'))
    const target = Math.min(Math.max(1, n), tp)
    if (target !== page.value) goPage('engines', target)
  }
  if (el) el.value = String(page.value)
}
function workerGoto(raw, el) {
  const n = parseInt(String(raw == null ? '' : raw).replace(/[^\d]/g, ''), 10)
  if (!isNaN(n)) {
    const tp = Math.max(1, totalPages('workers'))
    const target = Math.min(Math.max(1, n), tp)
    if (target !== devPage.value) goPage('workers', target)
  }
  if (el) el.value = String(devPage.value)
}
// 筛选选项
const availTypes = computed(() => {
  if (tab.value === 'engines') {
    // Issue #4952：类型档位优先取服务端 facets（全量去重），无 facets 回退当前页
    if (rtFacets.value && Array.isArray(rtFacets.value.types)) return rtFacets.value.types
    // [B6 尾/C08-A2] 类型筛选标签=后端 annotate 的 page_type 单源派生，前端零引擎名判定
    const types = []
    runtimes.value.forEach((e) => {
      const tn = e.page_type || ''
      if (tn && !types.includes(tn)) types.push(tn)
    })
    return types
  }
  if (devFacets.value && Array.isArray(devFacets.value.types)) return devFacets.value.types
  return devAvailTypes.value || []
})
const engAvailScopes = computed(() =>
  [
    ...new Set(
      runtimes.value.map((r) =>
        r.is_local || r.credential_id === 0 ? 'local' : r.scope || 'global'
      )
    ),
  ].filter((s) => ['local', 'user', 'repo', 'global'].includes(s))
)
const availScopes = computed(() =>
  tab.value === 'engines' ? engAvailScopes.value : devAvailScopes.value || []
)
const availScenes = computed(() => {
  // Issue #4952：场景档位优先取服务端 facets，无 facets 回退当前页
  if (rtFacets.value && Array.isArray(rtFacets.value.scenes)) return rtFacets.value.scenes
  return [...new Set(runtimes.value.flatMap((rt) => rt.scene_tags || []))].filter(Boolean)
})
// 「角色标签」筛选下拉 = 固定角色档（与引擎详情弹窗 edTagOptions 同源）；
// 数据派生的 agent_tags 里混着 engine:/scope:/scene: 冒号行，不能当角色档展示（用户 2026-11-18 裁定）
// Issue #4952：facets.tags 仅供服务端筛选口径核对，不覆盖该固定角色档组。
const availTags = RT_TAG_OPTIONS
// Issue #4952：search/type/scene/tag 均已在服务端对全量可见集过滤（分页切片前），
// 此函数仅保留页内排序，不再做任何二次过滤，避免前后端口径漂移。
function filterEngines(list) {
  return list.slice()
}
const filteredEngines = computed(() => {
  const list = filterEngines(runtimes.value)
  list.sort((a, b) => (b.is_local ? 1 : 0) - (a.is_local ? 1 : 0))
  sortByHealth(list)
  sortByName(list)
  return list
})
const sortedDevices = computed(() => {
  const list = devices.value.slice()
  sortByHealth(list)
  sortByName(list)
  return list
})
const summaryList = computed(() =>
  tab.value === 'engines' ? filteredEngines.value : sortedDevices.value
)
// Issue #4952：统计栏总数/分布取服务端匹配结果集（total/health_stats），
// 与分页解耦；接口未返回 health_stats 时回退本地计算当前页，保持兼容。
const summaryStats = computed(() =>
  tab.value === 'engines' ? rtHealthStats.value : devHealthStats.value
)
// Issue #4952：type/scene/tag 已随 q 一起下发服务端，health_stats/total 即
// 「筛选后整体结果」口径（与分页解耦）；仅接口未返回 health_stats 时回退当前页统计。
const summaryTotal = computed(() => {
  const stats = summaryStats.value
  if (stats && typeof stats.total === 'number') return stats.total
  return tab.value === 'engines' ? rtTotal.value : devTotal.value
})
const summaryCounts = computed(() => {
  const stats = summaryStats.value
  const counts = { online: 0, recently_lost: 0, offline: 0, about_to_gc: 0 }
  if (stats) {
    Object.keys(counts).forEach((k) => {
      counts[k] = stats[k] || 0
    })
  } else {
    summaryList.value.forEach((e) => {
      const k = e.health || e.status || 'offline'
      counts[k] = (counts[k] || 0) + 1
    })
  }
  return Object.keys(counts).map((k) => ({ k, n: counts[k] }))
})
const workbenchSummaryCounts = computed(() => summaryCounts.value.filter(({ k, n }) =>
  k === 'online' || k === 'offline' || n > 0 || (tab.value === 'engines' && k === 'about_to_gc')
))
function sortByHealth(list) {
  return list.sort((a, b) => {
    const ha = HEALTH_ORDER[a.health || a.status || 'offline'] ?? 9
    const hb = HEALTH_ORDER[b.health || b.status || 'offline'] ?? 9
    return ha - hb
  })
}
// Issue #1310/#701：引擎按「引擎名（凭据名）」排序、设备按显示名（workerDisplayName）排序
function sortListName(x) {
  if (x && Array.isArray(x.runtimes)) return workerDisplayName(x) || ''
  return engineDisplayName(x) || x.instance_name || x.name || ''
}
function sortByName(list) {
  return list.sort((a, b) => {
    const na = sortListName(a).toLowerCase()
    const nb = sortListName(b).toLowerCase()
    return na.localeCompare(nb)
  })
}

// ═══ 刷新 ═══
function refreshRuntimes() {
  stopDevspaceAuto()
  loaded.value = false
  runtimes.value = []
  devices.value = []
  API()
    .post('/settings/agent-runtimes/refresh')
    .then(() => {
      if (tab.value === 'workers') {
        loadRuntimeDevices()
        API()
          .get('/settings/agent-runtimes?' + (enginePageSize.value
            ? 'page=1&page_size=' + enginePageSize.value
            : 'page_size=0'))
          .then(function (d) {
            if (G.window._currentView !== 'runtimes') return
            runtimes.value = d.runtimes || []
            rtTotal.value = d.total || 0
            needsReissue.value = d.needs_reissue || []
            rebuildEngineIndex()
          })
          .catch(function () {})
      } else {
        loadRuntimesData()
      }
      app().showToast(t('toast.refresh_success'))
    })
    .catch((e) => app().showToast(t('toast.refresh_failed', { msg: e.message })))
}

// ═══ 引擎详情 ═══
function _runtimeEffective(rt) {
  if (!rt) return false
  if (typeof rt.effective === 'boolean') return rt.effective
  return rt.health === 'online'
}

function hostedOnlineEngines(d) {
  const list = (d && d.runtimes) || []
  return list.filter(_runtimeEffective)
}

function hostedOfflineEngines(d) {
  const list = (d && d.runtimes) || []
  return list.filter((rt) => !_runtimeEffective(rt))
}
function deviceSourceRows(d) {
  const out = []
  const seen = new Set()
  ;((d && d.runtimes) || []).forEach((rt) => {
    ;(rt.sources || []).forEach((s) => {
      if (s.id === undefined || seen.has(s.id)) return
      seen.add(s.id)
      out.push(s)
    })
  })
  return out
}
function sourceItemText(s) {
  const parts = []
  if (s.credential_name) parts.push(s.credential_name)
  if (s.device_name && s.device_name !== s.credential_name) parts.push(s.device_name)
  if (s.health || s.status) parts.push(healthLabel(s.health || s.status))
  return parts.join(' · ') || ('#' + (s.id || ''))
}

function openEngineDetail(runtimeId) {
  let rt = runtimes.value.find((r) => r.id === runtimeId)
  if (!rt) rt = engineIndex[runtimeId]
  if (rt) {
    renderEngineDetail(rt)
    if (rt._partial) upgradeEngineDetail(runtimeId)
    return
  }
  // 异步拉取（loading 弹窗）
  engineDetail.value = { loading: true }
  API()
    .get('/settings/agent-runtimes/' + runtimeId + repoQs())
    .then(function (d) {
      if (!d || d.id === undefined) throw new Error('empty detail')
      engineIndex[runtimeId] = d
      renderEngineDetail(d)
    })
    .catch(function (e) {
      engineDetail.value = null
      app().showToast(
        (t('toast.load_failed') || '加载失败') + (e && e.message ? ': ' + e.message : '')
      )
    })
}
function upgradeEngineDetail(runtimeId) {
  API()
    .get('/settings/agent-runtimes/' + runtimeId + repoQs())
    .then(function (d) {
      if (!d || d.id === undefined) return
      delete d._partial
      engineIndex[runtimeId] = d
      if (engineDetail.value && engineDetail.value.id === runtimeId) renderEngineDetail(d)
    })
    .catch(function () {})
}
function renderEngineDetail(rt) {
  engineDetail.value = rt
  edSceneTags.value = (rt.scene_tags || []).slice()
  // 'all' 展开成完整角色集合（UI 上全勾 + 全能勾）
  edAgentTags.value = initialRoles(rt.agent_tags || [])
  edMaxConcurrent.value = rt.max_concurrent || 20
  edSkillQuery.value = ''
  ensureSceneTags()
  // Issue #3169：打开引擎详情即拉插件 installed/desired 数据（协商面板）
  loadRtPlugins(rt)
}

// ═══ Issue #3169 / #5490：插件面板（installed 启停 + desired 可编辑 + 缺件排队）═══
// 契约：
//   - GET /api/plugins/agent/installed?runtime_id={id}&refresh=true → 能力注入链（已剔除 disabled），
//     条目含 name/version/capabilities/hooks/status/health/fingerprint
//   - GET /api/plugins/installed → 安装注册表全量（含 disabled，用于启停开关/可逆）
//   - GET /api/plugins/install-requests → 缺件安装队列（排队态）
//   - desired_plugins 由 runtime 详情接口下发（角色标签种子 ∪ 控制台声明）
//   - 协商健康口径（对齐后端 derive_plugin_health）：missing = desired - 能力链 installed；
//     healthy = missing 为空（多装 extra 不扣健康）
const rtvPluginInstalled = ref([])
const rtvPluginDesired = ref([])
const rtvPluginDesiredSeed = ref([])
const rtvPluginDesiredConsole = ref([])
const rtvPluginHealth = ref(null)
const rtvPluginLoading = ref(false)
const rtvPluginError = ref('')
const rtvPluginSaving = ref(false)
const rtvPluginCapabilityNames = ref([])
const rtvPluginRegistryNames = ref([])
const rtvPluginRequests = ref([])
const rtvPluginPicker = reactive({ open: false, q: '', plugins: [], selected: [] })

const rtvPluginPickerFiltered = computed(function () {
  const q = rtvPluginPicker.q.toLowerCase().trim()
  return (rtvPluginPicker.plugins || []).filter(function (p) {
    if (!q) return true
    return [p.plugin_name, p.display_name, p.description]
      .join(' ')
      .toLowerCase()
      .includes(q)
  })
})
// 真缺件（既不在注册表、也不在能力链）才可「请求安装」；disabled 仍在注册表 → 只走启停
const rtvPluginMissing = computed(function () {
  return computeRtPluginMissing(
    rtvPluginDesired.value,
    rtvPluginRegistryNames.value,
    rtvPluginCapabilityNames.value
  )
})
const rtvPluginUnqueuedMissing = computed(function () {
  return rtvPluginMissing.value.filter(function (n) { return !isPluginQueued(n) })
})

function rtPluginAgentType(rt) {
  const tags = (rt && rt.agent_tags) || []
  for (let i = 0; i < tags.length; i++) {
    const t0 = String(tags[i] || '').trim()
    if (t0 && t0 !== 'all') return t0
  }
  return 'all'
}
function isPluginQueued(name) {
  return (rtvPluginRequests.value || []).some(function (r) {
    return r.plugin_name === name && r.status === 'queued'
  })
}
// 种子来源（角色标签 → agent-defaults）的期望不可从控制台移除：后端详情 GET
// 恒做 seed ∪ console，删控制台列后种子仍会并回。仅控制台来源可增删。
function isSeedRtDesired(name) {
  return (rtvPluginDesiredSeed.value || []).indexOf(name) >= 0
}
function mergeDesiredSources(seed, consoleNames) {
  const out = []
  ;(seed || []).concat(consoleNames || []).forEach(function (n) {
    if (n && out.indexOf(n) < 0) out.push(n)
  })
  return out
}
function refreshRtPluginHealth() {
  rtvPluginHealth.value = computeRtPluginHealth(
    rtvPluginDesired.value,
    rtvPluginRegistryNames.value,
    rtvPluginCapabilityNames.value
  )
}

function loadRtPlugins(rt) {
  if (!showPlugins) return
  if (!rt || rt.id === undefined) return
  rtvPluginLoading.value = true
  rtvPluginError.value = ''
  const rid = rt.id
  const rk = repoKeyValue()
  const qs =
    '?runtime_id=' +
    encodeURIComponent(rid) +
    (rk ? '&repo_key=' + encodeURIComponent(rk) : '') +
    '&refresh=true'
  let loadErr = ''
  const installedP = API()
    .get('/plugins/agent/installed' + qs)
    .then(function (d) {
      return (d && d.plugins) || []
    })
    .catch(function () {
      loadErr = rk ? 'load_failed' : 'repo_required'
      return []
    })
  // desired_plugins 由 runtime 详情接口下发（Spec 四.4：身份标签种子 ∪ 控制台声明）；
  // 同时下发 seed / console 分源，前端可把种子标为不可移除且只回写控制台列。
  // 列表项未带分源字段时回查详情，避免前端自行按 agent-defaults 重算而漏控制台来源。
  const hasDesiredSources =
    Array.isArray(rt.desired_plugins) &&
    Array.isArray(rt.desired_plugins_seed) &&
    Array.isArray(rt.desired_plugins_console)
  const desiredP = hasDesiredSources
    ? Promise.resolve({
        desired: rt.desired_plugins,
        seed: rt.desired_plugins_seed,
        console: rt.desired_plugins_console
      })
    : API()
        .get('/settings/agent-runtimes/' + encodeURIComponent(rid) + repoQs())
        .then(function (d) {
          return {
            desired: (d && d.desired_plugins) || [],
            seed: (d && d.desired_plugins_seed) || [],
            console: (d && d.desired_plugins_console) || []
          }
        })
        .catch(function () {
          return { desired: [], seed: [], console: [] }
        })
  const registryP = API()
    .get('/plugins/installed' + (rk ? '?repo=' + encodeURIComponent(rk) : ''))
    .then(function (d) {
      return (d && d.plugins) || []
    })
    .catch(function () {
      return []
    })
  const queueP = API()
    .get('/plugins/install-requests' + qs)
    .then(function (d) {
      return (d && d.requests) || []
    })
    .catch(function () {
      return []
    })
  Promise.all([installedP, desiredP, registryP, queueP]).then(function (r) {
    // 先复位加载态，再做详情切换守卫（否则切走后按钮永久卡 ⟳）
    rtvPluginLoading.value = false
    if (!engineDetail.value || engineDetail.value.id !== rid) return
    rtvPluginError.value = loadErr
    rtvPluginCapabilityNames.value = r[0].map(function (p) { return p.name })
    rtvPluginRegistryNames.value = r[2].map(function (p) { return p.name })
    rtvPluginDesiredSeed.value = (r[1] && r[1].seed) || []
    rtvPluginDesiredConsole.value = (r[1] && r[1].console) || []
    rtvPluginDesired.value = (r[1] && r[1].desired) || []
    rtvPluginInstalled.value = mergeRtPluginRows(
      r[0], r[2], rtvPluginDesired.value)
    rtvPluginRequests.value = r[3] || []
    refreshRtPluginHealth()
  })
}

// desired 整体覆盖写（面板 pills 全量快照；后端名称白名单校验）
function saveRtDesiredPlugins(names) {
  const rt = engineDetail.value
  if (!rt) return
  rtvPluginSaving.value = true
  API()
    .put(
      '/settings/agent-runtimes/' + encodeURIComponent(rt.id) + '/desired-plugins' + repoQs(),
      { plugins: names }
    )
    .then(function (d) {
      rtvPluginDesiredConsole.value = (d && d.desired_plugins) || []
      rtvPluginDesired.value = mergeDesiredSources(
        rtvPluginDesiredSeed.value, rtvPluginDesiredConsole.value)
      if (engineDetail.value && engineDetail.value.id === rt.id) {
        engineDetail.value.desired_plugins = rtvPluginDesired.value
        engineDetail.value.desired_plugins_console = rtvPluginDesiredConsole.value
      }
      refreshRtPluginHealth()
      app().showToast(t('toast.plugin_desired_saved'))
    })
    .catch(function (e) {
      app().showToast(t('toast.save_failed', { msg: e.message }))
    })
    .finally(function () { rtvPluginSaving.value = false })
}
function removeRtDesiredPlugin(name) {
  if (isSeedRtDesired(name)) return
  saveRtDesiredPlugins(
    (rtvPluginDesiredConsole.value || []).filter(function (n) { return n !== name })
  )
}
function openRtPluginPicker() {
  const rt = engineDetail.value
  if (!rt) return
  rtvPluginPicker.open = true
  rtvPluginPicker.q = ''
  rtvPluginPicker.selected = (rtvPluginDesiredConsole.value || []).slice()
  rtvPluginPicker.plugins = []
  const rk = repoKeyValue()
  const qs = '?page_size=100' + (rk ? '&repo=' + encodeURIComponent(rk) : '')
  API()
    .get('/scenes/plugins/' + encodeURIComponent(rtPluginAgentType(rt)) + qs)
    .then(function (d) { rtvPluginPicker.plugins = (d && d.plugins) || [] })
    .catch(function () {
      rtvPluginPicker.plugins = []
      app().showToast(t('toast.load_failed'))
    })
}
function closeRtPluginPicker() {
  rtvPluginPicker.open = false
}
function toggleRtPluginPick(name) {
  const idx = rtvPluginPicker.selected.indexOf(name)
  if (idx >= 0) rtvPluginPicker.selected.splice(idx, 1)
  else rtvPluginPicker.selected.push(name)
}
function confirmRtPluginPicker() {
  const names = rtvPluginPicker.selected.slice()
  closeRtPluginPicker()
  saveRtDesiredPlugins(names)
}
function toggleRtPlugin(p, ev) {
  const next = ev && ev.target && ev.target.checked ? 'installed' : 'disabled'
  // 安装注册表按 (name, scope, owner_id) 分档（Issue #5509）：必须带 scope/repo，
  // 否则同名插件的其它归属行会被一起改状态，破坏「同名并存互不干扰」。
  if (p.global && !window.confirm(t('label.plugin_global_confirm', { name: p.name }))) {
    if (ev && ev.target) ev.target.checked = p.status !== 'disabled'
    return
  }
  const rt = engineDetail.value
  const body = { status: next }
  if (p.scope) body.scope = p.scope
  if (p.scope === 'repo') body.repo = repoKeyValue()
  rtvPluginSaving.value = true
  API()
    .put('/plugins/' + encodeURIComponent(p.name) + '/status', body)
    .then(function (d) {
      p.status = (d && d.status) || next
      app().showToast(t('toast.plugin_status_saved'))
      loadRtPlugins(rt)
    })
    .catch(function (e) {
      app().showToast(t('toast.save_failed', { msg: e.message }))
      loadRtPlugins(rt)
    })
    .finally(function () { rtvPluginSaving.value = false })
}
function requestMissingPlugins() {
  const rt = engineDetail.value
  const names = rtvPluginUnqueuedMissing.value.slice()
  if (!rt || !names.length) return
  rtvPluginSaving.value = true
  API()
    .post('/plugins/install-requests', {
      plugins: names,
      repo_key: repoKeyValue(),
      agent_type: rtPluginAgentType(rt),
      runtime_id: rt.id,
    })
    .then(function () {
      app().showToast(t('toast.plugin_request_queued'))
      loadRtPlugins(rt)
    })
    .catch(function (e) {
      app().showToast(t('toast.save_failed', { msg: e.message }))
    })
    .finally(function () { rtvPluginSaving.value = false })
}
function closeEngineDetail() {
  engineDetail.value = null
  rtvPluginPicker.open = false
  if (skillScanDirty) {
    skillScanDirty = false
    refreshRuntimes()
  }
}
function copyEngineName(rt) {
  copyText(engineDisplayName(rt))
}
// 场景可用角色
function sceneAvailableRoles(sceneTags) {
  // 默认表含 chat（Issue #3396，与 RT_TAG_OPTIONS 同源）
  if (!sceneTagsCache.value || !sceneTags || sceneTags.length === 0)
    return ['all', 'vod', 'issue', 'coding', 'qa', 'sre', 'chat']
  const roles = []
  sceneTags.forEach(function (sn) {
    const s = sceneTagsCache.value.find(function (x) {
      return x.name === sn
    })
    if (s && s.roles)
      s.roles.forEach((r) => {
        if (roles.indexOf(r) < 0) roles.push(r)
      })
  })
  return roles
}
const edSceneTagsDesc = computed(() => {
  if (!edSceneTags.value.length) return t('label.scene_tags_empty')
  const allRoles = []
  edSceneTags.value.forEach(function (sn) {
    const s = (sceneTagsCache.value || []).find((x) => x.name === sn)
    if (s && s.roles)
      s.roles.forEach((r) => {
        if (allRoles.indexOf(r) < 0) allRoles.push(r)
      })
  })
  const labels = allRoles.map((r) => rtTagLabel(r) || r).join(', ')
  return t('label.scene_tags_roles', { roles: labels })
})
const edTagOptions = computed(() => {
  const allowed = sceneAvailableRoles(edSceneTags.value)
  return edSceneTags.value.length > 0
    ? RT_TAG_OPTIONS.filter((x) => SCENE_FILTER_EXEMPT_TAGS.indexOf(x) >= 0 || allowed.indexOf(x) >= 0)
    : RT_TAG_OPTIONS
})
// Issue #4917：角色标签修改权限来自服务端能力位（与写鉴权同源），
// 字段缺失/非 true 一律按无权限保守处理，避免「显示可编辑但保存 403」。
function canEditTags(rt) {
  return !!(rt && rt.can_edit_tags === true)
}
function edTagDisabled(tg) {
  if (!canEditTags(engineDetail.value)) return true
  const allowed = sceneAvailableRoles(edSceneTags.value)
  return (
    edSceneTags.value.length > 0 &&
    SCENE_FILTER_EXEMPT_TAGS.indexOf(tg) < 0 &&
    allowed.indexOf(tg) < 0
  )
}
function onEdSceneTagChange() {
  // 角色标签选项随场景变化（v-model 已更新，选项 computed 自动联动）
}
// 角色联动规则集中在 views/runtime-tag-link.js（纯函数，有 node 行为回归看护）。
// 判定基准是「当前可勾的角色集合」：场景过滤掉某角色时，全能 = 可见角色全勾，
// 不会因为固定六档而永远点不亮（用户 2026-11-20 追问补充）。
const edVisibleRoles = computed(() => visibleRoles(edTagOptions.value))
function edTagChecked(tg) {
  return isChecked(edAgentTags.value, tg, edVisibleRoles.value)
}
function onEdTagChange(tag, ev) {
  const checked = !!(ev && ev.target && ev.target.checked)
  edAgentTags.value = toggleRoleTag(edAgentTags.value, tag, checked, edVisibleRoles.value)
}
function saveSceneTags(rt) {
  if (!edSceneTags.value.length) {
    app().showToast(t('toast.scene_tags_empty'))
    return
  }
  API()
    .put('/runtime/runtimes/' + rt.id + '/scene-tags', { scene_tags: edSceneTags.value })
    .then(function (d) {
      const target = runtimes.value.find((r) => r.id === rt.id)
      if (target) target.scene_tags = d.scene_tags
      devices.value.forEach(function (dev) {
        const r = (dev.runtimes || []).find((x) => x.id === rt.id)
        if (r) r.scene_tags = d.scene_tags
      })
      if (engineDetail.value && engineDetail.value.id === rt.id)
        engineDetail.value.scene_tags = d.scene_tags
      app().showToast(t('toast.scene_tags_saved'))
    })
    .catch((e) => app().showToast(t('toast.save_failed', { msg: e.message })))
}
function saveEngineTags(rt) {
  // Issue #4917：入口再拦截一次无权限保存，绝不发起 PUT /runtime/runtimes/{id}/tags。
  if (!canEditTags(rt)) {
    app().showToast(t('toast.tags_no_permission'))
    return
  }
  // 可见角色全勾 → 只下发全能（后端 _apply_tag_rules 亦会折叠，这里显式单一来源）；
  // 否则只下发「当前场景可见」的已勾角色（2026-11-24 裁定：切场景后保存即按场景收窄）
  const _payload = toPayload(edAgentTags.value, edVisibleRoles.value)
  // 2026-11-23 裁定：不允许把所有角色都取消（空角色 = 该引擎对任何任务都不可选）
  const _dropped = droppedByScene(edAgentTags.value, edVisibleRoles.value)
  const _droppedLabels = _dropped.map((r) => rtTagLabel(r) || r).join('、')
  if (!_payload.length) {
    // 空载荷分两种：当前场景下一个角色都勾不到（收窄后为空） vs 用户本来就全取消
    app().showToast(_dropped.length
      ? t('toast.tags_scene_none', { roles: _droppedLabels })
      : t('toast.tags_need_one'))
    return
  }
  if (_dropped.length && !window.confirm(t('toast.tags_scene_drop_confirm', { roles: _droppedLabels }))) return
  API()
    .put('/runtime/runtimes/' + rt.id + '/tags', { tags: _payload })
    .then(function (d) {
      // I2：保存即写入 enabled=1 的角色行，服务端 roles_disabled 必然变 false；
      // 这里同步清掉本地标记，否则「已停用」徽标与红框要等下次拉列表才消失。
      function syncRow(r) {
        if (!r) return
        r.agent_tags = d.tags
        r.roles_disabled = false
      }
      syncRow(runtimes.value.find((r) => r.id === rt.id))
      devices.value.forEach(function (dev) {
        syncRow((dev.runtimes || []).find((x) => x.id === rt.id))
      })
      if (engineDetail.value && engineDetail.value.id === rt.id) syncRow(engineDetail.value)
      app().showToast(t('toast.tags_saved'))
    })
    .catch((e) => app().showToast(t('toast.save_failed', { msg: e.message })))
}
// Issue #5326：引擎级「是否参与广播」开关。字段缺失/旧后端按默认开（1）回显，
// 避免刷新/重连后误显示为关闭。写权限与角色标签接口一致（复用 can_edit_tags 能力位）。
function isBroadcastEnabled(rt) {
  if (!rt || rt.broadcast_enabled === undefined || rt.broadcast_enabled === null) return true
  return Number(rt.broadcast_enabled) !== 0
}
function installReasonText(rt) {
  if (!rt) return ''
  const code = String(rt.reason_code || '')
  const allowed = ['cli_missing', 'permission_denied', 'probe_timeout', 'probe_failed', 'unavailable']
  const key = allowed.indexOf(code) >= 0 ? code : (rt.reason ? 'unavailable' : '')
  return key ? t('label.install_reason.' + key) : ''
}
function installStateText(rt) {
  if (!rt) return t('label.no')
  if (rt.install_state === 'missing') {
    const reasonText = installReasonText(rt)
    return reasonText ? t('label.not_installed') + ' · ' + reasonText : t('label.not_installed')
  }
  return rt.installed ? t('label.yes') : t('label.no')
}
function toggleBroadcast(rt, ev) {
  if (!canEditTags(rt)) {
    app().showToast(t('toast.broadcast_no_permission'))
    return
  }
  const enabled = !!(ev && ev.target && ev.target.checked)
  API()
    .put('/runtime/runtimes/' + rt.id + '/broadcast', { enabled: enabled })
    .then(function (d) {
      function syncRow(r) {
        if (!r) return
        r.broadcast_enabled = d.broadcast_enabled
      }
      syncRow(runtimes.value.find((r) => r.id === rt.id))
      devices.value.forEach(function (dev) {
        syncRow((dev.runtimes || []).find((x) => x.id === rt.id))
      })
      if (engineDetail.value && engineDetail.value.id === rt.id) syncRow(engineDetail.value)
      app().showToast(t('toast.broadcast_saved'))
    })
    .catch(function (e) {
      // 失败回滚开关视觉状态，避免与服务端不一致
      if (ev && ev.target) ev.target.checked = isBroadcastEnabled(rt)
      app().showToast(t('toast.save_failed', { msg: e.message }))
    })
}
function saveMaxConcurrent(rt) {
  const val = parseInt(edMaxConcurrent.value, 10)
  if (!val || val < 1 || val > 100) {
    app().showToast(t('toast.max_concurrent_invalid'))
    return
  }
  API()
    .put('/runtime/runtimes/' + rt.id + '/max-concurrent', { max_concurrent: val })
    .then(function (d) {
      const target = runtimes.value.find((r) => r.id === rt.id)
      if (target) target.max_concurrent = d.max_concurrent
      app().showToast(t('toast.max_concurrent_saved'))
    })
    .catch((e) => app().showToast(t('toast.save_failed', { msg: e.message })))
}
function healthCanReset(rt) {
  return !!(rt && (rt.scope === 'user' || rt.scope === 'repo'))
}
function resetEngineHealth(rt) {
  app().showConfirm(t('health.reset_confirm'), function () {
    API()
      .post('/settings/agent-runtimes/' + rt.id + '/health-reset' + repoQs())
      .then(function () {
        app().showToast(t('health.reset_success'))
        closeEngineDetail()
        resetPageAndReload()
      })
      .catch(function (e) {
        let msg = (e && e.message) || t('health.reset_failed')
        if (msg === '仅仓库级/个人级 worker 设备的引擎支持重置健康分，全局引擎不开放') {
          msg = t('health.reset_global_denied')
        }
        app().showToast(msg)
      })
  })
}
function editRuntimeAlias(rt) {
  app().showPrompt({
    title: t('label.alias_prompt'),
    value: rt.alias || '',
    onConfirm: function (v) {
      if (v === null) return
      API()
        .put('/runtime/runtimes/' + rt.id + '/alias', { alias: v.trim() })
        .then(function (d) {
          const target = runtimes.value.find((r) => r.id === rt.id)
          if (target) target.alias = d.alias
          devices.value.forEach(function (dev) {
            const r = (dev.runtimes || []).find((x) => x.id === rt.id)
            if (r) r.alias = d.alias
          })
          if (engineDetail.value && engineDetail.value.id === rt.id)
            engineDetail.value.alias = d.alias
          app().showToast(t('toast.alias_saved'))
        })
        .catch((e) => app().showToast(t('toast.save_failed', { msg: e.message })))
    },
  })
}
// ═══ 技能列表（Issue #335 搜索过滤） ═══
const edSkillFiltered = computed(() => {
  const skills = (engineDetail.value && engineDetail.value.local_skills) || []
  const q = edSkillQuery.value.trim().toLowerCase()
  if (!q) return skills
  return skills.filter((s) => (s + ' ' + edSkillDesc(s)).toLowerCase().includes(q))
})
function edSkillDesc(s) {
  const details = (engineDetail.value && engineDetail.value.skill_scan_result) || []
  const d = details.find((x) => x.name === s)
  return d ? d.description || t('skill.no_desc') : t('skill.click_detail')
}
function openSkillDetail(s) {
  const details = (engineDetail.value && engineDetail.value.skill_scan_result) || []
  const d = details.find((x) => x.name === s)
  skillDetail.value = { name: s, data: d || null }
}
function refreshEngineSkills(rt) {
  skillScanning.value = true
  pollSkillScan(rt.id, 0, true)
}
function pollSkillScan(runtimeId, attempt, isFirst) {
  if (attempt > 30) {
    skillScanning.value = false
    app().showToast(t('toast.scan_timeout'))
    return
  }
  const url = '/runtime/runtimes/' + runtimeId + '/refresh-skills' + (isFirst ? '?force=true' : '')
  API()
    .post(url)
    .then((d) => {
      if (d.status === 'pending') {
        setTimeout(() => pollSkillScan(runtimeId, attempt + 1, false), 2000)
        return
      }
      skillScanning.value = false
      if (!engineDetail.value || engineDetail.value.id !== runtimeId) return
      const skills = d.skills || []
      skillScanDirty = true
      engineDetail.value.local_skills = skills.map((s) => s.name)
      engineDetail.value.skill_scan_result = skills.slice()
      app().showToast(t('toast.scan_complete', { count: skills.length }))
    })
    .catch((e) => {
      skillScanning.value = false
      app().showToast(t('toast.refresh_failed', { msg: e.message }))
    })
}

// ═══ scope 切换 ═══
// Issue #6713：仓库绑定改由 RepoPicker 提供（项目→仓库多选 + 显式默认仓库）。
const repoEditOpen = reactive({})
const repoEditSel = reactive({})
const repoEditPrimary = reactive({})
function bareRepo(k) {
  const s = String(k || '')
  return s.indexOf(':') >= 0 ? s.slice(s.indexOf(':') + 1) : s
}
// 绑定集合标识带平台前缀（同名仓跨平台可区分），展示回到裸名；
// 只有同一凭据绑定集合里裸名重复时才把前缀露出来。
function repoLabel(d, key) {
  const keys = repoKeysOf(d)
  const b = bareRepo(key)
  return keys.filter((k) => bareRepo(k) === b).length > 1 ? key : b
}
function repoKeysOf(d) {
  const keys = (d && d.repo_keys) || []
  if (keys.length) return keys
  return d && d.repo_key ? [d.repo_key] : []
}
function bindRepos(d, keys, primary) {
  return API().put('/settings/runtime-credentials/' + d.credential_id + '/repos', {
    repo_keys: keys,
    primary_repo_key: primary || '',
  })
}
function refreshRepos() {
  loadRuntimesData()
  if (tab.value === 'workers') loadRuntimeDevices()
}
function toggleRepoPicker(d) {
  const cid = d.credential_id
  repoEditOpen[cid] = !repoEditOpen[cid]
  if (repoEditOpen[cid]) {
    repoEditSel[cid] = repoKeysOf(d).slice()
    repoEditPrimary[cid] = d.repo_key || repoKeysOf(d)[0] || ''
  }
}
function saveRepos(d) {
  const cid = d.credential_id
  const keys = (repoEditSel[cid] || []).slice()
  if (!keys.length) {
    app().showToast(t('toast.repo_bindings_need_one'))
    return
  }
  const primary = (repoEditPrimary[cid] && keys.indexOf(repoEditPrimary[cid]) >= 0)
    ? repoEditPrimary[cid]
    : keys[0]
  bindRepos(d, keys, primary)
    .then(function () {
      repoEditOpen[cid] = false
      app().showToast(t('toast.repo_bindings_updated'))
      refreshRepos()
    })
    .catch((e) => app().showToast(t('toast.save_failed', { msg: e.message })))
}
function unbindRepo(d, repoKey) {
  const keys = repoKeysOf(d).filter((k) => k !== repoKey)
  if (!keys.length) {
    app().showToast(t('toast.repo_bindings_need_one'))
    return
  }
  bindRepos(d, keys, d.repo_key !== repoKey ? d.repo_key : '')
    .then(function () {
      app().showToast(t('toast.repo_bindings_updated'))
      refreshRepos()
    })
    .catch((e) => app().showToast(t('toast.save_failed', { msg: e.message })))
}
function openScopeSwitcher(d) {
  scopeSwitcher.open = true
  scopeSwitcher.cid = d.credential_id
  scopeSwitcher.scope = d.scope || 'global'
  const keys = repoKeysOf(d)
  const fallback = repoKeyValue()
  scopeSwitcher.repoKey = keys[0] || fallback
  scopeSwitcher.repoKeys = keys.length ? keys.slice() : fallback ? [fallback] : []
  scopeSwitcher.primaryRepoKey = scopeSwitcher.repoKey
}
function confirmScopeSwitch() {
  const scope = scopeSwitcher.scope
  let repoKeys = []
  let primary = ''
  if (scope === 'repo') {
    repoKeys = (scopeSwitcher.repoKeys || []).slice()
    primary = scopeSwitcher.primaryRepoKey || ''
    if (!repoKeys.length) {
      app().showToast(t('toast.scope_repo_required'))
      return
    }
  }
  scopeSwitcher.open = false
  API()
    .put('/settings/runtime-credentials/' + scopeSwitcher.cid + '/scope', {
      scope: scope,
      repo_key: primary || repoKeys[0] || '',
      repo_keys: repoKeys,
      primary_repo_key: primary,
    })
    .then(function (d) {
      app().showToast(t('toast.scope_changed', { scope: scopeShort(d.scope) }))
      refreshRepos()
    })
    .catch((e) => app().showToast(t('toast.save_failed', { msg: e.message })))
}
// ═══ 凭据操作 ═══
function renameCredential(cid) {
  app().showPrompt({
    title: t('credential.rename_prompt'),
    onConfirm: function (nn) {
      if (!nn) return
      API()
        .put('/settings/runtime-credentials/' + cid, { name: nn.trim() })
        .then(() => {
          app().showToast(t('credential.toast_renamed'))
          refreshRuntimes()
        })
        .catch((e) => app().showToast(t('credential.toast_rename_failed', { msg: e.message })))
    },
  })
}
// Issue #6734：卡片展示凭据当前总并发上限；0 = 不限额。
function workerMaxLabel(d) {
  const n = d && d.max_concurrent != null ? Number(d.max_concurrent) : 0
  return n > 0 ? String(n) : '∞'
}
// Issue #6734：设置 worker（凭据）维度总并发上限（0=不限额），独立于改名。
function setWorkerMaxConcurrent(d) {
  const cur = d && d.max_concurrent != null ? d.max_concurrent : 0
  app().showPrompt({
    title: t('credential.max_concurrent_prompt'),
    value: String(cur),
    onConfirm: function (nn) {
      const val = parseInt(nn, 10)
      if (isNaN(val) || val < 0) {
        app().showToast(t('credential.toast_max_invalid'))
        return
      }
      API()
        .put('/settings/runtime-credentials/' + d.credential_id + '/max-concurrent', {
          max_concurrent: val,
        })
        .then(() => {
          app().showToast(t('credential.toast_max_saved'))
          refreshRuntimes()
        })
        .catch((e) => app().showToast(t('credential.toast_max_failed', { msg: e.message })))
    },
  })
}
function revokeCredential(cid) {
  app().showConfirm(
    t('credential.revoke_confirm'),
    function () {
      doRevokeCredential(cid, false)
    },
    { danger: true }
  )
}
// Issue #4453 S-C7：吊销被服务端活性门禁挡住（409）时的二次确认。
// 此前 409 直接落到 toast_revoke_failed，用户只看到一句「吊销失败: 当前有 N 个活跃沙箱
// （任务未结束）」却**无路可走**——门禁把人堵死（这正是 #4453 的吊销死锁在前端的一侧）。
// 现在：409 = 已给出明确理由的**可强制**动作 → 弹二次确认，确认后带 ?confirm=true 重发，
// 服务端识别该参数放行并留痕（强制吊销会把活跃箱留成孤儿，所以文案必须讲清后果）。
// 注意：API().post 无 params 参数，强制标记只能走 query string。
function doRevokeCredential(cid, force) {
  const url = '/settings/runtime-credentials/' + cid + '/revoke' + (force ? '?confirm=true' : '')
  API()
    .post(url)
    .then((d) => {
      app().showToast(t(force ? 'credential.toast_revoke_forced' : 'credential.toast_revoked'))
// [P1-5] 吊销的是当前 DevBox 卡持有的凭据时，立即退出已生成态并回到
      // 生成表单（否则「重新生成（先吊销）」后卡上仍显示旧凭据）。
      if (dbxExisting.value && Number(dbxExisting.value.id) === Number(cid)) {
        dbxExisting.value = null
        loadDevboxStatus()
      }
      // [DevBox 第四卡] relay Key 回收失败：模态弹窗（非 toast——清理是遗留待办，
      // 一闪而过会吞掉）。名称标识 + 跳转链接，用户清理完回来手动关闭。
      const cleanup = d && d.relay_key_cleanup
      if (cleanup && cleanup.status === 'failed') {
        app().showConfirm(
          '<b>' + t('devbox.cleanup_modal_title') + '</b><br>' +
          t('devbox.cleanup_modal_body', { name: cleanup.key_name || '' }) +
          '<br><a href="' + (cleanup.cleanup_url || '') + '" target="_blank" rel="noopener">' +
          t('devbox.cleanup_modal_link') + '</a>',
          function () {},   // 「知道了」——关闭弹窗仅存档，不重复弹（同一 Key 一次性）
          { danger: true }
        )
      }
      refreshRuntimes()
    })
    .catch((e) => {
      const status = Number((e && e.status) || 0)
      if (status === 409 && !force) {
        const detail = (e && e.detail) || {}
        const msg = detail.message || (e && e.message) || ''
        app().showConfirm(
          '<b>' +
            t('credential.revoke_blocked_title') +
            '</b><br>' +
            t('credential.revoke_blocked_body', { msg: escapeHtml(msg) }),
          function () {
            doRevokeCredential(cid, true)
          },
          { danger: true }
        )
        return
      }
      app().showToast(t('credential.toast_revoke_failed', { msg: (e && e.message) || '' }))
    })
}
function escapeHtml(s) {
  return String(s || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
}

// ═══ 添加设备侧边栏 ═══
function toggleCredSection() {
  credExpanded.value = !credExpanded.value
  devExpanded.value = false
  sbExpanded.value = false
}
function toggleDevSection() {
  devExpanded.value = !devExpanded.value
  credExpanded.value = false
  sbExpanded.value = false
}
// ═══ 生成沙箱凭据（选项二，B1 移植自 legacy runtimes.js toggleAddDeviceSandbox 族）═══
const sbExpanded = ref(false)
const sbCredForm = reactive({ name: '', scope: 'user', repoKey: '', repoKeys: [], primaryRepoKey: '', platform: '', endpoint: '', apiKey: '', extra: {} })
const sbPlatforms = ref([])
const sbPlatformsLoaded = ref(false)
const sbCredResult = ref(null)
// [devbox 暂时下架 2026-12-08 用户裁定] 选项二「生成沙箱凭据」的平台下拉隐藏
// devbox（DevBox 走选项四专用通道，此处手填 gateway/API Key 的旧路径先不开放）。
// 只藏 UI 选择项：后端注册表/adapter 全链在架，存量 Provider 不受影响；恢复开放
// = 删这一个 computed 的过滤。平台名过滤写在 script 侧 computed，模板不写死
// 平台名判定（tests/js/test_sandbox_platform_buttons_manifest.js T2 拦模板形态）。
const sbVisiblePlatforms = computed(function () {
  return (sbPlatforms.value || []).filter(function (p) { return p.platform !== 'devbox' })
})
// [DevBox 对接] 所选平台的 ui_schema 分组（含字段 required/类型/placeholder/help）——
// 与 Provider 编辑弹窗同源（GET /settings/sandbox-platforms 注册表驱动），选 devbox 时
// 表单自动变为 Gateway URL(必填)/Gateway IP/跳过 TLS 验证，选 cubesandbox 时为 SSL 证书。
const sbSchemaGroups = computed(function () {
  const p = (sbPlatforms.value || []).find(function (x) { return x.platform === sbCredForm.platform })
  return (p && p.ui_schema && p.ui_schema.groups) || []
})
function toggleSbSection() {
  sbExpanded.value = !sbExpanded.value
  credExpanded.value = false
  devExpanded.value = false
  if (sbExpanded.value && !sbPlatformsLoaded.value) loadSbPlatforms()
}
function loadSbPlatforms() {
  // 平台列表从后端拉取（GET /settings/sandbox-platforms，注册表驱动，不硬编码）
  API()
    .get('/settings/sandbox-platforms')
    .then(function (d) {
      sbPlatforms.value = d.platforms || []
      sbPlatformsLoaded.value = true
    })
    .catch(function () {
      sbPlatformsLoaded.value = true
    })
}
watch(
  () => sbCredForm.scope,
  function (v) {
    // 切到 repo 时用当前仓库预选（仅空值时，不覆盖用户已选）
    if (v === 'repo' && !(sbCredForm.repoKeys || []).length) {
      const f = repoKeyValue()
      sbCredForm.repoKeys = f ? [f] : []
      sbCredForm.primaryRepoKey = f
    }
  }
)
watch(
  () => sbCredForm.platform,
  function () {
    // [DevBox 对接] 换平台即换字段集——按 schema 显式初始化每个字段（对齐
    // SandboxView _initPlatformFields 惯例）。文本字段必须给 '' 而非留
    // undefined：undefined 模型值会经 v-model 值同步链路（patchProp 的
    // String(n) 材料化）串成字符串 "undefined"，随 payload 提交（11:48-11:51
    // 浏览器实捕 3 次复现），后端 required 校验被非空 "undefined" 绕过。
    const extra = {}
    for (const grp of sbSchemaGroups.value) {
      for (const f of grp.fields || []) {
        if (f.type === 'bool') extra[f.name] = !!f.default
        else extra[f.name] = ''
      }
    }
    sbCredForm.extra = extra
  }
)
function doCreateSandboxCredential() {
  const name = sbCredForm.name
  if (!name) {
    app().showToast(t('credential.toast_name_required'))
    return
  }
  const scope = sbCredForm.scope
  const platform = sbCredForm.platform
  if (!platform) {
    app().showToast(t('credential.sandbox_toast_platform_required'))
    return
  }
  const endpoint = (sbCredForm.endpoint || '').trim()
  if (!endpoint) {
    app().showToast(t('credential.sandbox_toast_endpoint_required'))
    return
  }
  // [DevBox 对接] 平台差异字段：required 前端先拦（后端 ui_schema 校验 fail-fast 兜底）
  const extra = {}
  for (const grp of sbSchemaGroups.value) {
    for (const f of grp.fields || []) {
      const v = sbCredForm.extra[f.name]
      if (f.type === 'bool') {
        if (v === true) extra[f.name] = true
        continue
      }
      const s = String(v || '').trim()
      if (s) extra[f.name] = s
      if (f.required && !s) {
        app().showToast(t('credential.sandbox_toast_extra_required', { field: resolveFieldLabel(f) }))
        return
      }
    }
  }
  const repoKeys = scope === 'repo' ? (sbCredForm.repoKeys || []).slice() : []
  const repoKey = scope === 'repo' ? (sbCredForm.primaryRepoKey || repoKeys[0] || '') : ''
  if (scope === 'repo' && !repoKey) {
    app().showToast(t('credential.toast_repo_required'))
    return
  }
  sbCredResult.value = { loading: true }
  // [同机多实例 spec §4.2] 一键命令只有 --token/--server——凭据类型与平台经 whoami
  // 按 token 派生（服务端是唯一事实源）。--server 用服务端权威地址：localStorage 5 分钟
  // 缓存优先，未命中先问 /health 再渲染，失败/超时回退 origin（面板只渲染一次）。
  API()
    .post('/settings/runtime-credentials', {
      name: name,
      scope: scope,
      repo_key: repoKey,
      repo_keys: repoKeys,
      primary_repo_key: repoKey,
      cred_type: 'sandbox',
      platform: platform,
      platform_endpoint: endpoint,
      platform_api_key: (sbCredForm.apiKey || '').trim(),
      platform_extra_config: extra,
    })
    .then(function (d) {
      // 平台登记失败会在响应里带 warnings（历史上这条失败被静默吞掉）
      const warns = (d && d.warnings) || []
      const token = d.token || ''
      let serverUrl = G.window.location.origin
      let cachedOk = false
      try {
        const cached = JSON.parse(localStorage.getItem('grape_server_base') || 'null')
        // 五源注释：同上 grape_server_base 5min 缓存 TTL（RuntimesView line 2150）
        if (cached && cached.url && Date.now() - (cached.ts || 0) < 300000) {
          serverUrl = cached.url
          cachedOk = true
        }
      } catch (e) {}
      const renderSb = function () {
        const oneCmd =
          'curl -fsSL ' + serverUrl + '/api/runtime/install | bash -s -- --token ' + token + ' --server ' + serverUrl
        sbCredResult.value = { name: name, scope: scope, platform: platform, token: token, oneCmd: oneCmd }
        // showToast 会先移除已有 toast：成功提示在前、登记告警在后，
        // 否则告警会被紧随其后的成功提示覆盖掉，用户永远看不到。
        app().showToast(t('credential.toast_generated'))
        if (warns.length) app().showToast(warnText(warns[0]))
      }
      if (cachedOk) {
        renderSb()
        return
      }
      API()
        .get('/health')
        .then(function (h) {
          const base = (h && h.server_base_url) || ''
          if (base) {
            serverUrl = base
            try {
              localStorage.setItem('grape_server_base', JSON.stringify({ url: base, ts: Date.now() }))
            } catch (e) {}
          }
        })
        .catch(function () {})
        .then(renderSb)
    })
    .catch(function (e) {
      // 生成失败：恢复表单（reactive 表单仍持有用户输入，等价 legacy _restoreSandboxForm）
      sbCredResult.value = null
      app().showToast(t('credential.toast_gen_failed', { msg: e.message }))
    })
}
function openAddDevicePanel() {
  addPanel.open = true
  stopDevspaceAuto()
  credExpanded.value = false
  devExpanded.value = false
  sbExpanded.value = false
  dbxExpanded.value = false
  dbxResult.value = null
  dbxForm.name = ''
  dbxForm.maxSandbox = DBX_DEFAULT_SANDBOXES
  credResult.value = null
  credForm.name = ''
  credForm.scope = 'user'
  credForm.repoKey = repoKeyValue()
  credForm.repoKeys = credForm.repoKey ? [credForm.repoKey] : []
  credForm.primaryRepoKey = credForm.repoKey
  credForm.maxConcurrent = 0
  sbCredResult.value = null
  sbCredForm.name = ''
  sbCredForm.scope = 'user'
  sbCredForm.platform = ''
  sbCredForm.endpoint = ''
  sbCredForm.apiKey = ''
  sbCredForm.extra = {}
  sbCredForm.repoKey = repoKeyValue()
  sbCredForm.repoKeys = sbCredForm.repoKey ? [sbCredForm.repoKey] : []
  sbCredForm.primaryRepoKey = sbCredForm.repoKey
}
function closeAddDevicePanel() {
  stopDevspaceAuto()
  addPanel.open = false
}
function doCreateCredential() {
  const name = credForm.name
  if (!name) {
    app().showToast(t('credential.toast_name_required'))
    return
  }
  const scope = credForm.scope
  const repoKeys = scope === 'repo' ? (credForm.repoKeys || []).slice() : []
  const repoKey = credForm.primaryRepoKey || repoKeys[0] || ''
  if (scope === 'repo' && !repoKey) {
    app().showToast(t('credential.toast_repo_required'))
    return
  }
  credResult.value = { loading: true }
  API()
    .post('/settings/runtime-credentials', {
      name: name,
      scope: scope,
      // 个人凭据不写仓库列：仓库绑定只属于 repo scope（Spec v3「user scope 仅 owner」）。
      repo_key: scope === 'repo' ? repoKey : '',
      repo_keys: repoKeys,
      max_concurrent: parseInt(credForm.maxConcurrent, 10) || 0,
      primary_repo_key: scope === 'repo' ? repoKey : '',
    })
    .then((d) => {
      const token = d.token || ''
      const origin = G.window.location.origin
      credResult.value = {
        name: name,
        scope: scope,
        token: token,
        oneCmd:
          'curl -fsSL ' +
          origin +
          '/api/runtime/install | bash -s -- --token ' +
          token +
          ' --server ' +
          origin,
        winCmd:
          '& ([scriptblock]::Create((irm ' +
          origin +
          '/api/runtime/install.ps1))) -Token ' +
          token +
          ' -Server ' +
          origin,
        runCmd: 'RUNTIME_TOKEN=' + token + ' python -m runtime.agent',
      }
      app().showToast(t('credential.toast_generated'))
    })
    .catch((e) => {
      credResult.value = null
      app().showToast(t('credential.toast_gen_failed', { msg: e.message }))
    })
}

// ═══ AI Devspace ═══
function refreshDevspaceList() {
  devspaceLoading.value = true
  devspaceError.value = null
  API()
    .get('/devstage/environments')
    .then(function (d) {
      devspaceLoading.value = false
      devspaces.value = d.environments || []
    })
    .catch(function (e) {
      devspaceLoading.value = false
      const msg = e.message || ''
      const isAuthErr = msg.indexOf('Unauthorized') >= 0 || msg.indexOf('APIGW.0301') >= 0
      const isAgreementErr = msg.indexOf('83700031') >= 0 || msg.indexOf('not sign agreement') >= 0
      devspaceError.value = {
        title: isAuthErr
          ? t('devspace.configure_aksk')
          : isAgreementErr
            ? t('devspace.agreement_not_signed')
            : t('devspace.load_failed'),
        detail: isAuthErr ? t('devspace.configure_aksk_hint') : isAgreementErr ? '' : msg,
      }
    })
}
function startDevspaceAuto() {
  stopDevspaceAuto()
  devspaceAuto.value = true
  devspaceTimer = setInterval(function () {
    if (!devExpanded.value) {
      stopDevspaceAuto()
      return
    }
    refreshDevspaceList()
  }, 15000)
}
function stopDevspaceAuto() {
  if (devspaceTimer) {
    clearInterval(devspaceTimer)
    devspaceTimer = null
  }
  devspaceAuto.value = false
}
function devStatusColor(st) {
  return DEV_STATUS_COLORS[st] || '#94a3b8'
}
function devStatusBg(st) {
  return `color-mix(in srgb, ${DEV_STATUS_COLORS[st] || '#94a3b8'} 14%, transparent)`
}
function devStatusLabel(st) {
  return t('devspace.status.' + (st || 'unknown').replace(/\./g, '_'))
}
function devSpec(e) {
  const cs = e.compute_spec || {}
  const acc = cs.accelerator || {}
  const parts = [(cs.cpu_cores || '?') + 'vCPU', cs.ram || '?', cs.cpu_arch || '']
  if (acc.accel_type) parts.push(acc.accel_type + ' ' + acc.accel_model + 'x' + acc.card_count)
  return (
    parts.filter(Boolean).join(' . ') + ' · ' + (e.type || '') + ' · ' + ((e.image || {}).os || '')
  )
}
function devCanStart(e) {
  return (e.status === 'cde.0000' || e.status === 'cde.0004') && !devBusy(e)
}
function devBusy(e) {
  return BUSY_STATES.indexOf(e.status) >= 0 || e.status === 'cde.0009'
}
function showCreateEnvForm() {
  const repo = currentRepo()
  let repoName = repo && repo.name ? repo.name : 'grape'
  const now = new Date()
  const ts =
    String(now.getMonth() + 1).padStart(2, '0') +
    String(now.getDate()).padStart(2, '0') +
    String(now.getHours()).padStart(2, '0') +
    String(now.getMinutes()).padStart(2, '0')
  let maxRepo = 15 - 1 - ts.length
  if (maxRepo < 1) maxRepo = 1
  repoName = repoName.replace(/[^a-zA-Z0-9_]/g, '').slice(0, maxRepo)
  const baseName = repoName + '_' + ts
  devspaceLoading.value = true
  doCreateEnvWithRetry(baseName, 0)
}
function doCreateEnvWithRetry(baseName, attempt) {
  let envName = attempt === 0 ? baseName : baseName + '_' + attempt
  if (envName.length > 15) {
    const parts = baseName.split('_')
    let repoPart = parts[0]
    const tsPart = parts.slice(1).join('_')
    const suffix = '_' + attempt
    let maxRepo = 15 - tsPart.length - 1 - suffix.length
    if (maxRepo < 1) maxRepo = 1
    repoPart = repoPart.slice(0, maxRepo)
    envName = repoPart + '_' + tsPart + suffix
  }
  const repo = currentRepo()
  const repoKey = repo ? repo.fullName : ''
  // 五源注释：1.来源=credential name 字符上限 2.约束=后端 runtime_credentials.name 列长度 3.影响=环境名截断显示 4.回退=无env覆盖 5.定案=<undecided: 需确认后端列定义>
  const _credNameLimit = Number(import.meta.env.VITE_CREDENTIAL_NAME_DISPLAY_LIMIT) || null  // null=不截断
  const credName = _credNameLimit ? envName.slice(0, _credNameLimit) : envName  // <undecided: pending-values>
  // 服务端权威地址（5min localStorage 缓存）回退 origin
  let grapeServer = G.window.location.origin
  try {
    const cached = JSON.parse(G.localStorage.getItem('grape_server_base') || 'null')
    if (cached && cached.url && Date.now() - (cached.ts || 0) < 300000) {
      grapeServer = cached.url
    }
  } catch (e) {
    /* ignore */
  }
  const startCreate = function (server) {
    doCreateEnvWithCred(envName, credName, repoKey, server, baseName, attempt)
  }
  API()
    .get('/health')
    .then(function (h) {
      const base = (h && h.server_base_url) || ''
      if (base) {
        grapeServer = base
        try {
          G.localStorage.setItem('grape_server_base', JSON.stringify({ url: base, ts: Date.now() }))
        } catch (e) {
          /* ignore */
        }
      }
      startCreate(grapeServer)
    })
    .catch(function () {
      startCreate(grapeServer)
    })
}
function doCreateEnvWithCred(envName, credName, repoKey, grapeServer, baseName, attempt) {
  // scope 默认个人级 user（2026-10-13 调整，与 SRE 个人机器语义对齐）
  API()
    .post('/settings/runtime-credentials', { name: credName, scope: 'user' })
    .then(function (d) {
      const grapeToken = d.token || ''
      const credId = d.id || 0
      if (!grapeToken) {
        app().showToast(t('devspace.cred_gen_failed'))
        refreshDevspaceList()
        return
      }
      API()
        .post('/devstage/environments', {
          name: envName,
          grape_server: grapeServer,
          grape_token: grapeToken,
        })
        .then(function () {
          app().showToast(t('devspace.create_success'))
          refreshDevspaceList()
        })
        .catch(function (e) {
          const msg = e.message || ''
          const revokeAnd = function (fn) {
            API()
              .post('/settings/runtime-credentials/' + credId + '/revoke')
              .then(fn)
              .catch(fn)
          }
          if (
            attempt < 9 &&
            (msg.indexOf('98320005') >= 0 || msg.indexOf('already been used') >= 0)
          ) {
            revokeAnd(function () {
              doCreateEnvWithRetry(baseName, attempt + 1)
            })
          } else if (msg.indexOf('98320022') >= 0 || msg.indexOf('count limit') >= 0) {
            API().post('/settings/runtime-credentials/' + credId + '/revoke')
            app().showToast(t('devspace.count_limit'))
            refreshDevspaceList()
          } else if (msg.indexOf('83700031') >= 0 || msg.indexOf('not sign agreement') >= 0) {
            API().post('/settings/runtime-credentials/' + credId + '/revoke')
            app().showToast(t('devspace.agreement_not_signed'), 8000)
            refreshDevspaceList()
          } else if (msg.indexOf('98320049') >= 0 || msg.indexOf('Template not published') >= 0) {
            API().post('/settings/runtime-credentials/' + credId + '/revoke')
            app().showToast(t('devspace.template_not_published'))
            refreshDevspaceList()
          } else {
            API().post('/settings/runtime-credentials/' + credId + '/revoke')
            app().showToast(t('devspace.create_failed_msg', { msg: msg }))
            refreshDevspaceList()
          }
        })
    })
    .catch(function (e) {
      const msg = e.message || ''
      if (attempt < 9 && (msg.indexOf('已存在') >= 0 || msg.indexOf('exist') >= 0)) {
        doCreateEnvWithRetry(baseName, attempt + 1)
      } else {
        app().showToast(t('devspace.cred_gen_failed_msg', { msg: msg }))
        refreshDevspaceList()
      }
    })
}
function devAction(action, devstageId) {
  if (action === 'delete') {
    app().showConfirm(
      t('devspace.confirm_delete'),
      function () {
        devActionDo(action, devstageId)
      },
      { danger: true }
    )
  } else {
    devActionDo(action, devstageId)
  }
}
function devActionDo(action, devstageId) {
  devspaceLoading.value = true
  if (action === 'delete') {
    API()
      .del('/devstage/environments/' + devstageId)
      .then(() => {
        app().showToast(t('devspace.deleting'))
        setTimeout(refreshDevspaceList, 1000)
      })
      .catch(function (e) {
        const msg = e.message || ''
        if (msg.indexOf('98320063') >= 0 || msg.indexOf('can not be deleted') >= 0) {
          app().showToast(t('devspace.cannot_delete_running'))
        } else {
          app().showToast(t('devspace.delete_failed', { msg: msg }))
        }
        refreshDevspaceList()
      })
  } else {
    API()
      .post('/devstage/environments/' + action, { devstage_id: devstageId })
      .then(() => {
        app().showToast(action === 'start' ? t('devspace.starting') : t('devspace.stopping'))
        setTimeout(refreshDevspaceList, 1000)
      })
      .catch(function (e) {
        app().showToast(t('devspace.op_failed', { msg: e.message }))
        refreshDevspaceList()
      })
  }
}

// devspace 展开/收起联动自动刷新
watch(devExpanded, function (v) {
  if (v) {
    refreshDevspaceList()
    startDevspaceAuto()
  } else {
    stopDevspaceAuto()
  }
})

// ═══ 下拉关闭（document 点击委托） ═══
function onDocClick(e) {
  if (sceneDropdown.value && !e.target.closest('.rtv-ddwrap')) sceneDropdown.value = false
  if (tagDropdown.value && !e.target.closest('.rtv-ddwrap')) tagDropdown.value = false
}

// ═══ 生命周期 ═══
// #3355 复审：插件市场保存凭据/参数后广播——已打开的插件面板即时重拉（无需手动 ⟳）
function onPluginConfigSaved() {
  if (engineDetail.value) loadRtPlugins(engineDetail.value)
}
onMounted(function () {
  loadEngineMeta() // [P0b B6] 引擎水印图标元数据（/api/engines/meta，descriptor 派生）
  G.window._currentView = 'runtimes' // app.js nav 契约（已设，防御）
  document.addEventListener('click', onDocClick)
  G.window.addEventListener('grape:plugin-config-saved', onPluginConfigSaved)
  try {
    grapeUsername = JSON.parse(G.localStorage.getItem('user') || '{}').username || ''
  } catch (e) {
    grapeUsername = ''
  }
  syncTabUrl(tab.value, 'replace')
  // Engines 端 avail_scopes 从返回数据取
  if (tab.value === 'workers') loadRuntimeDevices()
  else loadRuntimesData()
  // Issue #6713：探测可用仓库，决定 repo scope 是否可选。
  loadRepoAvailability()
  // 异步拉一次 scene-tags（与老代码一致：先渲染骨架再补 display_name）
  ensureSceneTags()
})
onBeforeUnmount(function () {
  document.removeEventListener('click', onDocClick)
  G.window.removeEventListener('grape:plugin-config-saved', onPluginConfigSaved)
  stopDevspaceAuto()
  stopDbxInstallPoll()  // DevBox 安装轮询（单挂载/卸载对，避免重复注册同生命周期钩子）
})
</script>

<style scoped>
.rtv {
  /* 旧风格（origin/weekly-11 legacy 页）调色板/几何：本页自锁，不跟随 apple 主题 token */
  --bg: #f5f6f8;
  --c: #fff;
  --b: #e3e6ee;
  --t: #101724;
  --t1: #101724;
  --t2: #5b667b;
  --t3: #8d97a8;
  --a: #0071e3;
  --ah: #0077ed;
  --g: #1ca44c;
  --y: #d49c0f;
  --r: #dc2828;
  --rd: 12px;
  --r2: 18px;
  --sh: 0 1px 3px rgba(0, 0, 0, 0.04);
  --on-accent: #fff;
  --chip-bg: #f5f6f8;
  /* 配色：Tailwind 600 档（亮色）/ 400 档（暗色），色相语义固定
     （green=健康、amber=警告、red=异常、blue=全局、violet=仓库/qa、pink=vod、cyan=本机）。
     药丸 = 基色实字 + color-mix(基色 14%, transparent) 淡底；暗色底抬到 20%。 */
  --rtv-ok: #059669;
  --rtv-warn: #d97706;
  --rtv-warn-soft-bg: #fef3c7;
  --rtv-warn-strong: #92400e;
  --rtv-bad: #dc2626;
  --rtv-sc-global: #2563eb;
  --rtv-sc-repo: #7c3aed;
  --rtv-sc-user: #059669;
  --rtv-sc-local: #0891b2;
  --rtv-en-opencode: #2563eb;
  --rtv-en-hermes: #7c3aed;
  --rtv-en-codearts: #d97706;
  --rtv-en-codex: #059669;
  --rtv-en-aishell: #0891b2;
  --rtv-scn-default: #059669;
  --rtv-scn-cloud-native: #2563eb;
  --rtv-scn-iac: #d97706;
  --rtv-scn-agent-dev: #7c3aed;
  --rtv-scn-skill-dev: #db2777;
  --rtv-scn-api-skill-dev: #0891b2;
  --rtv-scn-blog-publish: #dc2626;
  --rtv-tg-all: #4f46e5;
  --rtv-tg-vod: #db2777;
  --rtv-tg-issue: #ea580c;
  --rtv-tg-coding: #2563eb;
  --rtv-tg-qa: #7c3aed;
  --rtv-tg-sre: #ca8a04;
  /* 异常描边语义：浅色档与旧口径等价（整卡 1px 红环 + 3px 纯红条） */
  --ring: 0 0 0 1px var(--r);
  --bar-bad: var(--r);
  --rtv-tg-chat: #0c92d4;
  min-height: 100%;
}
/* 暗色档（2026-11-18 用户报「暗色下 Engines/Workers 卡片还是白底」）：
 * 本页 token 是自锁的（S-01），不自锁一套暗色值就会永远停在浅色。
 * 取值与 legacy apple-theme 暗色档逐项对齐；键位与 bridge.css 同源——
 * data-theme-mode="dark" 无条件深色，"auto" 才跟随系统偏好。 */
:root[data-theme-mode='dark'] .rtv {
  --bg: #232326;
  --c: #303033;
  --b: #3e3e42;
  --t: #ececf1;
  --t1: #ececf1;
  --t2: rgba(235, 235, 245, 0.7);
  --t3: rgba(235, 235, 245, 0.62);
  --a: #0a84ff;
  --ah: #409cff;
  --g: #30d158;
  --y: #ff9f0a;
  --r: #ff453a;
  --sh: 0 1px 2px rgba(0, 0, 0, 0.34);
  --chip-bg: rgba(255, 255, 255, 0.09);
  --rtv-ok: #34d399;
  --rtv-warn: #fbbf24;
  --rtv-warn-soft-bg: #422006;
  --rtv-warn-strong: #fde68a;
  --rtv-bad: #f87171;
  --rtv-sc-global: #60a5fa;
  --rtv-sc-repo: #a78bfa;
  --rtv-sc-user: #34d399;
  --rtv-sc-local: #22d3ee;
  --rtv-en-opencode: #60a5fa;
  --rtv-en-hermes: #a78bfa;
  --rtv-en-codearts: #fbbf24;
  --rtv-en-codex: #34d399;
  --rtv-en-aishell: #22d3ee;
  --rtv-scn-default: #34d399;
  --rtv-scn-cloud-native: #60a5fa;
  --rtv-scn-iac: #fbbf24;
  --rtv-scn-agent-dev: #a78bfa;
  --rtv-scn-skill-dev: #f472b6;
  --rtv-scn-api-skill-dev: #22d3ee;
  --rtv-scn-blog-publish: #f87171;
  --rtv-tg-all: #818cf8;
  --rtv-tg-vod: #f472b6;
  --rtv-tg-issue: #fb923c;
  --rtv-tg-coding: #60a5fa;
  --rtv-tg-qa: #a78bfa;
  --rtv-tg-sre: #facc15;
  /* 2026-11-20：深底上 #ff453a 全不透明 1px 环=霓虹，环降到 40%，左条 55%↔卡片 */
  --ring: 0 0 0 1px color-mix(in srgb, var(--r) 40%, transparent);
  --bar-bad: color-mix(in srgb, var(--r) 55%, var(--c));
  --rtv-tg-chat: #38bdf8;
}

/* 暗色档：危险按钮由实心红改成「卡片同色底 + 红描边 + 红字」，由 app.css 的按钮皮肤统一。
 * 徽章/药丸不再各写一套暗色特例：统一 color-mix(基色, 提亮字 / 透明底)，基色由 --rtv-* 提档。 */

@media (prefers-color-scheme: dark) {
  :root[data-theme-mode='auto'] .rtv {
    --bg: #232326;
    --c: #303033;
    --b: #3e3e42;
    --t: #ececf1;
    --t1: #ececf1;
    --t2: rgba(235, 235, 245, 0.7);
    --t3: rgba(235, 235, 245, 0.62);
    --a: #0a84ff;
    --ah: #409cff;
    --g: #30d158;
    --y: #ff9f0a;
    --r: #ff453a;
    --sh: 0 1px 2px rgba(0, 0, 0, 0.34);
    --chip-bg: rgba(255, 255, 255, 0.09);
    --rtv-ok: #34d399;
    --rtv-warn: #fbbf24;
  --rtv-warn-soft-bg: #422006;
  --rtv-warn-strong: #fde68a;
    --rtv-bad: #f87171;
    --rtv-sc-global: #60a5fa;
    --rtv-sc-repo: #a78bfa;
    --rtv-sc-user: #34d399;
    --rtv-sc-local: #22d3ee;
    --rtv-en-opencode: #60a5fa;
    --rtv-en-hermes: #a78bfa;
    --rtv-en-codearts: #fbbf24;
    --rtv-en-codex: #34d399;
    --rtv-en-aishell: #22d3ee;
    --rtv-scn-default: #34d399;
    --rtv-scn-cloud-native: #60a5fa;
    --rtv-scn-iac: #fbbf24;
    --rtv-scn-agent-dev: #a78bfa;
    --rtv-scn-skill-dev: #f472b6;
    --rtv-scn-api-skill-dev: #22d3ee;
    --rtv-scn-blog-publish: #f87171;
    --rtv-tg-all: #818cf8;
    --rtv-tg-vod: #f472b6;
    --rtv-tg-issue: #fb923c;
    --rtv-tg-coding: #60a5fa;
    --rtv-tg-qa: #a78bfa;
    --rtv-tg-sre: #facc15;
    --ring: 0 0 0 1px color-mix(in srgb, var(--r) 40%, transparent);
    --bar-bad: color-mix(in srgb, var(--r) 55%, var(--c));
  }
}
.rtv .loading,
.rtv .error {
  padding: 40px;
  text-align: center;
}
.rtv-sunset-banner {
  display: flex;
  align-items: flex-start;
  gap: 10px;
  margin-bottom: 10px;
  padding: 10px 14px;
  border: 1px solid color-mix(in srgb, var(--rtv-warn) 35%, transparent);
  border-left: 3px solid var(--rtv-warn);
  border-radius: var(--rd);
  background: var(--rtv-warn-soft-bg);
  color: var(--rtv-warn-strong);
  font-size: 13px;
  line-height: 1.55;
}
.rtv-sunset-banner-ic {
  flex-shrink: 0;
  width: 18px;
  height: 18px;
  margin-top: 1px;
  border-radius: 50%;
  background: var(--rtv-warn);
  color: var(--on-accent);
  font-size: 12px;
  font-weight: 700;
  line-height: 18px;
  text-align: center;
}
.rtv-sunset-banner-body {
  min-width: 0;
}
.rtv-sunset-banner-title {
  font-weight: 600;
}
.rtv-sunset-banner-text {
  opacity: 0.9;
}
/* 工具栏（按容器宽度自适应：宽屏单行，窄屏两行） */
.rtv { container-type: inline-size; }
.rtv-toolbar {
  display: grid;
  grid-template-columns: auto auto minmax(0, 1fr) auto;
  grid-template-areas: "tabs refresh search add";
  gap: 8px;
  margin-bottom: 10px;
  align-items: center;
}
.rtv-toolbar > .wb-runtime-tabs { grid-area: tabs; }
.rtv-toolbar > .bt { grid-area: refresh; justify-self: start; }
.rtv-toolbar > .sp { display: none; }
.rtv-searchgrp {
  grid-area: search;
  display: flex;
  align-items: center;
  width: 100%;
  max-width: 420px;
  min-width: 160px;
}
@container (max-width: 600px) {
  .rtv-toolbar {
    grid-template-columns: auto minmax(0, 1fr) auto;
    grid-template-areas:
      "tabs refresh ."
      "search search add";
  }
  .rtv-searchgrp {
    max-width: none;
    min-width: 0;
  }
}
.rtv-search {
  flex: 1;
  box-sizing: border-box;
  height: 32px;
  padding: 0 12px 0 14px;
  border: 1px solid var(--b);
  border-radius: 10px 0 0 10px;
  font-size: 13px;
  background: var(--bg);
  color: var(--t);
  transition: border-color 0.2s;
  outline: none;
  min-width: 0;
}
.rtv-search:focus {
  border-color: var(--a);
  background: var(--c);
}
.rtv-searchbtn {
  box-sizing: border-box;
  height: 32px;
  padding: 0 14px;
  border: 1px solid var(--b);
  border-left: none;
  border-radius: 0 10px 10px 0;
  background: var(--bg);
  color: var(--t3);
  font-size: 13px;
  cursor: pointer;
  flex-shrink: 0;
  transition: all 0.15s;
}
.rtv-searchbtn:hover {
  background: var(--a);
  color: var(--on-accent);
}
.rtv-addbtn {
  grid-area: add;
  justify-self: end;
  flex: none;
  display: inline-flex;
  align-items: center;
  gap: 7px;
  padding: 8px 18px;
  border: none;
  border-radius: 10px;
  background: linear-gradient(135deg, #3b82f6, #8b5cf6);
  color: var(--on-accent);
  font-size: 13px;
  font-weight: 600;
  white-space: nowrap;
  cursor: pointer;
  box-shadow: 0 2px 12px rgba(59, 130, 246, 0.35);
  transition: all 0.2s;
  font-family: inherit;
}
.rtv-addbtn:hover {
  transform: translateY(-1px);
  box-shadow: 0 4px 20px rgba(59, 130, 246, 0.45);
}
/* 空态 */
.rtv-empty {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 60px 20px;
  gap: 12px;
}
.rtv-empty-ic {
  font-size: 48px;
}
.rtv-empty-t {
  font-size: 15px;
  font-weight: 600;
  color: var(--t);
}
.rtv-empty-d {
  font-size: 13px;
  color: var(--t3);
}
/* 筛选 */
.rtv-hhelp {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 15px;
  height: 15px;
  border-radius: 50%;
  background: var(--chip-bg);
  color: var(--wb-subtle, var(--t2));
  font-size: 10px;
  font-weight: 600;
  cursor: help;
  flex-shrink: 0;
}
.rtv-degraded {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 2px 8px;
  border-radius: 999px;
  --tag: var(--rtv-warn);
  background: color-mix(in srgb, var(--tag) 14%, transparent);
  color: var(--tag);
  font-size: 11px;
  font-weight: 500;
  line-height: 1.5;
  white-space: nowrap;
}
/* 一键加回（2026-11-20）：原先实心 accent 药丸夹在一排「淡底+同色字」状态徽章中间，
   不是一套语言（暗色下实心 #0a84ff 也最跳）。改回徽章同族：淡底 + 同色字 + 同色环。 */
.rtv-readd {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 2px 10px;
  border: none;
  border-radius: 999px;
  background: color-mix(in srgb, var(--a) 12%, transparent);
  box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--a) 32%, transparent);
  color: var(--a);
  font-size: 11px;
  font-weight: 500;
  line-height: 1.5;
  white-space: nowrap;
  cursor: pointer;
}
.rtv-readd:hover {
  background: color-mix(in srgb, var(--a) 20%, transparent);
  box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--a) 52%, transparent);
}
/* B5：沙箱平台禁用徽标 */
.rtv-pdisabled {
  font-size: 11px;
  line-height: 1.5;
  padding: 2px 8px;
  border-radius: 999px;
  --tag: var(--rtv-bad);
  background: color-mix(in srgb, var(--tag) 14%, transparent);
  color: var(--tag);
  border: 1px solid color-mix(in srgb, var(--tag) 32%, transparent);
  font-weight: 500;
}
/* 角色标签全部停用（enabled=0）——与沙箱平台禁用同色系，但语义是「角色被关掉」 */
.rtv-rdisabled {
  font-size: 11px;
  line-height: 1.5;
  padding: 2px 8px;
  border-radius: 999px;
  --tag: var(--rtv-bad);
  background: color-mix(in srgb, var(--tag) 14%, transparent);
  color: var(--tag);
  border: 1px solid color-mix(in srgb, var(--tag) 32%, transparent);
  font-weight: 500;
}
/* B5：凭据卡沙箱平台行 */
.rtv-wcard-plat {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--wb-line, var(--b));
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--wb-muted, var(--t2));
}
/* 平台名只读（进平台页走右侧「详情」按钮，不再做行内链接）。值色同其它字段：
   次级文字色 + 500 字重；未绑定时追加的「未绑定」后缀再降一档。 */
.rtv-plat-name {
  color: var(--wb-muted, var(--t2));
  font-weight: 500;
}
.rtv-plat-btn {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
}
.rtv-plat-unbound {
  color: var(--wb-subtle, var(--t3));
}

.rtv-vstale {
  font-size: 11px;
  font-weight: 500;
  line-height: 1.5;
  --tag: var(--rtv-warn);
  color: var(--tag);
  background: color-mix(in srgb, var(--tag) 14%, transparent);
  padding: 2px 8px;
  border-radius: 999px;
  cursor: help;
}
/* P1-5：DevBox 凭据校验徽标（invalid 失败态显著；unknown 不得伪装可用） */
.rtv-dbx-validation {
  display: flex;
  align-items: center;
  gap: 8px;
  margin: 6px 0 8px;
}
.rtv-dbx-badge {
  display: inline-flex;
  align-items: center;
  border-radius: 999px;
  border: 1px solid var(--b);
  padding: 2px 10px;
  font-size: 11px;
  font-weight: 600;
  line-height: 1.6;
  white-space: nowrap;
  background: var(--bg2, rgba(127, 127, 127, 0.08));
  color: var(--t2);
}
.rtv-dbx-badge.is-valid {
  border-color: var(--g);
  color: var(--g);
}
.rtv-dbx-badge.is-invalid {
  border-color: var(--r);
  color: var(--r);
  background: rgba(220, 38, 38, 0.08);
}
.rtv-dbx-badge.is-validating {
  border-color: var(--rtv-warn);
  color: var(--rtv-warn);
}
.rtv-dbx-badge.is-unknown,
.rtv-dbx-badge.is-pending {
  color: var(--t3);
}
.rtv-dbx-valerr {
  color: var(--r);
  word-break: break-all;
}
.rtv-dbx-regenerate {
  white-space: nowrap;
}

.rtv-empty-guide {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 56px 20px;
  text-align: center;
}
.rtv-empty-guide-t {
  font-size: 15px;
  font-weight: 600;
  color: var(--t);
}
.rtv-empty-guide-s {
  font-size: 13px;
  color: var(--t3);
}
.rtv-filters {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
.rtv-filter-lbl {
  font-size: 11px;
  color: var(--t3);
  font-weight: 500;
  margin-right: 2px;
}
/* 分组标题（范围 / 类型 / 归属）：只做维度标注，不参与点击 */
.rtv-fgrp {
  font-size: 11px;
  color: var(--t2);
  font-weight: 600;
  white-space: nowrap;
  margin-right: 2px;
  cursor: default;
}
.rtv-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  cursor: pointer;
  font-size: 11px;
  padding: 4px 12px;
  border-radius: 999px;
  border: 1px solid var(--b);
  color: var(--t);
  background: var(--c);
  font-weight: 500;
  transition: all 0.2s;
}
.rtv-chip.on {
  border-color: var(--a);
  color: var(--on-accent);
  background: var(--a);
}
.rtv-chip-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  flex-shrink: 0;
}
.rtv-chip-sep {
  width: 1px;
  background: var(--b);
  margin: 2px 4px;
  height: 18px;
}
.rtv-caret {
  font-size: 8px;
  opacity: 0.6;
}
.rtv-clear {
  cursor: pointer;
  font-size: 11px;
  padding: 4px 12px;
  border-radius: 999px;
  color: var(--t3);
  font-weight: 400;
}
.rtv-clear:hover {
  color: #d32f2f;
}
.rtv-ddwrap {
  position: relative;
  display: inline-block;
}
.rtv-dd {
  position: absolute;
  top: calc(100% + 4px);
  left: 0;
  background: var(--c);
  border: 1px solid var(--b);
  border-radius: 8px;
  box-shadow: 0 4px 16px rgba(0, 0, 0, 0.12);
  z-index: 100;
  padding: 4px;
  min-width: 140px;
}
.rtv-dd-item {
  padding: 5px 10px;
  font-size: 11px;
  cursor: pointer;
  border-radius: 4px;
  display: flex;
  align-items: center;
  gap: 6px;
}
.rtv-dd-item:hover {
  background: var(--bg);
}
.rtv-tagpill {
  font-size: 9px;
  padding: 1px 8px;
  border-radius: 999px;
  font-weight: 600;
  color: var(--tag, var(--t3));
  background: color-mix(in srgb, var(--tag, var(--t3)) 14%, transparent);
}

/* 汇总 */
.rtv-summary {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
  padding: 7px 14px;
  margin-bottom: 10px;
  font-size: 12px;
  color: var(--t2);
  background: var(--bg);
  border-radius: 8px;
}
.rtv-sum-item {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.rtv-sum-dot {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  display: inline-block;
}
.rtv-reissue {
  border: 1px solid var(--r, #e5484d);
  border-radius: 8px;
  padding: 10px 12px;
  margin-bottom: 12px;
}
.rtv-reissue-title {
  font-weight: 600;
  color: var(--r, #e5484d);
}
.rtv-reissue-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding-top: 6px;
  font-size: 13px;
}
.rtv-reissue-dot {
  color: #fff;
  background: var(--r, #e5484d);
  border-radius: 50%;
  width: 16px;
  height: 16px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  font-weight: 700;
}
.rtv-reissue-name {
  font-weight: 600;
}
/* 卡片网格 */
.rtv-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 320px), 1fr));
  grid-auto-rows: 1fr;
  gap: 12px;
}
.rtv-ecard {
  background: var(--c);
  border: 1px solid var(--wb-card-line, var(--b));
  border-radius: var(--wb-card-radius, var(--r2));
  padding: 16px 18px;
  box-shadow: none;
  cursor: pointer;
  position: relative;
  overflow: hidden;
  display: flex;
  flex-direction: column;
  transition: border-color 0.18s ease;
}
.rtv-ecard:hover {
  border-color: var(--wb-field-line, var(--b));
}
.rtv-watermark {
  position: absolute;
  right: 14px;
  bottom: 3px;
  width: 40px;
  height: 40px;
  object-fit: contain;
  opacity: 0.18;
  pointer-events: none;
}
.rtv-ecard-head {
  display: flex;
  align-items: center;
  column-gap: 6px;
  row-gap: 6px;
  margin-bottom: 12px;
  flex-wrap: wrap;
  min-height: 24px;
}
.rtv-hbadge {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 11px;
  font-weight: 400;
  line-height: 1.5;
  padding: 2px 8px;
  border-radius: 999px;
  white-space: nowrap;
  color: var(--tag, var(--t3));
  background: color-mix(in srgb, var(--tag, var(--t3)) 14%, transparent);
}
.rtv-hbadge.online {
  --tag: var(--rtv-ok);
}
.rtv-hbadge.recently_lost {
  --tag: var(--rtv-warn);
}
.rtv-hbadge.offline {
  --tag: var(--t3);
}
.rtv-hbadge.about_to_gc {
  --tag: var(--rtv-bad);
}
.rtv-dot7 {
  width: 6px;
  height: 6px;
  border-radius: 50%;
  background: currentColor;
}
/* 范围徽标：旧页口径 = 浅色底 + 同色系深字（不是实心底白字） */
.rtv-sbadge {
  display: inline-flex;
  align-items: center;
  font-size: 11px;
  font-weight: 400;
  line-height: 1.5;
  border-radius: 999px;
  padding: 2px 8px;
  white-space: nowrap;
  vertical-align: middle;
  color: var(--tag, var(--t3));
  background: color-mix(in srgb, var(--tag, var(--t3)) 14%, transparent);
}
.rtv-sbadge.global {
  --tag: var(--rtv-sc-global);
}
.rtv-sbadge.repo {
  --tag: var(--rtv-sc-repo);
}
.rtv-sbadge.user {
  --tag: var(--rtv-sc-user);
}
.rtv-sbadge.local {
  --tag: var(--rtv-sc-local);
}
.rtv-ename {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  overflow: hidden;
  flex: 1;
  min-width: 0;
}
.rtv-ename-b {
  color: var(--wb-ink, var(--t));
  font-weight: 700;
  font-size: 15px;
  line-height: 1.4;
  letter-spacing: -0.1px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rtv-ename-s {
  font-size: 11px;
  color: var(--wb-subtle, var(--t3));
  font-weight: 400;
}
.rtv-copy {
  flex-shrink: 0;
  cursor: pointer;
  transition: color 0.2s;
  color: var(--wb-subtle, var(--t3));
}
.rtv-copy:hover {
  color: var(--wb-ink, var(--t));
}
.rtv-ecard-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px 16px;
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--wb-muted, var(--t2));
  flex: 1;
}
.rtv-ecard-grid .rtv-kv {
  min-width: 0;
}
.rtv-ecard-grid .rtv-kv-pills,
.rtv-ecard-grid .rtv-kv-tags {
  grid-column: 1 / -1;
  align-items: flex-start;
  white-space: normal;
  overflow: visible;
}
.rtv-ecard-grid .rtv-kv-statusrow {
  grid-column: 1 / -1;
  gap: 4px 16px;
  flex-wrap: wrap;
}
.rtv-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 4px 2px;
  min-width: 0;
  flex: 1;
}
.rtv-pills > span {
  flex: 0 0 auto;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rtv-ecard-grid .rtv-kv-wide {
  grid-column: 1 / -1;
}
.rtv-ecard-grid .rtv-k {
  color: var(--wb-subtle, var(--t3));
  min-width: 52px;
}
.rtv-kv {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  display: flex;
  align-items: center;
  gap: 4px;
}
/* Issue #5326：引擎卡片「是否参与广播」开关 */
.rtv-broadcast {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  cursor: pointer;
}
.rtv-broadcast input {
  cursor: pointer;
}
.rtv-broadcast input:disabled {
  cursor: not-allowed;
}
/* Issue #5326：开关移入详情弹窗后的区块间距（对齐 rtv-ed-sec 内其他控件行） */
.rtv-ed-broadcast {
  margin-top: 4px;
  font-size: 13px;
  color: var(--t2);
}
/* Issue #5326：网格卡片只读状态文本（开=常规绿点语义，关=警示色，一眼区分） */
.rtv-bc-on {
  color: var(--g);
  font-weight: 600;
}
.rtv-bc-off {
  color: var(--rtv-warn);
  font-weight: 600;
}
/* Issue #4349：引擎详情弹窗的 engine_uid stale 标记（引擎上报 uid 失效） */
.rtv-uid-stale {
  color: var(--rtv-warn);
  font-weight: 600;
}
/* Issue #865：模型行跨两列 + 值省略号 */
.rtv-kv-full {
  grid-column: 1 / -1;
  min-width: 0;
}
.rtv-ecard-grid .rtv-kv-full {
  position: relative;
  padding-top: 8px;
  padding-right: 54px;
  margin-top: 2px;
  color: var(--wb-ink, var(--t));
  font-weight: 500;
}
.rtv-ecard-grid .rtv-kv-full::before {
  content: "";
  position: absolute;
  top: 0;
  left: 0;
  right: 0;
  height: 1px;
  background: var(--wb-line, var(--b));
}
.rtv-vellipsis {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  min-width: 0;
}
.rtv-ts {
  font-size: 12px;
  color: var(--t3);
  flex-shrink: 0;
}
.rtv-models {
  display: flex;
  flex-direction: column;
  gap: 0;
  border: 1px solid var(--b);
  border-radius: 10px;
  overflow: hidden;
}
.rtv-model-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 12px;
  border-top: 1px solid var(--b);
  font-size: 12.5px;
  color: var(--t2);
  min-width: 0;
}
.rtv-model-row:first-child {
  border-top: 0;
}
.rtv-model-row > .rtv-vellipsis {
  flex: 1;
  color: var(--t);
  font-weight: 500;
}
.rtv-k {
  color: var(--t3);
  display: inline-block;
  min-width: 46px;
  flex-shrink: 0;
}
/* Worker 卡片 */
.rtv-wcard {
  display: flex;
  flex-direction: column;
  min-height: 168px;
  background: var(--c);
  border: 1px solid var(--wb-card-line, var(--b));
  border-radius: var(--wb-card-radius, var(--r2));
  padding: 16px 18px;
  box-shadow: none;
  transition: border-color 0.18s ease;
}
.rtv-wcard:hover {
  border-color: var(--wb-field-line, var(--b));
}
.rtv-wcard-head {
  display: flex;
  align-items: center;
  column-gap: 6px;
  row-gap: 6px;
  margin-bottom: 12px;
  flex-wrap: wrap;
  min-height: 24px;
}
.rtv-widentity {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  flex: 1 1 auto;
  min-width: 0;
}
.rtv-wname {
  min-width: 0;
  color: var(--wb-ink, var(--t));
  font-weight: 700;
  font-size: 15px;
  line-height: 1.4;
  letter-spacing: -0.1px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rtv-wip {
  flex-shrink: 0;
  color: var(--wb-subtle, var(--t3));
  font-weight: 400;
  font-size: 11px;
  line-height: 1.5;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rtv-wcard-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  margin-bottom: 12px;
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--wb-muted, var(--t2));
}
.rtv-wcard-cols {
  display: flex;
  align-items: center;
  gap: 8px 16px;
  flex: 1;
  min-width: 0;
  flex-wrap: wrap;
}
.rtv-wcard .rtv-k {
  color: var(--wb-subtle, var(--t3));
  line-height: 1.55;
}
.rtv-wcard .rtv-kv b {
  font-weight: 500;
}
.rtv-wcard-engines {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: 6px;
  margin-top: auto;
  padding-top: 12px;
  border-top: 1px solid var(--wb-line, var(--b));
  font-size: 12.5px;
  line-height: 1.55;
  color: var(--wb-muted, var(--t2));
}
.rtv-wcard-engines > .rtv-k {
  line-height: 1.55;
}
.rtv-wcard-clis {
  width: 100%;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
}
.rtv-cli {
  flex: 0 0 auto;
  display: inline-flex;
  align-items: center;
  max-width: 100%;
  padding: 1px 6px;
  border-radius: 999px;
  border: 1px solid color-mix(in srgb, var(--a) 18%, transparent);
  background: color-mix(in srgb, var(--a) 8%, transparent);
  color: var(--a);
  font-size: 11px;
  font-weight: 400;
  line-height: 1.5;
  white-space: normal;
  overflow-wrap: anywhere;
  cursor: pointer;
  text-decoration: none;
  transition:
    background-color 0.14s ease,
    border-color 0.14s ease;
}
.rtv-cli:hover {
  background: color-mix(in srgb, var(--a) 14%, transparent);
  border-color: color-mix(in srgb, var(--a) 30%, transparent);
}
.rtv-cli-offline {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px;
  max-width: 100%;
}
.rtv-cli-offline > summary {
  list-style: none;
  cursor: pointer;
}
.rtv-cli-offline > summary::-webkit-details-marker {
  display: none;
}
.rtv-cli-off {
  border-color: color-mix(in srgb, var(--t3) 22%, transparent);
  background: color-mix(in srgb, var(--t3) 8%, transparent);
  color: var(--t3);
}

/* 图例 */
.rtv-legend {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  margin: 0 0 10px;
  padding: 0;
  font-size: 11px;
  color: var(--t3);
}
.rtv-legend-lbl {
  font-weight: 500;
  color: var(--t2);
}
.rtv-legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}
/* 暗色下 14% 淡底在近黑卡片上看不清，抬到 20%（同色系，不加饱和） */
:root[data-theme-mode='dark'] .rtv :is(.rtv-hbadge, .rtv-sbadge, .rtv-tagpill) {
  background: color-mix(in srgb, var(--tag, var(--t3)) 20%, transparent);
  box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--tag, var(--t3)) 38%, transparent);
}
@media (prefers-color-scheme: dark) {
  :root[data-theme-mode='auto'] .rtv :is(.rtv-hbadge, .rtv-sbadge, .rtv-tagpill) {
    background: color-mix(in srgb, var(--tag, var(--t3)) 20%, transparent);
    box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--tag, var(--t3)) 38%, transparent);
  }
}
/* 弹窗通用 */
/* 弹窗材质：实心白底（亮色 #fff / 暗色 #1c1c1e），与卡片同材质。
   全局 §23 会把这三个弹窗刷成 --glass-strong + 28px 模糊，暗色下透出页面渐变、
   跟卡片不是一个材质，看着发虚；这里用 :root 前缀 + !important 压回实心底。 */
:root .rtv-engdetail,
:root .rtv-skilldetail,
:root .rtv-scopemodal {
  background: var(--c) !important;
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
  border: 1px solid var(--b) !important;
  box-shadow:
    0 20px 50px rgba(0, 0, 0, 0.18),
    0 2px 6px rgba(0, 0, 0, 0.06) !important;
}
.rtv-modal-ov {
  position: fixed;
  inset: 0;
  z-index: 1001;
  padding: 16px;
  box-sizing: border-box;
  background: rgba(0, 0, 0, 0.28);
  display: flex;
  align-items: center;
  justify-content: center;
}
/* 引擎详情 */
.rtv-engdetail {
  background: var(--c);
  border-radius: 14px;
  box-shadow: 0 8px 30px rgba(0, 0, 0, 0.2);
  width: min(520px, calc(100vw - 32px));
  max-width: 92vw;
  max-height: 86vh;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  box-sizing: border-box;
  padding: 0;
}
/* Issue #4917：固定头部 + 正文独立滚动——弹窗内滚动到底部时关闭按钮仍可见 */
.rtv-ed-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 16px 20px;
  margin-bottom: 0;
  flex-shrink: 0;
  position: sticky;
  top: 0;
  z-index: 2;
  background: var(--c);
  border-bottom: 1px solid var(--b);
}
.rtv-ed-head-main {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: 1 1 auto;
  min-width: 0;
}
.rtv-ed-head-main .rtv-hbadge {
  flex-shrink: 0;
  padding: 2px 8px;
  font-size: 11px;
  font-weight: 400;
  gap: 4px;
}
.rtv-ed-head-main .rtv-dot7 {
  width: 6px;
  height: 6px;
}
.rtv-ed-head-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.rtv-ed-body {
  padding: 18px 20px;
  overflow-y: auto;
  flex: 1;
  min-height: 0;
}
.rtv-ed-name {
  font-weight: 600;
  font-size: 16px;
  line-height: 1.35;
  color: var(--t);
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rtv-ed-head-main .rtv-ename-s {
  font-size: 12px;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rtv-ed-alias {
  flex-shrink: 0;
}
.rtv-ed-close {
  width: 28px;
  height: 28px;
  padding: 0;
  flex-shrink: 0;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border: 1px solid var(--b);
  border-radius: 8px;
  background: transparent;
  color: var(--t3);
  cursor: pointer;
  transition: background 0.18s ease, color 0.18s ease, border-color 0.18s ease;
}
.rtv-ed-close:hover {
  background: var(--bg);
  color: var(--t);
  border-color: var(--b);
}
.rtv-ed-close:focus-visible {
  outline: 2px solid var(--a);
  outline-offset: 2px;
}
.rtv-localpill {
  font-size: 11px;
  font-weight: 500;
  --tag: var(--rtv-sc-local);
  color: var(--tag);
  background: color-mix(in srgb, var(--tag) 14%, transparent);
  border-radius: 999px;
  padding: 2px 8px;
}
.rtv-ed-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px 20px;
  font-size: 13px;
  color: var(--t);
  margin-bottom: 16px;
}
.rtv-ed-grid .rtv-kv {
  align-items: flex-start;
  line-height: 1.55;
  white-space: normal;
  overflow: visible;
  overflow-wrap: anywhere;
}
.rtv-ed-grid .rtv-k {
  min-width: 72px;
  font-size: 12px;
  font-weight: 600;
  line-height: 1.55;
}
.rtv-reset-btn {
  font-size: 11px;
  padding: 3px 10px;
  border-radius: 4px;
  margin-left: 4px;
}
.rtv-ed-sec {
  border-top: 1px solid var(--b);
  padding-top: 16px;
  margin-top: 16px;
}
.rtv-ed-last {
  margin-bottom: 0;
}
.rtv-ed-sechead {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 10px;
  font-weight: 600;
  font-size: 13px;
  line-height: 1.5;
  color: var(--t);
}
.rtv-ed-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 6px 10px;
}
.rtv-ed-taglbl {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  cursor: pointer;
  padding: 2px 4px;
}
.rtv-ed-taglbl input {
  width: 14px;
  height: 14px;
}
/* Issue #4917：无角色标签修改权限时，标签容器给出禁用光标（disabled input 不派发 hover）。 */
.rtv-ed-taglbl-disabled {
  cursor: not-allowed;
}
/* 引擎详情弹窗「场景标签/角色标签」药丸字号（用户 2026-11-18：9px 太小，放大一档） */
.rtv-ed-tags .rtv-tagpill {
  font-size: 12px;
  padding: 2px 9px;
}
.rtv-tagdesc {
  color: var(--t3);
  font-size: 12px;
}
.rtv-ed-desc {
  margin-top: 8px;
  line-height: 1.5;
}
.rtv-muted {
  color: var(--t3);
  font-size: 12px;
  line-height: 1.5;
}
.rtv-mcrow {
  display: flex;
  align-items: center;
  gap: 10px;
}
.rtv-mc-input {
  width: 88px;
  height: 34px;
  box-sizing: border-box;
  padding: 0 10px;
  border: 1px solid var(--b);
  border-radius: 8px;
  font-size: 13px;
  background: var(--c);
  color: var(--t);
  outline: none;
  transition: border-color 0.15s, box-shadow 0.15s;
}
.rtv-mc-input:focus {
  border-color: var(--a);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--a) 16%, transparent);
}
.rtv-skcount {
  font-weight: 400;
  color: var(--t3);
  font-size: 12px;
}
.rtv-sksearch {
  width: 100%;
  height: 34px;
  box-sizing: border-box;
  padding: 0 10px;
  border: 1px solid var(--b);
  border-radius: 8px;
  font-size: 13px;
  background: var(--c);
  color: var(--t);
  outline: none;
  margin-bottom: 8px;
  transition: border-color 0.15s, box-shadow 0.15s;
}
.rtv-sksearch:focus {
  border-color: var(--a);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--a) 16%, transparent);
}
.rtv-sklist {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.rtv-skitem {
  padding: 10px 12px;
  border: 1px solid var(--b);
  border-radius: 10px;
  cursor: pointer;
  transition: background 0.15s, border-color 0.15s;
}
.rtv-skitem:hover {
  background: var(--bg);
  border-color: var(--a);
}
.rtv-sk-name {
  font-weight: 600;
  font-size: 13px;
  color: var(--t);
}
.rtv-sk-desc {
  font-size: 12px;
  color: var(--t3);
  margin-top: 3px;
  line-height: 1.5;
}
/* Issue #3169：插件面板 */
.rtv-plugin-badge {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
  margin-left: 8px;
  white-space: nowrap;
}
.rtv-plugin-badge--ok {
  background: rgba(28, 164, 76, 0.12);
  color: var(--g);
}
.rtv-plugin-badge--miss {
  background: rgba(212, 156, 15, 0.12);
  color: var(--y);
}
.rtv-plugin-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 10px;
}
.rtv-plugin-item {
  padding: 10px 12px;
  border: 1px solid var(--b);
  border-radius: 10px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.rtv-plugin-name {
  font-weight: 600;
  font-size: 13px;
  color: var(--t);
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.rtv-plugin-ver {
  font-size: 11px;
  font-weight: 400;
  color: var(--t3);
}
.rtv-plugin-hbadge {
  font-size: 11px;
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--bg);
  color: var(--t3);
}
.rtv-plugin-hbadge--ok {
  background: rgba(28, 164, 76, 0.12);
  color: var(--g);
}
.rtv-plugin-hbadge--fail {
  background: rgba(220, 40, 40, 0.1);
  color: var(--r);
}
.rtv-plugin-fp {
  font-family: monospace;
  font-size: 11px;
  color: var(--t3);
  max-width: 40%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rtv-plugin-desired {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.rtv-plugin-desired-h {
  font-size: 12px;
  color: var(--t3);
  margin-right: 2px;
}
.rtv-plugin-dpill {
  font-size: 11px;
  padding: 2px 8px;
  border-radius: 999px;
}
.rtv-plugin-dpill--ok {
  background: rgba(28, 164, 76, 0.1);
  color: var(--g);
}
.rtv-plugin-dpill--miss {
  background: rgba(212, 156, 15, 0.12);
  color: var(--y);
}
/* Issue #5490：期望编辑 / 启停 / 排队态 */
.rtv-plugin-hbadge--off {
  background: rgba(142, 142, 147, 0.14);
  color: var(--t3);
}
.rtv-plugin-hbadge--global {
  background: rgba(0, 122, 255, 0.12);
  color: var(--b, #007aff);
}
.rtv-plugin-toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  font-size: 11px;
  color: var(--t3);
  cursor: pointer;
  user-select: none;
}
.rtv-plugin-toggle input {
  cursor: pointer;
}
.rtv-plugin-remove {
  border: 0;
  background: transparent;
  color: inherit;
  cursor: pointer;
  padding: 0 0 0 4px;
  font-size: 11px;
  opacity: 0.8;
}
.rtv-plugin-remove:hover {
  opacity: 1;
}
.rtv-plugin-add {
  border: 1px dashed var(--b);
  background: transparent;
  color: var(--t3);
  cursor: pointer;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
}
.rtv-plugin-add:hover {
  color: var(--t);
  border-color: var(--t3);
}
.rtv-plugin-queue {
  margin-left: 4px;
  font-size: 10px;
  padding: 0 5px;
  border-radius: 999px;
  background: rgba(142, 142, 147, 0.16);
  color: var(--t3);
}
.rtv-plugin-seed {
  margin-left: 4px;
  font-size: 10px;
  padding: 0 5px;
  border-radius: 999px;
  background: rgba(142, 142, 147, 0.12);
  color: var(--t3);
}
.rtv-plugin-missing {
  margin-top: 10px;
  padding: 8px 12px;
  border: 1px dashed rgba(212, 156, 15, 0.5);
  border-radius: 8px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.rtv-plugin-missing-h {
  font-size: 11px;
  color: var(--y);
}
.rtv-plugin-request {
  border: 1px solid var(--y);
  background: rgba(212, 156, 15, 0.1);
  color: var(--y);
  cursor: pointer;
  padding: 3px 10px;
  border-radius: 6px;
  font-size: 11px;
}
.rtv-plugin-request:disabled {
  opacity: 0.5;
  cursor: default;
}
.rtv-plugin-picker {
  background: var(--c);
  border-radius: 12px;
  box-shadow: 0 8px 30px rgba(0, 0, 0, 0.25);
  width: 520px;
  max-width: 92vw;
  max-height: 80vh;
  display: flex;
  flex-direction: column;
  padding: 18px 20px;
  gap: 10px;
}
.rtv-plugin-picker-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.rtv-plugin-picker-head h3 {
  margin: 0;
  font-size: 15px;
}
.rtv-plugin-picker-count {
  font-size: 11px;
  color: var(--t3);
}
.rtv-plugin-picker-selected {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  max-height: 96px;
  overflow: auto;
}
.rtv-plugin-picker-search {
  width: 100%;
  box-sizing: border-box;
  padding: 7px 10px;
  border: 1px solid var(--b);
  border-radius: 7px;
  background: var(--bg);
  color: var(--t);
  font-size: 12px;
}
.rtv-plugin-picker-list {
  flex: 1;
  min-height: 120px;
  overflow: auto;
  border: 1px solid var(--b);
  border-radius: 8px;
  padding: 6px;
}
.rtv-plugin-picker-row {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 7px 9px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--t);
  cursor: pointer;
  text-align: left;
  font-size: 12px;
}
.rtv-plugin-picker-row:hover {
  background: var(--bg);
}
.rtv-plugin-picker-row.on {
  background: rgba(28, 164, 76, 0.12);
}
.rtv-plugin-picker-name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.rtv-plugin-picker-foot {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
/* 技能详情 */
.rtv-skilldetail {
  background: var(--c);
  border-radius: 12px;
  box-shadow: 0 8px 30px rgba(0, 0, 0, 0.25);
  max-width: 520px;
  width: 90%;
  max-height: 80vh;
  overflow: auto;
  padding: 0;
}
.rtv-sd-head {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 24px 24px 12px;
  margin-bottom: 0;
  position: sticky;
  top: 0;
  z-index: 2;
  background: var(--c);
  border-bottom: 1px solid var(--b);
}
.rtv-sd-body {
  padding: 16px 24px 24px;
}
.rtv-sd-name {
  font-weight: 700;
  font-size: 16px;
}
.rtv-sd-grid {
  display: grid;
  gap: 8px;
  font-size: 13px;
  color: var(--t2);
}
.rtv-sd-grid .rtv-kv {
  white-space: normal;
}
.rtv-sd-path {
  font-size: 11px;
  background: var(--bg);
  padding: 2px 6px;
  border-radius: 4px;
  word-break: break-all;
}
/* scope 切换 */
.rtv-scopemodal {
  background: var(--c);
  border-radius: 12px;
  box-shadow: 0 8px 30px rgba(0, 0, 0, 0.2);
  width: 320px;
  padding: 20px;
}
.rtv-sm-title {
  font-weight: 600;
  font-size: 14px;
  margin-bottom: 14px;
}
.rtv-sm-item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 10px 14px;
  border: 1px solid var(--b);
  border-radius: 8px;
  cursor: pointer;
  background: var(--bg);
  margin-bottom: 8px;
  font-size: 13px;
  color: var(--t);
}
.rtv-sm-item.on {
  border-color: var(--a);
  background: color-mix(in srgb, var(--a) 6%, transparent);
  font-weight: 600;
}
.rtv-sm-repo {
  margin-bottom: 12px;
}
.rtv-sm-input {
  width: 100%;
  padding: 7px 10px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 12px;
  background: var(--bg);
  color: var(--t);
  outline: none;
}
.rtv-sm-textarea {
  resize: vertical;
  min-height: 58px;
  font-family: inherit;
  line-height: 1.5;
}
.rtv-kv-repos {
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
}
.rtv-repo-chips {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 4px;
}
.rtv-repo-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  border: 1px solid var(--wb-line, var(--b));
  font-size: 11px;
  line-height: 1.5;
  color: var(--wb-muted, var(--t2));
  background: var(--bg2);
}
.rtv-repo-chip.primary {
  border-color: var(--a);
  color: var(--a);
}
.rtv-repo-chip-x {
  cursor: pointer;
  color: var(--r);
  font-weight: 600;
}
.rtv-repo-add {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.rtv-repo-picker {
  flex-basis: 100%;
  margin-top: 6px;
}
.rtv-repo-add-btn {
  font-size: 11px;
  padding: 3px 8px;
}
.rtv-sm-btns {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 4px;
}
/* 添加设备侧边栏 */
.rtv-side-ov {
  position: fixed;
  inset: 0;
  z-index: 1001;
  display: flex;
  justify-content: flex-end;
  backdrop-filter: blur(10px);
  -webkit-backdrop-filter: blur(10px);
  background: rgba(0, 0, 0, 0.3);
}
.rtv-sidebar {
  width: 520px;
  max-width: 92vw;
  height: 100vh;
  background: var(--c);
  box-shadow: -12px 0 40px rgba(0, 0, 0, 0.15);
  overflow-y: auto;
  display: flex;
  flex-direction: column;
}
.rtv-sb-head {
  padding: 20px 24px;
  display: flex;
  align-items: center;
  gap: 12px;
  border-bottom: 1px solid var(--b);
  position: sticky;
  top: 0;
  background: var(--c);
  z-index: 2;
}
.rtv-sb-ic {
  width: 36px;
  height: 36px;
  border-radius: 10px;
  background: linear-gradient(135deg, #3b82f6, #8b5cf6);
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.rtv-sb-title {
  flex: 1;
  min-width: 0;
}
.rtv-sb-title h3 {
  font-size: 17px;
  font-weight: 700;
  margin: 0;
  line-height: 1.2;
}
.rtv-sb-title p {
  font-size: 12px;
  color: var(--t3);
  margin: 3px 0 0;
  line-height: 1.3;
}
.rtv-sb-close {
  width: 32px;
  height: 32px;
  border-radius: 8px;
  border: 1px solid var(--b);
  background: var(--bg);
  cursor: pointer;
  color: var(--t2);
  font-size: 16px;
  flex-shrink: 0;
}
.rtv-sb-close:hover {
  background: color-mix(in srgb, var(--rtv-bad) 14%, transparent);
  color: var(--rtv-bad);
  border-color: color-mix(in srgb, var(--rtv-bad) 32%, transparent);
}
.rtv-sb-body {
  padding: 24px;
  flex: 1;
}
.rtv-sb-sec {
  margin-bottom: 16px;
}
.rtv-sb-opt {
  display: flex;
  align-items: center;
  gap: 14px;
  padding: 16px 18px;
  background: var(--bg);
  border: 1px solid var(--b);
  border-radius: 12px;
  cursor: pointer;
  transition: all 0.2s;
}
.rtv-sb-opt:hover {
  border-color: #3b82f6;
  box-shadow: 0 2px 12px rgba(59, 130, 246, 0.08);
}
.rtv-sb-opt.dev {
  background: linear-gradient(135deg, rgba(96, 165, 250, 0.08), rgba(167, 139, 250, 0.08));
  border-color: rgba(96, 165, 250, 0.2);
}
.rtv-sb-opt.dev:hover {
  border-color: rgba(96, 165, 250, 0.5);
}
.rtv-sb-opt-ic {
  width: 42px;
  height: 42px;
  border-radius: 10px;
  background: #dbeafe;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.rtv-sb-opt-ic.dev {
  background: linear-gradient(135deg, #60a5fa, #a78bfa);
}
.rtv-sb-opt-body {
  flex: 1;
  min-width: 0;
}
.rtv-sb-opt-t {
  font-size: 15px;
  font-weight: 600;
  color: var(--t);
  line-height: 1.3;
}
.rtv-sb-opt-d {
  font-size: 12px;
  color: var(--t3);
  margin-top: 2px;
}
.rtv-sb-chev {
  flex-shrink: 0;
  transition: transform 0.3s;
}
.rtv-sb-chev.open {
  transform: rotate(180deg);
}
.rtv-sb-area {
  margin-top: 12px;
}
/* [LLM 凭据来源提示 12-04] DevBox 第四卡内常驻；未配置黄底（与 SandboxView 模板页凭据徽章同语义） */
.rtv-llm-hint {
  display: inline-block;
  padding: 4px 10px;
  border-radius: 6px;
  font-size: 11px;
  margin-bottom: 10px;
  background: var(--bg, rgba(255, 255, 255, 0.06));
  color: var(--t3, #888);
}
.rtv-llm-hint--warn {
  background: var(--rtv-warn-soft-bg);
  color: var(--rtv-warn-strong);
}
.rtv-sb-loading {
  padding: 32px;
  text-align: center;
  color: #a78bfa;
  font-size: 13px;
}
.rtv-spinner {
  display: inline-block;
  width: 24px;
  height: 24px;
  border: 2.5px solid rgba(59, 130, 246, 0.2);
  border-top-color: #3b82f6;
  border-radius: 50%;
  animation: rtvSpin 0.8s linear infinite;
  margin-bottom: 12px;
}
.rtv-spinner.purple {
  width: 20px;
  height: 20px;
  border-color: rgba(167, 139, 250, 0.2);
  border-top-color: #a78bfa;
}
@keyframes rtvSpin {
  to {
    transform: rotate(360deg);
  }
}
/* 凭据表单 */
.rtv-credbox {
  background: var(--bg);
  border: 1px solid var(--b);
  border-radius: 12px;
  padding: 18px 20px;
}
.rtv-cred-t {
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 14px;
  color: var(--t);
}
.rtv-cred-fld {
  margin-bottom: 12px;
}
.rtv-cred-fld label {
  display: block;
  font-size: 11px;
  font-weight: 600;
  color: var(--t3);
  margin-bottom: 5px;
  text-transform: uppercase;
}
.rtv-cred-input {
  width: 100%;
  box-sizing: border-box;
  padding: 9px 12px;
  border: 1px solid var(--b);
  border-radius: 8px;
  font-size: 13px;
  background: var(--c);
  color: var(--t);
  font-family: inherit;
}
.rtv-cred-disabled {
  background: #f1f5f9;
  color: var(--t2);
}
.rtv-cred-btns {
  display: flex;
  gap: 8px;
  margin-top: 16px;
}
.rtv-cred-gen {
  flex: 1;
  justify-content: center;
}
.rtv-cred-warn {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 10px 12px;
  background: color-mix(in srgb, var(--rtv-warn) 14%, transparent);
  border-radius: 8px;
  margin-bottom: 14px;
  font-size: 12px;
  color: var(--rtv-warn);
  line-height: 1.5;
}
.rtv-cred-err {
  margin-top: 10px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--r);
}
.rtv-cred-err-link {
  color: var(--r);
  font-weight: 600;
  text-decoration: underline;
}
.rtv-cred-lbl {
  display: block;
  font-size: 11px;
  font-weight: 600;
  color: var(--t3);
  margin-bottom: 5px;
  text-transform: uppercase;
}
/* 沙箱凭据平台连接信息块内的小节标签（B1 移植） */
.rtv-cred-lbl2 {
  display: block;
  font-size: 12px;
  font-weight: 600;
  color: var(--t1);
  margin-bottom: 4px;
}
.rtv-req {
  font-weight: 400;
  color: #d97706;
}
.rtv-cred-code {
  display: block;
  padding: 10px 12px;
  background: var(--c);
  border: 1px solid var(--b);
  border-radius: 8px;
  word-break: break-all;
  font-size: 12px;
  margin-bottom: 14px;
}
.rtv-cred-code.sm {
  font-size: 11px;
  margin-bottom: 6px;
}
.rtv-cred-sub {
  font-size: 12px;
  font-weight: 600;
  color: var(--t);
  margin-bottom: 5px;
}
.rtv-cred-fullbtn {
  width: 100%;
  justify-content: center;
  margin-bottom: 8px;
}
.rtv-cred-desc {
  font-size: 11px;
  color: var(--t2);
  margin-bottom: 14px;
  line-height: 1.5;
}
/* Devspace */
.rtv-devbox {
  border: 1px solid var(--b);
  border-radius: 12px;
  overflow: hidden;
}
.rtv-dev-head {
  padding: 14px 18px;
  display: flex;
  align-items: center;
  gap: 10px;
  border-bottom: 1px solid var(--b);
  background: linear-gradient(135deg, #60a5fa, #a78bfa);
}
.rtv-dev-title {
  font-size: 14px;
  font-weight: 600;
  flex: 1;
  color: var(--on-accent);
}
.rtv-dev-auto {
  font-size: 10px;
  color: rgba(255, 255, 255, 0.7);
}
.rtv-dev-create {
  background: rgba(255, 255, 255, 0.2);
  color: var(--on-accent);
  border: 1px solid rgba(255, 255, 255, 0.25);
  border-radius: 6px;
  padding: 5px 12px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}
.rtv-dev-refresh {
  background: rgba(255, 255, 255, 0.12);
  color: var(--on-accent);
  border: 1px solid rgba(255, 255, 255, 0.15);
  border-radius: 6px;
  padding: 5px 10px;
  font-size: 14px;
  cursor: pointer;
}
.rtv-dev-body {
  background: var(--bg);
}
.rtv-dev-empty {
  padding: 36px 20px;
  text-align: center;
}
.rtv-dev-empty-t {
  font-size: 13px;
  color: var(--t2);
  margin-bottom: 4px;
}
.rtv-dev-empty-d {
  font-size: 11px;
  color: var(--t3);
}
.rtv-dev-err {
  padding: 32px 20px;
  text-align: center;
}
.rtv-dev-err-t {
  font-size: 13px;
  color: var(--t2);
  margin-bottom: 4px;
}
.rtv-dev-err-d {
  font-size: 11px;
  color: var(--t3);
}
.rtv-dev-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 12px 20px;
  border-bottom: 1px solid var(--b);
  transition: background 0.12s;
}
.rtv-dev-row:hover {
  background: var(--c);
}
.rtv-dev-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
}
.rtv-dev-main {
  flex: 1;
  min-width: 0;
}
.rtv-dev-rowhead {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 3px;
}
.rtv-dev-name {
  font-size: 13px;
  font-weight: 600;
}
.rtv-dev-status {
  font-size: 11px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
}
.rtv-dev-spec {
  font-size: 11px;
  color: var(--t3);
}
.rtv-dev-progress {
  margin-top: 6px;
}
.rtv-dev-progbar {
  width: 160px;
  height: 6px;
  background: rgba(96, 165, 250, 0.12);
  border-radius: 3px;
  overflow: hidden;
}
.rtv-dev-progfill {
  width: 40%;
  height: 100%;
  background: linear-gradient(90deg, #60a5fa, #a78bfa);
  border-radius: 3px;
  animation: rtvDevPulse 2s ease-in-out infinite;
}
@keyframes rtvDevPulse {
  0%,
  100% {
    opacity: 1;
  }
  50% {
    opacity: 0.6;
  }
}
.rtv-dev-acts {
  display: flex;
  gap: 4px;
  flex-shrink: 0;
}

/* 暗色观感校准（2026-11-20）
 * 浅色档的几何与蓝紫渐变是主人 11-12 亲口裁定的「旧页风格」，由
 * tests/js/test_runtimes_legacy_style_guard.js 钉住 —— 本段一律用
 * :root[data-theme-mode=…] .rtv 前缀只覆盖暗色档，浅色档一个字节都不动。
 * 校准三件事：①卡片比页面底亮一档（#303033 on #232326），不再是「凹进去」；
 * ②去掉暗底上的霓虹渐变+蓝色外发光，改实心 accent + 静音投影；
 * ③压回两处硬编码浅底（#dbeafe / #f1f5f9）与蓝色描边，避免暗色下闪白块。 */
:root[data-theme-mode='dark'] .rtv .rtv-addbtn,
:root[data-theme-mode='dark'] .rtv .rtv-sb-ic,
:root[data-theme-mode='dark'] .rtv .rtv-dev-head {
  background: var(--a);
  box-shadow: none;
}
:root[data-theme-mode='dark'] .rtv .rtv-addbtn {
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.34);
}
:root[data-theme-mode='dark'] .rtv .rtv-addbtn:hover {
  background: var(--ah);
  box-shadow: 0 2px 8px rgba(0, 0, 0, 0.4);
}
:root[data-theme-mode='dark'] .rtv .rtv-sb-opt-ic {
  background: color-mix(in srgb, var(--a) 22%, var(--c));
}
:root[data-theme-mode='dark'] .rtv .rtv-cred-disabled {
  background: rgba(255, 255, 255, 0.05);
}
:root[data-theme-mode='dark'] .rtv .rtv-sb-opt:hover {
  border-color: var(--a);
}
:root[data-theme-mode='dark'] .rtv .rtv-readd {
  /* 深底上实心 #0a84ff 字色只有 2.9:1，按 iOS 深色 tinted chip 口径提亮字色 */
  background: color-mix(in srgb, var(--a) 20%, transparent);
  box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--a) 38%, transparent);
  color: color-mix(in srgb, var(--a) 55%, #fff);
}
:root[data-theme-mode='dark'] .rtv .rtv-modal-ov {
  background: rgba(0, 0, 0, 0.55);
}
:root[data-theme-mode='dark'] .rtv .rtv-side-ov {
  background: rgba(0, 0, 0, 0.45);
}
@media (prefers-color-scheme: dark) {
  :root[data-theme-mode='auto'] .rtv .rtv-addbtn,
  :root[data-theme-mode='auto'] .rtv .rtv-sb-ic,
  :root[data-theme-mode='auto'] .rtv .rtv-dev-head {
    background: var(--a);
    box-shadow: none;
  }
  :root[data-theme-mode='auto'] .rtv .rtv-addbtn {
    box-shadow: 0 1px 2px rgba(0, 0, 0, 0.34);
  }
  :root[data-theme-mode='auto'] .rtv .rtv-addbtn:hover {
    background: var(--ah);
    box-shadow: 0 2px 8px rgba(0, 0, 0, 0.4);
  }
  :root[data-theme-mode='auto'] .rtv .rtv-sb-opt-ic {
    background: color-mix(in srgb, var(--a) 22%, var(--c));
  }
  :root[data-theme-mode='auto'] .rtv .rtv-cred-disabled {
    background: rgba(255, 255, 255, 0.05);
  }
  :root[data-theme-mode='auto'] .rtv .rtv-sb-opt:hover {
    border-color: var(--a);
  }
  :root[data-theme-mode='auto'] .rtv .rtv-readd {
    background: color-mix(in srgb, var(--a) 20%, transparent);
    box-shadow: inset 0 0 0 1px color-mix(in srgb, var(--a) 38%, transparent);
    color: color-mix(in srgb, var(--a) 55%, #fff);
  }
  :root[data-theme-mode='auto'] .rtv .rtv-modal-ov {
    background: rgba(0, 0, 0, 0.55);
  }
  :root[data-theme-mode='auto'] .rtv .rtv-side-ov {
    background: rgba(0, 0, 0, 0.45);
  }
}
@media (max-width: 480px) {
  .rtv-ed-head {
    flex-wrap: wrap;
    padding: 14px 16px;
  }
  .rtv-ed-head-main {
    flex: 1 1 100%;
    flex-wrap: wrap;
  }
  .rtv-ed-head-actions {
    width: 100%;
    justify-content: flex-end;
  }
  .rtv-ed-body {
    padding: 16px;
  }
  .rtv-ed-grid {
    grid-template-columns: 1fr;
  }
}

/* 引擎列表对齐原型 .card / .table：白卡 14px 圆角、12.5px 表格、等宽设备/版本、标签化引擎类型与范围 */
#pageContent .rtv .wb-runtime-list {
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 14px;
  background: var(--c, #fff);
  box-shadow: none;
}
#pageContent .rtv .wb-runtime-list header {
  padding: 13px 16px;
  border-bottom: 1px solid var(--wb-line, #ececee);
}
#pageContent .rtv .wb-runtime-list header h2 {
  font-size: 13px;
  font-weight: 600;
  color: var(--wb-ink, #1d1d1f);
}
#pageContent .rtv .wb-runtime-list header span {
  font-size: 12px;
  font-weight: 400;
  color: var(--wb-subtle, #86868b);
}
#pageContent .rtv .wb-runtime-list .wb-data-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
  text-align: left;
}
#pageContent .rtv .wb-runtime-list .wb-data-table th {
  padding: 9px 14px !important;
  border-bottom: 1px solid var(--wb-line, #ececee);
  color: var(--wb-subtle, #86868b);
  font-size: 11px !important;
  font-weight: 600 !important;
  letter-spacing: 0 !important;
  text-transform: none !important;
  white-space: nowrap;
}
#pageContent .rtv .wb-runtime-list .wb-data-table td {
  padding: 10px 14px !important;
  border-top: 0;
  border-bottom: 1px solid color-mix(in srgb, var(--wb-ink, #1d1d1f) 6%, var(--c, #fff));
  font-size: 12.5px !important;
  color: var(--wb-ink, #1d1d1f);
  vertical-align: top;
}
#pageContent .rtv .wb-runtime-list .wb-data-table tr:last-child td {
  border-bottom: 0;
}
#pageContent .rtv .wb-runtime-list .wb-data-table tbody tr {
  cursor: pointer;
}
#pageContent .rtv .wb-runtime-list .wb-data-table tbody tr:hover {
  background: var(--wb-row-hover, #fafafa);
}
#pageContent .rtv .wb-runtime-list .wb-table-title {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--wb-ink, #1d1d1f);
}
#pageContent .rtv .wb-runtime-list .wb-table-title:hover {
  color: #0071e3;
}
#pageContent .rtv .wb-runtime-list .rtv-type-tag {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 4px;
  background: #e8f1fd;
  color: #1d5db3;
  font-size: 11px;
  line-height: 1.45;
  white-space: nowrap;
}
#pageContent .rtv .wb-runtime-list .wb-data-table td.rtv-td-ver {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px !important;
  color: var(--wb-subtle, #86868b);
}
#pageContent .rtv .wb-runtime-list .wb-data-table td.rtv-td-skills {
  color: var(--wb-subtle, #86868b);
}
#pageContent .rtv .wb-runtime-list .rtv-hbadge {
  gap: 6px;
  padding: 0;
  border-radius: 0;
  background: transparent;
  font-size: 12.5px;
  font-weight: 400;
}
#pageContent .rtv .wb-runtime-list .rtv-dot7 {
  width: 8px;
  height: 8px;
}
#pageContent .rtv .wb-runtime-list .rtv-sbadge {
  padding: 2px 8px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--wb-ink, #1d1d1f) 7%, var(--c, #fff));
  color: var(--wb-muted, #6e6e73);
  font-size: 11px;
  font-weight: 400;
}
:root[data-theme-mode='dark'] #pageContent .rtv .wb-runtime-list .rtv-type-tag {
  background: color-mix(in srgb, #5b9eff 16%, var(--c, #1c1c1e));
  color: #9cc4ff;
}
@media (prefers-color-scheme: dark) {
  :root[data-theme-mode='auto'] #pageContent .rtv .wb-runtime-list .rtv-type-tag {
    background: color-mix(in srgb, #5b9eff 16%, var(--c, #1c1c1e));
    color: #9cc4ff;
  }
}
/* 表格下方分页器（TinyVUE Pager 外观，与市场列表一致） */
.tiny-pager {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  padding: 12px 0 0;
  font-size: 14px;
  color: var(--wb-ink, #1d1d1f);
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
  color: var(--wb-ink, #1d1d1f);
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
  box-sizing: border-box;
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
  color: var(--wb-ink, #1d1d1f);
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
  border-color: var(--wb-ink, #1d1d1f);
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
  color: var(--wb-ink, #1d1d1f);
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
  color: var(--wb-ink, #1d1d1f);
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
  color: var(--wb-ink, #1d1d1f);
  font-weight: 700;
}
.tiny-pager__pages li.is-active:hover {
  background: #f0f0f0;
  color: var(--wb-ink, #1d1d1f);
}
.tiny-pager__goto {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 14px;
  line-height: 32px;
  white-space: nowrap;
  color: var(--wb-ink, #1d1d1f);
}
.tiny-pager__goto input {
  box-sizing: border-box;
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
  color: var(--wb-ink, #1d1d1f);
  outline: none;
  font-variant-numeric: tabular-nums;
  transition: border-color 0.15s;
}
.tiny-pager__goto input:hover {
  border-color: #c2c2c2;
}
.tiny-pager__goto input:focus {
  border-color: var(--wb-ink, #1d1d1f);
  box-shadow: none;
}

/* 添加设备抽屉：对齐工作台视觉规范（中性表面、细描边卡片、灰底图标盒、38px 输入 + 平台焦点环） */
.rtv .rtv-side-ov {
  background: rgba(0, 0, 0, 0.28);
  backdrop-filter: none;
  -webkit-backdrop-filter: none;
}
.rtv .rtv-sidebar {
  width: 520px;
  max-width: 92vw;
  height: 100dvh;
  background: var(--c, #fff);
  border-left: 1px solid var(--wb-line, #ececee);
  box-shadow: -16px 0 48px rgba(0, 0, 0, 0.12);
  color: var(--wb-ink, #1d1d1f);
}
.rtv .rtv-sidebar * {
  box-sizing: border-box;
}
.rtv .rtv-sb-head {
  padding: 16px 20px;
  gap: 12px;
  border-bottom: 1px solid var(--wb-line, #ececee);
  background: var(--c, #fff);
}
.rtv .rtv-sb-ic {
  width: 36px;
  height: 36px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 10px;
  background: var(--wb-side, #f7f7f8) !important;
  color: var(--wb-ink, #1d1d1f);
  box-shadow: none !important;
}
.rtv .rtv-sb-ic svg {
  width: 18px;
  height: 18px;
  stroke: currentColor !important;
}
.rtv .rtv-sb-title h3 {
  font-size: 15px;
  font-weight: 700;
  letter-spacing: -0.1px;
  color: var(--wb-ink, #1d1d1f);
}
.rtv .rtv-sb-title p {
  margin-top: 2px;
  font-size: 12px;
  color: var(--wb-muted, #6e6e73);
}
.rtv .rtv-sb-close {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 28px;
  height: 28px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--wb-subtle, #86868b);
  font-size: 13px;
  line-height: 1;
  transition: background 0.15s, color 0.15s;
}
.rtv .rtv-sb-close:hover {
  background: var(--wb-hover, #ececee);
  border-color: transparent;
  color: var(--wb-ink, #1d1d1f);
}
.rtv .rtv-sb-body {
  padding: 16px 20px 24px;
}
.rtv .rtv-sb-sec {
  margin-bottom: 12px;
}
.rtv .rtv-sb-sec:last-child {
  margin-bottom: 0;
}
.rtv .rtv-sb-opt,
.rtv .rtv-sb-opt.dev {
  gap: 12px;
  padding: 12px 14px;
  background: var(--c, #fff);
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 12px;
  transition: background 0.15s, border-color 0.15s;
}
.rtv .rtv-sb-opt:hover,
.rtv .rtv-sb-opt.dev:hover {
  background: var(--wb-side, #f7f7f8);
  border-color: var(--wb-field-line, #e3e3e7) !important;
  box-shadow: none;
}
.rtv .rtv-sb-opt-ic,
.rtv .rtv-sb-opt-ic.dev {
  width: 36px;
  height: 36px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 10px;
  background: var(--wb-side, #f7f7f8) !important;
  color: var(--wb-ink, #1d1d1f);
}
.rtv .rtv-sb-opt-ic svg {
  width: 18px;
  height: 18px;
  stroke: currentColor !important;
}
.rtv .rtv-sb-opt-t {
  font-size: 14px;
  font-weight: 600;
  color: var(--wb-ink, #1d1d1f);
}
.rtv .rtv-sb-opt-d {
  margin-top: 2px;
  font-size: 12px;
  line-height: 1.45;
  color: var(--wb-muted, #6e6e73);
}
.rtv .rtv-sb-chev {
  width: 16px;
  height: 16px;
  color: var(--wb-subtle, #86868b);
  stroke: currentColor !important;
}
.rtv .rtv-sb-area {
  margin-top: 10px;
}
.rtv .rtv-credbox {
  padding: 14px 16px;
  background: var(--wb-side, #f7f7f8);
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 12px;
}
.rtv .rtv-cred-t {
  margin-bottom: 12px;
  font-size: 13px;
  font-weight: 700;
  color: var(--wb-ink, #1d1d1f);
}
.rtv .rtv-cred-fld {
  margin-bottom: 12px;
}
.rtv .rtv-cred-fld label,
.rtv .rtv-cred-lbl {
  margin-bottom: 5px;
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0;
  text-transform: none;
  color: var(--wb-muted, #6e6e73);
}
.rtv .rtv-cred-fld label.rtv-cred-lbl2,
.rtv .rtv-cred-lbl2 {
  margin-bottom: 5px;
  font-size: 12px;
  font-weight: 600;
  letter-spacing: 0;
  text-transform: none;
  color: var(--wb-ink, #1d1d1f);
}
.rtv .rtv-req {
  font-weight: 400;
  color: var(--rtv-warn, #d97706);
}
.rtv .rtv-cred-input {
  height: 38px;
  padding: 8px 12px;
  border: 1px solid var(--wb-field-line, #e3e3e7);
  border-radius: 8px;
  background: var(--c, #fff);
  color: var(--wb-ink, #1d1d1f);
  font-size: 13px;
  line-height: 1.4;
  box-shadow: none;
  outline: none;
  transition: border-color 0.15s, box-shadow 0.15s;
}
.rtv textarea.rtv-cred-input {
  height: auto;
  min-height: 76px;
  padding: 10px 12px;
  line-height: 1.5;
  resize: vertical;
}
.rtv .rtv-cred-input::placeholder {
  color: var(--wb-subtle, #86868b);
}
.rtv .rtv-cred-input:focus {
  border-color: var(--wb-blue, #0071e3);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--wb-blue, #0071e3) 16%, transparent);
}
.rtv select.rtv-cred-input {
  padding-right: 30px;
  background-image: url("data:image/svg+xml;charset=utf-8,%3Csvg%20xmlns='http://www.w3.org/2000/svg'%20viewBox='0%200%2016%2016'%20fill='%2386868b'%3E%3Cpath%20d='M3.16%205.36a.61.61%200%200%201%20.79-.07l.09.07L8%209.32l3.96-3.96a.61.61%200%200%201%20.79-.07l.09.07c.22.22.24.55.07.79l-.07.09-4.4%204.4a.61.61%200%200%201-.79.07l-.09-.07-4.4-4.4a.628.628%200%200%201%200-.88z'/%3E%3C/svg%3E");
  background-repeat: no-repeat;
  background-position: right 10px center;
  background-size: 12px;
  appearance: none;
  -webkit-appearance: none;
  cursor: pointer;
}
.rtv .rtv-cred-disabled,
.rtv .rtv-cred-input:disabled {
  background: var(--wb-side, #f7f7f8) !important;
  color: var(--wb-muted, #6e6e73);
  cursor: not-allowed;
}
.rtv .rtv-cred-warn {
  align-items: flex-start;
  gap: 8px;
  padding: 10px 12px;
  margin-bottom: 12px;
  border: 1px solid color-mix(in srgb, var(--rtv-warn, #d97706) 24%, transparent);
  border-radius: 8px;
  background: color-mix(in srgb, var(--rtv-warn, #d97706) 10%, transparent);
  color: var(--rtv-warn-strong, var(--rtv-warn, #d97706));
  font-size: 12px;
  line-height: 1.5;
}
.rtv .rtv-cred-warn svg {
  stroke: currentColor !important;
}
.rtv .rtv-cred-code {
  margin-bottom: 12px;
  padding: 9px 12px;
  border: 1px solid var(--wb-field-line, #e3e3e7);
  border-radius: 8px;
  background: var(--c, #fff);
  color: var(--wb-ink, #1d1d1f);
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  line-height: 1.5;
}
.rtv .rtv-cred-code.sm {
  margin-bottom: 8px;
  font-size: 11.5px;
}
.rtv .rtv-cred-sub {
  margin-bottom: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--wb-ink, #1d1d1f);
}
.rtv .rtv-cred-desc {
  margin-bottom: 10px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--wb-muted, #6e6e73);
}
.rtv .rtv-cred-err {
  margin-top: 10px;
  font-size: 12px;
  line-height: 1.5;
  color: var(--rtv-bad, #dc2626);
}
.rtv .rtv-cred-err-link {
  color: var(--rtv-bad, #dc2626);
  font-weight: 600;
}
.rtv .rtv-llm-hint {
  padding: 7px 12px;
  margin-bottom: 10px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 8px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-muted, #6e6e73);
  font-size: 12px;
  line-height: 1.5;
}
.rtv .rtv-llm-hint--warn {
  border-color: color-mix(in srgb, var(--rtv-warn, #d97706) 24%, transparent);
  background: color-mix(in srgb, var(--rtv-warn, #d97706) 10%, transparent);
  color: var(--rtv-warn-strong, var(--rtv-warn, #d97706));
}
.rtv .rtv-sb-loading {
  padding: 28px 16px;
  color: var(--wb-muted, #6e6e73);
  font-size: 12px;
}
.rtv .rtv-spinner,
.rtv .rtv-spinner.purple {
  width: 20px;
  height: 20px;
  margin-bottom: 10px;
  border: 2px solid var(--wb-line, #ececee);
  border-top-color: var(--wb-ink, #1d1d1f);
}
.rtv .rtv-devbox {
  background: var(--c, #fff);
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 12px;
}
.rtv .rtv-dev-head {
  gap: 8px;
  padding: 10px 12px;
  border-bottom: 1px solid var(--wb-line, #ececee);
  background: var(--wb-side, #f7f7f8) !important;
  box-shadow: none !important;
}
.rtv .rtv-dev-head > svg {
  width: 16px;
  height: 16px;
  color: var(--wb-ink, #1d1d1f);
  stroke: currentColor !important;
}
.rtv .rtv-dev-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--wb-ink, #1d1d1f);
}
.rtv .rtv-dev-auto {
  font-size: 11px;
  color: var(--wb-subtle, #86868b);
}
.rtv .rtv-dev-create,
.rtv .rtv-dev-refresh {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 28px;
  padding: 0 12px;
  border: 1px solid var(--wb-field-line, #e3e3e7);
  border-radius: 8px;
  background: var(--c, #fff);
  color: var(--wb-ink, #1d1d1f);
  font-family: inherit;
  font-size: 12px;
  font-weight: 500;
  line-height: 1;
  cursor: pointer;
  transition: background 0.15s, border-color 0.15s;
}
.rtv .rtv-dev-refresh {
  width: 28px;
  padding: 0;
  color: var(--wb-muted, #6e6e73);
  font-size: 14px;
}
.rtv .rtv-dev-create:hover,
.rtv .rtv-dev-refresh:hover {
  background: var(--wb-hover, #ececee);
}
.rtv .rtv-dev-body {
  background: var(--c, #fff);
}
.rtv .rtv-dev-empty,
.rtv .rtv-dev-err {
  padding: 28px 16px;
}
.rtv .rtv-dev-empty-t,
.rtv .rtv-dev-err-t {
  margin-bottom: 4px;
  font-size: 13px;
  color: var(--wb-muted, #6e6e73);
}
.rtv .rtv-dev-empty-d,
.rtv .rtv-dev-err-d {
  font-size: 12px;
  color: var(--wb-subtle, #86868b);
}
.rtv .rtv-dev-row {
  gap: 10px;
  padding: 10px 12px;
  border-bottom: 1px solid var(--wb-line, #ececee);
}
.rtv .rtv-dev-row:last-child {
  border-bottom: 0;
}
.rtv .rtv-dev-row:hover {
  background: var(--wb-side, #f7f7f8);
}
.rtv .rtv-dev-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--wb-ink, #1d1d1f);
}
.rtv .rtv-dev-status {
  padding: 2px 8px;
  border-radius: 4px;
  font-size: 11px;
  font-weight: 400;
}
.rtv .rtv-dev-spec {
  font-size: 12px;
  color: var(--wb-subtle, #86868b);
}
.rtv .rtv-dev-progbar {
  height: 4px;
  border-radius: 999px;
  background: var(--wb-line, #ececee);
}
.rtv .rtv-dev-progfill {
  border-radius: 999px;
  background: var(--wb-ink, #1d1d1f);
}
</style>
