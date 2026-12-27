<template>
  <div class="org">
    <!-- 列表视图 -->
    <template v-if="!modalOnly && !detailId">
      <AGBreadcrumb :items="listCrumbs" />
      <div class="org__bar">
        <h2>{{ createOnly ? t('create.title') : t('title') }}</h2>
        <div class="sp"></div>
        <AGButton v-if="!createOnly" @click="openCreate">{{ t('create_org') }}</AGButton>
      </div>
      <div v-if="!createOnly" class="org__list">
        <div v-if="loading" class="org__hint">{{ t('loading') }}</div>
        <div v-else-if="error" class="org__hint org__hint--err">{{ error }}</div>
        <div v-else-if="!orgs.length" class="org__hint org__hint--center">{{ t('no_orgs') }}</div>
        <AGCard v-for="org in orgs" :key="org.id" class="org__card" @click="openDetail(org.id)">
          <div class="org__icon">🏢</div>
          <div class="org__info">
            <div class="org__name">
              {{ org.name || '' }}
              <span v-if="org.is_personal" class="org__badge">{{ t('badge_personal') }}</span>
              <span v-else-if="org.org_mode === 'legacy'" class="org__badge org__badge--legacy">{{
                t('badge_legacy')
              }}</span>
            </div>
            <div class="org__meta">
              {{ org.slug || '' }} · {{ org.member_count || 0 }} {{ t('members') }}
            </div>
          </div>
          <div :class="['org__role', `role-${org.role}`]">{{ org.role || 'member' }}</div>
        </AGCard>
      </div>
    </template>

    <!-- 详情视图 -->
    <template v-else-if="!modalOnly">
      <AGBreadcrumb :items="detailCrumbs" />
      <div v-if="detailLoading" class="org__hint">{{ t('loading') }}</div>
      <div v-else-if="detailError" class="org__hint org__hint--err">{{ detailError }}</div>
      <template v-else-if="detail">
        <AGCard class="org__dcard">
          <div class="org__dhead">
            <div class="org__dicon">🏢</div>
            <div>
              <div class="org__dname">
                {{ detail.name || '' }}
                <span v-if="detail.is_personal" class="org__badge">{{ t('badge_personal') }}</span>
                <span v-else-if="detail.org_mode === 'legacy'" class="org__badge org__badge--legacy">{{
                  t('badge_legacy')
                }}</span>
              </div>
              <div class="org__meta">{{ detail.slug || '' }}</div>
            </div>
            <AGButton
              v-if="canPermissionSettings"
              class="org__permbtn"
              variant="plain"
              size="sm"
              @click="openPermissionSettings"
            >
              {{ t('detail.permission_settings') }}
            </AGButton>
          </div>
          <div class="org__desc-block">
            <div class="org__desc-label">{{ t('detail.description_label') }}</div>
            <div class="org__desc">{{ detail.description || t('detail.no_description') }}</div>
          </div>
          <div class="org__dmeta">
            {{ t('detail.role_label') }}: {{ detail.role || '' }}
          </div>
          <div v-if="detail.org_mode === 'legacy' && !detail.is_personal" class="org-upgrade">
            <div class="org-upgrade__copy">
              <strong>{{ t('detail.upgrade_title') }}</strong>
              <p>{{ t('detail.upgrade_hint') }}</p>
              <p v-if="upgradeOrgError" class="org-upgrade__err">{{ upgradeOrgError }}</p>
            </div>
            <AGButton
              v-if="canUpgradeOrg"
              size="sm"
              :disabled="upgradingOrg"
              @click="upgradeOrg"
            >
              {{ upgradingOrg ? t('detail.upgrade_running') : t('detail.upgrade_button') }}
            </AGButton>
            <span v-else class="org__meta">{{ t('detail.upgrade_admin_hint') }}</span>
          </div>
        </AGCard>

        <div
          v-if="!detail.is_personal && detail.provision_status === 'failed'"
          class="org__hint org__hint--err"
        >
          <strong>{{ t('detail.provision_failed_title') }}</strong>
          <p>{{ detail.provision_error ? _provisionErrText(detail.provision_error) : t('detail.provision_failed_fallback') }}</p>
          <AGButton
            v-if="canEditOrg"
            size="sm"
            :disabled="retryingProvision"
            @click="retryProvision"
          >
            {{ retryingProvision ? t('detail.provision_retrying') : t('detail.provision_retry') }}
          </AGButton>
        </div>
        <div
          v-else-if="!detail.is_personal && detail.provision_status === 'branches_pending'"
          class="org__hint"
        >
          {{ t('detail.provision_branches_pending') }}
        </div>

        <!-- 仓库地图 + 关联仓库：一个卡片内完成查看能力、进入工作台、跳转平台仓库 -->
        <AGCard v-if="!detail.is_personal" class="org__dcard">
          <div class="org__mhead">
            <h3>
              {{ t('detail.repo_map_title') }}
              <span class="org__meta"
                >({{ repoMapSummary.ready || 0 }}/{{ repoMapSummary.total || 0 }})</span
              >
            </h3>
            <div class="org__mhead-actions">
              <AGButton
                size="sm"
                variant="plain"
                :disabled="!canUseOrgHub"
                @click="openRepoMapSummary"
              >
                {{ t('detail.repo_map_summary_view') }}
              </AGButton>
              <AGButton
                v-if="canUseOrgHub"
                size="sm"
                variant="plain"
                :disabled="mapRunning"
                @click="analyzeAllMap"
              >
                {{ mapRunning ? t('detail.repo_map_analyzing') : t('detail.repo_map_generate') }}
              </AGButton>
              <AGButton v-else-if="canUpgradeOrg" size="sm" :disabled="upgradingOrg" @click="upgradeOrg">
                {{ upgradingOrg ? t('detail.upgrade_running') : t('detail.upgrade_button') }}
              </AGButton>
            </div>
          </div>
          <p class="org-repo-map__hint">{{ t('detail.repo_map_subtitle') }}</p>
          <p
            v-if="mapProgress.analyzing || mapProgress.queued"
            class="org-repo-map__hint"
          >
            {{ t('detail.repo_map_progress', {
              analyzing: mapProgress.analyzing,
              queued: mapProgress.queued,
            }) }}
          </p>
          <p v-if="!canUseOrgHub" class="org-repo-map__hint org-repo-map__hint--legacy">
            {{ t('detail.upgrade_map_hint') }}
          </p>
          <div v-if="!repos.length" class="org__hint">{{ t('detail.repos_empty') }}</div>
          <template v-else>
            <!-- 组织仓库：编排/镜像用，不参与地图分析 -->
            <div v-if="orgRepo" class="org-repo-section org-repo-section--org">
              <div class="org-repo-section__head">
                <span class="org-repo-section__title">{{ t('detail.org_repo_section') }}</span>
                <span class="org__badge org__badge--accent">{{
                  t('workbench.repos.org_repo')
                }}</span>
              </div>
              <div
                class="org-repo org-repo--org"
                role="button"
                tabindex="0"
                @click="openRepoWorkspace(orgRepo)"
                @keydown.enter="openRepoWorkspace(orgRepo)"
              >
                <span class="org-repo__icon" v-html="repoIcon(orgRepo)"></span>
                <span class="org-repo__info">
                  <span class="org-repo__name">{{ repoName(orgRepo) }}</span>
                  <span class="org-repo__meta">{{
                    orgRepo.full_name || orgRepo.repo_key
                  }}</span>
                </span>
                <span class="org-repo__actions" @click.stop>
                  <a
                    class="org-repo__link"
                    :href="repoPageUrl(orgRepo)"
                    target="_blank"
                    rel="noopener"
                  >
                    {{ t('detail.open_repo_page') }} ↗
                  </a>
                </span>
              </div>
            </div>

            <!-- 关联仓库：即使一条都没有也要显示标题与「添加关联仓库」入口 -->
            <div class="org-repo-section">
              <div class="org-repo-section__head">
                <span class="org-repo-section__title"
                  >{{ t('detail.linked_repos_section') }} ({{ linkedRepos.length }})</span
                >
                <AGButton
                  v-if="canManageRepos"
                  size="sm"
                  variant="plain"
                  @click="openBindRepo"
                >
                  ＋ {{ ct('organizations.workbench.repos.picker_add') }}
                </AGButton>
              </div>
              <div v-if="linkedRepos.length" class="org__repolist">
                <div
                  v-for="repo in linkedRepos"
                  :key="repo.repo_key"
                  class="org-repo org-repo--map"
                  role="button"
                  tabindex="0"
                  @click="openRepoWorkspace(repo)"
                  @keydown.enter="openRepoWorkspace(repo)"
                >
                  <span class="org-repo__icon" v-html="repoIcon(repo)"></span>
                  <span class="org-repo__info">
                    <span class="org-repo__name">
                      {{ repoName(repo) }}
                      <span
                        class="org-repo-map__status"
                        :class="'org-repo-map__status--' + ((repoMapItem(repo) || {}).status || 'none')"
                        >{{ mapStatusLabel((repoMapItem(repo) || {}).status) }}</span
                      >
                    </span>
                    <span
                      v-if="(repoMapItem(repo) || {}).purpose"
                      class="org-repo__purpose"
                      >{{ (repoMapItem(repo) || {}).purpose }}</span
                    >
                    <span class="org-repo__meta">{{ repo.full_name || repo.repo_key }}</span>
                    <span class="org-repo-map__branch" @click.stop>
                      <template v-if="canManageRepos && canUseOrgHub">
                        <AGLazySelect
                          :model-value="repo.analysis_branch || ''"
                          :options="bindableBranchList(repo)"
                          :disabled="
                            mapRunning || linkedBranchUpdating[repo.repo_key]
                          "
                          :placeholder="
                            ct('organizations.workbench.repos.picker_branch_placeholder')
                          "
                          :loading="linkedBranchLoading[repo.repo_key]"
                          :loading-text="ct('organizations.workbench.repos.branch_loading')"
                          :empty-text="ct('organizations.workbench.repos.picker_branch_none')"
                          :error="linkedBranchError[repo.repo_key] || ''"
                          @open="loadLinkedBranchOptions(repo)"
                          @update:model-value="changeLinkedRepoBranch(repo, $event)"
                        />
                        <span
                          v-if="linkedBranchTruncated[repo.repo_key] && !linkedBranchLoading[repo.repo_key]"
                          class="org-repo-map__branch-hint"
                          >{{ ct('organizations.workbench.repos.picker_branch_truncated') }}</span
                        >
                        <span
                          v-if="linkedBranchUpdating[repo.repo_key]"
                          class="org-repo-map__branch-hint"
                          >{{ ct('organizations.workbench.repos.branch_switching') }}</span
                        >
                      </template>
                      <template v-else>
                        <span v-if="repo.analysis_branch">{{
                          ct('organizations.workbench.repos.branch_label', {
                            branch: repo.analysis_branch,
                          })
                        }}</span>
                        <span v-else class="org-repo-map__branch--unset">{{
                          ct('organizations.workbench.repos.branch_unset')
                        }}</span>
                      </template>
                    </span>
                    <span
                      v-if="((repoMapItem(repo) || {}).domains || []).length"
                      class="org-repo-map__tags"
                    >
                      <span
                        v-for="d in ((repoMapItem(repo) || {}).domains || []).slice(0, 6)"
                        :key="'tag-' + repo.repo_key + '-' + d"
                        class="org-repo-map__tag"
                        >{{ d }}</span
                      >
                    </span>
                    <span v-if="(repoMapItem(repo) || {}).error" class="org-repo-map__error">{{
                      (repoMapItem(repo) || {}).error
                    }}</span>
                  </span>
                  <span class="org-repo__actions" @click.stop>
                    <a
                      class="org-repo__link"
                      :href="repoPageUrl(repo)"
                      target="_blank"
                      rel="noopener"
                    >
                      {{ t('detail.open_repo_page') }} ↗
                    </a>
                    <AGButton
                      v-if="(repoMapItem(repo) || {}).has_summary"
                      size="sm"
                      variant="plain"
                      @click="openMapSummary(repoMapItem(repo))"
                    >
                      {{ t('detail.repo_map_view') }}
                    </AGButton>
                    <AGButton
                      v-if="canUseOrgHub"
                      size="sm"
                      variant="plain"
                      :disabled="mapRunning"
                      @click="analyzeOneMap(repoMapItem(repo) || { repo_key: repo.repo_key })"
                    >
                      {{
                        (repoMapItem(repo) || {}).has_summary
                          ? t('detail.repo_map_reanalyze')
                          : t('detail.repo_map_analyze')
                      }}
                    </AGButton>
                    <AGButton
                      v-if="canManageRepos"
                      size="sm"
                      variant="plain"
                      @click="openTransfer(repo)"
                    >
                      {{ ct('organizations.workbench.repos.transfer') }}
                    </AGButton>
                    <AGButton
                      v-if="canManageRepos"
                      size="sm"
                      variant="danger"
                      @click="unbindRepo(repo)"
                    >
                      {{ ct('organizations.workbench.repos.unbind') }}
                    </AGButton>
                  </span>
                </div>
              </div>
              <div v-else class="org__repolist-empty">
                {{ ct('organizations.workbench.repos.empty') }}
              </div>
            </div>
          </template>
        </AGCard>

        <AGCard class="org__dcard">
          <div class="org__mhead">
            <h3>{{ t('detail.members_title') }} ({{ members.length }})</h3>
            <AGButton
              v-if="canManageMembers && !detail.is_personal"
              size="sm"
              @click="openAddMember"
            >
              {{ t('detail.add_member') }}
            </AGButton>
          </div>
          <div v-for="m in members" :key="m.user_id" class="org__mrow">
            <div class="org__mavatar">{{ (m.username || '?').charAt(0).toUpperCase() }}</div>
            <div class="org__info">
              <div class="org__mname">{{ m.nickname || m.username || '' }}</div>
              <div class="org__meta">{{ m.username || '' }}</div>
            </div>
            <span :class="['org__role', `role-${m.role}`]">{{ roleName(m.role) }}</span>
            <AGButton
              v-if="canPermissionSettings && !detail.is_personal"
              variant="plain"
              size="sm"
              @click="openMemberPermissions(m.user_id)"
            >
              {{ t('detail.member_permissions') }}
            </AGButton>
            <AGButton
              v-if="detail && detail.role === 'owner' && !detail.is_personal && m.role !== 'owner'"
              variant="plain"
              size="sm"
              @click="transferOrgOwner(m)"
            >
              {{ t('detail.transfer_owner') }}
            </AGButton>
            <AGButton
              v-if="canRemoveMember && m.role !== 'owner'"
              variant="danger"
              size="sm"
              @click="removeMember(m)"
            >
              {{ ct('common.remove') }}
            </AGButton>
          </div>
        </AGCard>

        <AGCard class="org__dcard org__dactions">
          <AGButton
            v-if="canEditOrg"
            variant="plain"
            @click="openEdit"
          >
            {{ t('detail.edit_org') || '编辑组织' }}
          </AGButton>
          <AGButton
            v-if="!detail.is_personal && canDeleteOrg"
            variant="danger"
            @click="deleteOrg"
          >
            {{ t('detail.delete_org') }}
          </AGButton>
          <AGButton :disabled="isCurrentOrg" @click="switchOrg">{{
            isCurrentOrg ? t('detail.current_org') : t('detail.switch_to')
          }}</AGButton>
        </AGCard>
      </template>
    </template>

    <!-- 创建组织弹窗 -->
    <AGModal
      :open="showCreate"
      :title="t('create.title')"
      :close-on-mask="false"
      closable
      :close-label="ct('common.close')"
      size="lg"
      @close="closeCreate"
    >
      <div class="org__form org__form--create">
        <AGInput
          v-model="createForm.name"
          :label="t('create.name_label')"
          :placeholder="t('create.name_placeholder')"
        />
        <AGInput
          v-model="createForm.slug"
          :label="t('create.slug_label')"
          :placeholder="t('create.slug_placeholder')"
        />
        <AGInput
          v-model="createForm.desc"
          :label="t('create.desc_label')"
          :placeholder="t('create.desc_placeholder')"
        />

        <!-- 组织仓库：平台 / 所属空间 / 名称 / 路径 / 可见性（对齐 GitCode/GitHub 建仓页） -->
        <div class="repo-create">
          <div class="repo-create__head">
            <div>
              <div class="repo-create__title">{{ t('create.repo_title') }}</div>
              <div class="repo-create__sub">{{ t('create.repo_subtitle') }}</div>
            </div>
            <span v-if="namespacesLoading" class="org__meta">{{ t('create.repo_loading') }}</span>
          </div>

          <div v-if="namespaceProviders.length" class="repo-create__providers">
            <button
              v-for="p in namespaceProviders"
              :key="p.provider"
              type="button"
              class="repo-plat"
              :class="{
                'repo-plat--active': createForm.repo_provider === p.provider,
                'repo-plat--off': !p.connected,
              }"
              :title="p.connected ? '' : p.error || t('create.repo_unbound')"
              @click="selectProvider(p)"
            >
              <span class="repo-plat__icon" v-html="platformIcon(p.provider)"></span>
              <span class="repo-plat__name">{{ p.name }}</span>
              <span v-if="p.connected" class="repo-plat__acct">
                <img
                  v-if="p.account && p.account.avatar_url"
                  class="repo-plat__avatar"
                  :src="p.account.avatar_url"
                  alt=""
                  referrerpolicy="no-referrer"
                />
                <span v-else class="repo-plat__avatar repo-plat__avatar--txt">{{
                  accountInitial(p.account)
                }}</span>
                <span class="repo-plat__login">{{ p.account && p.account.login }}</span>
              </span>
              <span v-else class="repo-plat__off"
                >{{ t('create.repo_unbound') }} · {{ t('create.repo_bind_action') }}</span
              >
            </button>
          </div>
          <div v-else-if="!namespacesLoading" class="repo-create__empty">
            {{ t('create.repo_no_platform') }}
          </div>

          <template v-if="currentNamespaceProvider">
            <div class="repo-create__field">
              <label>{{ t('create.repo_name_label') }}</label>
              <input
                v-model="createForm.repo_name"
                class="repo-name__input"
                type="text"
                maxlength="100"
                :placeholder="autoRepoName || t('create.repo_name_placeholder')"
                @input="onRepoNameInput"
              />
              <p class="repo-create__hint">{{ t('create.repo_name_hint') }}</p>
            </div>

            <div class="repo-create__field">
              <label>{{ t('create.repo_path_label') }}</label>
              <div class="repo-path">
                <img
                  v-if="currentOwner && currentOwner.avatar_url"
                  class="repo-path__avatar"
                  :src="currentOwner.avatar_url"
                  alt=""
                  referrerpolicy="no-referrer"
                />
                <span v-else class="repo-path__avatar repo-path__avatar--txt">{{
                  accountInitial(currentOwner)
                }}</span>
                <select v-model="createForm.repo_owner" class="repo-path__owner">
                  <optgroup
                    v-if="personalNamespaces.length"
                    :label="t('create.repo_owner_personal')"
                  >
                    <option
                      v-for="ns in personalNamespaces"
                      :key="'u-' + ns.login"
                      :value="ns.login"
                    >
                      {{ ns.login }}（{{ t('create.repo_owner_personal_tag') }}）
                    </option>
                  </optgroup>
                  <optgroup
                    v-if="orgNamespaces.length"
                    :label="t('create.repo_owner_orgs')"
                  >
                    <option v-for="ns in orgNamespaces" :key="'o-' + ns.login" :value="ns.login">
                      {{ ns.name || ns.login }}（{{ ns.login }}）
                    </option>
                  </optgroup>
                  <optgroup
                    v-if="unknownNamespaces.length"
                    :label="t('create.repo_owner_unknown')"
                  >
                    <option
                      v-for="ns in unknownNamespaces"
                      :key="'x-' + ns.login"
                      :value="ns.login"
                      disabled
                    >
                      {{ ns.name || ns.login }}（{{ t('create.repo_owner_unknown_tag') }}）
                    </option>
                  </optgroup>
                  <option v-if="!providerNamespaces.length" value="" disabled>
                    {{ t('create.repo_owner_none') }}
                  </option>
                </select>
                <p
                  v-if="providerNamespaces.length && !personalNamespaces.length && orgNamespaces.length"
                  class="repo-path__hint"
                >
                  {{ t('create.repo_owner_no_personal') }}
                </p>
                <span class="repo-path__sep">/</span>
                <input
                  v-if="createForm.repo_provider === 'gitcode'"
                  v-model="createForm.repo_path"
                  class="repo-path__input"
                  type="text"
                  maxlength="100"
                  :placeholder="createForm.repo_name || autoRepoName"
                  @input="repoPathTouched = true"
                />
                <span v-else class="repo-path__fixed">{{
                  createForm.repo_name || autoRepoName || 'repo-name'
                }}</span>
              </div>
              <p class="repo-create__hint">
                {{
                  createForm.repo_provider === 'gitcode'
                    ? t('create.repo_path_hint')
                    : t('create.repo_path_github_hint')
                }}
              </p>
            </div>

            <div class="repo-create__field">
              <label>{{ t('create.repo_visibility_label') }}</label>
              <div class="repo-vis">
                <button
                  type="button"
                  class="repo-vis__opt"
                  :class="{ 'repo-vis__opt--active': createForm.repo_private }"
                  @click="createForm.repo_private = true"
                >
                  <span class="repo-vis__ic">🔒</span>
                  <span class="repo-vis__txt">
                    <b>{{ t('create.repo_private') }}</b>
                    <em>{{ t('create.repo_private_desc') }}</em>
                  </span>
                </button>
                <button
                  type="button"
                  class="repo-vis__opt"
                  :class="{ 'repo-vis__opt--active': !createForm.repo_private }"
                  @click="createForm.repo_private = false"
                >
                  <span class="repo-vis__ic">🌐</span>
                  <span class="repo-vis__txt">
                    <b>{{ t('create.repo_public') }}</b>
                    <em>{{ t('create.repo_public_desc') }}</em>
                  </span>
                </button>
              </div>
            </div>

          </template>

          <p v-if="!createForm.repo_provider" class="repo-create__hint repo-create__hint--warn">
            {{ t('create.repo_auto_hint') }}
          </p>
        </div>
      </div>
      <template #footer>
        <AGButton size="md" variant="plain" @click="closeCreate">{{ ct('common.cancel') }}</AGButton>
        <AGButton size="md" :disabled="creating" @click="createOrg">
          {{ creating ? t('create.creating') : t('create.confirm') }}
        </AGButton>
      </template>
    </AGModal>

    <!-- 添加成员弹窗 -->
    <AGModal :open="showAddMember" :title="t('add_member.title')" @close="showAddMember = false">
      <div class="org__form">
        <div class="org__field">
          <label>{{ t('add_member.username_label') }}</label>
          <div class="org__suggest-wrap">
            <input
              v-model="addMemberForm.username"
              :placeholder="t('add_member.username_placeholder')"
              @input="searchUsers"
            />
            <div v-if="suggestions.length" class="org__suggest">
              <div
                v-for="u in suggestions"
                :key="u.id"
                class="org__suggest-item"
                @click="pickUser(u)"
              >
                <span class="org__suggest-name">{{ u.username || '' }}</span>
                <span v-if="u.nickname" class="org__meta">{{ u.nickname }}</span>
              </div>
            </div>
          </div>
        </div>
        <div class="org__field">
          <label>{{ t('add_member.role_label') }}</label>
          <AGSelect v-model="addMemberForm.role" :options="roleOpts" />
        </div>
        <div v-if="canGrantRoles && customRoles.length" class="org__field">
          <label>{{ t('add_member.additional_label') }}</label>
          <div class="org__custom-roles">
            <label v-for="r in customRoles" :key="r.code" class="org__custom-role">
              <input v-model="addMemberForm.additional_roles" type="checkbox" :value="r.code" />
              <span>{{ r.name_zh || r.name_en || r.code }}</span>
            </label>
          </div>
        </div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="showAddMember = false">{{
          ct('common.cancel')
        }}</AGButton>
        <AGButton size="sm" :disabled="addingMember" @click="addMember">
          {{ addingMember ? t('add_member.adding') : t('add_member.confirm') }}
        </AGButton>
      </template>
    </AGModal>

    <!-- 添加成员后的权限引导 -->
    <AGModal :open="memberSetup.open" :title="t('detail.member_setup.title')" @close="memberSetup.open = false">
      <p class="tx t2">
        {{ t('detail.member_setup.body', { name: memberSetup.username, role: roleName(memberSetup.role) }) }}
        <template v-if="memberSetup.role === 'member'">{{ t('detail.member_setup.hint') }}</template>
      </p>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="memberSetup.open = false">{{ t('detail.member_setup.later') }}</AGButton>
        <AGButton size="sm" @click="configureNewMemberPermissions">{{ t('detail.member_setup.configure') }}</AGButton>
      </template>
    </AGModal>
    <AGModal :open="showEdit" :title="t('detail.edit_org') || '编辑组织'" @close="showEdit = false">
      <div class="org__form">
        <AGInput v-model="editForm.name" :label="t('create.name_label') || '名称'" />
        <div class="org__field">
          <label>{{ t('create.desc_label') || '描述' }}</label>
          <textarea v-model="editForm.description" rows="2"></textarea>
        </div>
        <div v-if="!editForm.isPersonal" class="org__form-row">
          <AGInput
            v-model="editForm.max_repos"
            :label="t('detail.repo_limit') || '仓库上限'"
            type="number"
          />
        </div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="showEdit = false">{{
          ct('common.cancel') || '取消'
        }}</AGButton>
        <AGButton size="sm" @click="saveEdit">{{ ct('common.save') || '保存' }}</AGButton>
      </template>
    </AGModal>

    <AGModal
      :open="showBindRepo"
      :title="ct('organizations.workbench.repos.picker_title')"
      @close="showBindRepo = false"
    >
      <div class="org__form">
        <input
          v-model="bindRepoSearch"
          class="org-bind__search"
          type="text"
          :placeholder="ct('organizations.workbench.repos.picker_search')"
        />
        <div v-if="bindRepoInventoryBanner()" class="org__hint">
          {{ bindRepoInventoryBanner() }}
        </div>
        <div class="org-bind__list">
          <div v-if="bindRepoLoading" class="org__hint">
            {{ t('loading') }}
          </div>
          <div v-else-if="!filteredBindRepos.length" class="org__hint">
            {{
              bindRepoInventory.reason ||
                ct('organizations.workbench.repos.picker_empty')
            }}
          </div>
          <div
            v-for="r in filteredBindRepos"
            :key="r.repo_key"
            class="org-bind__item"
          >
            <label class="org-bind__main">
              <input
                type="checkbox"
                :checked="bindRepoSelected.includes(r.repo_key)"
                :disabled="isBindRepoDisabled(r)"
                @change="toggleBindRepo(r.repo_key)"
              />
              <span class="org-bind__info">
                <span class="org-bind__name">{{ r.full_name || r.repo_key }}</span>
                <span class="org-bind__meta">{{ r.repo_key }}</span>
                <span v-if="r.reason || !r.hosted" class="org-bind__meta">{{
                  r.reason ||
                    ct('organizations.workbench.repos.picker_unhosted_hint')
                }}</span>
              </span>
              <span v-if="!r.hosted" class="org__badge">{{
                ct('organizations.workbench.repos.picker_unhosted')
              }}</span>
              <span
                v-else-if="r.state === 'hosted_other_org'"
                class="org__badge"
              >{{ ct('organizations.workbench.repos.picker_hosted_other_org') }}</span>
              <span v-else-if="r.from_personal" class="org__badge">{{
                ct('organizations.workbench.repos.picker_from_personal')
              }}</span>
            </label>
            <span v-if="r.bindable !== false" class="org-bind__branch">
              <span class="org-bind__branch-label">{{
                ct('organizations.workbench.repos.picker_branch')
              }}</span>
              <AGLazySelect
                :model-value="bindRepoBranches[r.repo_key] || ''"
                :options="bindRepoBranchList(r)"
                :placeholder="ct('organizations.workbench.repos.picker_branch_placeholder')"
                :loading="bindRepoBranchLoading[r.repo_key]"
                :loading-text="ct('organizations.workbench.repos.picker_branch_loading')"
                :empty-text="ct('organizations.workbench.repos.picker_branch_none')"
                :error="bindRepoBranchError[r.repo_key] || ''"
                @open="loadBindRepoBranches(r.repo_key)"
                @update:model-value="setBindRepoBranch(r, $event)"
              />
            </span>
          </div>
        </div>
        <div class="org__meta">
          {{ ct('organizations.workbench.repos.picker_count', { n: bindRepoSelected.length }) }}
        </div>
        <div class="org__meta">
          {{ ct('organizations.workbench.repos.picker_branch_hint') }}
        </div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="showBindRepo = false">{{
          ct('common.cancel')
        }}</AGButton>
        <AGButton
          size="sm"
          :disabled="bindRepoSubmitting || !bindRepoSelectionReady"
          @click="submitBindRepos"
        >
          {{
            bindRepoSubmitting
              ? ct('organizations.workbench.repos.picker_binding')
              : ct('organizations.workbench.repos.picker_confirm')
          }}
        </AGButton>
      </template>
    </AGModal>

    <AGModal
      :open="showTransfer"
      :title="ct('organizations.workbench.repos.transfer_title')"
      @close="showTransfer = false"
    >
      <div class="org__form">
        <p class="org__hint">
          {{
            ct('organizations.workbench.repos.transfer_confirm', {
              name:
                (transferRepoRow && (transferRepoRow.full_name || transferRepoRow.repo_key)) || '',
            })
          }}
        </p>
        <div class="org__field">
          <label>{{ ct('organizations.workbench.repos.transfer') }}</label>
          <AGSelect
            v-model="transferTargetId"
            :options="transferOrgOptions"
            :placeholder="ct('organizations.workbench.repos.transfer_target_required')"
          />
        </div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="showTransfer = false">{{
          ct('common.cancel')
        }}</AGButton>
        <AGButton size="sm" :disabled="transferring" @click="submitTransfer">
          {{ ct('organizations.workbench.repos.transfer') }}
        </AGButton>
      </template>
    </AGModal>

    <BindDialog
      :open="showBindProvider"
      :provider="bindProviderTarget"
      :allow-pat="true"
      :already-bound="false"
      :providers="authProviders"
      @close="showBindProvider = false"
      @bound="onProviderBound"
    />

    <AGModal
      :open="showMapSummary"
      :title="mapSummaryTitle"
      @close="showMapSummary = false"
    >
      <div class="org-cap">
        <div class="org-cap__intro">
          <div class="org-cap__purpose">{{ mapSummary.purpose || ct('organizations.workbench.map_summary.purpose_empty') }}</div>
          <div class="org-cap__meta">
            <span v-if="mapConfidencePct">{{ ct('organizations.workbench.map_summary.confidence', { pct: mapConfidencePct }) }}</span>
            <span v-if="mapAnalyzedText">{{ ct('organizations.workbench.map_summary.updated_at', { time: mapAnalyzedText }) }}</span>
          </div>
        </div>

        <section v-if="mapCoreFunctions.length" class="org-cap__section">
          <div class="org-cap__label">{{ ct('organizations.workbench.map_summary.capabilities') }}</div>
          <ul class="org-cap__list">
            <li v-for="item in mapCoreFunctions" :key="'cap-' + item.name">
              <strong>{{ item.name }}</strong>
              <template v-if="item.description">：{{ item.description }}</template>
              <div v-if="item.task_examples && item.task_examples.length" class="org-cap__hint">
                {{ ct('organizations.workbench.map_summary.typical_tasks') }}：{{
                  item.task_examples.slice(0, 2).join('；')
                }}
              </div>
            </li>
          </ul>
        </section>

        <section v-if="mapResponsibilitiesVisible" class="org-cap__section">
          <div class="org-cap__label">
            {{ ct('organizations.workbench.map_summary.responsibilities') }}
          </div>
          <ul class="org-cap__list">
            <li v-if="mapCoreResponsibilities.owns.length">
              <strong>{{ ct('organizations.workbench.map_summary.owns') }}：</strong
              >{{ mapCoreResponsibilities.owns.join('、') }}
            </li>
            <li v-if="mapCoreResponsibilities.notOwns.length">
              <strong>{{ ct('organizations.workbench.map_summary.not_owns') }}：</strong
              >{{ mapCoreResponsibilities.notOwns.join('、') }}
            </li>
            <li v-if="mapCoreResponsibilities.role">
              <strong>{{ ct('organizations.workbench.map_summary.role') }}：</strong
              >{{ mapCoreResponsibilities.role }}
            </li>
          </ul>
        </section>

        <section v-if="mapOtherCapabilities.length" class="org-cap__section">
          <div class="org-cap__label">
            {{ ct('organizations.workbench.map_summary.other_capabilities') }}
          </div>
          <div class="org-cap__chips">
            <span v-for="item in mapOtherCapabilities" :key="'other-' + item">{{ item }}</span>
          </div>
        </section>

        <div
          v-if="!mapCoreFunctions.length && !mapResponsibilitiesVisible"
          class="org-cap__empty"
        >
          {{ ct('organizations.workbench.map_summary.empty') }}
        </div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="showMapSummary = false">
          {{ ct('common.close') }}
        </AGButton>
        <a
          v-if="mapSummaryUrl"
          class="org-repo__link org-repo__link--btn"
          :href="mapSummaryUrl"
          target="_blank"
          rel="noopener"
        >
          {{ t('detail.repo_map_open_file') }} ↗
        </a>
      </template>
    </AGModal>

    <AGModal
      :open="showRepoMapSummary"
      :title="t('detail.repo_map_summary_title')"
      @close="showRepoMapSummary = false"
    >
      <div class="org-cap">
        <div class="org-cap__intro">
          <div class="org-cap__purpose">{{ t('detail.repo_map_summary_intro') }}</div>
          <div class="org-cap__meta">
            <span>{{ t('detail.repo_map_summary_coverage', {
              ready: repoMapSummaryData.summary?.ready || 0,
              total: repoMapSummaryData.summary?.total || 0,
            }) }}</span>
            <span v-if="repoMapSummaryData.branch">
              {{ t('detail.repo_map_summary_branch', { branch: repoMapSummaryData.branch }) }}
            </span>
          </div>
        </div>
        <div class="org-summary__repos">
          <div
            v-for="item in repoMapSummaryData.repos || []"
            :key="'summary-' + item.repo_key"
            class="org-summary__repo"
          >
            <div class="org-summary__repo-head">
              <span class="org-summary__repo-name">{{
                item.full_name || item.repo_key
              }}</span>
              <span
                class="org-repo-map__status"
                :class="'org-repo-map__status--' + summaryRepoStatus(item)"
                >{{ mapStatusLabel(summaryRepoStatus(item)) }}</span
              >
            </div>
            <div class="org-summary__repo-purpose">
              {{ item.purpose || t('detail.repo_map_no_purpose') }}
            </div>
            <div v-if="summaryCoreNames(item).length" class="org-summary__repo-purpose">
              {{ ct('organizations.workbench.map_summary.capabilities') }}：{{
                summaryCoreNames(item).join('、')
              }}
            </div>
            <div v-if="summaryResponsibilityText(item)" class="org-summary__repo-purpose">
              {{ ct('organizations.workbench.map_summary.responsibilities') }}：{{
                summaryResponsibilityText(item)
              }}
            </div>
          </div>
        </div>
      </div>
      <template #footer>
        <AGButton size="sm" variant="plain" @click="showRepoMapSummary = false">
          {{ ct('common.close') }}
        </AGButton>
        <a
          v-if="repoMapSummaryData.url"
          class="org-repo__link org-repo__link--btn"
          :href="repoMapSummaryData.url"
          target="_blank"
          rel="noopener"
        >
          {{ t('detail.repo_map_summary_open') }} ↗
        </a>
      </template>
    </AGModal>
  </div>
</template>

<script setup>
import { computed, onUnmounted, reactive, ref, watch } from 'vue'
import {
  VISIBLE,
  HIDDEN,
  projectionKey,
  projectEffective,
  fetchEffective,
  subjectRef,
} from '@/lib/authzProjection.js'
import AGCard from '@/components/ui/AGCard.vue'
import AGButton from '@/components/ui/AGButton.vue'
import AGBreadcrumb from '@/components/ui/AGBreadcrumb.vue'
import AGModal from '@/components/ui/AGModal.vue'
import AGInput from '@/components/ui/AGInput.vue'
import AGSelect from '@/components/ui/AGSelect.vue'
import AGLazySelect from '@/components/ui/AGLazySelect.vue'
import BindDialog from '@/components/BindDialog.vue'

const G = globalThis

const props = defineProps({
  // 组织管理列表页不再作为入口：从右上角「管理」直接进入某个组织的详情。
  initialDetailId: { type: [String, Number], default: null },
  // 从组织下拉「＋ 创建组织」进入时，直接打开创建弹窗，不展示列表页。
  initialCreate: { type: Boolean, default: false },
  // 全局悬浮创建弹窗模式：只渲染弹窗，不渲染组织列表/详情（供任意页面直接打开）。
  modalOnly: { type: Boolean, default: false },
})
const emit = defineEmits(['close', 'created'])
const currentOrgId = computed(() => {
  try {
    return localStorage.getItem('current_org_id') || ''
  } catch (e) {
    return ''
  }
})
const isCurrentOrg = computed(
  () => !!detailId.value && String(detailId.value) === String(currentOrgId.value)
)

const orgs = ref([])
const loading = ref(true)
const error = ref('')
const detailId = ref(props.initialDetailId ? String(props.initialDetailId) : null)
const createOnly = computed(() => !!props.initialCreate && !detailId.value)
const detail = ref(null)
// 组织操作的能力码：服务端 PEP 是唯一授权点，这里只决定按钮显隐；
// effective 未返回/失败一律按隐藏处理，切组织按 subject+capability+scope 重取。
const ORG_ACCESS_CAPABILITIES = [
  'org.member.grant',
  'org.member.remove',
  'org.role.grant',
  'org.settings.write',
  'org.settings.delete',
  'org.repo.create',
]
const orgAccess = ref({})
const orgAccessCache = new Map()
let orgAccessGeneration = 0
const canManageMembers = computed(() => orgAccess.value['org.member.grant'] === VISIBLE)
const canGrantRoles = computed(() => orgAccess.value['org.role.grant'] === VISIBLE)
const canPermissionSettings = computed(() => canGrantRoles.value || canManageMembers.value)
const customRoles = ref([])
function openPermissionSettings() {
  if (!detailId.value) return
  try { G.window.localStorage.setItem('current_org_id', String(detailId.value)) } catch (e) { /* ignore */ }
  G.app.nav('permissions', 'org')
}
function openMemberPermissions(userId) {
  if (!userId) return
  try {
    G.window.localStorage.setItem('current_org_id', String(detailId.value || ''))
    G.window.localStorage.setItem('permission_preselect_member', String(userId))
  } catch (e) { /* ignore */ }
  G.app.nav('permissions', 'org')
}
function configureNewMemberPermissions() {
  const userId = memberSetup.userId
  memberSetup.open = false
  openMemberPermissions(userId)
}
const canRemoveMember = computed(() => orgAccess.value['org.member.remove'] === VISIBLE)
const canEditOrg = computed(() => orgAccess.value['org.settings.write'] === VISIBLE)
const canDeleteOrg = computed(() => orgAccess.value['org.settings.delete'] === VISIBLE)
const canManageRepos = computed(
  () =>
    !!detail.value &&
    !detail.value.is_personal &&
    orgAccess.value['org.repo.create'] === VISIBLE,
)
function currentUserId() {
  try {
    const token = localStorage.getItem('token') || ''
    const part = token.split('.')[1]
    if (!part) return ''
    const b64 = part.replace(/-/g, '+').replace(/_/g, '/')
    return String(JSON.parse(decodeURIComponent(escape(window.atob(b64)))).sub || '')
  } catch (e) {
    return ''
  }
}
async function orgCan(capability, orgId) {
  const uid = currentUserId()
  if (!uid || !orgId) return false
  const subject = subjectRef(uid)
  const scope = 'org:' + orgId
  const key = projectionKey(subject, capability, scope)
  if (orgAccessCache.has(key)) return orgAccessCache.get(key) === VISIBLE
  const decision = await fetchEffective((url) => G.API.get(url), {
    subject,
    capability,
    scope,
  })
  const state = projectEffective(decision)
  // 失败结果不缓存：下一次进入同一组织重新判定，避免一次抖动永久隐藏。
  if (!decision.error) orgAccessCache.set(key, state)
  return state === VISIBLE
}
async function loadOrgAccess(orgId) {
  const generation = ++orgAccessGeneration
  orgAccess.value = {}
  const states = {}
  await Promise.all(
    ORG_ACCESS_CAPABILITIES.map(async (capability) => {
      states[capability] = (await orgCan(capability, orgId)) ? VISIBLE : HIDDEN
    }),
  )
  if (generation !== orgAccessGeneration) return
  orgAccess.value = states
}
const members = ref([])
const repos = ref([])
const repoMap = ref([])
const repoMapSummary = ref({ total: 0, ready: 0, coverage: 0 })
const linkedBranchOptions = ref({})
const linkedBranchLoading = ref({})
const linkedBranchUpdating = ref({})
const linkedBranchError = ref({})
const linkedBranchTruncated = ref({})
const mapBusy = ref(false)
const upgradingOrg = ref(false)
const upgradeOrgError = ref('')
// 历史组织没有组织中枢：分析/下派入口必须先升级，不能用普通分析按钮硬试。
const canUseOrgHub = computed(() => {
  // 滚动升级兼容：旧后端不返回 capabilities 时保持原有入口，不要把分析入口误隐藏。
  if (!detail.value || !detail.value.capabilities) return true
  return !!detail.value.capabilities.org_pipeline
})
const canUpgradeOrg = computed(
  () =>
    !!(detail.value && detail.value.upgrade_required && !detail.value.is_personal) &&
    canEditOrg.value
)
// 只要还有任一仓库在排队/分析中，所有「分析」按钮都必须置灰
// （后端 run 接口本身也是全局串行的，前端不能只在当前点击后短暂禁用）。
const mapRunning = computed(
  () =>
    mapBusy.value ||
    repoMap.value.some((x) => {
      const st = repoMapStatus(x)
      return st === 'queued' || st === 'analyzing'
    })
)
// 进度摘要：把"分析中/排队中"从逐仓库状态汇总出来，用户不用逐行找。
const mapProgress = computed(() => {
  var analyzing = 0
  var queued = 0
  ;(repoMap.value || []).forEach(function (x) {
    var st = repoMapStatus(x)
    if (st === 'analyzing') analyzing++
    else if (st === 'queued') queued++
  })
  return { analyzing: analyzing, queued: queued }
})
const retryingProvision = ref(false)
const showBindProvider = ref(false)
const bindProviderTarget = ref('')
const authProviders = ref([])
const showTransfer = ref(false)
const transferRepoRow = ref(null)
const transferTargetId = ref('')
const transferOrgs = ref([])
const transferring = ref(false)
const transferOrgOptions = computed(() =>
  (transferOrgs.value || []).map((o) => ({
    value: String(o.id),
    label: o.name || o.slug || String(o.id),
  }))
)
const showBindRepo = ref(false)
const bindRepoLoading = ref(false)
const bindRepoOptions = ref([])
// Issue #5231：组织仓库清单同步状态（区分「未同步/权限不足/确实没有」与空列表）
const bindRepoInventory = ref({})
const bindRepoSearch = ref('')
const bindRepoSelected = ref([])
const bindRepoSubmitting = ref(false)
const bindRepoBranches = ref({})
const bindRepoBranchOptions = ref({})
const bindRepoBranchLoading = ref({})
const bindRepoBranchError = ref({})
const bindRepoBranchTruncated = ref({})
const showMapSummary = ref(false)
const mapSummaryTitle = ref('')
const mapSummary = ref({})
const mapSummaryUrl = ref('')
const showRepoMapSummary = ref(false)
const repoMapSummaryData = ref({})
const detailLoading = ref(false)
const detailError = ref('')
const showCreate = ref(false)
const showAddMember = ref(false)
const memberSetup = reactive({ open: false, username: '', userId: '', role: 'member' })
const showEdit = ref(false)
const creating = ref(false)
const addingMember = ref(false)
const suggestions = ref([])
const roleOpts = [
  { value: 'member', label: t('add_member.role_member') },
  { value: 'admin', label: t('add_member.role_admin') },
]
// 成员表 role 与权限 bundle 一一对应，列表展示权限侧编码
const ROLE_BUNDLE = { owner: 'org-owner', admin: 'org-admin', member: 'org-member' }
function bundleRole(role) {
  return ROLE_BUNDLE[role] || role || ''
}
function roleName(role) {
  if (role === 'owner') return t('detail.role_owner')
  if (role === 'admin') return t('detail.role_admin')
  if (role === 'member') return t('detail.role_member')
  return role || ''
}
const createForm = reactive({
  name: '',
  slug: '',
  desc: '',
  repo_provider: '',
  repo_owner: '',
  repo_name: '',
  repo_path: '',
  repo_private: true,
})
const namespaceProviders = ref([])
const namespacesLoading = ref(false)
const repoNameTouched = ref(false)
const repoPathTouched = ref(false)
const addMemberForm = reactive({ username: '', role: 'member', additional_roles: [] })
const editForm = reactive({
  name: '',
  description: '',
  // 五源注释：1.来源=组织最大仓库数默认值 2.约束=后端 org max_repos 列 3.影响=新组织初始上限 4.回退=后端可覆盖 5.定案=<undecided: 需产品确认默认>
  max_repos: Number(import.meta.env.VITE_ORG_DEFAULT_MAX_REPOS) || null,  // null=无默认，用户须填 // <undecided: pending-values>
  isPersonal: false,
})

function t(key, params) {
  return G.I18N.t('organizations.' + key, params)
}
function ct(key, params) {
  return G.I18N.t(key, params)
}
roleOpts[0].label = t('add_member.role_member')
roleOpts[1].label = t('add_member.role_admin')

// ── 组织仓库创建：平台账号 / 所属空间 ──
function platformIcon(provider) {
  return typeof G.platformIcon === 'function' ? G.platformIcon(provider, 16) : ''
}
function accountInitial(account) {
  const name = (account && (account.login || account.name)) || '?'
  return String(name).charAt(0).toUpperCase()
}
function repoProvider(repo) {
  const key = String((repo && repo.repo_key) || '')
  const i = key.indexOf(':')
  return i > 0 ? key.slice(0, i) : 'gitcode'
}
function repoIcon(repo) {
  return typeof G.platformIcon === 'function' ? G.platformIcon(repoProvider(repo), 16) : '📦'
}
function repoPageUrl(repo) {
  if (repo && repo.web_url) return repo.web_url
  const key = String((repo && repo.repo_key) || '')
  const provider = repoProvider(repo)
  const fullName =
    String((repo && repo.full_name) || '').trim() || key.split(':').slice(-1)[0]
  if (!fullName) return '#'
  const url =
    typeof G.platformRepoUrl === 'function' ? G.platformRepoUrl(provider, fullName) : ''
  return url || '#'
}
const orgRepo = computed(() => repos.value.find((r) => !!r.is_org_repo) || null)
const linkedRepos = computed(() => repos.value.filter((r) => !r.is_org_repo))
const repoMapRows = computed(() => repoMap.value || [])
const filteredBindRepos = computed(() => {
  const q = String(bindRepoSearch.value || '').trim().toLowerCase()
  return (bindRepoOptions.value || []).filter((r) => {
    if (!q) return true
    return (
      String(r.full_name || '').toLowerCase().includes(q) ||
      String(r.repo_key || '').toLowerCase().includes(q)
    )
  })
})
const bindRepoSelectionReady = computed(() => {
  if (!bindRepoSelected.value.length) return false
  return bindRepoSelected.value.every(
    (key) => !bindRepoBranchLoading.value[key] && !!bindRepoBranches.value[key]
  )
})

function _summarySection(md, title) {
  const text = String(md || '')
  const head = text.search(new RegExp('^##[ \\t]*' + title + '[ \\t]*$', 'm'))
  if (head < 0) return ''
  const after = text.slice(head).replace(/^[^\n]*\n?/, '')
  const next = after.search(/^##[ \t]+/m)
  return next >= 0 ? after.slice(0, next) : after
}
function _parseFunctionBullet(line) {
  let text = String(line || '')
    .replace(/^[-*+]\s*/, '')
    .trim()
  if (!text || /^（.*）$/.test(text)) return null
  const matched = text.match(/^\*\*(.+?)\*\*\s*[：:]\s*(.*)$/)
  if (matched) {
    return { name: matched[1].trim(), description: matched[2].trim() }
  }
  text = text.replace(/[*_`]/g, '').trim()
  return text ? { name: text, description: '' } : null
}
const mapCoreFunctions = computed(() => {
  const structured = Array.isArray(mapSummary.value.core_functions)
    ? mapSummary.value.core_functions
    : []
  if (structured.length) {
    return structured
      .map((item) => {
        if (typeof item === 'string') return { name: item, description: '' }
        const name = String(item?.name || item?.title || '').trim()
        return {
          name,
          description: String(item?.description || item?.summary || '').trim(),
        }
      })
      .filter((item) => item.name)
      .slice(0, 6)
  }
  const body =
    _summarySection(mapSummary.value.summary_md, '核心功能') ||
    _summarySection(mapSummary.value.summary_md, '负责的功能')
  return String(body || '')
    .split('\n')
    .map(_parseFunctionBullet)
    .filter(Boolean)
    .slice(0, 6)
})
const mapCoreResponsibilities = computed(() => {
  const structured = mapSummary.value.core_responsibilities || {}
  let role = String(structured.role || structured.summary || '').trim()
  let owns = (structured.owns || structured.responsible_for || [])
    .map((item) => String(item || '').trim())
    .filter(Boolean)
  let notOwns = (structured.not_owns || structured.does_not_own || [])
    .map((item) => String(item || '').trim())
    .filter(Boolean)
  if (!notOwns.length) {
    notOwns = (mapSummary.value.not_owns || [])
      .map((item) => String(item || '').trim())
      .filter(Boolean)
  }
  if (!role || (!owns.length && !notOwns.length)) {
    const body = _summarySection(mapSummary.value.summary_md, '核心职责')
    for (const raw of String(body || '').split('\n')) {
      const line = raw.replace(/^[-*+]\s*/, '').trim()
      if (!line || /^（.*）$/.test(line)) continue
      const matched = line.match(/^\*{0,2}(负责|不负责|组织角色)\*{0,2}\s*[：:]\s*(.*)$/)
      if (!matched) continue
      const value = matched[2].replace(/[*_`]/g, '').trim()
      if (!value) continue
      if (matched[1] === '负责') {
        owns = value
          .split(/[、,，]/)
          .map((item) => item.trim())
          .filter(Boolean)
      } else if (matched[1] === '不负责') {
        notOwns = value
          .split(/[、,，]/)
          .map((item) => item.trim())
          .filter(Boolean)
      } else if (!role) {
        role = value
      }
    }
  }
  return {
    role: role.slice(0, 300),
    owns: owns.slice(0, 8),
    notOwns: notOwns.slice(0, 8),
  }
})
const mapResponsibilitiesVisible = computed(
  () =>
    !!mapCoreResponsibilities.value.role ||
    !!mapCoreResponsibilities.value.owns.length ||
    !!mapCoreResponsibilities.value.notOwns.length
)
const mapOtherCapabilities = computed(() => {
  const structured = Array.isArray(mapSummary.value.other_capabilities)
    ? mapSummary.value.other_capabilities
    : []
  if (structured.length) {
    return structured
      .map((item) => {
        if (typeof item === 'string') return item.trim()
        return String(item?.name || item?.title || item?.description || '').trim()
      })
      .filter(Boolean)
      .slice(0, 10)
  }
  const body = _summarySection(mapSummary.value.summary_md, '其他能力')
  return String(body || '')
    .split('\n')
    .map((line) => line.replace(/^[-*+]\s*/, '').replace(/[。.]$/, '').trim())
    .filter((line) => line && !/^（.*）$/.test(line))
    .flatMap((line) => line.split(/[、,，]/))
    .map((item) => item.trim())
    .filter(Boolean)
    .slice(0, 10)
})
const mapConfidencePct = computed(() =>
  Math.round(Number(mapSummary.value.confidence || 0) * 100)
)
const mapAnalyzedText = computed(() => {
  const text = String(mapSummary.value.analyzed_at || '')
  return text ? text.slice(0, 16).replace('T', ' ') : ''
})
function repoName(repo) {
  return (repo && (repo.repo_name || repo.name)) ||
    String((repo && (repo.full_name || '')) || '').split('/')[1] ||
    String((repo && repo.repo_key) || '')
}
function repoMapStatus(item) {
  const ai = String((item && item.ai_status) || '')
  const aiToMap = { queued: 'queued', running: 'analyzing', succeeded: 'ready', failed: 'failed' }
  return aiToMap[ai] || String((item && item.status) || 'none')
}
// 后端 AI 失败以错误码落库（analysis_no_engine / analysis_stalled），这里映射到当前语言；
// 存量行里的旧文案不认识 key，原样透传。
const ANALYSIS_ERROR_KEYS = {
  analysis_no_engine: 'detail.analysis_no_engine',
  analysis_stalled: 'detail.analysis_stalled',
}
function analysisErrorText(raw) {
  const code = String(raw || '')
  return ANALYSIS_ERROR_KEYS[code] ? t(ANALYSIS_ERROR_KEYS[code]) : code
}
function repoMapItem(repo) {
  const key = String((repo && repo.repo_key) || '')
  const item = repoMap.value.find((x) => x.repo_key === key) || null
  if (!item) return null
  // AI 台账优先：链接/生成地图现在都走 AI，地图 status 可能仍是上一次的 ready。
  const ai = String(item.ai_status || '')
  return {
    ...item,
    status: repoMapStatus(item),
    error: ai === 'failed' ? analysisErrorText(item.ai_error || item.error) : analysisErrorText(item.error),
    analyzed_at: item.ai_analyzed_at || item.analyzed_at,
  }
}
function openRepoWorkspace(repo) {
  const fullName = String((repo && repo.full_name) || '').trim()
  const repoKey = String((repo && repo.repo_key) || '').trim()
  const parts = fullName.split('/')
  if (parts.length < 2) {
    G.app.showToast(t('detail.open_workspace_failed'))
    return
  }
  // 进入关联仓库工作台必须保留组织上下文，不能落回个人空间。
  let orgId = String(detailId.value || '').trim()
  if (!orgId) {
    try {
      orgId = String(localStorage.getItem('current_org_id') || '').trim()
    } catch (e) {
      orgId = ''
    }
  }
  try {
    if (orgId) localStorage.setItem('current_org_id', orgId)
  } catch (e) {
    /* ignore */
  }
  if (G.app && typeof G.app.setRepoContext === 'function') {
    G.app.setRepoContext({
      fullName: fullName,
      owner: parts[0],
      name: parts[1],
      repoKey: repoKey,
      orgId: orgId,
    })
    if (typeof G.app.initSidebarRepos === 'function') G.app.initSidebarRepos()
    if (typeof G.app.nav === 'function') G.app.nav('chat')
  } else if (typeof G.selectRepo === 'function') {
    G.selectRepo(fullName, parts[0], parts[1], repoKey)
  } else if (G.app && typeof G.app.switchRepo === 'function') {
    G.app.switchRepo(repoKey)
  }
}
function autoNameFromSlug() {
  const raw = String(createForm.slug || createForm.name || '').trim().toLowerCase()
  const slug = raw.replace(/[^a-z0-9_.-]+/g, '-').replace(/^-+|-+$/g, '')
  // 新组织仓库名默认使用组织 slug，不再自动加 org- 前缀（显式输入仍优先）。
  return slug ? slug.slice(0, 60).replace(/-+$/g, '') : ''
}
const autoRepoName = computed(() => autoNameFromSlug())
const currentNamespaceProvider = computed(() => {
  return (
    namespaceProviders.value.find(
      (p) => p.provider === createForm.repo_provider && p.connected
    ) || null
  )
})
// 命名空间分类用**白名单**：个人是最宽的权限面，未知类型绝不能默认落进个人桶
// （fail-safe defaults）。后端下发归一 kind（personal/org/unknown），这里同时认
// 历史字面量 user（个人）/ group（GitLab 组织）。
const PERSONAL_KINDS = ['personal', 'user']
const ORG_KINDS = ['org', 'group']
function nsKind(ns) {
  const kind = String((ns && ns.type) || '').toLowerCase()
  if (PERSONAL_KINDS.indexOf(kind) >= 0) return 'personal'
  if (ORG_KINDS.indexOf(kind) >= 0) return 'org'
  return 'unknown'
}
const providerNamespaces = computed(() => (currentNamespaceProvider.value && currentNamespaceProvider.value.namespaces) || [])
const personalNamespaces = computed(() => providerNamespaces.value.filter((ns) => nsKind(ns) === 'personal'))
const orgNamespaces = computed(() => providerNamespaces.value.filter((ns) => nsKind(ns) === 'org'))
const unknownNamespaces = computed(() => providerNamespaces.value.filter((ns) => nsKind(ns) === 'unknown'))
const currentOwner = computed(() => {
  const p = currentNamespaceProvider.value
  const list = (p && p.namespaces) || []
  return list.find((ns) => ns.login === createForm.repo_owner) || list[0] || null
})
function openCreate() {
  createForm.name = ''
  createForm.slug = ''
  createForm.desc = ''
  createForm.repo_provider = ''
  createForm.repo_owner = ''
  createForm.repo_name = ''
  createForm.repo_path = ''
  createForm.repo_private = true
  repoNameTouched.value = false
  repoPathTouched.value = false
  showCreate.value = true
  loadNamespaces()
}

function selectProvider(p) {
  if (!p) return
  if (!p.connected) {
    openProviderBind(p.provider)
    return
  }
  createForm.repo_provider = p.provider
  const namespaces = p.namespaces || []
  const personal = namespaces.find((ns) => nsKind(ns) === 'personal')
  const firstOrg = namespaces.find((ns) => nsKind(ns) === 'org')
  createForm.repo_owner = (personal && personal.login) || (firstOrg && firstOrg.login) || ''
  if (!repoNameTouched.value) {
    createForm.repo_name = autoRepoName.value
    repoPathTouched.value = false
  }
  if (!repoPathTouched.value) createForm.repo_path = createForm.repo_name
}

function openProviderBind(provider) {
  bindProviderTarget.value = provider
  G.API.get('/auth/providers')
    .then(function (pd) {
      authProviders.value = (pd && pd.providers) || []
    })
    .catch(function () {
      authProviders.value = []
    })
    .finally(function () {
      showBindProvider.value = true
    })
}
function onProviderBound(provider) {
  showBindProvider.value = false
  const links =
    G.app && typeof G.app.refreshRepoLinks === 'function'
      ? G.app.refreshRepoLinks()
      : Promise.resolve(null)
  Promise.resolve(links)
    .then(function () {
      return G.API.get('/auth/profile').catch(function () { return null })
    })
    .then(function () {
      loadNamespaces(true)
    })
}

// 创建弹窗的空间数据预热：gitcode+github 两次外部 VCS 调用约 1.5~2.5s，
// 页面一进来就后台预热并配合后端 60s 缓存，打开创建弹窗时通常已就绪。
// 用 window 挂载（而不是模块变量）：<script setup> 顶层按实例执行，
// 「组织下拉 → 创建」会新起一个 modalOnly 实例，必须跨实例复用同一个请求。
function fetchNamespaces(force) {
  var now = Date.now()
  if (force || !G.__orgNsPromise || now - (G.__orgNsAt || 0) > 60000) {
    G.__orgNsAt = now
    G.__orgNsPromise = G.API.get('/orgs/repo-namespaces').catch(function (e) {
      G.__orgNsPromise = null
      throw e
    })
  }
  return G.__orgNsPromise
}

function loadNamespaces(force) {
  namespacesLoading.value = true
  namespaceProviders.value = []
  fetchNamespaces(force)
    .then(function (d) {
      namespacesLoading.value = false
      namespaceProviders.value = (d && d.providers) || []
      const connected = namespaceProviders.value.filter((p) => p.connected)
      const selected = connected.find((p) => p.provider === createForm.repo_provider)
      if (selected) {
        selectProvider(selected)
      } else if (connected.length) {
        selectProvider(connected[0])
      } else {
        createForm.repo_provider = ''
        createForm.repo_owner = ''
      }
    })
    .catch(function (e) {
      namespacesLoading.value = false
      namespaceProviders.value = []
      createForm.repo_provider = ''
      createForm.repo_owner = ''
      G.app.showToast(t('create.repo_load_failed', { msg: (e && e.message) || e }))
    })
}

function onRepoNameInput(ev) {
  repoNameTouched.value = true
  const value = ev && ev.target ? ev.target.value : createForm.repo_name
  if (!repoPathTouched.value) createForm.repo_path = value
}

watch(
  () => [createForm.slug, createForm.name],
  function () {
    if (!repoNameTouched.value) {
      createForm.repo_name = autoRepoName.value
      if (!repoPathTouched.value) createForm.repo_path = createForm.repo_name
    }
  }
)

function load() {
  loading.value = true
  error.value = ''
  G.API.get('/orgs')
    .then(function (d) {
      orgs.value = d || []
      loading.value = false
    })
    .catch(function (e) {
      error.value = t('load_failed', { msg: e.message || e })
      loading.value = false
    })
}

function openDetail(id) {
  detailId.value = id
  loadDetail(id)
}
function closeDetail() {
  // 详情页返回统一回工作台主页面（有当前仓库→dashboard，无仓库→仓库大厅），
  // 不再回到“组织列表”页。
  // 从哪个组织进入管理，返回时就锁定哪个组织：避免返回过程中被历史仓库快照
  // 或过期的组织清单反向覆盖成个人空间。
  const orgId = String(detailId.value || '').trim()
  if (orgId) {
    try {
      localStorage.setItem('current_org_id', orgId)
    } catch (e) {
      /* ignore */
    }
    if (G.app && typeof G.app._updateTbOrgName === 'function') {
      G.app._updateTbOrgName()
    }
  }
  detailId.value = null
  detail.value = null
  G.app._accountGoBack()
}
function goWorkspace() {
  G.app._accountGoBack()
}
const listCrumbs = computed(function () {
  return [
    { label: ct('repos.tab.workspace'), onClick: goWorkspace },
    { label: createOnly.value ? t('create.title') : t('title') },
  ]
})
const detailCrumbs = computed(function () {
  return [
    { label: ct('repos.tab.workspace'), onClick: closeDetail },
    { label: ct('organizations.workbench.title') },
  ]
})
function closeCreate() {
  showCreate.value = false
  if (props.modalOnly) emit('close')
}
// provisioning 是异步的：轮询到 ready/failed 再刷新详情，避免页面先加载空仓库地图
let _provTimer = null
function _stopProvisionPoll() {
  if (_provTimer) {
    clearTimeout(_provTimer)
    _provTimer = null
  }
}
function _waitProvision(orgId, cb) {
  _stopProvisionPoll()
  var tries = 0
  function tick() {
    G.API.get('/orgs/' + orgId + '/provision')
      .then(function (p) {
        var st = String((p && p.provision_status) || '')
        if (st === 'ready' || st === 'failed' || st === 'none') {
          _provTimer = null
          cb(p || {})
          return
        }
        if (++tries >= 60) {
          _provTimer = null
          cb(Object.assign({}, p || {}, { _poll_exhausted: true }))
          return
        }
        _provTimer = setTimeout(tick, 1000)
      })
      .catch(function () {
        if (++tries >= 60) {
          _provTimer = null
          cb({ _poll_exhausted: true })
          return
        }
        _provTimer = setTimeout(tick, 1500)
      })
  }
  tick()
}

function _upgradeErrText(msg) {
  if (!msg) return t('detail.upgrade_failed_fallback')
  const localized = _provisionErrText(msg)
  if (localized !== msg) return localized
  return t('detail.upgrade_failed', { msg: msg })
}

// provision_error 是稳定码（可带 key=value 结构化字段）；已知码走语言包，
// 其余原样展示便于排障。
function _provisionErrText(msg) {
  const code = String(msg || '').split(':', 1)[0].trim()
  if (code === 'REPO_ALREADY_BOUND') return t('errors.repo_already_bound')
  return String(msg || '')
}

function retryProvision() {
  var id = String((detail.value && detail.value.id) || '')
  if (!id || retryingProvision.value) return
  retryingProvision.value = true
  G.API.post('/orgs/' + id + '/provision/retry')
    .then(function () {
      G.app.showToast(t('detail.provision_retry_started'))
      _waitProvision(id, function () {
        retryingProvision.value = false
        loadDetail(id)
      })
    })
    .catch(function (e) {
      retryingProvision.value = false
      G.app.showToast((e && e.message) || String(e))
    })
}

function upgradeOrg() {
  if (!detailId.value || upgradingOrg.value) return
  if (!canUpgradeOrg.value) {
    G.app.showToast(t('detail.upgrade_admin_hint'))
    return
  }
  upgradingOrg.value = true
  upgradeOrgError.value = ''
  G.API.post('/orgs/' + detailId.value + '/provision/upgrade')
    .then(function (p) {
      var st = String((p && p.provision_status) || '')
      if (st === 'failed') {
        upgradeOrgError.value = _upgradeErrText(p.provision_error)
        G.app.showToast(upgradeOrgError.value)
        upgradingOrg.value = false
        return
      }
      G.app.showToast(t('detail.upgrade_started'))
      _waitProvision(detailId.value, function (res) {
        upgradingOrg.value = false
        if (String((res && res.provision_status) || '') === 'failed') {
          upgradeOrgError.value = _upgradeErrText(res.provision_error)
          G.app.showToast(upgradeOrgError.value)
          return
        }
        if (res && res._poll_exhausted) {
          // 60s 轮询到期仍在 provisioning：不能当升级成功（仓库可能还没建出来）
          G.app.showToast(t('detail.upgrade_pending'))
          loadDetail(detailId.value)
          return
        }
        G.app.showToast(t('detail.upgrade_success'))
        loadDetail(detailId.value)
      })
    })
    .catch(function (e) {
      upgradingOrg.value = false
      upgradeOrgError.value = _upgradeErrText((e && e.message) || String(e))
      G.app.showToast(upgradeOrgError.value)
    })
}

function loadDetail(id) {
  _stopMapPoll()
  _stopProvisionPoll()
  mapBusy.value = false
  detailLoading.value = true
  detailError.value = ''
  repos.value = []
  repoMap.value = []
  repoMapSummary.value = { total: 0, ready: 0, coverage: 0 }
  linkedBranchOptions.value = {}
  linkedBranchLoading.value = {}
  linkedBranchUpdating.value = {}
  linkedBranchError.value = {}
  linkedBranchTruncated.value = {}
  Promise.all([
    G.API.get('/orgs/' + id),
    G.API.get('/orgs/' + id + '/members'),
    // 个人组织没有关联仓库管理，接口会 400；这里统一降级为空列表。
    G.API.get('/orgs/' + id + '/repos').catch(function () {
      return { repos: [] }
    }),
    G.API.get('/orgs/' + id + '/repo-map').catch(function () {
      return { repos: [], summary: { total: 0, ready: 0, coverage: 0 } }
    }),
    loadOrgAccess(String(id)),
  ])
    .then(function (results) {
      detail.value = results[0]
      members.value = results[1] || []
      var mapData = results[3] || {}
      repoMap.value = mapData.repos || []
      repoMapSummary.value = mapData.summary || { total: 0, ready: 0, coverage: 0 }
      // 进入页面时若已有仓库在排队/分析中，按钮立即置灰并继续轮询。
      if (repoMap.value.some(function (x) {
        var st = repoMapStatus(x)
        return st === 'queued' || st === 'analyzing'
      })) {
        _startMapPoll()
      }
      var list = (results[2] && results[2].repos) || []
      list.sort(function (a, b) {
        var ao = a.is_org_repo ? 0 : 1
        var bo = b.is_org_repo ? 0 : 1
        if (ao !== bo) return ao - bo
        return String(a.full_name || a.repo_key).localeCompare(
          String(b.full_name || b.repo_key)
        )
      })
      repos.value = list
      detailLoading.value = false
      var _st = String((results[0] && results[0].provision_status) || '')
      if (_st && _st !== 'ready' && _st !== 'none' && _st !== 'failed') {
        _waitProvision(String(id), function () {
          loadDetail(id)
        })
      }
    })
    .catch(function (e) {
      detailError.value = t('load_failed', { msg: e.message || e })
      detailLoading.value = false
    })
}

function mapStatusLabel(status) {
  var key = 'detail.repo_map_status_' + (status || 'none')
  var label = t(key)
  return label === 'organizations.' + key ? status || 'none' : label
}
function summaryRepoStatus(item) {
  return repoMapStatus(item)
}
function summaryCoreNames(item) {
  return (item?.core_functions || [])
    .map((x) => (typeof x === 'string' ? x : String(x?.name || x?.title || '')))
    .map((x) => String(x || '').trim())
    .filter(Boolean)
    .slice(0, 5)
}
function summaryResponsibilityText(item) {
  const raw = item?.core_responsibilities || {}
  const owns = (raw.owns || []).filter(Boolean).slice(0, 4)
  const notOwns = (raw.not_owns || item?.not_owns || []).filter(Boolean).slice(0, 4)
  const parts = []
  if (owns.length) parts.push(`${ct('organizations.workbench.map_summary.owns')} ${owns.join('、')}`)
  if (notOwns.length) {
    parts.push(`${ct('organizations.workbench.map_summary.not_owns')} ${notOwns.join('、')}`)
  }
  return parts.join('；')
}
let _mapPollTimer = null
// 关联仓库后的自动分析去抖见后端 ANALYSIS_LINK_DEBOUNCE_SECONDS（当前 1s）；
// 轮询宽限 3s 用于覆盖 queued 状态可见延迟，但分析可能持续数分钟，不能在 60s 硬停。
// 两个取值均为未实测假设，登记于 docs/org-pipeline/org-runtime-budget.md §3。
const MAP_POLL_GRACE_MS = 3000
const MAP_POLL_MAX_MS = 30 * 60 * 1000
function _stopMapPoll() {
  if (_mapPollTimer) {
    clearInterval(_mapPollTimer)
    _mapPollTimer = null
  }
}
function loadRepoMap() {
  if (!detailId.value) return Promise.resolve()
  return G.API.get('/orgs/' + detailId.value + '/repo-map')
    .then(function (d) {
      repoMap.value = (d && d.repos) || []
      repoMapSummary.value = (d && d.summary) || { total: 0, ready: 0, coverage: 0 }
    })
    .catch(function () {
      /* ignore */
    })
}
function loadLinkedBranchOptions(repo) {
  const key = String((repo && repo.repo_key) || '')
  if (!key || linkedBranchOptions.value[key] || linkedBranchLoading.value[key]) return
  const fullName = String((repo && repo.full_name) || '').trim()
  const parts = fullName.split('/')
  if (parts.length < 2) return
  linkedBranchLoading.value = { ...linkedBranchLoading.value, [key]: true }
  G.API.get(
    '/scenes/branches/' +
      encodeURIComponent(parts[0]) +
      '/' +
      encodeURIComponent(parts[1]) +
      '?repo_key=' +
      encodeURIComponent(key)
  )
    .then(function (d) {
      const names = ((d && d.branches) || [])
        .map((x) => (typeof x === 'string' ? x : String((x && x.name) || '')))
        .filter(Boolean)
      linkedBranchOptions.value = { ...linkedBranchOptions.value, [key]: names }
      linkedBranchTruncated.value = {
        ...linkedBranchTruncated.value,
        [key]: !!(d && d.truncated),
      }
      linkedBranchError.value = {
        ...linkedBranchError.value,
        [key]: names.length
          ? ''
          : ct('organizations.workbench.repos.picker_branch_none'),
      }
    })
    .catch(function (e) {
      linkedBranchError.value = {
        ...linkedBranchError.value,
        [key]: ct('organizations.workbench.repos.picker_branch_load_failed', {
          msg: (e && e.message) || e,
        }),
      }
    })
    .then(function () {
      linkedBranchLoading.value = { ...linkedBranchLoading.value, [key]: false }
    })
}
function bindableBranchList(repo) {
  const key = String((repo && repo.repo_key) || '')
  const options = (linkedBranchOptions.value[key] || []).slice()
  const current = String((repo && repo.analysis_branch) || '')
  if (current && !options.includes(current)) options.unshift(current)
  return options
}
function changeLinkedRepoBranch(repo, value) {
  const key = String((repo && repo.repo_key) || '')
  const branch = String(value || '').trim()
  const old = String((repo && repo.analysis_branch) || '')
  if (!key || !branch || branch === old || linkedBranchUpdating.value[key]) return
  linkedBranchUpdating.value = { ...linkedBranchUpdating.value, [key]: true }
  linkedBranchError.value = { ...linkedBranchError.value, [key]: '' }
  G.API.put(
    '/orgs/' + detailId.value + '/repos/' + encodeURIComponent(key) + '/branch',
    { branch: branch }
  )
    .then(function (d) {
      if (!d || d.changed === false) return
      repo.analysis_branch = branch
      const mapRow = (repoMap.value || []).find((x) => x.repo_key === key)
      if (mapRow) mapRow.analysis_branch = branch
      if (d && d.analysis_triggered) {
        G.app.showToast(ct('organizations.workbench.repos.branch_change_success'))
      } else {
        const reason = analysisErrorText((d && d.analysis && d.analysis.reason) || '')
        G.app.showToast(
          ct('organizations.workbench.repos.branch_change_pending', { reason: reason })
        )
      }
      setTimeout(loadRepoMap, 400)
      _startMapPoll()
    })
    .catch(function (e) {
      repo.analysis_branch = old
      G.app.showToast(
        ct('organizations.workbench.repos.branch_change_failed', {
          msg: (e && e.message) || e,
        })
      )
    })
    .then(function () {
      linkedBranchUpdating.value = { ...linkedBranchUpdating.value, [key]: false }
    })
}
function openBindRepo() {
  showBindRepo.value = true
  bindRepoSearch.value = ''
  bindRepoSelected.value = []
  bindRepoOptions.value = []
  bindRepoBranches.value = {}
  bindRepoBranchOptions.value = {}
  bindRepoBranchLoading.value = {}
  bindRepoBranchError.value = {}
  bindRepoBranchTruncated.value = {}
  bindRepoLoading.value = true
  bindRepoInventory.value = {}
  G.API.get('/orgs/' + detailId.value + '/repos/available')
    .then(function (d) {
      const rows = (d && d.repos) || []
      // 已关联的、组织自动仓库不进入可关联列表；组织下枚举到但未托管的仓库
      // 仍然展示（不可勾选 + 徽标提示）——用户反馈的正是「看不到组织下全部代码仓」。
      bindRepoOptions.value = rows.filter(
        (r) => !r.bound_here && !r.is_org_repo
      )
      bindRepoInventory.value = (d && d.inventory) || {}
      bindRepoLoading.value = false
    })
    .catch(function (e) {
      bindRepoLoading.value = false
      bindRepoOptions.value = []
      G.app.showToast((e && e.message) || String(e))
    })
}
function isBindRepoDisabled(row) {
  // hosted=true 但 bindable=false（已归属其它组织 / 当前账号无仓库权限）也不可勾选，
  // 否则提交必然 409 conflict；未托管同样禁用。给出提示而不是静默隐藏。
  return !row || row.hosted === false || row.bindable === false
}
function bindRepoInventoryBanner() {
  const inv = bindRepoInventory.value || {}
  const counts = inv.counts || {}
  const parts = []
  if (typeof counts.visible === 'number') {
    parts.push(
      ct('organizations.workbench.repos.picker_inventory_count', {
        visible: counts.visible,
        bindable: counts.bindable || 0,
        unhosted: counts.unhosted || 0,
      })
    )
  }
  if (inv.reason) {
    parts.push(String(inv.reason))
  } else if (inv.pending || inv.syncing) {
    parts.push(ct('organizations.workbench.repos.picker_inventory_syncing'))
  } else if (inv.status && inv.status !== 'ok') {
    parts.push(
      ct('organizations.workbench.repos.picker_inventory_status', {
        status: String(inv.status),
      })
    )
  }
  return parts.join(' · ')
}

function bindRepoBranchList(row) {
  const key = String((row && row.repo_key) || '')
  const options = (bindRepoBranchOptions.value[key] || []).slice()
  const current = String((bindRepoBranches.value || {})[key] || '')
  if (current && !options.includes(current)) options.unshift(current)
  return options
}
function setBindRepoBranch(row, value) {
  const key = String((row && row.repo_key) || '')
  const branch = String(value || '').trim()
  if (!key || !branch) return
  bindRepoBranches.value = { ...bindRepoBranches.value, [key]: branch }
  if (!bindRepoSelected.value.includes(key)) {
    bindRepoSelected.value = bindRepoSelected.value.concat(key)
  }
}
function toggleBindRepo(key) {
  const list = bindRepoSelected.value.slice()
  const idx = list.indexOf(key)
  if (idx >= 0) list.splice(idx, 1)
  else {
    list.push(key)
    loadBindRepoBranches(key)
  }
  bindRepoSelected.value = list
}
function loadBindRepoBranches(key) {
  if (!key || bindRepoBranchOptions.value[key] || bindRepoBranchLoading.value[key]) return
  const row = (bindRepoOptions.value || []).find((r) => r.repo_key === key)
  const fullName = String((row && row.full_name) || '').trim()
  const parts = fullName.split('/')
  if (parts.length < 2) {
    bindRepoBranchError.value = {
      ...bindRepoBranchError.value,
      [key]: ct('organizations.workbench.repos.picker_branch_none'),
    }
    return
  }
  bindRepoBranchLoading.value = { ...bindRepoBranchLoading.value, [key]: true }
  G.API.get(
    '/scenes/branches/' +
      encodeURIComponent(parts[0]) +
      '/' +
      encodeURIComponent(parts[1]) +
      '?repo_key=' +
      encodeURIComponent(key)
  )
    .then(function (d) {
      const names = ((d && d.branches) || [])
        .map((x) => (typeof x === 'string' ? x : String((x && x.name) || '')))
        .filter(Boolean)
      bindRepoBranchOptions.value = { ...bindRepoBranchOptions.value, [key]: names }
      bindRepoBranchTruncated.value = {
        ...bindRepoBranchTruncated.value,
        [key]: !!(d && d.truncated),
      }
      let pick = String(bindRepoBranches.value[key] || '')
      // 只有已勾选的仓库才自动兜底 main/dev；未勾选时保留空值，
      // 让用户点开下拉真正做出选择（选择后自动勾选该仓库）。
      if (!pick && bindRepoSelected.value.includes(key)) {
        pick = names.includes('main') ? 'main' : names.includes('dev') ? 'dev' : ''
      }
      bindRepoBranches.value = { ...bindRepoBranches.value, [key]: pick }
      bindRepoBranchError.value = {
        ...bindRepoBranchError.value,
        [key]: names.length ? '' : ct('organizations.workbench.repos.picker_branch_none'),
      }
    })
    .catch(function (e) {
      bindRepoBranches.value = { ...bindRepoBranches.value, [key]: '' }
      bindRepoBranchError.value = {
        ...bindRepoBranchError.value,
        [key]: ct('organizations.workbench.repos.picker_branch_load_failed', {
          msg: (e && e.message) || e,
        }),
      }
    })
    .then(function () {
      bindRepoBranchLoading.value = { ...bindRepoBranchLoading.value, [key]: false }
    })
}
function submitBindRepos() {
  const keys = bindRepoSelected.value.slice()
  if (!keys.length) return G.app.showToast(ct('organizations.workbench.repos.picker_none'))
  const branches = {}
  for (const key of keys) {
    const branch = String((bindRepoBranches.value || {})[key] || '').trim()
    if (!branch) {
      return G.app.showToast(ct('organizations.workbench.repos.picker_branch_required'))
    }
    branches[key] = branch
  }
  bindRepoSubmitting.value = true
  G.API.post('/orgs/' + detailId.value + '/repos/batch', {
    repo_keys: keys,
    branches,
  }, 120000)
    .then(function (res) {
      bindRepoSubmitting.value = false
      showBindRepo.value = false
      const results = (res && res.results) || []
      const ok = results.filter((x) => x.ok).length
      const failed = results.length - ok
      if (failed) {
        const first = results.find((x) => !x.ok) || {}
        G.app.showToast(
          ct('organizations.workbench.repos.picker_partial', {
            ok: ok,
            failed: failed,
            msg: first.message || first.error_code || '',
          })
        )
      } else {
        G.app.showToast(ct('organizations.workbench.repos.picker_success', { n: ok }))
      }
      loadDetail(detailId.value)
      mapBusy.value = true
      setTimeout(loadRepoMap, 1200)
      _startMapPoll()
    })
    .catch(function (e) {
      bindRepoSubmitting.value = false
      G.app.showToast((e && e.message) || String(e))
    })
}
function openTransfer(repo) {
  if (!repo || !repo.repo_key) return
  transferRepoRow.value = repo
  transferTargetId.value = ''
  transferring.value = false
  G.API.get('/orgs')
    .then(function (list) {
      // 目标组织能否接收转移由能力码决定，不再按角色名过滤；判定失败按无权限隐藏。
      var candidates = (list || []).filter(function (o) {
        return o && !o.is_personal && String(o.id) !== String(detailId.value)
      })
      return Promise.all(
        candidates.map(function (o) {
          return orgCan('org.repo.create', String(o.id)).then(function (ok) {
            return ok ? o : null
          })
        }),
      )
    })
    .then(function (rows) {
      transferOrgs.value = (rows || []).filter(Boolean)
      if (!transferOrgs.value.length) {
        G.app.showToast(ct('organizations.workbench.repos.no_transfer_target'))
        return
      }
      showTransfer.value = true
    })
    .catch(function (e) {
      G.app.showToast((e && e.message) || String(e))
    })
}

function submitTransfer() {
  if (!transferTargetId.value) {
    G.app.showToast(ct('organizations.workbench.repos.transfer_target_required'))
    return
  }
  if (!transferRepoRow.value) return
  transferring.value = true
  G.API.post(
    '/orgs/' +
      detailId.value +
      '/repos/' +
      encodeURIComponent(transferRepoRow.value.repo_key) +
      '/transfer',
    { target_org_id: transferTargetId.value }
  )
    .then(function () {
      transferring.value = false
      showTransfer.value = false
      G.app.showToast(ct('organizations.workbench.repos.transfer_success'))
      loadDetail(detailId.value)
    })
    .catch(function (e) {
      transferring.value = false
      G.app.showToast((e && e.message) || String(e))
    })
}

function unbindRepo(repo) {
  if (!repo || !repo.repo_key) return
  const name = repo.full_name || repo.repo_key
  G._grapeConfirm({
    title: ct('organizations.workbench.repos.unbind'),
    message: ct('organizations.workbench.repos.unbind_confirm', { name: name }),
    confirmText: ct('organizations.workbench.repos.unbind'),
    danger: true,
    onConfirm: function () {
      G.API.del(
        '/orgs/' + detailId.value + '/repos/' +
        encodeURIComponent(repo.repo_key) + '?confirm=true'
      )
        .then(function () {
          G.app.showToast(ct('organizations.workbench.repos.unbind_success'))
          loadDetail(detailId.value)
        })
        .catch(function (e) {
          G.app.showToast((e && e.message) || String(e))
        })
    },
  })
}

function _startMapPoll() {
  _stopMapPoll()
  var started = Date.now()
  _mapPollTimer = setInterval(function () {
    loadRepoMap().then(function () {
      var pending = repoMap.value.some(function (x) {
        var st = repoMapStatus(x)
        return st === 'analyzing' || st === 'queued'
      })
      var elapsed = Date.now() - started
      if (!pending && elapsed > MAP_POLL_GRACE_MS) {
        _stopMapPoll()
        mapBusy.value = false
      }
      if (elapsed > MAP_POLL_MAX_MS) {
        // 超长尾只停止轮询，不在仍有 pending 时错误地解除按钮禁用；
        // 用户刷新后仍会按后端真实状态继续置灰/轮询。
        _stopMapPoll()
        if (!pending) mapBusy.value = false
      }
    })
  }, 2000)
}
function analyzeAllMap() {
  if (!detailId.value || mapRunning.value) return
  mapBusy.value = true
  G.API.post('/orgs/' + detailId.value + '/repo-analysis/run', { mode: 'all' })
    .then(function (d) {
      if (d && d.skipped) {
        G.app.showToast(
          d.reason === 'running'
            ? t('detail.repo_map_running')
            : t('detail.repo_map_no_repos')
        )
        setTimeout(loadRepoMap, 500)
        if (d.reason === 'running') _startMapPoll()
        else mapBusy.value = false
        return
      }
      if (d && d.ok === false) {
        mapBusy.value = false
        G.app.showToast(
          d.reason === 'running'
            ? t('detail.repo_map_running')
            : t('detail.repo_map_failed', { msg: d.reason || '' })
        )
        return
      }
      G.app.showToast(t('detail.repo_map_started', { n: (d && d.queued) || 0 }))
      setTimeout(loadRepoMap, 800)
      _startMapPoll()
    })
    .catch(function (e) {
      mapBusy.value = false
      G.app.showToast(t('detail.repo_map_failed', { msg: (e && e.message) || e }))
    })
}
function analyzeOneMap(item) {
  if (!detailId.value || !item || !item.repo_key || mapRunning.value) return
  mapBusy.value = true
  G.API.post('/orgs/' + detailId.value + '/repo-analysis/run', {
    mode: 'single',
    repo_key: item.repo_key,
  })
    .then(function (d) {
      if (d && d.ok === false) {
        mapBusy.value = false
        G.app.showToast(
          d.reason === 'running'
            ? t('detail.repo_map_running')
            : t('detail.repo_map_failed', { msg: d.reason || '' })
        )
        return
      }
      G.app.showToast(t('detail.repo_map_started', { n: 1 }))
      setTimeout(loadRepoMap, 500)
      _startMapPoll()
    })
    .catch(function (e) {
      mapBusy.value = false
      G.app.showToast(t('detail.repo_map_failed', { msg: (e && e.message) || e }))
    })
}
function openMapSummary(item) {
  if (!detailId.value || !item) return
  mapSummaryUrl.value = String(item.summary_url || '')
  ensureRepoMapSynced()
    .then(function () {
      return G.API.get('/orgs/' + detailId.value + '/repo-map/' + encodeURIComponent(item.repo_key))
    })
    .then(function (d) {
      mapSummaryTitle.value = (d && (d.full_name || d.repo_key)) || item.full_name || ''
      mapSummary.value = d || {}
      showMapSummary.value = true
    })
    .catch(function (e) {
      G.app.showToast(t('detail.repo_map_failed', { msg: (e && e.message) || e }))
    })
}

function ensureRepoMapSynced() {
  if (!detailId.value) return Promise.resolve()
  return G.API.post('/orgs/' + detailId.value + '/repo-map/sync', {}, 60000)
    .catch(function () {
      return null
    })
}

function openRepoMapSummary() {
  if (!canUseOrgHub.value) {
    upgradeOrg()
    return
  }
  if (!detailId.value) return
  ensureRepoMapSynced()
    .then(function () {
      return G.API.get('/orgs/' + detailId.value + '/repo-map/summary')
    })
    .then(function (d) {
      repoMapSummaryData.value = d || {}
      showRepoMapSummary.value = true
    })
    .catch(function (e) {
      G.app.showToast(t('detail.repo_map_failed', { msg: (e && e.message) || e }))
    })
}

function createOrg() {
  if (!createForm.name.trim()) return G.app.showToast(t('create.name_required'))
  const provider = createForm.repo_provider || ''
  if (provider) {
    const owner = (createForm.repo_owner || '').trim()
    if (!owner) return G.app.showToast(t('create.repo_owner_required'))
    const name = (createForm.repo_name || '').trim()
    const path = provider === 'gitcode' ? (createForm.repo_path || '').trim() : ''
    if (name && !/^[\w\-.]+$/.test(name)) return G.app.showToast(t('create.repo_name_invalid'))
    if (path && !/^[\w\-.]+$/.test(path)) return G.app.showToast(t('create.repo_path_invalid'))
  }
  creating.value = true
  const payload = {
    name: createForm.name.trim(),
    slug: createForm.slug.trim(),
    description: createForm.desc.trim(),
  }
  if (provider) {
    payload.repo_provider = provider
    payload.repo_owner = (createForm.repo_owner || '').trim()
    payload.repo_name = (createForm.repo_name || '').trim()
    payload.repo_path =
      provider === 'gitcode' ? (createForm.repo_path || '').trim() : ''
    payload.repo_private = !!createForm.repo_private
  }
  G.API.post('/orgs', payload)
    .then(function (org) {
      var newId = org && (org.id || org.org_id)
      var st = String((org && org.provision_status) || '')
      var finish = function (p) {
        creating.value = false
        var pst = String((p && p.provision_status) || '')
        var exhausted = !!(p && p._poll_exhausted)
        if (pst === 'failed') {
          G.app.showToast(t('create.repo_provision_failed', {
            msg: (p && p.provision_error) || '',
          }))
        } else if (exhausted || (pst && pst !== 'ready' && pst !== 'none')) {
          // 60s 轮询到期仍在 creating/hosting：不能当成功（否则就是"组织建成了但没有仓库"）
          G.app.showToast(t('create.repo_provision_pending'))
        } else {
          G.app.showToast(t('create.success'))
        }
        if (props.modalOnly) {
          // 悬浮弹窗由宿主（entries/organizations.js）在收到 created 后负责卸载
          emit('created', org)
          return
        }
        showCreate.value = false
        if (newId) {
          // 创建成功后直接切到新组织并进入管理详情，不再回到列表页
          G.app.switchOrg(String(newId))
        } else {
          load()
        }
      }
      // provisioning（建仓/webhook/场景）是异步的：等它收敛再进入，
      // 否则首屏仓库地图与侧边栏还没有组织仓库，用户需要手动刷新。
      if (newId && st && st !== 'ready' && st !== 'none' && st !== 'failed') {
        _waitProvision(String(newId), finish)
        return
      }
      finish(org)
    })
    .catch(function (e) {
      creating.value = false
      G.app.showToast(t('create.failed', { msg: e.message || e }))
    })
}

let searchTimer = null
function searchUsers() {
  clearTimeout(searchTimer)
  const q = addMemberForm.username.trim()
  if (q.length < 1) {
    suggestions.value = []
    return
  }
  searchTimer = setTimeout(function () {
    G.API.get('/orgs/search/users?q=' + encodeURIComponent(q))
      .then(function (d) {
        suggestions.value = d || []
      })
      .catch(function () {
        suggestions.value = []
      })
  }, 200)
}
function pickUser(u) {
  addMemberForm.username = u.username || ''
  suggestions.value = []
}

function openAddMember() {
  showAddMember.value = true
  addMemberForm.username = ''
  addMemberForm.role = 'member'
  addMemberForm.additional_roles = []
  customRoles.value = []
  if (!canGrantRoles.value || !detailId.value) return
  G.API.get('/authz/roles?org_id=' + encodeURIComponent(detailId.value))
    .then(function (d) {
      customRoles.value = (d.items || []).filter(function (r) {
        return !r.is_system && String(r.org_id || '') === String(detailId.value)
          && r.role_domain === 'org'
      })
    })
    .catch(function () { customRoles.value = [] })
}

function addMember() {
  const username = addMemberForm.username.trim()
  if (!username) return G.app.showToast(t('add_member.username_required'))
  addingMember.value = true
  G.API.post('/orgs/' + detailId.value + '/members', {
    username,
    role: addMemberForm.role,
    additional_roles: addMemberForm.additional_roles || [],
  })
    .then(function (d) {
      showAddMember.value = false
      addingMember.value = false
      memberSetup.username = username
      memberSetup.userId = (d && d.user_id) || ''
      memberSetup.role = (d && d.role) || addMemberForm.role
      memberSetup.open = !!memberSetup.userId
      G.app.showToast(t('add_member.success'))
      loadDetail(detailId.value)
    })
    .catch(function (e) {
      addingMember.value = false
      G.app.showToast(t('add_member.failed', { msg: e.message || e }))
    })
}

function transferOrgOwner(m) {
  G._grapeConfirm(
    {
      title: t('detail.transfer_owner'),
      message: t('detail.transfer_owner_confirm', { name: m.username || m.user_id }),
      confirmText: t('detail.transfer_owner'),
      onConfirm: function () {
        G.API.post('/orgs/' + detailId.value + '/transfer-owner', { user_id: m.user_id })
          .then(function () {
            G.app.showToast(t('detail.transfer_owner_success'))
            loadDetail(detailId.value)
          })
          .catch(function (e) {
            G.app.showToast((e && (e.error_code || e.message)) || t('detail.transfer_owner_failed'))
          })
      },
    },
    null
  )
}
function removeMember(m) {
  G._grapeConfirm(
    {
      title: t('remove_member.title'),
      message: t('remove_member.confirm_msg', { name: m.username || m.user_id }),
      confirmText: ct('common.remove'),
      danger: true,
      onConfirm: function () {
        G.API.del('/orgs/' + detailId.value + '/members/' + m.user_id)
          .then(function () {
            G.app.showToast(t('remove_member.success'))
            loadDetail(detailId.value)
          })
          .catch(function (e) {
            G.app.showToast(t('remove_member.failed', { msg: e.message || e }))
          })
      },
    },
    null
  )
}

function switchOrg() {
  G.app.switchOrg(detailId.value)
}

// 删除当前组织后清掉 localStorage 里的组织上下文：否则后续请求继续带
// X-Org-ID=<已删除组织>，整站 API 全部 403，页面停在报错页（2026-11-19 实锤）。
// 先清空让请求自动回落个人组织，再异步把当前组织切成个人空间。
function _resetOrgContextAfterDelete(orgId) {
  var cur = ''
  try { cur = localStorage.getItem('current_org_id') || '' } catch (e) { return }
  if (!cur || String(cur) !== String(orgId)) return
  try { localStorage.removeItem('current_org_id') } catch (e) {}
  try { localStorage.removeItem('repo_member_cache') } catch (e) {}
  try { sessionStorage.removeItem('currentRepo') } catch (e) {}
  var refresh = function () {
    if (G.app && typeof G.app._updateTbOrgName === 'function') G.app._updateTbOrgName()
    if (G.app && typeof G.app.initSidebarRepos === 'function') G.app.initSidebarRepos()
  }
  G.API.get('/orgs')
    .then(function (orgs) {
      var personal = (orgs || []).find(function (o) { return o.is_personal })
      if (personal) {
        try { localStorage.setItem('current_org_id', String(personal.id)) } catch (e) {}
      }
      refresh()
    })
    .catch(refresh)
}

function deleteOrg() {
  G._grapeConfirm(
    {
      title: t('delete_org.title'),
      message: t('delete_org.confirm_msg', { name: detail.value.name || detailId.value }),
      confirmText: t('delete_org.confirm'),
      danger: true,
      onConfirm: function () {
        var deletedId = String(detailId.value || '')
        G.API.del('/orgs/' + detailId.value)
          .then(function () {
            G.app.showToast(t('delete_org.success'))
            _resetOrgContextAfterDelete(deletedId)
            closeDetail()
          })
          .catch(function (e) {
            G.app.showToast(t('delete_org.failed', { msg: e.message || e }))
          })
      },
    },
    null
  )
}

function openEdit() {
  editForm.name = detail.value.name || ''
  editForm.description = detail.value.description || ''
  // 保留历史 0（不限）语义：只有字段缺失/为 null 时才回退默认值。
  editForm.max_repos = detail.value.max_repos ?? 20
  editForm.isPersonal = !!detail.value.is_personal
  showEdit.value = true
}

function saveEdit() {
  if (!editForm.name.trim()) return G.app.showToast(t('create.name_required') || '名称不能为空')
  const desc = editForm.description.trim()
  const payload = { name: editForm.name.trim(), description: desc }
  // A14：空串默认表示“不修改”，只有用户确实要清空时才显式声明。
  if (!desc && String(detail.value.description || '').trim()) {
    payload.clear_description = true
  }
  if (!editForm.isPersonal) {
    // Worker 上限不在编辑弹窗开放（后端保留字段）；0 保留历史“不限”语义，
    // 后端把 0 视为不修改；空值回退默认 20。
    const maxRepos = parseInt(editForm.max_repos)
    payload.max_repos = Number.isFinite(maxRepos) && maxRepos >= 0 ? maxRepos : 20
  }
  G.API.put('/orgs/' + detailId.value, payload)
    .then(function () {
      G.app.showToast(t('detail.edit_success') || '组织信息已更新')
      showEdit.value = false
      loadDetail(detailId.value)
    })
    .catch(function (e) {
      G.app.showToast((t('detail.edit_failed') || '更新失败') + ': ' + (e.message || e))
    })
}

load()
// 预热创建组织弹窗的数据源（失败静默，打开弹窗时 loadNamespaces 会再试）
fetchNamespaces(false).catch(function () {})
onUnmounted(_stopMapPoll)
onUnmounted(_stopProvisionPoll)

if (!props.modalOnly) {
  load()
}
if (props.initialDetailId) {
  openDetail(String(props.initialDetailId))
}
if (props.initialCreate && !props.initialDetailId) {
  openCreate()
}
</script>

<style scoped>
.org {
  padding: 20px;
  color: var(--c-text);
  font-family: var(--f-family);
}
.sp {
  flex: 1;
}
.org__bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: var(--s-4);
}
.org__bar h2 {
  margin: 0;
  font-size: var(--f-head-2);
}
.org__list {
  display: flex;
  flex-direction: column;
  gap: var(--s-3);
}
.org__hint {
  color: var(--c-text-3);
  padding: 20px;
}
.org__hint--center {
  text-align: center;
}
.org__hint--err {
  color: var(--c-danger);
}
.org__card {
  display: flex;
  align-items: center;
  gap: var(--s-3);
  cursor: pointer;
  transition: all 0.15s;
}
.org__card:hover {
  transform: translateY(-1px);
  box-shadow: var(--shadow-2);
}
.org__icon {
  width: 40px;
  height: 40px;
  border-radius: 10px;
  background: var(--c-bg-elevated);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 18px;
  flex-shrink: 0;
}
.org__info {
  flex: 1;
  min-width: 0;
}
.org__name {
  font-weight: 600;
  font-size: var(--f-body);
}
.org__badge {
  font-size: 10px;
  padding: 2px 6px;
  border-radius: 4px;
  background: var(--c-bg-elevated);
  color: var(--c-text-2);
  margin-left: 6px;
}
.org__meta {
  font-size: var(--f-caption);
  color: var(--c-text-3);
}
.org__role {
  font-size: var(--f-caption);
  font-weight: 500;
}
.org__role.role-owner {
  color: var(--c-success);
}
.org__role.role-admin {
  color: var(--c-accent);
}
.org__role.role-member {
  color: var(--c-text-3);
}
.org__back {
  margin-bottom: var(--s-3);
}
.org__dcard {
  margin-bottom: var(--s-4);
}
.org__dhead {
  display: flex;
  align-items: center;
  gap: var(--s-3);
  margin-bottom: var(--s-3);
}
.org__permbtn {
  margin-left: auto;
}
.org__dicon {
  width: 48px;
  height: 48px;
  border-radius: 12px;
  background: var(--c-bg-elevated);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 22px;
}
.org__dname {
  font-weight: 600;
  font-size: var(--f-head-3);
}
.org__desc {
  font-size: var(--f-body);
  color: var(--c-text-2);
  margin-bottom: var(--s-2);
}
.org__dmeta {
  font-size: var(--f-caption);
  color: var(--c-text-3);
}
.org__mhead {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: var(--s-3);
}
.org__mhead h3 {
  margin: 0;
  font-size: var(--f-body);
}
.org__mhead-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.org__mrow {
  display: flex;
  align-items: center;
  gap: var(--s-2);
  padding: var(--s-2) 0;
  border-bottom: 1px solid var(--glass-border);
}
.org__mrow:last-child {
  border-bottom: none;
}
.org__mavatar {
  width: 32px;
  height: 32px;
  border-radius: 8px;
  background: var(--c-bg-elevated);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 14px;
  flex-shrink: 0;
}
.org__mname {
  font-size: var(--f-body);
  font-weight: 500;
}
.org__dactions {
  display: flex;
  gap: var(--s-2);
  justify-content: center;
  align-items: center;
  flex-wrap: wrap;
}
.org__form {
  display: flex;
  flex-direction: column;
  gap: var(--s-3);
}
.org__form--create {
  gap: 11px;
}
.org__form-row {
  display: flex;
  gap: var(--s-3);
}
.org__field {
  display: flex;
  flex-direction: column;
  gap: var(--s-1);
}
.org__field label {
  font-size: var(--f-caption);
  color: var(--c-text-2);
  font-weight: 600;
}
.org__custom-roles {
  display: flex;
  flex-direction: column;
  gap: var(--s-1);
}
.org__custom-role {
  display: flex;
  align-items: center;
  gap: var(--s-2);
  font-size: 13px;
  color: var(--c-text);
  font-weight: 400;
}
.org__custom-role input {
  width: auto;
  padding: 0;
}
.org__field input,
.org__field textarea {
  width: 100%;
  padding: var(--s-2) var(--s-3);
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  background: var(--c-bg-elevated);
  color: var(--c-text);
  font-size: 13px;
  box-sizing: border-box;
  outline: none;
}
.org__field input:focus,
.org__field textarea:focus {
  border-color: var(--c-accent);
}
.org__field .org__custom-role {
  justify-content: flex-start;
  width: 100%;
}
.org__field .org__custom-role input {
  width: 14px;
  height: 14px;
  padding: 0;
  margin: 0;
  flex: 0 0 auto;
}
.org__field .org__custom-role span {
  flex: 0 1 auto;
  text-align: left;
}
.org__suggest-wrap {
  position: relative;
}
.org__suggest {
  position: absolute;
  top: 100%;
  left: 0;
  right: 0;
  max-height: 160px;
  overflow-y: auto;
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  background: var(--c-bg-elevated);
  z-index: 100;
  box-shadow: var(--shadow-2);
}
.org__suggest-item {
  padding: var(--s-2) var(--s-3);
  cursor: pointer;
  border-bottom: 1px solid var(--glass-border);
  font-size: var(--f-caption);
}
.org__suggest-item:hover {
  background: var(--c-bg);
}
.org__suggest-name {
  font-weight: 500;
}

/* ── 组织仓库创建（对齐 GitCode/GitHub 建仓页）── */
.repo-create {
  display: flex;
  flex-direction: column;
  gap: var(--s-3);
  padding-top: var(--s-3);
  border-top: 1px solid var(--glass-border);
}
.repo-create__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--s-2);
}
.repo-create__title {
  font-size: var(--f-body);
  font-weight: 600;
}
.repo-create__sub {
  margin-top: 2px;
  font-size: var(--f-caption);
  color: var(--c-text-3);
}
.repo-create__providers {
  display: flex;
  flex-wrap: wrap;
  gap: var(--s-2);
}
.repo-plat {
  flex: 1 1 210px;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  background: var(--c-bg-elevated);
  color: var(--c-text);
  font-family: var(--f-family);
  font-size: 13px;
  cursor: pointer;
  text-align: left;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}
.repo-plat:hover:not(:disabled) {
  border-color: var(--c-accent);
}
.repo-plat--active {
  border-color: var(--c-accent);
  box-shadow: inset 0 0 0 1px var(--c-accent);
}
.repo-plat--off,
.repo-plat:disabled {
  opacity: 0.55;
  cursor: not-allowed;
}
.repo-plat__icon {
  display: inline-flex;
  align-items: center;
}
.repo-plat__name {
  font-weight: 600;
}
.repo-plat__acct {
  margin-left: auto;
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  color: var(--c-text-2);
  font-size: 12px;
}
.repo-plat__avatar {
  width: 18px;
  height: 18px;
  border-radius: 50%;
  object-fit: cover;
  flex-shrink: 0;
}
.repo-plat__avatar--txt {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: var(--c-bg);
  font-size: 10px;
  font-weight: 600;
}
.repo-plat__login {
  max-width: 120px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.repo-plat__off {
  margin-left: auto;
  font-size: 11px;
  color: var(--c-text-3);
}
.repo-create__empty {
  padding: 10px 12px;
  border: 1px dashed var(--glass-border);
  border-radius: var(--r-control);
  color: var(--c-text-3);
  font-size: var(--f-caption);
}
.repo-create__field {
  display: flex;
  flex-direction: column;
  gap: var(--s-1);
}
.repo-create__field > label {
  font-size: var(--f-caption);
  color: var(--c-text-2);
  font-weight: 600;
}
.repo-create__hint {
  margin: 0;
  font-size: var(--f-caption);
  color: var(--c-text-3);
}
.repo-create__hint--warn {
  color: var(--c-warn, var(--c-text-3));
}
.repo-owner {
  display: flex;
  align-items: center;
  gap: 8px;
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  padding: 4px 8px;
  background: var(--c-bg-elevated);
}
.repo-owner__avatar {
  width: 22px;
  height: 22px;
  border-radius: 50%;
  object-fit: cover;
  flex-shrink: 0;
}
.repo-owner__avatar--txt {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: var(--c-bg);
  font-size: 11px;
  font-weight: 600;
}
.repo-owner__select {
  flex: 1;
  min-width: 0;
  border: none;
  outline: none;
  background: transparent;
  color: var(--c-text);
  font-family: var(--f-family);
  font-size: 13px;
  padding: 4px 0;
}
.repo-name {
  display: flex;
  align-items: center;
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  background: var(--c-bg-elevated);
  overflow: hidden;
}
.repo-name:focus-within {
  border-color: var(--c-accent);
}
.repo-name__prefix {
  padding: 0 0 0 10px;
  color: var(--c-text-3);
  font-size: 13px;
  white-space: nowrap;
}
.repo-name input {
  flex: 1;
  min-width: 0;
  padding: 8px 10px 8px 4px;
  border: none;
  outline: none;
  background: transparent;
  color: var(--c-text);
  font-family: var(--f-family);
  font-size: 13px;
}
.repo-vis {
  display: flex;
  gap: var(--s-2);
}
.repo-vis__opt {
  flex: 1;
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 8px 10px;
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  background: var(--c-bg-elevated);
  color: var(--c-text);
  font-family: var(--f-family);
  text-align: left;
  cursor: pointer;
  transition: border-color 0.15s ease, box-shadow 0.15s ease;
}
.repo-vis__opt--active {
  border-color: var(--c-accent);
  box-shadow: inset 0 0 0 1px var(--c-accent);
}
.repo-vis__ic {
  font-size: 14px;
  line-height: 1.4;
}
.repo-vis__txt {
  display: flex;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.repo-vis__txt b {
  font-size: 12px;
  font-weight: 600;
}
.repo-vis__txt em {
  font-style: normal;
  font-size: 11px;
  color: var(--c-text-3);
  line-height: 1.35;
}
/* ── 组织详情：描述 / 关联仓库 ── */
.org__desc-block {
  margin: var(--s-2) 0 var(--s-3);
  padding: 10px 12px;
  border-radius: var(--r-control);
  background: var(--c-bg);
}
.org__desc-label {
  margin-bottom: 4px;
  font-size: var(--f-caption);
  color: var(--c-text-3);
  font-weight: 600;
}
.org__desc {
  margin: 0;
  font-size: var(--f-body);
  color: var(--c-text-2);
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-word;
}
.org-repo-section {
  margin-bottom: var(--s-3);
}
.org-repo-section:last-child {
  margin-bottom: 0;
}
.org-repo-section--org {
  padding: 10px 12px 12px;
  border: 1px solid color-mix(in srgb, var(--c-accent) 38%, var(--glass-border));
  border-radius: var(--r-card);
  background: linear-gradient(
    135deg,
    color-mix(in srgb, var(--c-accent) 10%, transparent),
    color-mix(in srgb, var(--c-accent) 3%, transparent)
  );
}
.org-repo-section__head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.org-repo-section__title {
  font-size: 13px;
  font-weight: 700;
  color: var(--c-text);
}
.org__repolist {
  display: flex;
  flex-direction: column;
  gap: var(--s-2);
}
.org__repolist-empty {
  padding: 14px;
  border: 1px dashed var(--glass-border);
  border-radius: var(--r-control);
  text-align: center;
  color: var(--c-text-3);
  font-size: 12px;
}
.org-repo {
  display: flex;
  align-items: center;
  gap: 12px;
  width: 100%;
  padding: 12px 14px;
  border: 1px solid color-mix(in srgb, var(--c-text) 9%, var(--glass-border));
  border-radius: var(--r-control);
  background: linear-gradient(
    180deg,
    var(--c-bg-elevated) 0%,
    color-mix(in srgb, var(--c-bg) 38%, var(--c-bg-elevated)) 100%
  );
  color: var(--c-text);
  font-family: var(--f-family);
  text-align: left;
  cursor: pointer;
  box-shadow: 0 1px 2px rgba(0, 0, 0, 0.03);
  transition: border-color 0.15s ease, transform 0.15s ease, box-shadow 0.15s ease;
}
.org-repo:hover {
  border-color: color-mix(in srgb, var(--c-accent) 55%, var(--glass-border));
  transform: translateY(-1px);
  box-shadow: 0 10px 28px rgba(0, 0, 0, 0.08);
}
.org-repo__icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  border-radius: 10px;
  background: color-mix(in srgb, var(--c-accent) 10%, var(--c-bg-elevated));
  color: var(--c-accent);
  border: 1px solid color-mix(in srgb, var(--c-accent) 16%, transparent);
  flex-shrink: 0;
}
.org-repo__info {
  display: flex;
  flex-direction: column;
  gap: 3px;
  flex: 1;
  min-width: 0;
}
.org-repo__name {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
  letter-spacing: 0.01em;
}
.org-repo__meta {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 11px;
  color: var(--c-text-3);
}
.org-repo-map__branch {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  color: var(--c-text-3);
}
.org-repo__branch-select {
  max-width: 160px;
  padding: 2px 6px;
  border: 1px solid var(--glass-border);
  border-radius: 6px;
  background: var(--c-bg);
  color: var(--c-text);
  font-size: 11px;
}
.org-repo-map__branch-hint {
  font-size: 11px;
  color: var(--c-text-3);
}
.org-repo-map__branch-error {
  max-width: 180px;
  font-size: 11px;
  color: var(--r);
}
.org-repo-map__branch--unset {
  opacity: 0.7;
}
.org-repo__actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}
.org-repo__link {
  padding: 4px 10px;
  border: 1px solid var(--c-border);
  border-radius: 10px;
  background: var(--c-bg-elevated);
  color: var(--c-text);
  font-size: 11px;
  font-weight: 600;
  text-decoration: none;
  white-space: nowrap;
  transition: background 0.15s ease, border-color 0.15s ease;
}
.org-repo__link:hover {
  background: color-mix(in srgb, var(--c-accent) 13%, var(--c-bg-elevated));
  border-color: var(--c-accent);
  color: var(--c-accent);
}
.org-repo--org {
  border-color: color-mix(in srgb, var(--c-accent) 32%, var(--glass-border));
  background: linear-gradient(
    180deg,
    color-mix(in srgb, var(--c-accent) 6%, var(--c-bg-elevated)) 0%,
    var(--c-bg-elevated) 100%
  );
  box-shadow: 0 4px 16px color-mix(in srgb, var(--c-accent) 8%, transparent);
}
.org-repo:focus-visible {
  outline: 2px solid var(--c-accent);
  outline-offset: 2px;
}
.org__badge--accent {
  color: var(--c-accent);
  font-weight: 600;
}
.org__badge--legacy {
  background: color-mix(in srgb, var(--c-warning, #b26b00) 14%, transparent);
  color: var(--c-warning, #b26b00);
}
.org-upgrade {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--s-3);
  margin-top: var(--s-3);
  padding: var(--s-3);
  border: 1px solid color-mix(in srgb, var(--c-warning, #b26b00) 30%, var(--c-border));
  border-radius: var(--r-2, 6px);
  background: color-mix(in srgb, var(--c-warning, #b26b00) 7%, var(--c-bg-elevated));
}
.org-upgrade__copy {
  min-width: 0;
}
.org-upgrade__copy p {
  margin: 4px 0 0;
  font-size: var(--f-caption);
  color: var(--c-text-2);
  line-height: 1.45;
}
.org-upgrade__err {
  color: var(--c-danger, #c62828) !important;
  word-break: break-word;
}

/* ── 仓库地图 ── */
.org-repo-map__hint {
  margin: 0 0 var(--s-3);
  font-size: var(--f-caption);
  color: var(--c-text-3);
  line-height: 1.45;
}
.org-repo-map__hint--legacy {
  color: var(--c-warning, #b26b00);
  font-weight: 500;
}
.org-repo-map {
  display: flex;
  flex-direction: column;
  gap: var(--s-2);
}
.org-repo-map__row {
  display: flex;
  align-items: flex-start;
  gap: var(--s-3);
  padding: 10px 12px;
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  background: var(--c-bg-elevated);
}
.org-repo-map__row--org {
  border-color: color-mix(in srgb, var(--c-accent) 34%, var(--glass-border));
  background: color-mix(in srgb, var(--c-accent) 5%, var(--c-bg-elevated));
}
.org-repo-map__main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.org-repo-map__name {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
}
.org-repo-map__purpose {
  font-size: 12px;
  color: var(--c-text-2);
  line-height: 1.45;
}
.org-repo-map__tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.org-repo-map__tag {
  padding: 1px 7px;
  border-radius: 999px;
  background: var(--c-bg);
  color: var(--c-text-3);
  font-size: 10px;
}
.org-repo-map__error {
  color: var(--c-danger);
  font-size: 11px;
}
.org-repo-map__status {
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 600;
  background: var(--c-bg);
  color: var(--c-text-3);
}
.org-repo-map__status--ready {
  color: var(--c-success);
}
.org-repo-map__status--analyzing,
.org-repo-map__status--queued {
  color: var(--c-accent);
}
.org-repo-map__status--failed {
  color: var(--c-danger);
}
.org-repo-map__actions {
  display: flex;
  gap: 6px;
  flex-shrink: 0;
}
/* ── 合并后的关联仓库地图行 ── */
.org-repo--map {
  align-items: flex-start;
}
.org-repo__purpose {
  font-size: 12px;
  color: var(--c-text-2);
  line-height: 1.45;
}
.org-repo--map .org-repo__actions {
  padding-top: 2px;
}

/* ── 能力详情弹窗：结构化、可扫读 ── */
.org-cap {
  display: flex;
  flex-direction: column;
  gap: 18px;
  padding: 2px 2px 4px;
}
.org-cap__intro {
  padding: 14px 16px;
  border: 1px solid color-mix(in srgb, var(--c-accent) 22%, var(--glass-border));
  border-radius: var(--r-control);
  background: linear-gradient(
    135deg,
    color-mix(in srgb, var(--c-accent) 7%, var(--c-bg-elevated)),
    var(--c-bg-elevated)
  );
}
.org-cap__purpose {
  font-size: 14px;
  font-weight: 500;
  color: var(--c-text);
  line-height: 1.65;
}
.org-cap__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  margin-top: 8px;
  font-size: 11px;
  color: var(--c-text-3);
}
.org-cap__section {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.org-cap__label {
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.08em;
  color: var(--c-text-3);
  text-transform: uppercase;
}
.org-cap__list {
  margin: 0;
  padding: 0;
  list-style: none;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.org-cap__list li {
  position: relative;
  padding-left: 14px;
  font-size: 13px;
  color: var(--c-text);
  line-height: 1.55;
}
.org-cap__list li::before {
  content: '';
  position: absolute;
  left: 2px;
  top: 7px;
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: var(--c-accent);
  opacity: 0.7;
}
.org-cap__list--muted li {
  color: var(--c-text-2);
}
.org-cap__list--muted li::before {
  background: var(--c-text-3);
}
.org-cap__hint {
  margin-top: 4px;
  font-size: 11px;
  color: var(--c-text-3);
  line-height: 1.5;
}
.org-cap__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.org-cap__chips span,
.org-cap__chips code {
  display: inline-flex;
  align-items: center;
  padding: 3px 9px;
  border: 1px solid color-mix(in srgb, var(--c-text) 8%, var(--glass-border));
  border-radius: 6px;
  background: var(--c-bg);
  color: var(--c-text-2);
  font-family: var(--f-mono, ui-monospace, monospace);
  font-size: 11px;
  line-height: 1.5;
}
.org-cap__chips span {
  font-family: var(--f-family);
}
.org-cap__empty {
  padding: 24px 16px;
  border: 1px dashed var(--glass-border);
  border-radius: var(--r-control);
  color: var(--c-text-3);
  font-size: 12px;
  text-align: center;
}
.org-repo__link--btn {
  display: inline-flex;
  align-items: center;
  text-decoration: none;
}
.org-summary__repos {
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.org-summary__repo {
  padding: 12px 14px;
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  background: var(--c-bg-elevated);
}
.org-summary__repo-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
}
.org-summary__repo-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--c-text);
  word-break: break-all;
}
.org-summary__repo-purpose {
  margin-top: 6px;
  font-size: 12px;
  line-height: 1.6;
  color: var(--c-text-2);
}

/* ── 关联仓库选择弹窗 ── */
.org-bind__search {
  width: 100%;
  padding: var(--s-2) var(--s-3);
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  background: var(--c-bg-elevated);
  color: var(--c-text);
  font-family: var(--f-family);
  font-size: 13px;
  outline: none;
  box-sizing: border-box;
}
.org-bind__search:focus {
  border-color: var(--c-accent);
}
.org-bind__list {
  max-height: min(48vh, 360px);
  overflow-y: auto;
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  padding: 4px;
}
.org-bind__item {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 8px 10px;
  border-radius: var(--r-control);
  cursor: pointer;
  transition: background 0.15s ease;
}
.org-bind__item:hover {
  background: var(--c-bg);
}
.org-bind__main {
  display: flex;
  align-items: center;
  gap: 10px;
  flex: 1;
  min-width: 0;
  cursor: pointer;
}
.org-bind__branch {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
.org-bind__branch-label,
.org-bind__branch-hint {
  font-size: 11px;
  color: var(--c-text-3);
}
.org-bind__branch-select {
  max-width: 160px;
  padding: 3px 6px;
  border: 1px solid var(--glass-border);
  border-radius: 6px;
  background: var(--c-bg);
  color: var(--c-text);
  font-size: 12px;
}
.org-bind__branch-error {
  max-width: 220px;
  font-size: 11px;
  color: var(--r);
}
.org-bind__item input[type='checkbox'] {
  width: 15px;
  height: 15px;
  accent-color: var(--c-accent);
  flex-shrink: 0;
}
.org-bind__info {
  display: flex;
  flex-direction: column;
  gap: 2px;
  flex: 1;
  min-width: 0;
}
.org-bind__name {
  font-size: 13px;
  font-weight: 600;
}
.org-bind__meta {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 11px;
  color: var(--c-text-3);
}

/* ── 项目路径：所有者下拉 + 路径输入（对齐 GitCode 新建项目） ── */
.repo-name__input {
  width: 100%;
  padding: var(--s-2) var(--s-3);
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  background: var(--c-bg-elevated);
  color: var(--c-text);
  font-family: var(--f-family);
  font-size: 13px;
  box-sizing: border-box;
  outline: none;
}
.repo-name__input:focus {
  border-color: var(--c-accent);
}
.repo-path {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 4px 8px;
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  background: var(--c-bg-elevated);
}
.repo-path:focus-within {
  border-color: var(--c-accent);
}
.repo-path__avatar {
  width: 20px;
  height: 20px;
  border-radius: 50%;
  object-fit: cover;
  flex-shrink: 0;
}
.repo-path__avatar--txt {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  background: var(--c-bg);
  font-size: 10px;
  font-weight: 600;
}
.repo-path__owner {
  max-width: 45%;
  border: none;
  outline: none;
  background: transparent;
  color: var(--c-text);
  font-family: var(--f-family);
  font-size: 13px;
  font-weight: 600;
  padding: 4px 0;
}
.repo-path__sep {
  color: var(--c-text-3);
  flex-shrink: 0;
}
.repo-path__input {
  flex: 1;
  min-width: 0;
  border: none;
  outline: none;
  background: transparent;
  color: var(--c-text);
  font-family: var(--f-family);
  font-size: 13px;
  padding: 4px 0;
}
.repo-path__fixed {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--c-text);
  font-size: 13px;
}

/* ── 组织详情：对齐工作台视觉规范 ── */
.org {
  --org-warn-ink: color-mix(in srgb, #f5a623 58%, var(--wb-ink, #1d1d1f));
  padding: 24px 28px 40px;
  color: var(--wb-ink, #1d1d1f);
  font-family: -apple-system, huaweisans, "Helvetica Neue", Helvetica, Arial,
    "PingFang SC", "Hiragino Sans GB", stheiti, "Microsoft YaHei", "Microsoft JhengHei", simsun, sans-serif;
  font-size: 13px;
  line-height: 1.55;
}
.org .org__back { margin-bottom: 12px; }
.org .org__dcard {
  box-sizing: border-box;
  padding: 18px 20px !important;
  margin-bottom: 12px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 14px;
  background: var(--c);
  box-shadow: none;
}
.org .org__dhead { gap: 14px; margin-bottom: 14px; align-items: center; }
.org .org__dicon {
  position: relative;
  width: 40px;
  height: 40px;
  flex: none;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 10px;
  background: var(--wb-side, #f7f7f8);
  color: transparent;
  font-size: 0;
}
.org .org__dicon::before {
  content: '';
  display: block;
  width: 20px;
  height: 20px;
  background: var(--wb-muted, #6e6e73);
  -webkit-mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23000' stroke-width='1.7' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M4 21V5a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v16'/%3E%3Cpath d='M16 9h2a2 2 0 0 1 2 2v10'/%3E%3Cpath d='M2 21h20'/%3E%3Cpath d='M8 7h2M8 11h2M8 15h2'/%3E%3C/svg%3E") center / contain no-repeat;
  mask: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23000' stroke-width='1.7' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpath d='M4 21V5a2 2 0 0 1 2-2h8a2 2 0 0 1 2 2v16'/%3E%3Cpath d='M16 9h2a2 2 0 0 1 2 2v10'/%3E%3Cpath d='M2 21h20'/%3E%3Cpath d='M8 7h2M8 11h2M8 15h2'/%3E%3C/svg%3E") center / contain no-repeat;
}
.org .org__dname {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  color: var(--wb-ink, #1d1d1f);
  font-size: 18px;
  font-weight: 700;
  line-height: 1.4;
}
.org .org__dname .org__badge { margin-left: 0; }
.org .org__badge {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 4px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-muted, #6e6e73);
  font-size: 11px;
  font-weight: 500;
  line-height: 1.4;
  vertical-align: middle;
}
.org .org__badge--legacy {
  border-color: color-mix(in srgb, #f5a623 30%, var(--wb-line));
  background: color-mix(in srgb, #f5a623 11%, var(--c));
  color: var(--org-warn-ink);
  font-weight: 600;
}
.org .org__badge--accent {
  border-color: color-mix(in srgb, var(--wb-blue, #0071e3) 22%, transparent);
  background: color-mix(in srgb, var(--wb-blue, #0071e3) 9%, var(--c));
  color: var(--wb-blue, #0071e3);
}
.org .org__meta { color: var(--wb-muted, #6e6e73); font-size: 12px; line-height: 1.5; }
.org .org__dhead .org__meta { margin-top: 3px; color: var(--wb-subtle, #86868b); }
.org .org__desc-block {
  margin: 0;
  padding: 14px 16px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 12px;
  background: var(--wb-side, #f7f7f8);
}
.org .org__desc-label {
  margin-bottom: 4px;
  color: var(--wb-muted, #6e6e73);
  font-size: 12px;
  font-weight: 600;
}
.org .org__desc {
  margin: 0;
  color: var(--wb-ink, #1d1d1f);
  font-size: 13px;
  line-height: 1.6;
}
.org .org__dmeta { margin-top: 12px; color: var(--wb-muted, #6e6e73); font-size: 12px; }
.org .org-upgrade {
  align-items: center;
  gap: 16px;
  margin-top: 14px;
  padding: 14px 16px;
  border: 1px solid color-mix(in srgb, #f5a623 28%, var(--wb-line));
  border-radius: 12px;
  background: color-mix(in srgb, #f5a623 7%, var(--c));
}
.org .org-upgrade__copy { flex: 1; min-width: 0; }
.org .org-upgrade__copy strong {
  display: block;
  color: var(--wb-ink, #1d1d1f);
  font-size: 13px;
  font-weight: 600;
  line-height: 1.5;
}
.org .org-upgrade__copy p { margin-top: 4px; color: var(--wb-muted, #6e6e73); font-size: 12px; line-height: 1.6; }
.org .org-upgrade__err { color: var(--wb-btn-danger, #ff3b30) !important; }
.org .org-upgrade > .a-btn { flex: none; }
.org .org__hint { padding: 16px 4px; color: var(--wb-muted, #6e6e73); font-size: 12px; line-height: 1.55; }
.org > .org__hint { text-align: center; }
.org .org__hint--err { color: var(--wb-btn-danger, #ff3b30); font-size: 13px; }
.org .org__hint--err:has(> strong) {
  display: flex;
  flex-direction: column;
  align-items: flex-start;
  gap: 6px;
  margin-bottom: 12px;
  padding: 14px 16px;
  border: 1px solid var(--wb-btn-danger-line, #f3c2c0);
  border-radius: 12px;
  background: var(--wb-btn-danger-hover, #fdf1f1);
  color: var(--wb-btn-danger, #ff3b30);
  font-size: 13px;
  line-height: 1.55;
  text-align: left;
}
.org .org__hint--err:has(> strong) strong { font-size: 13px; font-weight: 600; line-height: 1.5; }
.org .org__hint--err:has(> strong) p { margin: 0; color: var(--wb-muted, #6e6e73); font-size: 12px; line-height: 1.6; }
.org .org__hint--err:has(> strong) .a-btn { margin-top: 4px; }
.org .org__dcard .org__hint:not(.org__hint--err) {
  padding: 18px 16px;
  border: 1px dashed var(--wb-line, #ececee);
  border-radius: 10px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-subtle, #86868b);
  font-size: 12px;
  text-align: center;
}
.org .org__mhead { gap: 12px; margin-bottom: 12px; }
.org .org__mhead h3 {
  display: flex;
  align-items: baseline;
  gap: 6px;
  color: var(--wb-ink, #1d1d1f);
  font-size: 14px;
  font-weight: 600;
  line-height: 1.5;
}
.org .org__mhead h3 .org__meta { color: var(--wb-subtle, #86868b); font-size: 12px; font-weight: 400; }
.org .org__mhead-actions { gap: 8px; }
.org .org-repo-map__hint { margin: 0 0 10px; color: var(--wb-muted, #6e6e73); font-size: 12px; line-height: 1.55; }
.org .org-repo-map__hint--legacy {
  padding: 8px 10px;
  border: 1px solid color-mix(in srgb, #f5a623 26%, var(--wb-line));
  border-radius: 8px;
  background: color-mix(in srgb, #f5a623 7%, var(--c));
  color: var(--org-warn-ink);
  font-weight: 500;
}
.org .org-repo-section { margin-bottom: 10px; }
.org .org-repo-section--org {
  padding: 12px 14px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 12px;
  background: var(--wb-side, #f7f7f8);
}
.org .org-repo-section__head { margin-bottom: 8px; }
.org .org-repo-section__title { color: var(--wb-ink, #1d1d1f); font-size: 13px; font-weight: 600; }
.org .org__repolist { gap: 8px; }
.org .org__repolist-empty {
  padding: 16px 14px;
  border: 1px dashed var(--wb-line, #ececee);
  border-radius: 10px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-subtle, #86868b);
  font-size: 12px;
}
.org .org-repo {
  gap: 10px;
  padding: 12px 14px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 10px;
  background: var(--c);
  box-shadow: none;
  transition: background-color .14s ease, border-color .14s ease;
}
.org .org-repo:hover {
  border-color: var(--wb-field-line, #e3e3e7);
  background: var(--wb-side, #f7f7f8);
  transform: none;
  box-shadow: none;
}
.org .org-repo--org { border-color: var(--wb-line, #ececee); background: var(--c); box-shadow: none; }
.org .org-repo--org:hover { border-color: var(--wb-field-line, #e3e3e7); background: var(--wb-side, #f7f7f8); }
.org .org-repo__icon {
  width: 34px;
  height: 34px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 8px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-muted, #6e6e73);
}
.org .org-repo__name { color: var(--wb-ink, #1d1d1f); font-size: 13px; font-weight: 600; }
.org .org-repo__meta { color: var(--wb-subtle, #86868b); font-size: 12px; }
.org .org-repo__purpose { color: var(--wb-muted, #6e6e73); font-size: 12px; line-height: 1.55; }
.org .org-repo-map__branch,
.org .org-repo-map__branch-hint { color: var(--wb-muted, #6e6e73); font-size: 12px; }
.org .org-repo-map__branch--unset { color: var(--wb-subtle, #86868b); opacity: 1; }
.org .org-repo__branch-select {
  height: 28px;
  padding: 0 8px;
  border: 1px solid var(--wb-field-line, #e3e3e7);
  border-radius: 8px;
  background: var(--c);
  color: var(--wb-ink, #1d1d1f);
  font-family: inherit;
  font-size: 12px;
}
.org .org-repo-map__tag,
.org .org-repo-map__status {
  display: inline-flex;
  align-items: center;
  padding: 2px 7px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 4px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-muted, #6e6e73);
  font-size: 11px;
  font-weight: 500;
  line-height: 1.4;
}
.org .org-repo-map__status--ready {
  border-color: color-mix(in srgb, #34c759 28%, var(--wb-line));
  background: color-mix(in srgb, #34c759 9%, var(--c));
  color: color-mix(in srgb, #34c759 60%, var(--wb-ink));
}
.org .org-repo-map__status--analyzing,
.org .org-repo-map__status--queued {
  border-color: color-mix(in srgb, var(--wb-blue, #0071e3) 22%, transparent);
  background: color-mix(in srgb, var(--wb-blue, #0071e3) 8%, var(--c));
  color: var(--wb-blue, #0071e3);
}
.org .org-repo-map__status--failed {
  border-color: var(--wb-btn-danger-line, #f3c2c0);
  background: var(--wb-btn-danger-hover, #fdf1f1);
  color: var(--wb-btn-danger, #ff3b30);
}
.org .org-repo__link,
.org .org-repo__link--btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  height: 28px;
  padding: 0 10px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 8px;
  background: var(--c);
  color: var(--wb-ink, #1d1d1f);
  font-size: 12px;
  font-weight: 500;
  line-height: 1;
  box-shadow: none;
}
.org .org-repo__link:hover,
.org .org-repo__link--btn:hover {
  border-color: var(--wb-field-line, #e3e3e7);
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-ink, #1d1d1f);
}
.org .org__mrow {
  gap: 10px;
  padding: 12px 0;
  border-bottom: 1px solid var(--wb-line, #ececee);
}
.org .org__mrow:last-child { padding-bottom: 2px; border-bottom: 0; }
.org .org__mavatar {
  width: 32px;
  height: 32px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 50%;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-muted, #6e6e73);
  font-size: 12px;
  font-weight: 600;
}
.org .org__mname { color: var(--wb-ink, #1d1d1f); font-size: 13px; font-weight: 600; line-height: 1.45; }
.org .org__mrow .org__meta { color: var(--wb-subtle, #86868b); font-size: 12px; }
.org .org__role {
  display: inline-flex;
  align-items: center;
  padding: 2px 8px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 4px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-muted, #6e6e73);
  font-size: 11px;
  font-weight: 500;
  line-height: 1.4;
}
.org .org__role.role-owner {
  border-color: color-mix(in srgb, #34c759 28%, var(--wb-line));
  background: color-mix(in srgb, #34c759 9%, var(--c));
  color: color-mix(in srgb, #34c759 60%, var(--wb-ink));
}
.org .org__role.role-admin {
  border-color: color-mix(in srgb, var(--wb-blue, #0071e3) 22%, transparent);
  background: color-mix(in srgb, var(--wb-blue, #0071e3) 8%, var(--c));
  color: var(--wb-blue, #0071e3);
}
.org .org__dactions { justify-content: flex-start; gap: 8px; padding: 14px 20px !important; }
</style>

<!-- 创建组织弹窗的控件尺度。AGInput / AGButton 的内部元素只带各自组件的 scopeId，
     scoped 选择器命中不了，只能放在非 scoped 块里；所有选择器都挂在 .org__form--create
     或 .org-create__btn 之下，不会落到页面其他表单。 -->
<style>
/* 创建组织弹窗外壳：宽度与高度随视口收缩并保持居中，内边距与表单的紧凑尺度对齐。 */
.a-modal.a-modal--lg:has(.org__form--create) {
  width: min(720px, calc(100vw - 32px));
  max-width: calc(100vw - 32px);
  max-height: min(720px, calc(100vh - 48px));
  border-radius: 14px;
}
.a-modal.a-modal--lg:has(.org__form--create) .a-modal__title {
  padding: 16px 20px;
  border-bottom: 1px solid #ececee;
  color: #1d1d1f;
  font-size: 15px;
  font-weight: 700;
}
/* 标题文字的字形与行高对齐原型创建空间弹窗的标题栏。 */
.a-modal.a-modal--lg:has(.org__form--create) .a-modal__title-text {
  color: #1d1d1f;
  font-family: -apple-system, huaweisans, "Helvetica Neue", helvetica, arial, "PingFang SC", "Hiragino Sans GB", stheiti, "Microsoft YaHei", "Microsoft JhengHei", simsun, sans-serif;
  font-size: 15px;
  font-weight: 700;
  line-height: 1.55;
  letter-spacing: normal;
}
.a-modal.a-modal--lg:has(.org__form--create) .a-modal__close {
  width: auto;
  height: auto;
  padding: 0;
  border: 0;
  border-radius: 0;
  background: none;
  color: inherit;
  font-weight: 400;
  line-height: 1;
}
.a-modal.a-modal--lg:has(.org__form--create) .a-modal__close:hover {
  color: inherit;
  border: 0;
  background: none;
}
.a-modal.a-modal--lg:has(.org__form--create) .a-modal__body {
  padding: 10px 24px;
}
.a-modal.a-modal--lg:has(.org__form--create) .a-modal__footer {
  margin-top: 0;
  padding: 9px 24px;
  border-top-color: #ececee;
  gap: 8px;
}
/* 弹窗底部按钮取原型通用按钮的尺寸、字重与主次配色。 */
.a-modal.a-modal--lg:has(.org__form--create) .a-modal__footer .a-btn {
  gap: 6px;
  height: 32px;
  padding: 0 16px;
  border: 1px solid #ececee;
  border-radius: 10px;
  background: #fff;
  color: #1d1d1f;
  font-family: -apple-system, huaweisans, "Helvetica Neue", helvetica, arial, "PingFang SC", "Hiragino Sans GB", stheiti, "Microsoft YaHei", "Microsoft JhengHei", simsun, sans-serif;
  font-size: 13px;
  font-weight: 400;
  line-height: 1.55;
  transition: background 0.14s, transform 0.05s;
}
.a-modal.a-modal--lg:has(.org__form--create) .a-modal__footer .a-btn--plain:not(:disabled):hover {
  border-color: #ececee;
  background: #ececee;
  color: #1d1d1f;
}
.a-modal.a-modal--lg:has(.org__form--create) .a-modal__footer .a-btn--plain:not(:disabled):active {
  transform: scale(0.98);
}
.a-modal.a-modal--lg:has(.org__form--create) .a-modal__footer .a-btn--primary {
  border-color: #1d1d1f;
  background: #1d1d1f;
  color: #fff;
}
.a-modal.a-modal--lg:has(.org__form--create) .a-modal__footer .a-btn--primary:not(:disabled):hover {
  border-color: #000;
  background: #000;
  color: #fff;
}

.org__form--create .a-field {
  gap: 3px;
}
.org__form--create .a-field > .a-field__label {
  color: #6e6e73;
  font-size: 12px;
  font-weight: 600;
}
.org__form--create .a-field .a-input {
  box-sizing: border-box;
  width: 100%;
  padding: 7px 11px;
  border: 1px solid #ececee;
  border-radius: 8px;
  background: #fff;
  color: #1d1d1f;
  font-size: 13px;
}
.org__form--create .a-field .a-input::placeholder {
  color: #86868b;
}
.org__form--create .a-field .a-input:focus {
  border-color: #0071e3;
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.12);
}
.org__form--create .a-field .a-input--invalid {
  border-color: var(--c-danger);
}

/* 组织仓库区块：与上方字段同一套标签 / 控件尺度。 */
.org__form--create .repo-create {
  gap: 10px;
  padding-top: 10px;
  border-top-color: #ececee;
}
.org__form--create .repo-create__title {
  color: #1d1d1f;
  font-size: 14px;
  font-weight: 700;
}
.org__form--create .repo-create__sub {
  font-size: 12px;
  color: #86868b;
}
.org__form--create .repo-create__field {
  gap: 3px;
}
.org__form--create .repo-create__field > label {
  color: #6e6e73;
  font-size: 12px;
  font-weight: 600;
}
.org__form--create .repo-create__hint {
  font-size: 11px;
  color: #86868b;
}
.org__form--create .repo-create__hint--warn {
  color: var(--c-warn, var(--c-text-3));
}
.org__form--create .repo-create__empty {
  padding: 12px;
  border-color: #e3e3e7;
  border-radius: 8px;
  color: #86868b;
  font-size: 12px;
}
.org__form--create .repo-plat,
.org__form--create .repo-vis__opt {
  padding: 6px 10px;
  border-color: #e3e3e7;
  border-radius: 8px;
  background: #fff;
  font-size: 13px;
}
.org__form--create .repo-create__providers {
  gap: 5px;
}
.org__form--create .repo-plat--active,
.org__form--create .repo-vis__opt--active {
  border-color: #0071e3;
  box-shadow: inset 0 0 0 1px #0071e3;
}
.org__form--create .repo-plat__acct,
.org__form--create .repo-plat__off {
  font-size: 12px;
}
.org__form--create .repo-vis__txt b {
  color: #1d1d1f;
  font-size: 13px;
  font-weight: 600;
}
.org__form--create .repo-vis__txt em {
  font-size: 12px;
  color: #86868b;
}
.org__form--create .repo-create .repo-name__input {
  box-sizing: border-box;
  width: 100%;
  padding: 7px 11px;
  border-color: #ececee;
  border-radius: 8px;
  background: #fff;
  color: #1d1d1f;
  font-size: 13px;
}
.org__form--create .repo-create .repo-name__input:focus {
  border-color: #0071e3;
  box-shadow: 0 0 0 3px rgba(0, 113, 227, 0.12);
}
/* 路径行含所有者下拉提示，用最小高度而非固定高度，避免提示换行时被裁。 */
.org__form--create .repo-create .repo-path {
  min-height: 0;
  padding: 3px 8px;
  border-color: #ececee;
  border-radius: 8px;
  background: #fff;
  gap: 6px;
}
.org__form--create .repo-create .repo-path__owner,
.org__form--create .repo-create .repo-path__input,
.org__form--create .repo-create .repo-path__fixed {
  color: #1d1d1f;
  font-size: 13px;
}
.org__form--create .repo-create .repo-path__avatar {
  width: 20px;
  height: 20px;
}

@media (max-width: 600px) {
  .a-modal.a-modal--lg:has(.org__form--create) {
    max-height: calc(100vh - 32px);
  }
  .a-modal.a-modal--lg:has(.org__form--create) .a-modal__body {
    padding: 10px 16px;
  }
  .a-modal.a-modal--lg:has(.org__form--create) .a-modal__footer {
    padding: 9px 16px;
  }
}

/* ── 组织页通用弹框（添加成员 / 编辑组织 / 关联仓库 / 转移等）：对齐工作台弹窗规范 ── */
.a-modal:not(.a-modal--lg):has(.org__form) {
  box-sizing: border-box;
  width: min(520px, calc(100vw - 32px));
  min-width: 0;
  max-width: calc(100vw - 32px);
  max-height: min(86vh, 720px);
  padding: 0;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 14px;
  background: var(--c);
  color: var(--wb-ink, #1d1d1f);
  box-shadow: 0 24px 60px -20px rgba(0, 0, 0, .4);
  -webkit-backdrop-filter: none;
  backdrop-filter: none;
  font-family: -apple-system, huaweisans, "Helvetica Neue", Helvetica, Arial,
    "PingFang SC", "Hiragino Sans GB", stheiti, "Microsoft YaHei", "Microsoft JhengHei", simsun, sans-serif;
  font-size: 13px;
  line-height: 1.55;
  overflow: hidden;
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-modal__title {
  flex-shrink: 0;
  margin: 0;
  padding: 16px 20px;
  border-bottom: 1px solid var(--wb-line, #ececee);
  color: var(--wb-ink, #1d1d1f);
  font-size: 15px;
  font-weight: 700;
  line-height: 1.55;
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-modal__title-text {
  color: inherit;
  font: inherit;
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-modal__close {
  width: 28px;
  height: 28px;
  border: 0;
  border-radius: 8px;
  background: transparent;
  color: var(--wb-muted, #6e6e73);
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-modal__close:hover {
  border: 0;
  background: var(--wb-hover, #ececee);
  color: var(--wb-ink, #1d1d1f);
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-modal__body {
  padding: 18px 20px;
  font-size: 13px;
  line-height: 1.55;
  overflow-y: auto;
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-modal__footer {
  flex-shrink: 0;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 0;
  padding: 14px 20px;
  border-top: 1px solid var(--wb-line, #ececee);
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-modal__footer .a-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  box-sizing: border-box;
  height: 32px;
  min-height: 32px;
  padding: 0 16px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 10px;
  background: var(--c);
  color: var(--wb-ink, #1d1d1f);
  font-family: inherit;
  font-size: 13px;
  font-weight: 400;
  line-height: 1.55;
  white-space: nowrap;
  box-shadow: none;
  cursor: pointer;
  transition: background-color .14s ease, border-color .14s ease, color .14s ease, transform .05s ease;
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-modal__footer .a-btn--plain:not(:disabled):hover {
  border-color: var(--wb-line, #ececee);
  background: var(--wb-hover, #ececee);
  color: var(--wb-ink, #1d1d1f);
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-modal__footer .a-btn--primary {
  border-color: var(--wb-ink, #1d1d1f);
  background: var(--wb-ink, #1d1d1f);
  color: var(--c);
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-modal__footer .a-btn--primary:not(:disabled):hover {
  border-color: color-mix(in srgb, var(--wb-ink, #1d1d1f) 82%, #000);
  background: color-mix(in srgb, var(--wb-ink, #1d1d1f) 82%, #000);
  color: var(--c);
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-modal__footer .a-btn--danger {
  border-color: var(--wb-btn-danger-line, #f3c2c0);
  background: var(--c);
  color: var(--wb-btn-danger, #ff3b30);
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-modal__footer .a-btn--danger:not(:disabled):hover {
  border-color: var(--wb-btn-danger-line, #f3c2c0);
  background: var(--wb-btn-danger-hover, #fdf1f1);
  color: var(--wb-btn-danger, #ff3b30);
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-modal__footer .a-btn:not(:disabled):active {
  transform: scale(.98);
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-modal__footer .a-btn:disabled {
  opacity: .4;
  cursor: not-allowed;
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-modal__footer .a-btn:focus-visible {
  outline: 2px solid rgba(0, 113, 227, .45);
  outline-offset: 1px;
}
.a-modal:not(.a-modal--lg):has(.org__form) .org__form { gap: 14px; }
.a-modal:not(.a-modal--lg):has(.org__form) .org__form-row { gap: 12px; }
.a-modal:not(.a-modal--lg):has(.org__form) .org__field { gap: 6px; }
.a-modal:not(.a-modal--lg):has(.org__form) .org__field label,
.a-modal:not(.a-modal--lg):has(.org__form) .a-field__label {
  color: var(--wb-muted, #6e6e73);
  font-size: 12px;
  font-weight: 600;
  line-height: 1.4;
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-field { gap: 6px; }
.a-modal:not(.a-modal--lg):has(.org__form) .org__field input:not([type='checkbox']):not([type='radio']),
.a-modal:not(.a-modal--lg):has(.org__form) .org__field textarea,
.a-modal:not(.a-modal--lg):has(.org__form) .a-field .a-input,
.a-modal:not(.a-modal--lg):has(.org__form) .a-select select,
.a-modal:not(.a-modal--lg):has(.org__form) .org-bind__search {
  box-sizing: border-box;
  display: block;
  width: 100%;
  height: 38px;
  min-height: 38px;
  padding: 9px 11px;
  border: 1px solid var(--wb-field-line, #e3e3e7);
  border-radius: 8px;
  background: var(--c);
  color: var(--wb-ink, #1d1d1f);
  font-family: inherit;
  font-size: 13px;
  line-height: 1.55;
  box-shadow: none;
  outline: none;
  transition: border-color .14s ease, box-shadow .14s ease;
}
.a-modal:not(.a-modal--lg):has(.org__form) .org__field textarea {
  height: auto;
  min-height: 76px;
  resize: vertical;
}
.a-modal:not(.a-modal--lg):has(.org__form) .a-select { width: 100%; }
.a-modal:not(.a-modal--lg):has(.org__form) .a-select select {
  appearance: none;
  -webkit-appearance: none;
  padding-right: 32px;
  background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16' fill='%2386868b'%3E%3Cpath d='M3.16 5.36a.61.61 0 0 1 .79-.07l.09.07L8 9.32l3.96-3.96a.61.61 0 0 1 .79-.07l.09.07c.22.22.24.55.07.79l-.07.09-4.4 4.4a.61.61 0 0 1-.79.07l-.09-.07-4.4-4.4a.628.628 0 0 1 0-.88z'/%3E%3C/svg%3E");
  background-repeat: no-repeat;
  background-position: right 11px center;
  background-size: 14px 14px;
}
.a-modal:not(.a-modal--lg):has(.org__form) .org__field input::placeholder,
.a-modal:not(.a-modal--lg):has(.org__form) .org__field textarea::placeholder,
.a-modal:not(.a-modal--lg):has(.org__form) .a-field .a-input::placeholder,
.a-modal:not(.a-modal--lg):has(.org__form) .org-bind__search::placeholder {
  color: var(--wb-subtle, #86868b);
}
.a-modal:not(.a-modal--lg):has(.org__form) .org__field input:focus,
.a-modal:not(.a-modal--lg):has(.org__form) .org__field textarea:focus,
.a-modal:not(.a-modal--lg):has(.org__form) .a-field .a-input:focus,
.a-modal:not(.a-modal--lg):has(.org__form) .a-select select:focus,
.a-modal:not(.a-modal--lg):has(.org__form) .org-bind__search:focus {
  border-color: var(--wb-blue, #0071e3);
  box-shadow: 0 0 0 3px rgba(0, 113, 227, .12);
}
.a-modal:not(.a-modal--lg):has(.org__form) .org__suggest {
  margin-top: 4px;
  max-height: 180px;
  padding: 4px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 10px;
  background: var(--c);
  box-shadow: 0 10px 24px -8px rgba(0, 0, 0, .18);
}
.a-modal:not(.a-modal--lg):has(.org__form) .org__suggest-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 8px 10px;
  border-bottom: 0;
  border-radius: 8px;
  color: var(--wb-ink, #1d1d1f);
  font-size: 12.5px;
  line-height: 1.5;
}
.a-modal:not(.a-modal--lg):has(.org__form) .org__suggest-item:hover { background: var(--wb-side, #f7f7f8); }
.a-modal:not(.a-modal--lg):has(.org__form) .org__suggest-name { font-weight: 600; }
.a-modal:not(.a-modal--lg):has(.org__form) .org__form .org__meta { color: var(--wb-subtle, #86868b); font-size: 12px; }
.a-modal:not(.a-modal--lg):has(.org__form) .org__form .org__hint {
  margin: 0;
  padding: 10px 12px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 8px;
  background: var(--wb-side, #f7f7f8);
  color: var(--wb-muted, #6e6e73);
  font-size: 12px;
  line-height: 1.55;
  text-align: left;
}
.a-modal:not(.a-modal--lg):has(.org__form) .org-bind__list {
  padding: 4px;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 10px;
}
.a-modal:not(.a-modal--lg):has(.org__form) .org-bind__item { border-radius: 8px; }
.a-modal:not(.a-modal--lg):has(.org__form) .org-bind__item:hover { background: var(--wb-side, #f7f7f8); }
.a-modal:not(.a-modal--lg):has(.org__form) .org-bind__name { color: var(--wb-ink, #1d1d1f); font-size: 13px; font-weight: 600; }
.a-modal:not(.a-modal--lg):has(.org__form) .org-bind__meta { color: var(--wb-subtle, #86868b); font-size: 12px; }
@media (max-width: 600px) {
  .a-modal:not(.a-modal--lg):has(.org__form) .a-modal__title { padding: 14px 16px; }
  .a-modal:not(.a-modal--lg):has(.org__form) .a-modal__body { padding: 14px 16px; }
  .a-modal:not(.a-modal--lg):has(.org__form) .a-modal__footer { padding: 12px 16px; }
}

</style>
