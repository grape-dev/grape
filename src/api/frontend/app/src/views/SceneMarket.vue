<template>
  <!-- 单一根元素：fragment 根 + 根级 Teleport(AGModal) 组合会让 Vue unmount 遍历 anchor 撞 null -->
  <div :class="['sm', { 'sm--detail': !!detailId }]">
    <!-- ═══ 市场主页 ═══ -->
    <template v-if="!detailId">
      <!-- 一级 Tab：场景 / 技能 -->
      <div class="sm__top">
        <div class="seg-bar sm__seg">
          <a class="ac">{{ tt('scenes_tab') }}</a>
          <a @click="G.app.nav('skills')">{{ tt('skills_tab') }}</a>
          <a v-if="showPlugins" @click="G.app.nav('plugins')">{{ tt('plugins_tab') }}</a>
        </div>
      </div>
      <div class="sm__body">
        <!-- 二级 Tab：Loop 市场 / 个人 Loop 仓库（样式同技能页二级 tab） -->
        <div class="sm__subtab">
          <div class="seg-bar sm__seg">
            <a :class="{ ac: loopTab === 'market' }" @click="switchLoopTab('market')">{{
              tt('loop_tab_market')
            }}</a>
            <a :class="{ ac: loopTab === 'personal' }" @click="switchLoopTab('personal')">{{
              tt('loop_tab_personal')
            }}</a>
          </div>
        </div>
        <!-- 精选场景（仅 Loop 市场） -->
        <section v-if="loopTab === 'market' && featured.length" class="wb-market-section">
          <div class="sec-title">
            {{ tt('featured_scenes') }}
            <span class="actions">
              <button v-show="false" type="button" class="btn btn-sm" @click="shuffleFeatured">
                {{ tt('shuffle_featured') }}
              </button>
            </span>
          </div>
          <div class="feat-row">
            <SceneCard
              v-for="s in featured"
              :key="'f' + s.id"
              :s="s"
              @open="onCardOpen(s)"
              @apply="onApply(s)"
              @experience="onExperience(s)"
            />
          </div>
        </section>

        <!-- 全部场景 -->
        <section class="wb-market-section">
          <div class="cd-h apple-search sm__search">
            <h2>
              {{ loopTab === 'market' ? tt('all_scenes') : tt('personal_loops') }}
              <span class="sm__count">{{ total }}</span>
            </h2>
            <input
              v-model="qDraft"
              class="sm__q"
              :placeholder="tt('search_placeholder')"
              @keyup.enter="doSearch"
            />
            <button class="bt bt-p bt-s" @click="doSearch">{{ tt('query') }}</button>
            <button
              :class="['bt bt-s', sort === 'latest' ? 'bt-tg' : 'bt-o']"
              @click="setSort('latest')"
            >
              {{ tt('sort_latest') }}
            </button>
            <button :class="['bt bt-s', sort === 'hot' ? 'bt-tg' : 'bt-o']" @click="setSort('hot')">
              {{ tt('sort_hot') }}
            </button>
          </div>
          <div v-if="loopTab === 'market'" class="sm__axis">
            <span class="sm__axis-lbl">{{ tt('axis_l1') }}</span>
            <button
              type="button"
              :class="['sm__pill', { ac: !activeL1 }]"
              @click="setL1(0)"
            >
              {{ tt('all_categories') }}
            </button>
            <button
              v-for="c in catTree"
              :key="'l1-' + c.id"
              type="button"
              :class="['sm__pill', { ac: String(activeL1) === String(c.id) }]"
              @click="setL1(c.id)"
            >
              {{ c.name }}
            </button>
          </div>
          <div v-if="loopTab === 'market' && activeL1 && l2Options.length" class="sm__axis">
            <span class="sm__axis-lbl">{{ tt('axis_l2') }}</span>
            <button
              type="button"
              :class="['sm__pill', { ac: !activeL2 }]"
              @click="setL2(0)"
            >
              {{ tt('all_categories') }}
            </button>
            <button
              v-for="c in l2Options"
              :key="'l2-' + c.id"
              type="button"
              :class="['sm__pill', { ac: String(activeL2) === String(c.id) }]"
              @click="setL2(c.id)"
            >
              {{ c.name }}
            </button>
          </div>
          <div class="sm__gridwrap">
            <TinyLoadingTip v-if="listLoading" :text="tc('loading')" />
            <EmptyState
              v-else-if="!scenes.length"
              :kind="marketFilterActive ? 'search' : 'empty'"
              :title="emptyTitle"
              :desc="emptyDesc"
            >
              <button v-if="marketFilterActive" class="bt bt-o" @click="clearMarketFilters">
                {{ tt('empty.clear_filters') }}
              </button>
            </EmptyState>
            <div v-else class="rgrid">
              <SceneCard
                v-for="s in scenes"
                :key="s.id"
                :s="s"
                @open="onCardOpen(s)"
                @apply="onApply(s)"
                @experience="onExperience(s)"
              />
            </div>
            <!-- 分页器 -->
            <div v-if="scenes.length" class="sm__pager">
              <button class="bt bt-o bt-s" :disabled="page <= 1" @click="goPage(page - 1)">
                ‹
              </button>
              <span class="sm__pginfo"
                >{{ page }} / {{ totalPages }} ({{ total }}{{ tt('items_count_suffix') }})</span
              >
              <button class="bt bt-o bt-s" :disabled="page >= totalPages" @click="goPage(page + 1)">
                ›
              </button>
              <select
                :value="pageSize"
                class="sm__pgsize"
                @change="setPageSize($event.target.value)"
              >
                <option value="20">20{{ tt('per_page_suffix') }}</option>
                <option value="50">50{{ tt('per_page_suffix') }}</option>
                <option value="100">100{{ tt('per_page_suffix') }}</option>
              </select>
            </div>
          </div>
        </section>
        <div v-if="loopTab === 'market'" class="sm__cta">
          <span class="sm__cta-ic">✦</span>
          <div class="sm__cta-body">
            <div class="sm__cta-title">{{ tt('wish_cta_title') }}</div>
            <div class="sm__cta-desc">{{ tt('wish_cta_desc') }}</div>
          </div>
          <AGButton size="sm" @click="openWish">✎ {{ tt('wish_cta_btn') }}</AGButton>
        </div>
      </div>
    </template>

    <!-- ═══ 场景详情页 ═══ -->
    <template v-else>
      <AGBreadcrumb :items="detailCrumbs" />
      <TinyLoadingTip v-if="detailLoading" :text="tc('loading')" />
      <div v-else-if="detailError" class="error sm__derror">
        <div class="sm__derror-msg">{{ detailErrorText }}</div>
        <div class="sm__derror-actions">
          <AGButton size="sm" variant="primary" @click="retryDetail">{{
            tt('retry')
          }}</AGButton>
        </div>
      </div>
      <template v-else-if="detail">
        <!-- 头部卡片 -->
        <div class="sm__dhead">
          <div class="sm__dhead-top">
            <div :class="['scn-ic', catBg(detail), 'sm__dic']">
              <img v-if="iconIsUrl(detail)" :src="detail.icon" alt="" @error="onIconErr" />
              <template v-else>{{ detail.icon || '⚙' }}</template>
            </div>
            <div class="sm__dhead-info">
              <div class="sm__dtitle-row">
                <h2>{{ detail.display_name || detail.name }}</h2>
                <span
                  v-if="detail.name && detail.name !== detail.display_name"
                  class="sm__dnamepill"
                  >{{ detail.name }}</span
                >
              </div>
              <div class="sm__dmeta-row">
                <span v-if="detail.category_name" class="tg tg-d sm__tg10">{{
                  detail.category_name
                }}</span>
                <span v-if="isOfficial && detail.is_featured" class="tg sm__tgfeat"
                  >🌟 {{ tt('featured_tag') }}</span
                >
                <span v-if="isPersonal" class="tg sm__tgfeat">👤 {{ tt('loop_personal_tag') }}</span>
                <span v-if="detail.version" class="tg tg-d sm__tg9">v{{ detail.version }}</span>
              </div>
              <div class="sm__ddesc" :title="detail.market_description || detail.description || ''">
                {{ bannerSummary }}
              </div>
            </div>
          </div>
          <div class="sm__dfoot">
            <template v-if="isOfficial">
              <span
                :class="['sm__vote', { ac: reaction.mine === 1 }]"
                @click="onReaction(detail, 1)"
                >👍 {{ detail.like_count || 0 }}</span
              >
              <span
                :class="['sm__vote', { ac: reaction.mine === -1 }]"
                @click="onReaction(detail, -1)"
                >👎 {{ detail.dislike_count || 0 }}</span
              >
              <span class="sm__drepos">{{ detail.repo_count || 0 }} {{ tt('repos_in_use') }}</span>
            </template>
            <div class="sm__dactions">
              <template v-if="isPersonal">
                <AGButton class="sm__apply-btn" variant="plain" size="sm" @click="openEdit()">{{
                  tt('loop_edit')
                }}</AGButton>
                <AGButton
                  class="sm__apply-btn"
                  variant="danger"
                  size="sm"
                  @click="delConfirm.open = true"
                  >{{ tt('loop_delete') }}</AGButton
                >
              </template>
              <AGButton v-else class="sm__apply-btn" variant="plain" size="sm" @click="onApply(detail)">{{
                tt('apply_scene')
              }}</AGButton>
            </div>
          </div>
        </div>

        <!-- 详情页签 -->
        <div class="sm__tabs">
          <a :class="['sm__tab', { ac: detailTab === 'ov' }]" @click="setDetailTab('ov')">{{
            tt('tab_overview')
          }}</a>
          <a :class="['sm__tab', { ac: detailTab === 'suite' }]" @click="setDetailTab('suite')"
            >{{ tt('tab_suite') }}
            <span v-if="detailSkills.length" class="sm__tab-badge">{{ detailSkills.length }}</span></a
          >
          <a :class="['sm__tab', { ac: detailTab === 'prac' }]" @click="setDetailTab('prac')"
            >{{ tt('tab_practice') }}
            <span v-if="detail.practice_count" class="sm__tab-badge">{{
              detail.practice_count
            }}</span></a
          >
        </div>

        <template v-if="detailTab === 'ov'">
          <!-- Loop 介绍（含配置要求） -->
          <div class="cd-h sm__sech">
            <h2>{{ tt('loop_intro') }}</h2>
          </div>
          <div class="sm__flow-wrap sm__card-wrap">
            <div class="sm__intro-block">
              <div v-for="slot in introCardSections" :key="'ic-' + slot.key" class="sm__intro-sec">
                <div v-if="slot.title" class="sm__intro-h">{{ slot.title }}</div>
                <ul v-if="slot.items.length > 1" class="sm__intro-list">
                  <li v-for="(it, ii) in slot.items" :key="'il-' + slot.key + '-' + ii">{{ it }}</li>
                </ul>
                <div v-else class="sm__intro-text">{{ slot.items[0] || slot.text }}</div>
              </div>
            </div>
            <div v-if="!hasCustomRequirements && configRequirements.length" class="sm__reqblock">
              <div class="sm__intro-h">{{ tt('config_requirements') }}</div>
              <ul class="sm__reqlist">
                <li v-for="(rq, i) in configRequirements" :key="'rq-' + i">
                  <b>{{ rq.name }}</b>
                  <span v-if="rq.description" class="sm__reqdesc"> — {{ rq.description }}</span>
                  <em v-if="rq.secret" class="sm__reqsecret">{{ tt('req_secret_tag') }}</em>
                </li>
              </ul>
            </div>
          </div>

          <!-- 执行流程 -->
          <div class="cd-h sm__sech">
            <h2>{{ tt('execution_flow') }}</h2>
          </div>
          <div class="sm__flow-wrap">
            <div v-if="detailSkills.length" class="sm__flow-grid">
              <template v-for="(sk, i) in detailSkills" :key="'f' + i">
                <div :class="['sm__fcard', { 'sm__fcard--del': sk.skill_deleted }]">
                  <div
                    class="sm__fcard-top"
                    :style="{ background: sk.skill_deleted ? 'var(--r)' : agentMeta(sk).color }"
                  ></div>
                  <div class="sm__fcard-h">
                    <span class="sm__fnum" :style="numStyle(sk)">{{ i + 1 }}</span>
                    <span class="sm__flabel"
                      >{{ agentMeta(sk).icon }} {{ agentMeta(sk).label }}</span
                    >
                    <span v-if="sk.skill_deleted" class="sm__fdel">⚠ {{ td('deleted') }}</span>
                  </div>
                  <div class="sm__fdesc" :title="sk.role_desc || ''">{{ sk.role_desc || '' }}</div>
                  <div class="sm__fsep"></div>
                  <div class="sm__fbox">
                    <div class="sm__flbl">{{ td('label_skill') }}</div>
                    <span v-if="sk.skill_deleted" class="sm__fval sm__fval--del">{{
                      skillName(sk)
                    }}</span>
                    <span
                      v-else
                      class="sm__fval sm__fval--skill"
                      @click="G.app.nav('skill', sk.skill_id || '')"
                      >{{ skillName(sk) }}</span
                    >
                  </div>
                  <div class="sm__feng">
                    <div class="sm__flbl">{{ td('label_engine') }}</div>
                    <span class="sm__feng-pill">{{ td('broadcast') }}</span>
                  </div>
                </div>
                <span v-if="i < detailSkills.length - 1" class="sm__farrow">→</span>
              </template>
            </div>
          </div>

          <!-- 用户评论 -->
          <div class="cd-h sm__sech">
            <h2>
              {{ tt('user_comments') }}<span class="sm__count">{{ comments.total }}</span>
            </h2>
          </div>
          <div class="sm__flow-wrap sm__comments">
            <div class="sm__comment-form">
              <textarea
                v-model="commentDraft"
                class="sm__ta"
                rows="3"
                maxlength="1000"
                :placeholder="tt('comment_placeholder')"
              ></textarea>
              <div class="sm__comment-actions">
                <span class="sm__hint">{{ commentDraft.length }}/1000</span>
                <AGButton size="sm" :disabled="commentBusy" @click="submitComment">{{
                  commentBusy ? tt('comment_submitting') : tt('comment_submit')
                }}</AGButton>
              </div>
            </div>
            <div v-if="!comments.comments.length" class="sm__prac-empty">
              {{ tt('comment_empty') }}
            </div>
            <div v-for="c in comments.comments" :key="'cm-' + c.id" class="sm__comment">
              <div class="sm__comment-head">
                <b>{{ c.user_name || tt('anonymous') }}</b><span>{{ c.created_at }}</span>
              </div>
              <div class="sm__comment-body">{{ c.content }}</div>
            </div>
            <div v-if="comments.total > comments.comments.length" class="sm__more">
              <AGButton size="sm" variant="plain" @click="loadMoreComments">{{
                tt('load_more')
              }}</AGButton>
            </div>
          </div>
        </template>

        <!-- 技能套件 -->
        <template v-else-if="detailTab === 'suite'">
          <div class="cd-h sm__sech2">
            <h2>{{ tt('tab_suite') }}</h2>
            <span class="sm__suite-hint">{{ tt('suite_hint') }}</span>
          </div>
          <div class="sm__flow-wrap">
            <div v-if="!detailSkills.length" class="sm__prac-empty">
              {{ tt('suite_empty') }}
            </div>
            <div v-else class="sm__suite-grid">
              <div
                v-for="(sk, i) in detailSkills"
                :key="'s' + i"
                :class="['sm__scard', { 'sm__scard--del': sk.skill_deleted }]"
                @click="!sk.skill_deleted && G.app.nav('skill', sk.skill_id || '')"
              >
                <div
                  class="sm__snum"
                  :style="{ background: sk.skill_deleted ? 'var(--r)' : agentMeta(sk).color }"
                >
                  {{ i + 1 }}
                </div>
                <div class="sm__sbody">
                  <div class="sm__sname">
                    {{ agentMeta(sk).icon }} {{ skillName(sk) }}
                    <span v-if="sk.skill_deleted" class="sm__fdel">⚠ {{ td('deleted') }}</span>
                  </div>
                  <div class="sm__srole" :title="sk.role_desc || agentMeta(sk).label">
                    {{ sk.role_desc || agentMeta(sk).label }}
                  </div>
                </div>
                <span class="sm__sbadge" :style="badgeStyle(sk)">{{ agentMeta(sk).label }}</span>
              </div>
            </div>
          </div>
        </template>

        <!-- 场景实践 -->
        <template v-else>
          <div class="cd-h sm__sech2">
            <h2>{{ tt('tab_practice') }}</h2>
            <span class="sm__prac-hint">{{ tt('practice_hint') }}</span>
            <AGButton size="sm" @click="openShare">＋ {{ tt('share_my_practice') }}</AGButton>
          </div>
          <div class="sm__flow-wrap">
            <TinyLoadingTip v-if="practiceLoading" :text="tc('loading')" />
            <div v-else-if="!practices.length" class="sm__prac-empty">
              {{ tt('practice_empty') }}
            </div>
            <div v-else class="sm__stories">
              <div v-for="p in practices" :key="p.id" class="sm__story">
                <div class="sm__story-title">{{ p.title }}</div>
                <div class="sm__story-meta">@{{ p.author }} · {{ p.created_at }}</div>
                <div class="sm__story-sec">
                  <b>{{ tt('slot_describe') }}</b><span>{{ p.description || '—' }}</span>
                </div>
                <div class="sm__story-sec">
                  <b>{{ tt('slot_how') }}</b><span>{{ p.how || '—' }}</span>
                </div>
                <div class="sm__story-sec">
                  <b>{{ tt('slot_result') }}</b><span>{{ p.result || '—' }}</span>
                </div>
                <div class="sm__story-useful">👍 {{ p.useful || 0 }} {{ tt('useful') }}</div>
              </div>
            </div>
          </div>
        </template>
      </template>
    </template>

    <!-- ═══ 应用场景弹窗（高级选项） ═══ -->
    <AGModal :open="applyCtx.open" :title="tt('apply_scene')" @close="applyCtx.open = false">
      <div class="sm__form sm__modal">
        <!-- 场景名称（weekly-09：每次应用可编辑，预填模板名） -->
        <div class="sm__fld">
          <label class="sm__lbl">{{ tt('apply_scene_name_label') }}</label>
          <input
            v-model="applyCtx.sceneName"
            class="sm__scenename"
            maxlength="50"
            :placeholder="tt('apply_scene_name_label')"
            @input="applyCtx.sceneNameError = ''"
          />
          <div v-if="applyCtx.sceneNameError" class="sm__nameerr">
            {{ applyCtx.sceneNameError }}
          </div>
        </div>
        <!-- 华为云提示 -->
        <div v-if="applyCtx.isHwCloud" class="sm__hwhint">
          ☁ {{ td('hw_hint') }}
          <a class="sm__hwlink" @click="G.app.nav('settings')">{{ td('hw_goto_settings') }}</a>
        </div>
      </div>
      <template #footer>
        <span class="sm__foot-hint">{{ tt('apply_branch_auto_hint') }}</span>
        <AGButton size="sm" variant="plain" @click="applyCtx.open = false">{{
          td2('common.cancel')
        }}</AGButton>
        <AGButton size="sm" :disabled="applyCtx.busy" @click="confirmApply">
          {{ tt('apply_scene') }}
        </AGButton>
      </template>
    </AGModal>

    <!-- ═══ 场景名称冲突弹窗 ═══ -->
    <AGModal
      :open="conflict.open"
      :title="tt('scene_name_conflict_title')"
      @close="conflict.open = false"
    >
      <div class="sm__conf sm__modal">
        <span class="sm__warn-ic">⚠️</span>
        <div>
          <div class="sm__conf-desc">{{ conflict.message || tt('scene_name_conflict_desc') }}</div>
        </div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="conflict.open = false">{{
          td2('common.close')
        }}</AGButton>
        <AGButton size="sm" @click="gotoRepoScenes">{{ tt('goto_repo_scenes') }}</AGButton>
      </template>
    </AGModal>

    <!-- ═══ 体验确认弹窗 ═══ -->
    <AGModal
      :open="expConfirm.open"
      :title="
        expConfirm.applied ? tt('exp_confirm_overwrite_title') : tt('exp_confirm_exists_title')
      "
      @close="expConfirm.open = false"
    >
      <div class="sm__conf sm__modal">
        <span class="sm__warn-ic">⚠️</span>
        <div class="sm__conf-desc">
          {{
            expConfirm.applied ? tt('exp_confirm_overwrite_desc') : tt('exp_confirm_exists_desc')
          }}
          {{ expConfirm.fullName }}
          {{
            expConfirm.applied
              ? tt('exp_confirm_overwrite_warning')
              : tt('exp_confirm_exists_warning')
          }}
        </div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="expConfirm.open = false">{{
          td2('common.cancel')
        }}</AGButton>
        <AGButton size="sm" @click="doExperience">{{ tt('exp_confirm_btn') }}</AGButton>
      </template>
    </AGModal>

    <!-- ═══ 体验进度弹窗 ═══ -->
    <AGModal :open="expModal.open" :title="tt('experience')" @close="cancelExperience">
      <div class="sm__exp sm__modal">
        <div class="sm__exp-txt">{{ expModal.text }}</div>
        <div class="sm__exp-bar">
          <div class="sm__exp-fill" :style="{ width: expModal.pct + '%' }"></div>
        </div>
        <div class="sm__exp-pct">{{ expModal.pct }}%</div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="cancelExperience">{{
          expModal.done ? td2('common.close') : td2('common.cancel')
        }}</AGButton>
      </template>
    </AGModal>

    <!-- ═══ 分享我的实践 ═══ -->
    <AGModal
      :open="shareCtx.open"
      :title="tt('share_my_practice')"
      @close="shareCtx.open = false"
    >
      <div class="sm__form sm__modal">
        <div class="sm__fld">
          <label class="sm__lbl">{{ tt('share_title') }} *</label>
          <input v-model="shareCtx.title" class="sm__scenename" maxlength="60" />
        </div>
        <div class="sm__fld">
          <label class="sm__lbl">{{ tt('slot_describe') }}</label>
          <textarea v-model="shareCtx.description" class="sm__ta" maxlength="2000"></textarea>
        </div>
        <div class="sm__fld">
          <label class="sm__lbl">{{ tt('slot_how') }} *</label>
          <textarea v-model="shareCtx.how" class="sm__ta" maxlength="2000"></textarea>
        </div>
        <div class="sm__fld">
          <label class="sm__lbl">{{ tt('slot_result') }}</label>
          <textarea v-model="shareCtx.result" class="sm__ta" maxlength="2000"></textarea>
        </div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="shareCtx.open = false">{{
          td2('common.cancel')
        }}</AGButton>
        <AGButton size="sm" :disabled="shareCtx.busy" @click="submitShare">{{
          tt('share_submit')
        }}</AGButton>
      </template>
    </AGModal>

    <!-- ═══ 想要更多通用场景：留言弹窗 ═══ -->
    <AGModal
      :open="wishCtx.open"
      :title="tt('wish_cta_title')"
      @close="wishCtx.open = false"
    >
      <div class="sm__form sm__modal">
        <div class="sm__fld">
          <label class="sm__lbl">{{ tt('wish_scene_name') }} *</label>
          <input v-model="wishCtx.scene_name" class="sm__scenename" maxlength="60" />
        </div>
        <div class="sm__fld">
          <label class="sm__lbl">{{ tt('wish_problem') }} *</label>
          <textarea v-model="wishCtx.problem" class="sm__ta" maxlength="2000"></textarea>
        </div>
        <div class="sm__fld">
          <label class="sm__lbl">{{ tt('wish_expected_flow') }}</label>
          <textarea v-model="wishCtx.expected_flow" class="sm__ta" maxlength="2000"></textarea>
        </div>
        <div class="sm__fld">
          <label class="sm__lbl">{{ tt('wish_contact') }}</label>
          <input v-model="wishCtx.contact" class="sm__scenename" maxlength="120" />
        </div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="wishCtx.open = false">{{
          td2('common.cancel')
        }}</AGButton>
        <AGButton size="sm" :disabled="wishCtx.busy" @click="submitWish">{{
          tt('wish_submit')
        }}</AGButton>
      </template>
    </AGModal>

    <!-- ═══ 编辑个人 Loop：结构与技能详情页【编辑信息】一致（卡片分区 + 每节/每段 AI） ═══ -->
    <AGDrawer
      :open="editCtx.open"
      :title="editDrawerTitle"
      :subtitle="tt('loop_tab_personal')"
      xwide
      @close="editCtx.open = false"
    >
      <div class="me">
        <!-- AI 指令条（与技能详情页同款） -->
        <div class="me-cmd">
          <div class="me-cmd-ic">✦</div>
          <input
            v-model="editCtx.aiPrompt"
            class="me-cmd-i"
            maxlength="200"
            :placeholder="tt('loop_ai_prompt_ph')"
          />
          <button
            class="me-cmd-run"
            :disabled="aiFilling || editCtx.saving"
            @click="aiFillMeta('all')"
          >
            {{ aiFilling && editCtx.aiTarget === 'all' ? tt('loop_ai_running') : tt('loop_ai_regen_all') }}
          </button>
        </div>

        <!-- 基本信息 -->
        <div class="me-card">
          <div class="me-hd">
            <span class="me-hd-t">{{ tt('loop_sec_basic') }}</span>
            <button
              class="me-sec-ai"
              :disabled="aiFilling || editCtx.saving"
              @click="aiFillMeta('base')"
            >
              {{ aiFilling && editCtx.aiTarget === 'base' ? tt('loop_ai_running') : '✦ ' + tt('loop_ai_sec') }}
            </button>
          </div>
          <div class="me-row">
            <div class="me-l">{{ tt('loop_name_label') }} <em>*</em></div>
            <div class="me-r">
              <input v-model="editCtx.displayName" class="me-i" maxlength="40" />
              <span class="me-cnt">{{ (editCtx.displayName || '').length }}/40</span>
            </div>
          </div>
          <div class="me-row">
            <div class="me-l">{{ tt('loop_desc_label') }}</div>
            <div class="me-r">
              <textarea
                v-model="editCtx.description"
                class="me-i me-ta"
                rows="3"
                maxlength="400"
              ></textarea>
              <span class="me-cnt">{{ (editCtx.description || '').length }}/400</span>
            </div>
          </div>
        </div>

        <!-- 分类与标签 -->
        <div class="me-card">
          <div class="me-hd">
            <span class="me-hd-t">{{ tt('loop_sec_gen') }}</span>
            <button
              class="me-sec-ai"
              :disabled="aiFilling || editCtx.saving"
              @click="aiFillMeta('tags')"
            >
              {{ aiFilling && editCtx.aiTarget === 'tags' ? tt('loop_ai_running') : '✦ ' + tt('loop_ai_retag') }}
            </button>
          </div>
          <div class="me-row">
            <div class="me-l">{{ tt('loop_cat_label') }}</div>
            <div class="me-r me-two">
              <AGSelect v-model="editCtx.catL1" :options="editL1Opts" />
              <AGSelect v-model="editCtx.catL2" :options="editL2Opts" />
            </div>
          </div>
          <div class="me-row">
            <div class="me-l">{{ tt('loop_tags_label') }}</div>
            <div class="me-r">
              <div class="sk__chip-input">
                <span v-for="(t, i) in editCtx.tagsArr" :key="'et' + i" class="sk__chip sk__chip--edit">
                  {{ t }}<a class="sk__chip-x" @click="removeEditTag(i)">×</a>
                </span>
                <input
                  v-if="editCtx.tagsArr.length < EDIT_MAX_TAGS"
                  v-model="editCtx.tagDraft"
                  class="sk__chip-entry"
                  :placeholder="tt('loop_tags_ph')"
                  @keydown.enter.prevent="commitEditTag()"
                  @blur="commitEditTag()"
                />
              </div>
            </div>
          </div>
        </div>

        <!-- Loop 介绍：每段可单独让 AI 改写 -->
        <div class="me-card">
          <div class="me-hd">
            <span class="me-hd-t">{{ tt('loop_sec_intro') }}</span>
            <button
              class="me-sec-ai"
              :disabled="aiFilling || editCtx.saving"
              @click="aiFillMeta('intro')"
            >
              {{ aiFilling && editCtx.aiTarget === 'intro' ? tt('loop_ai_running') : '✦ ' + tt('loop_ai_rewrite_intro') }}
            </button>
          </div>
          <div
            v-for="slot in editIntroSlots"
            :key="'is-' + slot.key"
            class="me-row me-row--ai"
          >
            <div class="me-l">{{ slot.title }}</div>
            <div class="me-r">
              <textarea
                v-model="editCtx.intro[slot.key]"
                class="me-i me-ta me-ta--intro"
                rows="2"
              ></textarea>
            </div>
            <button
              class="me-row-ai"
              :disabled="aiFilling || editCtx.saving"
              @click="aiFillMeta(slot.key)"
            >
              {{ aiFilling && editCtx.aiTarget === slot.key ? '…' : '✦' }}
            </button>
          </div>
        </div>
      </div>
      <template #footer>
        <span v-if="editCtx.aiNote" class="sm__foot-hint">{{ editCtx.aiNote }}</span>
        <AGButton size="sm" variant="plain" @click="editCtx.open = false">{{
          td2('common.cancel')
        }}</AGButton>
        <AGButton size="sm" :disabled="editCtx.saving || aiFilling" @click="doSaveEdit">{{
          td2('common.save')
        }}</AGButton>
      </template>
    </AGDrawer>

    <!-- ═══ 删除个人 Loop 确认 ═══ -->
    <AGModal :open="delConfirm.open" :title="tt('loop_delete')" @close="delConfirm.open = false">
      <div class="sm__conf sm__modal">
        <span class="sm__warn-ic">⚠️</span>
        <div class="sm__conf-desc">{{ tt('loop_delete_confirm') }}</div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="delConfirm.open = false">{{
          td2('common.cancel')
        }}</AGButton>
        <AGButton size="sm" variant="danger" :disabled="delConfirm.saving" @click="doDelete">{{
          tt('loop_delete')
        }}</AGButton>
      </template>
    </AGModal>

    <!-- ═══ 应用后凭据/缺件引导（Issue #5515）═══ -->
    <SceneApplyGuideDialog
      :open="applyGuide.open"
      :guide="applyGuide.data"
      @close="closeApplyGuide"
      @go="goPluginDetail"
    />
  </div>
</template>

<script setup>
import { ref, reactive, computed, onMounted, onBeforeUnmount } from 'vue'
import SceneCard from './SceneCard.vue'
import AGButton from '@/components/ui/AGButton.vue'
import AGBreadcrumb from '@/components/ui/AGBreadcrumb.vue'
import AGDrawer from '@/components/ui/AGDrawer.vue'
import AGModal from '@/components/ui/AGModal.vue'
import AGInput from '@/components/ui/AGInput.vue'
import AGSelect from '@/components/ui/AGSelect.vue'
import TinyLoadingTip from '@/components/ui/TinyLoadingTip.vue'
import EmptyState from '@/components/ui/EmptyState.vue'
import SceneApplyGuideDialog from './SceneApplyGuideDialog.vue'
import { buildGuide } from './scene-apply-guide'
import { pluginsEnabled } from '@/lib/features'
import { nextSceneName as pickSceneName } from '@/lib/scene-name'
import { sceneSummary } from '../lib/plainTextSummary.js'

const G = globalThis
// Issue #3395：插件市场前端入口开关（服务端注入 window.__FEATURES__，默认开）
const showPlugins = pluginsEnabled()

// ── I18N helpers（老壳 skills.* 命名空间为主）──
// 陷阱：t(key) 找不到返回 key 本身（truthy），|| 兜底不生效——必须与完整 key 比对
function tt(key) {
  const full = 'skills.' + key
  const v = G.I18N.t(full)
  return v && v !== full ? v : keyDefaults[key] || key
}
const keyDefaults = {
  "loop_sec_basic": "基本信息",
  "loop_sec_gen": "分类与标签",
  "loop_sec_intro": "Loop 介绍",
  "loop_cat_label": "领域",
  "loop_ai_sec": "AI 生成本节",
  "loop_ai_retag": "AI 生成标签",
  "loop_ai_rewrite_intro": "AI 改写介绍",
  "loop_ai_regen_all": "全部重新生成",
  "loop_apply_synced": "（已同步 {n} 个技能到仓库技能）",
  "loop_ai_timeout": "AI 生成超时，请稍后重试",
  "loop_ai_prompt_ph": "告诉 AI 这个 Loop 的侧重（可留空）",
  "loop_intro": "Loop 介绍",
  "config_requirements": "配置要求",
  "req_secret_tag": "敏感",
  "apply_branch_auto_hint": "点击应用后可到 Loop 界面查看或修改",
  "loop_intro_label": "Loop 介绍（自定义，可留空）",
  loop_tab_market: "Loop 市场",
  loop_tab_personal: "个人 Loop 仓库",
  personal_loops: "我的 Loop",
  personal_empty_title: "个人 Loop 仓库还是空的",
  personal_empty_desc: "在 Loop 详情里点「复制到个人仓库」，就能把仓库里的 Loop 收进这里。",
  loop_personal_tag: "个人 Loop",
  loop_edit: "编辑信息",
  loop_ai_running: "生成中…",
  loop_ai_done: "已按 AI 建议填好，可直接微调",
  loop_ai_failed: "AI 编辑失败，请稍后重试",
  loop_name_label: "Loop 名称",
  loop_name_required: "请填写 Loop 名称",
  loop_desc_label: "简介",
  loop_tags_label: "标签",
  loop_tags_ph: "用「、」或逗号分隔",
  loop_edit_saved: "已保存",
  loop_edit_failed: "保存失败",
  loop_delete: "删除",
  loop_delete_confirm: "删除后不可恢复，引用它的派发记录会失效。确定删除这个个人 Loop 吗？",
  loop_deleted: "已删除",
  loop_delete_failed: "删除失败",
  scenes_tab: 'Loop',
  anonymous: '用户',
  plugins_tab: '插件',
  skills_tab: '技能',
  market_intro_scene: '是多个技能按开发流程组合的开发模式',
  market_intro_skill: '是单个 Agent 的能力包',
  scene_scope_official: 'Loop 市场',
  scene_scope_repo: '仓库 Loop',
  featured_scenes: '精选 Loop',
  shuffle_featured: '换一换',
  featured_all_shown: '精选 Loop 已全部展示',
  all_scenes: '全部 Loop',
  search_placeholder: '搜索 Loop 名称或描述',
  query: '查询',
  sort_latest: '最新',
  sort_hot: '最热',
  no_scenes: '暂无 Loop',
  items_count_suffix: '条',
  per_page_suffix: '/页',
  all_categories: '全部',
  apply_scene: '应用',
  experience: '体验',
  back_to_scene_market: '返回 Loop 市场',
  retry: '重试',
  error_param_missing: 'Loop 参数缺失，已返回 Loop 列表',
  error_scene_not_found: 'Loop 不存在',
  execution_flow: '执行流程',
  slot_scope: '适用范围',
  slot_review: '人工评审点',
  slot_depends: '前置依赖',
  slot_products: '产出说明',
  intro_empty: '暂无说明',
  scene_vars_title: '变量说明',
  scene_var_default: '默认值：',
  scene_var_optional: '可选',
  scene_var_secret: '敏感',
  scene_var_undescribed: '未提供说明',
  scene_node_fallback: '处理节点',
  user_comments: '用户评论',
  comment_placeholder: '写下你的使用体验…',
  comment_submit: '发表评论',
  comment_submitting: '发表中...',
  comment_empty: '暂无评论，来抢沙发',
  comment_failed: '发表失败',
  load_more: '加载更多',
  login_required: '请先登录后再发表评论',
  featured_tag: '精选',
  repos_in_use: '个仓库在用',
  apply_confirm_title: '确认覆盖应用',
  apply_confirm_desc: '当前仓库已应用过此 Loop',
  apply_confirm_warning: '再次应用将覆盖更新已有的 Loop 配置。',
  apply_confirm_btn: '确认覆盖',
  scene_name_conflict_title: 'Loop 名称冲突',
  scene_name_conflict_desc: '仓库中已存在同名 Loop，请先修改已有 Loop 名称',
  goto_repo_scenes: '去修改 Loop',
  exp_confirm_overwrite_title: '确认覆盖 Loop 配置',
  exp_confirm_overwrite_desc: '项目',
  exp_confirm_overwrite_warning: '已存在且已应用过此 Loop，再次体验将覆盖已有的 Loop 配置。',
  exp_confirm_exists_title: '项目已存在',
  exp_confirm_exists_desc: '项目',
  exp_confirm_exists_warning: '已存在，体验将在此项目上应用 Loop 配置。',
  exp_confirm_btn: '继续体验',
}
// 详情页局部文案（老代码是硬编码中文，保持一致）
const D = {
  deleted: '已删除',
  label_skill: '技能',
  label_engine: '引擎',
  broadcast: '广播',
  secret: '密钥',
  default: '默认',
  hw_hint: '华为云 Loop 需要 AK/SK 凭证。如已配置将自动填入，也可在此直接填写。',
  hw_goto_settings: '前往设置',
  value_ph: 'value',
}
function td(key) {
  return D[key]
}
// toast 类文案（skills.toast.*）——同样规避 I18N 返回 key 本身的陷阱
function tf(key, def) {
  const full = 'skills.' + key
  const v = G.I18N.t(full)
  return v && v !== full ? v : def
}
function tc(key) {
  return (
    G.I18N.t('common.' + key) ||
    (key === 'loading' ? '加载中...' : key === 'load_failed' ? '加载失败' : key)
  )
}
function td2(key) {
  const v = G.I18N.t(key)
  const map = {
    'dashboard.work_branch': '工作分支',
    'dashboard.create_branch': '新建分支',
    'dashboard.branch_name': '分支名',
    'common.create': '创建',
    'common.cancel': '取消',
    'common.close': '关闭',
    'dashboard.custom_config': '自定义配置',
    'dashboard.add_config': '添加配置项',
    'common.save': '保存',
  }
  return v && v !== key ? v : map[key] || key
}

// ── Agent 图标+颜色映射（与老 _AGENT_META 一致；分类底色用壳里 sc-bg 渐变类）──
const AGENT_META = {
  vod: { icon: '🔍', label: 'VOD', color: '#B07A8B' },
  issue: { icon: '📋', label: 'Issue', color: '#B8857A' },
  coding: { icon: '💻', label: 'Coding', color: '#7A92B0' },
  qa: { icon: '🧪', label: 'QA', color: '#9A85A8' },
  sre: { icon: '⚙️', label: 'SRE', color: '#B89B6A' },
  chat: { icon: '💬', label: 'Chat', color: 'var(--g)' },
  auto: { icon: '⏰', label: 'Auto', color: '#8E9BAA' },
}
const CAT_BG = {
  1: 'bg-default',
  2: 'bg-harmony',
  3: 'bg-iac',
  4: 'bg-skill',
  5: 'bg-agent',
  6: 'bg-blog',
}
function agentMeta(sk) {
  return AGENT_META[sk.tag] || AGENT_META[sk.agent_type] || {}
}
function catBg(s) {
  return CAT_BG[s.category_id] || 'bg-default'
}
function iconIsUrl(s) {
  const v = s.icon || ''
  return v.startsWith('http') || v.startsWith('/static/') || v.startsWith('/uploads/')
}
function onIconErr(e) {
  e.target.style.display = 'none'
  e.target.parentElement.innerText = e.target.dataset.fallback || '⚙'
}
function skillName(sk) {
  return sk.display_name || sk.name || sk.skill || ''
}
// 数字圆点/徽章配色：老代码 bgColor+'22' 十六进制拼 alpha，删除态用 var(--r)22 是非法 CSS（坑#5）
// 这里统一改 color-mix，明暗主题都安全
function numStyle(sk) {
  const bg = sk.skill_deleted ? 'var(--r)' : agentMeta(sk).color || 'var(--a)'
  return { background: 'color-mix(in srgb, ' + bg + ' 13%, transparent)', color: bg }
}
function badgeStyle(sk) {
  const bg = sk.skill_deleted ? 'var(--r)' : agentMeta(sk).color || 'var(--a)'
  return { background: 'color-mix(in srgb, ' + bg + ' 9%, transparent)', color: bg }
}

// ── 市场列表状态 ──
const cats = ref([])
const catTree = ref([])
const activeL1 = ref(0)
const activeL2 = ref(0)
const l2Options = computed(function () {
  const hit = catTree.value.filter(function (c) { return String(c.id) === String(activeL1.value) })[0]
  return (hit && hit.children) || []
})
const FEAT_WINDOW = 4
const FEAT_STEP = 2
const featuredAll = ref([])
const featOffset = ref(0)
const featured = computed(function () {
  const src = featuredAll.value
  if (src.length <= FEAT_WINDOW) return src
  const out = []
  for (let i = 0; i < FEAT_WINDOW; i++) out.push(src[(featOffset.value + i) % src.length])
  return out
})
const scenes = ref([])
const total = ref(0)
const qDraft = ref('')
const q = ref('')
const sort = ref('latest')
const page = ref(1)
const pageSize = ref(20)
const listLoading = ref(false)
const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize.value)))

const loopTab = ref('market') // market=Loop 市场（精选+官方模板） personal=个人 Loop 仓库
function loadList() {
  listLoading.value = true
  const isPersonalTab = loopTab.value === 'personal'
  let qs =
    '?sort=' +
    sort.value +
    '&page=' +
    page.value +
    '&page_size=' +
    pageSize.value +
    '&scope=' +
    (isPersonalTab ? 'user' : 'official')
  if (q.value) qs += '&q=' + encodeURIComponent(q.value)
  if (!isPersonalTab && activeL1.value) qs += '&cat_l1_id=' + activeL1.value
  if (!isPersonalTab && activeL2.value) qs += '&cat_l2_id=' + activeL2.value
  G.API.get('/scenes/market' + qs)
    .then(function (d) {
      if (stale()) return
      scenes.value = d.scenes || []
      total.value = d.total || 0
      listLoading.value = false
    })
    .catch(function (e) {
      if (stale() || (e && e.name === 'AbortError' && e.silent)) return
      scenes.value = []
      total.value = 0
      listLoading.value = false
    })
}
function stale() {
  return G.window._currentView !== 'scene-market:' + loopTab.value
}

function loadFeatured() {
  // limit>0 才会应用管理台的精排顺序，并一次取回全部精选供前端轮换窗口
  G.API.get('/scenes/market?sort=latest&featured_only=1&scope=official&limit=50')
    .then(function (d) {
      if (!stale()) featuredAll.value = d.scenes || []
    })
    .catch(function () {
      if (!stale()) featuredAll.value = []
    })
}
function shuffleFeatured() {
  const src = featuredAll.value
  if (src.length <= FEAT_WINDOW) {
    G.app.showToast(tt('featured_all_shown'))
    return
  }
  featOffset.value = (featOffset.value + FEAT_STEP) % src.length
}

function loadCategories() {
  if (cats.value.length) return
  G.API.get('/scenes/market/categories')
    .then(function (d) {
      if (!stale()) {
        cats.value = d.categories || []
        catTree.value = d.tree || []
      }
    })
    .catch(function () {})
}

function loadMarket() {
  scenes.value = []
  total.value = 0
  featuredAll.value = []
  featOffset.value = 0
  listLoading.value = true
  loopTab.value = 'market'
  G.window._currentView = 'scene-market:market'
  loadCategories()
  loadFeatured()
  loadList()
}

const marketFilterActive = computed(function () {
  return !!(q.value.trim() || activeL1.value || activeL2.value)
})
const emptyTitle = computed(function () {
  if (loopTab.value === 'personal') {
    return marketFilterActive.value ? tt('empty.search_title') : tt('personal_empty_title')
  }
  return marketFilterActive.value ? tt('empty.search_title') : tt('no_scenes')
})
const emptyDesc = computed(function () {
  if (loopTab.value === 'personal') {
    return marketFilterActive.value ? tt('empty.search_desc') : tt('personal_empty_desc')
  }
  return marketFilterActive.value ? tt('empty.search_desc') : tt('no_scenes_desc')
})
function switchLoopTab(tab) {
  if (tab === loopTab.value) return
  loopTab.value = tab
  page.value = 1
  scenes.value = []
  total.value = 0
  G.window._currentView = 'scene-market:' + tab
  if (tab === 'market') loadFeatured()
  else featuredAll.value = []
  loadList()
}
function clearMarketFilters() {
  qDraft.value = ''
  q.value = ''
  activeL1.value = 0
  activeL2.value = 0
  page.value = 1
  loadList()
}
function doSearch() {
  q.value = qDraft.value
  page.value = 1
  loadList()
}
function setSort(s) {
  sort.value = s
  page.value = 1
  loadList()
}
function setL1(id) {
  activeL1.value = parseInt(id, 10) || 0
  activeL2.value = 0
  page.value = 1
  loadList()
}
function setL2(id) {
  activeL2.value = parseInt(id, 10) || 0
  page.value = 1
  loadList()
}
function goPage(p) {
  page.value = Math.min(totalPages.value, Math.max(1, p))
  loadList()
}
function setPageSize(v) {
  pageSize.value = parseInt(v, 10)
  page.value = 1
  loadList()
}

const props = defineProps({ initialDetailId: { type: String, default: '' } })

// Issue #5002：过滤空值/字面量 undefined|null，避免把坏 id 当合法详情路由。
function normalizeDetailId(v) {
  if (v === undefined || v === null) return null
  const s = String(v)
  if (!s || s === 'undefined' || s === 'null') return null
  return s
}

// ── 详情页状态 ──
const detailId = ref(normalizeDetailId(props.initialDetailId))
const detail = ref(null)
const detailLoading = ref(false)
const detailError = ref('')
const detailErrorStatus = ref(0)
const detailErrorText = computed(function () {
  const status = detailErrorStatus.value
  if (status === 400 || status === 422) return tt('error_param_missing')
  if (status === 404) return tt('error_scene_not_found')
  return tc('load_failed') + ': ' + (detailError.value || tc('load_failed'))
})
const isPersonal = computed(function () {
  return !!(detail.value && detail.value.scope === 'user')
})

// ── 个人 Loop 仓库：编辑信息（含 AI 快速编辑）/ 删除 ──
const aiFilling = ref(false)
const editCtx = reactive({
  open: false,
  displayName: '',
  description: '',
  tagsArr: [],
  tagDraft: '',
  intro: { scope: '', requirements: '', steps: '', products: '', review: '' },
  catL1: '0',
  catL2: '0',
  aiPrompt: '',
  aiTarget: '',
  saving: false,
  aiNote: '',
})
// 分类下拉（与技能详情页编辑信息同口径：一级/二级联动）
// 抽屉标题：detail 可能为 null（抽屉关着也会渲染标题表达式），必须兜空
const editDrawerTitle = computed(function () {
  const d = detail.value || {}
  return tt('loop_edit') + (d.name ? ' — ' + d.name : '')
})
const editL1Opts = computed(function () {
  return (catTree.value || []).map(function (c) {
    return { value: String(c.id), label: c.name }
  })
})
const editL2Opts = computed(function () {
  var hit = (catTree.value || []).filter(function (c) {
    return String(c.id) === String(editCtx.catL1)
  })[0]
  return (hit && hit.children ? hit.children : []).map(function (c) {
    return { value: String(c.id), label: c.name }
  })
})
const EDIT_MAX_TAGS = 6
// AI 填写是后台作业：1.2s 轮询一次、90s 上限（后端作业保留 10 分钟）
const AI_FILL_POLL_INTERVAL_MS = 1200
const AI_FILL_POLL_MAX_MS = 90000
// 自定义 Loop 介绍的四个可编辑槽（与详情页介绍卡同口径）
const editIntroSlots = computed(function () {
  return [
    { key: 'scope', title: tt('slot_scope') },
    { key: 'requirements', title: tt('config_requirements') },
    { key: 'products', title: tt('slot_products') },
    { key: 'review', title: tt('slot_review') },
  ]
})
function commitEditTag() {
  var v = String(editCtx.tagDraft || '').trim()
  editCtx.tagDraft = ''
  if (!v || editCtx.tagsArr.length >= EDIT_MAX_TAGS) return
  if (editCtx.tagsArr.indexOf(v) >= 0) return
  editCtx.tagsArr.push(v)
}
function removeEditTag(i) {
  editCtx.tagsArr.splice(i, 1)
}
const delConfirm = reactive({ open: false, saving: false })

function _detailNodesForAi() {
  const out = []
  ;(detailSkills.value || []).forEach(function (sk) {
    const skill = skillName(sk)
    if (!skill) return
    out.push({ id: sk.tag || sk.agent_type || '', skill: skill })
  })
  return out
}
function openEdit() {
  const d = detail.value || {}
  editCtx.displayName = d.display_name || d.name || ''
  editCtx.description = d.description || ''
  const tags = d.tags
  editCtx.tagsArr = Array.isArray(tags)
    ? tags
        .map(function (t) {
          return typeof t === 'string' ? t : (t && t.name) || ''
        })
        .filter(Boolean)
        .slice(0, EDIT_MAX_TAGS)
    : []
  editCtx.tagDraft = ''
  const intro = d.intro || {}
  editCtx.intro = {
    scope: intro.scope || '',
    requirements: intro.requirements || '',
    steps: intro.steps || '',
    products: intro.products || '',
    review: intro.review || '',
  }
  editCtx.catL1 = String(d.cat_l1_id || 0)
  editCtx.catL2 = String(d.cat_l2_id || 0)
  editCtx.aiPrompt = ''
  editCtx.aiTarget = ''
  editCtx.aiNote = ''
  editCtx.open = true
}
// 轮询 AI 填写作业：1.2s 一次、最长 90s；作业过期（404）直接提示重试，不静默失败
function pollAiFillJob(jobId, waited) {
  return G.API.get('/scenes/market/ai-fill/' + encodeURIComponent(jobId)).then(function (r) {
    if (!r) throw new Error(tt('loop_ai_failed'))
    if (r.status === 'done') return r.result || {}
    if (r.status === 'failed') throw new Error(r.error || tt('loop_ai_failed'))
    if (waited >= AI_FILL_POLL_MAX_MS) throw new Error(tt('loop_ai_timeout'))
    return new Promise(function (resolve) {
      setTimeout(resolve, AI_FILL_POLL_INTERVAL_MS)
    }).then(function () {
      return pollAiFillJob(jobId, waited + AI_FILL_POLL_INTERVAL_MS)
    })
  })
}

function aiFillMeta(target) {
  // target: all / base / tags / intro / <intro slot key>
  const d = detail.value || {}
  if (!d.id || aiFilling.value || editCtx.saving) return
  const scope = target || 'all'
  const extra = String(editCtx.aiPrompt || '').trim()
  const slotTitle = (editIntroSlots.value.filter(function (x) { return x.key === scope })[0] || {}).title || ''
  const focus = scope === 'all' ? '' : (slotTitle ? '只重写「' + slotTitle + '」这一项' : '')
  const instruction = [extra, focus].filter(Boolean).join('；')
  aiFilling.value = true
  editCtx.aiTarget = scope
  editCtx.aiNote = ''
  const payload = {
    name: d.name || '',
    display_name: editCtx.displayName || d.display_name || '',
    description: editCtx.description || '',
    nodes: _detailNodesForAi(),
    instruction: instruction,
    target: scope,
  }
  // 异步作业：提交拿 job_id，再轮询结果（接口 <200ms，LLM 生成在后台跑）
  G.API.post('/scenes/market/ai-fill', payload)
    .then(function (job) {
      if (!job || !job.job_id) throw new Error('AI 作业创建失败')
      return pollAiFillJob(job.job_id, 0)
    })
    .then(function (r) {
      if (!r) return
      const intro = r.intro || {}
      if (scope === 'all' || scope === 'base') {
        if (r.display_name) editCtx.displayName = r.display_name
        if (r.description) editCtx.description = r.description
      }
      if (scope === 'all' || scope === 'tags') {
        if (r.tags && r.tags.length) editCtx.tagsArr = r.tags.slice(0, EDIT_MAX_TAGS)
        if (r.cat_l1_id) {
          editCtx.catL1 = String(r.cat_l1_id)
          editCtx.catL2 = '0'
        }
      }
      if (scope === 'all' || scope === 'intro') {
        Object.keys(editCtx.intro).forEach(function (k) {
          if (intro[k]) editCtx.intro[k] = String(intro[k])
        })
      } else if (intro[scope]) {
        // 单段改写：只落该段
        editCtx.intro[scope] = String(intro[scope])
      }
      editCtx.aiNote = tt('loop_ai_done')
    })
    .catch(function (e) {
      G.app.showToast((e && e.message) || tt('loop_ai_failed'))
    })
    .finally(function () {
      aiFilling.value = false
      editCtx.aiTarget = ''
    })
}
function doSaveEdit() {
  const d = detail.value || {}
  if (!d.id) return
  const name = (editCtx.displayName || '').trim()
  if (!name) {
    G.app.showToast(tt('loop_name_required'))
    return
  }
  editCtx.saving = true
  commitEditTag()
  const body = {
    name: d.name || '',
    display_name: name,
    description: editCtx.description || '',
  }
  if (editCtx.tagsArr.length) body.tags = editCtx.tagsArr.slice(0, EDIT_MAX_TAGS)
  if (Number(editCtx.catL1)) body.cat_l1_id = Number(editCtx.catL1)
  if (Number(editCtx.catL2)) body.cat_l2_id = Number(editCtx.catL2)
  if (!Number(editCtx.catL1)) body.clear_category = true
  // 自定义 Loop 介绍：只提交非空槽位；全空则显式清空（回市场默认介绍）
  const introOut = {}
  Object.keys(editCtx.intro || {}).forEach(function (k) {
    const v = String(editCtx.intro[k] || '').trim()
    if (v) introOut[k] = v
  })
  body.intro = introOut
  G.API.put('/scenes/market/' + d.id, body)
    .then(function () {
      editCtx.open = false
      editCtx.saving = false
      G.app.showToast(tt('loop_edit_saved'))
      loadDetailData(d.id)
      if (loopTab.value === 'personal') loadList()
    })
    .catch(function (e) {
      editCtx.saving = false
      G.app.showToast((e && e.message) || tt('loop_edit_failed'))
    })
}
function doDelete() {
  const d = detail.value || {}
  if (!d.id) return
  delConfirm.saving = true
  G.API.del('/scenes/market/' + d.id)
    .then(function () {
      delConfirm.saving = false
      delConfirm.open = false
      G.app.showToast(tt('loop_deleted'))
      detailId.value = ''
      detail.value = null
      if (loopTab.value !== 'personal') {
        loopTab.value = 'personal'
        G.window._currentView = 'scene-market:personal'
      }
      loadList()
    })
    .catch(function (e) {
      delConfirm.saving = false
      G.app.showToast((e && e.message) || tt('loop_delete_failed'))
    })
}

const isOfficial = computed(
  () => (detail.value && detail.value.scope) === 'official' || !detail.value
)
const detailSkills = computed(() => (detail.value && detail.value.skills) || [])

// ── Issue #6577 / #6780：详情页签 / 场景介绍 / 赞踩 / 实践 / 留言 / 评论 ──
const detailTab = ref('ov')

const fullSummary = computed(function () {
  var raw = (detail.value && (detail.value.market_description || detail.value.description)) || ''
  return sceneSummary(raw, 0)
})
const bannerSummary = computed(function () {
  return sceneSummary(fullSummary.value, 90)
})
// 变量来源 = scene_market.preset_custom_fields；敏感项不展示默认值。
const sceneVariables = computed(function () {
  var raw = (detail.value && detail.value.preset_custom_fields) || '[]'
  var list = []
  try {
    list = typeof raw === 'string' ? JSON.parse(raw) : raw
  } catch (e) {
    list = []
  }
  if (!Array.isArray(list)) return []
  return list
    .map(function (f) {
      if (!f || !f.name) return null
      var secret = !!f.is_secret
      var fallback = secret ? '' : (f.default_value || f.value || '')
      return {
        name: f.name,
        description: f.description || '',
        default: fallback,
        secret: secret,
      }
    })
    .filter(Boolean)
})
const variableText = computed(function () {
  var rows = sceneVariables.value
  if (!rows.length) return ''
  var items = rows.map(function (v) {
    var tail = v.default
      ? '（' + tt('scene_var_default') + v.default + '）'
      : '（' + tt('scene_var_optional') + '）'
    var flag = v.secret ? ' · ' + tt('scene_var_secret') : ''
    return v.name + flag + '：' + (v.description || tt('scene_var_undescribed')) + tail
  })
  return tt('scene_vars_title') + '：' + items.join('；')
})
// 配置要求（预设自定义字段）：华为云 AK/SK 这类需要用户预先准备的凭据/环境
const configRequirements = computed(function () {
  return (sceneVariables.value || []).map(function (v) {
    return { name: v.name, description: v.description || '', secret: !!v.secret }
  })
})
const hasCustomRequirements = computed(function () {
  var intro = (detail.value && detail.value.intro) || {}
  return !!String(intro.requirements || '').trim()
})
// Loop 介绍卡（在上）：概述 / 适用范围 / 配置要求 / 关键步骤 / 交付物 / 评审点 / 依赖
const introCardSections = computed(function () {
  var intro = (detail.value && detail.value.intro) || {}
  var sections = [{ key: 'ov', title: tt('scene_intro'), text: fullSummary.value }]
  if (intro.scope) sections.push({ key: 'scope', title: tt('slot_scope'), text: intro.scope })
  if (String(intro.requirements || '').trim()) {
    sections.push({ key: 'req', title: tt('config_requirements'), text: intro.requirements })
  }
  if (intro.products) sections.push({ key: 'products', title: tt('slot_products'), text: intro.products })
  if (intro.review) sections.push({ key: 'review', title: tt('slot_review'), text: intro.review })
  if (intro.depends) sections.push({ key: 'depends', title: tt('slot_depends'), text: intro.depends })
  return sections
    .filter(function (x) {
      return String(x.text || '').trim()
    })
    .map(function (x) {
      // 一行一点：后端按换行分隔，这里拆成条目渲染，单条时退回整段
      const items = String(x.text || '')
        .split(/\n+/)
        .map(function (t) { return t.trim() })
        .filter(Boolean)
      return { key: x.key, title: x.title, text: x.text, items: items }
    })
})


const commentDraft = ref('')
const commentBusy = ref(false)
const comments = reactive({ comments: [], total: 0, page: 1, pageSize: 20 })
function resetSceneComments() {
  commentDraft.value = ''
  comments.comments = []
  comments.total = 0
  comments.page = 1
}
function loadSceneComments(id, reset) {
  if (!id) return
  var page = reset ? 1 : comments.page + 1
  G.API.get(
    '/scenes/market/' +
      encodeURIComponent(id) +
      '/comments?page=' +
      page +
      '&page_size=' +
      comments.pageSize
  )
    .then(function (r) {
      if (String(detailId.value) !== String(id)) return
      var list = r.comments || []
      comments.comments = reset ? list : comments.comments.concat(list)
      comments.total = r.total || 0
      comments.page = page
    })
    .catch(function (e) {
      console.warn('loadSceneComments failed for scene', id, e)
      if (reset) G.app.showToast(tt('comment_load_failed'))
    })
}
function loadMoreComments() {
  loadSceneComments(detailId.value, false)
}
function submitComment() {
  if (!detailId.value || commentBusy.value) return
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
  G.API.post('/scenes/market/' + encodeURIComponent(detailId.value) + '/comments', {
    content: content,
  })
    .then(function (r) {
      commentBusy.value = false
      commentDraft.value = ''
      if (r && r.comment) {
        comments.comments.unshift(r.comment)
        comments.total += 1
        if (detail.value) detail.value.comment_count = (detail.value.comment_count || 0) + 1
      }
    })
    .catch(function (e) {
      commentBusy.value = false
      G.app.showToast((e && e.message) || tt('comment_failed'))
    })
}

const reaction = computed(function () {
  return (detail.value && detail.value.reaction) || { mine: 0, up: 0, down: 0 }
})
const practices = ref([])
const practiceLoading = ref(false)
const practiceLoaded = ref(false)
const shareCtx = reactive({
  open: false,
  busy: false,
  title: '',
  description: '',
  how: '',
  result: '',
})
const wishCtx = reactive({
  open: false,
  busy: false,
  scene_name: '',
  problem: '',
  expected_flow: '',
  contact: '',
})

function setDetailTab(tab) {
  detailTab.value = tab
  if (tab === 'prac' && !practiceLoaded.value) loadPractices(detailId.value)
}
function loadPractices(id) {
  if (!id) return
  practiceLoading.value = true
  G.API.get('/scenes/market/' + id + '/practices?page=1&page_size=20')
    .then(function (d) {
      if (String(detailId.value) !== String(id)) return
      practices.value = d.practices || []
      practiceLoading.value = false
      practiceLoaded.value = true
    })
    .catch(function () {
      if (String(detailId.value) !== String(id)) return
      practices.value = []
      practiceLoading.value = false
      practiceLoaded.value = true
    })
}
function onReaction(s, value) {
  G.API.post('/scenes/market/' + s.id + '/reaction', { value: value })
    .then(function (r) {
      s.reaction = r
      s.like_count = r.up || 0
      s.dislike_count = r.down || 0
    })
    .catch(function () {
      G.app.showToast(tf('toast.like_failed', '操作失败'))
    })
}
function openShare() {
  shareCtx.title = ''
  shareCtx.description = ''
  shareCtx.how = ''
  shareCtx.result = ''
  shareCtx.open = true
}
function submitShare() {
  if (!detailId.value || shareCtx.busy) return
  var title = (shareCtx.title || '').trim()
  var how = (shareCtx.how || '').trim()
  if (!title) {
    G.app.showToast(tt('share_title_required'))
    return
  }
  if (!how) {
    G.app.showToast(tt('share_how_required'))
    return
  }
  shareCtx.busy = true
  G.API.post('/scenes/market/' + detailId.value + '/practices', {
    title: title,
    description: (shareCtx.description || '').trim(),
    how: how,
    result: (shareCtx.result || '').trim(),
  })
    .then(function (r) {
      shareCtx.busy = false
      shareCtx.open = false
      if (r && r.practice) practices.value.unshift(r.practice)
      if (detail.value) detail.value.practice_count = (detail.value.practice_count || 0) + 1
      G.app.showToast(tt('share_submitted'))
    })
    .catch(function () {
      shareCtx.busy = false
      G.app.showToast(tt('share_failed'))
    })
}
function openWish() {
  wishCtx.scene_name = ''
  wishCtx.problem = ''
  wishCtx.expected_flow = ''
  wishCtx.contact = ''
  wishCtx.open = true
}
function submitWish() {
  if (wishCtx.busy) return
  var sceneName = (wishCtx.scene_name || '').trim()
  var problem = (wishCtx.problem || '').trim()
  if (!sceneName || !problem) {
    G.app.showToast(tt('wish_required'))
    return
  }
  wishCtx.busy = true
  G.API.post('/scenes/market/wishes', {
    scene_name: sceneName,
    problem: problem,
    expected_flow: (wishCtx.expected_flow || '').trim(),
    contact: (wishCtx.contact || '').trim(),
  })
    .then(function () {
      wishCtx.busy = false
      wishCtx.open = false
      G.app.showToast(tt('wish_submitted'))
    })
    .catch(function () {
      wishCtx.busy = false
      G.app.showToast(tt('wish_failed'))
    })
}

function openDetail(id) {
  const normalized = normalizeDetailId(id)
  if (!normalized) return
  G.window._currentView = 'scene-detail'
  detailId.value = normalized
  detailLoading.value = true
  detailError.value = ''
  detailErrorStatus.value = 0
  detailTab.value = 'ov'
  practices.value = []
  practiceLoaded.value = false
  resetSceneComments()
  loadDetailData(detailId.value)
}
// Issue #5002：卡片点击先校验场景对象，对齐 SkillsView.openScene 的 !s || !s.id 守卫。
function onCardOpen(s) {
  if (!s || !s.id) return
  openDetail(s.id)
}
function loadDetailData(id) {
  detail.value = null
  detailTab.value = 'ov'
  practices.value = []
  practiceLoaded.value = false
  resetSceneComments()
  G.API.get('/scenes/market/' + id)
    .then(function (d) {
      if (G.window._currentView !== 'scene-detail') return
      detail.value = d
      detailLoading.value = false
      loadSceneComments(id, true)
    })
    .catch(function (e) {
      if (G.window._currentView !== 'scene-detail') return
      const status = Number((e && e.status) || 0)
      detailError.value = (e && e.message) || ''
      detailErrorStatus.value = status
      detailLoading.value = false
      // 400/422 属入口参数缺失，自动回退场景列表；404/其他保留文案与重试入口。
      if (status === 400 || status === 422) {
        G.app.showToast(detailErrorText.value)
        backToMarket()
      }
    })
}
function retryDetail() {
  if (!detailId.value) return
  detailLoading.value = true
  detailError.value = ''
  detailErrorStatus.value = 0
  loadDetailData(detailId.value)
}
function backToMarket() {
  G.app.nav('scene-market')
}
const detailCrumbs = computed(function () {
  return [
    { label: G.I18N.t('app.crumb.market'), onClick: backToMarket },
    { label: tt('scene_detail_title') },
  ]
})

// renderSceneDetail 全局契约由入口 entries/scene-market.js 持有（fresh mount + initialDetailId），
// 组件内不再覆盖——旧实例闭包在 unmount 后不会更新 DOM

// ── 应用场景（高级选项弹窗）──
const applyCtx = reactive({
  open: false,
  sceneId: 0,
  sceneName: '',
  sceneNameError: '',
  isHwCloudScene: false,
  owner: '',
  repoName: '',
  workBranch: '',
  branches: [],
  showNewBranch: false,
  newBranchName: '',
  newBranchRef: '',
  fields: [],
  busy: false,
})
const branchOpts = computed(() =>
  applyCtx.branches.map(function (b) {
    return { value: b.name, label: b.name + (b.protected ? ' 🔒' : '') }
  })
)
const branchRefOpts = computed(() =>
  applyCtx.branches.map(function (b) {
    return { value: b.name, label: b.name }
  })
)
const scopeAgents = ['all', 'vod', 'issue', 'coding', 'qa', 'sre']

function currentRepoFullName() {
  try {
    var c = G.app.currentRepo()
    return c ? c.fullName || '' : ''
  } catch (e) {
    return ''
  }
}
function onApply(s) {
  var repo = currentRepoFullName()
  if (!repo) {
    G.app.showToast(tf('toast.select_repo_first', '请先选择仓库'))
    return
  }
  var parts = repo.split('/')
  var owner = encodeURIComponent(parts[0])
  var repoName = encodeURIComponent(parts[1])
  var skillsArr =
    s.skills && s.skills.length
      ? s.skills.map(function (x) {
          return x.name || x.skill || x
        })
      : typeof s.skills === 'string' && s.skills
        ? s.skills.split(',')
        : []
  // weekly-09 修正：按技能集判断华为云场景（_applyScene 第二参已改 display_name，不能再比 name）
  var isHw = skillsArr.indexOf('huawei-cloud') >= 0
  // weekly-09 修订：删除「已应用预检」——每次应用都是全新场景（后端 custom-{uuid}），
  // 同一用户基于同一模板建多个场景是正当需求，没有覆盖语义
  showApplyModal(s, owner, repoName, s.display_name || s.name || '', isHw)
}
// 同名冲突时自动阶梯命名：通用开发 → 通用开发（副本）→ 通用开发（副本 2）…
// 市场「应用」要求一步落到项目场景里，不能因为撞名让用户停在弹窗里猜原因。
// 20 次上限与仓库内同名场景的容忍度对齐：超过则回退原名并显示冲突文案，避免无限尝试。
var APPLY_NAME_SUFFIX_LIMIT = 20
// 纯函数在 lib/scene-name.js（node 单测覆盖），这里只注入语言包文案与上限
function nextSceneName(base, names) {
  return pickSceneName(base, names, {
    suffix: tt('apply_scene_copy_suffix'),
    suffixN: tt('apply_scene_copy_suffix_n'),
    limit: APPLY_NAME_SUFFIX_LIMIT,
  })
}
function repoFullOf(owner, repoName) {
  return decodeURIComponent(owner) + '/' + decodeURIComponent(repoName)
}
function fetchSceneNames(owner, repoName, cb) {
  var forSceneId = applyCtx.sceneId
  G.API.get('/scenes?repo=' + encodeURIComponent(repoFullOf(owner, repoName)))
    .then(function (d) {
      // 代次校验：快速切换场景时，上一轮的名单不得套到当前场景
      if (!applyCtx.open || applyCtx.sceneId !== forSceneId) return
      var names = ((d && d.scenes) || []).map(function (x) {
        return x.name || x.display_name || ''
      })
      applyCtx.repoSceneNames = names
      if (cb) cb(names)
    })
    .catch(function (e) {
      console.warn('[scene-market] load repo scene names failed:', e)
      if (!applyCtx.open || applyCtx.sceneId !== forSceneId) return
      if (cb) cb(applyCtx.repoSceneNames || [])
    })
}
function showApplyModal(s, owner, repoName, sceneName, isHwCloudScene) {
  applyCtx.sceneId = s.id
  applyCtx.owner = owner
  applyCtx.repoName = repoName
  applyCtx.sceneName = sceneName || ''
  applyCtx.sceneNameError = ''
  applyCtx.isHwCloudScene = !!isHwCloudScene
  applyCtx.workBranch = 'main' // 老代码语义：默认选中 main，分支列表回来后校正（含 catch 兜底，勿留空——select :value 空值匹配不到 option 会显示空白）
  applyCtx.branches = [{ name: 'main' }]
  applyCtx.showNewBranch = false
  applyCtx.newBranchName = ''
  applyCtx.newBranchRef = ''
  applyCtx.fields = []
  applyCtx.busy = false
  applyCtx.repoSceneNames = []
  applyCtx.autoRenamed = false
  applyCtx.open = true
  // 撞名预检：模板名在仓库里已存在时直接给出「（副本）」名字，避免 409 无感失败
  fetchSceneNames(owner, repoName, function (names) {
    if (!applyCtx.open || !applyCtx.sceneId) return
    var want = (applyCtx.sceneName || '').trim()
    if (!want || names.indexOf(want) < 0) return
    var picked = nextSceneName(want, names)
    if (picked) {
      applyCtx.sceneName = picked
    } else {
      // 阶梯用尽（QA I-3）：保持原名并亮出冲突文案，交给用户手改，不得把输入框清空
      applyCtx.sceneNameError = tt('apply_scene_name_conflict')
    }
  })
  // 加载分支列表
  G.API.get('/scenes/branches/' + owner + '/' + repoName)
    .then(function (b) {
      if (!applyCtx.open) return
      applyCtx.branches = b && b.branches && b.branches.length ? b.branches : [{ name: 'main' }]
      applyCtx.workBranch = applyCtx.branches.some(function (x) {
        return x.name === 'main'
      })
        ? 'main'
        : applyCtx.branches[0].name
    })
    .catch(function () {
      // 分支列表拉取失败（如仓库 bot token 失效 502）：保留 main 兜底且必须选中，否则下拉显示空白
      applyCtx.branches = [{ name: 'main' }]
      applyCtx.workBranch = 'main'
    })
  // 华为云场景：注入 AK/SK 只读配置项
  if (isHwCloudScene) {
    G.API.get('/settings/credentials')
      .then(function (credData) {
        var hw = (credData && credData.huawei_cloud) || {}
        addField('HUAWEICLOUD_SDK_AK', hw.ak || '', { readOnlyKey: true })
        addField('HUAWEICLOUD_SDK_SK', hw.sk || '', { readOnlyKey: true })
      })
      .catch(function () {
        addField('HUAWEICLOUD_SDK_AK', '', { readOnlyKey: true })
        addField('HUAWEICLOUD_SDK_SK', '', { readOnlyKey: true })
      })
  }
  // weekly-09：无覆盖语义——每次应用都是全新场景，不再回填旧高级选项
}
function addField(name, value, opts) {
  opts = opts || {}
  var isSec = cfComputeIsSecret(name, opts.isSecret)
  applyCtx.fields.push({
    name: name || '',
    value: value || '',
    readOnlyKey: !!opts.readOnlyKey,
    preset: !!opts.preset,
    isSecret: isSec,
    reveal: false,
    scope: Array.isArray(opts.scope) ? opts.scope.slice() : [opts.scope || 'all'],
    description: opts.description || '',
  })
}
function fInputType(f) {
  return f.readOnlyKey || f.isSecret ? 'password' : 'text'
}
function cfNameError(f) {
  return !f.preset && G._cfNameError ? G._cfNameError(f.name) : ''
}
function scopeToggle(f, a) {
  if (a === 'all') {
    if (f.scope.indexOf('all') >= 0) f.scope = ['all']
  } else {
    var i = f.scope.indexOf('all')
    if (i >= 0) f.scope.splice(i, 1)
  }
}
function cfComputeIsSecret(name, isSecret) {
  if (isSecret === true) return true
  if (isSecret === false) return false
  var up = (name || '').trim().toUpperCase()
  return ['_KEY', '_SK', '_SECRET', '_TOKEN', '_PASSWORD', '_PWD', '_CREDENTIALS'].some(
    function (s) {
      return up.endsWith(s)
    }
  )
}
function createBranch() {
  var branchName = (applyCtx.newBranchName || '').trim()
  var refs = applyCtx.newBranchRef || 'main'
  if (!branchName) {
    G.app.showToast(td2('dashboard.branch_name_empty') || '分支名不能为空')
    return
  }
  G.API.post('/scenes/branches/' + applyCtx.owner + '/' + applyCtx.repoName, {
    branch_name: branchName,
    refs: refs,
  })
    .then(function () {
      G.app.showToast(td2('dashboard.branch_created') || '分支已创建')
      return G.API.get('/scenes/branches/' + applyCtx.owner + '/' + applyCtx.repoName)
    })
    .then(function (b) {
      applyCtx.branches = (b && b.branches) || []
      applyCtx.workBranch = branchName
      applyCtx.newBranchName = ''
      applyCtx.showNewBranch = false
    })
    .catch(function (e) {
      G.app.showToast((e && e.detail && e.detail.message) || (e && e.message) || '创建失败')
    })
}
function autoWorkBranch() {
  // 工作分支由系统自动生成（应用后可在 Loop 界面查看/修改）
  var base = String(applyCtx.sceneName || applyCtx.sceneId || 'loop')
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 40) || 'loop'
  var stamp = new Date()
  var pad = function (n) {
    return (n < 10 ? '0' : '') + n
  }
  return (
    'loop/' + base + '-' + String(stamp.getFullYear()).slice(2) + pad(stamp.getMonth() + 1) +
    pad(stamp.getDate()) + pad(stamp.getHours()) + pad(stamp.getMinutes())
  )
}
function confirmApply() {
  // 应用弹窗不再展示自定义配置：提交空集合，服务端按「预设声明保护」保留模板预设项
  var fields = []
  // weekly-09：场景名称必填（空名/撞名时弹窗保留，改名重试）
  var sceneDisplayName = (applyCtx.sceneName || '').trim()
  if (!sceneDisplayName) {
    applyCtx.sceneNameError = tt('apply_scene_name_empty')
    return
  }
  applyCtx.busy = true
  applyCtx.open = false
  doApplyScene(
    applyCtx.sceneId,
    applyCtx.owner,
    applyCtx.repoName,
    applyCtx.workBranch || autoWorkBranch(),
    fields,
    sceneDisplayName,
    false
  )
}
// ── 应用后凭据/缺件引导（Issue #5515）──
// 有缺件弹三段引导（可关闭不阻断，关闭即走原跳转）；无缺件保持原 toast + 跳转。
const applyGuide = reactive({
  open: false,
  data: { credential: [], missing: [], empty: true },
})
let applyGuideProceed = null
function consumeApplyGuide(r, proceed) {
  let guide
  try {
    guide = buildGuide({
      credential_required: r && r.credential_required,
      missing_plugins: r && r.missing_plugins,
    })
  } catch (e) {
    console.warn('build apply guide failed:', e)
    guide = null
  }
  if (!guide || guide.empty) {
    proceed()
    return
  }
  applyGuide.data = guide
  applyGuide.open = true
  applyGuideProceed = proceed
}
function closeApplyGuide() {
  applyGuide.open = false
  const proceed = applyGuideProceed
  applyGuideProceed = null
  if (proceed) proceed()
}
function goPluginDetail(name) {
  applyGuide.open = false
  applyGuideProceed = null
  if (name && G.app && typeof G.app.nav === 'function') G.app.nav('plugins', name)
}
function doApplyScene(sceneId, owner, repoName, workBranch, customFields, sceneDisplayName,
                      syncSkills) {
  var repoFull = decodeURIComponent(owner) + '/' + decodeURIComponent(repoName)
  // 技能同步能力保留在后端；UI 当前不展示该勾选项，按「不同步」提交
  var reqBody = { display_name: sceneDisplayName || '', sync_skills: false }
  G.API.post('/scenes/market/' + sceneId + '/apply?owner=' + owner + '&repo=' + repoName, reqBody)
    .then(function (r) {
      var sceneIdLocal = r.scene_id
      var _synced = (r && r.synced_skills) || []
      var syncedMsg = _synced.length
        ? String(tt('loop_apply_synced')).replace('{n}', String(_synced.length))
        : ''
      var navAfter = function (extraMsg) {
        G.app.showToast((r.message || tf('toast.apply_success', 'Loop 已应用')) + syncedMsg + (extraMsg || ''))
        var curFull = currentRepoFullName()
        if (curFull !== repoFull) {
          selectRepoAndNav(repoFull).then(function () {
            G.app.nav('scene-detail-local', sceneIdLocal)
          })
        } else {
          G.app.nav('scene-detail-local', sceneIdLocal)
        }
      }
      if (!sceneIdLocal) {
        G.app.showToast(r.message || tf('toast.apply_success', 'Loop 已应用'))
        G.app.nav('dash')
        return null
      }
      return G.API.put(
        '/scenes/' +
          encodeURIComponent(sceneIdLocal) +
          '/advanced-options?repo=' +
          encodeURIComponent(repoFull),
        {
          work_branch: workBranch,
          custom_fields: customFields,
        }
      )
        .then(function () {
          consumeApplyGuide(r, function () {
            navAfter('')
          })
        })
        .catch(function (e) {
          console.warn('Advanced options save failed:', e)
          consumeApplyGuide(r, function () {
            navAfter('（高级选项保存失败）')
          })
        })
    })
    .catch(function (e) {
      // weekly-09：失败时弹窗保留，用户改名重试（409 撞名直接落在名称输入框下方）
      applyCtx.busy = false
      applyCtx.open = true
      var msg = (e && (e.message || (e.detail && e.detail.message))) || ''
      if (e && e.status === 409 && !applyCtx.autoRenamed) {
        var base = (applyCtx.sceneName || '').trim()
        fetchSceneNames(applyCtx.owner, applyCtx.repoName, function (names) {
          // 弹窗已关闭或已自愈过 → 丢弃迟到回调，禁止静默重提
          if (!applyCtx.open || applyCtx.autoRenamed) return
          var fixed = nextSceneName(base, names)
          if (fixed && fixed !== base) {
            applyCtx.sceneName = fixed
            applyCtx.sceneNameError = ''
            applyCtx.autoRenamed = true
            confirmApply()
          } else {
            applyCtx.sceneNameError = msg || tt('apply_scene_name_conflict')
          }
        })
        return
      }
      G.app.showToast(tf('toast.apply_failed', '应用失败') + ': ' + msg)
    })
}
function selectRepoAndNav(fullName) {
  return G.API.get('/repos/managed')
    .then(function (d) {
      var repos = d.repos || []
      // 统一走 shell 的仓库下拉渲染：组织仓库只显示「组织仓库」，普通仓库按平台分组。
      // 这里不能再手工拼 full_name，否则会把组织仓库的标签覆盖成真实仓库名。
      if (typeof G.app._updateSidebarRepos === 'function') {
        G.app._updateSidebarRepos(repos)
      }
      G.app.switchRepo(fullName)
    })
    .catch(function () {
      G.app.switchRepo(fullName)
    })
}

// ── 场景名称冲突 ──
const conflict = reactive({ open: false, message: '', fullName: '' })
function showConflict(message, fullName) {
  conflict.message = message || ''
  conflict.fullName = fullName || ''
  conflict.open = true
}
function gotoRepoScenes() {
  conflict.open = false
  if (conflict.fullName) selectRepoAndNav(conflict.fullName)
  else G.app.nav('dash')
}

// ── 场景体验 ──
const expConfirm = reactive({ open: false, applied: false, fullName: '', sceneId: 0 })
const expModal = reactive({ open: false, pct: 0, text: '', done: false })
let expTimer = null
const EXP_STEPS = [
  { pct: 10, text: 'templates.progress_checking', def: '检查环境...' },
  { pct: 25, text: 'templates.progress_creating_repo', def: '正在创建 GitCode 仓库...' },
  { pct: 50, text: 'templates.progress_downloading', def: '下载模板代码...' },
  { pct: 70, text: 'templates.progress_pushing', def: '推送代码到仓库...' },
  { pct: 85, text: 'templates.progress_hosting', def: '托管仓库...' },
  { pct: 95, text: 'templates.progress_applying_scene', def: '应用 Loop 配置...' },
]
function stepText(st) {
  var v = G.I18N.t(st.text)
  return v && v !== st.text ? v : st.def
}
function onExperience(s) {
  G.API.get('/scenes/market/' + s.id + '/experience-check')
    .then(function (check) {
      if (check.repo_exists && check.scene_applied) showExpConfirm(s.id, check.full_name, true)
      else if (check.repo_exists) showExpConfirm(s.id, check.full_name, false)
      else doExperience(s.id)
    })
    .catch(function () {
      doExperience(s.id)
    })
}
function showExpConfirm(sceneId, fullName, applied) {
  expConfirm.sceneId = sceneId
  expConfirm.fullName = fullName || ''
  expConfirm.applied = !!applied
  expConfirm.open = true
}
function doExperience(sceneId) {
  expConfirm.open = false
  expModal.open = true
  expModal.done = false
  var step = 0
  function setProgress(pct, text) {
    expModal.pct = pct
    expModal.text = text
  }
  setProgress(EXP_STEPS[0].pct, stepText(EXP_STEPS[0]))
  step = 1
  clearInterval(expTimer)
  expTimer = setInterval(function () {
    if (step < EXP_STEPS.length) {
      setProgress(EXP_STEPS[step].pct, stepText(EXP_STEPS[step]))
      step++
    }
  }, 5000)
  G.API.post('/scenes/market/' + sceneId + '/experience', {}, 300000)
    .then(function (r) {
      clearInterval(expTimer)
      setProgress(100, G.I18N.t('templates.progress_done') || '完成')
      expModal.done = true
      if (r.message) G.app.showToast(r.message)
      var fullName = r.full_name || ''
      setTimeout(function () {
        expModal.open = false
        if (fullName) selectRepoAndNav(fullName)
      }, 800)
    })
    .catch(function (e) {
      clearInterval(expTimer)
      if (e && e.status === 409) {
        expModal.open = false
        showConflict(e.message, e.detail && e.detail.full_name)
      } else {
        setProgress(
          0,
          (G.I18N.t('templates.progress_failed') || '失败') + ': ' + ((e && e.message) || '')
        )
        expModal.done = true
        G.app.showToast(tf('toast.experience_failed', '体验失败') + ': ' + ((e && e.message) || ''))
      }
    })
}
function cancelExperience() {
  if (!expModal.done) clearInterval(expTimer)
  expModal.open = false
}
onBeforeUnmount(function () {
  clearInterval(expTimer)
})

onMounted(function () {
  if (detailId.value) {
    // renderSceneDetail 入口路径：直接进详情（须先设 _currentView，否则 stale 守卫会丢弃加载结果）
    G.window._currentView = 'scene-detail'
    detailLoading.value = true
    detailError.value = ''
    loadDetailData(detailId.value)
  } else {
    loadMarket()
  }
  // popstate 回放 scene-detail（#scene-detail/xx）时重进详情
  var onPop = function (e) {
    if (e.state && e.state.view === 'scene-detail' && e.state.param != null) {
      const normalized = normalizeDetailId(e.state.param)
      if (!normalized) return
      G.window._currentView = 'scene-detail'
      detailId.value = normalized
      detailLoading.value = true
      loadDetailData(detailId.value)
    }
  }
  G.window.addEventListener('popstate', onPop)
  // app.js 每次 nav 都重挂载组件，无需自卸载 listener（壳整体换内容）
})
</script>

<style scoped>
.sm__top {
  margin-bottom: 20px;
  /* 2026-11-16：72% 玻璃叠在 --bg 页面上与背景同色，区块里的卡片没有轮廓；
     改实心亮面 + 发丝描边（与 dashboard 场景详情同口径）。 */
  background: var(--c);
  border: 1px solid var(--hairline);
  border-radius: 18px;
  padding: 24px;
  text-align: center;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04);
}
.sm__seg {
  margin-top: 0;
}
.sm__intro {
  padding: 14px 0 0;
  font-size: 11px;
  color: var(--t3);
  line-height: 1.6;
}
.sm__intro-b {
  color: var(--a);
  font-weight: 600;
}
.sm__intro-line {
  padding: 2px 0;
}
.sm__body {
  text-align: left;
}
.sm__count {
  font-size: 10px;
  font-weight: 400;
  color: var(--t2);
  background: var(--bg);
  padding: 2px 8px;
  border-radius: 8px;
  margin-left: 4px;
}
.sm__q {
  padding: 8px 14px;
  border: 1px solid var(--b);
  border-radius: 10px;
  font-size: 12px;
  outline: none;
  background: var(--bg);
  color: var(--t);
  transition: border-color 0.2s;
  width: 200px;
}
.sm__q:focus {
  border-color: var(--a);
  background: var(--c);
}
.sm__search {
  justify-content: flex-start;
}
.sm__empty {
  padding: 20px;
  text-align: center;
}
.sm__pager {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 12px;
  margin-top: 16px;
  padding: 12px 0;
}
.sm__pginfo {
  font-size: 12px;
  color: var(--t2);
}
.sm__pgsize {
  padding: 4px 8px;
  border-radius: 999px;
  font-size: 11px;
  background: var(--bg);
  color: var(--t);
  outline: none;
}

/* ── 详情页 ── */
.sm__back {
  margin-bottom: 16px;
}
.sm__dhead {
  padding: 28px 32px;
  margin-bottom: 20px;
  border-radius: 18px;
  /* 2026-11-16：72% 玻璃叠在 --bg 页面上与背景同色，区块里的卡片没有轮廓；
     改实心亮面 + 发丝描边（与 dashboard 场景详情同口径）。 */
  background: var(--c);
  border: 1px solid var(--hairline);
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04);
}
.sm__dhead-top {
  display: flex;
  align-items: flex-start;
  gap: 20px;
  margin-bottom: 20px;
}
.sm__dic {
  width: 80px;
  height: 80px;
  border-radius: 18px;
  font-size: 36px;
  overflow: hidden;
}
.sm__dic img {
  width: 100%;
  height: 100%;
  border-radius: inherit;
  object-fit: cover;
}
.sm__dhead-info {
  flex: 1;
  min-width: 0;
}
.sm__dtitle-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
  flex-wrap: wrap;
}
.sm__dtitle-row h2 {
  font-size: 22px;
  font-weight: 700;
  letter-spacing: -0.02em;
}
.sm__dnamepill {
  font-size: 11px;
  color: var(--t3);
  background: var(--bg);
  padding: 3px 10px;
  border-radius: 999px;
  font-weight: 400;
}
.sm__dmeta-row {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.sm__tg10 {
  font-size: 10px;
}
.sm__tg9 {
  font-size: 9px;
}
.sm__tgfeat {
  background: rgba(184, 155, 106, 0.12);
  color: var(--c-sre);
  font-size: 10px;
}
.sm__ddesc {
  font-size: 13px;
  color: var(--t2);
  line-height: 1.6;
}
.sm__dfoot {
  display: flex;
  align-items: center;
  gap: 16px;
  padding-top: 16px;
  border-top: 1px solid var(--bg);
}
.sm__dlike {
  cursor: pointer;
  font-size: 13px;
  color: var(--t2);
  display: flex;
  align-items: center;
  gap: 4px;
}
.sm__drepos {
  font-size: 11px;
  color: var(--t3);
}
.sm__dactions {
  margin-left: auto;
  display: flex;
  align-items: center;
  gap: 8px;
}

.sm__sech {
  margin-bottom: 12px;
}
.sm__sech2 {
  margin: 24px 0 12px;
}
.sm__flow-wrap {
  /* 2026-11-16：72% 玻璃叠在 --bg 页面上与背景同色，区块里的卡片没有轮廓；
     改实心亮面 + 发丝描边（与 dashboard 场景详情同口径）。 */
  background: var(--c);
  border: 1px solid var(--hairline);
  border-radius: 18px;
  padding: 24px;
  margin-bottom: 16px;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04);
}
.sm__flow-grid {
  display: flex;
  gap: 12px;
  overflow-x: auto;
  min-height: 280px;
  scrollbar-width: none;
}
.sm__flow-grid::-webkit-scrollbar {
  display: none;
}
.sm__fcard {
  flex: 1 1 0;
  min-width: 0;
  max-width: 260px;
  min-height: 260px;
  background: color-mix(in srgb, var(--c) 62%, var(--bg));
  border: none;
  border-radius: 18px;
  padding: 16px;
  display: flex;
  flex-direction: column;
  transition: all 0.2s;
  position: relative;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04);
}
.sm__fcard:hover {
  background: color-mix(in srgb, var(--c) 80%, var(--bg));
  box-shadow:
    0 14px 32px rgba(0, 0, 0, 0.14),
    0 3px 8px rgba(0, 0, 0, 0.08);
  transform: translateY(-3px);
}
.sm__fcard--del {
  border: 1px solid var(--r);
  opacity: 0.7;
}
.sm__fcard-top {
  width: 36px;
  height: 4px;
  border-radius: 2px;
  margin-bottom: 12px;
}
.sm__fcard-h {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.sm__fnum {
  width: 22px;
  height: 22px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  display: flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
}
.sm__flabel {
  font-size: 14px;
  font-weight: 600;
  color: var(--t);
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sm__fdel {
  font-size: 9px;
  color: var(--r);
  font-weight: 600;
  flex-shrink: 0;
}
.sm__fdesc {
  font-size: 10px;
  color: var(--t3);
  line-height: 1.5;
  margin-bottom: 10px;
  flex: 1;
  overflow: hidden;
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
}
.sm__fsep {
  height: 1px;
  background: var(--bg);
  margin: 8px 0;
}
.sm__fbox {
  background: var(--bg);
  border-radius: 12px;
  padding: 8px 10px;
  margin-bottom: 8px;
  display: flex;
  flex-direction: column;
  align-items: center;
}
.sm__flbl {
  font-size: 8px;
  color: var(--t3);
  text-transform: uppercase;
  letter-spacing: 0.8px;
  margin-bottom: 3px;
}
.sm__fval {
  font-size: 11px;
  font-weight: 500;
  color: var(--t);
}
.sm__fval--del {
  color: var(--r);
}
.sm__fval--skill {
  color: var(--c-coding);
  cursor: pointer;
}
.sm__feng {
  background: var(--bg);
  border-radius: 12px;
  padding: 8px 10px;
  flex: 1;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
}
.sm__feng-pill {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  background: rgba(52, 199, 89, 0.1);
  color: var(--g);
  font-size: 11px;
  font-weight: 600;
  padding: 4px 12px;
  border-radius: 999px;
}
.sm__farrow {
  font-size: 18px;
  color: var(--c-coding);
  font-weight: 700;
  align-self: center;
  margin: 0 4px;
  flex-shrink: 0;
}

.sm__suite-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
  gap: 12px;
}
.sm__scard {
  background: color-mix(in srgb, var(--c) 62%, var(--bg));
  border: none;
  border-radius: 18px;
  padding: 16px;
  display: flex;
  align-items: flex-start;
  gap: 12px;
  transition: all 0.2s;
  cursor: pointer;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04);
}
.sm__scard:hover {
  background: color-mix(in srgb, var(--c) 80%, var(--bg));
  box-shadow:
    0 14px 32px rgba(0, 0, 0, 0.14),
    0 3px 8px rgba(0, 0, 0, 0.08);
  transform: translateY(-3px);
}
.sm__scard--del {
  border: 1px solid var(--r);
  opacity: 0.7;
}
.sm__snum {
  width: 28px;
  height: 28px;
  border-radius: 999px;
  color: var(--on-accent);
  font-size: 12px;
  display: flex;
  align-items: center;
  justify-content: center;
  font-weight: 700;
  flex-shrink: 0;
}
.sm__sbody {
  flex: 1;
  min-width: 0;
}
.sm__sname {
  font-size: 14px;
  font-weight: 600;
  color: var(--t);
  margin-bottom: 4px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sm__srole {
  font-size: 11px;
  color: var(--t3);
  line-height: 1.5;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.sm__sbadge {
  font-size: 10px;
  font-weight: 600;
  padding: 3px 10px;
  border-radius: 999px;
  flex-shrink: 0;
}

.sm__param-hint {
  font-size: 11px;
  color: var(--t3);
  font-weight: 400;
  margin-left: 8px;
}
.sm__param-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.sm__param-row {
  background: var(--bg);
  border-radius: 14px;
  padding: 12px 16px;
  display: flex;
  align-items: center;
  gap: 12px;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.04);
}
.sm__param-info {
  flex: 1;
  min-width: 0;
}
.sm__param-name-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.sm__param-name {
  background: var(--c-accent-soft);
  color: var(--a);
  font-size: 12px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 6px;
}
.sm__pill {
  font-size: 9px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 999px;
  background: var(--bg);
  color: var(--t3);
}
.sm__pill--sec {
  background: var(--c-danger-soft);
  color: var(--r);
}
.sm__pill--ok {
  background: rgba(52, 199, 89, 0.12);
  color: var(--g);
}
.sm__pill--lang {
  background: color-mix(in srgb, var(--c-coding) 14%, transparent);
  color: var(--c-coding);
}
.sm__param-dv {
  font-size: 9px;
  color: var(--t3);
}
.sm__param-desc {
  font-size: 11px;
  color: var(--t3);
  margin-top: 4px;
  line-height: 1.5;
}

.sm__tpl--remote {
  cursor: pointer;
}
.sm__tpl-row {
  display: flex;
  align-items: center;
  gap: 16px;
  padding: 8px 0;
}
.sm__tpl-ic {
  font-size: 32px;
  flex-shrink: 0;
}
.sm__tpl-info {
  flex: 1;
  min-width: 0;
}
.sm__tpl-name-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
  flex-wrap: wrap;
}
.sm__tpl-name {
  font-size: 15px;
  font-weight: 600;
  color: var(--t);
}
.sm__tpl-stars {
  font-size: 11px;
  color: var(--t3);
}
.sm__tpl-desc {
  font-size: 12px;
  color: var(--t3);
  line-height: 1.5;
}
.sm__tpl-view {
  font-size: 12px;
  color: var(--a);
  font-weight: 500;
  flex-shrink: 0;
  padding: 6px 16px;
  border-radius: 999px;
}

/* ── 弹窗内部 ── */
.sm__form {
  display: flex;
  flex-direction: column;
  gap: 16px;
}
.sm__warn {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px 14px;
  background: var(--c-danger-soft);
  border-radius: 12px;
}
.sm__warn-ic {
  font-size: 18px;
  flex-shrink: 0;
  line-height: 1;
}
.sm__warn-txt {
  font-size: 12px;
  color: var(--t2);
  line-height: 1.6;
}
.sm__hwhint {
  padding: 10px 14px;
  background: var(--c-accent-soft);
  border-radius: 10px;
  font-size: 11px;
  color: var(--t3);
  line-height: 1.6;
}
.sm__hwlink {
  color: var(--a);
  cursor: pointer;
  text-decoration: none;
}
.sm__fld {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.sm__lbl {
  font-size: 12px;
  font-weight: 600;
  color: var(--t3);
}
.sm__row {
  display: flex;
  gap: 8px;
  align-items: center;
}
.sm__f1 {
  flex: 1;
  min-width: 0;
}
.sm__newbranch {
  padding: 8px 0 0;
}
.sm__nbname {
  flex: 1;
  min-width: 0;
  padding: 7px 12px;
  border: 1px solid var(--b);
  border-radius: 10px;
  font-size: 13px;
  outline: none;
  background: var(--bg);
  color: var(--t);
}
.sm__nbref {
  width: 130px;
}
.sm__cf-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.sm__cf {
  display: flex;
  gap: 8px;
  align-items: center;
  flex-wrap: wrap;
}
.sm__cf-key-static {
  flex: 1;
  min-width: 0;
  display: inline-flex;
  flex-direction: column;
  align-items: stretch;
  justify-content: center;
  padding: 7px 12px;
  font-size: 13px;
}
.sm__cf-key-static b {
  font-weight: 600;
  color: var(--t);
  line-height: 1.3;
}
.sm__cf-key-static small {
  font-size: 10px;
  color: var(--t3);
  line-height: 1.3;
  margin-top: 2px;
}
.sm__cf-val {
  flex: 1;
  min-width: 0;
  display: flex;
  gap: 6px;
  align-items: center;
}
.sm__cf-val input {
  flex: 1;
  min-width: 0;
  padding: 7px 12px;
  border: 1px solid var(--b);
  border-radius: 10px;
  font-size: 13px;
  outline: none;
  background: var(--bg);
  color: var(--t);
}
.sm__cf-eye {
  border: 1px solid var(--b);
  background: var(--bg);
  border-radius: 8px;
  width: 30px;
  height: 30px;
  padding: 0;
  font-size: 14px;
  cursor: pointer;
  color: var(--t3);
  flex-shrink: 0;
}
.sm__cf-scope {
  display: inline-flex;
  gap: 2px 8px;
  align-items: center;
  flex-wrap: wrap;
}
.sm__cf-scope-lbl {
  font-size: 11px;
  color: var(--t3);
  display: inline-flex;
  align-items: center;
  gap: 2px;
  white-space: nowrap;
  cursor: pointer;
}
.sm__conf {
  display: flex;
  align-items: flex-start;
  gap: 12px;
  margin-bottom: 4px;
}
.sm__conf-desc {
  font-size: 12px;
  color: var(--t2);
  line-height: 1.6;
}
.sm__exp-txt {
  font-size: 12px;
  color: var(--t2);
  margin-bottom: 6px;
}
.sm__exp-bar {
  height: 6px;
  background: var(--bg);
  border-radius: 999px;
  overflow: hidden;
}
.sm__exp-fill {
  height: 100%;
  background: var(--a);
  border-radius: 999px;
  transition: width 0.4s ease;
}
.sm__exp-pct {
  text-align: right;
  font-size: 10px;
  color: var(--t3);
  margin-top: 3px;
}
.sm {
  min-height: 100%;
}
/* weekly-09：应用弹窗的场景名称输入 */
.sm__scenename {
  width: 100%;
  box-sizing: border-box;
  padding: 8px 12px;
  border: 1px solid var(--b, #e8e8ed);
  border-radius: 10px;
  font-size: 13px;
  outline: none;
  background: var(--bg, #f5f5f7);
}
.sm__scenename:focus {
  border-color: var(--a-text);
  background: var(--c);
}
.sm__nameerr {
  margin-top: 6px;
  font-size: 11px;
  color: var(--r);
  line-height: 1.5;
}
/* Issue #5002：详情加载失败时提供返回/重试入口 */
.sm__derror-actions {
  display: flex;
  gap: 8px;
  margin-top: 10px;
}
/* ── Issue #6577：二轴分类 / 页签 / 赞踩 / 介绍 / 实践 / 留言 ── */
.sm__axis {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  padding: 8px 16px 0;
}
.sm__axis-lbl {
  font-size: 11px;
  color: var(--t3);
  margin-right: 4px;
}
.sm__pill {
  display: inline-flex;
  align-items: center;
  padding: 4px 10px;
  border-radius: 6px;
  border: 1px solid transparent;
  background: transparent;
  color: var(--t2);
  font-size: 11.5px;
  line-height: 1.4;
  cursor: pointer;
}
.sm__pill:hover {
  background: var(--wb-side);
  color: var(--wb-ink);
}
.sm__pill.ac {
  background: var(--wb-side);
  border-color: transparent;
  color: var(--wb-ink);
  font-weight: 600;
}
.sm__tabs {
  display: flex;
  gap: 4px;
  margin: 16px 0 12px;
  border-bottom: 1px solid var(--hairline, #e5e7eb);
}
.sm__tab {
  position: relative;
  padding: 8px 14px;
  font-size: 12px;
  color: var(--t2);
  cursor: pointer;
  border-bottom: 2px solid transparent;
}
.sm__tab.ac {
  color: var(--a);
  border-bottom-color: var(--a);
  font-weight: 600;
}
.sm__tab-badge {
  margin-left: 4px;
  padding: 0 5px;
  border-radius: 8px;
  background: color-mix(in srgb, var(--a) 14%, transparent);
  color: var(--a);
  font-size: 10px;
}
.sm__vote {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 3px 9px;
  border-radius: 999px;
  border: 1px solid transparent;
  color: var(--t2);
  font-size: 11px;
  cursor: pointer;
}
.sm__vote:hover,
.sm__vote.ac {
  background: color-mix(in srgb, var(--a) 12%, transparent);
  color: var(--a);
}
.sm__intro-block {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 14px 16px;
  border: 1px solid var(--hairline, #e5e7eb);
  border-radius: 12px;
  background: var(--c, #fff);
  margin-top: 12px;
}
.sm__intro-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--t1, #111827);
  padding-bottom: 8px;
  border-bottom: 1px solid var(--hairline, #e5e7eb);
}
.sm__intro-h {
  font-size: 12px;
  font-weight: 600;
  color: var(--t1, #111827);
  margin-bottom: 4px;
}
.sm__intro-text {
  font-size: 12px;
  line-height: 1.7;
  color: var(--t2);
  white-space: pre-line;
}
.sm__suite-hint,
.sm__prac-hint {
  font-size: 11px;
  color: var(--t3);
  margin-left: 8px;
}
.sm__prac-hint {
  margin-right: auto;
}
.sm__stories {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.sm__story {
  padding: 14px 16px;
  border: 1px solid var(--hairline, #e5e7eb);
  border-radius: 12px;
  background: var(--c, #fff);
}
.sm__story-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--t1, #111827);
}
.sm__story-meta {
  margin-top: 4px;
  font-size: 11px;
  color: var(--t3);
}
.sm__story-sec {
  display: flex;
  gap: 8px;
  margin-top: 8px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--t2);
}
.sm__story-sec b {
  flex: none;
  color: var(--t3);
  font-weight: 500;
}
.sm__story-useful {
  margin-top: 10px;
  font-size: 11px;
  color: var(--t3);
}
.sm__prac-empty {
  padding: 24px 0;
  text-align: center;
  font-size: 12px;
  color: var(--t3);
}
.sm__cta {
  display: flex;
  align-items: center;
  gap: 14px;
  margin-top: 16px;
  padding: 20px 24px;
  border-radius: 16px;
  border: 1px solid var(--hairline, #e5e7eb);
  background: linear-gradient(135deg, #eef3fd 0%, #f6f7fa 50%, #faf9f6 100%);
}
.sm__cta-ic {
  font-size: 22px;
  color: var(--a);
}
.sm__cta-body {
  flex: 1;
}
.sm__cta-title {
  font-size: 14px;
  font-weight: 600;
  color: var(--t1, #111827);
}
.sm__cta-desc {
  margin-top: 2px;
  font-size: 12px;
  color: var(--t2);
}
.sm__ta {
  width: 100%;
  min-height: 72px;
  padding: 8px 10px;
  border: 1px solid var(--hairline, #e5e7eb);
  border-radius: 8px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--t1, #111827);
  background: var(--bg, #f5f5f7);
  outline: none;
  resize: vertical;
  box-sizing: border-box;
}
.sm__ta:focus {
  border-color: var(--a-text);
  background: var(--c);
}
.sm__comments {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.sm__comment-form {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.sm__comment-actions {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 12px;
}
.sm__hint {
  font-size: 11px;
  color: var(--t3);
}
.sm__comment {
  padding: 10px 14px;
  border: 1px solid var(--hairline, #e5e7eb);
  border-radius: 10px;
  background: var(--c, #fff);
}
.sm__comment-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 6px;
  font-size: 11px;
  color: var(--t3);
}
.sm__comment-head b {
  font-size: 12px;
  color: var(--t1, #111827);
}
.sm__comment-body {
  font-size: 12px;
  line-height: 1.7;
  color: var(--t2);
  white-space: pre-line;
}
.sm__more {
  display: flex;
  justify-content: center;
}

/* Loop 详情页对齐工作台视觉规范：扁平卡片（1px #e7e7e7 / 14px 圆角 / 无阴影）、下划线页签、13px 字阶 */
.sm--detail .sm__dhead {
  margin-bottom: 14px;
  padding: 20px 24px;
  border: 1px solid #e7e7e7;
  border-radius: 14px;
  background: var(--c, #fff);
  box-shadow: none;
}
[data-theme-mode="dark"] .sm--detail .sm__dhead,
[data-theme-mode="dark"] .sm--detail .sm__flow-wrap {
  border-color: var(--wb-line, #ececee);
}
.sm--detail .sm__dhead-top {
  gap: 16px;
  margin-bottom: 16px;
}
.sm--detail .sm__dic {
  width: 56px;
  height: 56px;
  border-radius: 12px;
  font-size: 26px;
}
.sm--detail .sm__dtitle-row {
  gap: 8px;
  margin-bottom: 6px;
}
.sm--detail .sm__dtitle-row h2 {
  margin: 0;
  font-size: 24px;
  font-weight: 700;
  line-height: 1.2;
  letter-spacing: -0.3px;
  color: var(--wb-ink, #1d1d1f);
}
.sm--detail .sm__dnamepill {
  padding: 2px 8px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--wb-ink, #1d1d1f) 7%, var(--c, #fff));
  color: var(--wb-muted, #6e6e73);
  font-size: 11px;
  font-weight: 400;
  line-height: 1.35;
}
.sm--detail .sm__dmeta-row {
  gap: 6px;
  margin-bottom: 8px;
}
.sm--detail :is(.sm__tg10, .sm__tg9, .sm__tgfeat) {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--wb-ink, #1d1d1f) 7%, var(--c, #fff));
  color: var(--wb-muted, #6e6e73);
  font-size: 11px !important;
  font-weight: 400;
  line-height: 1.35;
}
.sm--detail .sm__ddesc {
  font-size: 13px;
  line-height: 1.55;
  color: var(--wb-muted, #6e6e73);
}
.sm--detail .sm__dfoot {
  gap: 12px;
  padding-top: 12px;
  border-top: 1px solid var(--wb-line, #ececee);
}
.sm--detail .sm__vote {
  padding: 3px 8px;
  border-radius: 6px;
  font-size: 12px;
  color: var(--wb-muted, #6e6e73);
}
.sm--detail .sm__vote:hover,
.sm--detail .sm__vote.ac {
  background: var(--wb-hover, #ececee);
  color: var(--wb-ink, #1d1d1f);
}
.sm--detail .sm__drepos {
  font-size: 12px;
  color: var(--wb-subtle, #86868b);
}
.sm--detail .sm__dactions { gap: 8px; }
/* 详情「应用」按钮沿用市场卡片应用钮：墨色实底 28px、6px 圆角 */
#mainView #pageContent .sm--detail .sm__dactions .sm__apply-btn {
  height: 28px !important;
  min-height: 28px !important;
  padding: 0 16px !important;
  border: 0 !important;
  border-radius: 6px !important;
  background: #1c1c1e !important;
  color: #fff !important;
  box-shadow: none !important;
  filter: none !important;
  font-size: 12px !important;
  font-weight: 400 !important;
  line-height: 1 !important;
}
#mainView #pageContent .sm--detail .sm__dactions .sm__apply-btn:not(:disabled):hover {
  border-color: #000 !important;
  background: #000 !important;
  color: #fff !important;
  box-shadow: none !important;
  filter: none !important;
}
.sm--detail .sm__tabs {
  gap: 26px;
  margin: 16px 0 14px;
  padding: 0;
  border-bottom: 1px solid var(--wb-field-line, #ececee);
}
.sm--detail .sm__tab {
  padding: 8px 2px 11px;
  border-bottom: 2px solid transparent;
  color: var(--wb-subtle, #86868b);
  font-size: 13.5px;
  font-weight: 500;
  line-height: 1.55;
}
.sm--detail .sm__tab:hover { color: var(--wb-ink, #1d1d1f); }
.sm--detail .sm__tab.ac {
  color: var(--wb-ink, #1d1d1f);
  font-weight: 600;
  border-bottom-color: var(--wb-ink, #1d1d1f);
  margin-bottom: -1px;
}
.sm--detail .sm__tab-badge {
  margin-left: 6px;
  padding: 0 6px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--wb-ink, #1d1d1f) 7%, var(--c, #fff));
  color: var(--wb-muted, #6e6e73);
  font-size: 11px;
  font-weight: 400;
  line-height: 1.35;
}
.sm--detail .sm__sech { margin: 18px 0 10px; }
.sm--detail .sm__sech h2 {
  margin: 0;
  font-size: 14px !important;
  font-weight: 700 !important;
  line-height: 1.55;
  color: var(--wb-ink, #1d1d1f);
}
.sm--detail .sm__count {
  margin-left: 6px;
  padding: 2px 8px;
  border-radius: 4px;
  background: color-mix(in srgb, var(--wb-ink, #1d1d1f) 7%, var(--c, #fff));
  color: var(--wb-muted, #6e6e73);
  font-size: 11px;
  font-weight: 400;
  line-height: 1.35;
}
.sm--detail .sm__flow-wrap {
  padding: 20px 24px;
  margin-bottom: 14px;
  border: 1px solid #e7e7e7;
  border-radius: 14px;
  background: var(--c, #fff);
  box-shadow: none;
}
.sm--detail .sm__flow-grid {
  gap: 12px;
  min-height: 0;
}
.sm--detail .sm__fcard {
  min-height: 220px;
  padding: 16px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 12px;
  background: var(--c, #fff);
  box-shadow: none;
  transition: border-color 0.14s ease, background-color 0.14s ease;
}
.sm--detail .sm__fcard:hover {
  background: var(--wb-side, #f7f7f8);
  border-color: var(--wb-field-line, #d2d2d7);
  box-shadow: none;
  transform: none;
}
.sm--detail .sm__fcard-top { margin-bottom: 10px; }
.sm--detail .sm__flabel {
  font-size: 13.5px;
  font-weight: 600;
  color: var(--wb-ink, #1d1d1f);
}
.sm--detail .sm__fdesc {
  font-size: 12px;
  line-height: 1.55;
  color: var(--wb-muted, #6e6e73);
}
.sm--detail .sm__fsep {
  background: var(--wb-line, #ececee);
  margin: 8px 0;
}
.sm--detail .sm__fbox,
.sm--detail .sm__feng {
  padding: 8px 10px;
  border-radius: 8px;
  background: var(--wb-side, #f7f7f8);
}
.sm--detail .sm__flbl {
  font-size: 10px;
  font-weight: 600;
  letter-spacing: 0.04em;
  color: var(--wb-muted, #6e6e73);
}
.sm--detail .sm__fval {
  font-size: 12px;
  font-weight: 500;
  color: var(--wb-ink, #1d1d1f);
}
.sm--detail .sm__fval--skill { color: var(--wb-blue, #0071e3); }
.sm--detail .sm__feng-pill {
  padding: 2px 10px;
  border-radius: 999px;
  background: color-mix(in srgb, #1a7f37 10%, var(--c, #fff));
  color: #1a7f37;
  font-size: 11px;
  font-weight: 500;
}
.sm--detail .sm__farrow {
  margin: 0 2px;
  font-size: 16px;
  color: var(--wb-subtle, #86868b);
}
.sm--detail .sm__intro-block {
  margin-top: 16px;
  padding: 16px 0 0;
  gap: 12px;
  border: 0;
  border-top: 1px solid var(--wb-line, #ececee);
  border-radius: 0;
  background: transparent;
}
.sm--detail .sm__intro-h {
  margin-bottom: 4px;
  font-size: 12px;
  font-weight: 600;
  color: var(--wb-muted, #6e6e73);
}
.sm--detail .sm__intro-text {
  font-size: 13px;
  line-height: 1.65;
  color: var(--wb-muted, #6e6e73);
}
.sm--detail .sm__ta {
  min-height: 76px;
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
.sm--detail .sm__ta::placeholder { color: var(--wb-subtle, #86868b); }
.sm--detail .sm__ta:focus {
  border-color: var(--wb-blue, #0071e3);
  background: var(--c, #fff);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.12);
}
.sm--detail .sm__hint {
  font-size: 11.5px;
  color: var(--wb-subtle, #86868b);
}
.sm--detail .sm__prac-empty {
  padding: 20px 0;
  font-size: 12.5px;
  color: var(--wb-subtle, #86868b);
}
.sm--detail .sm__comment {
  padding: 12px 0;
  border: 0;
  border-bottom: 1px solid var(--wb-line, #ececee);
  border-radius: 0;
  background: transparent;
}
.sm--detail .sm__comment:last-child { border-bottom: 0; }
.sm--detail .sm__comment-head {
  font-size: 12px;
  color: var(--wb-subtle, #86868b);
}
.sm--detail .sm__comment-head b {
  font-size: 12px;
  font-weight: 600;
  color: var(--wb-ink, #1d1d1f);
}
.sm--detail .sm__comment-body {
  font-size: 13px;
  line-height: 1.65;
  color: var(--wb-ink, #1d1d1f);
}
.sm--detail .sm__story {
  padding: 14px 16px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 10px;
  background: var(--c, #fff);
}
.sm--detail .sm__story-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--wb-ink, #1d1d1f);
}
.sm--detail .sm__scard {
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 12px;
  background: var(--c, #fff);
  box-shadow: none;
}
.sm--detail .sm__scard:hover {
  background: var(--wb-side, #f7f7f8);
  box-shadow: none;
  transform: none;
}
</style>

<!-- 场景市场弹窗（应用 / 留言 / 分享 / 冲突 / 体验确认 / 体验进度）对齐工作台弹窗规范
     （原型 .modal / .modal-head / .modal-body / .modal-foot / .field）。
     AGModal 经 teleport 挂到 body，外壳只带组件自身 scopeId，scoped 规则命中不了外壳与 AG 控件内部元素，
     因此这些覆盖只能放在非 scoped 块；选择器按弹窗内容块的 .sm__modal 标记限定。 -->
<style>
body .a-modal__mask:has(.sm__modal) {
  background: rgba(0, 0, 0, 0.28);
}
body .a-modal:has(.sm__modal) {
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
body .a-modal:has(.sm__modal) .a-modal__title {
  flex-shrink: 0;
  margin: 0;
  padding: 16px 20px;
  border-bottom: 1px solid var(--wb-line, #ececee);
  color: var(--wb-ink, #1d1d1f);
  font-size: 15px;
  font-weight: 700;
  line-height: 1.55;
}
body .a-modal:has(.sm__modal) .a-modal__body {
  padding: 18px 20px;
  color: var(--wb-ink, #1d1d1f);
  font-size: 13px;
  line-height: 1.55;
}
body .a-modal:has(.sm__modal) .a-modal__footer {
  margin: 0;
  padding: 14px 20px;
  border-top: 1px solid var(--wb-line, #ececee);
  gap: 8px;
  background: var(--c, #fff);
}
/* 弹窗按钮取工作台通用按钮皮肤：32px 高、0 16 内距、10px 圆角、13px/400 字阶 */
body .a-modal:has(.sm__modal) .a-btn {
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
body .a-modal:has(.sm__modal) .a-btn--plain:not(:disabled):hover {
  border-color: var(--wb-btn-line, var(--wb-line, #ececee));
  background: var(--wb-hover, #ececee);
  color: var(--wb-ink, #1d1d1f);
}
body .a-modal:has(.sm__modal) .a-btn--primary {
  border-color: var(--wb-btn-fill, var(--wb-ink, #1d1d1f));
  background: var(--wb-btn-fill, var(--wb-ink, #1d1d1f));
  color: var(--wb-btn-on-fill, #fff);
}
body .a-modal:has(.sm__modal) .a-btn--primary:not(:disabled):hover {
  border-color: var(--wb-btn-fill-hover, #000);
  background: var(--wb-btn-fill-hover, #000);
  color: var(--wb-btn-on-fill, #fff);
}
body .a-modal:has(.sm__modal) .a-btn--danger {
  border-color: var(--wb-btn-danger-line, #f3c2c0);
  background: var(--c, #fff);
  color: var(--wb-btn-danger, #ff3b30);
}
body .a-modal:has(.sm__modal) .a-btn:not(:disabled):active {
  transform: scale(0.98);
}
body .a-modal:has(.sm__modal) .a-btn:disabled {
  opacity: 0.4;
  cursor: not-allowed;
}
body .a-modal:has(.sm__modal) .a-btn:focus-visible {
  outline: 2px solid rgba(0, 113, 227, 0.45);
  outline-offset: 1px;
}
/* 表单字段：12px/600 灰标签 + 白底描边控件（原型 .field） */
body .a-modal:has(.sm__modal) .sm__form {
  gap: 14px;
}
body .a-modal:has(.sm__modal) .sm__fld {
  gap: 5px;
}
body .a-modal:has(.sm__modal) .sm__fld > .a-btn {
  align-self: flex-start;
  margin-top: 2px;
}
body .a-modal:has(.sm__modal) .sm__lbl {
  color: var(--wb-muted, #6e6e73);
  font-size: 12px;
  font-weight: 600;
  line-height: 1.55;
}
body .a-modal:has(.sm__modal) :is(.sm__scenename, .sm__nbname, .sm__cf-val input, .a-select select, .sm__ta) {
  box-sizing: border-box;
  width: 100%;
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
body .a-modal:has(.sm__modal) :is(.sm__scenename, .sm__nbname, .sm__cf-val input, .a-select select, .sm__ta)::placeholder {
  color: var(--wb-subtle, #86868b);
}
body .a-modal:has(.sm__modal) :is(.sm__scenename, .sm__nbname, .sm__cf-val input, .a-select select, .sm__ta):focus {
  border-color: var(--wb-blue, #0071e3);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.12);
  outline: none;
}
body .a-modal:has(.sm__modal) :is(.sm__scenename, .sm__nbname, .sm__cf-val input, .a-select select) {
  min-height: 38px;
}
body .a-modal:has(.sm__modal) .sm__ta {
  min-height: 76px;
  line-height: 1.55;
  resize: vertical;
}
body .a-modal:has(.sm__modal) .a-input--invalid {
  border-color: var(--wb-btn-danger, #ff3b30);
}
body .a-modal:has(.sm__modal) .sm__newbranch {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding-top: 8px;
}
body .a-modal:has(.sm__modal) .sm__newbranch .sm__nbname {
  flex: 1;
  min-width: 0;
  width: auto;
}
body .a-modal:has(.sm__modal) .sm__nbref {
  width: 130px;
}
body .a-modal:has(.sm__modal) .sm__cf-eye {
  box-sizing: border-box;
  width: 38px;
  height: 38px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 8px;
  background: var(--c, #fff);
  color: var(--wb-muted, #6e6e73);
  font-size: 14px;
}
body .a-modal:has(.sm__modal) .sm__cf-key-static {
  padding: 9px 11px;
  font-size: 13px;
}
body .a-modal:has(.sm__modal) .sm__cf-key-static small {
  color: var(--wb-subtle, #86868b);
}
body .a-modal:has(.sm__modal) .sm__cf-scope-lbl {
  color: var(--wb-muted, #6e6e73);
}
body .a-modal:has(.sm__modal) .sm__hwhint {
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 8px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-muted, #6e6e73);
  font-size: 12px;
}
body .a-modal:has(.sm__modal) .sm__hwlink {
  color: var(--wb-blue, #0071e3);
}
body .a-modal:has(.sm__modal) .sm__nameerr {
  color: var(--wb-btn-danger, #ff3b30);
  font-size: 12px;
}
</style>

<style scoped>
/* 二级 Tab（Loop 市场 / 个人 Loop 仓库）：与技能页 .sk__subtab 同构 */
.sm__subtab {
  text-align: left;
  margin-bottom: 14px;
}
.sm__subtab .sm__seg {
  margin-top: 0;
}
.sm__aihint {
  margin-left: 10px;
  font-size: 12px;
  color: var(--t3);
}
</style>

<style scoped>
/* 概览两卡 + 配置要求 + 同步开关 */
.sm__card-wrap {
  border: 1px solid var(--border);
  border-radius: 12px;
  background: var(--card);
  padding: 14px 16px;
}
.sm__reqblock {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px dashed var(--hairline);
}
.sm__reqlist {
  margin: 6px 0 0;
  padding-left: 18px;
  color: var(--t2);
  font-size: 13px;
  line-height: 1.7;
}
.sm__reqdesc {
  color: var(--t3);
}
.sm__reqsecret {
  margin-left: 6px;
  padding: 0 6px;
  border-radius: 6px;
  font-size: 11px;
  font-style: normal;
  color: var(--c-danger);
  background: var(--c-danger-soft);
}
.sm__check {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 13px;
  color: var(--t2);
}
.sm__intro-input {
  margin-top: 6px;
}
</style>

<style scoped>
/* 应用弹窗底部说明：左对齐，紧排在「取消」左侧 */
.sm__foot-hint {
  margin-right: auto;
  align-self: center;
  text-align: left;
  font-size: 12px;
  color: var(--t3);
}
</style>

<style scoped>
/* 编辑信息：与技能详情页同款卡片分区样式（me-* / sk__chip-*） */
.sm__intro-list {
  margin: 2px 0 0;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 13px;
  line-height: 1.7;
  color: var(--t2);
}
.sm__intro-list li {
  list-style: disc;
}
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
.me-cmd-run:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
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
}
.me-i:focus {
  border-color: var(--a);
  box-shadow: 0 0 0 4px var(--c-accent-glow);
}
.me-ta {
  resize: vertical;
  line-height: 1.65;
}
.me-ta--intro {
  min-height: 74px;
}
.me-cnt {
  float: right;
  margin-top: 4px;
  font-size: 10.5px;
  color: var(--c-text-3);
  font-variant-numeric: tabular-nums;
}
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
}
.me-row--ai:hover .me-row-ai,
.me-row--ai:focus-within .me-row-ai {
  opacity: 1;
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
  font-size: 11px;
  background: color-mix(in srgb, var(--a) 10%, transparent);
  border: none;
  color: var(--a);
}
.sk__chip-x {
  cursor: pointer;
}
</style>
