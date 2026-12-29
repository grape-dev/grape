<template>
  <!-- 市场页挂 .sm：复用 Loop 市场页在 workbench-views.css 里的市场版式（页签、卡片、筛选胶囊） -->
  <div :class="['sk', { sm: !detail, 'sk--detail': !!detail }]">
    <!-- ═══ 技能市场主页 ═══ -->
    <!-- 一级 Tab：Loop / 技能 / 插件 -->
    <div v-if="!detail" class="sk__top sm__top">
      <div class="seg-bar sk__seg sm__seg">
        <a @click="G.app.nav('scene-market')">{{ tt('scenes_tab') }}</a>
        <a class="ac">{{ tt('skills_tab') }}</a>
        <a v-if="showPlugins" @click="G.app.nav('plugins')">{{ tt('plugins_tab') }}</a>
      </div>
    </div>

    <template v-if="!detail && !pkg && !subSkill">
      <!-- 二级子页签 -->
      <div class="sk__subtab">
        <div class="seg-bar sk__seg">
          <a :class="{ ac: tab === 'official' }" @click="switchTab('official')">{{
            scopeName('official')
          }}</a>
          <a :class="{ ac: tab === 'repo' }" @click="switchTab('repo')">{{ scopeName('repo') }}</a>
          <a :class="{ ac: tab === 'user' }" @click="switchTab('user')">{{ scopeName('user') }}</a>
        </div>
      </div>

      <!-- 精选技能（仅 official） -->
      <section v-if="tab === 'official' && featured.length" class="wb-market-section">
        <div class="sec-title">{{ tt('featured_skills') }}</div>
        <div class="rgrid">
          <article
            v-for="s in featured"
            :key="'f' + s.id"
            class="scn-card wb-scene-card sk-card"
            @click="openDetail(s.id)"
          >
            <div class="scn-card-body">
              <div v-if="agentLabel(s)" :class="['scn-cat', agentCatClass(s)]">
                {{ agentLabel(s) }}
              </div>
              <h3 class="scn-card-title" :title="titleOf(s)">{{ titleOf(s) }}</h3>
              <p class="scn-card-desc" :title="skillSummary(s)">{{ skillSummary(s) }}</p>
              <div class="scn-card-foot">
                <span class="scn-meta">
                  <b>{{ sceneCount(s) }}</b> {{ tt('loops_unit') }} ·
                  <b>{{ s.repo_count || 0 }}</b> {{ tt('repos_unit') }}
                </span>
              </div>
            </div>
          </article>
        </div>
      </section>

      <!-- 全部技能 -->
      <section class="wb-market-section">
        <div class="sec-title">
          {{ tt('all_skills') }}
          <span class="actions">
            <span class="sk-count">{{ pageTotal }}</span>
            <span class="seg sm sk-sortseg">
              <button
                type="button"
                :class="{ on: sort === 'latest' }"
                @click="setSort('latest')"
              >
                {{ tt('sort_latest') }}
              </button>
              <button
                v-if="tab !== 'user'"
                type="button"
                :class="{ on: sort === 'hot' }"
                @click="setSort('hot')"
              >
                {{ tt('sort_hot') }}
              </button>
            </span>
            <button
              v-if="tab === 'repo' || tab === 'user'"
              type="button"
              class="bt bt-p bt-s"
              @click="openUpload"
            >
              {{ tt2('action.add_skill') }}
            </button>
          </span>
        </div>

        <div class="sk-toolbar">
          <input
            v-model="qDraft"
            class="sk-q"
            :placeholder="tt('skill_search_placeholder')"
            @keyup.enter="doSearch"
          />
          <button type="button" class="bt bt-o bt-s" @click="resetFilters">
            {{ tt('reset_filters') }}
          </button>
          <button type="button" class="bt bt-p bt-s" @click="doSearch">
            {{ tt('find_skill') }}
          </button>
        </div>

        <div class="sm__axis">
          <button
            type="button"
            :class="['sm__pill', { ac: activeAgent < 0 }]"
            @click="switchAgent(-1)"
          >
            {{ tt('all_agents') }}
          </button>
          <button
            v-for="(at, i) in agentList"
            :key="at"
            type="button"
            :class="['sm__pill', { ac: activeAgent === i }]"
            @click="switchAgent(i)"
          >
            {{
              (agentMetaOf(at).label || at) +
              ' Agent' +
              ((agentStats[at] || 0) > 0 ? ' ' + agentStats[at] : '')
            }}
          </button>
        </div>
        <div class="sm__axis">
          <button
            type="button"
            :class="['sm__pill', { ac: activeL1 === 0 }]"
            @click="onL1Change(0)"
          >
            {{ tt('filter_all_l1') }}
          </button>
          <button
            v-for="c in catTree"
            :key="'l1-' + c.id"
            type="button"
            :class="['sm__pill', { ac: activeL1 === c.id }]"
            @click="onL1Change(c.id)"
          >
            {{ c.name }}
          </button>
        </div>
        <div v-if="l2Options.length" class="sm__axis">
          <button
            type="button"
            :class="['sm__pill', { ac: activeL2 === 0 }]"
            @click="onL2Change(0)"
          >
            {{ tt('filter_all_l2') }}
          </button>
          <button
            v-for="c in l2Options"
            :key="'l2-' + c.id"
            type="button"
            :class="['sm__pill', { ac: activeL2 === c.id }]"
            @click="onL2Change(c.id)"
          >
            {{ c.name }}
          </button>
        </div>

        <div class="sm__gridwrap">
          <!-- repo 无当前仓库提示 -->
          <EmptyState
            v-if="tab === 'repo' && !currentRepo"
            :title="tt2('empty.no_repo_title')"
            :desc="tt2('empty.no_repo_desc')"
          />
          <TinyLoadingTip v-else-if="listLoading" :text="tc('loading')" />
          <EmptyState
            v-else-if="!skills.length"
            :kind="skillFilterActive ? 'search' : 'empty'"
            :title="skillFilterActive ? tt2('empty.search_title') : tt2('empty.no_skills')"
            :desc="skillFilterActive ? tt2('empty.search_desc') : tt2('empty.no_skills_desc')"
          >
            <button v-if="skillFilterActive" class="bt bt-o" @click="clearSkillFilters">
              {{ tt2('empty.clear_filters') }}
            </button>
          </EmptyState>
          <div v-else class="rgrid">
            <article
              v-for="s in skills"
              :key="s.id"
              class="scn-card wb-scene-card sk-card"
              @click="openDetail(s.id)"
            >
              <div class="scn-card-body">
                <div v-if="agentMeta(s).label" :class="['scn-cat', agentCatClass(s)]">
                  {{ agentMeta(s).label }}
                </div>
                <h3 class="scn-card-title" :title="titleOf(s)">{{ titleOf(s) }}</h3>
                <p class="scn-card-desc" :title="skillSummary(s)">{{ skillSummary(s) }}</p>
                <div v-if="s.source_plugin" class="sk__plugin-badge">
                  🧩 {{ tt('from_plugin', { name: s.source_plugin }) }}
                </div>
                <div class="scn-card-foot">
                  <span class="scn-meta">
                    <b>{{ sceneCount(s) }}</b> {{ tt('loops_unit') }} ·
                    <b>{{ s.repo_count || 0 }}</b> {{ tt('repos_unit') }}
                  </span>
                </div>
              </div>
            </article>
          </div>
          <!-- 分页器（TinyVUE Pager 外观） -->
          <div
            v-if="!listLoading && skills.length"
            class="tiny-pager tiny-pager__number"
            role="navigation"
            :aria-label="tt('pager_nav')"
          >
            <div class="tiny-pager__group tiny-pager__pull-left">
              <div class="tiny-pager__total">
                <span>{{ tt('pager_total') }}</span
                ><span class="tiny-pager__total-num">{{ pageTotal }}</span>
              </div>
            </div>
            <div class="tiny-pager__group tiny-pager__sizes">
              <select
                :value="pageSize"
                class="tiny-pager__size-select"
                :aria-label="tt('pager_size')"
                :title="tt('pager_size')"
                @change="setPageSize($event.target.value)"
              >
                <option v-for="n in [12, 24, 48]" :key="n" :value="n">{{ n }}</option>
              </select>
            </div>
            <button
              type="button"
              class="tiny-pager__btn-prev"
              :title="tt('pager_prev')"
              :aria-label="tt('pager_prev')"
              :disabled="page <= 1"
              @click="goPage(page - 1)"
            >
              <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M5.42 7.42c-.31.32-.31.83 0 1.14l4.1 4.1c.23.23.62.23.85 0a.61.61 0 0 0 0-.85L6.56 8l3.81-3.83c.21-.2.23-.53.06-.76-.23-.24-.67-.3-.91-.08l-4.1 4.09Z"></path></svg>
            </button>
            <div class="tiny-pager__group">
              <ul class="tiny-pager__pages">
                <li
                  v-for="(n, i) in pageButtons"
                  :key="'pg-' + i + '-' + n"
                  :role="n === '…' ? undefined : 'button'"
                  :tabindex="n === '…' ? undefined : 0"
                  :class="{ 'is-active': n === page, 'is-ellipsis': n === '…' }"
                  :aria-hidden="n === '…' ? 'true' : undefined"
                  :aria-current="n === page ? 'page' : undefined"
                  :aria-label="n === '…' ? undefined : tt('pager_page_label', { page: n })"
                  @click="n !== '…' && goPage(n)"
                  @keydown.enter.prevent="n !== '…' && goPage(n)"
                >
                  {{ n }}
                </li>
              </ul>
            </div>
            <button
              type="button"
              class="tiny-pager__btn-next"
              :title="tt('pager_next')"
              :aria-label="tt('pager_next')"
              :disabled="page >= totalPages"
              @click="goPage(page + 1)"
            >
              <svg viewBox="0 0 16 16" xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><path d="M10.56 7.43c.32.31.32.82 0 1.13l-4.1 4.1c-.23.24-.61.24-.85 0a.61.61 0 0 1 0-.85L9.43 8 5.61 4.18a.607.607 0 0 1-.06-.78l.06-.07c.24-.24.62-.24.85 0l4.1 4.1Z"></path></svg>
            </button>
            <div class="tiny-pager__group">
              <div class="tiny-pager__goto">
                <span class="tiny-pager__goto-text">{{ tt('pager_goto') }}</span>
                <input
                  :value="page"
                  type="text"
                  inputmode="numeric"
                  :aria-label="tt('pager_goto_page')"
                  @change="applyGoto($event.target.value, $event.target)"
                  @keydown.enter.prevent="applyGoto($event.target.value, $event.target)"
                />
                <span class="tiny-pager__goto-text tiny-pager__goto-text-sufix">{{
                  tt('pager_unit')
                }}</span>
              </div>
            </div>
          </div>
        </div>
      </section>
    </template>

    <!-- ═══ 技能详情页（Issue #3168 五 Tab，D12 skd-* 隔离） ═══ -->
    <template v-else-if="detail">
      <AGBreadcrumb :items="skillDetailCrumbs" />
      <div class="skd-page">
        <div class="skd-card skd-head skd-head--banner">
          <span
            class="skd-ico"
            :style="{ '--fg1': gradient(detail).g1, '--fg2': gradient(detail).g2 }"
            >{{ agentMeta(detail).icon || '◈' }}</span
          >
          <div class="skd-head-main">
            <div class="skd-name-row">
              <h1 class="skd-name">{{ detail.display_name || detail.name }}</h1>
              <span class="agent-badge">{{ agentLabel(detail) }}</span>
              <span v-if="detail.is_featured" class="skd-badge">★ {{ tt('featured_badge') }}</span>
            </div>
            <div v-if="detailSummaryTitle" class="skd-head-summary" :title="detailSummaryTitle">
              {{ detailSummaryTitle }}
            </div>
            <div v-if="detailTags.length" class="skd-tags">
              <span v-for="(t, i) in detailTags" :key="'dt-' + i" class="skd-chip">{{ t && (t.name || t) }}</span>
            </div>
            <div v-else class="skd-meta"><span>{{ tt('no_tags') }} —</span></div>
            <div class="skd-meta">
              <span>v{{ detailVersion }}</span>
              <span>{{ scopeLabel }}</span>
              <span>{{ tt('updated_at') }} {{ formatDate(detail.updated_at) }}</span>
              <span>⬇ {{ detail.download_count || 0 }} {{ tt('downloads') }}</span>
              <span v-if="creatorLabel(detail)" class="skd-contributor">{{ creatorLabel(detail) }}</span>
            </div>
          </div>
          <!-- 操作栏独立成行：标题与摘要不再被按钮挤压 -->
          <div class="skd-head-foot">
            <div class="skd-head-actions">
              <!-- 下载为主动作；官方技能同样保留下载；♥ 收藏已移除 -->
              <button
                v-if="detail.scope === 'official' || detail.is_obs || detail.zip_url"
                class="skd-btn skd-btn-primary skd-dl"
                @click="downloadZip(detail.id)"
              >
                {{ tt('download_skill') }}
              </button>
              <button
                v-if="detail.scope !== 'official' || detail.can_edit_display_name"
                class="skd-btn"
                @click="askEditMeta(detail)"
              >
                {{ tt2('action.edit_meta') }}
              </button>
              <button
                v-if="detail.scope === 'repo'"
                class="skd-btn"
                @click="askScopeConvert(detail)"
              >
                {{ tt2('action.convert_to_user') }}
              </button>
              <button
                v-else-if="detail.scope === 'user'"
                class="skd-btn"
                @click="askScopeConvert(detail)"
              >
                {{ tt2('action.convert_to_repo') }}
              </button>
              <button
                v-if="detail.scope !== 'official'"
                class="skd-btn skd-btn-danger"
                @click="askDelete(detail)"
              >
                {{ tt2('action.delete') }}
              </button>
            </div>
          </div>
        </div>

        <div class="skd-tabs">
          <button
            v-for="t in skdTabs"
            :key="'skdtab-' + t.key"
            :class="['skd-tab', { on: skdTab === t.key }]"
            @click="setSkdTab(t.key)"
          >
            {{ t.label }}<span v-if="t.count !== null" class="skd-count">{{ t.count }}</span>
          </button>
        </div>

        <!-- 概览 -->
        <div v-if="skdTab === 'overview'" class="skd-panel skd-ov-grid">
          <div class="skd-card skd-metatable skd-ov-side">
            <div class="skd-row"><span>{{ tt('info_category') }}</span><b>{{ catPath(detail) || detail.category_name || '—' }}</b></div>
            <div class="skd-row"><span>{{ tt('info_version') }}</span><b>v{{ detailVersion }}</b></div>
            <div class="skd-row"><span>{{ tt('info_author') }}</span><b>{{ detail.created_by || '—' }}</b></div>
            <div class="skd-row"><span>{{ tt('updated_at') }}</span><b>{{ formatDate(detail.updated_at) }}</b></div>
          </div>
          <div class="skd-card skd-ov-main">
            <h2 class="skd-h2">{{ tt('skill_overview') }}</h2>
            <p class="skd-desc">{{ detail.description || '—' }}</p>
          </div>
          <div v-if="hasOverview" class="skd-card skd-overview skd-ov-full">
            <h2 class="skd-h2">{{ tt('skill_intro') }}</h2>
            <div v-for="slot in overviewSlots" :key="'ov-' + slot.key" class="skd-ov-slot">
              <h3 class="skd-h3">{{ slot.title }}</h3>
              <p class="skd-ov-text">{{ formatOverviewText(slot.text) }}</p>
            </div>
          </div>
          <div v-if="customVars.length" class="skd-card skd-ov-full" data-block="custom-vars">
            <h2 class="skd-h2">{{ tt('skill_custom_vars') }}</h2>
            <p class="skd-hint">{{ tt('skill_custom_vars_hint') }}</p>
            <div class="skd-cv-table">
              <div class="skd-cv-head">
                <span>{{ tt('cv_col_name') }}</span>
                <span>{{ tt('cv_col_desc') }}</span>
                <span>{{ tt('cv_col_example') }}</span>
              </div>
              <div v-for="cv in customVars" :key="'cv-' + cv.name" class="skd-cv-row">
                <code class="skd-cv-name">{{ cv.name }}</code>
                <span class="skd-cv-desc">{{ cv.desc || '—' }}</span>
                <span class="skd-cv-eg">{{ cv.example || '—' }}</span>
              </div>
            </div>
          </div>
          <div class="skd-card skd-comments skd-ov-full">
            <h2 class="skd-h2">
              {{ tt('user_comments') }}<span class="skd-count">{{ skdComments.total }}</span>
            </h2>
            <div class="skd-comment-form">
              <textarea
                v-model="commentDraft"
                class="skd-textarea"
                rows="3"
                maxlength="1000"
                :placeholder="tt('comment_placeholder')"
              ></textarea>
              <div class="skd-comment-actions">
                <span class="skd-hint">{{ commentDraft.length }}/1000</span>
                <button class="skd-btn skd-btn-primary" :disabled="commentBusy" @click="submitComment">
                  {{ commentBusy ? tt('comment_submitting') : tt('comment_submit') }}
                </button>
              </div>
            </div>
            <div v-if="!skdComments.comments.length" class="skd-empty">{{ tt('comment_empty') }}</div>
            <div v-for="c in skdComments.comments" :key="'cm-' + c.id" class="skd-comment">
              <div class="skd-comment-head">
                <b>{{ c.user_name || tt('default_user') }}</b><span>{{ formatDate(c.created_at) }}</span>
              </div>
              <div class="skd-comment-body">{{ c.content }}</div>
            </div>
            <div v-if="skdComments.total > skdComments.comments.length" class="skd-more">
              <button class="skd-btn" @click="loadMoreComments">{{ tt('load_more') }}</button>
            </div>
          </div>
        </div>

        <!-- SKILL.md（个人技能可在线编辑，Issue #3976） -->
        <div v-else-if="skdTab === 'skillmd'" class="skd-panel">
          <div v-if="detail.scope === 'user'" class="skd-card skd-md-toolbar">
            <template v-if="!mdEdit.editing">
              <button class="skd-btn" @click="startEditMd(detail)">
                {{ tt2('action.edit_skill_md') }}
              </button>
            </template>
            <template v-else>
              <button class="skd-btn" @click="cancelEditMd">{{ tt2('action.cancel') }}</button>
              <button class="skd-btn skd-btn-primary" :disabled="mdEdit.busy" @click="saveSkillMd">
                {{ mdEdit.busy ? tt2('action.saving') : tt2('action.save') }}
              </button>
            </template>
          </div>
          <div v-if="mdEdit.editing" class="skd-card">
            <textarea v-model="mdEdit.content" class="skd-textarea skd-md-textarea" rows="24"></textarea>
          </div>
          <div v-else class="skd-card skd-md-layout">
            <aside v-if="skillToc.length" class="skd-toc">
              <div class="skd-toc-title">{{ tt('toc_title') }}</div>
              <a v-for="h in skillToc" :key="'toc-' + h.id" @click="jumpToHeading(h.id)">{{ h.text }}</a>
            </aside>
            <div class="skd-md-body">
              <!-- eslint-disable-next-line vue/no-v-html — 复用既有 renderSkillContent 渲染链路 -->
              <div v-html="detailHtml"></div>
            </div>
          </div>
        </div>

        <!-- 资源 -->
        <div v-else-if="skdTab === 'resources'" class="skd-panel">
          <div class="skd-card skd-actions">
            <a class="skd-btn" :href="sourceUrl" target="_blank" rel="noopener">{{ tt('view_source') }}</a>
            <a class="skd-btn" :href="issueUrl" target="_blank" rel="noopener">{{ tt('report_issue') }}</a>
            <button v-if="detail.is_obs || detail.zip_url" class="skd-btn" @click="downloadZip(detail.id)">
              {{ tt('download_skill') }}
            </button>
          </div>
          <div class="skd-card skd-filetree">
            <h2 class="skd-h2">{{ tt('file_tree') }}<span class="skd-count">{{ detail.file_count || 0 }}</span></h2>
            <div v-if="!skdFiles.length" class="skd-empty">{{ tt('no_files') }}</div>
            <div v-for="f in skdFiles" :key="'f-' + f.path" class="skd-file">
              <span class="skd-file-name">{{ f.path }}</span>
              <span class="skd-file-size">{{ formatSize(f.size) }}</span>
            </div>
          </div>
        </div>

        <!-- 相关技能 -->
        <div v-else-if="skdTab === 'related'" class="skd-panel">
          <div v-if="!skdRelated.length" class="skd-card skd-empty">{{ tt('no_related') }}</div>
          <div v-else class="skd-related-grid">
            <div v-for="r in skdRelated" :key="'rel-' + r.id" class="skd-card skd-related" @click="openDetail(r.id)">
              <div class="skd-related-name">{{ r.display_name || r.name }}</div>
              <div class="skd-related-desc">{{ r.summary || r.description || '—' }}</div>
              <div class="skd-related-meta">
                <span class="skd-chip">{{ agentMetaOf(r.agent_type).label || r.agent_type }}</span>
                <span>❤️ {{ r.like_count || 0 }}</span>
              </div>
            </div>
          </div>
        </div>

        <!-- 版本历史 -->
        <div v-else-if="skdTab === 'versions'" class="skd-panel">
          <div class="skd-card">
            <div v-if="detail.scope !== 'official'" class="skd-ver-actions">
              <button class="skd-btn" @click="askUpdate(detail)">{{ tt2('action.update_skill') }}</button>
            </div>
            <table class="skd-table">
              <thead>
                <tr><th>{{ tt('version') }}</th><th>{{ tt('published_at') }}</th><th>{{ tt('change_note') }}</th></tr>
              </thead>
              <tbody>
                <tr v-for="v in skdVersions" :key="'ver-' + v.version + '-' + v.uploaded_at">
                  <td>
                    {{ v.version }}
                    <span v-if="v.is_latest" class="skd-badge">Latest</span>
                  </td>
                  <td>{{ formatDate(v.uploaded_at) }}</td>
                  <td>{{ versionNote(v.change_note) }}</td>
                </tr>
                <tr v-if="!skdVersions.length"><td colspan="3" class="skd-empty">{{ tt('no_versions') }}</td></tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </template>

    <!-- ═══ 华为云技能包子技能列表 ═══（分支顺序：subSkill 优先于 pkg——查看子技能时 pkg 不卸载） -->
    <template v-else-if="subSkill">
      <AGBreadcrumb :items="subSkillCrumbs" />
      <div class="sk__subdet">
        <div class="cd sk__subdet-main">
          <div class="sk__subdet-h">
            <span class="sk__subdet-ic">📄</span>
            <h3>{{ subSkill.display_name || subSkill.name }}</h3>
          </div>
          <div class="sk__subdet-desc">{{ subSkill.description || '' }}</div>
          <h3 class="sk__subdet-mdtitle">SKILL.md</h3>
          <pre class="sk__subdet-pre">{{ subSkill.content || th('no_detail') }}</pre>
        </div>
        <div class="cd sk__subdet-side">
          <h3>{{ tt('info_title') }}</h3>
          <div class="srow">
            <label>{{ tt('info_name') }}</label
            ><span>{{ subSkill.name }}</span>
          </div>
          <div class="srow">
            <label>{{ tt('info_description') }}</label
            ><span class="t2">{{ subSkill.description || '—' }}</span>
          </div>
        </div>
      </div>
    </template>

    <!-- ═══ 华为云包列表（subSkill 已在上面优先处理） ═══ -->
    <template v-else-if="pkg">
      <AGBreadcrumb :items="pkgCrumbs" />
      <div class="cd sk__pkg-head">
        <div class="sk__pkg-row">
          <span class="sk__pkg-ic">📁</span>
          <div>
            <h3>{{ pkg.display_name || pkg.name }}</h3>
            <div class="sk__pkg-desc">{{ pkg.description || '' }}</div>
          </div>
          <button class="bt bt-o bt-s sk__pkg-viewmd" @click="viewPkgMd">
            {{ th('view_skill_md') }}
          </button>
        </div>
      </div>
      <div class="sk__subgrid">
        <div v-if="subLoading" class="sk__subhint">{{ th('loading_sub') }}</div>
        <div v-else-if="!subSkills.length" class="sk__subhint">{{ th('no_sub_skill') }}</div>
        <div
          v-for="sub in subSkills"
          :key="sub.name"
          class="cd sk__subcard"
          @click="openSubSkill(sub.name)"
        >
          <div class="sk__subcard-h">
            <span class="sk__subcard-ic">📄</span
            ><span class="sk__subcard-name">{{ sub.display_name || sub.name }}</span>
          </div>
          <div class="sk__subcard-sname">{{ sub.name }}</div>
          <div class="sk__subcard-desc">{{ (sub.description || '').substring(0, 200) }}</div>
        </div>
      </div>
    </template>
    <!-- ═══ 上传技能弹窗：单次一个包 · 六态（初始/已选/上传中/AI/完成/失败） ═══ -->
    <AGModal :open="showUpload" :title="tt2('upload.title')" @close="closeUpload">
      <div class="up up-modal">
        <div class="up-ctx">
          <span class="up-ctx-pill">{{ tab === 'repo' ? tt2('scope.repo') : tt2('scope.user') }}</span>
          <span class="up-ctx-dot">·</span>
          <span>{{ tt2('v2.upload.subtitle') }}</span>
        </div>

        <!-- 模板下载：醒目条，置顶 -->
        <div v-if="uploadStage !== 'done'" class="up-tpl">
          <div class="up-tpl-ic">⤓</div>
          <div class="up-tpl-tx">
            <div class="up-tpl-t1">{{ tt2('v2.upload.tplTitle') }}</div>
            <div class="up-tpl-t2">{{ tt2('v2.upload.tplDesc') }}</div>
          </div>
          <AGButton size="sm" variant="plain" @click="downloadTemplate">{{ tt2('v2.upload.tplBtn') }}</AGButton>
        </div>

        <!-- 选择文件：选中后此框消失 -->
        <div
          v-if="!uploadSelected"
          class="up-drop"
          :class="{ 'up-drop--over': dragOver }"
          @dragover.prevent="dragOver = true"
          @dragenter.prevent="dragOver = true"
          @dragleave.prevent="dragOver = false"
          @drop.prevent="onDropFile"
        >
          <div class="up-drop-ic">⬆</div>
          <div class="up-drop-t1">{{ tt2('v2.upload.dropA') }} <em>.zip</em>{{ tt2('v2.upload.dropB') }}</div>
          <div class="up-drop-t2">{{ tt2('v2.upload.dropHint') }}</div>
          <!-- 覆盖整块的透明文件框：点击走原生选择（display:none 的 input 在部分环境 click() 会被拦） -->
          <input
            ref="upFileInput"
            type="file"
            accept=".zip"
            class="up-drop-input"
            @change="onUploadFileChange"
          />
        </div>

        <!-- 文件卡 -->
        <div v-if="uploadSelected" class="up-file" :class="{ 'up-file--bad': uploadFailed }">
          <div class="up-file-fz">ZIP</div>
          <div class="up-file-main">
            <div class="up-file-fn">{{ uploadFileMeta.name }}</div>
            <div class="up-file-fm">
              {{ uploadFileMeta.sizeText }} · {{ uploadStage === 'uploading' ? tt2('v2.upload.uploading') : (uploadFailed ? tt2('v2.upload.fileBad') : tt2('v2.upload.fileReady')) }}
            </div>
          </div>
          <span v-if="!uploadFailed" class="up-file-ok">{{ tt2('v2.upload.okChip') }}</span>
          <span v-else class="up-file-bad">{{ tt2('v2.upload.badChip') }}</span>
          <button class="up-file-rm" :disabled="stageLocked" @click="resetUploadFile">{{ tt2('v2.upload.remove') }}</button>
        </div>

        <!-- 失败清单：先数量、再清单、最后支持格式 -->
        <div v-if="uploadErrors.length" class="up-err">
          <div class="up-err-h">{{ tt2('v2.upload.failTitle') }}<template v-if="uploadErrCount">{{ tt2('v2.upload.failCountPre') }}{{ uploadErrCount }}{{ tt2('v2.upload.failCountPost') }}</template></div>
          <div v-for="(line, i) in uploadErrors" :key="'ue' + i" class="up-err-line">{{ line }}</div>
          <div class="up-err-fmt">{{ tt2('v2.upload.failFmt') }}</div>
        </div>

        <template v-if="uploadSelected && uploadStage !== 'done'">
          <div class="up-divider"></div>

          <!-- 名称 + Agent 类型并排（均必填） -->
          <div class="up-grid">
            <div class="up-f">
              <label>{{ tt2('v2.upload.nameLabel') }} <span class="up-req">*</span></label>
              <input
                v-model="uploadForm.displayName"
                class="up-ipt"
                :disabled="stageLocked"
                :placeholder="tt('upload_display_name_ph')"
              />
              <span class="up-cnt">{{ displayNameLen(uploadForm.displayName) }}/{{ SKILL_DISPLAY_NAME_MAX }}</span>
            </div>
            <div class="up-f">
              <label>{{ tt2('v2.upload.agentLabel') }} <span class="up-req">*</span></label>
              <AGSelect
                v-model="uploadForm.agentType"
                :options="agentOpts"
                :placeholder="tt2('upload.select_agent')"
                :disabled="stageLocked"
              />
            </div>
          </div>

          <!-- AI 分析勾选 -->
          <label class="up-ck" :class="{ 'up-ck--off': stageLocked }">
            <input type="checkbox" v-model="uploadForm.aiAnalyze" :disabled="stageLocked" />
            <span>
              <span class="up-ck-t">{{ tt2('v2.upload.aiTitle') }}</span>
              <span class="up-ck-s">{{ tt2('v2.upload.aiDesc') }}</span>
            </span>
          </label>
        </template>

        <!-- 上传进度 -->
        <div v-if="uploadStage === 'uploading'" class="up-prog">
          <div class="up-prog-bar"><div :style="{ width: uploadPct + '%' }"></div></div>
          <span class="up-prog-t">{{ uploadPct }}%</span>
        </div>

        <!-- AI 分析中 -->
        <div v-if="uploadStage === 'ai'" class="up-ai">
          <span class="up-dots"><i></i><i></i><i></i></span>
          {{ tt2('v2.upload.aiAnalyzing') }}
        </div>

        <!-- 完成（含 AI 结果） -->
        <div v-if="uploadStage === 'done'" class="up-done">
          <div class="up-done-ic">✓</div>
          <div class="up-done-t">
            {{ aiMeta ? tt2('v2.upload.doneAiTitle') : tt2('v2.upload.doneTitle') }}
          </div>
          <div class="up-done-s">
            {{ aiMeta ? tt2('v2.upload.doneAiSub') : tt2('v2.upload.doneSub') }}
          </div>
          <div v-if="aiMeta" class="up-ai-box">
            <div class="up-ai-box-h">{{ tt2('v2.upload.aiBoxTitle') }}</div>
            <div class="up-ai-box-t">{{ aiMeta.description || aiMeta.summary }}</div>
            <div v-if="aiMeta.tags && aiMeta.tags.length" class="up-ai-tags">
              <span v-for="(t, i) in aiMeta.tags" :key="'ait' + i" class="up-tag">{{ t.name || t }}</span>
            </div>
          </div>
        </div>
      </div>
      <template #footer>
        <template v-if="uploadStage === 'done'">
          <AGButton size="sm" variant="plain" @click="closeUpload">{{ tt2('v2.upload.close') }}</AGButton>
          <AGButton size="sm" @click="goUploadedDetail">{{ aiMeta ? tt2('v2.upload.goEdit') : tt2('v2.upload.goDetail') }}</AGButton>
        </template>
        <template v-else>
          <AGButton size="sm" variant="plain" :disabled="stageLocked" @click="closeUpload">
            {{ tt2('action.cancel') }}
          </AGButton>
          <AGButton size="sm" :disabled="stageLocked || !uploadForm.file" @click="doUpload">
            {{ uploadStage === 'uploading' ? tt2('v2.upload.btnUploading') + uploadPct + '%' : (uploadStage === 'ai' ? tt2('v2.upload.btnAi') : (uploadFailed ? tt2('v2.upload.btnRetry') : tt2('action.upload'))) }}
          </AGButton>
        </template>
      </template>
    </AGModal>

    <!-- ═══ Issue #561：上传更新技能（覆盖当前内容） ═══ -->
    <AGModal
      :open="updateCtx.open"
      :title="tt2('update.title') + (updateCtx.name ? ' — ' + updateCtx.name : '')"
      @close="updateCtx.open = false"
    >
      <div class="sk__form">
        <div class="sk__fmt-hint">{{ tt2('update.tip') }}</div>
        <div class="srow sk__srow">
          <label>{{ tt('upload_tags') }}</label>
          <div class="sk__f1 sk__chip-input">
            <span v-for="(t, i) in updateCtx.tagsArr" :key="'upt' + i" class="sk__chip sk__chip--edit">
              {{ t.name }}<a class="sk__chip-x" @click="removeTag(updateCtx, i)">×</a>
            </span>
            <input
              v-if="updateCtx.tagsArr.length < SKILL_MAX_TAGS"
              v-model="updateCtx.tagDraft"
              class="sk__chip-entry"
              :placeholder="tt('upload_tags_ph')"
              @keydown="onTagKeydown($event, updateCtx)"
              @blur="commitTag(updateCtx)"
            />
          </div>
        </div>
        <div class="srow sk__srow">
          <label>{{ tt('upload_summary') }}</label>
          <div class="sk__f1 sk__summary-fld">
            <input
              v-model="updateCtx.summary"
              :maxlength="SKILL_SUMMARY_MAX"
              class="sk__f1"
              :placeholder="tt('upload_summary_ph')"
            />
            <span class="sk__counter">{{ (updateCtx.summary || '').length }}/50</span>
          </div>
        </div>
        <div class="srow sk__srow">
          <label>{{ tt('change_note') }}</label>
          <input v-model="updateCtx.changeNote" class="sk__f1" :placeholder="tt('change_note_ph')" />
        </div>
        <div class="sk__file-fld">
          <label>{{ tt2('upload.file_label') }}</label>
          <input
            type="file"
            accept=".zip"
            class="sk__file"
            @change="updateCtx.file = $event.target.files[0] || null"
          />
        </div>
        <div v-if="updateCtx.pct > 0 && !updateCtx.done" class="sk__upload-prog">
          <div class="sk__upload-txt">{{ tt2('upload.uploading') }} {{ updateCtx.pct }}%</div>
          <div class="sk__upload-bar"><div :style="{ width: updateCtx.pct + '%' }"></div></div>
        </div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="updateCtx.open = false">{{
          tt2('action.cancel')
        }}</AGButton>
        <AGButton size="sm" :disabled="updateCtx.busy" @click="doUpdate">
          {{ updateCtx.busy ? tt2('upload.uploading') : tt2('action.confirm_update') }}
        </AGButton>
      </template>
    </AGModal>

    <!-- ═══ Issue #3202：免传包编辑元信息（2026-11-22 方案一：右侧抽屉 + 分区卡片，摘要独立行、五槽逐行全宽） ═══ -->
    <AGDrawer
      :open="metaCtx.open"
      :title="tt('edit_meta') + (metaCtx.name ? ' — ' + metaCtx.name : '')"
      :subtitle="editMetaSubtitle"
      xwide
      @close="metaCtx.open = false"
    >
      <div class="me">
        <!-- 顶部：AI 指令条（W1） -->
        <div class="me-cmd">
          <div class="me-cmd-ic">✦</div>
          <input
            v-model="metaCtx.aiPrompt"
            class="me-cmd-i"
            :maxlength="aiCfg.instructionMax"
            :disabled="metaCtx.aiBusy || metaCtx.scope === 'official' || !aiReady"
            :placeholder="tt2('v2.edit.promptPh')"
            @keyup.enter="aiFillMeta('all')"
          />
          <span class="me-cmd-cnt">{{ (metaCtx.aiPrompt || '').length }}{{ aiCfg.instructionMax ? '/' + aiCfg.instructionMax : '' }}</span>
          <button
            class="me-cmd-run"
            :disabled="metaCtx.aiBusy || metaCtx.scope === 'official' || metaCtx.busy || !aiReady"
            @click="aiFillMeta('all')"
          >
            {{ metaCtx.aiBusy && metaCtx.aiTarget === 'all' ? tt2('v2.edit.regenBusy') : tt2('v2.edit.regenAll') }}
          </button>
        </div>
        <div class="me-cmd-hint">
          <span class="me-cmd-lb">{{ tt2('v2.edit.tryLabel') }}</span>
          <button
            v-for="(q, i) in AI_QUICK_PROMPTS"
            :key="'q' + i"
            class="me-q"
            :disabled="metaCtx.aiBusy || metaCtx.scope === 'official' || !aiReady"
            @click="aiFillMeta('all', tt2('v2.edit.quick' + (i + 1)))"
          >
            {{ tt2('v2.edit.quick' + (i + 1)) }}
          </button>
          <span class="me-tip">{{ tt2('v2.edit.tipPre') }}{{ aiCfg.instructionMax || '' }}{{ tt2('v2.edit.tipPost') }}</span>
        </div>

        <!-- 基本信息 -->
        <div class="me-card">
          <div class="me-hd">
            <span class="me-hd-t">{{ tt2('v2.edit.secBasic') }}</span>
            <button
              class="me-sec-ai"
              :disabled="metaCtx.aiBusy || metaCtx.scope === 'official' || !aiReady"
              @click="aiFillMeta('base')"
            >
              {{ metaCtx.aiBusy && metaCtx.aiTarget === 'base' ? tt2('v2.edit.busy') : tt2('v2.edit.secAi') }}
            </button>
          </div>
          <div class="me-row">
            <div class="me-l">{{ tt2('v2.edit.lblName') }} <em>*</em></div>
            <div class="me-r">
              <input v-model="metaCtx.displayName" class="me-i" :placeholder="tt('upload_display_name_ph')" />
              <span class="me-cnt">{{ displayNameLen(metaCtx.displayName) }}/{{ SKILL_DISPLAY_NAME_MAX }}</span>
              <div class="me-hint">{{ tt2('v2.edit.nameHint') }}</div>
            </div>
          </div>
          <div class="me-row">
            <div class="me-l">{{ tt2('v2.edit.lblAgent') }} <em>*</em></div>
            <div class="me-r">
              <AGSelect v-model="metaCtx.agentType" :options="agentOpts" />
              <div class="me-hint">{{ tt2('v2.edit.agentHint') }}</div>
            </div>
          </div>
          <div class="me-row">
            <div class="me-l">{{ tt2('v2.edit.lblSummary') }}</div>
            <div class="me-r">
              <input
                v-model="metaCtx.summary"
                class="me-i"
                :maxlength="SKILL_SUMMARY_MAX"
                :placeholder="tt('upload_summary_ph')"
              />
              <span class="me-cnt">{{ (metaCtx.summary || '').length }}/50</span>
              <div class="me-hint">{{ tt2('v2.edit.summaryHint') }}</div>
            </div>
          </div>
          <div class="me-row">
            <div class="me-l">{{ tt2('v2.edit.lblDesc') }}</div>
            <div class="me-r">
              <textarea v-model="metaCtx.description" class="me-i me-ta" rows="3"></textarea>
            </div>
          </div>
        </div>

        <!-- 分类与标签 -->
        <div class="me-card">
          <div class="me-hd">
            <span class="me-hd-t">{{ tt2('v2.edit.secGen') }}</span>
            <button
              class="me-sec-ai"
              :disabled="metaCtx.aiBusy || metaCtx.scope === 'official' || !aiReady"
              @click="aiFillMeta('tags')"
            >
              {{ metaCtx.aiBusy && metaCtx.aiTarget === 'tags' ? tt2('v2.edit.busy') : tt2('v2.edit.retag') }}
            </button>
          </div>
          <div class="me-row">
            <div class="me-l">{{ tt2('v2.edit.lblDomain') }}</div>
            <div class="me-r me-two">
              <AGSelect v-model="metaCtx.catL1" :options="l1Opts" />
              <AGSelect v-model="metaCtx.catL2" :options="metaL2Opts" />
            </div>
          </div>
          <div class="me-row">
            <div class="me-l">{{ tt2('v2.edit.lblTags') }}</div>
            <div class="me-r">
              <div class="sk__chip-input">
                <span v-for="(t, i) in metaCtx.tagsArr" :key="'mt' + i" class="sk__chip sk__chip--edit">
                  {{ t.name }}<a class="sk__chip-x" @click="removeTag(metaCtx, i)">×</a>
                </span>
                <input
                  v-if="metaCtx.tagsArr.length < SKILL_MAX_TAGS"
                  v-model="metaCtx.tagDraft"
                  class="sk__chip-entry"
                  :placeholder="tt('upload_tags_ph')"
                  @keydown="onTagKeydown($event, metaCtx)"
                  @blur="commitTag(metaCtx)"
                />
              </div>
            </div>
          </div>
        </div>

        <!-- 技能介绍五段：每段悬浮 ✦ -->
        <div class="me-card">
          <div class="me-hd">
            <span class="me-hd-t">{{ tt2('v2.edit.secIntro') }}</span>
            <button
              class="me-sec-ai"
              :disabled="metaCtx.aiBusy || metaCtx.scope === 'official' || !aiReady"
              @click="aiFillMeta('intro')"
            >
              {{ metaCtx.aiBusy && metaCtx.aiTarget === 'intro' ? tt2('v2.edit.busy') : tt2('v2.edit.rewriteIntro') }}
            </button>
          </div>
          <div v-for="slot in introSlots" :key="'is-' + slot.key" class="me-row me-row--ai">
            <div class="me-l">{{ tt2(slot.labelKey) }}</div>
            <div class="me-r">
              <textarea v-model="metaCtx.intro[slot.key]" class="me-i me-ta me-ta--intro" :rows="slot.rows"></textarea>
            </div>
            <button
              class="me-row-ai"
              :title="tt2('v2.edit.fieldAiTip')"
              :disabled="metaCtx.aiBusy || metaCtx.scope === 'official' || !aiReady"
              @click="aiFillMeta(slot.key)"
            >
              {{ metaCtx.aiBusy && metaCtx.aiTarget === slot.key ? '…' : '✦' }}
            </button>
          </div>
          <div class="me-row me-row--vars me-row--ai">
            <div class="me-l">{{ tt('edit_custom_vars') }}</div>
            <div class="me-r">
              <div v-for="(cv, ci) in metaCtx.customVars" :key="'mcv-' + ci" class="me-cv-row">
                <input v-model="cv.name" class="me-i me-cv-name" placeholder="HUAWEI_AK" maxlength="64" />
                <input v-model="cv.desc" class="me-i" :placeholder="tt('edit_custom_var_desc')" maxlength="200" />
                <input v-model="cv.example" class="me-i" :placeholder="tt('edit_custom_var_example')" maxlength="100" />
                <button class="me-cv-del" :disabled="metaCtx.scope === 'official'" @click="metaCtx.customVars.splice(ci, 1)">×</button>
              </div>
              <button class="me-add" :disabled="metaCtx.scope === 'official'" @click="metaCtx.customVars.push({ name: '', desc: '', example: '' })">
                + {{ tt('edit_custom_var_add') }}
              </button>
            </div>
            <button
              class="me-row-ai"
              :title="tt2('v2.edit.fieldAiTip')"
              :disabled="metaCtx.aiBusy || metaCtx.scope === 'official' || !aiReady"
              @click="aiFillMeta('vars')"
            >
              {{ metaCtx.aiBusy && metaCtx.aiTarget === 'vars' ? '…' : '✦' }}
            </button>
          </div>
        </div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="metaCtx.open = false">{{
          tt2('action.cancel')
        }}</AGButton>
        <AGButton size="sm" :disabled="metaCtx.busy" @click="doEditMeta">{{
          metaCtx.busy ? tt2('action.saving') : tt2('action.save')
        }}</AGButton>
      </template>
    </AGDrawer>

    <!-- ═══ 删除确认弹窗（标题带技能名插值；正文不再重复问句） ═══ -->
    <AGModal
      :open="deleteCtx.open"
      :title="tc2('skills.confirm.delete_skill', { name: deleteCtx.skill ? (deleteCtx.skill.display_name || deleteCtx.skill.name || '') : '' })"
      @close="deleteCtx.open = false"
    >
      <div class="sk__conf">
        <div class="sk__conf-ic">🗑</div>
        <h3>{{ deleteCtx.skill ? (deleteCtx.skill.display_name || deleteCtx.skill.name) : '' }}</h3>
        <div class="sk__conf-desc">{{ tt('delete_skill_tip') }}</div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="deleteCtx.open = false">{{
          tt2('action.cancel')
        }}</AGButton>
        <AGButton size="sm" variant="danger" :disabled="deleteCtx.busy" @click="confirmDelete">
          {{ deleteCtx.busy ? tt('deleting') : tt('confirm_delete') }}
        </AGButton>
      </template>
    </AGModal>

    <!-- ═══ 转换（复制）确认弹窗 ═══ -->
    <AGModal :open="convertCtx.open" :title="tt2('convert_title')" @close="convertCtx.open = false">
      <div class="sk__conf">
        <div class="sk__conf-ic sk__conf-ic--blue">🔄</div>
        <h3>
          {{ tt2('convert_name').replace('{name}', convertCtx.skill ? convertCtx.skill.name : '') }}
        </h3>
        <div class="sk__conf-desc">{{ convertDesc }}</div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="convertCtx.open = false">{{
          tt2('action.cancel')
        }}</AGButton>
        <AGButton size="sm" :disabled="convertCtx.busy" @click="confirmConvert">
          {{ convertCtx.busy ? tt2('converting') : tt2('confirm_convert') }}
        </AGButton>
      </template>
    </AGModal>

    <!-- ═══ 包 SKILL.md 查看弹窗 ═══ -->
    <AGModal :open="mdModal.open" title="📄 SKILL.md" @close="mdModal.open = false">
      <pre class="sk__md-pre">{{ mdModal.content }}</pre>
    </AGModal>
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, watch } from 'vue'
import AGButton from '@/components/ui/AGButton.vue'
import AGBreadcrumb from '@/components/ui/AGBreadcrumb.vue'
import AGModal from '@/components/ui/AGModal.vue'
import AGDrawer from '@/components/ui/AGDrawer.vue'
import AGSelect from '@/components/ui/AGSelect.vue'
import TinyLoadingTip from '@/components/ui/TinyLoadingTip.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import { pluginsEnabled } from '@/lib/features'

const G = globalThis
// Issue #3395：插件市场前端入口开关（服务端注入 window.__FEATURES__，默认开）
const showPlugins = pluginsEnabled()

// app.js 契约：renderSkillDetail(d) 入口注入完整数据对象（含 huawei-cloud 分包）
const props = defineProps({ initialDetail: { type: Object, default: null } })

// ── I18N helpers（skills.* 命名空间；规避 t(key) 返回 key 本身的陷阱）──
function tt(key, params) {
  const full = 'skills.' + key
  const v = G.I18N.t(full, params)
  let out = v && v !== full ? v : KEY_DEFAULTS[key] || key
  // 兜底串里的 {{name}} 占位符（语言包缺失时仍需渲染实参，Issue #5463）
  if (params && typeof out === 'string') {
    out = out.replace(/\{\{(\w+)\}\}/g, function (m, k) {
      return params[k] != null ? params[k] : m
    })
  }
  return out
}
function versionNote(note) {
  // 后端写语言无关 token（copied_from_repo / copied_from_user），这里按语言渲染
  if (!note) return '—'
  if (note === 'copied_from_repo') return tt('version_note_copied_from_repo')
  if (note === 'copied_from_user') return tt('version_note_copied_from_user')
  return note  // 历史自由文本（用户上传填写的说明）原样显示
}
function tt2(key) {
  const full = 'skills.' + key
  const v = G.I18N.t(full)
  return v && v !== full ? v : KEY2_DEFAULTS[key] || key
}
function tc(key) {
  const full = 'common.' + key
  const v = G.I18N.t(full)
  return v && v !== full ? v : key === 'back' ? '返回' : key
}
function tc2(key, vars) {
  const v = G.I18N.t(key, vars)
  return v && v !== key ? v : '确认删除此技能？'
}
function th(key) {
  const full = 'skills.huawei.' + key
  const v = G.I18N.t(full)
  return v && v !== full ? v : HUAWEI_DEFAULTS[key] || key
}
const KEY_DEFAULTS = {
  scenes_tab: 'Loop',
  plugins_tab: '插件',
  skills_tab: '技能',
  market_intro_scene: '是多个技能按开发流程组合的开发模式',
  market_intro_skill: '是单个 Agent 的能力包',
  all_skills: '全部技能',
  featured_skills: '精选技能',
  all_categories: '全部',
  filter_all_l1: '全部领域',
  filter_all_l2: '全部 Loop',
  upload_cat_l1: '领域',
  upload_cat_l2: 'Loop',
  upload_tags: '标签（最多 5 个，每个 ≤12 字）',
  upload_tags_ph: '输入后回车或逗号确认',
  upload_summary: '摘要（必填，≤50 字）',
  upload_summary_ph: '一句话说明用途，不要使用 → 或 -> 流程链',
  upload_display_name: '名称（必填，≤60 字）',
  upload_display_name_ph: '技能名称，可直接用于卡片与详情展示',
  display_name_required: '名称不能为空',
  display_name_too_long: '名称不能超过 60 个字符',
  edit_meta: '编辑信息',
  ai_fill_hint: 'AI 识别 SKILL.md 自动填写，仅填充空白项',
  edit_grp_base: '基本信息',
  edit_grp_class: '分类与标签',
  field_description: '概述',
  tag_limit: '标签最多 5 个',
  tag_too_long: '单个标签最多 12 个字符',
  tag_duplicate: '标签不能重复',
  tag_system_conflict: '标签不能与 Agent 类型或分类名重名',
  summary_required: '摘要不能为空',
  save: '保存',
  saving: '保存中...',
  change_note_ph: '本次更新说明（可选）',
  sort_latest: '最新',
  sort_hot: '最热',
  skill_search_placeholder: '搜索技能名称或描述',
  find_skill: '查找技能',
  loops_unit: '个 Loop',
  repos_unit: '仓库在用',
  reset_filters: '重置',
  items_count_suffix: '条',
  per_page_suffix: '/页',
  info_scenes: '所属 Loop',
  info_tags: '分类',
  info_category: '分类',
  info_version: '版本',
  info_author: '作者',
  info_function: '内容说明',
  featured_badge: '精选',
  no_tags: '标签',
  updated_at: '更新于',
  downloads: '次下载',
  orchestrated_in: '已编排进',
  scenes_unit: '个 Loop',
  skill_intro: '技能介绍',
  skill_overview: '技能概述',
  user_comments: '用户评论',
  comment_placeholder: '写下你的使用体验…',
  comment_submit: '发表评论',
  comment_submitting: '发表中...',
  comment_empty: '暂无评论，来抢沙发',
  load_more: '加载更多',
  toc_title: '章节目录',
  view_source: '查看源码',
  report_issue: '提 Issue',
  file_tree: '文件树',
  no_files: '暂无文件清单',
  no_related: '暂无相关技能',
  version: '版本号',
  published_at: '发布时间',
  change_note: '变更说明',
  no_versions: '暂无版本历史',
  ov_steps: '关键步骤链',
  ov_constraints: '约束简述',
  ov_review: '人工评审点',
  ov_review_ph: '描述该技能哪些步骤或环节需要人工介入评估评审',
  intro_edit_hint: '留空则按 SKILL.md 自动提取',
  ov_products: '产物说明',
  ov_scope: '适用范围',
  tab_overview: '概览',
  tab_skillmd: 'SKILL.md',
  tab_resources: '资源',
  tab_related: '相关技能',
  tab_versions: '版本历史',
  login_required: '请先登录后再发表评论',
  info_title: '信息',
  info_name: '名称',
  info_description: '描述',
  download_skill: '下载技能包',
  delete_skill_tip: '删除后不可恢复，技能数据将被永久移除',
  deleting: '删除中...',
  confirm_delete: '确认删除',
  // Issue #5463：技能市场「来自插件 X」来源角标（source_plugin 非空时渲染）
  from_plugin: '来自插件 {{name}}',
}
const KEY2_DEFAULTS = {
  'toast.copy_to_user_failed_unknown': '复制到个人技能失败，请稍后重试',
  'action.add_skill': '上传技能',
  'action.view': '详情',
  'action.delete': '删除',
  'action.cancel': '取消',
  'action.upload': '上传',
  'action.download_template': '下载模板',
  'empty.no_repo_selected': '请先选择仓库',
  'empty.no_repo_title': '请先选择仓库',
  'empty.no_repo_desc': '请先在仓库页面选择当前仓库，再查看技能。',
  'empty.no_skills': '暂无技能',
  'empty.no_skills_desc': '当前范围内还没有技能，上传或安装技能后会显示在这里。',
  'empty.search_title': '没有匹配的结果',
  'empty.search_desc': '当前筛选条件下没有结果，试试放宽筛选条件再搜索。',
  'empty.clear_filters': '清空筛选',
  'upload.title': '上传技能',
  'upload.type': '类型',
  'upload.repo': '仓库',
  'upload.agent_type': 'Agent 类型',
  'upload.select_agent': '请选择',
  'upload.category': '分类',
  'upload.uncategorized': '未分类',
  'upload.file_label': '技能 ZIP 包',
  'upload.format_req': 'ZIP 内含 SKILL.md',
  'upload.uploading': '上传中',
  // Issue #561：覆盖更新
  'action.update_skill': '上传更新',
  'action.edit_meta': '编辑信息',
  'action.save': '保存',
  'action.saving': '保存中...',
  'action.confirm_update': '确认覆盖更新',
  'update.title': '上传更新技能',
  'update.tip':
    '上传新 ZIP 覆盖当前技能内容，技能 ID、Loop 引用与点赞保留；ZIP 内目录名需与技能名一致',
  'toast.select_zip': '请选择技能 ZIP 文件',
  'toast.update_success': '更新成功',
  'toast.update_failed': '更新失败',
  // Issue #3976：scope 互转 / SKILL.md 在线编辑 / AI 填写
  'action.convert_to_user': '复制到个人技能',
  'action.convert_to_repo': '复制到仓库技能',
  'action.convert_to_user_desc': '复制为个人技能：源技能保留，个人技能单独一份，可继续编辑',
  'action.convert_to_repo_desc': '复制为仓库技能：源技能保留，仓库技能单独一份，可继续编辑',
  'action.edit_skill_md': '编辑 SKILL.md',
  'action.ai_fill': 'AI 填写',
  'action.ai_filling': 'AI 填写中...',
  'toast.convert_success': '复制成功',
  'toast.convert_failed': '复制失败: {{msg}}',
  'toast.skill_md_saved': 'SKILL.md 已保存（版本号不变）',
  'toast.skill_md_failed': '保存失败: {{msg}}',
  'toast.skill_md_empty': 'SKILL.md 内容不能为空',
  'toast.ai_filled': 'AI 已自动填写',
  'toast.ai_fill_failed': 'AI 填写失败: {{msg}}',
}
const HUAWEI_DEFAULTS = {
  back: '返回',
  loading_sub: '加载中...',
  no_sub_skill: '暂无子技能',
  no_detail: '无详情',
  view_skill_md: '查看 SKILL.md',
}


// ── Agent meta / 渐变（与老 _AGENT_META / _FEAT_GRADIENT 一致）──
const AGENT_META = {
  vod: { icon: '🔍', label: 'Aligner' },
  issue: { icon: '📋', label: 'Issue' },
  coding: { icon: '💻', label: 'Coding' },
  qa: { icon: '🧪', label: 'QA' },
  sre: { icon: '⚙️', label: 'SRE' },
  chat: { icon: '💬', label: 'Chat' },
  auto: { icon: '⏰', label: 'Auto' },
}
const FEAT_GRADIENT = {
  vod: { g1: '#8FA9C4', g2: '#53688A' },
  issue: { g1: '#A99C7C', g2: '#75684A' },
  coding: { g1: '#7EA48C', g2: '#4B7359' },
  qa: { g1: '#A49AC0', g2: '#72638F' },
  sre: { g1: '#C3917E', g2: '#97503D' },
  chat: { g1: '#45B8B8', g2: '#0A7A7A' },
}
const agentList = ['vod', 'issue', 'coding', 'qa', 'sre', 'chat', 'auto']
//: 技能标签上限（Issue #3202；场景市场仍为 3）
const SKILL_DISPLAY_NAME_MAX = 60
const SKILL_MAX_TAGS = 5
const SKILL_MAX_TAG_LEN = 12
const SKILL_SUMMARY_MAX = 120
// 横幅用：把 Agent 类型显示成完整叫法（Chat → Chat Agent）
function agentLabel(detail) {
  var label = (agentMeta(detail) || {}).label || ''
  if (!label) return ''
  return /agent/i.test(label) ? label : label + ' Agent'
}
// 个人技能的 created_by 是 owner uuid（不是人名），不打出来污染横幅
function creatorLabel(detail) {
  var v = String((detail && detail.created_by) || '').trim()
  if (!v) return ''
  if (/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(v)) return ''
  return v
}
function agentMeta(s) {
  return AGENT_META[s.agent_type] || {}
}
function agentMetaOf(at) {
  return AGENT_META[at] || {}
}
// 卡片分类标签配色沿用场景卡的 .scn-cat.bg-* 色板，按 Agent 类型分色
const AGENT_CAT_CLASS = {
  vod: 'bg-agent',
  issue: 'bg-blog',
  coding: 'bg-default',
  qa: 'bg-iac',
  sre: 'bg-harmony',
  chat: 'bg-skill',
  auto: 'bg-rose',
}
function agentCatClass(s) {
  return AGENT_CAT_CLASS[s && s.agent_type] || 'bg-default'
}
function gradient(s) {
  return FEAT_GRADIENT[s.agent_type] || { g1: 'var(--a-text)', g2: '#2556c2' }
}
function catPath(s) {
  var c = s && s.category
  if (!c) return ''
  var l1 = c.l1 && c.l1.name
  var l2 = c.l2 && c.l2.name
  if (l1 && l2) return l1 + ' / ' + l2
  return l1 || l2 || ''
}
function onL1Change(v) {
  activeL1.value = parseInt(v, 10) || 0
  activeL2.value = 0
  page.value = 1
  loadSkills()
}
function onL2Change(v) {
  activeL2.value = parseInt(v, 10) || 0
  page.value = 1
  loadSkills()
}
function tagClass(s) {
  return s.scope === 'official' ? 'tg-c' : s.scope === 'repo' ? 'tg-i' : 'tg-d'
}
function scopeName(scope) {
  const map = {
    official: tt('scope_official'),
    repo: tt('scope_repo'),
    user: tt('scope_user'),
  }
  return map[scope] || scope
}
function scenesArrOf(s) {
  return (s.scenes || []).map(function (sc) {
    return sc.display_name || sc.name || sc
  })
}
function sceneCount(s) {
  return s.scene_count || scenesArrOf(s).length || 0
}
function titleOf(s) {
  return (s && (s.display_name || s.name)) || ''
}
function skillSummary(s) {
  var t = ((s && s.summary) || '').trim()
  if (!t) t = ((s && s.description) || '').trim()
  return t
}
function cardLogo(s) {
  if (s && s.scope === 'official') return '/static/img/grape-logo.jpg'
  return (s && s.icon_url) || ''
}
function onLogoErr(e) {
  if (e && e.target && !e.target.dataset.fb) {
    e.target.dataset.fb = '1'
    e.target.style.display = 'none'
  }
}
function cardInitial(s) {
  var t = (s && (s.display_name || s.name)) || '?'
  return t.charAt(0).toUpperCase()
}
function cardTags(s) {
  return (s && s.tags) || []
}
function extraTags(s) {
  return Math.max(0, cardTags(s).length - 3)
}
function categoryLabel(s) {
  return (s && (s.category_name || catPath(s))) || ''
}

// ── C1/C7：标签 chips 输入（≤5 个、每个 ≤12 字、去重、禁系统标签重名）──
function systemTagNames() {
  var names = []
  Object.keys(AGENT_META).forEach(function (k) {
    names.push(k)
    if (AGENT_META[k].label) names.push(AGENT_META[k].label)
  })
  ;(categories.value || []).forEach(function (c) {
    if (c.name) names.push(c.name)
  })
  ;(catTree.value || []).forEach(function (c) {
    if (c.name) names.push(c.name)
    ;(c.children || []).forEach(function (x) {
      if (x.name) names.push(x.name)
    })
  })
  return names.map(function (n) {
    return String(n).trim().toLowerCase()
  })
}
function isSystemTag(name) {
  return systemTagNames().indexOf(String(name || '').trim().toLowerCase()) >= 0
}
function tagToast(key) {
  G.app.showToast(tt(key))
}
function addTagTo(form) {
  var draft = String((form && form.tagDraft) || '').trim()
  if (!draft) return
  form.tagDraft = ''
  draft.split(/[,，]/).forEach(function (piece) {
    var name = piece.trim()
    if (!name) return
    if (Array.from(name).length > SKILL_MAX_TAG_LEN) {
      tagToast('tag_too_long')
      return
    }
    if ((form.tagsArr || []).some(function (t) { return t.name.toLowerCase() === name.toLowerCase() })) {
      tagToast('tag_duplicate')
      return
    }
    if (isSystemTag(name)) {
      tagToast('tag_system_conflict')
      return
    }
    if (form.tagsArr.length >= SKILL_MAX_TAGS) {
      tagToast('tag_limit')
      return
    }
    form.tagsArr.push({ name: name, source: 'manual' })
  })
}
function commitTag(form) {
  addTagTo(form)
}
function onTagKeydown(e, form) {
  if (e.key === 'Enter' || e.key === ',' || e.key === '，') {
    e.preventDefault()
    addTagTo(form)
  }
}
function removeTag(form, idx) {
  form.tagsArr.splice(idx, 1)
}
// C7：从技能包 SKILL.md frontmatter description 首句预填摘要（用户可改）
function pickUploadFile() {
  if (stageLocked.value) return
  if (upFileInput.value) upFileInput.value.click()
}
// 拖拽落文件：只取第一个 .zip（单次一个包）
function onDropFile(e) {
  dragOver.value = false
  if (stageLocked.value) return
  var files = (e && e.dataTransfer && e.dataTransfer.files) || []
  var f = files[0]
  if (!f) return
  if (!/\.zip$/i.test(f.name)) {
    uploadFailed.value = true
    uploadErrors.value = [tt2('v2.toast.zipOnlyDrop') + f.name]
    uploadErrCount.value = 0
    return
  }
  uploadForm.file = f
  uploadFileMeta.name = f.name
  uploadFileMeta.sizeText = f.size >= 1024 ? (f.size / 1024).toFixed(1) + ' KB' : f.size + ' B'
  uploadFailed.value = false
  uploadErrors.value = []
  uploadErrCount.value = 0
  uploadStage.value = 'ready'
}
function onUploadFileChange(e) {
  var f = (e.target.files && e.target.files[0]) || null
  if (f && !/\.zip$/i.test(f.name)) {
    uploadForm.file = null
    uploadFailed.value = true
    uploadErrors.value = [tt2('v2.toast.zipOnlyPick') + f.name]
    uploadErrCount.value = 0
    if (upFileInput.value) upFileInput.value.value = ''
    return
  }
  uploadForm.file = f
  uploadFailed.value = false
  uploadErrors.value = []
  uploadErrCount.value = 0
  if (!f) {
    uploadStage.value = 'idle'
    uploadFileMeta.name = ''
    uploadFileMeta.sizeText = ''
    return
  }
  uploadFileMeta.name = f.name
  uploadFileMeta.sizeText = f.size >= 1024 ? (f.size / 1024).toFixed(1) + ' KB' : f.size + ' B'
  uploadStage.value = 'ready'
}
function resetUploadFile() {
  if (stageLocked.value) return
  _draftClear()
  uploadForm.file = null
  uploadFileMeta.name = ''
  uploadFileMeta.sizeText = ''
  uploadFailed.value = false
  uploadErrors.value = []
  uploadErrCount.value = 0
  uploadStage.value = 'idle'
  if (upFileInput.value) upFileInput.value.value = ''
}
function closeUpload() {
  if (stageLocked.value) return
  showUpload.value = false
  _draftClear()
}

// ── 列表状态 ──
const tab = ref('official')
const sort = ref('latest')
const qDraft = ref('')
const q = ref('')
const page = ref(1)
const pageSize = ref(12)
const total = ref(0)
const pageTotal = ref(0)
const skills = ref([])
const featured = ref([])
const agentStats = ref({})
const categories = ref([])
const catTree = ref([])
const activeL1 = ref(0)
const activeL2 = ref(0)
const l2Options = computed(function () {
  var hit = catTree.value.filter(function (c) { return c.id === activeL1.value })[0]
  return (hit && hit.children) || []
})
const l1Opts = computed(function () {
  var opts = [{ value: '0', label: tt2('upload.uncategorized') }]
  catTree.value.forEach(function (c) {
    opts.push({ value: String(c.id), label: (c.icon || '') + ' ' + c.name })
  })
  return opts
})
const activeAgent = ref(-1)
const listLoading = ref(false)
const currentRepo = ref('')
const totalPages = computed(() => Math.max(1, Math.ceil(pageTotal.value / pageSize.value)))
// 页码序列：首末固定 + 当前页前后各一页，其余折叠为省略号（与原型 pgNums / TinyVUE 一致）
const pageButtons = computed(function () {
  const pages = totalPages.value
  if (pages <= 7) {
    const all = []
    for (let i = 1; i <= pages; i++) all.push(i)
    return all
  }
  const cur = page.value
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
})

function stale() {
  return G.window._currentView !== 'skills' && G.window._currentView !== 'skills:' + tab.value
}

var catBusy = false
var catAttempted = false
function loadCategories(force) {
  // Issue #3648：去掉会话级分类缓存；但同一只读契约不得由开详情反复触发。
  // force=true 仅由显式导航（loadAll/切 tab）传入，失败后不随点击隐式重试。
  if (catBusy || (catAttempted && !force)) return
  catBusy = true
  G.API.get('/skills/categories')
    .then(function (d) {
      categories.value = d.categories || []
      catTree.value = d.tree || []
      // AI 填写契约由后端下发（instruction_max_chars / timeout_seconds），前端不写字面量
      var cfg = d.ai_fill || {}
      if (cfg.instruction_max_chars) aiCfg.instructionMax = Number(cfg.instruction_max_chars)
      if (cfg.timeout_seconds) aiCfg.timeoutMs = Number(cfg.timeout_seconds) * 1000
      catAttempted = true
      catBusy = false
    })
    .catch(function (e) {
      catAttempted = true
      catBusy = false
      console.warn('[skills] categories/ai_fill contract unavailable:', e)
    })
}
function loadAgentStats() {
  const params = ['scope=' + tab.value]
  if (currentRepo.value) params.push('repo=' + encodeURIComponent(currentRepo.value))
  G.API.get('/skills/agent-stats?' + params.join('&'))
    .then(function (d) {
      var m = {}
      ;(d.agents || []).forEach(function (a) {
        m[a.agent_type] = a.count
      })
      agentStats.value = m
      total.value = d.total || 0
    })
    .catch(function () {})
}
function loadSkills() {
  listLoading.value = true
  const params = []
  if (currentRepo.value) params.push('repo=' + encodeURIComponent(currentRepo.value))
  if (tab.value) params.push('scope=' + tab.value)
  if (sort.value) params.push('sort=' + sort.value)
  if (q.value) params.push('q=' + encodeURIComponent(q.value))
  if (activeAgent.value >= 0 && agentList[activeAgent.value])
    params.push('agent_type=' + agentList[activeAgent.value])
  if (activeL1.value) params.push('cat_l1_id=' + activeL1.value)
  if (activeL2.value) params.push('cat_l2_id=' + activeL2.value)
  params.push('page=' + page.value)
  params.push('page_size=' + pageSize.value)
  G.API.get('/skills?' + params.join('&'))
    .then(function (d) {
      if (stale()) return
      skills.value = d.skills || []
      pageTotal.value = d.total || skills.value.length
      listLoading.value = false
    })
    .catch(function (e) {
      if (stale() || (e && e.name === 'AbortError' && e.silent)) return
      skills.value = []
      pageTotal.value = 0
      listLoading.value = false
    })
}
function loadFeatured() {
  if (tab.value !== 'official') return
  G.API.get('/skills/featured')
    .then(function (d) {
      if (!stale()) featured.value = d.skills || []
    })
    .catch(function () {
      featured.value = []
    })
}
function initRepo() {
  try {
    var c = G.app.currentRepo()
    currentRepo.value = c ? c.fullName || '' : ''
  } catch (e) {
    currentRepo.value = ''
  }
}
function loadAll() {
  G.window._currentView = 'skills:' + tab.value
  initRepo()
  loadCategories(true)
  loadAgentStats()
  loadFeatured()
  loadSkills()
}

function switchTab(t) {
  tab.value = t
  page.value = 1
  activeAgent.value = -1
  loadAll()
}
function switchAgent(i) {
  activeAgent.value = activeAgent.value === i ? -1 : i
  page.value = 1
  loadSkills()
}
function resetFilters() {
  activeAgent.value = -1
  q.value = ''
  qDraft.value = ''
  page.value = 1
  loadSkills()
}
function setSort(s) {
  sort.value = s
  page.value = 1
  loadSkills()
}
const skillFilterActive = computed(function () {
  return !!(q.value.trim() || activeL1.value || activeL2.value || activeAgent.value >= 0)
})
function clearSkillFilters() {
  qDraft.value = ''
  q.value = ''
  activeL1.value = 0
  activeL2.value = 0
  activeAgent.value = -1
  page.value = 1
  loadSkills()
}
function doSearch() {
  q.value = qDraft.value
  page.value = 1
  loadSkills()
}
function goPage(p) {
  page.value = Math.min(totalPages.value, Math.max(1, p))
  loadSkills()
}
function setPageSize(v) {
  pageSize.value = parseInt(v, 10) || 12
  page.value = 1
  loadSkills()
}
// 跳页输入：非数字回落到当前页码，越界夹到首末页
function applyGoto(raw, el) {
  const n = parseInt(String(raw == null ? '' : raw).replace(/[^\d]/g, ''), 10)
  if (!isNaN(n)) {
    const target = Math.min(Math.max(1, n), totalPages.value)
    if (target !== page.value) goPage(target)
  }
  if (el) el.value = String(page.value)
}

function tagStyle(on) {
  return on
    ? 'padding:5px 12px;font-size:11px;color:var(--a);border:1px solid var(--a);background:rgba(49,104,224,0.06);cursor:pointer;border-radius:8px;transition:all .15s;white-space:nowrap;text-decoration:none'
    : 'padding:5px 12px;font-size:11px;color:var(--t2);border:1px solid var(--b);background:var(--c);cursor:pointer;border-radius:8px;transition:all .15s;white-space:nowrap;text-decoration:none'
}

// ── 点赞 ──
function onLike(s) {
  G.API.post('/skills/' + s.id + '/like', {})
    .then(function (r) {
      s.liked_by_me = !!r.liked
      s.like_count = r.like_count || 0
    })
    .catch(function () {
      G.app.showToast(
        tt('toast.like_failed') === 'toast.like_failed' ? '操作失败' : tt('toast.like_failed')
      )
    })
}

// ── 详情页 ──
const detail = ref(null)
const detailLoading = ref(false)
const skdTab = ref('overview')
const commentDraft = ref('')
const commentBusy = ref(false)
const skdComments = reactive({ comments: [], total: 0, page: 1, pageSize: 20 })
const skdFiles = computed(function () {
  return (detail.value && detail.value.files) || []
})
const skdVersions = computed(function () {
  return (detail.value && detail.value.versions) || []
})
const skdRelated = computed(function () {
  return (detail.value && detail.value.related) || []
})
const detailTags = computed(function () {
  return (detail.value && detail.value.tags) || []
})
const detailSummaryTitle = computed(function () {
  var d = detail.value
  if (!d) return ''
  var s = summaryInline(d.summary || '')
  if (!s) s = firstSentence(d.description || '')
  return naturalizeText(s)
})
const detailSummaryBody = computed(function () {
  var d = detail.value
  if (!d) return ''
  var title = detailSummaryTitle.value
  var body = sentenceClamp(firstSentence(d.description || ''), 15, 50)
  if (!body) body = sentenceClamp(d.description || '', 15, 50)
  if (!body) body = sentenceClamp(skillMdDescription(d.content || ''), 15, 50)
  if (!body) body = sentenceClamp(firstSentence(sectionText(d.content || '', ['定位'])), 15, 50)
  if (!body || body === title) return ''
  return body
})
const detailVersion = computed(function () {
  var d = detail.value
  if (!d) return '—'
  if (d.version) return d.version
  var m = stripLeadingBom(d.content || '').match(/^---[\s\S]*?^version:\s*(.+?)$/m)
  return m ? m[1].trim() : '—'
})
const scopeLabel = computed(function () {
  return scopeName((detail.value && detail.value.scope) || 'official')
})
const sceneChips = computed(function () {
  if (!detail.value) return []
  return (detail.value.scenes || []).map(function (sc) {
    if (typeof sc === 'string') return { id: '', name: sc }
    return { id: sc.id || sc.scene_id || sc.name || '', name: sc.display_name || sc.name || '' }
  })
})
const skillToc = computed(function () {
  var content = (detail.value && detail.value.content) || ''
  var out = []
  var seen = {}
  content.replace(/^##\s+(.+)$/gm, function (_m, title) {
    var id = headingId(title)
    if (seen[id]) id = id + '-' + out.length
    seen[id] = true
    out.push({ id: id, text: title.trim() })
    return _m
  })
  return out
})
const detailHtml = computed(function () {
  if (!detail.value || !detail.value.content) return ''
  var html = renderSkillContent(detail.value.content)
  var toc = skillToc.value
  var i = 0
  return html.replace(/<h2([^>]*)>([\s\S]*?)<\/h2>/g, function (m, attrs, inner) {
    var id = toc[i] ? toc[i].id : 'skd-sec-' + i
    i++
    return '<h2' + attrs + ' id="' + id + '">' + inner + '</h2>'
  })
})
const INTRO_SLOT_KEYS = ['scope', 'steps', 'products', 'constraints', 'review']
// 技能介绍分条展示：AI 生成（或存量)文本常见「分号长句串」或「\n 分行」，统一
// 归一为 1. 2. 3. 编号 + 换行；单段纯文本保持原样（不硬拆）。
function formatOverviewText(text) {
  var t = String(text || '').trim()
  if (!t) return ''
  var lines = t.split(/\n+/).map(function (s) { return s.trim() }).filter(Boolean)
  if (lines.length <= 1) {
    // 单行：按分号拆句，只有 ≥2 段才编号（适用范围等散文不受影响）
    lines = t.split(/；/).map(function (s) { return s.trim() }).filter(Boolean)
    if (lines.length <= 1) return t
  }
  return lines
    .map(function (s, i) {
      return /^[(\[]?\d+[.、)）]/.test(s) ? s : (i + 1) + '. ' + s
    })
    .join('\n')
}
const customVars = computed(function () {
  const list = (detail.value && detail.value.custom_vars) || []
  return Array.isArray(list) ? list.filter(function (x) { return x && x.name }) : []
})
const overviewSlots = computed(function () {
  var slots = extractOverview(detail.value)
  var ov = (detail.value && detail.value.intro_override) || {}
  var byKey = {}
  slots.forEach(function (s) {
    byKey[s.key] = s
  })
  // 人工改写优先：override 有值且与自动提取不同则以 override 为准；
  // review 槽位即使自动提取为空，只要 override 有值也展示
  INTRO_SLOT_KEYS.forEach(function (k) {
    var txt = String(ov[k] || '').trim()
    if (!txt) return
    if (byKey[k]) byKey[k].text = txt
    else
      byKey[k] = {
        key: k,
        title: tt('ov_' + k),
        text: txt,
      }
  })
  // 按固定顺序输出（scope → steps → products → constraints → review）
  return INTRO_SLOT_KEYS
    .map(function (k) {
      return byKey[k]
    })
    .filter(function (s) {
      return !!s && !!s.text
    })
})
const hasOverview = computed(function () {
  return overviewSlots.value.length > 0
})
const skdTabs = computed(function () {
  return [
    { key: 'overview', label: tt('tab_overview'), count: null },
    { key: 'skillmd', label: tt('tab_skillmd'), count: null },
    { key: 'resources', label: tt('tab_resources'), count: (detail.value && detail.value.file_count) || 0 },
    { key: 'related', label: tt('tab_related'), count: skdRelated.value.length },
    { key: 'versions', label: tt('tab_versions'), count: skdVersions.value.length },
  ]
})
const sourceUrl = computed(function () {
  var d = detail.value || {}
  if (d.scope === 'official') {
    // 仓库真实布局：skills/{agent_type}/{category}/{name}，与 DB skill_path 一致
    var segs = String(d.skill_path || '')
      .split('/')
      .filter(function (x) {
        return !!x
      })
    if (!segs.length) {
      if (d.agent_type) segs.push(d.agent_type)
      if (d.name) segs.push(d.name)
    }
    return (
      'https://gitcode.com/grape-dev/grape-skills/tree/main/skills/' +
      segs
        .map(function (x) {
          return encodeURIComponent(x)
        })
        .join('/')
    )
  }
  var repo = (G.app && G.app.currentRepo && G.app.currentRepo()) || null
  return repo && repo.htmlUrl ? repo.htmlUrl : 'https://gitcode.com/grape-dev/grape'
})
const issueUrl = computed(function () {
  var d = detail.value || {}
  return (
    'https://gitcode.com/grape-dev/grape/issues/new?title=' +
    encodeURIComponent('[技能] ' + (d.display_name || d.name || '') + ' 问题反馈')
  )
})
function headingId(title) {
  return 'skd-h-' + String(title || '')
    .trim()
    .toLowerCase()
    .replace(/[^\w\u4e00-\u9fa5]+/g, '-')
    .replace(/^-+|-+$/g, '')
}
function formatDate(v) {
  if (!v) return '—'
  var s = String(v).replace('T', ' ')
  return s.slice(0, 10)
}
function formatSize(n) {
  var v = Number(n) || 0
  if (v >= 1024 * 1024) return (v / (1024 * 1024)).toFixed(1) + ' MB'
  if (v >= 1024) return (v / 1024).toFixed(1) + ' KB'
  return v + ' B'
}
function findHeading(lines, names) {
  for (var rank = 0; rank < 3; rank++) {
    for (var i = 0; i < lines.length; i++) {
      var m = lines[i].match(/^(#{1,4})\s+(.+)$/)
      if (!m) continue
      var title = m[2].trim()
      for (var j = 0; j < names.length; j++) {
        var n = names[j]
        var r = title === n ? 0 : title.indexOf(n) === 0 ? 1 : title.indexOf(n) > 0 ? 2 : 99
        if (r === rank) return { index: i, level: m[1].length }
      }
    }
  }
  return null
}
function sectionText(content, names) {
  var lines = String(content || '').split(/\r?\n/)
  var head = findHeading(lines, names)
  if (!head) return ''
  var out = []
  for (var i = head.index + 1; i < lines.length; i++) {
    var m = lines[i].match(/^(#{1,4})\s+(.+)$/)
    if (m && m[1].length <= head.level) break
    out.push(lines[i])
  }
  return out.join('\n').trim()
}
var SENTENCE_END = '。！？；!?;'
var CLAUSE_PUNCT = ['，', '、', '；', '：', ',', ';', ':']
function normalizeInline(text) {
  return String(text || '')
    .replace(/\r?\n/g, ' ')
    .replace(/\s+/g, ' ')
    .replace(/^[-*+]\s+/, '')
    .replace(/^[#>\s]+/, '')
    .replace(/[`*]+/g, '')
    .trim()
}
function summaryInline(text) {
  return normalizeInline(text).trim()
}
function splitSentences(text) {
  var src = normalizeInline(text)
  var out = []
  var buf = ''
  for (var i = 0; i < src.length; i++) {
    buf += src.charAt(i)
    if (SENTENCE_END.indexOf(src.charAt(i)) >= 0) {
      if (buf.trim()) out.push(buf.trim())
      buf = ''
    }
  }
  if (buf.trim()) out.push(buf.trim())
  return out
}
function firstSentence(text) {
  var parts = splitSentences(text)
  return parts.length ? parts[0] : normalizeInline(text)
}
function cutAtPunct(text, max) {
  var s = normalizeInline(text)
  if (s.length <= max) return s
  var head = s.slice(0, max)
  var idx = -1
  for (var i = 0; i < CLAUSE_PUNCT.length; i++) {
    var p = head.lastIndexOf(CLAUSE_PUNCT[i])
    if (p > idx) idx = p
  }
  if (idx >= Math.floor(max / 2)) return head.slice(0, idx)
  return head
}
function shortenTitle(text, max) {
  var s = normalizeInline(text)
  if (s.length <= max) return s
  return cutAtPunct(s, max)
    .replace(/[，、；：,;:]+$/, '')
    .trim()
}
function sentenceClamp(text, min, max) {
  var sentences = splitSentences(text)
  if (!sentences.length) return ''
  var acc = ''
  for (var i = 0; i < sentences.length; i++) {
    var s = sentences[i]
    if (!acc) acc = s
    else if ((acc + s).length <= max) acc = acc + s
    else {
      if (acc.length < min) acc = acc + s.slice(0, Math.max(0, max - acc.length))
      break
    }
    if (acc.length >= min) break
  }
  if (!acc) return ''
  if (acc.length > max) acc = cutAtPunct(acc, max)
  acc = acc.replace(/[，、；：,;:]+$/, '').trim()
  return acc.length >= min ? acc : ''
}
function skillMdDescription(content) {
  var s = stripLeadingBom(content)
  var fm = s.match(/^---\r?\n([\s\S]*?)\r?\n---/)
  if (!fm) return ''
  var lines = fm[1].split(/\r?\n/)
  var buf = ''
  var collecting = false
  for (var i = 0; i < lines.length; i++) {
    var ln = lines[i]
    if (/^description\s*:/.test(ln)) {
      collecting = true
      buf = ln.replace(/^description\s*:\s*/, '')
      continue
    }
    if (collecting) {
      if (/^[A-Za-z0-9_-]+\s*:/.test(ln)) break
      buf += ' ' + ln
    }
  }
  return normalizeInline(buf.replace(/^[>|]\s*/, '').replace(/^['"]|['"]$/g, ''))
}
function proseLines(text) {
  var out = []
  String(text || '')
    .split(/\r?\n/)
    .forEach(function (ln) {
      var t = ln.trim()
      if (!t) return
      if (/^#{1,6}\s+/.test(t)) return
      if (/^```/.test(t)) return
      if (t.charAt(0) === '|' || /^\|?[\s:|-]+\|?$/.test(t)) return
      out.push(t)
    })
  return out.join(' ')
}
function pointText(text) {
  return normalizeInline(
    String(text || '')
      .replace(/^\|/, '')
      .replace(/\|$/, '')
      .replace(/\s*\|\s*/g, '，')
  )
}
function naturalizeText(text) {
  var s = normalizeInline(String(text || ''))
  s = s.replace(/`([^`]*)`/g, function (all, inner) {
    if (/\/|\{|\}|--|\$|>|=/.test(inner)) return ' '
    return inner
  })
  s = s.replace(/\{[^{}]*\}/g, '')
  s = s.replace(/[（(][^()（）]*[)）]/g, '')
  s = s.replace(/[A-Za-z0-9_.\-]+(?:\/[A-Za-z0-9_.\-{}]+)+/g, ' ')
  s = s.replace(/\s*\/+\s*/g, ' ')
  s = s.replace(/\$[A-Za-z_][A-Za-z0-9_]+/g, '')
  s = s.replace(/--[A-Za-z][A-Za-z0-9\-]*/g, '')
  s = s.replace(/["']/g, '')
  s = s.replace(/[✅❌⬇⬆🔴🟢]/g, '')
  s = s.replace(/[（）()]/g, '')
  s = s.replace(/(?:必须|需要)传(?=\s*(?:[，。；、]|$))/g, '')
  s = s.replace(/(?:不带|不含|无)\s*或\s*/g, '不含')
  s = s.replace(/[\u4e00-\u9fa5]\s+[\u4e00-\u9fa5]/g, function (m) {
    return m.charAt(0) + m.charAt(m.length - 1)
  })
  s = s.replace(/\s*\+\s*/g, '、')
  s = s.replace(/\s{2,}/g, ' ')
  s = s.replace(/\s+([，。；、：])/g, '$1')
  s = s.replace(/^[，、；：.\s]+/, '')
  s = s.replace(/[，、；：\s]+$/, '')
  s = s.replace(/。+$/, '。')
  return s.trim()
}
function sectionPoints(content, names, maxPoints) {
  for (var n = 0; n < names.length; n++) {
    var sec = sectionText(content, [names[n]])
    if (!sec) continue
    var points = []
    String(sec)
      .split(/\n/)
      .forEach(function (ln) {
        var m = ln.trim().match(/^(?:[-*+]|\d+[.)、])\s+(.+)$/)
        if (m) {
          var p = naturalizeText(pointText(m[1]))
          if (p.length > 80) p = cutAtPunct(p, 79) + '…'
          p = p.replace(/[。；;，]\s*$/, '')
          if (p && p.length >= 4 && points.indexOf(p) < 0) points.push(p)
        }
      })
    if (points.length) return points.slice(0, maxPoints || 2)
    var prose = naturalizeText(proseLines(sec))
    if (prose) {
      if (prose.length > 80) prose = cutAtPunct(prose, 79) + '…'
      if (prose.length >= 4) return [prose]
    }
  }
  return []
}
function sectionSentence(content, names, min, max) {
  for (var n = 0; n < names.length; n++) {
    var sec = sectionText(content, [names[n]])
    if (!sec) continue
    var points = []
    String(sec)
      .split(/\r?\n/)
      .forEach(function (ln) {
        var m = ln.trim().match(/^(?:[-*+]|\d+[.)])\s+(.+)$/)
        if (m) points.push(pointText(m[1]))
      })
    if (points.length) {
      var pointOut = sentenceClamp(points.join(' '), min, max)
      if (pointOut) return pointOut
    }
    var proseOut = sentenceClamp(proseLines(sec), min, max)
    if (proseOut) return proseOut
  }
  return ''
}
function stepLabel(text) {
  var s = normalizeInline(String(text || '').replace(/^[✅❌]\s*/, '').replace(/`[^`]*`/g, ''))
  s = s.replace(/[（(][^()（）]*[)）]/g, '')
  s = s.replace(/\s*\+\s*/g, '与')
  s = s.split(/[（(]/)[0]
  s = s.replace(/^Step\s*\d+[\s:：.-]*/i, '')
  s = s.replace(/^\d+\s+/, '')
  s = s.split(/[，。；：,;:]/)[0]
  if (s.length > 14) s = s.slice(0, 14)
  return s.trim()
}
function stepChain(content) {
  var sec = sectionText(content, ['处理流程', '流程', 'Workflow', 'Process'])
  var labels = []
  String(sec)
    .split(/\r?\n/)
    .forEach(function (ln) {
      var m = ln.trim().match(/^\d+[.)、]\s+(.+)$/)
      if (m) labels.push(stepLabel(m[1]))
    })
  if (!labels.length) {
    String(content)
      .split(/\r?\n/)
      .forEach(function (ln) {
        var m = ln.trim().match(/^#{2,4}\s+Step\s*\d+[\s:：.-]*(.+)$/i)
        if (m) labels.push(stepLabel(m[1]))
      })
  }
  if (!labels.length) {
    var arrowLine = ''
    String(sec)
      .split(/\r?\n/)
      .forEach(function (ln) {
        if (!arrowLine && /→|->/.test(ln)) arrowLine = ln
      })
    if (arrowLine) {
      labels = arrowLine
        .split(/→|->/)
        .map(function (seg) {
          return stepLabel(seg.split(/[：:]/).pop())
        })
        .filter(function (x) {
          return !!x
        })
    }
  }
  labels = labels.filter(function (x) {
    return !!x
  })
  labels = labels.slice(0, 5)
  return labels.length ? labels.join(' → ') + '。' : ''
}
function scopeSentence(d) {
  var at = agentMetaOf(d.agent_type).label || d.agent_type || ''
  var scs = sceneChips.value
    .map(function (x) {
      return x.name
    })
    .filter(function (x) {
      return !!x
    })
  if (!at && !scs.length) return ''
  var parts = []
  if (at) parts.push(at + ' Agent')
  if (scs.length) parts.push('Loop：' + scs.slice(0, 4).join('、'))
  var s = parts.join('；') + '。'
  if (s.length > 50) {
    s = cutAtPunct(s, 49).replace(/[，、；：,;:。]+$/, '') + '。'
  }
  return s
}
function extractOverview(d) {
  if (!d || !d.content) return []
  var content = d.content
  var slots = []
  var scope = scopeSentence(d)
  if (scope) slots.push({ key: 'scope', title: tt('ov_scope'), text: scope })
  var steps = stepChain(content)
  if (steps) slots.push({ key: 'steps', title: tt('ov_steps'), text: steps })
  var products = sectionPoints(content, ['任务完成流程', '输出规范', '任务完成', '产物', '交付'], 2)
  if (products.length)
    slots.push({ key: 'products', title: tt('ov_products'), text: products.join('；') + '。' })
  var constraints = sectionPoints(content, ['操作边界', '硬约束', '约束', 'Constraints'], 2)
  if (constraints.length)
    slots.push({ key: 'constraints', title: tt('ov_constraints'), text: constraints.join('；') + '。' })
  var review = sectionPoints(
    content,
    ['人工评审点', '人工评审', '需人工', '人工介入', '用户确认', '危险操作', 'Manual Review'],
    2
  )
  if (review.length)
    slots.push({ key: 'review', title: tt('ov_review'), text: review.join('；') + '。' })
  return slots
}
function setSkdTab(key) {
  skdTab.value = key
  try {
    var id = detail.value && detail.value.id
    if (id) {
      G.window.history.replaceState(
        { view: 'skill', param: String(id) },
        '',
        '#skill/' + encodeURIComponent(id) + '/' + key
      )
    }
  } catch (e) {
    /* ignore */
  }
}
function jumpToHeading(id) {
  var el = document.getElementById(id)
  if (el && el.scrollIntoView) el.scrollIntoView({ behavior: 'smooth', block: 'start' })
}
function openScene(sc) {
  if (!sc || !sc.id) return
  if (G.window.renderSceneDetail) G.window.renderSceneDetail(sc.id)
  else if (G.app && G.app.nav) G.app.nav('scene-detail', sc.id)
}
function loadDetailComments(reset) {
  var d = detail.value
  if (!d || !d.id) return
  var page = reset ? 1 : skdComments.page + 1
  G.API.get(
    '/skills/by-id/' + encodeURIComponent(d.id) + '/comments?page=' + page + '&page_size=' + skdComments.pageSize
  )
    .then(function (r) {
      var list = r.comments || []
      skdComments.comments = reset ? list : skdComments.comments.concat(list)
      skdComments.total = r.total || 0
      skdComments.page = page
    })
    .catch(function () {})
}
function loadMoreComments() {
  loadDetailComments(false)
}
function submitComment() {
  var d = detail.value
  if (!d || !d.id) return
  var u
  try {
    u = JSON.parse(G.window.localStorage.getItem('user') || 'null')
  } catch (e) {
    u = null
  }
  if (!u) {
    G.app.showToast(tt('login_required'))
    if (G.app.showLogin) G.app.showLogin()
    return
  }
  var content = (commentDraft.value || '').trim()
  if (!content) return
  commentBusy.value = true
  G.API.post('/skills/by-id/' + encodeURIComponent(d.id) + '/comments', { content: content })
    .then(function (r) {
      commentBusy.value = false
      commentDraft.value = ''
      if (r && r.comment) {
        skdComments.comments.unshift(r.comment)
        skdComments.total += 1
        if (d) d.comment_count = (d.comment_count || 0) + 1
      }
    })
    .catch(function (e) {
      commentBusy.value = false
      G.app.showToast((e && e.message) || tt('toast.comment_failed'))
    })
}
function resetDetailPanels() {
  skdTab.value = 'overview'
  commentDraft.value = ''
  skdComments.comments = []
  skdComments.total = 0
  skdComments.page = 1
}
function openDetail(id, tabKey) {
  G.window._currentView = 'skill'
  // 深链直接进详情时列表的 loadCategories 未跑，AI 契约缺失会让 ✦ 变灰；这里补拉一次
  if (!aiReady.value) loadCategories(false)
  detail.value = null
  pkg.value = null
  subSkill.value = null
  resetDetailPanels()
  mdEdit.editing = false
  mdEdit.content = ''
  mdEdit.busy = false
  detailLoading.value = true
  G.API.get('/skills/by-id/' + encodeURIComponent(id))
    .then(function (d) {
      if (G.window._currentView !== 'skill') return
      if (d.name === 'huawei-cloud') {
        // 华为云技能包 → 子技能页面
        pkg.value = d
        loadSubSkills(d.id)
      } else {
        detail.value = d
        if (tabKey) skdTab.value = tabKey
        loadDetailComments(true)
      }
      detailLoading.value = false
    })
    .catch(function (e) {
      if (G.window._currentView !== 'skill') return
      detailLoading.value = false
      G.app.showToast(
        (tc('load_failed') === 'load_failed' ? '加载失败' : tc('load_failed')) +
          ': ' +
          ((e && e.message) || '')
      )
    })
}
// renderSkillDetail 全局契约由入口 entries/skills-view.js 持有（fresh mount + initialDetail 注入），
// 组件内不覆盖——旧实例闭包在 unmount 后不会更新 DOM（批4同款坑）
function backFromDetail() {
  const from = G.window._skillDetailFrom
  if (from && from.view === 'scene-detail' && from.param) {
    G.window.renderSceneDetail && G.window.renderSceneDetail(from.param)
    try {
      G.window.history.replaceState(
        { view: 'scene-detail', param: from.param },
        '',
        '#scene-detail/' + encodeURIComponent(from.param)
      )
    } catch (e) {
      /* replaceState 在隐私模式等场景可能抛错，忽略（与老代码一致） */
    }
    return
  }
  // 其余情况一律回技能市场列表（此前误跳 scene-market）：
  // 列表筛选状态（领域/场景/Agent/搜索词/页码）是同一组件实例的 ref，未销毁，
  // loadAll() 按原状态重拉，即回到进入详情前的分类筛选页面。
  detail.value = null
  pkg.value = null
  subSkill.value = null
  G.window._currentView = 'skills:' + tab.value
  try {
    G.window.history.replaceState({ view: 'skills' }, '', '#skills')
  } catch (e) {
    /* ignore */
  }
  loadAll()
}

// ── 华为云包 ──
const pkg = ref(null)
const subSkills = ref([])
const subLoading = ref(false)
const subSkill = ref(null)
function loadSubSkills(pkgId) {
  subLoading.value = true
  subSkills.value = []
  G.API.get('/skills/' + pkgId + '/sub')
    .then(function (d) {
      subSkills.value = d.sub_skills || []
      subLoading.value = false
    })
    .catch(function () {
      subSkills.value = []
      subLoading.value = false
    })
}
function openSubSkill(subName) {
  subSkill.value = null
  G.API.get('/skills/package-sub/' + pkg.value.id + '/' + subName)
    .then(function (d) {
      if (G.window._currentView !== 'skill' && G.window._currentView !== 'skills') return
      subSkill.value = d
    })
    .catch(function (e) {
      if (e && e.name === 'AbortError' && e.silent) return
      G.app.showToast(
        (tc('load_failed') === 'load_failed' ? '加载失败' : tc('load_failed')) +
          ': ' +
          ((e && e.message) || '')
      )
    })
}
function backToPkg() {
  subSkill.value = null
}
function marketCrumb() {
  return { label: G.I18N.t('app.crumb.market'), onClick: backFromDetail }
}
const skillDetailCrumbs = computed(function () {
  const from = G.window._skillDetailFrom
  if (from && from.view === 'scene-detail' && from.param) {
    return [
      { label: G.I18N.t('app.crumb.market'), onClick: function () { G.app.nav('scene-market') } },
      { label: G.I18N.t('dashboard.scene_detail'), onClick: backFromDetail },
      { label: G.I18N.t('app.nav.skill_detail') },
    ]
  }
  return [marketCrumb(), { label: G.I18N.t('app.nav.skill_detail') }]
})
const pkgCrumbs = computed(function () {
  return [
    marketCrumb(),
    {
      label:
        (pkg.value && (pkg.value.display_name || pkg.value.name)) ||
        G.I18N.t('app.nav.skill_detail'),
    },
  ]
})
const subSkillCrumbs = computed(function () {
  const out = [marketCrumb()]
  if (pkg.value) {
    out.push({
      label: pkg.value.display_name || pkg.value.name,
      onClick: backToPkg,
    })
  }
  out.push({
    label:
      (subSkill.value && (subSkill.value.display_name || subSkill.value.name)) ||
      G.I18N.t('app.nav.sub_skill_detail'),
  })
  return out
})
const mdModal = reactive({ open: false, content: '' })
function viewPkgMd() {
  G.API.get('/skills/by-id/' + pkg.value.id)
    .then(function (d) {
      mdModal.content = d.content || ''
      mdModal.open = true
    })
    .catch(function () {})
}

// Issue #3229：剥除首部 UTF-8 BOM（U+FEFF，可连续多个），避免 ^--- frontmatter 正则失配。
// 无 BOM 时原样返回，行为不变。
function stripLeadingBom(text) {
  return String(text || '').replace(/^\uFEFF+/, '')
}

// ── YAML front matter 解析（Issue #232，与老 _parseYAMLFrontMatter 等价）──
function parseYAMLFrontMatter(text) {
  var lines = text.split(/\r?\n/)
  var entries = []
  var i = 0
  while (i < lines.length) {
    var line = lines[i]
    if (!line.trim() || line.trim().indexOf('#') === 0) {
      i++
      continue
    }
    var kvMatch = line.match(/^(\w[\w.-]*)\s*:\s*(.*)$/)
    if (!kvMatch) {
      i++
      continue
    }
    var key = kvMatch[1]
    var valPart = kvMatch[2].trim()
    var value
    if (valPart === '|' || valPart === '>' || valPart === '|-' || valPart === '>-') {
      i++
      var multiline = []
      while (i < lines.length) {
        var ml = lines[i]
        if (ml.trim() === '') {
          multiline.push('')
          i++
          continue
        }
        if (/^\s/.test(ml)) {
          multiline.push(ml.replace(/^\s{2}/, ''))
          i++
        } else break
      }
      value = multiline.join('\n').trim()
    } else if (valPart === '') {
      i++
      var listItems = []
      while (i < lines.length) {
        var li = lines[i]
        if (/^\s+-\s+/.test(li)) {
          listItems.push(li.replace(/^\s+-\s+/, '').trim())
          i++
        } else if (/^\s{2,}\w/.test(li) && !/^\s+-\s/.test(li)) {
          listItems.push(li.trim())
          i++
        } else break
      }
      value = listItems.length > 0 ? listItems.join(', ') : ''
    } else {
      value = valPart
      i++
    }
    entries.push({ key: key, value: value })
  }
  return entries
}
function escapeHtml(s) {
  return String(s || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}
function renderSkillContent(rawContent) {
  if (!rawContent) return ''
  rawContent = stripLeadingBom(rawContent)
  var fmMatch = rawContent.match(/^---\r?\n([\s\S]*?)\r?\n---\r?\n?/)
  if (!fmMatch) return G.window.renderMarkdown(rawContent)
  var entries = parseYAMLFrontMatter(fmMatch[1])
  if (entries.length === 0) return G.window.renderMarkdown(rawContent)
  var fmHtml = '<table class="fm-table"><tbody>'
  for (var i = 0; i < entries.length; i++) {
    fmHtml +=
      '<tr><th>' +
      escapeHtml(entries[i].key) +
      '</th><td>' +
      escapeHtml(entries[i].value) +
      '</td></tr>'
  }
  fmHtml += '</tbody></table>'
  var bodyText = rawContent.slice(fmMatch[0].length)
  var bodyHtml = bodyText.trim() ? G.window.renderMarkdown(bodyText) : ''
  return fmHtml + bodyHtml
}

// ── 上传 ──
const showUpload = ref(false)
const uploading = ref(false)
const uploadDone = ref(false)
const uploadPct = ref(0)
const uploadForm = reactive({
  agentType: '',
  displayName: '',
  file: null,
  // 单次上传只处理一个包；勾选后上传完成自动跑 AI 分析（复用详情页 AI 填写）
  aiAnalyze: true,
})
const uploadFileMeta = reactive({ name: '', sizeText: '' })
// 整页刷新后 File 无法还原，只回填文件名；文件名在场即视为已选上传包，文件卡与字段必须保持可见
const uploadSelected = computed(function () {
  return !!(uploadForm.file || uploadFileMeta.name)
})
// 六态：idle（未选文件）→ ready → uploading → ai → done；失败时 uploadFailed=true 回到 ready
const uploadStage = ref('idle')
const uploadFailed = ref(false)
const uploadErrors = ref([])
const uploadErrCount = ref(0)
const upFileInput = ref(null)
const dragOver = ref(false)
const aiMeta = ref(null)
const uploadedId = ref(0)
const stageLocked = computed(function () {
  return uploadStage.value === 'uploading' || uploadStage.value === 'ai'
})
const agentOpts = agentList.map(function (at) {
  return { value: at, label: (AGENT_META[at] ? AGENT_META[at].label : at) + ' Agent' }
})
function downloadTemplate() {
  // 以 blob 方式触发浏览器下载（Content-Disposition attachment）；
  // 不再 window.open 新开标签——部分环境会直接弹出 url 而不是落盘下载。
  var token = encodeURIComponent(G.window.localStorage.getItem('token') || '')
  fetch('/api/skills/template?token=' + token)
    .then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status)
      // OBS 模式回 {"url","expires_in"} 签名地址而非 zip 字节，按 json 取 url 打开；
      // local 模式回 zip 流，直接存盘。与 downloadZip 同一判定。
      var ct = r.headers.get('content-type') || ''
      if (ct.includes('application/json')) {
        return r.json().then(function (d) {
          if (d && d.url) {
            G.window.open(d.url, '_blank')
            return
          }
          throw new Error('no url')
        })
      }
      return r.blob().then(function (blob) {
        var url = URL.createObjectURL(blob)
        var a = document.createElement('a')
        a.href = url
        a.download = 'skill-template.zip'
        document.body.appendChild(a)
        a.click()
        a.remove()
        URL.revokeObjectURL(url)
      })
    })
    .catch(function () {
      G.app.showToast(tt2('toast.download_failed'))
    })
}
// Issue #3855：显示名称统一口径——去首尾空格、按 Unicode 码点计数（emoji 计 1）。
function displayNameLen(v) {
  return Array.from(String(v || '').trim()).length
}
function validateDisplayName(v) {
  var t = String(v || '').trim()
  if (!t) {
    G.app.showToast(tt('display_name_required'))
    return ''
  }
  if (displayNameLen(t) > SKILL_DISPLAY_NAME_MAX) {
    G.app.showToast(tt('display_name_too_long'))
    return ''
  }
  return t
}
function openUpload() {
  _draftClear()
  uploadForm.displayName = ''
  uploadForm.agentType = ''
  uploadForm.file = null
  uploadForm.aiAnalyze = true
  uploadFileMeta.name = ''
  uploadFileMeta.sizeText = ''
  uploadStage.value = 'idle'
  uploadFailed.value = false
  uploadErrors.value = []
  uploadErrCount.value = 0
  aiMeta.value = null
  showUpload.value = true
}
function doUpload() {
  if (stageLocked.value) return
  if (!uploadForm.file) {
    G.app.showToast(tt2('v2.toast.pickZip'))
    return
  }
  var displayName = validateDisplayName(uploadForm.displayName)
  if (!displayName) return
  if (!uploadForm.agentType) {
    G.app.showToast(tt('toast.select_agent_type'))
    return
  }
  var fd = new FormData()
  fd.append('file', uploadForm.file)
  fd.append('display_name', displayName)
  fd.append('scope', tab.value)
  fd.append('agent_type', uploadForm.agentType)
  if (tab.value === 'repo' && currentRepo.value) fd.append('repo', currentRepo.value)
  uploadFailed.value = false
  uploadErrors.value = []
  uploadErrCount.value = 0
  uploadStage.value = 'uploading'
  uploadPct.value = 0
  G.API.upload('/skills/upload', fd, function (pct) {
    uploadPct.value = pct
  })
    .then(function (r) {
      uploadPct.value = 100
      uploadedId.value = (r && (r.id || r.skill_id)) || 0
      if (uploadForm.aiAnalyze && uploadedId.value) {
        runUploadAiFill(uploadedId.value)
      } else {
        uploadStage.value = 'done'
        G.app.showToast((r && r.message) || tt2('v2.toast.uploadOk'))
        loadAll()
      }
    })
    .catch(function (e) {
      uploadStage.value = 'ready'
      uploadFailed.value = true
      uploadPct.value = 0
      var list = (e && e.errors && Array.isArray(e.errors)) ? e.errors.slice() : []
      var msg = (e && e.message) || tt('toast.upload_failed_plain')
      if (!list.length) list = [msg]
      // 后端错误行可能自带「；支持的文件格式：…」——格式清单由界面统一给，这里截掉避免重复
      uploadErrors.value = list.map(function (line) {
        var cut = String(line).split('；支持的文件格式')
        return cut[0]
      })
      // 数量：累加各行「共 N 个」；取不到时按条目数降级
      var total = 0
      uploadErrors.value.forEach(function (line) {
        var m = /共\s*(\d+)\s*个/.exec(line)
        if (m && /文件|类型|可执行/.test(line)) total += parseInt(m[1], 10)
      })
      // 非文件类错误（版本号、重名等）不报「N 个文件」
      uploadErrCount.value = total
      // 兼容旧接口：错误在 detail 内（{message, errors}）
      if (!uploadErrors.value.length && e && e.detail && e.detail.errors) {
        uploadErrors.value = e.detail.errors
      }
      G.app.showToast(msg)
    })
}
// 上传成功后：勾选了 AI 分析 → 先建议再写回（复用详情页 AI 填写 + 元信息 PATCH）
function runUploadAiFill(sid) {
  if (!aiReady.value) {
    // 契约未就绪：不发起 AI 请求，直接进入完成态（技能已入库）
    uploadStage.value = 'done'
    G.app.showToast(tt2('v2.toast.aiUnavailable'))
    loadAll()
    return
  }
  uploadStage.value = 'ai'
  G.API.post('/skills/by-id/' + encodeURIComponent(sid) + '/ai-fill', {}, aiCfg.timeoutMs)
    .then(function (meta) {
      if (!meta || (!meta.description && !meta.summary)) {
        uploadStage.value = 'done'
        G.app.showToast(tt2('v2.toast.uploadOkNoAi'))
        loadAll()
        return
      }
      var patch = {}
      if (meta.summary) patch.summary = meta.summary
      if (meta.description) patch.description = meta.description
      if (meta.intro && typeof meta.intro === 'object') patch.intro = meta.intro
      if (meta.tags && meta.tags.length) patch.tags = meta.tags
      return G.API.patch('/skills/' + encodeURIComponent(sid), patch).then(function () {
        aiMeta.value = meta
        uploadStage.value = 'done'
        G.app.showToast(tt2('v2.toast.uploadOkAi'))
        loadAll()
      })
    })
    .catch(function () {
      // AI 失败不阻断上传本身：技能已入库，提示后可在详情页重试
      uploadStage.value = 'done'
      aiMeta.value = null
      G.app.showToast(tt2('v2.toast.uploadAiFail'))
      loadAll()
    })
}
function goUploadedDetail() {
  var id = uploadedId.value
  showUpload.value = false
  _draftClear()
  if (id) openDetail(id)
  loadAll()
}

// ── 草稿保留（Issue #6916）──
// renderSkills 每次调用都会新建 SkillsView，组件内 ref 不跨实例；草稿按仓库隔离，
// 写 window.__grapeSkillsDraft（同页重挂载需保留 File 对象）与 sessionStorage
// （整页刷新后 File 无法序列化，只回填文件名/字段）。
const SKILLS_DRAFT_STORAGE_PREFIX = 'grape.skillsView.draft:'
const SKILLS_DRAFT_MEM_KEY = '__grapeSkillsDraft'
const SKILLS_DRAFT_TABS = ['official', 'repo', 'user']
const SKILLS_DRAFT_STAGES = ['idle', 'ready', 'done']
function _draftRepoKey() {
  try {
    var c = G.app && G.app.currentRepo ? G.app.currentRepo() : null
    return c && c.fullName ? c.fullName : '-'
  } catch (e) {
    return '-'
  }
}
function _draftMem() {
  var all = G.window[SKILLS_DRAFT_MEM_KEY]
  if (!all || typeof all !== 'object') {
    all = {}
    G.window[SKILLS_DRAFT_MEM_KEY] = all
  }
  var key = _draftRepoKey()
  if (!all[key] || typeof all[key] !== 'object') all[key] = {}
  return all[key]
}
function _draftRead() {
  var mem = G.window[SKILLS_DRAFT_MEM_KEY]
  var key = _draftRepoKey()
  if (mem && mem[key]) return mem[key]
  try {
    var raw = G.window.sessionStorage.getItem(SKILLS_DRAFT_STORAGE_PREFIX + key)
    if (!raw) return null
    var d = JSON.parse(raw)
    return d && typeof d === 'object' ? d : null
  } catch (e) {
    return null
  }
}
// 已完成的上传不再是"未完成的操作"，只保留页签，不恢复完成态弹窗
function _draftSnapshot() {
  // 整页刷新后 file 为 null，选中态只剩 fileName（uploadSelected），必须计入 touched，
  // 否则恢复后的 watcher 会把非空草稿当空覆盖掉
  var touched = !!(uploadSelected.value || uploadForm.displayName || uploadForm.agentType || stageLocked.value)
  var open = showUpload.value && uploadStage.value !== 'done' && touched
  return {
    tab: tab.value,
    upload: open
      ? {
          displayName: uploadForm.displayName || '',
          agentType: uploadForm.agentType || '',
          aiAnalyze: uploadForm.aiAnalyze !== false,
          stage: uploadStage.value,
          uploadedId: uploadedId.value || 0,
          fileName: (uploadForm.file && uploadForm.file.name) || uploadFileMeta.name || '',
          fileSizeText: uploadFileMeta.sizeText || '',
        }
      : null,
    // File 无法 JSON 序列化，只由内存层持有；sessionStorage 回退时保留字段与文件名
    file: open ? uploadForm.file || null : null,
  }
}
function _draftSave() {
  var snap = _draftSnapshot()
  var mem = _draftMem()
  mem.tab = snap.tab
  mem.upload = snap.upload
  mem.file = snap.file
  try {
    G.window.sessionStorage.setItem(
      SKILLS_DRAFT_STORAGE_PREFIX + _draftRepoKey(),
      JSON.stringify({ tab: snap.tab, upload: snap.upload })
    )
  } catch (e) {}
}
// 上传完成、显式关闭或重新开始时清掉本仓库草稿，避免 File 引用常驻与旧表单复活
function _draftClear() {
  var key = _draftRepoKey()
  var all = G.window[SKILLS_DRAFT_MEM_KEY]
  if (all && typeof all === 'object') delete all[key]
  try {
    G.window.sessionStorage.removeItem(SKILLS_DRAFT_STORAGE_PREFIX + key)
  } catch (e) {}
}
function _draftRestore() {
  var d = _draftRead()
  if (!d) return
  if (SKILLS_DRAFT_TABS.indexOf(d.tab) >= 0) tab.value = d.tab
  var u = d.upload
  if (!u) return
  uploadForm.displayName = u.displayName || ''
  uploadForm.agentType = u.agentType || ''
  uploadForm.aiAnalyze = u.aiAnalyze !== false
  uploadForm.file = d.file || null
  uploadFileMeta.name = u.fileName || (d.file && d.file.name) || ''
  uploadFileMeta.sizeText = u.fileSizeText || ''
  uploadedId.value = u.uploadedId || 0
  var stage = u.stage
  // 上传/分析中的请求已随原组件卸载断开，恢复成可再次操作的状态，避免按钮被永久锁死
  if (stage === 'uploading' || stage === 'ai') stage = uploadForm.file ? 'ready' : 'idle'
  if (stage === 'done' && !uploadedId.value) stage = uploadForm.file ? 'ready' : 'idle'
  uploadStage.value = SKILLS_DRAFT_STAGES.indexOf(stage) >= 0 ? stage : (uploadForm.file ? 'ready' : 'idle')
  // 只有草稿确实带着可展示的上传内容才重开弹窗，空草稿不复活
  showUpload.value = !!(uploadSelected.value || uploadForm.displayName || uploadForm.agentType)
}
watch(tab, _draftSave)
watch(showUpload, _draftSave)
watch(uploadStage, _draftSave)
watch(uploadedId, _draftSave)
watch(uploadForm, _draftSave, { deep: true })
watch(uploadFileMeta, _draftSave, { deep: true })

// ── Issue #561：上传更新技能（覆盖当前内容，ID/场景引用/点赞保留） ──
const updateCtx = reactive({
  open: false,
  id: 0,
  name: '',
  file: null,
  tagsArr: [],
  tagDraft: '',
  summary: '',
  changeNote: '',
  busy: false,
  pct: 0,
  done: false,
})
function askUpdate(s) {
  updateCtx.open = true
  updateCtx.id = s && s.id
  updateCtx.name = (s && (s.display_name || s.name)) || ''
  updateCtx.file = null
  updateCtx.tagsArr = cardTags(s).map(function (t) {
    return { name: t.name, source: t.source || 'manual' }
  })
  updateCtx.tagDraft = ''
  updateCtx.summary = (s && s.summary) || ''
  updateCtx.changeNote = ''
  updateCtx.busy = false
  updateCtx.pct = 0
  updateCtx.done = false
}
function doUpdate() {
  if (!updateCtx.file) {
    G.app.showToast(tt2('toast.select_zip'))
    return
  }
  if (!String(updateCtx.summary || '').trim()) {
    tagToast('summary_required')
    return
  }
  commitTag(updateCtx)
  const fd = new FormData()
  fd.append('file', updateCtx.file)
  fd.append('tags', JSON.stringify(updateCtx.tagsArr || []))
  fd.append('summary', updateCtx.summary || '')
  fd.append('change_note', updateCtx.changeNote || '')
  updateCtx.busy = true
  updateCtx.pct = 0
  updateCtx.done = false
  G.API.upload('/skills/by-id/' + encodeURIComponent(updateCtx.id) + '/update', fd, function (pct) {
    updateCtx.pct = pct
  })
    .then(function (r) {
      updateCtx.busy = false
      updateCtx.done = true
      updateCtx.open = false
      G.app.showToast((r && r.message) || tt2('toast.update_success'))
      loadAll()
      if (detail.value && String(detail.value.id) === String(updateCtx.id)) {
        openDetail(updateCtx.id, 'versions')
      }
    })
    .catch(function (e) {
      updateCtx.busy = false
      updateCtx.pct = 0
      let msg = (e && e.message) || tt2('toast.update_failed')
      if (e && e.errors && Array.isArray(e.errors) && e.errors.length > 0) msg = e.errors.join('；')
      G.app.showToast(msg)
    })
}

// ── C8：免传包编辑元信息（PATCH /api/skills/{id}） ──
const INTRO_SLOTS = [
  { key: 'scope', labelKey: 'v2.edit.slotScope', rows: 5 },
  { key: 'steps', labelKey: 'v2.edit.slotSteps', rows: 5 },
  { key: 'products', labelKey: 'v2.edit.slotProducts', rows: 5 },
  { key: 'constraints', labelKey: 'v2.edit.slotConstraints', rows: 5 },
  { key: 'review', labelKey: 'v2.edit.slotReview', rows: 5 },
]
// W1 指令条的快捷示例
const AI_QUICK_PROMPTS = ['语气更专业', '内容更精简', '内容更详细']
const introSlots = INTRO_SLOTS
// AI 填写契约：全部来自后端 GET /skills/categories 的 ai_fill 字段。
// 未拿到契约时 fail-closed（按钮禁用 + 提示刷新），前端不写任何兜底数值或网络余量。
const aiCfg = reactive({ instructionMax: null, timeoutMs: null })
const aiReady = computed(function () {
  return !!(aiCfg.instructionMax && aiCfg.timeoutMs)
})
const metaCtx = reactive({
  open: false,
  id: 0,
  name: '',
  scope: 'user',
  displayName: '',
  agentType: '',
  catL1: '0',
  catL2: '0',
  tagsArr: [],
  tagDraft: '',
  summary: '',
  description: '',
  intro: { scope: '', steps: '', products: '', constraints: '', review: '' },
  busy: false,
  aiBusy: false,
  aiTarget: '',
  aiPrompt: '',
})
// 抽屉头部的归属上下文：scope · 仓库 · 元信息编辑不覆盖 SKILL.md 正文
const editMetaSubtitle = computed(function () {
  var scopeLabel = metaCtx.scope === 'repo' ? tt('scope_repo') : tt('scope_user')
  var repoPart = metaCtx.scope === 'repo' && currentRepo.value ? ' · ' + currentRepo.value : ''
  return scopeLabel + repoPart
})
const metaL2Opts = computed(function () {
  var hit = catTree.value.filter(function (c) {
    return String(c.id) === String(metaCtx.catL1)
  })[0]
  var opts = [{ value: '0', label: tt2('upload.uncategorized') }]
  ;((hit && hit.children) || []).forEach(function (c) {
    opts.push({ value: String(c.id), label: (c.icon || '') + ' ' + c.name })
  })
  return opts
})
watch(
  () => metaCtx.catL1,
  function (next, prev) {
    if (next !== prev) metaCtx.catL2 = '0'
  }
)
function askEditMeta(s) {
  metaCtx.open = true
  metaCtx.id = s && s.id
  metaCtx.name = (s && (s.display_name || s.name)) || ''
  metaCtx.scope = (s && s.scope) || 'user'
  metaCtx.displayName = (s && (s.display_name || s.name)) || ''
  metaCtx.agentType = (s && s.agent_type) || ''
  metaCtx.catL1 = String((s && s.cat_l1_id) || 0)
  metaCtx.catL2 = String((s && s.cat_l2_id) || 0)
  metaCtx.tagsArr = cardTags(s).map(function (t) {
    return { name: t.name, source: t.source || 'manual' }
  })
  metaCtx.tagDraft = ''
  metaCtx.summary = (s && s.summary) || ''
  metaCtx.description = (s && s.description) || ''
  var ovSrc = (s && s.intro_override) || {}
  var intro = { scope: '', steps: '', products: '', constraints: '', review: '' }
  Object.keys(intro).forEach(function (k) {
    if (ovSrc[k]) intro[k] = String(ovSrc[k])
  })
  metaCtx.intro = intro
  metaCtx.customVars = ((s && s.custom_vars) || []).map(function (x) {
    return { name: x.name || '', desc: x.desc || '', example: x.example || '' }
  })
  metaCtx.busy = false
  metaCtx.aiBusy = false
}
// Issue #3976：AI 填写——异步识别 SKILL.md，只回填当前为空的字段，失败不清空已填内容。
function aiFillMeta(target, instruction) {
  var scope = target || 'all'
  var extra = String(instruction == null ? (scope === 'all' ? metaCtx.aiPrompt : '') : instruction || '').trim()
  if (metaCtx.scope === 'official' || metaCtx.aiBusy) return
  metaCtx.aiBusy = true
  metaCtx.aiTarget = scope
  // 前端超时完全取后端契约 timeout_seconds（无前端自造余量）；
  // glm 系模型完整产出实测 ~90s，默认契约 180s 足够，可用 env 调整
  var payload = extra ? { instruction: extra } : {}
  if (scope === 'all') payload.force = true
  // 「全部重新生成」：先清空概述/描述/五段/标签，再回填；失败时原样恢复，避免白丢内容
  var snapshot = scope === 'all' ? {
    summary: metaCtx.summary,
    description: metaCtx.description,
    intro: Object.assign({}, metaCtx.intro),
    tags: metaCtx.tagsArr.slice(),
    customVars: (metaCtx.customVars || []).map(function (x) { return Object.assign({}, x) }),
  } : null
  if (scope === 'all') {
    metaCtx.summary = ''
    metaCtx.description = ''
    Object.keys(metaCtx.intro || {}).forEach(function (k) { metaCtx.intro[k] = '' })
    metaCtx.tagsArr.length = 0
    metaCtx.customVars = []
  }
  G.API.post('/skills/by-id/' + encodeURIComponent(metaCtx.id) + '/ai-fill', payload, aiCfg.timeoutMs)
    .then(function (r) {
      metaCtx.aiBusy = false
      metaCtx.aiTarget = ''
      if (!r) return
      var intro = r.intro || {}
      // 领域/子领域也按 AI 建议回填（后端已按分类树校验，0=未选）
      // 先落领域，等二级选项按新领域渲染出来后再落子领域，否则会被空格子值冲回 0
      if (r.cat_l1_id) {
        metaCtx.catL1 = String(r.cat_l1_id)
        metaCtx.catL2 = '0'
        var pendingL2 = r.cat_l2_id ? String(r.cat_l2_id) : ''
        setTimeout(function () {
          if (pendingL2) metaCtx.catL2 = pendingL2
        }, 60)
      }
      if (r.custom_vars && (scope === 'all' || scope === 'vars')) {
        metaCtx.customVars = r.custom_vars.map(function (x) {
          return { name: x.name || '', desc: x.desc || '', example: x.example || '' }
        })
      }
      if (scope === 'all') {
        // 全部重新生成：清空过的内容整体回填（指令只影响生成口径，不改变覆盖范围）
        if (r.summary) metaCtx.summary = r.summary
        if (r.description) metaCtx.description = r.description
        Object.keys(intro).forEach(function (k) { if (intro[k]) metaCtx.intro[k] = String(intro[k]) })
        mergeAiTags(r.tags)
      } else if (scope === 'base') {
        // 本节：覆盖摘要与描述
        if (r.summary) metaCtx.summary = r.summary
        if (r.description) metaCtx.description = r.description
      } else if (scope === 'intro') {
        Object.keys(intro).forEach(function (k) {
          if (intro[k]) metaCtx.intro[k] = String(intro[k])
        })
      } else if (scope === 'tags') {
        metaCtx.tagsArr.length = 0
        mergeAiTags(r.tags)
      } else if (metaCtx.intro && Object.prototype.hasOwnProperty.call(metaCtx.intro, scope)) {
        // 单个槽位：只覆盖这一段
        if (intro[scope]) metaCtx.intro[scope] = String(intro[scope])
      }
      G.app.showToast(tt2('toast.ai_filled'))
    })
    .catch(function (e) {
      metaCtx.aiBusy = false
      metaCtx.aiTarget = ''
      if (snapshot) {
        metaCtx.summary = snapshot.summary
        metaCtx.description = snapshot.description
        Object.keys(snapshot.intro).forEach(function (k) { metaCtx.intro[k] = snapshot.intro[k] })
        metaCtx.tagsArr.length = 0
        snapshot.tags.forEach(function (t) { metaCtx.tagsArr.push(t) })
        metaCtx.customVars = snapshot.customVars || []
      }
      G.app.showToast(tt2('toast.ai_fill_failed').replace('{{msg}}', (e && e.message) || ''))
    })
}
// AI 建议标签并入（去重、受上限约束）
function mergeAiTags(tags) {
  ;(tags || []).forEach(function (t) {
    var name = String((t && t.name) || t || '').trim()
    if (!name || metaCtx.tagsArr.length >= SKILL_MAX_TAGS) return
    var exists = metaCtx.tagsArr.some(function (x) {
      return String(x.name || '').toLowerCase() === name.toLowerCase()
    })
    if (!exists) metaCtx.tagsArr.push({ name: name, source: 'manual' })
  })
}
function doEditMeta() {
  var displayName = validateDisplayName(metaCtx.displayName)
  if (!displayName) return
  if (metaCtx.scope === 'official') {
    // 官方技能仅放开显示名称编辑（其余元信息后端维持 403）。
    metaCtx.busy = true
    G.API.patch('/skills/' + encodeURIComponent(metaCtx.id), { display_name: displayName })
      .then(function (r) {
        metaCtx.busy = false
        metaCtx.open = false
        G.app.showToast((r && r.message) || tt('save'))
        loadAll()
        if (detail.value && String(detail.value.id) === String(metaCtx.id)) {
          openDetail(metaCtx.id, 'overview')
        }
      })
      .catch(function (e) {
        metaCtx.busy = false
        G.app.showToast((e && e.message) || G.I18N.t('common.save_failed'))
      })
    return
  }
  if (!String(metaCtx.summary || '').trim()) {
    tagToast('summary_required')
    return
  }
  commitTag(metaCtx)
  var l1 = parseInt(metaCtx.catL1, 10) || 0
  var l2 = parseInt(metaCtx.catL2, 10) || 0
  var payload = {
    display_name: displayName,
    agent_type: metaCtx.agentType,
    tags: (metaCtx.tagsArr || []).map(function (t) {
      return { name: t.name, source: 'manual' }
    }),
    summary: metaCtx.summary,
    description: metaCtx.description,
    cat_l1_id: l1,
    cat_l2_id: l2,
  }
  if (!l1 && !l2) payload.clear_category = true
  var introOut = {}
  Object.keys(metaCtx.intro || {}).forEach(function (k) {
    var v = String(metaCtx.intro[k] || '').trim()
    if (v) introOut[k] = v
  })
  payload.intro = introOut
  payload.custom_vars = (metaCtx.customVars || []).map(function (x) {
    return { name: String(x.name || '').trim().toUpperCase(), desc: String(x.desc || '').trim(), example: String(x.example || '').trim() }
  }).filter(function (x) { return x.name })
  metaCtx.busy = true
  G.API.patch('/skills/' + encodeURIComponent(metaCtx.id), payload)
    .then(function (r) {
      metaCtx.busy = false
      metaCtx.open = false
      G.app.showToast((r && r.message) || tt('save'))
      loadAll()
      if (detail.value && String(detail.value.id) === String(metaCtx.id)) {
        openDetail(metaCtx.id, 'overview')
      }
    })
    .catch(function (e) {
      metaCtx.busy = false
      G.app.showToast((e && e.message) || G.I18N.t('common.save_failed'))
    })
}

// ── Issue #3976：个人技能在线编辑 SKILL.md（保存不升版本） ──
const mdEdit = reactive({ editing: false, content: '', busy: false })
function startEditMd(d) {
  mdEdit.content = (d && d.content) || ''
  mdEdit.busy = false
  mdEdit.editing = true
}
function cancelEditMd() {
  mdEdit.editing = false
  mdEdit.content = ''
  mdEdit.busy = false
}
function saveSkillMd() {
  if (!detail.value) return
  if (!String(mdEdit.content || '').trim()) {
    G.app.showToast(tt2('toast.skill_md_empty'))
    return
  }
  mdEdit.busy = true
  G.API.put('/skills/by-id/' + encodeURIComponent(detail.value.id) + '/content', {
    content: mdEdit.content,
  })
    .then(function (r) {
      mdEdit.busy = false
      mdEdit.editing = false
      G.app.showToast((r && r.message) || tt2('toast.skill_md_saved'))
      openDetail(detail.value.id, 'skillmd')
    })
    .catch(function (e) {
      mdEdit.busy = false
      G.app.showToast(tt2('toast.skill_md_failed').replace('{{msg}}', (e && e.message) || ''))
    })
}

// ── 删除 ──
const deleteCtx = reactive({ open: false, skill: null, busy: false })
function askDelete(s) {
  deleteCtx.skill = s
  deleteCtx.busy = false
  deleteCtx.open = true
}
function confirmDelete() {
  if (!deleteCtx.skill) return
  deleteCtx.busy = true
  G.API.del('/skills/by-id/' + encodeURIComponent(deleteCtx.skill.id))
    .then(function (r) {
      deleteCtx.open = false
      G.app.showToast(r.message || tt('toast.deleted'))
      loadAll()
    })
    .catch(function (e) {
      deleteCtx.busy = false
      G.app.showToast(tt2('toast.delete_failed').replace('{{msg}}', (e && e.message) || ''))
    })
}

// ── Issue #3976：原地互转 scope（user ↔ repo，保留 id/历史版本/场景引用） ──
const convertCtx = reactive({ open: false, skill: null, targetScope: 'user', busy: false })
const convertDesc = computed(function () {
  if (!convertCtx.skill) return ''
  if (convertCtx.targetScope === 'user') {
    return tt2('action.convert_to_user_desc')
  }
  return tt2('action.convert_to_repo_desc')
})
function askScopeConvert(s) {
  if (!s || s.scope === 'official') return
  convertCtx.skill = s
  convertCtx.targetScope = s.scope === 'repo' ? 'user' : 'repo'
  convertCtx.busy = false
  convertCtx.open = true
}
function confirmConvert() {
  if (!convertCtx.skill) return
  const target = convertCtx.targetScope
  if (target === 'repo' && !currentRepo.value) {
    G.app.showToast(tt2('toast.select_repo_first'))
    return
  }
  convertCtx.busy = true
  const _id = encodeURIComponent(convertCtx.skill.id)
  // 复制而非转移：两条方向都保留源技能（同名目标已存在时后端幂等返回既有技能）
  const _url = target === 'repo' ? '/skills/by-id/' + _id + '/copy-to-repo'
                                : '/skills/by-id/' + _id + '/copy-to-user'
  const _body = target === 'repo' ? { repo: currentRepo.value } : {}
  G.API.post(_url, _body)
    .then(function (r) {
      convertCtx.open = false
      // 复制到个人技能：后端只给 message_key + 参数，文案按当前语言渲染（QA D1）
      if (target !== 'repo' && r && r.message_key) {
        G.app.showToast(G.I18N.t(r.message_key, r.message_params || {}) || r.message || '')
      } else {
        G.app.showToast((r && r.message) || tt2('toast.convert_success'))
      }
      loadAll()
      if (detail.value && String(detail.value.id) === String(convertCtx.skill.id)) {
        openDetail(convertCtx.skill.id, skdTab.value)
      }
    })
    .catch(function (e) {
      convertCtx.busy = false
      // 只弹一次：后端把 {message_key, message_params} 放在 HTTP detail 里，
      // api.js 的错误包装只把它挂到 e.detail（顶层 e.message 是英文原文）——
      // 读 e.message_key 会恒不命中（CS1-17 死代码），口径同 SettingsView._errText。
      const _det = (e && (e.detail || {})) || {}
      if (target !== 'repo' && _det.message_key) {
        const _text = G.I18N.t(_det.message_key, _det.message_params || {}, '')
        G.app.showToast(_text || tt2('toast.copy_to_user_failed_unknown'))
      } else if (target !== 'repo') {
        G.app.showToast(tt2('toast.copy_to_user_failed_unknown'))
      } else {
        G.app.showToast(tt2('toast.convert_failed').replace('{{msg}}', (e && e.message) || ''))
      }
    })
}

// ── 下载技能包 ──
function downloadZip(id) {
  G.API.getRaw('/skills/by-id/' + encodeURIComponent(id) + '/download')
    .then(function (r) {
      if (!r.ok) throw new Error('HTTP ' + r.status)
      var ct = r.headers.get('content-type') || ''
      if (ct.includes('application/json')) {
        return r.json().then(function (d) {
          if (d && d.url) {
            G.window.open(d.url, '_blank')
            return
          }
          throw new Error('no url')
        })
      }
      return r.blob().then(function (b) {
        var a = document.createElement('a')
        a.href = URL.createObjectURL(b)
        a.download = 'skill-' + id + '.zip'
        document.body.appendChild(a)
        a.click()
        a.remove()
        setTimeout(function () {
          URL.revokeObjectURL(a.href)
        }, 5000)
      })
    })
    .catch(function (e) {
      if (e && e.name === 'AbortError' && e.silent) return
      G.app.showToast(tt('toast.download_failed'))
    })
}

onMounted(function () {
  // renderSkillDetail 入口：mount 即持详情数据（含 huawei-cloud 分包）
  if (props.initialDetail) {
    G.window._currentView = 'skill'
    // 深链/服务端直出详情不会走 loadAll，AI 契约要在这里补
    if (!aiReady.value) loadCategories(false)
    if (props.initialDetail.name === 'huawei-cloud') {
      pkg.value = props.initialDetail
      loadSubSkills(props.initialDetail.id)
    } else {
      detail.value = props.initialDetail
      var m = (G.window.location.hash || '').match(/^#skill\/[^/]+\/([a-z]+)/)
      if (m) skdTab.value = m[1]
      loadDetailComments(true)
    }
    return
  }
  // 场景详情跳转过来带的预填搜索词（老 _skillMarketSearchInit 契约）
  if (G.window._skillMarketSearchInit) {
    q.value = G.window._skillMarketSearchInit
    qDraft.value = G.window._skillMarketSearchInit
    G.window._skillMarketSearchInit = null
  }
  // Issue #6916：回填草稿（页签与上传表单）后再取数，避免默认 official / 空表单覆盖草稿
  _draftRestore()
  loadAll()
})
</script>

<style scoped>
.sk {
  min-height: 100%;
}
.sk__top {
  margin-bottom: 16px;
}
.sk__seg {
  margin-top: 0;
}
.sk__subtab {
  text-align: left;
  margin-bottom: 16px;
}
.sk__norepo {
  padding: 12px;
}
.sk__empty {
  padding: 20px;
  text-align: center;
}
/* 分页器（TinyVUE Pager 外观，与原型 .tiny-pager 一致） */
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
.sk__featcount {
  margin-top: auto;
  padding-top: 8px;
}
.sk__catpath {
  font-size: 10px;
  color: var(--t3);
  margin-bottom: 4px;
}
.sk__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-bottom: 6px;
}
.sk__chip {
  font-size: 10px;
  line-height: 1.3;
  padding: 2px 7px;
  border-radius: 8px;
  background: var(--bg);
  border: 1px solid var(--b);
  color: var(--t2);
}
.sk__chip-more {
  font-weight: 600;
}
.sk__cat-tag {
  font-size: 10px;
  background: rgba(49, 104, 224, 0.08);
  color: var(--a);
  flex-shrink: 0;
}
.sk__feat-tag {
  font-size: 10px;
  background: rgba(212, 156, 15, 0.12);
  color: var(--y);
}

/* D2 主题令牌（QA 审查）：压在 accent 渐变上的前景白/白玻璃与主题无关
   （两主题下渐变同底色，恒定前景）；官方徽标 / 编辑 chip 走 --y、--a 琥珀/主色族
   令牌 + color-mix，深色主题随 tokens.css 的 data-theme 重定义自动适配。 */
.sk {
  --sk-on-accent: #fff;
  --sk-glass-16: rgba(255, 255, 255, 0.16);
  --sk-glass-20: rgba(255, 255, 255, 0.2);
  --sk-glass-30: rgba(255, 255, 255, 0.3);
}

/* Issue #3202：卡片布局/标签分层（C2–C6） */
.sk .rc {
  transition: transform 0.2s ease, box-shadow 0.2s ease, border-color 0.2s ease;
}
.sk .rc:hover {
  transform: translateY(-2px);
}
.sk__title-wrap {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex: 1;
  overflow: hidden;
}
.sk .rc .rh .sk__title-wrap .rn {
  flex: 0 1 auto;
  min-width: 0;
}
/* 卡片 logo + LobeHub 字号口径（C2 卡片升级） */
.sk__card-logo {
  width: 34px;
  height: 34px;
  flex-shrink: 0;
  border-radius: 8px;
  overflow: hidden;
  border: 1px solid var(--b);
  background: var(--c);
  margin-right: 2px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
}
.sk__card-logo-img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.sk__card-logo--init {
  font-size: 16px;
  font-weight: 700;
  color: var(--sk-on-accent);
  background: linear-gradient(145deg, var(--a), var(--pu));
}
.rc .rn,
.feat-name {
  font-size: 14px;
  font-weight: 600;
}
.rc .rd.sk__summary,
.feat-desc.sk__summary {
  font-size: 13px;
}
.sk__chip {
  font-size: 11px;
}
.sk__usage {
  font-size: 11px;
  color: var(--t3);
  white-space: nowrap;
  margin-left: auto;
}
.sk__official {
  flex-shrink: 0;
  font-size: 10px;
  font-weight: 600;
  line-height: 1.4;
  padding: 1px 7px;
  border-radius: 999px;
  color: var(--y);
  background: color-mix(in srgb, var(--y) 12%, transparent);
  border: 1px solid color-mix(in srgb, var(--y) 35%, transparent);
  white-space: nowrap;
}
.sk__agent-chip {
  margin-left: auto;
  flex-shrink: 0;
  font-size: 10px;
  padding: 2px 8px;
  border-radius: 999px;
  white-space: nowrap;
}
.sk .rc .rd.sk__summary {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 3;
  overflow: hidden;
  line-height: 1.5;
  min-height: calc(1.5em * 3);
  margin-bottom: 6px;
}
.sk__meta-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin: 6px 0;
  min-height: 20px;
}
/* Issue #5463：插件来源角标（仅 source_plugin 非空时渲染） */
.sk__plugin-badge {
  align-self: flex-start;
  margin: 6px 0 0;
  font-size: 10px;
  line-height: 1.4;
  padding: 2px 7px;
  border-radius: 8px;
  background: var(--wb-hover, var(--bg));
  border: 1px solid var(--wb-line, var(--b));
  color: var(--wb-muted, var(--t2));
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sk__user-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  min-width: 0;
}
.sk__chip-input {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  padding: 6px 8px;
  border: 1px solid var(--b);
  border-radius: 6px;
  background: var(--bg);
  min-height: 34px;
}
.sk__chip-entry {
  flex: 1;
  min-width: 120px;
  border: none;
  background: transparent;
  outline: none;
  font-size: 12px;
  color: var(--t);
}
.sk__chip--edit {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  background: color-mix(in srgb, var(--a) 10%, transparent);
  border: none;
  color: var(--a);
}
.sk__chip-x {
  cursor: pointer;
  font-size: 12px;
  line-height: 1;
  color: var(--a);
  opacity: 0.7;
}
.sk__chip-x:hover {
  opacity: 1;
}
.sk__summary-fld {
  display: flex;
  align-items: center;
  gap: 8px;
}
.sk__counter {
  flex-shrink: 0;
  min-width: 36px;
  text-align: right;
  font-size: 10px;
  color: var(--t3);
}
.sk__textarea {
  width: 100%;
  padding: 7px 10px;
  border: 1px solid var(--b);
  border-radius: 6px;
  font-size: 12px;
  background: var(--bg);
  outline: none;
  color: var(--t);
  font-family: inherit;
  resize: vertical;
}
.sk__textarea:focus {
  border-color: var(--a);
}
/* ── 编辑信息抽屉（2026-11-22 方案一）：分区卡片 + label 上置 ── */
.sk__meta-form {
  gap: 14px;
}
/* 抽屉内控件加大一档（2026-11-22 用户拍板：摘要单独一行、五槽逐行全宽、框加大） */
.sk__meta-form .sk__textarea {
  padding: 10px 12px;
  font-size: 13px;
  line-height: 1.6;
  border-radius: 8px;
}
.sk__meta-form .sk__textarea--sm {
  min-height: 74px;
}
.sk__meta-form .sk__summary-fld input {
  height: 40px;
  padding: 0 12px;
  font-size: 13px;
  border: 1px solid var(--b);
  border-radius: 8px;
  background: var(--bg);
  outline: none;
  flex: 1;
  color: var(--t);
}
.sk__meta-form .sk__summary-fld input:focus {
  border-color: var(--a);
}
.sk__meta-form .sk__chip-input {
  min-height: 40px;
  padding: 7px 10px;
  border-radius: 8px;
}
.sk__meta-form .sk__fld > label {
  font-size: 12px;
  color: var(--t2);
  font-weight: 600;
}
/* scoped 样式打不进子组件内部 select：必须 :deep() 穿透（AGSelect 内部原生 select） */
.sk__meta-form :deep(.a-select select) {
  min-height: 40px;
  font-size: 13px;
  border-radius: 8px;
}
.sk__grp {
  display: flex;
  flex-direction: column;
  gap: 10px;
  border: 1px solid var(--hairline, var(--b));
  border-radius: 12px;
  padding: 14px 16px;
  background: var(--bg);
}
.sk__grp + .sk__grp {
  padding-top: 14px;
  border-top: 1px solid var(--b);
}
.sk__grp-title {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-size: 12px;
  font-weight: 600;
  color: var(--t2);
}
.sk__grp-hint {
  margin-left: auto;
  font-size: 10px;
  font-weight: 400;
  color: var(--t3);
}
.sk__grp-2col {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px 12px;
}
.sk__fld {
  display: flex;
  flex-direction: column;
  gap: 4px;
  min-width: 0;
}
.sk__fld > label {
  font-size: 11px;
  color: var(--t2);
}
.sk__fld .sk__summary-fld {
  flex: 1;
}
.sk__textarea--sm {
  font-size: 12px;
  line-height: 1.5;
  min-height: 44px;
}
.sk__title-row {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  min-width: 0;
}
.feat-card .feat-name {
  display: block;
  flex: 0 1 auto;
  min-width: 0;
  max-width: 100%;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
  font-size: 15px;
  line-height: 1.35;
}
.feat-card .feat-desc {
  display: -webkit-box;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 3;
  overflow: hidden;
  line-height: 1.5;
  margin-top: 6px;
}
.sk__agent-chip--feat {
  font-size: 10px;
  margin-left: 0;
}
.sk__meta-row--feat {
  align-self: stretch;
  margin-top: 8px;
}
.sk__chip--feat {
  background: var(--sk-glass-16);
  border-color: var(--sk-glass-30);
  color: var(--sk-on-accent);
}
.sk__cat-tag--feat {
  background: var(--sk-glass-20);
  color: var(--sk-on-accent);
}
.sk__scenes {
  color: var(--a);
}
.sk__like {
  cursor: pointer;
}
.sk__del-btn {
  color: var(--r);
  border-color: var(--r);
}

/* 华为云包 & 子技能 */
.sk__back-btn {
  margin-bottom: 12px;
}
.sk__pkg-head {
  padding: 16px 20px;
  margin-bottom: 14px;
}
.sk__pkg-row {
  display: flex;
  align-items: center;
  gap: 10px;
}
.sk__pkg-ic {
  font-size: 28px;
}
.sk__pkg-row h3 {
  font-size: 16px;
  font-weight: 600;
}
.sk__pkg-desc {
  font-size: 12px;
  color: var(--t2);
  margin-top: 4px;
}
.sk__pkg-viewmd {
  margin-left: auto;
}
.sk__subgrid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: 12px;
}
.sk__subhint {
  padding: 20px;
  text-align: center;
  color: var(--t3);
  grid-column: 1 / -1;
}
.sk__subcard {
  padding: 14px;
  cursor: pointer;
}
.sk__subcard-h {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 4px;
}
.sk__subcard-ic {
  font-size: 16px;
}
.sk__subcard-name {
  font-size: 13px;
  font-weight: 600;
}
.sk__subcard-sname {
  font-size: 10px;
  color: var(--t3);
  margin-bottom: 6px;
}
.sk__subcard-desc {
  font-size: 11px;
  color: var(--t2);
  line-height: 1.5;
  flex: 1;
}
.sk__subdet {
  display: grid;
  grid-template-columns: 1fr 300px;
  gap: 14px;
  min-height: 500px;
}
.sk__subdet-main {
  padding: 16px 20px;
  overflow-y: auto;
}
.sk__subdet-h {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 12px;
}
.sk__subdet-ic {
  font-size: 22px;
}
.sk__subdet-h h3 {
  font-size: 15px;
  font-weight: 600;
}
.sk__subdet-desc {
  font-size: 12px;
  color: var(--t2);
  margin-bottom: 14px;
  line-height: 1.5;
}
.sk__subdet-mdtitle {
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 6px;
}
.sk__subdet-pre {
  background: var(--bg);
  padding: 14px;
  border-radius: var(--rd);
  font-size: 11px;
  font-family: monospace;
  line-height: 1.6;
  overflow-x: auto;
  white-space: pre-wrap;
}
.sk__subdet-side {
  padding: 16px 20px;
  font-size: 12px;
}
.sk__subdet-side h3 {
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 10px;
}

/* 弹窗内部 */
.sk__form {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.sk__srow {
  margin-bottom: 0;
}
.sk__f1 {
  flex: 1;
  min-width: 0;
}
.sk__file-fld {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 4px;
}
.sk__file-fld > label {
  font-size: 11px;
  color: var(--t2);
}
.sk__file {
  font-size: 12px;
}
.sk__fmt-hint {
  font-size: 11px;
  color: var(--t2);
  margin-bottom: 4px;
}
.sk__tpl-link {
  color: var(--a);
  cursor: pointer;
}
.sk__upload-prog {
  margin-bottom: 6px;
}
.sk__upload-txt {
  font-size: 11px;
  color: var(--t2);
  margin-bottom: 4px;
}
.sk__upload-bar {
  background: var(--bg);
  border-radius: 8px;
  height: 8px;
  overflow: hidden;
}
.sk__upload-bar > div {
  background: var(--a);
  height: 100%;
  transition: width 0.2s;
}
.sk__conf {
  text-align: center;
}
.sk__conf-ic {
  width: 48px;
  height: 48px;
  border-radius: 50%;
  background: var(--c-danger-soft, rgba(255, 59, 48, 0.1));
  display: flex;
  align-items: center;
  justify-content: center;
  margin: 0 auto 12px;
  font-size: 22px;
}
.sk__conf-ic--blue {
  background: var(--c-accent-soft, rgba(0, 113, 227, 0.1));
}
.sk__conf h3 {
  font-size: 16px;
  font-weight: 600;
  margin-bottom: 6px;
}
.sk__conf-desc {
  font-size: 12px;
  color: var(--t3);
}
.sk__md-pre {
  max-height: 70vh;
  overflow-y: auto;
  font-family: monospace;
  font-size: 13px;
  line-height: 1.7;
  white-space: pre-wrap;
}

/* ===== Issue #3168 技能详情页（skd-* 隔离，D12 规范） ===== */
.skd-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.skd-card {
  background: var(--c);
  border: 1px solid var(--hairline);
  border-radius: var(--r2);
  box-shadow: var(--sh);
  padding: 20px;
}
@media (max-width: 760px) {
  .skd-card {
    padding: 16px;
  }
}
.skd-back {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: none;
  background: transparent;
  color: var(--t2);
  font-size: 12.5px;
  padding: 2px 4px;
  margin-bottom: 10px;
  cursor: pointer;
}
.skd-back:hover {
  color: var(--t);
}
.skd-head {
  display: flex;
  align-items: flex-start;
  gap: 16px;
}
.skd-ico {
  width: 52px;
  height: 52px;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 24px;
  color: var(--sk-on-accent);
  border-radius: var(--rd);
  background: linear-gradient(145deg, var(--fg1, var(--a)), var(--fg2, var(--a-text)));
}
.skd-head-main {
  flex: 1;
  min-width: 0;
}
.skd-name-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.skd-name {
  margin: 0;
  font-size: 20px;
  line-height: 1.3;
}
.skd-badge {
  display: inline-flex;
  align-items: center;
  border-radius: 999px;
  background: var(--chip-bg);
  color: var(--t2);
  padding: 2px 10px;
  font-size: 11px;
  margin-left: 4px;
}
.skd-tags {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
  margin: 8px 0;
}
.skd-chip {
  display: inline-flex;
  align-items: center;
  border-radius: 999px;
  background: var(--chip-bg);
  color: var(--t2);
  padding: 3px 10px;
  font-size: 12px;
}
.skd-chip-link {
  color: var(--a);
  cursor: pointer;
}
.skd-meta {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
  font-size: 12px;
  color: var(--t3);
  margin-top: 8px;
}
.skd-contributor {
  color: var(--t2);
}
.skd-head-actions {
  display: flex;
  gap: 8px;
  flex-shrink: 0;
}
.skd-btn {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 1px solid var(--hairline);
  background: var(--c);
  color: var(--t);
  border-radius: 10px;
  padding: 6px 14px;
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  text-decoration: none;
}
.skd-btn:hover {
  background: var(--hover-row);
  border-color: color-mix(in srgb, var(--t) 16%, var(--hairline));
}
.skd-btn:disabled {
  opacity: 0.6;
  cursor: default;
}
.skd-btn-primary {
  background: var(--t);
  border-color: var(--t);
  color: var(--c);
}
.skd-btn-primary:hover {
  background: color-mix(in srgb, var(--t) 82%, var(--c));
  border-color: color-mix(in srgb, var(--t) 82%, var(--c));
  color: var(--c);
}
.skd-tabs {
  position: sticky;
  top: 0;
  z-index: 5;
  display: flex;
  gap: 4px;
  overflow-x: auto;
  background: var(--c);
  border: 1px solid var(--hairline);
  border-radius: var(--r2);
  box-shadow: var(--sh);
  padding: 0 8px;
}
.skd-tab {
  border: 0;
  background: transparent;
  padding: 12px 16px;
  font-size: 13px;
  color: var(--t2);
  border-bottom: 2px solid transparent;
  cursor: pointer;
  white-space: nowrap;
}
.skd-tab.on {
  color: var(--a);
  border-bottom-color: var(--a);
  font-weight: 600;
}
.skd-count {
  margin-left: 6px;
  font-size: 11px;
  color: var(--t3);
}
.skd-panel {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.skd-h2 {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 0 0 12px;
  font-size: 15px;
}
.skd-h3 {
  margin: 0 0 6px;
  font-size: 13px;
  color: var(--t2);
}
.skd-head-summary {
  margin: 4px 0 10px;
  font-size: 13px;
  line-height: 1.5;
  color: var(--t2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.skd-summary-title {
  margin: 0;
  font-size: 17px;
  font-weight: 600;
  line-height: 1.5;
  color: var(--t);
}
.skd-summary-body {
  margin: 8px 0 0;
  font-size: 13px;
  line-height: 1.6;
  color: var(--t2);
}
.skd-metatable .skd-row {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  padding: 10px 0;
  border-bottom: 1px solid var(--hairline);
  font-size: 13px;
}
.skd-metatable .skd-row:last-child {
  border-bottom: 0;
  padding-bottom: 0;
}
.skd-metatable .skd-row > span {
  width: 76px;
  flex-shrink: 0;
  color: var(--t3);
  font-size: 12px;
}
.skd-scene-chips {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.skd-ov-slot {
  padding: 12px 0;
  border-bottom: 1px solid var(--hairline);
}
.skd-ov-slot:last-child {
  border-bottom: 0;
  padding-bottom: 0;
}
.skd-ov-text {
  margin: 0;
  white-space: pre-line;
  font-size: 13px;
  line-height: 1.7;
  color: var(--t2);
}
.skd-desc {
  margin: 0;
  white-space: pre-wrap;
  line-height: 1.7;
  font-size: 13px;
  color: var(--t2);
}
.skd-comment-form {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.skd-textarea {
  width: 100%;
  box-sizing: border-box;
  border: 1px solid var(--hairline);
  border-radius: var(--rd);
  padding: 10px;
  background: var(--bg);
  color: var(--t);
  font: inherit;
  font-size: 13px;
  resize: vertical;
}
.skd-comment-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
}
.skd-hint {
  font-size: 11px;
  color: var(--t3);
}
.skd-empty {
  padding: 16px;
  text-align: center;
  color: var(--t3);
  font-size: 13px;
}
.skd-comment {
  padding: 12px 0;
  border-bottom: 1px solid var(--hairline);
}
.skd-comment:last-child {
  border-bottom: 0;
}
.skd-comment-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 6px;
  font-size: 12px;
  color: var(--t3);
}
.skd-comment-head b {
  color: var(--t2);
}
.skd-comment-body {
  font-size: 13px;
  line-height: 1.6;
  white-space: pre-wrap;
  color: var(--t);
}
.skd-more {
  padding-top: 12px;
  text-align: center;
}
.skd-md-layout {
  display: grid;
  grid-template-columns: 200px minmax(0, 1fr);
  gap: 16px;
}
@media (max-width: 760px) {
  .skd-md-layout {
    grid-template-columns: 1fr;
  }
  .skd-toc {
    display: none;
  }
}
.skd-toc {
  position: sticky;
  top: 56px;
  align-self: start;
  max-height: 70vh;
  overflow: auto;
  border-right: 1px solid var(--hairline);
  padding-right: 12px;
}
.skd-toc-title {
  margin-bottom: 8px;
  font-size: 12px;
  color: var(--t3);
}
.skd-toc a {
  display: block;
  padding: 6px 0;
  font-size: 12px;
  color: var(--t2);
  cursor: pointer;
}
.skd-md-toolbar {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-bottom: 12px;
}
.skd-md-textarea {
  min-height: 480px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  line-height: 1.6;
}
.sk__ai-row {
  display: flex;
  align-items: center;
  gap: 10px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--b);
}
.sk__ai-hint {
  font-size: 11px;
  color: var(--t3);
}
.skd-md-body {
  min-width: 0;
  overflow-x: auto;
  font-size: 14px;
  line-height: 1.75;
  color: var(--t);
}
/* ── SKILL.md 正文排版（对齐生产站阅读体验）── */
.skd-md-body > :deep(*:first-child) {
  margin-top: 0;
}
.skd-md-body :deep(h1),
.skd-md-body :deep(h2),
.skd-md-body :deep(h3),
.skd-md-body :deep(h4) {
  margin: 26px 0 10px;
  font-weight: 600;
  line-height: 1.4;
  color: var(--t);
}
.skd-md-body :deep(h1) {
  font-size: 22px;
  padding-bottom: 8px;
  border-bottom: 1px solid var(--hairline);
}
.skd-md-body :deep(h2) {
  font-size: 17px;
  padding-left: 10px;
  border-left: 3px solid var(--a);
}
.skd-md-body :deep(h3) {
  font-size: 15px;
}
.skd-md-body :deep(h4) {
  font-size: 14px;
}
.skd-md-body :deep(p) {
  margin: 10px 0;
}
.skd-md-body :deep(ul),
.skd-md-body :deep(ol) {
  margin: 10px 0;
  padding-left: 24px;
}
.skd-md-body :deep(li) {
  margin: 4px 0;
}
.skd-md-body :deep(code) {
  font-family: ui-monospace, SFMono-Regular, Consolas, 'Courier New', monospace;
  font-size: 12.5px;
  padding: 2px 6px;
  border-radius: 6px;
  background: var(--chip-bg, rgba(0, 0, 0, 0.05));
  color: var(--a);
  word-break: break-word;
}
.skd-md-body :deep(pre) {
  margin: 12px 0;
  padding: 12px 14px;
  border-radius: 10px;
  background: var(--chip-bg, rgba(0, 0, 0, 0.04));
  border: 1px solid var(--hairline);
  overflow-x: auto;
  line-height: 1.6;
}
.skd-md-body :deep(pre code) {
  padding: 0;
  border: none;
  background: none;
  color: var(--t);
  white-space: pre;
}
.skd-md-body :deep(table) {
  width: 100%;
  margin: 12px 0;
  border-collapse: collapse;
  font-size: 13px;
}
.skd-md-body :deep(th),
.skd-md-body :deep(td) {
  border: 1px solid var(--hairline);
  padding: 8px 12px;
  text-align: left;
  vertical-align: top;
}
.skd-md-body :deep(th) {
  background: var(--chip-bg, rgba(0, 0, 0, 0.04));
  font-weight: 600;
  color: var(--t2);
}
.skd-md-body :deep(tbody tr:nth-child(even) td) {
  background: rgba(0, 0, 0, 0.015);
}
.skd-md-body :deep(blockquote) {
  margin: 12px 0;
  padding: 8px 14px;
  border-left: 3px solid var(--a);
  background: rgba(49, 104, 224, 0.06);
  border-radius: 0 8px 8px 0;
  color: var(--t2);
}
.skd-md-body :deep(blockquote p) {
  margin: 4px 0;
}
.skd-md-body :deep(hr) {
  margin: 20px 0;
  border: none;
  border-top: 1px solid var(--hairline);
}
.skd-md-body :deep(a) {
  color: var(--a);
  text-decoration: none;
  border-bottom: 1px dashed var(--a);
}
.skd-md-body :deep(strong) {
  font-weight: 600;
}
.skd-md-body :deep(img) {
  max-width: 100%;
  border-radius: 8px;
}
.skd-actions {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.skd-row--actions {
  justify-content: flex-end;
  padding-top: 0;
}
.skd-row--actions .skd-btn {
  font-size: 12px;
  padding: 4px 12px;
}
.skd-ver-actions {
  display: flex;
  justify-content: flex-end;
  margin-bottom: 10px;
}
.skd-file {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 12px;
  padding: 8px 0;
  border-bottom: 1px solid var(--hairline);
  font-size: 13px;
}
.skd-file:last-child {
  border-bottom: 0;
}
.skd-file-name {
  word-break: break-all;
}
.skd-file-size {
  flex-shrink: 0;
  color: var(--t3);
}
.skd-related-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(240px, 1fr));
  gap: 16px;
}
.skd-related {
  display: flex;
  flex-direction: column;
  gap: 8px;
  cursor: pointer;
}
.skd-related-name {
  font-size: 14px;
  font-weight: 600;
}
.skd-related-desc {
  display: -webkit-box;
  overflow: hidden;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  font-size: 12px;
  line-height: 1.5;
  color: var(--t2);
}
.skd-related-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 12px;
  color: var(--t3);
}
.skd-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
.skd-table th {
  padding: 10px 8px;
  border-bottom: 1px solid var(--hairline);
  text-align: left;
  font-weight: 600;
  color: var(--t2);
}
.skd-table td {
  padding: 10px 8px;
  border-bottom: 1px solid var(--hairline);
  vertical-align: top;
}

/* ═══ 上传技能弹窗（A 方案 · 六态） ═══ */
.up {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.up-ctx {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  color: var(--t2);
}
.up-ctx-pill {
  padding: 1px 8px;
  border-radius: 99px;
  background: var(--a-soft, var(--c-accent-soft));
  color: var(--a);
  font-weight: 500;
}
.up-ctx-dot {
  color: var(--t3);
}
/* 模板下载条：置顶醒目 */
.up-tpl {
  display: flex;
  align-items: center;
  gap: 10px;
  border: 1px solid var(--b);
  border-radius: 9px;
  background: var(--c-bg-elevated);
  padding: 9px 12px;
}
.up-tpl-ic {
  width: 26px;
  height: 26px;
  border-radius: 7px;
  background: var(--c-accent-soft);
  color: var(--a);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 14px;
  font-weight: 700;
  flex-shrink: 0;
}
.up-tpl-tx {
  min-width: 0;
}
.up-tpl-t1 {
  font-size: 11.5px;
  font-weight: 600;
}
.up-tpl-t2 {
  font-size: 10.5px;
  color: var(--t3);
  margin-top: 1px;
}
/* 拖拽区（仅有未选文件时出现） */
.up-drop {
  position: relative;
  border: 1.5px dashed var(--c-border);
  border-radius: 10px;
  background: var(--c-bg-elevated);
  padding: 24px 18px;
  text-align: center;
  cursor: pointer;
  transition: all 0.15s;
}
.up-drop:hover,
.up-drop--over {
  border-color: var(--a);
  background: var(--c-accent-soft);
}
.up-drop-input {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  opacity: 0;
  cursor: pointer;
}
.up-drop-ic {
  width: 36px;
  height: 36px;
  border-radius: 9px;
  background: var(--c-bg-elevated);
  border: 1px solid var(--b);
  display: flex;
  align-items: center;
  justify-content: center;
  margin: 0 auto 8px;
  color: var(--t2);
  font-size: 15px;
}
.up-drop-t1 {
  font-size: 12.5px;
  font-weight: 550;
}
.up-drop-t1 em {
  font-style: normal;
  color: var(--a);
}
.up-drop-t2 {
  font-size: 11px;
  color: var(--t3);
  margin-top: 3px;
}
.up-hidden {
  display: none;
}
/* 文件卡 */
.up-file {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 9px 12px;
  border: 1px solid var(--b);
  border-radius: 9px;
}
.up-file--bad {
  border-color: var(--c-danger-soft);
  background: var(--c-danger-soft);
}
.up-file-fz {
  width: 30px;
  height: 30px;
  border-radius: 7px;
  background: var(--c-accent-soft);
  color: var(--a);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 9px;
  font-weight: 700;
  flex-shrink: 0;
}
.up-file--bad .up-file-fz {
  background: var(--c-danger-soft);
  color: var(--r);
}
.up-file-main {
  min-width: 0;
}
.up-file-fn {
  font-size: 12px;
  font-weight: 550;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.up-file-fm {
  font-size: 10.5px;
  color: var(--t3);
}
.up-file-ok {
  color: var(--g);
  font-size: 11px;
  margin-left: auto;
}
.up-file-bad {
  color: var(--r);
  font-size: 11px;
  margin-left: auto;
}
.up-file-rm {
  border: none;
  background: none;
  color: var(--t3);
  cursor: pointer;
  font-size: 11px;
  padding: 2px 6px;
  border-radius: 5px;
}
.up-file-rm:hover:not(:disabled) {
  background: var(--bg);
  color: var(--t);
}
.up-file-rm:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
/* 失败清单 */
.up-err {
  border: 1px solid var(--c-danger-soft);
  background: var(--c-danger-soft);
  border-radius: 9px;
  padding: 11px 13px;
}
.up-err-h {
  font-size: 12px;
  font-weight: 600;
  color: var(--r);
}
.up-err-line {
  font-size: 11.5px;
  color: var(--t2);
  line-height: 1.75;
  margin-top: 4px;
}
.up-err-fmt {
  font-size: 11px;
  color: var(--t3);
  margin-top: 7px;
  line-height: 1.6;
}
.up-divider {
  height: 1px;
  background: var(--b);
  margin: 2px 0;
}
/* 字段：名称 + Agent 并排 */
.up-grid {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 12px 14px;
}
.up-f {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
}
.up-f > label {
  font-size: 11px;
  color: var(--t2);
  font-weight: 500;
  width: auto;
}
.up-req {
  color: var(--r);
}
.up-ipt {
  padding: 7px 10px;
  border: 1px solid var(--b);
  border-radius: 7px;
  font-size: 12px;
  background: var(--c);
  outline: none;
  color: var(--t);
  width: 100%;
  font-family: inherit;
}
.up-ipt:focus {
  border-color: var(--a);
}
.up-ipt:disabled {
  background: var(--c-bg-elevated);
  color: var(--t2);
  cursor: not-allowed;
}
.up-cnt {
  font-size: 10.5px;
  color: var(--t3);
  align-self: flex-end;
  margin-top: -2px;
}
/* AI 勾选 */
.up-ck {
  display: flex;
  gap: 9px;
  align-items: flex-start;
  cursor: pointer;
}
.up-ck input[type='checkbox'] {
  width: 15px;
  height: 15px;
  margin-top: 2px;
  accent-color: var(--a);
  flex-shrink: 0;
  cursor: pointer;
}
.up-ck--off {
  opacity: 0.7;
  cursor: not-allowed;
}
.up-ck-t {
  display: block;
  font-size: 12px;
  font-weight: 550;
  color: var(--t);
}
.up-ck-s {
  display: block;
  font-size: 10.5px;
  color: var(--t3);
  line-height: 1.55;
  margin-top: 2px;
}
/* 进度 */
.up-prog {
  display: flex;
  align-items: center;
  gap: 10px;
}
.up-prog-bar {
  flex: 1;
  height: 6px;
  background: var(--bg);
  border-radius: 99px;
  overflow: hidden;
}
.up-prog-bar > div {
  height: 100%;
  background: var(--a);
  border-radius: 99px;
  transition: width 0.2s;
}
.up-prog-t {
  font-size: 11px;
  color: var(--t2);
  width: 42px;
  text-align: right;
}
/* AI 分析中 */
.up-ai {
  display: flex;
  align-items: center;
  gap: 8px;
  justify-content: center;
  font-size: 11px;
  color: var(--t3);
  padding: 2px 0;
}
.up-dots {
  display: inline-flex;
  gap: 3px;
}
.up-dots i {
  width: 4px;
  height: 4px;
  border-radius: 50%;
  background: var(--a);
  opacity: 0.45;
  animation: upPl 1.2s infinite;
}
.up-dots i:nth-child(2) {
  animation-delay: 0.2s;
}
.up-dots i:nth-child(3) {
  animation-delay: 0.4s;
}
@keyframes upPl {
  0%, 80%, 100% {
    opacity: 0.35;
    transform: scale(0.9);
  }
  40% {
    opacity: 1;
    transform: scale(1);
  }
}
/* 完成态 */
.up-done {
  text-align: center;
  padding: 18px 4px 6px;
}
.up-done-ic {
  width: 40px;
  height: 40px;
  border-radius: 50%;
  background: var(--c-success);
  color: var(--g);
  display: flex;
  align-items: center;
  justify-content: center;
  margin: 0 auto 10px;
  font-size: 19px;
  font-weight: 700;
}
.up-done-t {
  font-size: 14px;
  font-weight: 650;
}
.up-done-s {
  font-size: 11.5px;
  color: var(--t2);
  margin-top: 4px;
}
.up-ai-box {
  border: 1px solid var(--b);
  border-radius: 9px;
  background: var(--c-bg-elevated);
  padding: 11px 13px;
  margin-top: 14px;
  text-align: left;
}
.up-ai-box-h {
  font-size: 10.5px;
  color: var(--t3);
  font-weight: 600;
  letter-spacing: 0.4px;
  margin-bottom: 5px;
}
.up-ai-box-t {
  font-size: 12px;
  line-height: 1.75;
  white-space: pre-line;
}
.up-ai-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 9px;
}
.up-tag {
  padding: 2px 8px;
  border-radius: 5px;
  background: var(--bg);
  border: 1px solid var(--b);
  color: var(--t2);
  font-size: 11px;
}
@media (max-width: 560px) {
  .up-grid {
    grid-template-columns: 1fr;
  }
}
/* 上传技能弹窗对齐工作台弹窗规范（原型 .modal / .field）：13px 字阶、#ececee 描边、8px 圆角控件 */
.up.up-modal {
  gap: 14px;
  color: var(--wb-ink, #1d1d1f);
  font-size: 13px;
}
.up.up-modal .up-ctx {
  gap: 8px;
  font-size: 12px;
  color: var(--wb-muted, #6e6e73);
}
.up.up-modal .up-ctx-pill {
  padding: 2px 8px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--wb-ink, #1d1d1f) 7%, var(--c, #fff));
  color: var(--wb-muted, #6e6e73);
  font-size: 11px;
  font-weight: 400;
  line-height: 1.35;
}
.up.up-modal .up-ctx-dot {
  color: var(--wb-subtle, #86868b);
}
.up.up-modal .up-tpl {
  gap: 10px;
  padding: 10px 12px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 8px;
  background: var(--wb-side, #f7f7f8);
}
.up.up-modal .up-tpl-ic {
  width: 28px;
  height: 28px;
  border-radius: 6px;
  border: 1px solid var(--wb-line, #ececee);
  background: var(--c, #fff);
  color: var(--wb-muted, #6e6e73);
  font-size: 14px;
}
.up.up-modal .up-tpl-t1 {
  font-size: 13px;
  font-weight: 600;
  color: var(--wb-ink, #1d1d1f);
}
.up.up-modal .up-tpl-t2 {
  margin-top: 2px;
  font-size: 12px;
  color: var(--wb-muted, #6e6e73);
}
.up.up-modal .up-drop {
  padding: 26px 18px;
  border: 1px dashed var(--wb-field-line, #d2d2d7);
  border-radius: 10px;
  background: var(--wb-side, #f7f7f8);
}
.up.up-modal .up-drop:hover,
.up.up-modal .up-drop--over {
  border-color: var(--wb-blue, #0071e3);
  background: color-mix(in srgb, var(--wb-blue, #0071e3) 6%, var(--c, #fff));
}
.up.up-modal .up-drop-ic {
  width: 36px;
  height: 36px;
  margin: 0 auto 8px;
  border-radius: 8px;
  border: 1px solid var(--wb-line, #ececee);
  background: var(--c, #fff);
  color: var(--wb-muted, #6e6e73);
  font-size: 15px;
}
.up.up-modal .up-drop-t1 {
  font-size: 13px;
  font-weight: 600;
  color: var(--wb-ink, #1d1d1f);
}
.up.up-modal .up-drop-t1 em {
  color: var(--wb-blue, #0071e3);
  font-weight: 600;
}
.up.up-modal .up-drop-t2 {
  margin-top: 4px;
  font-size: 12px;
  color: var(--wb-muted, #6e6e73);
}
.up.up-modal .up-file {
  gap: 10px;
  padding: 10px 12px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 8px;
  background: var(--c, #fff);
}
.up.up-modal .up-file--bad {
  border-color: var(--wb-btn-danger-line, #f3c2c0);
  background: #fdf1f1;
}
.up.up-modal .up-file-fz {
  width: 30px;
  height: 30px;
  border-radius: 6px;
  background: color-mix(in srgb, var(--wb-ink, #1d1d1f) 7%, var(--c, #fff));
  color: var(--wb-muted, #6e6e73);
  font-size: 9px;
  font-weight: 700;
}
.up.up-modal .up-file--bad .up-file-fz {
  background: #fbe3e2;
  color: #ff3b30;
}
.up.up-modal .up-file-fn {
  font-size: 13px;
  font-weight: 500;
  color: var(--wb-ink, #1d1d1f);
}
.up.up-modal .up-file-fm {
  margin-top: 2px;
  font-size: 12px;
  color: var(--wb-muted, #6e6e73);
}
.up.up-modal .up-file-ok {
  font-size: 12px;
  color: #1a7f37;
}
.up.up-modal .up-file-bad {
  font-size: 12px;
  color: #ff3b30;
}
.up.up-modal .up-file-rm {
  padding: 3px 8px;
  border-radius: 6px;
  font-size: 12px;
  color: var(--wb-muted, #6e6e73);
  background: transparent;
}
.up.up-modal .up-file-rm:hover:not(:disabled) {
  background: var(--wb-hover, #ececee);
  color: var(--wb-ink, #1d1d1f);
}
.up.up-modal .up-err {
  padding: 10px 12px;
  border: 1px solid #f3c2c0;
  border-radius: 8px;
  background: #fdf1f1;
}
.up.up-modal .up-err-h {
  font-size: 12.5px;
  font-weight: 600;
  color: #c53030;
}
.up.up-modal .up-err-line {
  margin-top: 4px;
  font-size: 12px;
  color: #6e6e73;
  line-height: 1.6;
}
.up.up-modal .up-err-fmt {
  margin-top: 6px;
  font-size: 11.5px;
  color: #86868b;
}
.up.up-modal .up-divider {
  margin: 0;
  background: var(--wb-line, #ececee);
}
.up.up-modal .up-grid {
  gap: 14px;
}
.up.up-modal .up-f {
  gap: 5px;
}
.up.up-modal .up-f > label {
  font-size: 12px;
  font-weight: 600;
  color: var(--wb-muted, #6e6e73);
}
.up.up-modal .up-req {
  color: #ff3b30;
}
.up.up-modal .up-ipt {
  box-sizing: border-box;
  width: 100%;
  height: 38px;
  padding: 9px 11px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 8px;
  background: var(--c, #fff);
  color: var(--wb-ink, #1d1d1f);
  font-size: 13px;
  font-family: inherit;
  outline: none;
  transition: border-color 0.14s ease, box-shadow 0.14s ease;
}
.up.up-modal .up-ipt::placeholder {
  color: var(--wb-subtle, #86868b);
}
.up.up-modal .up-ipt:focus {
  border-color: var(--wb-blue, #0071e3);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.12);
}
.up.up-modal .up-ipt:disabled {
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-muted, #6e6e73);
}
.up.up-modal .up-cnt {
  margin-top: -2px;
  font-size: 11px;
  color: var(--wb-subtle, #86868b);
}
.up.up-modal .up-ck {
  gap: 8px;
}
.up.up-modal .up-ck input[type='checkbox'] {
  width: 15px;
  height: 15px;
  margin-top: 2px;
  accent-color: var(--wb-ink, #1d1d1f);
}
.up.up-modal .up-ck-t {
  font-size: 13px;
  font-weight: 500;
  color: var(--wb-ink, #1d1d1f);
}
.up.up-modal .up-ck-s {
  margin-top: 2px;
  font-size: 12px;
  color: var(--wb-muted, #6e6e73);
  line-height: 1.55;
}
.up.up-modal .up-prog-bar {
  height: 6px;
  background: var(--wb-hover, #ececee);
  border-radius: 999px;
}
.up.up-modal .up-prog-bar > div {
  background: var(--wb-ink, #1d1d1f);
  border-radius: 999px;
}
.up.up-modal .up-prog-t {
  font-size: 12px;
  color: var(--wb-muted, #6e6e73);
}
.up.up-modal .up-ai {
  font-size: 12px;
  color: var(--wb-muted, #6e6e73);
}
.up.up-modal .up-dots i {
  background: var(--wb-ink, #1d1d1f);
}
.up.up-modal .up-done {
  padding: 16px 4px 4px;
}
.up.up-modal .up-done-ic {
  width: 40px;
  height: 40px;
  margin: 0 auto 10px;
  border-radius: 50%;
  background: #e6f6ec;
  color: #1a7f37;
  font-size: 18px;
}
.up.up-modal .up-done-t {
  font-size: 15px;
  font-weight: 700;
  color: var(--wb-ink, #1d1d1f);
}
.up.up-modal .up-done-s {
  margin-top: 4px;
  font-size: 12px;
  color: var(--wb-muted, #6e6e73);
}
.up.up-modal .up-ai-box {
  margin-top: 14px;
  padding: 12px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 8px;
  background: var(--wb-side, #f7f7f8);
}
.up.up-modal .up-ai-box-h {
  margin-bottom: 5px;
  font-size: 11px;
  font-weight: 600;
  letter-spacing: 0.04em;
  color: var(--wb-muted, #6e6e73);
}
.up.up-modal .up-ai-box-t {
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--wb-ink, #1d1d1f);
}
.up.up-modal .up-ai-tags {
  margin-top: 9px;
  gap: 6px;
}
.up.up-modal .up-tag {
  padding: 2px 8px;
  border-radius: 4px;
  border: 1px solid var(--wb-line, #ececee);
  background: var(--c, #fff);
  color: var(--wb-muted, #6e6e73);
  font-size: 11px;
}

/* ═══ 编辑信息 W2：Apple 瓦片 + 每节 AI ═══ */
.me {
  display: flex;
  flex-direction: column;
  gap: 14px;
  padding-bottom: 4px;
}
.me-cmd {
  display: flex;
  align-items: center;
  gap: 8px;
  background: var(--c-bg);
  border-radius: 22px;
  padding: 8px;
}
.me-cmd-ic {
  width: 38px;
  height: 38px;
  border-radius: 12px;
  background: var(--c-bg-elevated);
  color: var(--a);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 16px;
  flex-shrink: 0;
}
.me-cmd-i {
  flex: 1;
  min-width: 0;
  border: none;
  outline: none;
  background: none;
  font-family: inherit;
  font-size: 14px;
  color: var(--t);
  padding: 0 4px;
}
.me-cmd-i::placeholder {
  color: var(--c-text-3);
}
.me-cmd-cnt {
  font-size: 10.5px;
  color: var(--c-text-3);
  margin-right: 4px;
  flex-shrink: 0;
  font-variant-numeric: tabular-nums;
}
.me-cmd-run {
  padding: 10px 20px;
  border-radius: 10px;
  border: none;
  background: var(--t);
  color: var(--c);
  font-size: 13px;
  font-weight: 600;
  font-family: inherit;
  cursor: pointer;
  flex-shrink: 0;
}
.me-cmd-run:hover:not(:disabled) {
  background: color-mix(in srgb, var(--t) 82%, var(--c));
}
.me-cmd-run:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
.me-cmd-hint {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
  padding: 0 4px 2px;
}
.me-cmd-lb {
  font-size: 11.5px;
  color: var(--c-text-3);
}
.me-q {
  padding: 4px 11px;
  border-radius: 980px;
  border: none;
  background: var(--c-bg);
  color: var(--c-text-2);
  font-size: 11.5px;
  font-family: inherit;
  cursor: pointer;
}
.me-q:hover {
  background: var(--c-border);
  color: var(--t);
}
.me-tip {
  font-size: 11.5px;
  color: var(--t3);
  line-height: 1.45;
}
.me-top .a-btn {
  margin-left: auto;
}
/* 瓦片：24px 圆角、浅灰底、无边框（Apple 采样值） */
.me-card {
  background: var(--c-bg);
  border-radius: 24px;
  padding: 6px 0 4px;
}
.me-hd {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 14px 24px 4px;
}
.me-hd-t {
  font-size: 11.5px;
  font-weight: 600;
  color: var(--c-text-3);
  letter-spacing: 0.03em;
}
/* 每节 AI 胶囊 */
.me-sec-ai {
  margin-left: auto;
  padding: 5px 12px;
  border-radius: 10px;
  border: 1px solid var(--c-border);
  background: var(--c-bg-elevated);
  color: var(--c-text);
  font-size: 11.5px;
  font-weight: 600;
  font-family: inherit;
  cursor: pointer;
  transition: 0.15s;
}
.me-sec-ai:hover:not(:disabled) {
  background: var(--hover-row);
  border-color: color-mix(in srgb, var(--c-text) 16%, var(--c-border));
}
.me-sec-ai:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
.me-row {
  position: relative;
  display: flex;
  gap: 22px;
  padding: 12px 24px;
  align-items: flex-start;
}
.me-l {
  width: 116px;
  flex-shrink: 0;
  font-size: 13px;
  color: var(--c-text-2);
  padding-top: 11px;
  line-height: 1.4;
}
.me-l em {
  font-style: normal;
  color: var(--c-danger);
  margin-left: 2px;
}
.me-r {
  flex: 1;
  min-width: 0;
}
.me-r.me-two {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 10px;
}
/* 输入：白底、无边框、12px 圆角，聚焦出蓝光圈 */
.me-i {
  width: 100%;
  background: var(--c-bg-elevated);
  border: 1px solid transparent;
  border-radius: 12px;
  padding: 9px 13px;
  font-size: 13px;
  font-family: inherit;
  color: var(--t);
  outline: none;
  transition: 0.15s;
}
.me-i:hover {
  border-color: var(--c-border);
}
.me-i:focus {
  border-color: var(--a);
  box-shadow: 0 0 0 4px var(--c-accent-glow);
}
.me-ta {
  resize: vertical;
  line-height: 1.65;
}
/* 五段介绍统一按 5 行高显示（min-height ≈ 5 × 13px × 1.65 + padding） */
.me-ta--intro {
  min-height: 122px;
}
.me-cnt {
  float: right;
  margin-top: 4px;
  font-size: 10.5px;
  color: var(--c-text-3);
  font-variant-numeric: tabular-nums;
}
.me-hint {
  font-size: 11px;
  color: var(--c-text-3);
  margin-top: 4px;
  line-height: 1.45;
}
/* 段落悬浮出现的单段 ✦ */
.me-row-ai {
  position: absolute;
  right: 16px;
  top: 9px;
  padding: 3px 9px;
  border-radius: 10px;
  border: 1px solid var(--c-border);
  background: var(--c-bg-elevated);
  color: var(--c-text);
  font-size: 10.5px;
  font-weight: 600;
  font-family: inherit;
  cursor: pointer;
  opacity: 0;
  transition: 0.12s;
}
.me-row--ai:hover .me-row-ai,
.me-row--ai:focus-within .me-row-ai {
  opacity: 1;
}
.me-row-ai:disabled {
  opacity: 0.5;
  cursor: not-allowed;
}

/* ═══ 详情页 E 方案：横幅 + bento 概览 ═══ */
.skd-head.skd-head--banner {
  background: linear-gradient(150deg, var(--c-banner-grad-1) 0%, var(--c-banner-grad-2) 55%, var(--c-banner-grad-3) 100%);
  border: 1px solid var(--hairline);
  border-radius: 22px;
  padding: 20px 26px;
  display: flex;
  gap: 20px;
  /* 文字块与右侧操作列等高居中，避免底部一大片空白 */
  align-items: stretch;
}
.skd-head--banner .skd-head-main {
  display: flex;
  flex-direction: column;
  /* 名称固定在顶部与图标齐平；下面几行保持轻间隔 */
  justify-content: flex-start;
  gap: 2px;
}
.skd-head--banner .skd-head-summary {
  margin-top: 7px;
}
.skd-head--banner .skd-tags {
  margin: 2px 0 0;
}
.skd-head--banner .skd-meta {
  margin-top: 8px;
  font-size: 11.5px;
  color: var(--c-text-3);
  gap: 12px;
}
.skd-head--banner .skd-ico {
  width: 72px;
  height: 72px;
  border-radius: 18px;
  font-size: 28px;
  /* 图标贴顶，与标题首行同高 */
  align-self: flex-start;
  margin-top: 2px;
  box-shadow: 0 6px 18px var(--c-accent-glow);
}
.skd-head--banner .skd-name {
  font-size: 25px;
  letter-spacing: -0.02em;
}
.skd-head--banner .skd-head-summary {
  max-width: 620px;
}
.skd-head--banner .skd-tags .skd-chip {
  background: var(--glass-bg-strong);
}
/* 右上角操作：竖排、编辑信息置顶为主按钮 */
.skd-head--banner .skd-head-actions {
  flex-direction: column;
  justify-content: center;
  width: 158px;
  gap: 4px;
  margin-left: auto;
}
.skd-head--banner .skd-head-actions .skd-btn {
  width: 100%;
  justify-content: center;
  border-radius: 10px;
  padding: 6px 12px;
}
.skd-btn-edit {
  font-weight: 600;
}
.skd-btn-danger {
  color: var(--c-danger);
  border-color: var(--c-danger);
}
.skd-btn-danger:hover {
  background: var(--c-danger);
  border-color: var(--c-danger);
  color: var(--on-accent);
}
/* 概览：两块并排 + 通栏五段 + 通栏评论 */
.skd-ov-grid {
  display: grid;
  grid-template-columns: minmax(0, 2fr) minmax(0, 1fr);
  gap: 14px;
  /* 两张卡等高：右侧信息卡随左侧概述一起拉满，边线对齐不突兀 */
  align-items: stretch;
}
.skd-ov-main,
.skd-ov-side {
  height: 100%;
  display: flex;
  flex-direction: column;
}
/* 信息栏行数少时均分高度，避免底部一大片空白 */
.skd-ov-side.skd-metatable .skd-row {
  flex: 1;
  align-items: center;
}
.skd-ov-grid > .skd-card {
  margin: 0;
}
.skd-ov-main {
  grid-column: 1;
  grid-row: 1;
}
.skd-ov-side {
  grid-column: 2;
  grid-row: 1;
}
.skd-ov-full {
  grid-column: 1 / -1;
}
.skd-ov-grid .skd-comments {
  padding-bottom: 18px;
}
@media (max-width: 860px) {
  .skd-ov-grid {
    grid-template-columns: 1fr;
  }
  .skd-ov-main,
  .skd-ov-side {
    grid-column: 1;
    grid-row: auto;
  }
  .skd-head.skd-head--banner {
    flex-wrap: wrap;
  }
  .skd-head--banner .skd-head-actions {
    width: 100%;
    margin-left: 0;
  }
}

/* ═══ 详情页视觉对齐预览稿（更松、更圆、更轻） ═══ */
.skd-page {
  gap: 18px;
}
/* 卡片：16px 圆角 + 更软的边线与阴影 */
/* B 方案：近白卡 + 轻影无边框（灰底上自然浮起） */
.skd-card {
  border-radius: 16px;
  border: 1px solid transparent;
  background: var(--c-card);
  box-shadow: var(--shadow-1);
  padding: 18px 20px;
}
/* 横幅：更柔和的渐变 + 轻投影 */
.skd-head.skd-head--banner {
  border-radius: 22px;
  border-color: var(--c-accent-soft);
  padding: 22px 26px;
  box-shadow: var(--shadow-2);
}
.skd-head--banner .skd-name {
  font-size: 26px;
  letter-spacing: -0.02em;
}
.skd-head--banner .skd-head-summary {
  font-size: 13.5px;
  color: var(--c-text-2);
  line-height: 1.6;
}
/* 横幅内标签：白底胶囊，更干净 */
.skd-head--banner .skd-chip,
.skd-head--banner .skd-tags .skd-chip {
  background: var(--c-bg-elevated);
  border: 1px solid var(--c-border);
  color: var(--t2);
}
.skd-head--banner .agent-badge {
  background: var(--c-accent-soft);
  color: var(--a);
  border: none;
  font-weight: 600;
}
.skd-head--banner .skd-badge {
  background: var(--c-success-soft);
  color: var(--c-success);
}
/* 横幅内按钮：主按钮更醒目 */
.skd-head--banner .skd-head-actions .skd-btn {
  border-radius: 10px;
  padding: 7px 14px;
  font-size: 12.5px;
  border-color: var(--c-border);
}
.skd-head--banner .skd-head-actions .skd-btn-primary {
  border-color: var(--t);
  box-shadow: var(--shadow-2);
}
.skd-head--banner .skd-head-actions .skd-btn-danger {
  border-color: var(--c-danger);
}
/* Tab 条：胶囊容器 + 更轻的边界 */
.skd-tabs {
  border-radius: 14px;
  border-color: var(--c-border);
  padding: 4px 8px;
  gap: 2px;
}
.skd-tab {
  padding: 10px 14px;
  border-radius: 10px 10px 0 0;
}
.skd-tab.on {
  color: var(--t);
  border-bottom-color: var(--t);
}
/* 标题与正文排版 */
.skd-h2 {
  font-size: 15px;
  font-weight: 650;
  letter-spacing: -0.01em;
  margin-bottom: 10px;
}
.skd-desc,
.skd-ov-text {
  font-size: 13.5px;
  line-height: 1.8;
  color: var(--t2);
}
/* 评论区：更宽松 */
.skd-comments .skd-textarea {
  border-radius: 12px;
  background: var(--c-bg-elevated);
}
.skd-comment {
  padding: 12px 0;
}
.skd-comment-body {
  font-size: 13px;
  line-height: 1.7;
}
.skd-cv-table { margin-top: 4px; }
.skd-cv-head, .skd-cv-row { display: grid; grid-template-columns: 176px minmax(0, 1fr) 220px; gap: 14px; align-items: start; }
.skd-cv-head { font-size: 11.5px; color: var(--t3); letter-spacing: .02em; padding: 4px 2px 8px; border-bottom: 1px solid var(--b); }
.skd-cv-row { padding: 10px 2px; border-bottom: 1px solid var(--b); }
.skd-cv-row:last-child { border-bottom: 0; }
.skd-cv-name { font-family: Consolas, "Cascadia Mono", monospace; font-size: 12.5px; color: var(--a-text); background: var(--bg); border-radius: 6px; padding: 2px 7px; justify-self: start; }
.skd-cv-desc { font-size: 13px; color: var(--t2); line-height: 1.55; }
.skd-cv-eg { font-size: 12px; color: var(--t3); line-height: 1.55; font-variant-numeric: tabular-nums; }
.me-cv-row { display: grid; grid-template-columns: 150px 1fr 1fr 28px; gap: 6px; margin-bottom: 6px; }
.me-cv-del { border: 0; background: transparent; color: var(--t3); cursor: pointer; }
.me-add { border: 1px dashed var(--b); background: transparent; color: var(--a-text); border-radius: 8px; padding: 4px 10px; font-size: 12px; cursor: pointer; }

/* 技能详情页对齐工作台视觉规范：扁平卡片（1px #e7e7e7 / 14px 圆角 / 无阴影）、下划线页签、13px 字阶 */
.sk--detail {
  color: var(--wb-ink, #1d1d1f);
  font-size: 13px;
  line-height: 1.55;
}
.sk--detail .skd-page { gap: 14px; }
.sk--detail .skd-card {
  padding: 20px 24px;
  border: 1px solid #e7e7e7;
  border-radius: 14px;
  background: var(--c, #fff);
  box-shadow: none;
}
[data-theme-mode="dark"] .sk--detail .skd-card { border-color: var(--wb-line, #ececee); }
.sk--detail .skd-head {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr);
  align-items: start;
  gap: 10px 16px;
}
.sk--detail .skd-head-main { min-width: 0; }
.sk--detail .skd-head-foot {
  grid-column: 1 / -1;
  display: flex;
  align-items: center;
  justify-content: flex-start;
  flex-wrap: wrap;
  gap: 10px 12px;
  margin-top: 2px;
  padding-top: 12px;
  border-top: 1px solid var(--wb-field-line, #ececee);
}
.sk--detail .skd-ico {
  width: 52px;
  height: 52px;
  border-radius: 12px;
  font-size: 22px;
}
.sk--detail .skd-name {
  font-size: 24px;
  font-weight: 700;
  line-height: 1.2;
  letter-spacing: -0.3px;
  color: var(--wb-ink, #1d1d1f);
}
.sk--detail .agent-badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--wb-ink, #1d1d1f) 7%, var(--c, #fff));
  color: var(--wb-muted, #6e6e73);
  font-size: 11px;
  font-weight: 500;
  line-height: 1.35;
}
.sk--detail .skd-badge {
  padding: 2px 8px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--wb-ink, #1d1d1f) 7%, var(--c, #fff));
  color: var(--wb-muted, #6e6e73);
  font-size: 11px;
  font-weight: 400;
}
.sk--detail .skd-head-summary {
  margin: 6px 0 8px;
  font-size: 13px;
  line-height: 1.55;
  color: var(--wb-muted, #6e6e73);
}
.sk--detail .skd-tags { gap: 6px; margin: 8px 0; }
.sk--detail .skd-chip {
  padding: 2px 8px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--wb-ink, #1d1d1f) 7%, var(--c, #fff));
  color: var(--wb-muted, #6e6e73);
  font-size: 11px;
  font-weight: 400;
  line-height: 1.35;
}
.sk--detail .skd-meta {
  margin-top: 6px;
  gap: 12px;
  font-size: 12px;
  color: var(--wb-subtle, #86868b);
}
.sk--detail .skd-head-actions,
.sk--detail .skd-head--banner .skd-head-actions {
  flex-direction: row;
  flex-wrap: wrap;
  justify-content: flex-start;
  align-items: center;
  width: auto;
  max-width: 100%;
  gap: 8px;
  margin-left: 0;
}
.sk--detail .skd-head--banner .skd-head-actions .skd-btn {
  width: auto;
  padding: 0 16px;
  font-size: 12px;
  box-shadow: none;
}
.sk--detail .skd-tabs {
  gap: 26px;
  padding: 0;
  border: 0;
  border-bottom: 1px solid var(--wb-field-line, #ececee);
  border-radius: 0;
  background: var(--c, #fff);
  box-shadow: none;
}
.sk--detail .skd-tab {
  padding: 8px 2px 11px;
  border-bottom: 2px solid transparent;
  color: var(--wb-subtle, #86868b);
  font-size: 13.5px;
  font-weight: 500;
  line-height: 1.55;
}
.sk--detail .skd-tab:hover { color: var(--wb-ink, #1d1d1f); }
.sk--detail .skd-tab.on {
  color: var(--wb-ink, #1d1d1f);
  font-weight: 600;
  border-bottom-color: var(--wb-ink, #1d1d1f);
  margin-bottom: -1px;
}
.sk--detail .skd-count {
  margin-left: 6px;
  font-size: 11px;
  font-weight: 400;
  color: var(--wb-muted, #6e6e73);
}
.sk--detail .skd-h2 {
  margin: 0 0 10px;
  font-size: 14px;
  font-weight: 700;
  line-height: 1.55;
  color: var(--wb-ink, #1d1d1f);
}
.sk--detail .skd-h3 {
  margin: 0 0 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--wb-muted, #6e6e73);
}
.sk--detail .skd-desc,
.sk--detail .skd-ov-text {
  font-size: 13px;
  line-height: 1.65;
  color: var(--wb-muted, #6e6e73);
}
.sk--detail .skd-ov-slot {
  padding: 12px 0;
  border-bottom: 1px solid var(--wb-line, #ececee);
}
.sk--detail .skd-ov-slot:last-child {
  border-bottom: 0;
  padding-bottom: 0;
}
.sk--detail .skd-metatable .skd-row {
  padding: 10px 0;
  gap: 12px;
  border-bottom: 1px solid var(--wb-line, #ececee);
  font-size: 13px;
}
.sk--detail .skd-metatable .skd-row > span {
  width: 76px;
  font-size: 12px;
  color: var(--wb-muted, #6e6e73);
}
.sk--detail .skd-metatable .skd-row > b {
  color: var(--wb-ink, #1d1d1f);
  font-weight: 600;
}
.sk--detail .skd-panel { gap: 14px; }
.sk--detail .skd-textarea {
  padding: 9px 11px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 8px;
  background: var(--c, #fff);
  color: var(--wb-ink, #1d1d1f);
  font-size: 13px;
  line-height: 1.55;
  outline: none;
  transition: border-color 0.14s ease, box-shadow 0.14s ease;
}
.sk--detail .skd-textarea::placeholder { color: var(--wb-subtle, #86868b); }
.sk--detail .skd-textarea:focus {
  border-color: var(--wb-blue, #0071e3);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.12);
  outline: none;
}
.sk--detail .skd-hint {
  font-size: 11.5px;
  color: var(--wb-subtle, #86868b);
}
.sk--detail .skd-empty {
  padding: 16px;
  font-size: 12.5px;
  color: var(--wb-subtle, #86868b);
  text-align: center;
}
.sk--detail .skd-comment {
  padding: 12px 0;
  border-bottom: 1px solid var(--wb-line, #ececee);
}
.sk--detail .skd-comment-head {
  font-size: 12px;
  color: var(--wb-subtle, #86868b);
}
.sk--detail .skd-comment-head b {
  color: var(--wb-ink, #1d1d1f);
  font-weight: 600;
}
.sk--detail .skd-comment-body {
  font-size: 13px;
  line-height: 1.65;
  color: var(--wb-ink, #1d1d1f);
}
</style>

<!-- 上传技能弹窗外壳对齐工作台弹窗规范（原型 .modal / .modal-head / .modal-body / .modal-foot）。
     AGModal 经 teleport 挂到 body，外壳只带组件自身 scopeId，scoped 规则命中不了外壳与 AG 控件内部元素，
     因此这些覆盖只能放在非 scoped 块；选择器按弹窗内容块的 .up-modal 标记限定。 -->
<style>
body .a-modal:has(.up-modal) {
  box-sizing: border-box;
  width: min(520px, calc(100vw - 32px));
  min-width: 0;
  max-width: calc(100vw - 32px);
  max-height: min(86vh, 720px);
  padding: 0;
  overflow: hidden;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 14px;
  background: var(--c, #fff);
  -webkit-backdrop-filter: none;
  backdrop-filter: none;
  box-shadow: 0 24px 60px -20px rgba(0, 0, 0, 0.4);
  color: var(--wb-ink, #1d1d1f);
  font-family: -apple-system, huaweisans, "Helvetica Neue", Helvetica, Arial, "PingFang SC",
    "Hiragino Sans GB", stheiti, "Microsoft YaHei", "Microsoft JhengHei", simsun, sans-serif;
  font-size: 13px;
  line-height: 1.55;
}
body .a-modal:has(.up-modal) .a-modal__title {
  flex-shrink: 0;
  margin: 0;
  padding: 16px 20px;
  border-bottom: 1px solid var(--wb-line, #ececee);
  color: var(--wb-ink, #1d1d1f);
  font-size: 15px;
  font-weight: 700;
  line-height: 1.55;
}
body .a-modal:has(.up-modal) .a-modal__body {
  padding: 18px 20px;
  color: var(--wb-ink, #1d1d1f);
  font-size: 13px;
  line-height: 1.55;
}
body .a-modal:has(.up-modal) .a-modal__footer {
  margin: 0;
  padding: 14px 20px;
  border-top: 1px solid var(--wb-line, #ececee);
  gap: 8px;
  background: var(--c, #fff);
}
/* 弹窗按钮取工作台通用按钮皮肤：32px 高、0 16 内距、10px 圆角、13px/400 字阶 */
body .a-modal:has(.up-modal) .a-btn {
  box-sizing: border-box;
  height: 32px;
  min-height: 32px;
  padding: 0 16px;
  border: 1px solid var(--wb-btn-line, var(--wb-line, #ececee));
  border-radius: 10px;
  background: var(--c, #fff);
  color: var(--wb-ink, #1d1d1f);
  font-family: inherit;
  font-size: 13px;
  font-weight: 400;
  line-height: 1.55;
  box-shadow: none;
  transition: background 0.14s ease, border-color 0.14s ease, color 0.14s ease, transform 0.05s ease;
}
body .a-modal:has(.up-modal) .a-btn--plain:not(:disabled):hover {
  border-color: var(--wb-btn-line, var(--wb-line, #ececee));
  background: var(--wb-hover, #ececee);
  color: var(--wb-ink, #1d1d1f);
}
body .a-modal:has(.up-modal) .a-btn--primary {
  border-color: var(--wb-btn-fill, var(--wb-ink, #1d1d1f));
  background: var(--wb-btn-fill, var(--wb-ink, #1d1d1f));
  color: var(--wb-btn-on-fill, #fff);
}
body .a-modal:has(.up-modal) .a-btn--primary:not(:disabled):hover {
  border-color: var(--wb-btn-fill-hover, #000);
  background: var(--wb-btn-fill-hover, #000);
  color: var(--wb-btn-on-fill, #fff);
}
body .a-modal:has(.up-modal) .a-btn:not(:disabled):active {
  transform: scale(0.98);
}
body .a-modal:has(.up-modal) .a-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
body .a-modal:has(.up-modal) .a-btn:focus-visible {
  outline: 2px solid rgba(0, 113, 227, 0.45);
  outline-offset: 1px;
}
body .a-modal:has(.up-modal) .a-select select {
  box-sizing: border-box;
  width: 100%;
  min-height: 38px;
  padding: 9px 11px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 8px;
  background: var(--c, #fff);
  color: var(--wb-ink, #1d1d1f);
  font-family: inherit;
  font-size: 13px;
  line-height: 1.55;
  outline: none;
  transition: border-color 0.14s ease, box-shadow 0.14s ease;
}
body .a-modal:has(.up-modal) .a-select select:focus {
  border-color: var(--wb-blue, #0071e3);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.12);
  outline: none;
}
</style>
