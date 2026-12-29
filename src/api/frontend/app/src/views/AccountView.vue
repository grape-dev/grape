<template>
  <div class="ac">
    <div class="ac__head">
      <div>
        <h1>{{ t('center_title') }}</h1>
        <p>{{ t('center_desc') }}</p>
      </div>
    </div>
    <div class="ac__layout">
      <nav class="stabs ac__nav">
        <a
          v-for="tb in tabs"
          :key="tb.id"
          :class="{ ac: tab === tb.id }"
          @click="switchTab(tb.id)"
        >
          <svg class="ac__nav-ico" viewBox="0 0 24 24" aria-hidden="true">
            <template v-if="tb.id === 'profile'">
              <circle cx="12" cy="8" r="4" />
              <path d="M4 21c0-4.2 3.6-6.5 8-6.5s8 2.3 8 6.5" />
            </template>
            <template v-else-if="tb.id === 'security'">
              <rect x="4" y="10" width="16" height="10" rx="2" />
              <path d="M8 10V7a4 4 0 018 0v3" />
            </template>
            <template v-else-if="tb.id === 'credentials'">
              <circle cx="7.5" cy="15.5" r="4.5" />
              <path d="M10.8 12.2 20 3M15.5 7.5l3 3L22 7l-3-3" />
            </template>
            <template v-else-if="tb.id === 'llm'">
              <rect x="6" y="6" width="12" height="12" rx="2" />
              <path d="M9 2v4m6-4v4M9 18v4m6-4v4M2 9h4m-4 6h4m12-6h4m-4 6h4" />
            </template>
            <template v-else-if="tb.id === 'appearance'">
              <path
                d="M12 22a10 10 0 1 1 10-10c0 2.5-2 4-4 4h-1.5a2 2 0 0 0-1.2 3.6c.4.3.7.8.7 1.4a2 2 0 0 1-2 2z"
              />
              <circle cx="7.5" cy="10.5" r="1" />
              <circle cx="12" cy="7.5" r="1" />
              <circle cx="16.5" cy="10.5" r="1" />
            </template>
            <template v-else-if="tb.id === 'im'">
              <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
            </template>
            <template v-else>
              <path d="M8 9l-4 3 4 3M16 9l4 3-4 3M13.5 7l-3 10" />
            </template>
          </svg>
          <span>{{ tb.label }}</span>
        </a>
      </nav>
      <div id="accountTabContent" class="ac__content" :class="{ 'ac__content--wide': tab === 'im' }">
        <TinyLoadingTip v-if="tabLoading" :text="t('loading')" />
        <div v-else-if="tabError" class="error">{{ tabError }}</div>

        <!-- ═══ profile ═══ -->
        <template v-else-if="tab === 'profile'">
          <div class="cd">
            <div class="cd-h">
              <h2>{{ t('basic_info') }}</h2>
            </div>
            <div class="srow">
              <label>{{ t('username') }}</label
              ><input type="text" :value="profile.username" disabled class="ac__disabled" />
            </div>
            <div class="srow">
              <label>{{ t('email_label') }}</label
              ><input
                type="text"
                :value="profile.email || ''"
                disabled
                class="ac__disabled"
                :placeholder="t('email_not_set')"
              />
            </div>
            <div class="srow">
              <label>{{ t('nickname') }}</label
              ><input v-model="nickname" type="text" />
            </div>
            <button class="bt bt-p mt8" @click="saveProfile">{{ t('save') }}</button>
          </div>
        </template>

        <!-- ═══ security ═══ -->
        <template v-else-if="tab === 'security'">
          <!-- 密码管理 -->
          <div class="cd">
            <div class="cd-h">
              <h2>{{ t('password') }}</h2>
            </div>
            <template v-if="profile.has_password">
              <p class="tx t2 ac__mb">{{ t('password_already_set') }}</p>
              <button class="bt bt-p" @click="showChangePassword">
                {{ t('change_password') }}
              </button>
            </template>
            <template v-else>
              <p class="tx t2 ac__mb">{{ t('password_not_set') }}</p>
              <button class="bt bt-p" @click="showSetPassword">{{ t('set_password') }}</button>
            </template>
          </div>
          <!-- 邮箱管理（Issue #5236：邮件服务未配置时保留降级说明卡，不再整块隐藏） -->
          <div class="cd">
            <div class="cd-h">
              <h2>{{ t('email_label') }}</h2>
            </div>
            <template v-if="emailConfigured === false">
              <p class="tx t2 ac__mb">{{ t('email_service_not_configured_card') }}</p>
              <p class="tx t2 ac__mb">
                <a
                  class="ac__helplink"
                  :href="EMAIL_CONFIG_HELP_URL"
                  target="_blank"
                  rel="noopener"
                  >{{ t('email_view_config_help') }}</a
                >
              </p>
            </template>
            <template v-else>
              <p class="tx t2 ac__mb">{{ profile.email || t('email_not_set') }}</p>
              <!-- Issue #4481：内测申请邮箱在建号/登录后已同步（或冲突保留）的提示 -->
              <p v-if="betaEmailSynced" class="tx t2 ac__mb ac__betasync">
                {{ t('beta_email_synced', { email: betaApplyEmailStatus.email_masked }) }}
              </p>
              <p v-else-if="betaEmailConflict" class="tx t2 ac__mb ac__betasync">
                {{ t('beta_email_conflict', { email: betaApplyEmailStatus.email_masked }) }}
              </p>
              <button class="bt bt-o" @click="showChangeEmail">
                {{ profile.email ? t('change_email_btn') : t('set_email') }}
              </button>
            </template>
          </div>
          <!-- 第三方账号 -->
          <div class="cd">
            <div class="cd-h">
              <h2>{{ t('third_party_accounts') }}</h2>
            </div>
            <div v-if="showBetaHint" class="ac__betahint">
              <span class="ac__betatext">{{ t('beta_hint_text') }}</span>
              <button class="bt bt-s bt-o ac__betabtn" @click="openBetaApply">
                {{ t('beta_hint_apply') }}
              </button>
            </div>
            <div v-if="!providers.length" class="tx t2 ac__prow">
              {{ t('no_third_party_platforms') }}
            </div>
            <div v-for="p in providers" :key="p.provider" class="ac__prowwrap">
              <!-- 未开通 OAuth（D105k 纯 OAuth 三态：绑定/解绑全不渲染，PAT 的一切归凭据管理） -->
              <div v-if="!channelConfigured(p.provider)" class="ac__prow">
                <span
                  class="ac__avatar ac__avatar--icon"
                  v-html="platformIcon(p.provider, 22)"
                ></span>
                <div class="ac__flex1">
                  <div class="ac__pname">
                    <span class="ac__name">{{ pName(p.provider) }}</span>
                    <span class="ac__stag ac__stag--idle">{{ t('bind_unavailable_badge') }}</span>
                  </div>
                  <div class="ac__linkhint">{{ t('bind_unavailable_hint') }}</div>
                </div>
              </div>
              <!-- token 过期 -->
              <div
                v-else-if="isBound(p.provider) && isExpired(p.provider)"
                class="ac__prow ac__prow--expired"
              >
                <span
                  class="ac__avatar ac__avatar--icon"
                  v-html="platformIcon(p.provider, 22)"
                ></span>
                <div class="ac__flex1">
                  <div class="ac__pname">
                    <span class="ac__name">{{ pName(p.provider) }}</span>
                    <span class="ac__stag ac__stag--warn">{{ t('token_expired') }}</span>
                  </div>
                  <div class="ac__expired-hint">{{ t('token_expired_hint') }}</div>
                </div>
                <button class="bt bt-s bt-p" @click="openBind(p.provider)">
                  {{ t('re_bind') }}
                </button>
              </div>
              <!-- 已绑定 -->
              <div v-else-if="isBound(p.provider)" class="ac__prow ac__prow--bound">
                <span
                  class="ac__avatar ac__avatar--brand"
                  v-html="platformIcon(p.provider, 22)"
                ></span>
                <div class="ac__flex1 ac__min0">
                  <div class="ac__pname">
                    <span class="ac__name">{{ pName(p.provider) }}</span>
                    <span class="ac__stag ac__stag--bound">{{ t('linked_badge') }}</span>
                  </div>
                  <div class="ac__meta">
                    <span class="ac__idline">{{ identityLine(p.provider) }}</span>
                    <template v-if="identityOf(p.provider)?.created_at">
                      <span class="ac__dot">·</span>
                      <span class="ac__timeline"
                        >{{ t('linked_on') }}{{
                          identityOf(p.provider).created_at.substring(0, 10)
                        }}</span
                      >
                    </template>
                  </div>
                </div>
                <div class="ac__prow-btns">
                  <button class="bt bt-s bt-o" @click="openBind(p.provider)">
                    {{ t('update') }}
                  </button>
                  <button class="bt bt-s bt-o ac__unbind-btn" @click="unbindProvider(p.provider)">
                    {{ t('unbind') }}
                  </button>
                </div>
              </div>
              <!-- 未绑定 -->
              <div v-else class="ac__prow">
                <span
                  class="ac__avatar ac__avatar--icon"
                  v-html="platformIcon(p.provider, 22)"
                ></span>
                <div class="ac__flex1">
                  <div class="ac__pname">
                    <span class="ac__name">{{ pName(p.provider) }}</span>
                    <span class="ac__stag ac__stag--idle">{{ t('not_linked') }}</span>
                  </div>
                  <div class="ac__linkhint">{{ t('link_to_manage_repos') }}</div>
                </div>
                <button class="bt bt-s bt-p" @click="openBind(p.provider)">
                  {{ t('link_btn') }}
                </button>
              </div>
            </div>
          </div>
          <!-- 注销账号 -->
          <div class="ac__danger">
            <button class="bt bt-r" @click="showDeleteAccount">{{ t('delete_account') }}</button>
          </div>
        </template>

        <!-- ═══ credentials ═══ -->
        <template v-else-if="tab === 'credentials'">
          <!-- D102-L v6 职责分域：第三方仓库凭据 = PAT 域（仓库只配 PAT）——
               行内只有 PAT 徽章（已配置/未配置）+ 令牌页直达 + 配置/重新配置/清除；
               OAuth 三态徽章与 OAuth 过期标签一并退出本行（账号绑定域才有 OAuth）。 -->
          <div class="cd">
            <div class="cd-h">
              <h2>{{ t('third_party_repo_credentials') }}</h2>
            </div>
            <div v-if="showBetaHint" class="ac__betahint">
              <span class="ac__betatext">{{ t('beta_hint_text') }}</span>
              <button class="bt bt-s bt-o ac__betabtn" @click="openBetaApply">
                {{ t('beta_hint_apply') }}
              </button>
            </div>
            <p v-if="!repoPlatforms.length" class="tx t2 ac__mb">{{ t('loading') }}</p>
            <CredRepoRow
              v-for="rp in repoPlatforms"
              :key="rp.provider"
              :platform="rp"
              :has-pat="hasPat(rp.provider)"
              :pat-broken="patBroken(rp.provider)"
              :token-source="patSource(rp.provider)"
              :oauth-login="oauthLogin(rp.provider)"
              :pat-expires-at="patExpires(rp.provider).at"
              :pat-expires-state="patExpires(rp.provider).state"
              :pat-expires-days="patExpires(rp.provider).days"
              @configure="openPatModal"
              @clear="clearPat"
            />
            <p class="tx t2 mt8 ac__small">{{ t('repo_cred_desc') }}</p>
          </div>
          <div class="cd">
            <div class="cd-h"><h2>Huawei Cloud</h2></div>
            <div class="srow ac__crow">
              <label>{{ t('access_key') }}</label>
              <div class="ac__cred-row">
                <input
                  v-model="hwAk"
                  :type="hwAkRevealed ? 'text' : 'password'"
                  autocomplete="new-password"
                  :placeholder="t('access_key')"
                  class="ac__flex1"
                />
                <!-- Issue #474：已配置才给 👁，走 reveal 接口二次确认取明文，不落缓存 -->
                <button
                  v-if="hwAkExists"
                  type="button"
                  class="ac__eye"
                  :title="hwAkRevealed ? t('hide_plaintext') : t('reveal_plaintext')"
                  @click="onRevealClick('ak')"
                >
                  <svg v-if="hwAkRevealed" viewBox="0 0 24 24" aria-hidden="true">
                    <path
                      d="M3 3l18 18M10.6 10.6a2 2 0 002.8 2.8M9.9 5.1A10.4 10.4 0 0112 5c5 0 9.3 3.1 11 7-1 2.3-2.8 4.3-5 5.6M6.3 6.3A11.9 11.9 0 001 12c1.7 3.9 6 7 11 7 1 0 2-.1 2.9-.4"
                    />
                  </svg>
                  <svg v-else viewBox="0 0 24 24" aria-hidden="true">
                    <path d="M1 12c1.7-3.9 6-7 11-7s9.3 3.1 11 7c-1.7 3.9-6 7-11 7S2.7 15.9 1 12z" />
                    <circle cx="12" cy="12" r="3" />
                  </svg>
                </button>
              </div>
            </div>
            <div class="srow ac__crow">
              <label>{{ t('secret_key') }}</label>
              <div class="ac__cred-row">
                <input
                  v-model="hwSk"
                  :type="hwSkRevealed ? 'text' : 'password'"
                  autocomplete="new-password"
                  :placeholder="t('secret_key')"
                  class="ac__flex1"
                />
                <button
                  v-if="hwSkExists"
                  type="button"
                  class="ac__eye"
                  :title="hwSkRevealed ? t('hide_plaintext') : t('reveal_plaintext')"
                  @click="onRevealClick('sk')"
                >
                  <svg v-if="hwSkRevealed" viewBox="0 0 24 24" aria-hidden="true">
                    <path
                      d="M3 3l18 18M10.6 10.6a2 2 0 002.8 2.8M9.9 5.1A10.4 10.4 0 0112 5c5 0 9.3 3.1 11 7-1 2.3-2.8 4.3-5 5.6M6.3 6.3A11.9 11.9 0 001 12c1.7 3.9 6 7 11 7 1 0 2-.1 2.9-.4"
                    />
                  </svg>
                  <svg v-else viewBox="0 0 24 24" aria-hidden="true">
                    <path d="M1 12c1.7-3.9 6-7 11-7s9.3 3.1 11 7c-1.7 3.9-6 7-11 7S2.7 15.9 1 12z" />
                    <circle cx="12" cy="12" r="3" />
                  </svg>
                </button>
              </div>
            </div>
            <p class="tx t2 mt8">{{ t('huawei_cloud_desc') }}</p>
            <button class="bt bt-p mt8" :disabled="showBetaHint" @click="saveCloudCreds">{{ t('save') }}</button>
          </div>
        </template>

        <!-- ═══ llm（B4 移植：沙箱 agent 引擎的模型凭据）═══ -->
        <template v-else-if="tab === 'llm'">
          <LlmCredManager mode="user" />
        </template>

        <!-- ═══ appearance ═══ -->
        <template v-else-if="tab === 'appearance'">
          <!-- 主题选择 -->
          <div class="cd">
            <h3 class="ac__h3">{{ t('theme') }}</h3>
            <p class="tx t2 ac__desc">{{ t('choose_theme') }}</p>
            <div class="ac__themegrid">
              <!-- Liquid Glass 预览卡 -->
              <div
                :class="['ac__themecard', { 'ac__themecard--on': theme === 'apple' }]"
                @click="selectTheme('apple')"
              >
                <div class="ac__themehead">
                  <span>Liquid Glass</span
                  ><span v-if="theme === 'apple'" class="ac__cur">{{ t('current') }}</span>
                </div>
                <div class="ac__preview ac__preview--apple">
                  <div class="ac__pv-side">
                    <div class="ac__pv-line" style="width: 24px; background: #d2d2d7"></div>
                    <div class="ac__pv-line" style="width: 20px; background: #d2d2d7"></div>
                    <div class="ac__pv-line" style="width: 20px; background: #0071e3"></div>
                    <div class="ac__pv-line" style="width: 20px; background: #d2d2d7"></div>
                  </div>
                  <div class="ac__pv-main">
                    <div
                      class="ac__pv-line"
                      style="width: 60%; background: var(--t); height: 4px"
                    ></div>
                    <div
                      class="ac__pv-line"
                      style="width: 40%; background: var(--t2); height: 3px"
                    ></div>
                    <div
                      class="ac__pv-card"
                      style="
                        background: var(--c);
                        border-color: var(--hairline);
                        border-radius: 12px;
                        box-shadow: 0 2px 8px rgba(0, 0, 0, 0.04);
                      "
                    ></div>
                  </div>
                </div>
                <p class="ac__themedesc">{{ t('theme_apple_desc') }}</p>
              </div>
            </div>
          </div>
          <!-- 显示模式（仅 apple） -->
          <div :class="['cd', { 'ac__disabled-box': theme !== 'apple' }]">
            <h3 class="ac__h3">{{ t('display_mode') }}</h3>
            <p class="tx t2 ac__modehint">{{ t('display_mode_hint') }}</p>
            <div class="ac__modebar">
              <button
                v-for="m in ['light', 'dark', 'auto']"
                :key="m"
                :class="['ac__modebtn', { 'ac__modebtn--on': mode === m }]"
                @click="selectMode(m)"
              >
                {{ modeLabel(m) }}
              </button>
            </div>
          </div>
          <!-- 语言 -->
          <div class="cd">
            <h3 class="ac__h3">{{ t('language') }}</h3>
            <p class="tx t2 ac__modehint">{{ t('choose_language') }}</p>
            <div class="ac__modebar">
              <button
                :class="['ac__modebtn', { 'ac__modebtn--on': lang === 'zh' }]"
                :disabled="langSwitching"
                @click="selectLang('zh')"
              >
                {{ langSwitching && lang === 'zh' ? t('switching') : '中文' }}
              </button>
              <button
                :class="['ac__modebtn', { 'ac__modebtn--on': lang === 'en' }]"
                :disabled="langSwitching"
                @click="selectLang('en')"
              >
                {{ langSwitching && lang === 'en' ? t('switching') : 'English' }}
              </button>
            </div>
          </div>
        </template>

        <!-- ═══ apikeys ═══ -->
        <template v-else-if="tab === 'apikeys'">
          <div class="cd">
            <div class="cd-h">
              <h2>API Keys</h2>
              <div class="ac__keyactions">
                <select v-model="newKeyValidity" class="ac__validity" :aria-label="t('validity_label')">
                  <option value="today">{{ t('validity_today') }}</option>
                  <option value="30">{{ t('validity_30') }}</option>
                  <option value="90">{{ t('validity_90') }}</option>
                  <option value="180">{{ t('validity_180') }}</option>
                  <option value="365">{{ t('validity_365') }}</option>
                  <!-- 新建 Key 必须设置有效期；存量永久 Key 的展示仍用 validity_forever -->
                </select>
                <button class="bt bt-p ac__keybtn" @click="showCreateApiKey">
                  {{ t('generate_key_btn') }}
                </button>
                <button class="bt bt-s bt-o ac__keybtn" @click="openPermissionSettings">
                  {{ t('permission_settings_btn') }}
                </button>
              </div>
            </div>
            <div v-if="!apiKeys.length" class="tx t2 ac__keyempty">
              {{ t('no_api_keys_short') }}
            </div>
            <div v-for="k in apiKeys" :key="k.id" class="ac__keyrow">
              <div class="ac__flex1 ac__min0">
                <div class="ac__keyname">{{ k.name }}</div>
                <div class="ac__keyprefix">{{ k.prefix }}</div>
                <div class="ac__keymeta">
                  {{ t('created') }}: {{ fmtKeyTime(k.created_at) }}
                  <template v-if="k.last_used_at">
                    · {{ t('last_used') }}: {{ fmtKeyTime(k.last_used_at) }}</template
                  >
                  <template v-else>
                    · {{ t('last_used') }}: {{ t('last_used_never') }}</template
                  >
                </div>
                <div class="ac__keymeta">
                  {{ t('valid_until') }}:
                  {{ k.status === 'permanent' ? t('validity_forever') : fmtKeyTime(k.valid_until) }}
                  <span v-if="k.status === 'expired'" class="ac__keyexpired">{{ t('expired') }}</span>
                </div>
                <div class="ac__keyperm">
                  <template v-if="k.permission_status === 'ungranted'">
                    <span class="ac__keyperm-warn">{{ t('permission_key_ungranted') }}</span>
                    <a class="ac__keyperm-link" @click="configureKey(k)">{{ t('permission_configure') }}</a>
                  </template>
                  <span v-else class="ac__keyperm-ok">
                    {{ t('permission_key_granted', { count: k.grant_count || 0 }) }}
                  </span>
                </div>
              </div>
              <button class="bt bt-s bt-r ac__revoke-btn" @click="revokeApiKey(k)">
                {{ t('revoke') }}
              </button>
            </div>
          </div>
        </template>

<!-- ═══ im（原 IM 渠道配置页，收进用户设置）═══ -->
        <template v-else-if="tab === 'im'">
          <ImChannel />
        </template>
        <template v-else-if="tab === 'permissions'">
          <div class="cd">
            <div class="cd-h">
              <h2>{{ t('my_permissions_title') }}</h2>
            </div>
            <div v-if="personalOwnerState && personalOwnerState.needs_restore" class="ac__permrestore">
              <p class="tx t2">{{ t('personal_owner_missing_hint') }}</p>
              <button class="bt bt-p" :disabled="restoringOwner" @click="restorePersonalOwner">
                {{ t('restore_personal_owner') }}
              </button>
            </div>
            <div v-if="!myPermissions.length" class="tx t2 ac__keyempty">
              {{ t('my_permissions_empty') }}
            </div>
            <template v-if="myPermissions.length">
              <template v-for="(group, orgName) in myPermissionGroups" :key="orgName">
                <div class="myperm-section">{{ orgName }}</div>
                <details v-for="b in group.roles" :key="b.scope_ref + b.bundle_code" class="myperm-role">
                  <summary class="myperm-role-name">
                    {{ b.bundle_name || b.bundle_code }}
                    <span class="myperm-source">{{ bindingSource(b.granted_by) }}</span>
                    <span class="myperm-count">{{ t('capability_count', { n: (b.capabilities || []).length }) }}</span>
                  </summary>
                  <div class="myperm-caps">
                    <span v-for="c in b.capabilities || []" :key="c.code" class="myperm-cap">{{ capName(c) }}</span>
                  </div>
                </details>
                <template v-for="(items, repo) in group.repos" :key="repo">
                  <div class="myperm-repo">{{ repo }}</div>
                  <details v-for="b in items" :key="b.scope_ref + b.bundle_code" class="myperm-role">
                    <summary class="myperm-role-name">
                      {{ b.bundle_name || b.bundle_code }}
                      <span class="myperm-source">{{ bindingSource(b.granted_by) }}</span>
                      <span class="myperm-count">{{ t('capability_count', { n: (b.capabilities || []).length }) }}</span>
                    </summary>
                    <div class="myperm-caps">
                      <span v-for="c in b.capabilities || []" :key="c.code" class="myperm-cap">{{ capName(c) }}</span>
                    </div>
                  </details>
                </template>
              </template>
            </template>
          </div>
        </template>
      </div>
    </div>

    <!-- ═══ 通用弹窗（accountModal 等价物） ═══ -->
    <!-- 共享组件：账号绑定（OAuth 域，allowPat=false）与仓库 PAT 配置（凭据域，只配 PAT） -->
    <BindDialog
      :open="bindOpen"
      :provider="bindTarget"
      :allow-pat="false"
      :already-bound="bindBound"
      :providers="providers"
      :beta-hint="showBetaHint"
      @close="bindOpen = false"
      @bound="onBindOk"
    />
    <PatDialog
      :open="patOpen"
      :provider="patTarget"
      :name="pName(patTarget)"
      :pat-url="patDialogUrl()"
      :oauth-configured="patDialogConfigured()"
      :beta-hint="showBetaHint"
      @close="patOpen = false"
      @saved="onPatSaved"
    />
    <Teleport to="body">
      <div v-if="modal.open" class="ac__modal-mask" @click.self="onModalMask">
        <div class="ac__modal" v-html="modal.html"></div>
      </div>
    </Teleport>

    <!-- API key 明文弹窗 -->
    <Teleport to="body">
      <div v-if="apiKeyModal.open" class="ac__modal-mask" @click.self="apiKeyModal.open = false">
        <div class="ac__modal">
          <h3>{{ t('api_key_created_modal') }}</h3>
          <p class="tx ac__keywarn">{{ t('api_key_copy_warning') }}</p>
          <div class="ac__keybox">
            <code>{{ apiKeyModal.key }}</code>
          </div>
          <p class="tx t2 ac__keyperm-hint">{{ t('api_key_permission_hint') }}</p>
          <div class="ac__modal-btns">
            <button class="bt bt-p" @click="copyApiKey(apiKeyModal.key)">{{ t('copy') }}</button>
            <button v-if="apiKeyModal.id" class="bt bt-s" @click="configureApiKeyPermissions">
              {{ t('permission_configure') }}
            </button>
            <button class="bt bt-o" @click="apiKeyModal.open = false">{{ t('close') }}</button>
          </div>
        </div>
      </div>
    </Teleport>

    <!-- Issue #474：查看明文凭据（重新输入密码二次确认；明文只留在本次页面，不落缓存） -->
    <Teleport to="body">
      <div v-if="revealModal.open" class="ac__modal-mask" @click.self="revealModal.open = false">
        <div class="ac__modal">
          <h3>{{ t('reveal_title') }}</h3>
          <p class="tx t2 ac__reveal-desc">{{ t('reveal_desc') }}</p>
          <div class="srow">
            <label>{{ t('password') }}</label>
            <input
              ref="revealPwdEl"
              v-model="revealModal.password"
              type="password"
              autocomplete="current-password"
              :placeholder="t('enter_password')"
              @keydown.enter.prevent="doReveal"
            />
          </div>
          <!-- Issue #5261：同族对齐——二次确认密码被浏览器自动填充时给出提示与一键清空（不改提交条件） -->
          <div
            v-if="revealModal.autoFilled"
            class="tx t2"
            style="margin: -8px 0 12px; font-size: 12px"
          >
            <span>{{ t('autofill_password_hint') }}</span>
            <a
              style="margin-left: 8px; color: var(--a); cursor: pointer; text-decoration: none"
              @click="clearRevealPassword"
              >{{ t('autofill_clear') }}</a
            >
          </div>
          <div v-if="revealModal.error" class="ac__err">{{ revealModal.error }}</div>
          <div class="ac__modal-btns">
            <button class="bt bt-o" @click="revealModal.open = false">{{ t('cancel') }}</button>
            <button class="bt bt-p" :disabled="revealModal.busy" @click="doReveal">
              {{ revealModal.busy ? t('loading') : t('reveal_confirm') }}
            </button>
          </div>
        </div>
      </div>
    </Teleport>
  </div>
</template>

<script setup>
// Issue #1477：API Key 时间统一走本地时区格式化（后端返回 UTC ISO 串）
function fmtKeyTime(v) {
  if (!v) return '—'
  if (G.fmtTimestamp8) {
    try {
      const s = G.fmtTimestamp8(v)
      if (s) return s
      if (typeof v === 'number' || /^-?\d+(\.\d+)?$/.test(String(v).trim())) return '—'
    } catch (e) { /* fall through to fmtLocalTime */ }
  }
  try {
    return (G.fmtLocalTime && G.fmtLocalTime(v)) || '—'
  } catch (e) {
    return String(v)
  }
}

import { ref, reactive, computed, onMounted, nextTick } from 'vue'
import BindDialog from '../components/BindDialog.vue'
import PatDialog from '../components/PatDialog.vue'
import CredRepoRow from '../components/CredRepoRow.vue'
import LlmCredManager from './LlmCredManager.vue'
import ImChannel from './ImChannel.vue'
import TinyLoadingTip from '@/components/ui/TinyLoadingTip.vue'

const G = globalThis

// ── I18N（app.account.* 命名空间）──
function t(key, params) {
  const full = 'app.account.' + key
  const v = G.I18N.t(full, params)
  return v && v !== full ? v : DEFAULTS[key] || key
}
const DEFAULTS = {
  center_title: '个人中心',
  center_desc: 'Manage your profile, credentials and preferences',
  back_to_workspace_btn: '返回工作台',
  loading: '加载中...',
  nav_profile: '个人资料',
  security_tab: '账号安全',
  credentials_tab: '凭据管理',
  llm_tab: 'LLM 凭据',
  appearance_tab: '外观',
  apikeys_tab: 'API Keys',
im_tab: 'IM设置',
  validity_label: '有效期',
  validity_today: '当天',
  validity_30: '30 天',
  validity_90: '90 天',
  validity_180: '180 天',
  validity_365: '365 天',
  validity_forever: '永久',
  valid_until: '到期时间',
  expired: '已过期',
  permissions_tab: '我的权限',
  permission_settings_btn: '权限设置',
  my_permissions_title: '我的权限',
  my_permissions_org: '组织级',
  my_permissions_repo: '仓库',
  my_permissions_empty: '当前组织没有生效的角色绑定',
  personal_owner_missing_hint: '个人空间所有者权限缺失，可在此恢复。',
  restore_personal_owner: '恢复所有者权限',
  personal_owner_restored: '个人空间所有者权限已恢复',
  source_vcs: 'VCS 角色同步',
  source_link_org: '组织关联（历史）',
  source_personal: '个人空间默认',
  source_system: '系统',
  source_manual: '手工授权',
  capability_count: '{n} 项能力',
  platform_scope: '平台',
  basic_info: '基本信息',
  username: '用户名',
  email_label: '邮箱',
  email_not_set: '未设置',
  nickname: '昵称',
  save: '保存',
  password: '密码',
  password_already_set: '已设置密码，可随时修改',
  password_not_set: '尚未设置密码，设置后可用账号密码登录',
  change_password: '修改密码',
  set_password: '设置密码',
  third_party_accounts: '第三方账号',
  no_third_party_platforms: '暂无可用的第三方平台',
  token_expired: 'Token Expired',
  token_expired_hint: '您的令牌已过期或被撤销，请重新绑定。',
  re_bind: '重新绑定',
  linked_badge: '已绑定',
  not_linked: '未绑定',
  link_to_manage_repos: '绑定后可管理该平台的仓库',
  update: '更新',
  unbind: '解绑',
  link_btn: '绑定',
  linked_on: '绑定于 ',
  delete_account: '注销账号',
  access_key: 'Access Key (AK)',
  secret_key: 'Secret Key (SK)',
  huawei_cloud_desc: '用于 SRE Agent 的华为云资源操作（ECS/VPC/OBS 等）',
  theme: '主题',
  choose_theme: '选择界面主题风格',
  current: '✓ 当前',
  theme_apple_desc: '毛玻璃效果 + 圆角设计',
  display_mode: '显示模式',
  display_mode_hint: '浅色/深色固定，自动模式跟随系统切换',
  light_mode: '浅色',
  dark_mode: '深色',
  auto_mode: '自动',
  language: '语言',
  choose_language: '选择界面显示语言',
  switching: '切换中...',
  generate_key_btn: '生成密钥',
  no_api_keys_short: '暂无 API 密钥',
  created: '创建',
  last_used: '最近使用',
  last_used_never: '从未使用',
  revoke: '吊销',
  api_key_created_modal: 'API 密钥已创建',
  api_key_copy_warning: '请立即复制保存，此密钥仅显示一次！',
  copy: '复制',
  close: '关闭',
  change_email_btn: '更换邮箱',
  set_email: '设置邮箱',
  // Issue #3469 G/P：改绑二次认证标签 + 按 error_code 的失败文案（zh 兜底；en 取 locales）
  current_password: '当前密码',
  old_email_code: '原邮箱验证码',
  err_email_format: '邮箱格式不正确，例如 you@example.com',
  err_email_same: '新邮箱与当前邮箱相同',
  err_email_taken: '该邮箱已被其他账号使用',
  err_code_invalid: '验证码不正确',
  err_code_expired: '验证码已过期，请重新获取',
  err_need_second_factor: '请先完成二次认证（当前密码或原邮箱验证码）',
  err_password_invalid: '当前密码不正确',
  // Issue #5261：浏览器密码管理器自动填充旧密码的可见性提示
  autofill_password_hint: '已自动填充浏览器保存的密码，如非当前密码请清空重填',
  autofill_clear: '清空重填',
  err_password_autofill: '当前密码不正确，若为浏览器自动填充的旧密码请清空后重填',
  // Issue #474：明文按需取回
  reveal_plaintext: '查看明文',
  hide_plaintext: '隐藏明文',
  reveal_title: '查看明文凭据',
  reveal_desc:
    '为安全起见，请重新输入当前 Grape 密码确认身份。明文将仅显示本次，不会保存在浏览器中。',
  reveal_confirm: '确认查看',
  reveal_failed: '明文取回失败',
  reveal_not_configured: '该凭据未配置',
  enter_password: '输入密码',
  cancel: '取消',
  // Issue #4254：自注册非白名单用户的内测提示（非阻断）
  beta_hint_text: '该能力处于内测阶段，需申请内测白名单后使用。',
  beta_hint_apply: '申请内测白名单',
  // Issue #4481：申请邮箱同步到账号安全邮箱后的状态提示
  beta_email_synced: '内测申请邮箱 {email} 已同步为账号安全邮箱，可用于邮箱登录与找回密码。',
  beta_email_conflict:
    '内测申请邮箱 {email} 未自动覆盖当前安全邮箱（已有其他可用邮箱或该邮箱已被占用）；如需使用请手动更换邮箱。',
}
function modeLabel(m) {
  return t(m === 'light' ? 'light_mode' : m === 'dark' ? 'dark_mode' : 'auto_mode')
}

// ── helpers ──
function esc(s) {
  return String(s || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}
function platformIcon(provider, size) {
  return typeof G.window.platformIcon === 'function' ? G.window.platformIcon(provider, size) : ''
}
function pName(provider) {
  // 平台名真源：shell/js/platform-icons.js 的 platformLabel（按语言出 GitCode/GitHub/
  // Gitee/GitLab/华为云|Huawei Cloud）；未知平台才回落到服务端渠道名 → provider id。
  if (typeof G.window.platformLabel === 'function') {
    const label = G.window.platformLabel(provider)
    if (label && label !== provider) return label
  }
  const p = providers.value.find(function (x) {
    return x.provider === provider
  })
  if (p && p.name) return p.name
  const c = repoPlatforms.value.find(function (x) {
    return x.provider === provider
  })
  if (c && c.name) return c.name
  return provider
}

// ── tab 状态（hash 路由兼容：#account#security 等）──
const props = defineProps({ initialTab: { type: String, default: '' } })
const tabs = [
  { id: 'profile', label: t('nav_profile') },
  { id: 'security', label: t('security_tab') },
  { id: 'credentials', label: t('credentials_tab') },
  { id: 'llm', label: t('llm_tab') },
  { id: 'appearance', label: t('appearance_tab') },
  { id: 'apikeys', label: 'API Keys' },
{ id: 'im', label: t('im_tab') },
  { id: 'permissions', label: t('permissions_tab') },
]
const tab = ref('profile')
const tabLoading = ref(false)
const tabError = ref('')
function resolveInitialTab() {
  if (
    props.initialTab &&
    tabs.some(function (x) {
      return x.id === props.initialTab
    })
  )
    return props.initialTab
  if (G.window.location.hash && G.window.location.hash !== '#account') {
    // 兼容 '#account-credentials' 与 '#account/credentials'（shell nav 用后者）：
    // 只 replace('#account') 会留下 '-credentials'/'/credentials'，永远匹配不到 tab。
    const hashTab = G.window.location.hash.replace(/^#account[-/]?/, '').replace(/^#/, '')
    if (
      tabs.some(function (x) {
        return x.id === hashTab
      })
    )
      return hashTab
  }
  return 'profile'
}
function switchTab(id) {
  tab.value = id
  loadTab()
}

// ── profile ──
const profile = ref({})
const nickname = ref('')
function saveProfile() {
  const nick = nickname.value.trim()
  G.API.put('/auth/profile', { nickname: nick })
    .then(function () {
      profile.value.nickname = nick
      const nameEl = document.getElementById('userName')
      if (nameEl) nameEl.textContent = nick || profile.value.username
      G.app.showToast(t('profile_saved_success'))
    })
    .catch(function (e) {
      G.app.showToast(e.message || G.I18N.t('common.operation_failed'))
    })
}

// ── security ──
const providers = ref([])
const emailConfigured = ref(null) // null=未知
const expiredMap = ref({})
// Issue #4481：/auth/me 回传的申请邮箱同步状态（null=无申请记录/读失败）
const betaApplyEmailStatus = computed(function () {
  const s = profile.value && profile.value.beta_apply_email_status
  return s && typeof s === 'object' ? s : null
})
const betaEmailSynced = computed(function () {
  return !!betaApplyEmailStatus.value && betaApplyEmailStatus.value.status === 'synced'
})
const betaEmailConflict = computed(function () {
  return !!betaApplyEmailStatus.value && betaApplyEmailStatus.value.status === 'conflict'
})
function isBound(provider) {
  return (profile.value.bindings || []).indexOf(provider) >= 0
}
function isExpired(provider) {
  return !!expiredMap.value[provider]
}
function identityOf(provider) {
  return (profile.value.identities || []).find(function (i) {
    return i.provider === provider
  })
}
function identityLine(provider) {
  const identity = identityOf(provider)
  const login = (identity && identity.external_login) || ''
  const name = (identity && identity.external_name) || ''
  return name && name !== login ? login + ' · ' + name : login
}
function channelConfigured(provider) {
  const info = providers.value.find(function (p) {
    return p.provider === provider
  })
  return !!(info && info.configured)
}
// D102-L v6 职责分域（2026-11-08 用户裁定 / 2026-11-14 复核恢复）：
// 第三方账号行 = OAuth 域 —— 弹层纯 OAuth，未开通 OAuth 的渠道不渲染绑定入口，
// 文案指路「凭据管理」配 PAT；PAT 的一切（配置/清除）只归凭据 tab。
// 账号安全 tab = OAuth 域：弹层由共享 BindDialog 组件实现（allowPat=false，纯 OAuth；
// 未开通 OAuth 的渠道由行级灰态处理，不在这里给 PAT 表单）。PAT 的一切归凭据 tab。
const bindOpen = ref(false)
function onBindOk(provider) {
  // 绑定成功：本地 bindings 快照走 /auth/me 回读，然后在屏重渲染（与壳侧同源）
  bindOpen.value = false
  G.API.get('/auth/me')
    .then(function (me) {
      if (me && me.bindings) profile.value.bindings = me.bindings
    })
    .catch(function () {})
  if (provider) loadTab()
}
const bindTarget = ref('')
const bindBound = ref(false)
function openBind(provider) {
  bindTarget.value = provider
  bindBound.value = isBound(provider)
  bindOpen.value = true
}

// 2026-11-13 合入 arch-weekly-11 补齐（其实现原在 static/js/pages/account.js）：令牌创建页直达链接。
// github/gitcode 用官方实测过的预选参数链接；其余平台取 /auth/providers 的
// pat_create_url（来自平台卡）；都没有就不渲染按钮（宁缺勿指错站）。
const PAT_CREATE_URLS = {
  github: 'https://github.com/settings/tokens/new?scopes=repo,workflow,admin:repo_hook&description=Grape%20DevOps',
  gitcode: 'https://gitcode.com/setting/token-classic/create',
}
function oauthOpenCenteredPopup(url) {
  const w = 600,
    h = 700
  const screenLeft = G.window.screenLeft != null ? G.window.screenLeft : G.window.screenX
  const screenTop = G.window.screenTop != null ? G.window.screenTop : G.window.screenY
  const parentW = G.window.innerWidth || document.documentElement.clientWidth || 1440
  const parentH = G.window.innerHeight || document.documentElement.clientHeight || 900
  const left = Math.round(screenLeft + (parentW - w) / 2)
  const top = Math.round(screenTop + (parentH - h) / 2)
  const popup = G.window.open(
    url,
    'oauth_popup',
    'width=' +
      w +
      ',height=' +
      h +
      ',left=' +
      left +
      ',top=' +
      top +
      ',resizable=yes,scrollbars=yes,status=yes'
  )
  return registerOAuthPopup(popup)
}
// P0-2（Issue #3054）：把本页打开的 popup 引用登记到 window，供 shell 的
// _onOAuthPopupMessage 做 event.source 双校验（未登记的窗口一律丢弃）。
// 原实现只读取 __oauthPopupWin，全仓没有赋值点 → 该校验恒失效。
function registerOAuthPopup(win) {
  try {
    G.window.__oauthPopupWin = win || null
  } catch (e) {
    /* 跨域/受限环境忽略 */
  }
  return win
}
function translateOAuthError(errorCode) {
  const key = 'app.login.oauth_error_' + errorCode
  const v = G.I18N.t(key)
  return v && v !== key ? v : errorCode || G.I18N.t('common.operation_failed')
}
function confirmBindSuccess(provider, btn, fromPostMessage) {
  const beforeBindings = profile.value.bindings || []
  const wasBound = beforeBindings.indexOf(provider) >= 0
  G.API.get('/auth/me')
    .then(function (d) {
      const afterBindings = d.bindings || []
      const nowBound = afterBindings.indexOf(provider) >= 0
      if (!nowBound) {
        if (btn) {
          btn.disabled = false
          btn.textContent = btn.dataset.origText || ''
        }
        closeModal()
        if (!wasBound) G.app.showToast(t('bind_cancelled') || '操作失败')
        return
      }
      if (!fromPostMessage && wasBound) {
        if (btn) {
          btn.disabled = false
          btn.textContent = btn.dataset.origText || ''
        }
        closeModal()
        return
      }
      try {
        const _u = JSON.parse(G.window.localStorage.getItem('user') || '{}')
        _u.bindings = afterBindings
        G.window.localStorage.setItem('user', JSON.stringify(_u))
      } catch (e2) {
        /* ignore */
      }
      G.window.localStorage.removeItem('repo_member_cache')
      showBindSuccessToast(provider)
      closeModal()
      navigateToRepos()
    })
    .catch(function () {
      if (btn) {
        btn.disabled = false
        btn.textContent = btn.dataset.origText || ''
      }
      G.app.showToast(t('bind_failed'))
    })
}
function fetchTransferContext(provider, btn) {
  // Issue #3097：票据只在服务端（popup 模式不回传 body/URL），取票一律走
  // GET /auth/transfer-context；失败必须可见（i18n），不得静默只报「操作失败」。
  G.API.get('/auth/transfer-context')
    .then(function (ctx) {
      const ticket = ctx && ctx.binding_ticket
      if (ticket) showTransferConfirm(provider, ticket)
      else {
        if (btn) btn.disabled = false
        closeModal()
        G.app.showToast(t('transfer_context_expired'))
      }
    })
    .catch(function () {
      if (btn) btn.disabled = false
      closeModal()
      G.app.showToast(t('transfer_context_expired'))
    })
}
function showTransferConfirm(provider, ticket, token) {
  const html =
    '<h3>' +
    esc(t('transfer_confirm_title')) +
    '</h3>' +
    '<p class="tx" style="margin-bottom:8px;line-height:1.5">' +
    t('transfer_confirm_msg', { platform: pName(provider) }) +
    '</p>' +
    '<p class="tx t2" style="margin-bottom:20px;line-height:1.5">' +
    esc(t('transfer_confirm_desc')) +
    '</p>' +
    '<div id="transferError" style="display:none;margin-bottom:12px;padding:8px 12px;border-radius:8px;background:rgba(220,40,40,0.08);color:var(--r);font-size:12px"></div>' +
    '<div style="display:flex;gap:8px;justify-content:flex-end">' +
    '<button class="bt bt-o" id="transferCancelBtn">' +
    esc(t('transfer_cancel_btn')) +
    '</button>' +
    '<button class="bt bt-p" id="transferConfirmBtn">' +
    esc(t('transfer_confirm_btn')) +
    '</button></div>'
  showModal(html, function (root) {
    root.querySelector('#transferCancelBtn').onclick = closeModal
    root.querySelector('#transferConfirmBtn').onclick = function () {
      const btn = this
      const errEl = root.querySelector('#transferError')
      btn.disabled = true
      btn.innerHTML = '<span class="acct-btn-spinner"></span>' + esc(t('transfer_confirm_btn'))
      if (errEl) errEl.style.display = 'none'
      G.API.post(
        '/auth/transfer-bind',
        { binding_ticket: ticket, confirm: true, access_token: token || '' },
        15000
      )
        .then(function (resp) {
          G.window.localStorage.removeItem('repo_member_cache')
          try {
            const _u = JSON.parse(G.window.localStorage.getItem('user') || '{}')
            if (!_u.bindings) _u.bindings = []
            if (_u.bindings.indexOf(provider) < 0) _u.bindings.push(provider)
            G.window.localStorage.setItem('user', JSON.stringify(_u))
          } catch (e) {
            /* ignore：与老代码同款静默降级 */
          }
          closeModal()
          // 2026-11-18：转移票据按设计不携带平台令牌 → 新绑定是 status=4
          // （已绑定、待授权）。此时不能再弹"绑定成功"就把人送到项目页（那里只会
          // 是空的），必须立刻引导再授权一次，把 token 落到新绑定上。
          const _need = (resp && resp.needs_reauth) || []
          if (_need.length) {
            G.app.showToast((resp && resp.hint) || t('transfer_need_reauth'))
            openBind(provider)
            return
          }
          showBindSuccessToast(provider)
          navigateToRepos()
        })
        .catch(function (e) {
          btn.disabled = false
          btn.textContent = t('transfer_confirm_btn')
          const code =
            e && e.detail && typeof e.detail === 'object'
              ? e.detail.code || 0
              : (e && e.status) || 0
          let msg
          if (code === 409) msg = t('already_bound_to_another')
          else if (code === 401) msg = t('token_invalid_expired', { platform: pName(provider) })
          else msg = (e && e.message) || G.I18N.t('common.operation_failed')
          if (errEl) {
            errEl.textContent = msg
            errEl.style.display = 'block'
          }
        })
    }
  })
}
function showBindSuccessToast(provider) {
  const overlay = document.createElement('div')
  overlay.id = 'bindSuccessToast'
  overlay.style.cssText =
    'position:fixed;top:50%;left:50%;transform:translate(-50%,-50%);z-index:1002;background:var(--c);border-radius:16px;padding:28px 40px;box-shadow:0 16px 48px rgba(0,0,0,0.18);text-align:center;animation:bindToastIn .3s cubic-bezier(.34,1.56,.64,1)'
  overlay.innerHTML =
    '<div style="font-size:38px;margin-bottom:10px">🎉</div><div style="font-size:15px;font-weight:600;color:var(--t);margin-bottom:4px">' +
    esc(pName(provider)) +
    ' ' +
    esc(G.I18N.t('app.account.bind_success_title')) +
    '</div><div style="font-size:12px;color:var(--t3)">' +
    esc(G.I18N.t('app.account.repos_syncing')) +
    '</div>'
  document.body.appendChild(overlay)
  setTimeout(function () {
    overlay.style.transition = 'opacity .3s'
    overlay.style.opacity = '0'
    setTimeout(function () {
      overlay.remove()
    }, 300)
  }, 1800)
}
function navigateToRepos() {
  G.app.goToRepos()
}
// 解绑（含仓库影响警告 + 清理）
function unbindProvider(provider) {
  G.app.showConfirm(
    t('unbind_confirm'),
    function () {
      G.API.del('/auth/bind/' + provider)
        .then(function (d) {
          onUnbindSuccess(provider, d)
        })
        .catch(function (e) {
          if (e && e.detail && e.detail.need_confirm && e.detail.warehouses) {
            const wl = e.detail.warehouses
            const wlist = wl
              .map(function (w) {
                return (
                  '<div style="font-size:12px;color:var(--t2);padding:2px 0">• ' + esc(w) + '</div>'
                )
              })
              .join('')
            const wmsg =
              t('unbind_affected_repos_prefix') +
              '<div style="margin:8px 0">' +
              wlist +
              '</div>' +
              t('unbind_continue')
            G.app.showConfirm(
              wmsg,
              function () {
                G.API.del('/auth/bind/' + provider + '?confirm=true')
                  .then(function (d) {
                    onUnbindSuccess(provider, d)
                  })
                  .catch(onUnbindError)
              },
              { danger: true }
            )
          } else onUnbindError(e)
        })
    },
    { danger: true }
  )
}
function onUnbindSuccess(provider, d) {
  G.app.showToast((d && d.message) || G.I18N.t('app.account.unbind_success') || '已解绑')
  if (d && d.bindings) {
    try {
      const _u = JSON.parse(G.window.localStorage.getItem('user') || '{}')
      _u.bindings = d.bindings
      G.window.localStorage.setItem('user', JSON.stringify(_u))
    } catch (e) {
      /* ignore：与老代码同款静默降级 */
    }
  }
  G.window.localStorage.removeItem('repo_member_cache')
  // 清理被解绑平台的 currentRepo
  try {
    const cr = JSON.parse(G.window.sessionStorage.getItem('currentRepo') || 'null')
    if (cr && cr.repoKey && cr.repoKey.indexOf(provider + ':') === 0) {
      G.window.sessionStorage.removeItem('currentRepo')
    }
  } catch (e) {
    /* ignore：与老代码同款静默降级 */
  }
  setTimeout(function () {
    if (G.app.initSidebarRepos) G.app.initSidebarRepos()
  }, 100)
  loadTab()
}
function onUnbindError(e) {
  if (e && e.detail && e.detail.need_set_password) {
    G.app.showToast(t('keep_one_login_method'), t('set_password_before_unbind'))
  } else {
    G.app.showToast(e.message || G.I18N.t('common.operation_failed'))
  }
}

// ── Issue #5261：当前密码框自动填充可见/可覆盖 ──
// 浏览器密码管理器会把已保存的（旧）密码灌进 autocomplete="current-password" 的框：用户只看得到
// 点阵、无从感知，点确认即拿旧值提交 →「当前密码错误」（改成功过一次后仍会反复复现）。
// 口径：挂载置空 + 自动填充检测（框下提示 + 一键清空）+ 未发生受信输入前不把它当用户输入提交。
// 判据三选一（任一命中即判为代填）：
//   ① input 的 isTrusted === false —— 脚本 / 密码管理器程序化代填；
//   ② 首个 input 早于用户 focus —— Chrome/Edge 内核代填会以 isTrusted=true 上报，靠先后顺序判；
//   ③ 挂载后短时巡检 value 非空且从未输入 —— 部分浏览器代填不派发 input。
// 三条都失效时仍有提交 gate 兜底：最坏退化为「请填写完整」，不会把旧密码当用户输入提交。
function attachPwdAutofillGuard(input, opts) {
  opts = opts || {}
  const state = { typed: false, autoFilled: false, focused: false, muting: false }
  if (!input) return state
  const hint = opts.hintEl || null
  // 挂载置空：浏览器此刻可能已代填，先清掉，再由下面的事件/巡检重新判定「是否又被代填」
  input.value = ''
  function sync() {
    if (typeof opts.onChange === 'function') opts.onChange(input.value, state)
  }
  function paint() {
    if (!hint) return
    hint.style.display = state.autoFilled ? '' : 'none'
  }
  function clearField() {
    state.muting = true
    input.value = ''
    state.typed = false
    state.autoFilled = false
    sync()
    paint()
    try {
      input.focus()
    } catch (e) {
      /* focus 失败（只读态/老浏览器）不影响清空结果 */
    }
    state.muting = false
  }
  state.clear = clearField
  state.value = function () {
    return input.value
  }
  if (hint && !hint.getAttribute('data-ready')) {
    hint.setAttribute('data-ready', '1')
    hint.innerHTML =
      '<span>' +
      esc(t('autofill_password_hint')) +
      '</span>' +
      '<a data-pwd-clear="1" style="margin-left:8px;color:var(--a);cursor:pointer;text-decoration:none">' +
      esc(t('autofill_clear')) +
      '</a>'
    const clearBtn = hint.querySelector('[data-pwd-clear]')
    if (clearBtn) clearBtn.onclick = clearField
  }
  input.addEventListener('focus', function () {
    state.focused = true
  })
  input.addEventListener('input', function (ev) {
    if (state.muting) return
    const trusted = !!(ev && ev.isTrusted === true)
    if (trusted && state.focused) {
      // 用户主动输入（键盘 / 粘贴 / 输入法）：提示随之收起
      state.typed = true
      state.autoFilled = false
    } else if (input.value) {
      state.typed = false
      state.autoFilled = true
    }
    sync()
    paint()
  })
  // 代填不派发 input 的浏览器：挂载后短时巡检补判定（已存在用户输入时不覆盖）
  function probe() {
    if (!state.typed && !state.muting && input.value) {
      state.autoFilled = true
      sync()
      paint()
    }
  }
  setTimeout(probe, 50)
  setTimeout(probe, 300)
  setTimeout(probe, 800)
  return state
}

// ── 密码/邮箱弹窗组 ──
function showChangePassword() {
  // Issue #3469 验收 11：不可投递邮箱（noreply.* / 非邮箱字面串）不作为可用验证方式
  const hasEmail = profile.value && profile.value.email && profile.value.email_deliverable !== false
  const html =
    '<h3>' +
    esc(t('change_password')) +
    '</h3>' +
    '<p class="tx t2" style="margin-bottom:12px">' +
    esc(t('change_password_logout_notice')) +
    '</p>' +
    '<div class="srow"><label>' +
    esc(t('current_password_label')) +
    '</label><input type="password" id="cpCurr" class="kb-input" autocomplete="current-password"></div>' +
    // Issue #5261：自动填充提示条 + 一键清空挂载点（默认隐藏，沿用弹窗内联样式，不新增 CSS）
    '<div id="cpCurrHint" style="display:none;margin:-4px 0 10px 120px;font-size:11px;color:var(--t2)"></div>' +
    '<div class="srow"><label>' +
    esc(t('new_password_label')) +
    '</label><input type="password" id="cpNew" class="kb-input" autocomplete="new-password"></div>' +
    '<div class="srow"><label>' +
    esc(t('confirm_label')) +
    '</label><input type="password" id="cpConfirm" class="kb-input" autocomplete="new-password"></div>' +
    '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:16px">' +
    '<button class="bt bt-o" id="cpCancel">' +
    esc(t('cancel')) +
    '</button>' +
    '<button class="bt bt-p" id="cpOk">' +
    esc(t('confirm_change')) +
    '</button></div>' +
    (hasEmail && emailConfigured.value !== false
      ? '<p style="text-align:center;margin-top:12px"><a style="font-size:12px;color:var(--a);cursor:pointer;text-decoration:none" id="forgotLink">' +
        esc(G.I18N.t('app.account.forgot_password_link')) +
        '</a></p>'
      : '')
  showModal(html, function (root) {
    // Issue #5261：当前密码框挂自动填充守卫（挂载置空 + 代填提示 + 一键清空）
    const cpGuard = attachPwdAutofillGuard(root.querySelector('#cpCurr'), {
      hintEl: root.querySelector('#cpCurrHint')
    })
    root.querySelector('#cpCancel').onclick = closeModal
    root.querySelector('#cpOk').onclick = function () {
      // 未发生受信用户输入（浏览器代填了旧密码而用户没动过它）→ 按「未填写」拦下：
      // 给「请填写完整」而不是把旧密码提交上去换回「当前密码错误」。
      if (!cpGuard.typed) {
        G.app.showToast(t('please_fill_all'))
        return
      }
      const curr = root.querySelector('#cpCurr').value.trim()
      const np = root.querySelector('#cpNew').value.trim()
      const cp = root.querySelector('#cpConfirm').value.trim()
      if (!curr || !np || !cp) {
        G.app.showToast(t('please_fill_all'))
        return
      }
      if (np !== cp) {
        G.app.showToast(t('passwords_do_not_match'))
        return
      }
      G.API.post('/auth/change-password', { current_password: curr, new_password: np })
        .then(function (d) {
          if (d.token) {
            G.window.localStorage.setItem('token', d.token)
            if (G.API.setToken) G.API.setToken(d.token)
          }
          closeModal()
          G.app.showToast(t('password_changed'), t('other_devices_logged_out'))
          loadTab()
        })
        .catch(function (e) {
          // Issue #5261：后端回 PASSWORD_INVALID 时按码引导（浏览器代填旧密码是主因，
          // 裸「当前密码错误」无法提示「清空重填」）；无码（旧后端/其它失败）回退原 message。
          const code = (e && (e.error_code || (e.detail && e.detail.error_code))) || ''
          if (code === 'PASSWORD_INVALID') {
            G.app.showToast(t('err_password_autofill'))
            return
          }
          G.app.showToast((e && e.message) || G.I18N.t('common.operation_failed'))
        })
    }
    const forgot = root.querySelector('#forgotLink')
    if (forgot) forgot.onclick = showResetPassword
  })
}
// Issue #5236：邮件服务未配置的统一提示——入口级专用文案 + 配置帮助深链
// 沿用 shell/js/app.js showToast(msg, desc, duration, {text, url}) 四参约定。
const EMAIL_CONFIG_HELP_URL = '/static/help.html#/developer/04-storage-and-email'
function showEmailNotConfiguredToast(msgKey) {
  G.app.showToast(t(msgKey), t('email_not_configured_hint'), 6000, {
    text: t('email_view_config_help'),
    url: EMAIL_CONFIG_HELP_URL,
  })
}
function showResetPassword() {
  const email = profile.value.email
  // Issue #3469 验收 11：有 email 列但收不到信时不给重置入口
  if (!email || profile.value.email_deliverable === false || emailConfigured.value === false) {
    if (emailConfigured.value === false)
      showEmailNotConfiguredToast('reset_pwd_blocked_by_email')
    else G.app.showToast(t('set_password_needs_email'))
    return
  }
  const html =
    '<h3>' +
    esc(t('reset_password')) +
    '</h3>' +
    '<p class="tx t2" style="margin-bottom:12px">' +
    esc(t('reset_password_hint')) +
    '</p>' +
    '<div id="rpStep1"><p class="tx t2" style="margin-bottom:12px">' +
    esc(t('code_sent_to_email_hint')) +
    '：<b>' +
    esc(email) +
    '</b></p>' +
    '<button class="bt bt-p" style="width:100%" id="rpSend">' +
    esc(t('send_code')) +
    '</button></div>' +
    '<div id="rpStep2" style="display:none;flex-direction:column">' +
    '<p class="tx t2" style="margin-bottom:8px">' +
    esc(t('code_sent')) +
    '</p>' +
    '<div class="srow"><label>' +
    esc(t('verification_code')) +
    '</label><input type="text" id="rpCode" class="kb-input" maxlength="6"></div>' +
    '<div class="srow"><label>' +
    esc(t('new_password')) +
    '</label><input type="password" id="rpPwd" class="kb-input" autocomplete="new-password"></div>' +
    '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:16px">' +
    '<button class="bt bt-o" id="rpCancel">' +
    esc(t('cancel')) +
    '</button>' +
    '<button class="bt bt-p" id="rpOk">' +
    esc(t('confirm_set')) +
    '</button></div></div>'
  showModal(html, function (root) {
    root.querySelector('#rpSend').onclick = function () {
      G.API.post('/auth/forgot-password/send-code', { email: email })
        .then(function () {
          G.app.showToast(t('code_sent'))
          root.querySelector('#rpStep1').style.display = 'none'
          root.querySelector('#rpStep2').style.display = 'flex'
        })
        .catch(function (e) {
          G.app.showToast(e.message || G.I18N.t('common.operation_failed'))
        })
    }
    root.querySelector('#rpCancel').onclick = closeModal
    root.querySelector('#rpOk').onclick = function () {
      const code = root.querySelector('#rpCode').value.trim()
      const pwd = root.querySelector('#rpPwd').value.trim()
      if (!code || !pwd) {
        G.app.showToast(t('please_fill_all'))
        return
      }
      G.API.post('/auth/forgot-password/reset', { email: email, code: code, new_password: pwd })
        .then(function () {
          closeModal()
          G.window.localStorage.removeItem('token')
          G.window.localStorage.removeItem('user')
          G.app.showToast(t('password_changed'), t('other_devices_logged_out'))
          setTimeout(function () {
            G.window.location.href = '/'
          }, 1500)
        })
        .catch(function (e) {
          G.app.showToast(e.message || G.I18N.t('common.operation_failed'))
        })
    }
  })
}
function showSetPassword() {
  if (emailConfigured.value === false) {
    showEmailNotConfiguredToast('set_pwd_blocked_by_email')
    return
  }
  if (!profile.value.email) {
    G.app.showToast(t('set_password_needs_email'))
    showChangeEmail()
    return
  }
  const email = profile.value.email
  const html =
    '<h3>' +
    esc(t('set_password')) +
    '</h3>' +
    '<p class="tx t2" style="margin-bottom:12px;line-height:1.6">' +
    esc(t('set_password_hint')) +
    '</p>' +
    '<div id="spStep1"><p class="tx t2" style="margin-bottom:12px">' +
    esc(t('code_sent_to_email_hint')) +
    '：<b>' +
    esc(email) +
    '</b></p>' +
    '<button class="bt bt-p" style="width:100%" id="spSend">' +
    esc(t('send_code')) +
    '</button></div>' +
    '<div id="spStep2" style="display:none;flex-direction:column">' +
    '<p class="tx t2" style="margin-bottom:8px">' +
    esc(t('code_sent')) +
    '</p>' +
    '<div class="srow"><label>' +
    esc(t('verification_code')) +
    '</label><input type="text" id="spCode" class="kb-input" maxlength="6"></div>' +
    '<div class="srow"><label>' +
    esc(t('new_password')) +
    '</label><input type="password" id="spPwd" class="kb-input" autocomplete="new-password"></div>' +
    '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:16px">' +
    '<button class="bt bt-o" id="spCancel">' +
    esc(t('cancel')) +
    '</button>' +
    '<button class="bt bt-p" id="spOk">' +
    esc(t('confirm_set')) +
    '</button></div></div>'
  showModal(html, function (root) {
    root.querySelector('#spSend').onclick = function () {
      G.API.post('/auth/set-password/send-code')
        .then(function () {
          G.app.showToast(t('code_sent'))
          root.querySelector('#spStep1').style.display = 'none'
          root.querySelector('#spStep2').style.display = 'flex'
        })
        .catch(function (e) {
          G.app.showToast(e.message || G.I18N.t('common.operation_failed'))
        })
    }
    root.querySelector('#spCancel').onclick = closeModal
    root.querySelector('#spOk').onclick = function () {
      const code = root.querySelector('#spCode').value.trim()
      const pwd = root.querySelector('#spPwd').value.trim()
      if (!code || !pwd) {
        G.app.showToast(t('please_fill_all'))
        return
      }
      G.API.post('/auth/set-password', { code: code, new_password: pwd })
        .then(function () {
          closeModal()
          G.app.showToast(t('password_set_success'), t('can_login_with_password'))
          loadTab()
        })
        .catch(function (e) {
          G.app.showToast(e.message || G.I18N.t('common.operation_failed'))
        })
    }
  })
}
// Issue #3469 P：改绑链 400 一律带 error_code，四种失败原因必须可区分；
// 原来弹层只 showToast(e.message || G.I18N.t('common.operation_failed'))，把「邮箱被占」和「验证码过期」压成一句。
const CE_ERR_KEY = {
  EMAIL_FORMAT: 'err_email_format',
  EMAIL_SAME: 'err_email_same',
  EMAIL_TAKEN: 'err_email_taken',
  CODE_INVALID: 'err_code_invalid',
  CODE_EXPIRED: 'err_code_expired',
  NEED_SECOND_FACTOR: 'err_need_second_factor',
  PASSWORD_INVALID: 'err_password_invalid',
}
function changeEmailErrText(e) {
  const code = (e && (e.error_code || (e.detail && e.detail.error_code))) || ''
  const key = CE_ERR_KEY[code]
  if (key) {
    const full = 'app.account.' + key
    const v = G.I18N.t(full)
    if (v && v !== full) return v
    return DEFAULTS[key] || key
  }
  return (e && e.message) || G.I18N.t('common.operation_failed')
}
// Issue #3469 G：改绑前必须二次认证，因子档位由 send-code 返回的 require_factor 决定：
//   password       → 当前密码框
//   old_email_code → 原邮箱验证码框（后端已把确认码发到原邮箱）
//   none           → 不渲染（无密码且原邮箱不可投递的账号靠这条自救，不得把改绑堵死）
function renderChangeEmailFactor(root, factor) {
  const host = root.querySelector('#ceFactor')
  if (!host) return
  factor = factor || 'none'
  if (host.getAttribute('data-factor') === factor) return
  host.setAttribute('data-factor', factor)
  if (factor === 'password') {
    host.innerHTML =
      '<div class="srow"><label>' +
      esc(t('current_password')) +
      '</label><input type="password" id="ceCurPwd" class="kb-input" autocomplete="current-password"></div>' +
      // Issue #5261：同族对齐——二次认证密码框与改密弹窗共用同一自动填充提示（不改提交条件）
      '<div id="ceCurPwdHint" style="display:none;margin:-4px 0 10px 120px;font-size:11px;color:var(--t2)"></div>'
    attachPwdAutofillGuard(host.querySelector('#ceCurPwd'), {
      hintEl: host.querySelector('#ceCurPwdHint')
    })
  } else if (factor === 'old_email_code') {
    host.innerHTML =
      '<div class="srow"><label>' +
      esc(t('old_email_code')) +
      '</label><input type="text" id="ceOldCode" class="kb-input" maxlength="6"></div>'
  } else {
    host.innerHTML = ''
  }
}
function showChangeEmail() {
  if (emailConfigured.value === false) {
    showEmailNotConfiguredToast('change_email_blocked_by_email')
    return
  }
  const html =
    '<h3>' +
    esc(t('change_email_btn')) +
    '</h3>' +
    '<div id="ceStep1"><p class="tx t2" style="margin-bottom:12px">' +
    esc(t('code_sent_to_new_email_hint')) +
    '</p>' +
    '<div class="srow"><label>' +
    esc(t('new_email')) +
    '</label><input type="text" id="ceEmail" class="kb-input" placeholder="email@example.com"></div>' +
    '<button class="bt bt-p" style="width:100%" id="ceSend">' +
    esc(t('send_code')) +
    '</button></div>' +
    '<div id="ceStep2" style="display:none;flex-direction:column">' +
    '<p class="tx t2" style="margin-bottom:8px" id="ceStep2Hint">' +
    esc(t('code_sent_to_new_email')) +
    '</p>' +
    '<div class="srow"><label>' +
    esc(t('verification_code')) +
    '</label><input type="text" id="ceCode" class="kb-input" maxlength="6"></div>' +
    // Issue #3469 G：二次认证因子输入框挂载点（send-code 拿到 require_factor 后再渲染）
    '<div id="ceFactor"></div>' +
    '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:16px">' +
    '<button class="bt bt-o" id="ceCancel">' +
    esc(t('cancel')) +
    '</button>' +
    '<button class="bt bt-p" id="ceOk">' +
    esc(t('confirm_change_email')) +
    '</button></div></div>'
  showModal(html, function (root) {
    root.querySelector('#ceSend').onclick = function () {
      const email = root.querySelector('#ceEmail').value.trim()
      if (!email) {
        G.app.showToast(t('enter_email'))
        return
      }
      G.API.post('/auth/change-email/send-code', { new_email: email })
        .then(function (d) {
          G.app.showToast(t('code_sent'))
          const hintEl = root.querySelector('#ceStep2Hint')
          if (hintEl)
            hintEl.innerHTML = esc(t('code_sent_to_new_email')) + '：<b>' + esc(email) + '</b>'
          root.querySelector('#ceStep1').style.display = 'none'
          root.querySelector('#ceStep2').style.display = 'flex'
          // Issue #3469 G：按后端 require_factor 渲染二次认证输入（none 时什么都不渲染）
          renderChangeEmailFactor(root, d && d.require_factor)
        })
        .catch(function (e) {
          G.app.showToast(changeEmailErrText(e))
        })
    }
    root.querySelector('#ceCancel').onclick = closeModal
    root.querySelector('#ceOk').onclick = function () {
      const email = root.querySelector('#ceEmail').value.trim()
      const code = root.querySelector('#ceCode').value.trim()
      if (!email || !code) {
        G.app.showToast(t('please_fill_all'))
        return
      }
      const body = { new_email: email, code: code }
      // Issue #3469 G：只把真正渲染出的因子字段塞进 body（none 时两者都不出现）
      const pwdEl = root.querySelector('#ceCurPwd')
      if (pwdEl) {
        const curPwd = pwdEl.value.trim()
        if (!curPwd) {
          G.app.showToast(t('please_fill_all'))
          return
        }
        body.password = curPwd
      }
      const oldCodeEl = root.querySelector('#ceOldCode')
      if (oldCodeEl) {
        const oldCode = oldCodeEl.value.trim()
        if (!oldCode) {
          G.app.showToast(t('please_fill_all'))
          return
        }
        body.old_email_code = oldCode
      }
      G.API.post('/auth/change-email', body)
        .then(function () {
          closeModal()
          G.app.showToast(t('email_changed'), t('old_email_disabled'))
          loadTab()
        })
        .catch(function (e) {
          // 后端回 NEED_SECOND_FACTOR 且带 require_factor 时补渲染缺的因子框，
          // 让用户就地补齐，不必重走 send-code（避免档位不一致时卡死）。
          if (e && e.error_code === 'NEED_SECOND_FACTOR') {
            renderChangeEmailFactor(root, (e.detail && e.detail.require_factor) || e.require_factor)
          }
          G.app.showToast(changeEmailErrText(e))
        })
    }
  })
}

// ── 注销账号 ──
function showDeleteAccount() {
  const hasPwd = profile.value ? profile.value.has_password : false
  const hasEmail = profile.value ? !!profile.value.email : false
  // Issue #3469 验收 11：邮箱验证方式的判据必须排除「不可投递」地址
  // （noreply.* 私有中转等占位邮箱收不到验证码，不能当作能收码的验证通道）。
  const canVerifyByEmail = hasEmail && !!profile.value.email_deliverable && emailConfigured.value !== false
  const bindings = (profile.value && profile.value.bindings) || []
  const methods = []
  if (hasPwd) methods.push({ id: 'pwd', label: t('verify_with_password') })
  if (canVerifyByEmail) methods.push({ id: 'code', label: t('verify_with_code') })
  if (bindings.length > 0) methods.push({ id: 'oauth', label: t('verify_with_oauth') })
  if (methods.length === 0) {
    G.app.showToast(t('keep_one_login_method'))
    return
  }
  let html = '<h3 style="color:var(--r)">' + esc(t('delete_account')) + '</h3>'
  html +=
    '<p class="tx" style="color:var(--r);margin-bottom:12px">' +
    esc(t('delete_account_warning_short')) +
    '</p>'
  html +=
    '<div id="daStep1"><p class="tx t2" style="margin-bottom:10px">' +
    esc(t('choose_verification_method')) +
    '</p><div style="display:flex;flex-direction:column;gap:8px">'
  methods.forEach(function (m) {
    html +=
      '<button class="bt bt-o" style="width:100%" data-da="' +
      m.id +
      '">' +
      esc(m.label) +
      '</button>'
  })
  html += '</div></div>'
  html += '<div id="daStepPwd" style="display:none;flex-direction:column;margin-top:12px">'
  html +=
    '<div class="srow"><label>' +
    esc(t('password')) +
    '</label><input type="password" id="daPwd" class="kb-input" autocomplete="current-password"></div>'
  html +=
    '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:8px"><button class="bt bt-o" id="daCancel1">' +
    esc(t('cancel')) +
    '</button><button class="bt bt-r" id="daOk1">' +
    esc(t('confirm_delete')) +
    '</button></div></div>'
  html += '<div id="daStepCode" style="display:none;flex-direction:column;margin-top:12px">'
  html +=
    '<button class="bt bt-o" style="margin-bottom:8px" id="daSendCode">' +
    esc(t('send_code')) +
    '</button>'
  html +=
    '<div class="srow"><label>' +
    esc(t('verification_code')) +
    '</label><input type="text" id="daCode" class="kb-input" maxlength="6"></div>'
  html +=
    '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:8px"><button class="bt bt-o" id="daCancel2">' +
    esc(t('cancel')) +
    '</button><button class="bt bt-r" id="daOk2">' +
    esc(t('confirm_delete')) +
    '</button></div></div>'
  if (bindings.length > 0) {
    html += '<div id="daStepOauth" style="display:none;flex-direction:column;margin-top:12px">'
    html +=
      '<p class="tx t2" style="margin-bottom:8px">' + esc(t('oauth_in_progress_hint')) + '</p>'
    if (bindings.length === 1) {
      html +=
        '<button class="bt bt-r" style="width:100%" data-daoauth="' +
        bindings[0] +
        '">' +
        esc(t('confirm_delete')) +
        '</button>'
    } else {
      bindings.forEach(function (p) {
        html +=
          '<button class="bt bt-o" style="width:100%;margin-bottom:6px" data-daoauth="' +
          p +
          '">' +
          esc(pName(p)) +
          '</button>'
      })
    }
    html +=
      '<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:8px"><button class="bt bt-o" id="daCancel3">' +
      esc(t('cancel')) +
      '</button></div></div>'
  }
  showModal(html, function (root) {
    root.querySelectorAll('[data-da]').forEach(function (b) {
      b.onclick = function () {
        root.querySelector('#daStep1').style.display = 'none'
        const step = root.querySelector(
          '#daStep' + (b.dataset.da === 'pwd' ? 'Pwd' : b.dataset.da === 'code' ? 'Code' : 'Oauth')
        )
        if (step) step.style.display = 'flex'
      }
    })
    ;['daCancel1', 'daCancel2', 'daCancel3'].forEach(function (id) {
      const el = root.querySelector('#' + id)
      if (el) el.onclick = closeModal
    })
    const ok1 = root.querySelector('#daOk1')
    if (ok1) ok1.onclick = doDeleteAccount
    const ok2 = root.querySelector('#daOk2')
    if (ok2) ok2.onclick = doDeleteAccount
    const sendCode = root.querySelector('#daSendCode')
    if (sendCode)
      sendCode.onclick = function () {
        G.API.post('/auth/delete-account/send-code')
          .then(function () {
            G.app.showToast(t('code_sent'))
          })
          .catch(function (e) {
            G.app.showToast(e.message || G.I18N.t('common.operation_failed'))
          })
      }
    root.querySelectorAll('[data-daoauth]').forEach(function (b) {
      b.onclick = function () {
        doDeleteOauth(b.dataset.daoauth)
      }
    })
  })
}
function doDeleteAccount() {
  const root = document.querySelector('.ac__modal')
  const pwd = root.querySelector('#daPwd') ? root.querySelector('#daPwd').value.trim() : ''
  const code = root.querySelector('#daCode') ? root.querySelector('#daCode').value.trim() : ''
  if (!pwd && !code) {
    G.app.showToast(t('enter_password_or_code'))
    return
  }
  G.API.post('/auth/delete-account', { password: pwd, code: code })
    .then(function () {
      closeModal()
      G.window.localStorage.removeItem('token')
      G.window.localStorage.removeItem('user')
      G.app.showToast(t('account_deleted'), t('cooldown_started'))
      setTimeout(function () {
        G.window.location.href = '/'
      }, 2000)
    })
    .catch(function (e) {
      G.app.showToast(e.message || G.I18N.t('common.operation_failed'))
    })
}
function doDeleteOauth(provider) {
  const popup = oauthOpenCenteredPopup('')
  if (!popup) {
    G.app.showToast(t('popup_blocked_hint') || '操作失败')
    return
  }
  if (modal.open) modal.locked = true
  G.API.get('/auth/delete-account/oauth/' + provider + '?popup=true&prompt=login')
    .then(function (d) {
      if (!d.redirect_url) throw new Error('no_redirect_url')
      popup.location.href = d.redirect_url
      let handled = false
      let timeoutId = null
      let pollId = null
      function cleanup() {
        if (timeoutId) {
          clearTimeout(timeoutId)
          timeoutId = null
        }
        if (pollId) {
          clearInterval(pollId)
          pollId = null
        }
        G.window.removeEventListener('message', handler)
      }
      function handler(ev) {
        if (ev.origin !== G.window.location.origin) return
        // P0-2（Issue #3054）：除 origin 外还须校验 source 是本流程打开的 popup，
        // 否则同源任意窗口可伪造 oauth_result（伪注销 / 提交任意 delete_oauth_state）。
        if (ev.source !== popup) return
        const data = ev.data
        if (!data || data.type !== 'oauth_result') return
        if (handled) return
        handled = true
        cleanup()
        if (data.action === 'delete' && data.delete_oauth_state) {
          G.API.post('/auth/delete-account', { oauth_state: data.delete_oauth_state })
            .then(function () {
              closeModal()
              G.window.localStorage.removeItem('token')
              G.window.localStorage.removeItem('user')
              G.app.showToast(t('account_deleted'), t('cooldown_started'))
              setTimeout(function () {
                G.window.location.href = '/'
              }, 2000)
            })
            .catch(function (e) {
              modal.locked = false
              G.app.showToast(e.message || G.I18N.t('common.operation_failed'))
            })
        } else {
          modal.locked = false
          G.app.showToast(data.error || G.I18N.t('common.operation_failed'))
        }
      }
      G.window.addEventListener('message', handler)
      pollId = setInterval(function () {
        if (handled) {
          cleanup()
          return
        }
        if (popup.closed) {
          handled = true
          cleanup()
          modal.locked = false
          G.app.showToast(G.I18N.t('common.operation_failed'))
        }
      }, 500)
      timeoutId = setTimeout(function () {
        if (!handled) {
          handled = true
          cleanup()
          modal.locked = false
          G.app.showToast(t('oauth_timeout_hint') || '操作失败')
        }
      }, 60000)
    })
    .catch(function (e) {
      try {
        popup.close()
      } catch (e2) {
        /* ignore */
      }
      modal.locked = false
      G.app.showToast(e.message || G.I18N.t('common.operation_failed'))
    })
}

// ── credentials（Issue #474：接口只回存在性，字段用 ******** 占位，明文按需 reveal）──
const MASK = '********'
const hwAk = ref('')
const hwSk = ref('')
const hwAkExists = ref(false)
const hwSkExists = ref(false)
const hwAkRevealed = ref(false)
const hwSkRevealed = ref(false)
let cloudCredOriginal = { ak: '', sk: '' }
let cloudCredRevealed = { ak: null, sk: null }
const revealModal = reactive({ open: false, field: '', password: '', busy: false, error: '', autoFilled: false })
// Issue #5261：查看明文弹窗的密码框守卫（与改密弹窗同一套自动填充判据；只做提示与清空）
const revealPwdEl = ref(null)
let revealPwdGuard = null
function clearRevealPassword() {
  if (revealPwdGuard) revealPwdGuard.clear()
}
function maskField(field) {
  if (field === 'ak') {
    hwAk.value = hwAkExists.value ? MASK : ''
    hwAkRevealed.value = false
  } else {
    hwSk.value = hwSkExists.value ? MASK : ''
    hwSkRevealed.value = false
  }
}
function onRevealClick(field) {
  const revealed = field === 'ak' ? hwAkRevealed.value : hwSkRevealed.value
  if (revealed) {
    // 再点一次 = 收回明文，回到掩码占位
    cloudCredRevealed = { ...cloudCredRevealed, [field]: null }
    maskField(field)
    return
  }
  revealModal.open = true
  revealModal.field = field
  revealModal.password = ''
  revealModal.error = ''
  revealModal.busy = false
  revealModal.autoFilled = false
  // Issue #5261：弹窗是 v-if 重建的，每次打开重新挂守卫（挂载置空 + 代填提示）
  revealPwdGuard = null
  nextTick(function () {
    revealPwdGuard = attachPwdAutofillGuard(revealPwdEl.value, {
      onChange: function (value, state) {
        revealModal.password = value
        revealModal.autoFilled = !!state.autoFilled
      }
    })
  })
}
function doReveal() {
  const pwd = (revealModal.password || '').trim()
  if (!pwd) {
    revealModal.error = t('enter_password')
    return
  }
  revealModal.busy = true
  revealModal.error = ''
  // provider 固定 huawei_cloud（本页只有华为云 AK/SK 走 reveal）
  G.API.post(
    '/settings/credentials/reveal',
    { provider: 'huawei_cloud', field: revealModal.field, password: pwd },
    15000
  )
    .then(function (d) {
      const value = (d && d.value) || ''
      revealModal.busy = false
      revealModal.open = false
      if (!value) {
        G.app.showToast(t('reveal_not_configured'))
        return
      }
      if (revealModal.field === 'ak') {
        hwAk.value = value
        hwAkRevealed.value = true
      } else {
        hwSk.value = value
        hwSkRevealed.value = true
      }
      cloudCredRevealed = { ...cloudCredRevealed, [revealModal.field]: value }
    })
    .catch(function (e) {
      revealModal.busy = false
      const msg = (e && ((e.detail && e.detail.message) || e.message)) || ''
      // 服务端提示（密码错误/频率限制）已可读，优先原样展示
      revealModal.error = msg || t('reveal_failed')
    })
}
function saveCloudCreds() {
  const body = {}
  const akVal = hwAk.value.trim()
  const skVal = hwSk.value.trim()
  // 占位符/未改动/reveal 回来的原值都不回传（清空 = 显式清除）
  if (akVal !== MASK && akVal !== cloudCredOriginal.ak && akVal !== (cloudCredRevealed.ak || ''))
    body.huawei_cloud_ak = akVal
  if (skVal !== MASK && skVal !== cloudCredOriginal.sk && skVal !== (cloudCredRevealed.sk || ''))
    body.huawei_cloud_sk = skVal
  if (Object.keys(body).length === 0) {
    G.app.showToast(t('no_changes'))
    return
  }
  G.API.put('/settings/credentials', body, 15000)
    .then(function () {
      G.app.showToast(t('credentials_saved'))
      loadTab()
    })
    .catch(function (e) {
      G.app.showToast(t('save_failed') + ': ' + (e.message || ''))
    })
}

// ── 第三方仓库凭据（平台卡驱动：OAuth 三态徽章 + PAT 两态徽章 + 配置/清除）──
const repoPlatforms = ref([])
const platformCreds = ref({})
const oauthCfg = ref({})
function hasPat(provider) {
  // 2026-11-18：只认"真的 PAT"（exists=true）。后端以前用 get_user_token_for 判存在性，
  // OAuth 令牌会被算成 PAT → 只做过授权的账号也显示"PAT 已配置"，点清除又清不掉。
  const c = platformCreds.value[provider + '_pat']
  return !!(c && c.exists === true)
}
// PAT 行在但解不开（密钥变更/记录损坏）→ 必须显示"已损坏，请重配"，不能显示"未配置"
function patBroken(provider) {
  const c = platformCreds.value[provider + '_pat']
  return (c && c.broken) || ''
}
// 令牌来源：pat / oauth / none（凭据页要把"PAT 配置"与"登录授权提供"分开说）
function patExpires(provider) {
  // Issue #3580/PR#1854：PAT 到期信息由后端 <p>_pat 状态给出（expires_at / expires_in_days
  // / expires_state=ok|soon|expired|unknown）。没有就是空，前端不猜。
  const c = platformCreds.value[provider + '_pat'] || {}
  return {
    at: c.expires_at || '',
    state: c.expires_state || '',
    days: typeof c.expires_in_days === 'number' ? c.expires_in_days : null,
  }
}
function patSource(provider) {
  const auth = (platformCreds.value.platform_auth || {})[provider] || {}
  return auth.token_source || ''
}
function oauthLogin(provider) {
  const auth = (platformCreds.value.platform_auth || {})[provider] || {}
  return auth.oauth_login || ''
}
function refreshRepoCreds() {
  try {
    if (G.app._clearCachedReposData) G.app._clearCachedReposData()
    G.window.localStorage.removeItem('repo_member_cache')
    if (G.window.invalidateProjectsCache) G.window.invalidateProjectsCache()
  } catch (e) {
    /* 缓存失效失败不阻断主流程 */
  }
}
const patOpen = ref(false)
const patTarget = ref('')
function openPatModal(provider) {
  patTarget.value = provider
  patOpen.value = true
}
function onPatSaved() {
  patOpen.value = false
  refreshRepoCreds()
  if (G.app && G.app.showToast) G.app.showToast(t('credentials_saved'))
  // 关系行由服务端 hooks.on_pat_saved 写；前端快照必须重拉，否则仓库页/引导门还按旧快照判定
  if (G.app && typeof G.app.refreshRepoLinks === 'function') G.app.refreshRepoLinks()
  if (G.app && typeof G.app.loadProfile === 'function') G.app.loadProfile()
  switchTab('credentials')
}
function patDialogCard() {
  return (
    repoPlatforms.value.find(function (p) {
      return p.provider === patTarget.value
    }) || {}
  )
}
function patDialogUrl() {
  const card = patDialogCard()
  return PAT_CREATE_URLS[card.provider] || card.pat_create_url || ''
}
function patDialogConfigured() {
  return channelConfigured(patTarget.value)
}

function clearPat(provider) {
  // 有 OAuth 绑定 → 只清 PAT 回落 OAuth；无绑定 → 平台级解绑（后端四象限级联）
  const note = isBound(provider) ? t('pat_clear_fallback_note') : t('pat_clear_unbound_note')
  G.app.showConfirm(
    esc(t('confirm_clear_pat_prefix') + pName(provider) + t('confirm_clear_pat_suffix')) + note,
    function () {
      const body = { platform_tokens: {} }
      body.platform_tokens[provider] = ''
      G.API.put('/settings/credentials', body, 15000)
        .then(function () {
          refreshRepoCreds()
          G.app.showToast(t('pat_cleared'))
          // D109：清 PAT 会让用户↔平台关系归零（后端 _cascade_pat_clear → hook 撤销）。
          // 前端快照不刷新的话，首页判据还是旧 has_any=true，会把人送回项目页。
          if (G.app && typeof G.app.refreshRepoLinks === 'function') {
            G.app.refreshRepoLinks().then(function (d) {
              if (!d || !d.has_any) {
                try { G.window.sessionStorage.removeItem('currentRepo') } catch (e) { /* 无会话键则忽略 */ }
                if (typeof G.app.goToRepos === 'function') G.app.goToRepos()
              }
              loadTab()
            })
            return
          }
          loadTab()
        })
        .catch(function (e) {
          G.app.showToast(t('pat_clear_failed') + ': ' + (e.message || ''))
        })
    },
    { danger: true }
  )
}

// ── appearance ──
const theme = ref('apple')
const mode = ref('light')
const lang = ref('zh')
const langSwitching = ref(false)
// 2026-11-12 默认风格退役（第一步）：外观页只保留 Liquid Glass，setTheme 只接受 apple
function selectTheme() {
  if (!G.app.setTheme) {
    G.app.showToast(t('theme_switch_unavailable'))
    return
  }
  G.app.setTheme('apple')
  theme.value = 'apple'
  G.app.showToast(t('switched_to_liquid_glass'))
}
function selectMode(m) {
  if (!G.app.setThemeMode) return
  G.app.setThemeMode(m)
  mode.value = m
}
function selectLang(l) {
  if (l === lang.value && G.I18N.isLangLoaded(l)) return
  if (langSwitching.value) return
  langSwitching.value = true
  G.I18N.setLang(l)
    .then(function (result) {
      lang.value = l
      if (result.failed === 0) {
        // Issue #273：语言切换成功不再弹「Success」（用户已看到界面语言变化，弹窗是噪音）
      } else if (result.failed < result.total) {
        G.app.showToast(
          G.I18N.t('common.success') +
            ' (' +
            G.I18N.t('app.account.partial_load_failed_suffix', {
              failed: result.failed,
              total: result.total,
            }) +
            ')'
        )
      } else {
        G.app.showToast(G.I18N.t('common.error'))
      }
    })
    .catch(function (e) {
      G.app.showToast(G.I18N.t('common.error') + ': ' + (e && e.message ? e.message : ''))
    })
    .finally(function () {
      langSwitching.value = false
    })
}

function capName(c) {
  const en = G.I18N.getLang && G.I18N.getLang() === 'en'
  return en ? (c.name_en || c.code) : (c.name_zh || c.code)
}
// ── apikeys ──
const apiKeys = ref([])
// 业务要求（2026-12-21 确认）：API Key 有效期默认 90 天。
const newKeyValidity = ref('90')
const apiKeyModal = reactive({ open: false, key: '', id: '', name: '', subject_ref: '' })
function apiKeyValidUntil() {
  const value = newKeyValidity.value
  if (value === 'forever') return ''
  const now = new Date()
  if (value === 'today') {
    const end = new Date(now)
    end.setHours(23, 59, 59, 999)
    return end.toISOString()
  }
  const days = Number(value)
  if (!Number.isFinite(days) || days <= 0) return ''
  return new Date(now.getTime() + days * 86400000).toISOString()
}
function showCreateApiKey() {
  G.app.showPrompt({
    title: t('enter_key_name_prompt'),
    placeholder: t('enter_key_name_prompt'),
    confirmText: t('confirm_create') || '确认',
    validate: function (val) {
      return !!val
    },
    onConfirm: function (name) {
      G.API.post('/settings/api-keys', { name: name, valid_until: apiKeyValidUntil() })
        .then(function (d) {
          apiKeyModal.key = d.plaintext || d.key || ''
          apiKeyModal.id = d.id || ''
          apiKeyModal.name = d.name || name
          apiKeyModal.subject_ref = d.subject_ref || (d.id ? 'key:' + d.id : '')
          apiKeyModal.open = true
          loadApiKeys()
        })
        .catch(function (e) {
          G.app.showToast(e.message || G.I18N.t('common.operation_failed'))
        })
    },
  })
}
function copyApiKey(key) {
  if (G.window.navigator.clipboard) {
    G.window.navigator.clipboard.writeText(key).then(function () {
      G.app.showToast(t('copied'))
    })
  } else {
    const ta = document.createElement('textarea')
    ta.value = key
    document.body.appendChild(ta)
    ta.select()
    try {
      document.execCommand('copy')
      G.app.showToast(t('copied'))
    } catch (e) {
      G.app.showToast(G.I18N.t('common.copy_failed'))
    }
    ta.remove()
  }
}
function revokeApiKey(k) {
  G.app.showConfirm(
    t('revoke_key_confirm', { name: k.name }),
    function () {
      G.API.del('/settings/api-keys/' + k.id)
        .then(function () {
          G.app.showToast(t('revoked'))
          loadApiKeys()
        })
        .catch(function (e) {
          G.app.showToast(e.message || G.I18N.t('common.operation_failed'))
        })
    },
    { danger: true }
  )
}

// ── 通用 modal（等价老 _accountShowModal：innerHTML + 绑定回调）──
const modal = reactive({ open: false, html: '', locked: false })
function showModal(html, binder) {
  modal.html = html
  modal.open = true
  modal.locked = false
  if (binder) {
    // v-html 渲染是异步的——nextTick 后绑定
    setTimeout(function () {
      const root = document.querySelector('.ac__modal')
      if (root) binder(root)
    }, 0)
  }
}
function closeModal() {
  modal.open = false
  modal.locked = false
}
function onModalMask() {
  if (!modal.locked) closeModal()
}

// ── 内测白名单资格（Issue #4254）──
// 判据只有一条：未命中内测白名单就提示（与建号来源无关——OAuth 建号但不在
// 白名单的用户同样需要去申请）；接口异常 / 未返回数据时不提示（不误打扰）。
const betaEligibility = ref({})
const showBetaHint = computed(function () {
  const b = betaEligibility.value || {}
  return b.whitelisted === false
})
function loadBetaEligibility() {
  G.API.get('/auth/beta-eligibility')
    .then(function (d) {
      betaEligibility.value = d || {}
    })
    .catch(function () {
      betaEligibility.value = {}
    })
}
function openBetaApply() {
  if (G.app && typeof G.app.openBetaApply === 'function') {
    G.app.openBetaApply()
    return
  }
  const url = betaEligibility.value.apply_url || '/static-vue/beta-apply'
  G.window.location.href = url
}

// ── tab 加载 ──
function loadTab() {
  tabError.value = ''
  if (tab.value === 'profile') {
    tabLoading.value = true
    G.API.get('/auth/me')
      .then(function (d) {
        profile.value = d
        nickname.value = d.nickname || ''
        tabLoading.value = false
      })
      .catch(function (e) {
        tabError.value = e.message || t('load_failed')
        tabLoading.value = false
      })
  } else if (tab.value === 'security') {
    tabLoading.value = true
    G.API.get('/auth/providers')
      .then(function (pd) {
        emailConfigured.value = !!(pd && pd.email_configured)
        providers.value = (pd && pd.providers) || []
        return G.API.get('/auth/me')
      })
      .catch(function () {
        emailConfigured.value = true
        providers.value = []
        return G.API.get('/auth/me')
      })
      .then(function (d) {
        profile.value = d
        const m = {}
        ;(d.token_expired_providers || []).forEach(function (ep) {
          if (typeof ep === 'object') m[ep.provider] = ep
          else m[ep] = { provider: ep, error_code: 'TOKEN_EXPIRED' }
        })
        expiredMap.value = m
        tabLoading.value = false
      })
      .catch(function (e) {
        tabError.value = e.message || t('load_failed')
        tabLoading.value = false
      })
  } else if (tab.value === 'credentials') {
    tabLoading.value = true
    // 平台卡（/settings/vcs/platforms）+ 凭据存在性 + OAuth 配置态 + 绑定/过期态，四路并发
    Promise.all([
      G.API.get('/settings/vcs/platforms').catch(function () {
        return { platforms: [] }
      }),
      G.API.get('/settings/credentials'),
      G.API.get('/auth/providers').catch(function () {
        return { providers: [] }
      }),
      G.API.get('/auth/me').catch(function () {
        return {}
      }),
    ])
      .then(function (res) {
        repoPlatforms.value = (res[0] && res[0].platforms) || []
        const d = res[1] || {}
        const pd = res[2] || {}
        const me = res[3] || {}
        platformCreds.value = d || {}
        const cfg = {}
        ;(pd.providers || []).forEach(function (p) {
          cfg[p.provider] = !!p.configured
        })
        oauthCfg.value = cfg
        if (!providers.value.length) providers.value = pd.providers || []
        if (me && (me.bindings || me.identities)) profile.value = me
        if (me && me.token_expired_providers) {
          const m = {}
          me.token_expired_providers.forEach(function (ep) {
            if (typeof ep === 'object') m[ep.provider] = ep
            else m[ep] = { provider: ep, error_code: 'TOKEN_EXPIRED' }
          })
          expiredMap.value = m
        }
        const hw = (d && d.huawei_cloud) || {}
        // Issue #474：接口只回存在性（ak_exists/sk_exists），不回明文 → 已配置显示 ******** 占位
        hwAkExists.value = !!hw.ak_exists
        hwSkExists.value = !!hw.sk_exists
        hwAk.value = hwAkExists.value ? MASK : ''
        hwSk.value = hwSkExists.value ? MASK : ''
        hwAkRevealed.value = false
        hwSkRevealed.value = false
        cloudCredOriginal = { ak: hwAk.value, sk: hwSk.value }
        cloudCredRevealed = { ak: null, sk: null }
        tabLoading.value = false
      })
      .catch(function (e) {
        tabError.value = e.message || t('load_failed')
        tabLoading.value = false
      })
  } else if (tab.value === 'appearance') {
    theme.value = G.app.getTheme
      ? G.app.getTheme()
      : G.window.localStorage.getItem('grapeTheme') || 'apple'
    mode.value = G.app.getThemeMode
      ? G.app.getThemeMode()
      : G.window.localStorage.getItem('grapeThemeMode') || 'light'
    lang.value = G.I18N ? G.I18N.getLang() : G.window.localStorage.getItem('grapeLang') || 'zh'
  } else if (tab.value === 'apikeys') {
    loadApiKeys()
} else if (tab.value === 'im') {
    // IM 配置由 ImChannel 自行请求 /chat/config，外层不拉账号接口
    tabLoading.value = false
  } else if (tab.value === 'permissions') {
    loadMyPermissions()
  }
}
function openPermissionSettings() {
  G.app.nav('permissions', 'personal')
}
function configureKey(k) {
  if (!k || !k.id) return
  try {
    localStorage.setItem('permission_preselect_key', String(k.id))
  } catch (e) { /* ignore */ }
  G.app.nav('permissions', 'personal')
}
function configureApiKeyPermissions() {
  configureKey({ id: apiKeyModal.id })
  apiKeyModal.open = false
}
function orgNameOf(orgId) {
  const id = String(orgId || '')
  return id === 'platform' ? t('platform_scope') : id
}
const personalOwnerState = ref(null)
const restoringOwner = ref(false)
const myPermissions = ref([])
const myPermissionGroups = computed(function () {
  const groups = {}
  const seen = {}
  myPermissions.value.forEach(function (b) {
    const scope = String(b.scope_ref || '')
    const code = String(b.bundle_code || '')
    const key = scope + '\u0000' + code
    if (seen[key]) return
    seen[key] = true
    const orgName = String(b.scope_org || '').trim()
      || (scope === 'platform' ? t('platform_scope') : orgNameOf(scope.startsWith('org:') ? scope.slice(4).split('/repo:')[0] : scope))
    if (!groups[orgName]) groups[orgName] = { roles: [], repos: {} }
    if (scope.indexOf('/repo:') >= 0) {
      const repo = String(b.scope_repo || scope.split('/repo:')[1] || scope)
      ;(groups[orgName].repos[repo] = groups[orgName].repos[repo] || []).push(b)
    } else {
      groups[orgName].roles.push(b)
    }
  })
  return groups
})
function bindingSource(grantedBy) {
  const g = String(grantedBy || '')
  if (g === 'vcs-role-sync') return t('source_vcs')
  if (g === 'link-org') return t('source_link_org')
  if (g === 'personal-default') return t('source_personal')
  if (g === 'system' || !g) return t('source_system')
  return t('source_manual')
}
function currentPersonalOrgId() {
  try {
    return G.window.localStorage.getItem('current_org_id') || ''
  } catch (e) {
    return ''
  }
}
function loadPersonalOwnerState() {
  const orgId = currentPersonalOrgId()
  if (!orgId) {
    personalOwnerState.value = null
    return Promise.resolve()
  }
  return G.API.get('/orgs/' + encodeURIComponent(orgId) + '/personal-owner')
    .then(function (d) {
      personalOwnerState.value = d || null
    })
    .catch(function () {
      personalOwnerState.value = null
    })
}
function restorePersonalOwner() {
  const orgId = currentPersonalOrgId()
  if (!orgId || restoringOwner.value) return
  restoringOwner.value = true
  G.API.post('/orgs/' + encodeURIComponent(orgId) + '/personal-owner/restore', {})
    .then(function () {
      G.app.showToast(t('personal_owner_restored'))
      return loadPersonalOwnerState().then(loadMyPermissions)
    })
    .catch(function (e) {
      G.app.showToast((e && (e.message || e.error_code)) || t('load_failed'))
    })
    .finally(function () {
      restoringOwner.value = false
    })
}
function loadMyPermissions() {
  tabLoading.value = true
  tabError.value = ''
  loadPersonalOwnerState()
  G.API.get('/authz/my-bindings')
    .then(function (d) {
      myPermissions.value = (d && d.items) || []
      tabLoading.value = false
    })
    .catch(function (e) {
      tabError.value = e.message || t('load_failed')
      tabLoading.value = false
    })
}
function loadApiKeys() {
  tabLoading.value = true
  G.API.get('/settings/api-keys')
    .then(function (data) {
      let keys = (data && data.keys) || data || []
      if (!Array.isArray(keys)) keys = []
      apiKeys.value = keys
      tabLoading.value = false
    })
    .catch(function (e) {
      tabError.value = e.message || t('load_failed')
      tabLoading.value = false
    })
}

// app.js 契约：OAuth 回调页 (need_transfer) 延迟调 _accountShowTransferConfirm
G.window._accountShowTransferConfirm = showTransferConfirm
// app.js 契约：回调页 need_transfer 但 URL 不带票据 → 由本函数调接口取票（失败可见）
G.window._accountFetchTransferContext = fetchTransferContext

onMounted(function () {
  tab.value = resolveInitialTab()
  loadBetaEligibility()
  loadTab()
})
</script>

<style scoped>
.ac {
  min-height: 100%;
}

.ac__mb {
  margin-bottom: 12px;
}
/* Issue #5236：邮件服务未配置降级卡的配置帮助深链 */
.ac__helplink {
  color: var(--a);
  text-decoration: underline;
}
/* Issue #4254：内测提示条（非阻断） */
.ac__betahint {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 12px;
  padding: 10px 14px;
  border-radius: 12px;
  background: rgba(255, 159, 10, 0.1);
  box-shadow: inset 0 0 0 1px rgba(255, 159, 10, 0.28);
}
.ac__betasync {
  font-size: 12px;
  line-height: 1.6;
}
.ac__betatext {
  font-size: 12px;
  color: var(--t2);
  line-height: 1.6;
}
.ac__betabtn {
  flex-shrink: 0;
  white-space: nowrap;
}
.ac__prowwrap {
  margin-bottom: 0;
}
.ac__prow {
  /* 尺寸/边框/圆角/背景/阴影统一由 app.css §23c（行容器单一源）提供，
     此处只保留账号卡自身的布局细节（Issue #3081 第 5 条）。 */
}
.ac__prow--expired {
  border-color: var(--r);
}
.ac__flex1 {
  flex: 1;
  min-width: 0;
}
.ac__min0 {
  min-width: 0;
}
.ac__pname {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
}
.ac__name {
  font-size: 14px;
  font-weight: 600;
  color: var(--t);
}
.ac__tag10 {
  font-size: 10px;
}
.ac__stag {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 10px;
  font-weight: 600;
  line-height: 1.6;
  white-space: nowrap;
}
.ac__stag--bound {
  background: rgba(28, 164, 76, 0.12);
  color: var(--g);
}
.ac__stag::before {
  content: '';
  width: 5px;
  height: 5px;
  border-radius: 50%;
  background: currentColor;
  opacity: 0.9;
}
.ac__stag--idle {
  background: var(--bg);
  color: var(--t2);
}
.ac__stag--warn {
  background: rgba(220, 40, 40, 0.12);
  color: var(--r);
}
.ac__expired-hint {
  font-size: 12px;
  color: var(--r);
  margin-bottom: 8px;
}
.ac__avatar {
  width: 36px;
  height: 36px;
  border-radius: 50%;
  background: var(--bg);
  box-shadow: inset 0 0 0 1px rgba(16, 23, 36, 0.06);
  overflow: hidden;
  flex-shrink: 0;
  display: flex;
  align-items: center;
  justify-content: center;
}
.ac__avatar img {
  width: 100%;
  height: 100%;
  object-fit: cover;
}
.ac__avatar--text {
  background: var(--bg);
  font-size: 14px;
  font-weight: 600;
  color: var(--t2);
}
.ac__avatar--icon {
  background: var(--bg);
  opacity: 0.5;
}
/* 已绑定行：平台 logo 与原未绑定行同一槽位（不再在名字前重复渲染，避免名字右移） */
.ac__avatar--brand {
  background: var(--bg);
}
/* 账号 + 绑定时间合成一行元信息（与未绑定行的 hint 行同一视觉重量） */
.ac__meta {
  display: flex;
  align-items: baseline;
  gap: 6px;
  min-width: 0;
  font-size: 12px;
  line-height: 1.5;
  color: var(--t2);
}
.ac__idline {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ac__dot {
  color: var(--t3);
  flex-shrink: 0;
}
.ac__timeline {
  color: var(--t3);
  flex-shrink: 0;
  white-space: nowrap;
}
.ac__prow-btns {
  display: flex;
  gap: 8px;
  flex-shrink: 0;
}
.ac__prow :deep(button.bt) {
  min-width: 56px;
  justify-content: center;
  height: 28px;
  padding: 0 12px;
}
.ac__unbind-btn {
  color: var(--r) !important;
  border-color: var(--b) !important;
}
.ac__unbind-btn:hover {
  border-color: var(--r) !important;
  background: rgba(220, 40, 40, 0.06);
}
.ac__linkhint {
  font-size: 12px;
  color: var(--t3);
  margin-top: 2px;
}
.ac__danger {
  border-top: 1px solid var(--b);
  margin-top: 24px;
  padding-top: 20px;
}
.ac__crow {
  align-items: center;
}
/* 凭据页徽章（OAuth 三态 + PAT 两态） */
.ac__badge {
  padding: 2px 6px;
  border-radius: 4px;
  border: 1px solid transparent;
  white-space: nowrap;
}
.ac__badge--bound {
  background: rgba(52, 199, 89, 0.15);
  color: #34c759;
}
.ac__badge--unbound {
  background: rgba(10, 132, 255, 0.12);
  color: #0a84ff;
}
.ac__badge--muted {
  background: var(--bg);
  color: var(--t3);
}
.ac__credrow {
  padding: 12px 16px;
  box-shadow: none;
  border-radius: 12px;
}
.ac__small {
  font-size: 12px;
}
.ac__linkbtn {
  text-decoration: none;
  display: inline-flex;
  align-items: center;
  font-size: 11px;
}
.ac__cred-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex: 1;
}
.ac__eye {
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
.ac__h3 {
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 12px;
}
.ac__desc {
  margin-bottom: 20px;
  font-size: 12px;
  line-height: 1.6;
}
.ac__themegrid {
  /* 默认风格退役后只剩一张卡：单列，最宽 520px，别留半张空位 */
  display: grid;
  grid-template-columns: minmax(0, 520px);
  gap: 16px;
  margin-bottom: 24px;
}
.ac__themecard {
  cursor: pointer;
  border: 2px solid var(--b);
  border-radius: 14px;
  padding: 20px;
  transition: all 0.25s;
  background: var(--c);
}
.ac__themecard--on {
  border-color: var(--a);
}
.ac__themehead {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 14px;
  font-size: 14px;
  font-weight: 600;
  color: var(--t);
}
.ac__cur {
  color: var(--a);
  font-size: 12px;
  font-weight: 600;
}
.ac__preview {
  height: 80px;
  border-radius: 10px;
  overflow: hidden;
  border: 1px solid var(--b);
  display: flex;
}
.ac__pv-side {
  width: 60px;
  display: flex;
  flex-direction: column;
  align-items: center;
  padding: 8px 0;
  gap: 4px;
}
.ac__pv-line {
  height: 3px;
  border-radius: 2px;
}
.ac__pv-main {
  flex: 1;
  padding: 10px;
}
.ac__pv-card {
  height: 30px;
  border-radius: 6px;
  border: 1px solid;
  margin-top: 8px;
}
.ac__themedesc {
  font-size: 11px;
  color: var(--t3);
  margin-top: 10px;
}
.ac__disabled-box {
  opacity: 0.4;
  pointer-events: none;
}
.ac__modehint {
  margin-bottom: 14px;
  font-size: 12px;
}
.ac__modebar {
  display: flex;
  gap: 10px;
}
.ac__modebtn {
  padding: 10px 22px;
  border-radius: 980px;
  font-size: 13px;
  font-weight: 500;
  cursor: pointer;
  border: 1px solid var(--b);
  background: var(--c);
  color: var(--t2);
  transition: all 0.2s;
}
.ac__modebtn--on {
  background: var(--a);
  color: var(--on-accent);
  border-color: var(--a);
}
.ac__keyactions {
  display: flex;
  align-items: center;
  gap: 8px;
}
.ac__validity {
  font-size: 12px;
  padding: 6px 8px;
  border: 1px solid var(--glass-border);
  border-radius: var(--r-control);
  background: var(--c-bg-elevated);
  color: var(--c-text);
}
.ac__keyexpired {
  margin-left: 6px;
  color: var(--c-danger, #d9534f);
}
.ac__keybtn {
  font-size: 12px;
  padding: 7px 16px;
}
.ac__keyactions .ac__keybtn {
  height: 32px;
  padding: 0 14px;
  line-height: 30px;
}
.ac__keyactions .ac__validity {
  height: 32px;
}
.ac__permrestore {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
  margin: 0 0 12px;
  padding: 10px 12px;
  border: 1px solid var(--c-danger);
  border-radius: 10px;
  background: var(--c-danger-soft);
}
.ac__keyempty {
  padding: 16px;
  text-align: center;
}
.myperm-section {
  margin: 14px 0 4px;
  font-size: 12px;
  font-weight: 600;
  color: var(--c-text-2);
}
.myperm-role {
  padding: 6px 0 8px 10px;
  border-left: 2px solid var(--b);
  margin-bottom: 4px;
}
.myperm-repo {
  margin: 8px 0 2px 12px;
  font-size: 12px;
  color: var(--c-text-2);
}
.myperm-role-name {
  font-size: 13px;
  font-weight: 600;
}
.myperm-count {
  margin-left: 6px;
  font-size: 11px;
  font-weight: 400;
  color: var(--c-text-2);
}
.myperm-source {
  margin-left: 6px;
  font-size: 11px;
  font-weight: 400;
  color: var(--c-text-2);
  opacity: 0.85;
}
.myperm-caps {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  margin-top: 5px;
}
.myperm-cap {
  font-size: 11px;
  color: var(--c-text-2);
  padding: 1px 7px;
  border: 1px solid var(--b);
  border-radius: 999px;
}
.ac__keyrow {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 0;
  border-bottom: 1px solid var(--b);
}
.ac__keyname {
  font-size: 12px;
  font-weight: 600;
  color: var(--t);
}
.ac__keyprefix {
  font-size: 11px;
  color: var(--t3);
  font-family: monospace;
  margin-top: 2px;
}
.ac__keymeta {
  font-size: 10px;
  color: var(--t3);
  margin-top: 2px;
}
.ac__keyperm {
  font-size: 10px;
  margin-top: 4px;
}
.ac__keyperm-warn {
  color: var(--warn, #b26a00);
}
.ac__keyperm-ok {
  color: var(--t3);
}
.ac__keyperm-link {
  margin-left: 6px;
  color: var(--p);
  cursor: pointer;
  text-decoration: underline;
}
.ac__revoke-btn {
  color: var(--r);
}
.ac__modal-mask {
  position: fixed;
  inset: 0;
  z-index: 1001;
  padding: 16px;
  background: rgba(0, 0, 0, 0.28);
  display: flex;
  align-items: center;
  justify-content: center;
}
.ac__modal {
  box-sizing: border-box;
  width: min(520px, calc(100vw - 32px));
  max-width: calc(100vw - 32px);
  max-height: min(86vh, 720px);
  overflow-y: auto;
  border: 1px solid var(--wb-line, #ececee);
  border-radius: 14px;
  background: var(--c);
  color: var(--wb-ink, #1d1d1f);
  padding: 18px 20px;
  box-shadow: 0 24px 60px -20px rgba(0, 0, 0, 0.4);
  font-size: 13px;
  line-height: 1.55;
}
.ac__modal h3 {
  margin: 0 0 14px;
  font-size: 15px;
  font-weight: 700;
  line-height: 1.55;
  color: var(--wb-ink, #1d1d1f);
}
.ac__modal-btns {
  display: flex;
  gap: 8px;
  justify-content: flex-end;
  margin-top: 14px;
}
.ac__keywarn {
  color: var(--r);
  margin-bottom: 12px;
}
.ac__keyperm-hint {
  margin: 10px 0 0;
  font-size: 11px;
  color: var(--t3);
}
.ac__keybox {
  background: var(--bg);
  border: 1px solid var(--b);
  border-radius: 8px;
  padding: 12px;
  margin-bottom: 12px;
}
.ac__keybox code {
  font-size: 12px;
  word-break: break-all;
}
/* Issue #474：reveal 弹窗说明与错误提示（与弹窗同宽的内联文案） */
.ac__reveal-desc {
  margin-bottom: 12px;
}
.ac__err {
  color: var(--r);
  font-size: 12px;
  margin-top: 8px;
}
.ac__disabled {
  background: var(--chip-bg);
}
</style>
