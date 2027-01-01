<template>
  <div class="admv-root">
    <GwIconSprite />
    <!-- ===== Login ===== -->
    <div v-if="!loggedIn" class="admv-login">
      <div class="lbox">
        <img class="logo" :src="'/static/img/grape-logo.jpg?v=1'" alt="Grape Admin" />
        <h1>Grape Admin</h1>
        <p class="sub">{{ t('login.subtitle') }}</p>
        <label class="visually-hidden" for="adminUsername">{{ t('login.admin_account') }}</label>
        <input
          id="adminUsername"
          name="username"
          v-model="loginUser"
          class="ipt"
          :placeholder="t('login.admin_account')"
          autocomplete="username"
        />
        <label class="visually-hidden" for="adminPassword">{{ t('login.password') }}</label>
        <input
          id="adminPassword"
          name="password"
          v-model="loginPass"
          class="ipt"
          type="password"
          :placeholder="t('login.password')"
          autocomplete="current-password"
          @keydown.enter="doLogin"
        />
        <button class="lbtn" @click="doLogin">{{ t('login.login_btn') }}</button>
        <div class="err">{{ loginErr }}</div>
        <div class="lback">
          <a href="/">{{ '← ' + t('login.back_to_app') }}</a>
        </div>
      </div>
      <div class="lang-switch" @click="toggleLang">
        <span>{{ lang === 'zh' ? 'EN' : '中' }}</span>
      </div>
    </div>

    <!-- ===== Main frame ===== -->
    <div v-else class="admv-main">
      <div
        id="adminSidebar"
        :class="['sb', { 'is-open': sidebarOpen }]"
        role="navigation"
        :aria-label="t('nav.sidebar')"
      >
        <div class="sb-h">
          <div class="logo-s">
            <img class="sq" :src="'/static/img/grape-logo.jpg?v=1'" alt="A" />
            <h1>Grape Admin</h1>
          </div>
          <div class="tagline">Config Center</div>
        </div>
        <div class="sb-nav" @click="closeSidebar">
          <div class="grp">{{ t('nav.config_center') }}</div>
          <a :class="{ act: view === 'cfg' }" @click="showCfg"
            ><span class="ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-settings"/></svg></span><span>{{ t('nav.credentials') }}</span></a
          >
          <a :class="{ act: view === 'channels' }" @click="view = 'channels'"
            ><span class="ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-lock"/></svg></span><span>{{ t('nav.channels') }}</span></a
          >
          <a :class="{ act: view === 'platforms' }" @click="view = 'platforms'"
            ><span class="ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-grid"/></svg></span><span>{{ t('nav.platforms') }}</span></a
          >
          <!-- [机器池二期 12-05] 安装机池管理：添加/容量/启停/吊销（spec §三-4） -->
          <a :class="{ act: view === 'ih' }" @click="showInstallHosts"
            ><span class="ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-worker"/></svg></span><span>{{ t('nav.install_hosts') }}</span></a
          >
          <a :class="{ act: view === 'gcred' }" @click="showGcred"
            ><span class="ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-shield"/></svg></span><span>{{ t('nav.gcred') }}</span></a
          >
          <a :class="{ act: view === 'gworker' }" @click="goView('gworker')"
            ><span class="ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-globe"/></svg></span><span>{{ t('nav.gworker') }}</span></a
          >
          <a :class="{ act: view === 'sysllm' }" @click="goView('sysllm')"
            ><span class="ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-cpu"/></svg></span><span>{{ t('nav.sysllm') }}</span></a
          >
          <a :class="{ act: view === 'broker' }" @click="showBroker"
            ><span class="ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-plug"/></svg></span><span>{{ t('nav.broker') }}</span></a
          >
          <div class="grp">{{ t('nav.user_management') }}</div>
          <a :class="{ act: view === 'authz' }" @click="view = 'authz'"
            ><span class="ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-lock"/></svg></span><span>{{ t('nav.authz') }}</span></a
          >
          <a :class="{ act: view === 'users' }" @click="showUsers(1)"
            ><span class="ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-users"/></svg></span><span>{{ t('nav.user_list') }}</span></a
          >
          <a :class="{ act: view === 'wl' }" @click="showWhitelist"
            ><span class="ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-templates"/></svg></span><span>{{ t('nav.whitelist') }}</span></a
          >
          <a :class="{ act: view === 'lwl' }" @click="showLoginWhitelist"
            ><span class="ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-lock"/></svg></span><span>{{ t('nav.login_whitelist') }}</span></a
          >
          <div class="grp">{{ t('nav.account') }}</div>
          <a @click="openPwdModal('self')"
            ><span class="ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-key"/></svg></span><span>{{ t('nav.change_password') }}</span></a
          >
        </div>
        <div class="sb-ft" @click="closeSidebar">
          <div class="ft-row">
            <div class="ft-user">
              <span class="badge">A</span><span>{{ adminUser }}</span>
            </div>
            <div class="lang-toggle">
              <button class="lang-btn" :class="{ active: lang === 'zh' }" @click="setLang('zh')">
                中
              </button>
              <button class="lang-btn" :class="{ active: lang === 'en' }" @click="setLang('en')">
                EN
              </button>
            </div>
          </div>
          <a class="out" @click="doLogout">{{ t('nav.logout') }}</a>
        </div>
      </div>
      <div
        class="sb-ov"
        :class="{ 'is-open': sidebarOpen }"
        aria-hidden="true"
        @click="closeSidebar"
      ></div>
      <div class="mn">
        <!-- topbar -->
        <div class="tb">
          <button
            type="button"
            class="sb-toggle"
            :class="{ on: sidebarOpen }"
            :aria-label="t('nav.toggle_sidebar')"
            :aria-expanded="sidebarOpen ? 'true' : 'false'"
            aria-controls="adminSidebar"
            @click="toggleSidebar"
          >
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">
              <line x1="3" y1="6" x2="21" y2="6" />
              <line x1="3" y1="12" x2="21" y2="12" />
              <line x1="3" y1="18" x2="21" y2="18" />
            </svg>
          </button>
          <div class="bc">
            <b v-if="view === 'cfg'">{{ t('config.title') }}</b>
            <b v-if="view === 'ih'">{{ t('ih.title') }}</b>
            <template v-else-if="view === 'users'"
              ><b>{{ t('users.title') }}</b>
              <span class="cnt">{{ t('users.total', { count: usersTotal }) }}</span></template
            >
            <b v-else-if="view === 'wl'">{{ t('whitelist.title') }}</b>
            <b v-else-if="view === 'lwl'">{{ t('login_whitelist.title') }}</b>
            <b v-else-if="view === 'channels'">{{ t('nav.channels') }}</b>
            <b v-else-if="view === 'platforms'">{{ t('nav.platforms') }}</b>
            <b v-else-if="view === 'authz'">{{ t('authz.title') }}</b>
            <b v-else-if="view === 'gcred'">{{ t('gcred.title') }}</b>
            <b v-else-if="view === 'gworker'">{{ t('nav.gworker') }}</b>
            <b v-else-if="view === 'sysllm'">{{ t('nav.sysllm') }}</b>
            <b v-else-if="view === 'broker'">{{ t('broker.title') }}</b>
          </div>
          <div v-if="view === 'users'" class="tb-tools">
            <div class="search-wrap">
              <span class="search-ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-search"/></svg></span>
              <input
                v-model="userSearch"
                class="ipt"
                :placeholder="t('users.search_ph')"
                @input="searchUsersDebounced"
              />
            </div>
            <button class="btn btn-o btn-sm" @click="openUserModal('create')">
              {{ t('users.create_user') }}
            </button>
          </div>
        </div>


        <div v-if="view === 'gcred'" class="ct admv-gcred">
          <p class="admv-gcred-tip">{{ t('gcred.tip') }}</p>
          <div class="admv-gcred-form">
            <input
              v-model="gcredName"
              class="ipt"
              :placeholder="t('gcred.name_ph')"
              @keydown.enter="issueGcred"
            />
            <button class="btn" :disabled="gcredBusy || !gcredName.trim()" @click="issueGcred">
              {{ t('gcred.issue') }}
            </button>
          </div>
          <p v-if="gcredErr" class="admv-gcred-err">{{ gcredErr }}</p>
          <div v-if="gcredToken" class="admv-gcred-result">
            <p class="lbl">{{ t('gcred.token_lbl') }}</p>
            <div class="admv-gcred-token-row">
              <code class="admv-gcred-token">{{ gcredToken }}</code>
              <button class="btn btn-o btn-sm" @click="copyGcredToken">{{ t('gcred.copy') }}</button>
            </div>
            <p class="admv-gcred-once">{{ t('gcred.once') }}</p>
          </div>

          <div class="admv-gcred-list">
            <p class="admv-gcred-lt">{{ t('gcred.list_title') }}</p>
            <table v-if="gcredRows.length" class="tbl admv-gcred-tbl">
              <thead>
                <tr>
                  <th>{{ t('gcred.col_name') }}</th>
                  <th>{{ t('gcred.col_owner') }}</th>
                  <th>{{ t('gcred.col_engines') }}</th>
                  <th>{{ t('gcred.col_created') }}</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="r in gcredRows" :key="r.id">
                  <td>{{ r.name }}</td>
                  <td class="td-sub">{{ (r.owner || '').replace(/^admin:/, '') || '—' }}</td>
                  <td>{{ r.online_engines }}</td>
                  <td class="td-sub">{{ r.created_at || '—' }}</td>
                  <td>
                    <button class="btn btn-o btn-sm admv-gcred-revoke" @click="revokeGcred(r)">
                      {{ t('gcred.revoke') }}
                    </button>
                  </td>
                </tr>
              </tbody>
            </table>
            <p v-else class="admv-gcred-empty">{{ t('gcred.list_empty') }}</p>
          </div>
        </div>
        <AdminGlobalWorkers v-if="view === 'gworker'" />
        <AdminSystemLlm v-if="view === 'sysllm'" :api="api" />
        <!-- [机器池二期 12-05] 安装机池：表单 → 一次性 bootstrap 命令 → 池列表（在线 join 心跳链） -->
        <div v-if="view === 'ih'" class="ct admv-gcred">
          <p class="admv-gcred-tip">{{ t('ih.tip') }}</p>
          <div class="admv-gcred-form admv-ih-form">
            <input
              v-model="ihName"
              class="ipt"
              :placeholder="t('ih.name_ph')"
              @keydown.enter="addInstallHost"
            />
            <label class="admv-ih-lbl">
              {{ t('ih.max_lbl') }}
              <input
                v-model.number="ihMax"
                class="ipt"
                type="number"
                min="1"
                max="2147483647"
                :title="t('ih.max_title')"
                @keydown.enter="addInstallHost"
              />
            </label>
            <button class="btn" :disabled="ihBusy" @click="addInstallHost">
              {{ t('ih.add') }}
            </button>
          </div>
          <p v-if="ihErr" class="admv-gcred-err">{{ ihErr }}</p>
          <!-- [机器池调度提示] 选择器算法口径（余量最多优先, 同容量 LRU 错峰, 满池确定性报错）-- admin 设容量前应看得见 -->
          <p class="admv-ih-sched-tip">{{ t('ih.sched_hint') }}</p>
          <div v-if="ihResult" class="admv-gcred-result">
            <p class="lbl">{{ t('ih.cmd_lbl') }}</p>
            <div class="admv-gcred-token-row">
              <code class="admv-gcred-token">{{ ihResult.bootstrap_command || ihResult.token }}</code>
              <button class="btn btn-o btn-sm" @click="copyIhCommand">{{ t('ih.copy') }}</button>
            </div>
            <p class="admv-gcred-once">{{ t('ih.once') }}</p>
          </div>

          <div class="admv-gcred-list">
            <p class="admv-gcred-lt">{{ t('ih.list_title') }}</p>
            <table v-if="ihRows.length" class="tbl admv-gcred-tbl">
              <thead>
                <tr>
                  <th>{{ t('ih.col_name') }}</th>
                  <th>{{ t('ih.col_online') }}</th>
                  <th>{{ t('ih.col_usage') }}</th>
                  <th>{{ t('ih.col_last_seen') }}</th>
                  <th>{{ t('ih.col_last_error') }}</th>
                  <th>{{ t('ih.col_enabled') }}</th>
                  <th></th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="r in ihRows" :key="r.id">
                  <td>{{ r.name }}</td>
                  <td>
                    <span :class="r.online ? 'admv-ih-on' : 'admv-ih-off'">
                      {{ r.online ? t('ih.online') : t('ih.offline') }}
                    </span>
                  </td>
                  <td>{{ r.current_instances }} / {{ r.max_instances }}</td>
                  <td class="td-sub">{{ r.last_seen_at || '—' }}</td>
                  <td class="td-sub" :title="r.last_error || ''">
                    {{ (r.last_error || '').slice(0, 40) || '—' }}
                  </td>
                  <td>
                    <a
                      class="admv-ih-toggle"
                      :class="{ off: !r.enabled }"
                      @click="toggleInstallHost(r)"
                    >{{ r.enabled ? t('ih.enabled') : t('ih.disabled') }}</a>
                  </td>
                  <td>
                    <button class="btn btn-o btn-sm admv-gcred-revoke" @click="revokeInstallHost(r)">
                      {{ t('ih.revoke') }}
                    </button>
                  </td>
                </tr>
              </tbody>
            </table>
            <p v-else class="admv-gcred-empty">{{ t('ih.list_empty') }}</p>
          </div>
        </div>
        <div v-if="view === 'broker'" class="ct admv-broker">
          <div class="admv-tabs">
            <button
              class="admv-tab"
              :class="{ act: brokerTab === 'mode' }"
              @click="switchBrokerTab('mode')"
            >
              {{ t('broker.tab_mode') }}
            </button>
            <button
              class="admv-tab"
              :class="{ act: brokerTab === 'nodes' }"
              @click="switchBrokerTab('nodes')"
            >
              {{ t('broker.tab_nodes') }}
            </button>
            <button
              class="admv-tab"
              :class="{ act: brokerTab === 'ep' }"
              @click="switchBrokerTab('ep')"
            >
              {{ t('broker.tab_endpoints') }}
            </button>
          </div>
          <template v-if="brokerTab === 'mode'">
            <p class="admv-broker-tip">{{ t('broker.tip') }}</p>

          <div class="card">
            <div class="card-h">
              <h2>{{ t('broker.mode_title') }}<span class="tag">{{ t('broker.mode_tag') }}</span></h2>
            </div>
            <div class="admv-broker-modes">
              <label
                v-for="m in brokerModeOptions"
                :key="m"
                class="admv-broker-mode"
                :class="{ act: brokerForm.mode === m }"
              >
                <input v-model="brokerForm.mode" type="radio" :value="m" />
                <b>{{ t('broker.mode_' + m) }}</b>
                <span>{{ t('broker.mode_' + m + '_hint') }}</span>
              </label>
            </div>
            <div
              v-if="brokerForm.mode === 'external'"
              class="admv-broker-gate"
              :class="{ ok: nodesReady }"
            >
              <span :class="{ 'admv-gate-strong': !nodesReady }">
                {{ nodesReady ? t('broker.nodes_ready_ok') : t('broker.warn_no_ready_node') }}
              </span>
              <button class="btn btn-o btn-sm" @click="switchBrokerTab('nodes')">
                {{ t('broker.go_nodes') }}
              </button>
            </div>
            <div v-if="brokerForm.mode === 'external'" class="admv-broker-url">
              <label>{{ t('broker.entry_lbl') }}</label>
              <div class="admv-broker-entry">
                <input
                  v-model="brokerForm.broker_url"
                  class="ipt"
                  :placeholder="t('broker.url_ph')"
                  @keydown.enter="saveBroker"
                />
                <input
                  v-model="brokerForm.dataplane_path"
                  class="ipt admv-broker-entry-path"
                  :placeholder="t('broker.path_ph')"
                  @keydown.enter="saveBroker"
                />
              </div>
              <p class="admv-broker-hint">{{ t('broker.entry_hint') }}</p>
              <p class="admv-broker-hint">
                {{ t('broker.entry_preview') }}
                <b>{{ (brokerForm.broker_url || '—') + (brokerForm.dataplane_path || '/llm-gw') }}</b>
              </p>
            </div>
            <div class="admv-broker-actions">
              <button class="btn" :disabled="brokerBusy || !brokerDirty" @click="saveBroker">
                {{ t('broker.save') }}
              </button>
              <button
                v-if="brokerForm.mode === 'external'"
                class="btn btn-o"
                :disabled="brokerBusy"
                @click="probeBroker"
              >
                {{ t('broker.probe') }}
              </button>
              <button class="btn btn-o" :disabled="brokerBusy" @click="loadBroker">
                {{ t('broker.reload') }}
              </button>
              <span v-if="brokerErr" class="admv-broker-err">{{ brokerErr }}</span>
            </div>
            <p v-if="brokerForm.mode === 'external'" class="admv-broker-hint">{{ t('broker.probe_draft_hint') }}</p>
            <p
              v-if="brokerProbe"
              class="admv-broker-probe"
              :class="{ ok: brokerProbe.ok }"
            >
              <b>{{ brokerProbe.ok ? t('broker.probe_ok') : t('broker.probe_fail') }}</b>
              <span v-if="brokerProbe.url"> · {{ brokerProbe.url }}</span>
              <span v-if="brokerProbe.status != null"> · HTTP {{ brokerProbe.status }}</span>
              <span v-if="brokerProbe.reason"> · {{ brokerProbe.reason }}</span>
            </p>
          </div>

          <div class="card">
            <div class="card-h">
              <h2>{{ t('broker.status_title') }}</h2>
            </div>
            <div class="admv-broker-kv">
              <div><span>{{ t('broker.kv_effective_mode') }}</span><b>{{ broker.mode ? t('broker.mode_' + broker.mode) : '—' }}</b></div>
              <div><span>{{ t('broker.kv_url') }}</span><b>{{ savedFullEntry || '—' }}</b></div>
              <div><span>{{ t('broker.kv_version') }}</span><b>{{ broker.version || 0 }}</b></div>
              <div><span>{{ t('broker.kv_updated_by') }}</span><b>{{ broker.updated_by || '—' }}</b></div>
              <div><span>{{ t('broker.kv_updated_at') }}</span><b>{{ broker.updated_at || '—' }}</b></div>
              <div>
                <span>{{ t('broker.kv_secret') }}</span>
                <b :class="broker.secret_configured ? 'ok' : 'bad'">
                  {{ broker.secret_configured ? t('broker.secret_yes') : t('broker.secret_no') }}
                </b>
              </div>
              <div><span>{{ t('broker.kv_cache') }}</span><b>{{ broker.cache_ttl_seconds || 0 }}s</b></div>
            </div>
            <p v-if="broker.missing_table" class="admv-broker-err">{{ t('broker.warn_missing_table') }}</p>
            <p v-else-if="broker.missing_row" class="admv-broker-err">{{ t('broker.warn_missing_row') }}</p>

          </div>
          </template>

          <template v-else-if="brokerTab === 'nodes'">
            <p class="admv-broker-tip">{{ t('broker.nodes_tip') }}</p>

            <div class="card">
              <div class="card-h">
                <h2>
                  {{ t('broker.node_new_title') }}
                  <span class="tag">{{ t('broker.node_new_tag') }}</span>
                </h2>
              </div>
              <div class="admv-node-form">
                <label class="admv-node-f">
                  <span>{{ t('broker.node_id_lbl') }}</span>
                  <input
                    v-model="nodeForm.node_id"
                    class="ipt"
                    maxlength="64"
                    :placeholder="t('broker.node_id_ph')"
                  />
                </label>
                <label class="admv-node-f">
                  <span>{{ t('broker.node_group_lbl') }}</span>
                  <input
                    v-model="nodeForm.group_label"
                    class="ipt"
                    maxlength="64"
                    :placeholder="t('broker.node_group_ph')"
                  />
                </label>
                <label class="admv-node-f">
                  <span>{{ t('broker.node_note_lbl') }}</span>
                  <input
                    v-model="nodeForm.note"
                    class="ipt"
                    :placeholder="t('broker.node_note_ph')"
                  />
                </label>
                <label class="admv-node-f admv-node-f-wide">
                  <span>{{ t('broker.node_fp_lbl') }}</span>
                  <input
                    v-model="nodeForm.fp_sha256"
                    class="ipt"
                    :placeholder="t('broker.node_fp_ph')"
                  />
                </label>
                <label class="admv-node-exempt">
                  <input v-model="nodeForm.fp_exempt" type="checkbox" />
                  <span>{{ t('broker.node_exempt_lbl') }}</span>
                </label>
              </div>
              <p class="admv-broker-hint">{{ t('broker.node_fp_hint') }}</p>
              <div class="admv-broker-actions">
                <button class="btn btn-p" :disabled="nodesBusy" @click="createNode">
                  {{ t('broker.node_create') }}
                </button>
                <button class="btn btn-o" :disabled="nodesBusy" @click="loadNodes">
                  {{ t('broker.reload') }}
                </button>
                <span v-if="nodesErr" class="admv-broker-err">{{ nodesErr }}</span>
              </div>
            </div>

            <div v-if="nodeSecret" class="card">
              <div class="card-h">
                <h2>
                  {{ t('broker.node_secret_title') }}
                  <span class="tag">{{ nodeSecretNodeId }}</span>
                </h2>
              </div>
              <div class="admv-gcred-token-row">
                <code class="admv-gcred-token">{{ nodeSecret }}</code>
                <button class="btn btn-o btn-sm" @click="copyNodeSecret">
                  {{ t('broker.node_copy') }}
                </button>
              </div>
              <p class="admv-gcred-once">{{ t('broker.node_secret_once') }}</p>
            </div>

            <div class="card">
              <div class="card-h">
                <h2>
                  {{ t('broker.node_list_title') }}
                  <span class="tag">{{ nodes.length }}</span>
                </h2>
              </div>
              <table v-if="nodes.length" class="tbl admv-node-tbl">
                <thead>
                  <tr>
                    <th>{{ t('broker.node_col_id') }}</th>
                    <th>{{ t('broker.node_col_group') }}</th>
                    <th>{{ t('broker.node_col_state') }}</th>
                    <th>{{ t('broker.node_col_fp') }}</th>
                    <th>{{ t('broker.node_col_last_seen') }}</th>
                    <th>{{ t('broker.node_col_note') }}</th>
                    <th></th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="n in nodes" :key="n.node_id">
                    <td><b>{{ n.node_id }}</b></td>
                    <td>{{ n.group_label || '—' }}</td>
                    <td>
                      <span :class="n.enabled ? 'admv-ih-on' : 'admv-ih-off'">
                        {{ n.enabled ? t('broker.node_enabled') : t('broker.node_revoked') }}
                      </span>
                      <span
                        v-if="n.enabled"
                        :class="n.online ? 'admv-ih-on' : 'admv-ih-off'"
                      >
                        {{ n.online ? t('broker.node_online') : t('broker.node_offline') }}
                      </span>
                    </td>
                    <td>
                      <template v-if="n.fp_exempt">{{ t('broker.node_fp_exempt') }}</template>
                      <template v-else-if="n.fp_sha256">
                        <code :title="n.fp_sha256">{{ n.fp_sha256.slice(0, 12) }}…</code>
                      </template>
                      <template v-else-if="n.pending_fp_sha256">
                        <span class="admv-node-pending">{{ t('broker.node_fp_pending_confirm') }}</span>
                        <code :title="n.pending_fp_sha256">{{ n.pending_fp_sha256.slice(0, 12) }}…</code>
                      </template>
                      <template v-else>
                        <span class="admv-node-pending">{{ t('broker.node_fp_pending_first') }}</span>
                      </template>
                    </td>
                    <td class="td-sub">{{ n.last_seen_at || '—' }}</td>
                    <td class="td-sub">{{ n.note || '—' }}</td>
                    <td class="admv-node-acts">
                      <template v-if="fpEditId === n.node_id">
                        <input
                          v-model="fpEditValue"
                          class="ipt admv-node-fp-ipt"
                          :placeholder="t('broker.node_fp_ph')"
                        />
                        <button class="btn btn-p btn-sm" :disabled="nodesBusy" @click="bindFingerprint(n)">
                          {{ t('broker.node_bind_ok') }}
                        </button>
                        <button class="btn btn-o btn-sm" :disabled="nodesBusy" @click="cancelFpEdit">
                          {{ t('broker.node_cancel') }}
                        </button>
                      </template>
                      <template v-else>
                        <button
                          v-if="!n.fp_exempt && !n.fp_sha256 && n.pending_fp_sha256"
                          class="btn btn-p btn-sm"
                          :disabled="nodesBusy"
                          @click="adoptFingerprint(n)"
                        >
                          {{ t('broker.node_adopt_fp') }}
                        </button>
                        <button class="btn btn-o btn-sm" :disabled="nodesBusy" @click="startFpEdit(n)">
                          {{ t('broker.node_bind_fp') }}
                        </button>
                        <button class="btn btn-o btn-sm" :disabled="nodesBusy" @click="rotateNode(n)">
                          {{ t('broker.node_rotate') }}
                        </button>
                        <button
                          class="btn btn-o btn-sm"
                          :disabled="nodesBusy || n.fp_exempt"
                          @click="markFpExempt(n)"
                        >
                          {{ t('broker.node_fp_exempt_btn') }}
                        </button>
                        <button
                          v-if="n.enabled"
                          class="btn btn-o btn-sm admv-gcred-revoke"
                          :disabled="nodesBusy"
                          @click="revokeNode(n)"
                        >
                          {{ t('broker.node_revoke') }}
                        </button>
                        <button
                          v-else
                          class="btn btn-o btn-sm"
                          :disabled="nodesBusy"
                          @click="enableNode(n)"
                        >
                          {{ t('broker.node_enable') }}
                        </button>
                      </template>
                    </td>
                  </tr>
                </tbody>
              </table>
              <p v-else class="admv-gcred-empty">{{ t('broker.node_empty') }}</p>
            </div>
          </template>

          <template v-else>
            <p class="admv-broker-tip">{{ t('broker.endpoints_scope_hint') }}</p>
            <div class="card">
              <div class="card-h">
                <h2>
                  {{ t('broker.endpoints_lbl') }}
                  <span class="tag">{{ t('broker.endpoints_tag') }}</span>
                </h2>
              </div>
              <div class="admv-broker-ep">
                <textarea
                  v-model="brokerForm.allowed_endpoints_text"
                  class="ipt admv-broker-ep-txt"
                  rows="6"
                  :placeholder="t('broker.endpoints_ph')"
                ></textarea>
                <p class="admv-broker-hint">{{ t('broker.endpoints_hint') }}</p>
              </div>
              <div class="admv-broker-actions">
                <button class="btn btn-p" :disabled="brokerBusy || !epDirty" @click="saveEndpoints">
                  {{ t('broker.save') }}
                </button>
                <button class="btn btn-o" :disabled="brokerBusy" @click="loadBroker">
                  {{ t('broker.reload') }}
                </button>
                <span v-if="brokerErr" class="admv-broker-err">{{ brokerErr }}</span>
              </div>
            </div>
          </template>
        </div>
        <AdminChannels v-if="view === 'channels'" :api="api" class="ct" />
        <AdminPlatforms v-if="view === 'platforms'" :api="api" class="ct" />
        <div v-if="view === 'authz'" class="ct">
          <AdminAuthz :api="api" :t="t" />
        </div>
        <div v-if="view === 'cfg'" class="ct">
          <div class="card">
            <div class="card-h">
              <h2>
                {{ t('config.webhook_url') }}
                <span class="tag">{{ t('config.webhook_url_hint') }}</span>
              </h2>
            </div>
            <div class="f-row">
              <label>webhook_url</label>
              <input
                v-model="cfg.webhook_url"
                :placeholder="
                  cfgP.webhook_url_present ? t('config.configured') : t('config.webhook_url_ph')
                "
              />
            </div>
          </div>
          <!-- Issue #470：运行参数（超时 / DevSpace 规格）——改完当前实例即时生效 -->
          <div class="card">
            <div class="card-h">
              <h2>
                {{ t('config.runtime_params') }}
                <span class="tag">{{ t('config.runtime_params_desc') }}</span>
              </h2>
            </div>
            <div class="f-row">
              <label>runtime_task_timeout</label>
              <input v-model="cfg.runtime_task_timeout" type="number" min="1" placeholder="3600" />
            </div>
            <div class="hint">{{ t('config.runtime_timeout_hint') }}</div>
            <div class="f-row">
              <label>devstage_template_id</label>
              <input v-model="cfg.devstage_template_id" placeholder="4ef59a2b…" />
            </div>
            <div class="f-row">
              <label>devstage_flavor_id</label>
              <input v-model="cfg.devstage_flavor_id" placeholder="23ebdfe3…" />
            </div>
            <div class="f-row">
              <label>devstage_cores</label>
              <input v-model="cfg.devstage_cores" type="number" min="1" placeholder="3" />
            </div>
            <div class="f-row">
              <label>devstage_memory</label>
              <input v-model="cfg.devstage_memory" type="number" min="1" placeholder="6" />
            </div>
            <div class="f-row">
              <label>devstage_arch</label>
              <select v-model="cfg.devstage_arch">
                <option value="ARM">ARM</option>
                <option value="x86">x86</option>
              </select>
            </div>
            <div class="hint">{{ t('config.devstage_hint') }}</div>
            <div v-if="cfgP.runtime_task_timeout_effective" class="hint">
              {{ t('config.runtime_effective') }}: {{ cfgP.runtime_task_timeout_effective }}s
            </div>
            <!-- [DevBox 第四卡 12-02] 自动换发 relay 端点：admin 配置了才在用户侧渲染第四卡 -->
            <div class="f-row">
              <label>devbox_relay_url</label>
              <input v-model="cfg.devbox_relay_url" placeholder="https://devstation.myhuaweicloud.com" />
            </div>
            <div class="hint">{{ t('config.devbox_relay_hint') }}</div>
            <!-- DevBox 沙箱管理面端点（空=回落生产默认，回显 effective） -->
            <div class="f-row">
              <label>devbox_api_url</label>
              <input v-model="cfg.devbox_api_url" placeholder="https://devbox.developer.myhuaweicloud.com" />
            </div>
            <div class="hint">{{ t('config.devbox_api_url_hint') }} {{ cfgP.devbox_api_url_effective }}</div>
          </div>
          <div class="save-bar">
            <button class="btn btn-p" :disabled="saving" @click="saveConfig">
              {{ t('config.save') }}
            </button>
            <span class="st">{{ t('config.save_hint') }}</span>
          </div>
        </div>

        <!-- Users -->
        <div v-else-if="view === 'users'" class="ct">
          <table v-if="users.length" class="tbl">
            <thead>
              <tr>
                <th>{{ t('users.col_username') }}</th>
                <th>{{ t('users.col_email') }}</th>
                <th>{{ t('users.col_status') }}</th>
                <th>{{ t('users.col_last_login') }}</th>
                <th style="width: 40px"></th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="u in users" :key="u.id" @click="onRowClick(u, $event)">
                <td>
                  <div class="user-name">{{ u.username }}</div>
                  <div v-if="u.nickname" class="user-sub">{{ u.nickname }}</div>
                </td>
                <td class="td-sub">{{ u.email || '—' }}</td>
                <td>
                  <span class="status-dot" :class="dotCls(u.status)"></span
                  >{{ statusLabel(u.status) }}
                </td>
                <td class="td-sub">{{ u.last_login_at || '—' }}</td>
                <td class="row-actions" @click.stop>
                  <button class="row-actions-btn" @click="toggleRowMenu(u.id)">⋯</button>
                  <div class="row-menu" :class="{ show: openMenuId === u.id }">
                    <button v-if="u.status !== 2" @click="openUserModal('edit', u)">
                      {{ t('users.edit') }}
                    </button>
                    <button v-if="u.status !== 2" @click="openUserModal('reset', u)">
                      {{ t('users.reset_password') }}
                    </button>
                    <button v-if="u.status === 1" class="danger" @click="disableUser(u)">
                      {{ t('users.disable') }}
                    </button>
                    <button v-else-if="u.status === 0 || u.status === 3" @click="restoreUser(u)">
                      {{ t('users.restore') }}
                    </button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
          <div v-else class="empty-state">
            <div class="empty-ic"><svg class="gw-ic" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><use href="#gw-i-search"/></svg></div>
            <div class="empty-tx">{{ t('users.no_results') }}</div>
          </div>
          <div class="pager-bar">
            <div class="pager-info">{{ pagerInfo }}</div>
            <div class="pager-btns">
              <button class="pager-btn" :disabled="userPage <= 1" @click="showUsers(userPage - 1)">
                ‹
              </button>
              <span class="pager-label">{{ userPage }} / {{ totalPages }}</span>
              <button
                class="pager-btn"
                :disabled="userPage >= totalPages"
                @click="showUsers(userPage + 1)"
              >
                ›
              </button>
            </div>
          </div>
        </div>

        <!-- Whitelist（注册白名单）-->
        <div v-else-if="view === 'wl'" class="ct">
          <div class="card">
            <div class="card-h">
              <h2>{{ t('whitelist.add') }}</h2>
            </div>
            <div class="f-row">
              <label>{{ t('whitelist.type') }}</label>
              <select v-model="wl.type" class="ipt">
                <option value="email">{{ t('whitelist.type_email') }}</option>
                <option value="domain">{{ t('whitelist.type_domain') }}</option>
              </select>
            </div>
            <div class="f-row">
              <label>{{ t('whitelist.value') }}</label>
              <input v-model="wl.value" class="ipt" :placeholder="t('whitelist.value_ph')" />
            </div>
            <div class="f-row">
              <label>{{ t('whitelist.remark') }}</label>
              <input v-model="wl.remark" class="ipt" :placeholder="t('whitelist.remark_ph')" />
              <button class="btn btn-p btn-sm" @click="addWhitelist">
                {{ t('whitelist.add_btn') }}
              </button>
            </div>
          </div>
          <div class="card">
            <div class="card-h">
              <h2>{{ t('whitelist.signup_settings') }}</h2>
            </div>
            <div class="f-row">
              <label>{{ t('whitelist.signup_switch') }}</label>
              <select v-model="allowSignup" class="ipt">
                <option value="0">{{ t('whitelist.signup_off') }}</option>
                <option value="1">{{ t('whitelist.signup_on') }}</option>
              </select>
              <button class="btn btn-p btn-sm" @click="saveAllowSignup">
                {{ t('whitelist.save') }}
              </button>
            </div>
            <div class="hint" id="signupEffectiveMode" :data-mode="signupEffectiveMode">
              <b>{{ t('whitelist.current_mode') }}</b> {{ t('whitelist.mode_' + signupEffectiveMode) }}
            </div>
            <div class="hint">{{ t('whitelist.signup_hint') }}</div>
          </div>
          <div class="card">
            <div class="card-h">
              <h2>{{ t('whitelist.list') }}</h2>
            </div>
            <table class="tbl">
              <thead>
                <tr>
                  <th>ID</th>
                  <th>{{ t('whitelist.col_type') }}</th>
                  <th>{{ t('whitelist.col_value') }}</th>
                  <th>{{ t('whitelist.col_remark') }}</th>
                  <th>{{ t('whitelist.col_created') }}</th>
                  <th>{{ t('whitelist.col_actions') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="w in signupWl" :key="w.id" class="wlrow">
                  <td>{{ w.id }}</td>
                  <td>
                    {{
                      w.type === 'email' ? t('whitelist.type_email') : t('whitelist.type_domain')
                    }}
                  </td>
                  <td>{{ w.value }}</td>
                  <td>{{ w.remark || '-' }}</td>
                  <td class="td-sub">{{ w.created_at || '-' }}</td>
                  <td>
                    <button class="btn-del-sm" @click="deleteWhitelist(w)">
                      {{ t('whitelist.delete') }}
                    </button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
        <div v-else-if="view === 'lwl'" class="ct">
          <div class="card">
            <div class="card-h">
              <h2>
                {{ t('login_whitelist.title') }}
                <span class="tag">{{ t('login_whitelist.desc') }}</span>
              </h2>
            </div>
            <div class="f-row">
              <label>{{ t('login_whitelist.toggle') }}</label>
              <select v-model="loginWlEnabled" class="ipt">
                <option value="0">{{ t('login_whitelist.toggle_off') }}</option>
                <option value="1">{{ t('login_whitelist.toggle_on') }}</option>
              </select>
              <button class="btn btn-p btn-sm" @click="toggleLoginWhitelist">
                {{ t('whitelist.save') }}
              </button>
            </div>
            <div class="hint">{{ t('login_whitelist.toggle_hint') }}</div>
          </div>
          <div v-if="loginWlEnabled === '1' && !loginWl.length" class="card card-warn">
            <div class="hint warn">{{ t('login_whitelist.empty_warn') }}</div>
          </div>
          <div class="card">
            <div class="card-h">
              <h2>{{ t('login_whitelist.add') }}</h2>
            </div>
            <div class="f-row">
              <label>{{ t('login_whitelist.provider') }}</label>
              <!-- 渠道目录驱动（D109：grape_t_oauth_channels 为真源）：新渠道注册即出现在下拉里，
                   前端零平台字面量；provider key 是存储/判定键，name 只做展示。 -->
              <select v-model="lw.provider" class="ipt">
                <option v-for="p in lwProviders" :key="p.provider" :value="p.provider">
                  {{ providerLabel(p.provider) }}
                </option>
              </select>
              <span v-if="!lwProviders.length" class="inline-hint">{{
                t('login_whitelist.no_providers')
              }}</span>
              <label>{{ t('login_whitelist.username') }}</label>
              <input
                v-model="lw.username"
                class="ipt"
                :placeholder="t('login_whitelist.username_ph')"
              />
              <label>{{ t('login_whitelist.remark') }}</label>
              <input
                v-model="lw.remark"
                class="ipt"
                :placeholder="t('login_whitelist.remark_ph')"
              />
              <button class="btn btn-p btn-sm" @click="addLoginWhitelist">
                {{ t('login_whitelist.add_btn') }}
              </button>
            </div>
          </div>
          <div class="card">
            <div class="card-h">
              <h2>{{ t('login_whitelist.list') }}</h2>
            </div>
            <table class="tbl">
              <thead>
                <tr>
                  <th>ID</th>
                  <th>{{ t('login_whitelist.col_provider') }}</th>
                  <th>{{ t('login_whitelist.col_username') }}</th>
                  <th>{{ t('login_whitelist.col_remark') }}</th>
                  <th>{{ t('login_whitelist.col_created') }}</th>
                  <th>{{ t('login_whitelist.col_actions') }}</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="w in loginWl" :key="w.id + ':' + w.provider" class="wlrow">
                  <td>{{ w.id }}</td>
                  <td>
                    {{ providerLabel(w.provider) }}
                    <span v-if="w.legacy" class="tag">{{ t('login_whitelist.legacy_tag') }}</span>
                  </td>
                  <td>{{ w.username || '-' }}</td>
                  <td>{{ w.remark || '-' }}</td>
                  <td class="td-sub">{{ w.created_at || '-' }}</td>
                  <td>
                    <button class="btn-del-sm" @click="deleteLoginWhitelist(w)">
                      {{ t('login_whitelist.delete') }}
                    </button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>

    <!-- ===== pwd modal ===== -->
    <div v-if="pwdModal.open" class="modal">
      <div class="mbox">
        <h3>{{ t('pwd_modal.title') }}</h3>
        <div class="msub">{{ t(pwdModal.forced ? 'pwd_modal.desc_forced' : 'pwd_modal.desc') }}</div>
        <input
          v-model="pwdModal.old"
          class="ipt mbox-ipt"
          type="password"
          :placeholder="t('pwd_modal.old_password')"
        />
        <input
          v-model="pwdModal.new_"
          class="ipt mbox-ipt"
          type="password"
          :placeholder="t('pwd_modal.new_password')"
        />
        <input
          v-model="pwdModal.confirm"
          class="ipt mbox-ipt"
          type="password"
          :placeholder="t('pwd_modal.confirm_password')"
        />
        <div class="m-actions">
          <button v-if="!pwdModal.forced" class="m-btn-o" @click="pwdModal.open = false">{{ t('pwd_modal.skip') }}</button>
          <button class="m-btn-p" @click="changePwd">{{ t('pwd_modal.confirm') }}</button>
        </div>
      </div>
    </div>

    <!-- ===== user modal ===== -->
    <div v-if="userModal.open" class="modal" @click.self="userModal.open = false">
      <div class="mbox">
        <h3>{{ userModalTitle }}</h3>
        <div v-if="userModal.mode === 'edit'" class="msub">
          {{ t('users.edit') + ': ' + (userModal.user ? userModal.user.username : '') }}
        </div>
        <template v-if="userModal.mode === 'create'">
          <input
            v-model="um.username"
            class="ipt mbox-ipt"
            :placeholder="t('users.create_username')"
          />
          <input v-model="um.email" class="ipt mbox-ipt" :placeholder="t('users.create_email')" />
          <input
            v-model="um.password"
            class="ipt mbox-ipt"
            type="password"
            :placeholder="t('users.create_password')"
          />
          <input
            v-model="um.nickname"
            class="ipt mbox-ipt"
            :placeholder="t('users.create_nickname')"
          />
        </template>
        <template v-else-if="userModal.mode === 'reset'">
          <input
            v-model="um.password"
            class="ipt mbox-ipt"
            type="password"
            :placeholder="t('users.reset_new_password')"
          />
          <input
            v-model="um.adminPassword"
            class="ipt mbox-ipt"
            type="password"
            autocomplete="current-password"
            :placeholder="t('users.admin_password_confirm')"
          />
        </template>
        <template v-else>
          <input v-model="um.email" class="ipt mbox-ipt" :placeholder="t('users.edit_email')" />
          <input
            v-model="um.nickname"
            class="ipt mbox-ipt"
            :placeholder="t('users.edit_nickname')"
          />
        </template>
        <div class="m-actions">
          <button class="m-btn-o" @click="userModal.open = false">{{ t('pwd_modal.skip') }}</button>
          <button class="m-btn-p" @click="submitUserModal">{{ userModalBtn }}</button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
// P10d（#406 同类）：密码最小长度口径统一，禁止在调用点散落长度阈值硬编码
const PWD_MIN_LEN = 8
function isPwdTooShort(p) {
  return !p || String(p).length < PWD_MIN_LEN
}

// Batch 17 (admin): standalone admin site (login + config center + users + whitelists)
// migrated from legacy/js/admin.js. This page does NOT live in the app.js shell —
// it is its own document (admin.html) with its own I18N namespace "admin.*".
// Behavior-equivalent migration, no visual upgrades (visual debt tracked separately).
import { reactive, ref, computed, onMounted, onUnmounted, watch } from 'vue'
import GwIconSprite from '../components/GwIconSprite.vue'
import AdminChannels from './AdminChannels.vue'
import AdminPlatforms from './AdminPlatforms.vue'
import AdminGlobalWorkers from './AdminGlobalWorkersTabs.vue'
import AdminSystemLlm from './AdminSystemLlm.vue'
import AdminAuthz from './AdminAuthz.vue'
// 单一 refresh 入口：与 useAdminApi.js 的 401 兜底共用同一份实现（PR #4478 复审）。
import { refreshAdminToken } from '../composables/useAdminApi.js'
import { normalizeSignupMode } from '../lib/signup-mode.js'
// Issue #4588：反馈管理页（渠道 / 系统 / 插件版本筛选与分组）

const G = globalThis

const TOKEN_KEY = 'grape_admin_token'

// ---------- state ----------
const loggedIn = ref(false)
const loginUser = ref('')
const loginPass = ref('')
const loginErr = ref('')
const adminUser = ref('admin')
const view = ref('cfg')

// ---- Narrow-screen sidebar drawer ------------------------------------------
// The admin console is used on phones to revoke workers / inspect alerts. At
// <=900px the sidebar becomes an overlay drawer: off-canvas by default, a
// hamburger opens it, overlay/Esc closes it, and the body scroll is locked
// while it is open (same pattern as the main app shell).
const sidebarOpen = ref(false)
const sidebarNarrow = ref(false)

function closeSidebar() {
  sidebarOpen.value = false
}
function toggleSidebar() {
  if (!sidebarNarrow.value) return
  sidebarOpen.value = !sidebarOpen.value
}
function syncSidebarViewport() {
  sidebarNarrow.value = G.innerWidth <= 900
  if (!sidebarNarrow.value) closeSidebar()
}
function onAdminKeydown(e) {
  if (e.key === 'Escape' && sidebarOpen.value) {
    e.preventDefault()
    closeSidebar()
  }
}
watch(sidebarOpen, (open) => {
  if (G.document && G.document.body) {
    G.document.body.classList.toggle('admv-sb-lock', open && sidebarNarrow.value)
  }
})
function onAdminSessionExpired() {
  // 401 after a failed refresh: drop the stale session and render the login card
  // instead of leaving the previous page in a half-broken state.
  loggedIn.value = false
  loginErr.value = ''
}

onMounted(() => {
  syncSidebarViewport()
  G.addEventListener('keydown', onAdminKeydown)
  G.addEventListener('resize', syncSidebarViewport)
  G.addEventListener('grape:admin-session-expired', onAdminSessionExpired)
})
onUnmounted(() => {
  G.removeEventListener('keydown', onAdminKeydown)
  G.removeEventListener('resize', syncSidebarViewport)
  G.removeEventListener('grape:admin-session-expired', onAdminSessionExpired)
  if (G.document && G.document.body) G.document.body.classList.remove('admv-sb-lock')
})

// ---- Admin resource routes -------------------------------------------------
// The admin console is a standalone document. Global Worker resources and the
// system LLM credential page use real path URLs so refresh / share / deep links
// work; other admin views stay /admin.
const GW_HOME = '/admin/global-workers/providers'
const SYSLLM_PATH = '/admin/system-llm'
function setAdminPath(v) {
  const p = v === 'gworker' ? GW_HOME : v === 'sysllm' ? SYSLLM_PATH : '/admin'
  if (G.location.pathname !== p) G.history.replaceState({}, '', p)
}
function goView(v) {
  closeSidebar()
  const same = view.value === v
  view.value = v
  setAdminPath(v)
  // Already on the Global Workers view (e.g. its overview landing): the page
  // component stays mounted, so tell it to re-apply the new resource URL.
  if (same && v === 'gworker') G.dispatchEvent(new Event('popstate'))
}
function applyAdminRoute() {
  const path = String(G.location.pathname || '').replace(/\/+$/, '') || '/'
  if (path === SYSLLM_PATH) {
    view.value = 'sysllm'
  } else if (path === '/admin/global-workers' || path.startsWith('/admin/global-workers/')) {
    // /admin/global-workers is the overview landing page; its own router keeps
    // the URL and renders the overview instead of silently redirecting to the
    // provider list.
    view.value = 'gworker'
  } else if (path === '/admin') {
    view.value = 'cfg'
  } else {
    view.value = 'cfg'
    G.history.replaceState({}, '', '/admin')
  }
}
watch(view, (v) => {
  if (v === 'gworker') {
    if (!G.location.pathname.startsWith('/admin/global-workers')) G.history.replaceState({}, '', GW_HOME)
  } else if (v === 'sysllm') {
    if (G.location.pathname !== SYSLLM_PATH) G.history.replaceState({}, '', SYSLLM_PATH)
  } else if (G.location.pathname !== '/admin') {
    G.history.replaceState({}, '', '/admin')
  }
  closeSidebar()
})
const lang = ref(initLang())
const openMenuId = ref(null)

const saving = ref(false)
const cfg = reactive({
  // 只放部署级配置：webhook_url + 运行参数。平台/渠道凭据归各自的菜单
  // （登录渠道 → client_id/secret；仓库平台 → bot_username/bot 凭据）。
  webhook_url: '',
  // Issue #470：运行参数（空 = 不改；数值字段由后端校验正整数）
  runtime_task_timeout: '',
  devstage_template_id: '',
  devstage_flavor_id: '',
  devstage_cores: '',
  devstage_memory: '',
  devstage_arch: '',
  devbox_relay_url: '',
  devbox_api_url: '',
})
const cfgP = reactive({}) // presence flags from server (placeholders only, never rendered value)
const users = ref([])
const usersTotal = ref(0)
const userPage = ref(1)
const userSearch = ref('')
const PER_PAGE = 25
const totalPages = computed(() => Math.max(1, Math.ceil(usersTotal.value / PER_PAGE)))
const pagerInfo = computed(() => {
  const s = usersTotal.value === 0 ? 0 : (userPage.value - 1) * PER_PAGE + 1
  const e = Math.min(userPage.value * PER_PAGE, usersTotal.value)
  return s + '-' + e + ' / ' + usersTotal.value
})

const wl = reactive({ type: 'email', value: '', remark: '' })
const allowSignup = ref('0')
const signupWl = ref([])
const signupEffectiveMode = ref(normalizeSignupMode(G.__SIGNUP_MODE__))
const loginWlEnabled = ref('0')
const lw = reactive({ provider: '', username: '', remark: '' })
const loginWl = ref([])
// 渠道目录（GET /admin/whitelist 的 providers）：D109 下真源是 grape_t_oauth_channels，
// 新渠道注册即出现在下拉里——前端不再写死平台集合。
const lwProviders = ref([])

// Issue #4224：forced=服务端受限态（初始/默认口令未改密），弹窗不可跳过
const pwdModal = reactive({ open: false, forced: false, old: '', new_: '', confirm: '' })
const userModal = reactive({ open: false, mode: 'create', user: null })
const um = reactive({ username: '', email: '', password: '', adminPassword: '', nickname: '' })
// 关闭弹窗（成功/取消/点遮罩）都清空管理员确认密码，避免残留在内存里
watch(
  () => userModal.open,
  (open) => {
    if (!open) um.adminPassword = ''
  },
)
const userModalTitle = computed(() =>
  userModal.mode === 'create'
    ? t('users.create_user')
    : userModal.mode === 'reset'
      ? t('users.reset_password')
      : t('users.edit')
)
const userModalBtn = computed(() =>
  userModal.mode === 'create'
    ? t('users.create_btn')
    : userModal.mode === 'reset'
      ? t('users.reset_btn')
      : t('users.edit_btn')
)

// ---------- i18n ----------
function initLang() {
  return (G.localStorage.getItem('grapeLang') || 'zh') === 'en' ? 'en' : 'zh'
}
function t(key, params) {
  // admin.* namespace; tOr pattern: key equality means miss
  const v = G.I18N.t('admin.' + key, params || {})
  return v === 'admin.' + key ? key : v
}
function setLang(l) {
  if (l === lang.value) return
  G.I18N.setLang(l).then(() => {
    lang.value = l
  })
}
function toggleLang() {
  setLang(lang.value === 'zh' ? 'en' : 'zh')
}
function dotCls(s) {
  return { 0: 's-off', 1: 's-on', 2: 's-del', 3: 's-cool' }[s] || 's-del'
}
function statusLabel(s) {
  return t(
    'users.status_' + { 0: 'disabled', 1: 'active', 2: 'deleted', 3: 'cooldown' }[s] || 'deleted'
  )
}

// ---------- toast ----------
function toast(msg, ok) {
  let wrap = document.querySelector('.toast-wrap')
  if (!wrap) {
    wrap = document.createElement('div')
    wrap.className = 'toast-wrap'
    document.body.appendChild(wrap)
  }
  const el = document.createElement('div')
  el.className = 'toast ' + (ok ? 'ok' : 'err')
  el.textContent = msg
  wrap.appendChild(el)
  setTimeout(() => {
    el.remove()
  }, 3500)
}

// ---------- api ----------
function getToken() {
  return G.localStorage.getItem(TOKEN_KEY) || ''
}
function setToken(v) {
  v ? G.localStorage.setItem(TOKEN_KEY, v) : G.localStorage.removeItem(TOKEN_KEY)
}

function errMsg(e) {
  const code = (e && e.error_code) || 'UNKNOWN'
  return t('error.' + code)
}

// 管理台 access token 15 分钟有效；refresh_token 是 7 天滚动 cookie。
// 用户面已有 refresh 逻辑，管理台这里补同样的主动续期 + 401 兜底。
let adminRefreshTimer = null
async function refreshAdminSession() {
  if (!getToken()) return
  // 统一走 refreshAdminToken()（useAdminApi.js）：本页不再自己 fetch /api/admin/refresh，
  // 否则同一条续期链在「401 兜底」与「主动续期」各有一份，失败口径会分叉。
  const token = await refreshAdminToken()
  if (token) setToken(token)
  // 刷新失败不在这里跳登录：下一次 API 401 会走统一登出路径
}
function startAdminRefreshTimer() {
  if (adminRefreshTimer) return
  adminRefreshTimer = setInterval(refreshAdminSession, 10 * 60 * 1000)
}
function stopAdminRefreshTimer() {
  if (adminRefreshTimer) { clearInterval(adminRefreshTimer); adminRefreshTimer = null }
}
startAdminRefreshTimer()
onUnmounted(stopAdminRefreshTimer)

async function api(path, opts) {
  opts = opts || {}
  opts.headers = Object.assign({ 'Content-Type': 'application/json' }, opts.headers || {})
  const tk = getToken()
  if (tk && path.indexOf('/login') < 0) opts.headers['Authorization'] = 'Bearer ' + tk
  if (opts.body && typeof opts.body === 'object') opts.body = JSON.stringify(opts.body)
  // 以 `/api/` 开头视为绝对路径：管理台之外的端点（自带鉴权）不能二次拼 /api/admin 前缀。
  const url = path.startsWith('/api/') ? path : '/api/admin' + path
  try {
    return await jsonFetch(url, opts)
  } catch (err) {
    if (err && err.status === 401 && path.indexOf('/login') < 0) {
      // P1-2: 续期只走 refreshAdminToken() 这一个入口（与 useAdminApi.js 的 401 兜底同源），
      // 失败再回登录态；不再在本页复制一份 /api/admin/refresh 调用。
      const token = await refreshAdminToken()
      if (token) {
        setToken(token)
        opts.headers['Authorization'] = 'Bearer ' + token
        return await jsonFetch(url, opts)
      }
      setToken(null)
      loggedIn.value = false
      loginErr.value = ''
      throw err
    }
    throw err
  }
}

async function jsonFetch(url, opts) {
  const r = await G.fetch(url, opts)
  const data = await r.json()
  if (!r.ok) {
    const e = new Error((data && data.detail && data.detail.message) || 'UNKNOWN')
    e.status = r.status
    // 401（会话过期）/ 403（权限不足）分开兜底：后端没给 error_code 时也要落到对应文案，
    // 不能都塌成「操作失败」，更不能把 401 说成平台 API Key 无效。
    const _fallbackCode = r.status === 401 ? 'SESSION_EXPIRED' : (r.status === 403 ? 'FORBIDDEN' : 'UNKNOWN')
    e.error_code = (data && data.detail && data.detail.error_code) || _fallbackCode
    // Issue #4224：受限管理员调管理接口 → 统一进强制改密弹窗，避免满屏“加载失败”
    if (e.error_code === 'PASSWORD_CHANGE_REQUIRED') { pwdModal.forced = true; pwdModal.open = true }
    // 409 影响面预检要把统计读出来（关闭平台前弹窗展示），否则前端只能干瞪眼
    e.detail = (data && data.detail) || null
    e.payload = data
    throw e
  }
  return data
}

// ---------- login / logout ----------
function doLogin() {
  const u = loginUser.value.trim()
  const p = loginPass.value.trim()
  if (!u || !p) {
    loginErr.value = t('login.enter_credentials')
    return
  }
  loginErr.value = ''
  api('/login', { method: 'POST', body: { username: u, password: p } })
    .then((d) => {
      setToken(d.token)
      adminUser.value = d.user.username
      loggedIn.value = true
      // Issue #4224：服务端在受限态下只签发 pwd_change 作用域 token，弹窗不可跳过
      if (d.pwd_initial) openPwdModal(true)
      applyAdminRoute()
      if (view.value === 'cfg') showCfg()
    })
    .catch((e) => {
      loginErr.value = errMsg(e)
    })
}

function doLogout() {
  api('/logout', { method: 'POST' })
    .catch(() => {})
    .then(() => {
      setToken(null)
      G.location.reload()
    })
}

// ---------- config ----------
function showCfg() {
  view.value = 'cfg'
  setAdminPath('cfg')
  api('/config')
    .then((d) => {
      const c = d.config || {}
      Object.assign(cfgP, { webhook_url_present: c.webhook_url_present })
      cfg.webhook_url = c.webhook_url || ''
      // Issue #470：运行参数（GET 已回显设置值/默认值 + 当前生效值）
      cfg.runtime_task_timeout =
        c.runtime_task_timeout === undefined || c.runtime_task_timeout === null
          ? ''
          : String(c.runtime_task_timeout)
      cfg.devstage_template_id = c.devstage_template_id || ''
      cfg.devstage_flavor_id = c.devstage_flavor_id || ''
      cfg.devstage_cores =
        c.devstage_cores === undefined || c.devstage_cores === null ? '' : String(c.devstage_cores)
      cfg.devstage_memory =
        c.devstage_memory === undefined || c.devstage_memory === null
          ? ''
          : String(c.devstage_memory)
      cfg.devstage_arch = c.devstage_arch || ''
      cfg.devbox_relay_url = c.devbox_relay_url || ''
      cfg.devbox_api_url = c.devbox_api_url || ''
      cfgP.runtime_task_timeout_effective = c.runtime_task_timeout_effective || ''
      cfgP.devbox_api_url_effective = c.devbox_api_url_effective || ''
    })
    .catch((e) => {
      toast(t('config.load_failed') + ': ' + errMsg(e), false)
    })
}

function saveConfig() {
  saving.value = true
  const body = {}
  // 只提交部署级配置；平台/渠道凭据一律不从这里写（各自菜单负责，避免双入口互相覆盖）
  if (cfg.webhook_url.trim()) body.webhook_url = cfg.webhook_url.trim()
  // Issue #470：运行参数——非空才提交（空 = 保持现值）；数值字段转 int
  const _rtTimeout = String(cfg.runtime_task_timeout || '').trim()
  if (_rtTimeout) {
    const n = parseInt(_rtTimeout, 10)
    if (n > 0) body.runtime_task_timeout = n
  }
  ;['devstage_template_id', 'devstage_flavor_id', 'devstage_arch', 'devbox_relay_url', 'devbox_api_url'].forEach(function (k) {
    const v = String(cfg[k] || '').trim()
    if (v) body[k] = v
  })
  ;['devstage_cores', 'devstage_memory'].forEach(function (k) {
    const v = parseInt(String(cfg[k] || '').trim(), 10)
    if (v > 0) body[k] = v
  })
  api('/config', { method: 'PUT', body })
    .then(() => {
      toast(t('config.save_success'), true)
      showCfg()
    })
    .catch((e) => {
      toast(t('config.save_failed') + ': ' + errMsg(e), false)
    })
    .finally(() => {
      saving.value = false
    })
}

// ---------- users ----------
let searchTimer = null
function searchUsersDebounced() {
  if (searchTimer) clearTimeout(searchTimer)
  searchTimer = setTimeout(() => {
    showUsers(1)
  }, 300)
}

// ---------- global credential (admin console) ----------
const gcredName = ref('')
const gcredToken = ref('')
const gcredErr = ref('')
const gcredBusy = ref(false)

const gcredRows = ref([])

function showGcred() {
  view.value = 'gcred'
  gcredToken.value = ''
  gcredErr.value = ''
  loadGcredList()
}

function loadGcredList() {
  api('/runtime-credentials/global')
    .then((d) => { gcredRows.value = (d && d.credentials) || [] })
    .catch((e) => { gcredErr.value = errMsg(e) })
}

function revokeGcred(r) {
  if (!r || !r.id) return
  if (!G.confirm(t('gcred.revoke_confirm', { name: r.name }))) return
  api('/runtime-credentials/global/' + r.id + '/revoke', { method: 'POST' })
    .then(() => {
      toast(t('gcred.revoke_ok', { name: r.name }), true)
      loadGcredList()
    })
    .catch((e) => { gcredErr.value = errMsg(e) })
}

// ---------- llm broker mode (阶段 1 P4) ----------
// 形态的唯一权威是后端单行表（/api/admin/llm-broker），不是 env：
// 这里只负责展示与提交，不在前端缓存任何"当前形态"判断。
const brokerModeOptions = ['off', 'embedded', 'external']
const broker = ref({})
const brokerForm = reactive({ mode: 'embedded', broker_url: '', dataplane_path: '', allowed_endpoints_text: '' })

// 白名单 DB 追加面（spec §C4.5）：一行一条 "METHOD endpoint"；空=只用代码底座。
// 前端只做形态提示，管理面/写方法由后端写入口校验（400 即显错）。
function _endpointsTextToList(txt) {
  return (txt || '').split('\n').map((l) => l.trim()).filter(Boolean)
}
function _endpointsListToText(list) {
  return (list || []).map((it) => (typeof it === 'string' ? it : it.join(' '))).join('\n')
}
const brokerBusy = ref(false)
const brokerErr = ref('')
const brokerProbe = ref(null)
const brokerLoaded = ref(false)

// ---------- 独立中转节点（spec §C2.1：节点凭据管理，2026-12-22） ----------
const brokerTab = ref('mode')
const nodes = ref([])
const nodesBusy = ref(false)
const nodesErr = ref('')
const nodeSecret = ref('')
const nodeSecretNodeId = ref('')
const nodeForm = reactive({ node_id: '', group_label: '', note: '', fp_sha256: '', fp_exempt: false })
const fpEditId = ref('')
const fpEditValue = ref('')
// 生效状态卡的完整入口 = 已保存 origin + 已保存前缀（与签票链同源；不吃表单草稿——
// 配置页保存后生效，状态卡只反映已落库的事实）
// 生效状态卡的入口行（三态按已保存 mode）：
// external → 已保存 origin+前缀（完整 URL）；embedded → 「每任务派生」的示意模式
// （入口=任务自身 server_url + /api/llm-proxy/，非全局值，写不了具体 URL）；
// off → 不转发。
const savedFullEntry = computed(() => {
  const b = broker.value || {}
  const m = b.mode
  if (m === 'off') return t('broker.entry_off')
  if (m === 'embedded') return t('broker.entry_embedded')
  const origin = (b.broker_url || '').trim()
  if (!origin) return ''
  const p = (b.dataplane_path || '').trim()
  return origin.replace(/\/+$/, '') + (p || '/llm-gw')
})

const brokerDirty = computed(() => {
  if (!brokerLoaded.value) return false
  const cur = broker.value || {}
  const modeChanged = brokerForm.mode !== (cur.mode || '')
  const urlChanged =
    brokerForm.mode === 'external' &&
    brokerForm.broker_url.trim() !== (cur.broker_url || '')
  const pathChanged =
    brokerForm.mode === 'external' &&
    brokerForm.dataplane_path.trim() !== (cur.dataplane_path || '')
  return modeChanged || urlChanged || pathChanged
})

const nodesReady = computed(() =>
  Number((broker.value || {}).node_readiness?.ready || 0) > 0
)

// 白名单独立页签（生效于 embedded/external 两种中转形态；off 直连不经过中转）
const epDirty = computed(() => {
  if (!brokerLoaded.value) return false
  const cur = broker.value || {}
  let curEpText = ''
  try {
    curEpText = _endpointsListToText(JSON.parse(cur.allowed_endpoints || '[]'))
  } catch { curEpText = '' }
  return (
    _endpointsTextToList(brokerForm.allowed_endpoints_text).join('\n') !==
    _endpointsTextToList(curEpText).join('\n')
  )
})
// 本块讲的是"这台机器上那个进程"，与形态无关；用状态标签回答"现在有没有在用"

function showBroker() {
  view.value = 'broker'
  brokerProbe.value = null
  brokerErr.value = ''
  brokerTab.value = 'mode'
  nodeSecret.value = ''
  nodeSecretNodeId.value = ''
  fpEditId.value = ''
  fpEditValue.value = ''
  nodesErr.value = ''
  loadBroker()
}

// 探测结果只属于它被点击时那一刻的配置视图：切换形态（off/embedded 下探测
// 无意义）或重新载入配置时，旧结果清掉，不留过期/不相关的红绿提示
watch(() => brokerForm.mode, () => { brokerProbe.value = null })

function loadBroker() {
  brokerProbe.value = null
  brokerErr.value = ''
  api('/llm-broker')
    .then((d) => {
      broker.value = d || {}
      brokerForm.mode = d.mode || 'embedded'
      brokerForm.broker_url = d.broker_url || ''
      brokerForm.dataplane_path = d.dataplane_path || ''
      try {
        const ae = JSON.parse(d.allowed_endpoints || '[]')
        brokerForm.allowed_endpoints_text = _endpointsListToText(ae)
      } catch { brokerForm.allowed_endpoints_text = '' }
      brokerLoaded.value = true
    })
    .catch((e) => {
      brokerLoaded.value = false
      brokerErr.value = errMsg(e)
    })
}

function saveBroker() {
  if (brokerBusy.value) return
  const mode = brokerForm.mode
  const url = brokerForm.broker_url.trim()
  // 客户端只做"明显不合法"的拦截；真正校验仍在后端（唯一权威）
  if (mode === 'external' && !/^https?:\/\//.test(url)) {
    brokerErr.value = t('broker.err_url')
    return
  }
  // 路径校验前移到置位之前：置位后再早退不会经过 .finally 复位，
  // 保存/探测/重载按钮会永久 disabled。
  const path = brokerForm.dataplane_path.trim()
  if (mode === 'external' && path && !/^\/[A-Za-z0-9-]{1,32}$/.test(path)) {
    brokerErr.value = t('broker.err_path')
    return
  }
  brokerBusy.value = true
  brokerErr.value = ''
  api('/llm-broker', {
    method: 'PUT',
    body: {
      mode,
      // 非 external 传当前表单值（而非空串）——库保留 origin：从 external 切到
      // embedded/off 再切回来时，origin 还在表单里，保存不用重填（后端对
      // 非 external 的 broker_url 只规整存储不校验必填，空值才清空）
      broker_url: mode === 'external' ? url : (brokerForm.broker_url.trim() || ''),
      dataplane_path: mode === 'external' ? path : '',
      // 白名单追加面（spec §C4.5）：一行一条 "METHOD endpoint"；空串=清空回代码底座
      allowed_endpoints: JSON.stringify(_endpointsTextToList(brokerForm.allowed_endpoints_text)),
    },
  })
    .then((d) => {
      const s = (d && d.settings) || {}
      broker.value = Object.assign({}, broker.value, s)
      brokerForm.mode = s.mode || mode
      brokerForm.broker_url = s.broker_url || ''
      brokerForm.dataplane_path = s.dataplane_path || ''
      try {
        const ae = JSON.parse(s.allowed_endpoints || '[]')
        brokerForm.allowed_endpoints_text = _endpointsListToText(ae)
      } catch { brokerForm.allowed_endpoints_text = '' }
      toast(t('broker.save_ok'), true)
      loadBroker()
    })
    .catch((e) => {
      brokerErr.value = errMsg(e)
    })
    .finally(() => {
      brokerBusy.value = false
    })
}

function saveEndpoints() {
  if (brokerBusy.value || !epDirty.value) return
  brokerBusy.value = true
  brokerErr.value = ''
  // 只保存白名单：形态/URL/前缀取已保存值，避免把形态页未保存的草稿顺带落库
  const cur = broker.value || {}
  api('/llm-broker', {
    method: 'PUT',
    body: {
      mode: cur.mode || brokerForm.mode,
      broker_url: cur.broker_url || '',
      dataplane_path: cur.dataplane_path || '',
      allowed_endpoints: JSON.stringify(_endpointsTextToList(brokerForm.allowed_endpoints_text)),
    },
  })
    .then((d) => {
      const s = (d && d.settings) || {}
      broker.value = Object.assign({}, broker.value, s)
      try {
        const ae = JSON.parse(s.allowed_endpoints || '[]')
        brokerForm.allowed_endpoints_text = _endpointsListToText(ae)
      } catch { brokerForm.allowed_endpoints_text = '' }
      toast(t('broker.save_ok'), true)
      loadBroker()
    })
    .catch((e) => {
      brokerErr.value = errMsg(e)
    })
    .finally(() => {
      brokerBusy.value = false
    })
}

function probeBroker() {
  if (brokerBusy.value) return
  brokerBusy.value = true
  brokerErr.value = ''
  brokerProbe.value = null
  // 探表单草稿（未保存的新配置）——先验通再保存，避免坏配置落生效行
  const draft = brokerForm.mode === 'external'
    ? { broker_url: brokerForm.broker_url.trim(), dataplane_path: brokerForm.dataplane_path.trim() }
    : {}
  api('/llm-broker/probe', { method: 'POST', body: draft })
    .then((d) => {
      brokerProbe.value = d || {}
    })
    .catch((e) => {
      brokerErr.value = errMsg(e)
    })
    .finally(() => {
      brokerBusy.value = false
    })
}

function switchBrokerTab(tab) {
  brokerTab.value = tab
  brokerErr.value = ''
  brokerProbe.value = null
  if (tab === 'nodes') loadNodes()
}

function loadNodes() {
  nodesErr.value = ''
  api('/llm-broker/nodes')
    .then((d) => {
      nodes.value = (d && d.nodes) || []
    })
    .catch((e) => {
      nodesErr.value = errMsg(e)
    })
}

function createNode() {
  if (nodesBusy.value) return
  const node_id = nodeForm.node_id.trim()
  const fp = nodeForm.fp_sha256.trim()
  if (node_id.length < 2) {
    nodesErr.value = t('broker.node_err_id')
    return
  }
  nodesBusy.value = true
  nodesErr.value = ''
  api('/llm-broker/nodes', {
    method: 'POST',
    body: {
      node_id,
      group_label: nodeForm.group_label.trim(),
      fp_sha256: fp,
      fp_exempt: !!nodeForm.fp_exempt,
      note: nodeForm.note.trim(),
    },
  })
    .then((d) => {
      nodeSecret.value = (d && d.secret) || ''
      nodeSecretNodeId.value = (d && d.node_id) || node_id
      nodeForm.node_id = ''
      nodeForm.group_label = ''
      nodeForm.note = ''
      nodeForm.fp_sha256 = ''
      nodeForm.fp_exempt = false
      toast(t('broker.node_create_ok'), true)
      loadNodes()
    })
    .catch((e) => {
      nodesErr.value = errMsg(e)
    })
    .finally(() => {
      nodesBusy.value = false
    })
}

function nodeAction(n, action, okKey) {
  if (nodesBusy.value) return
  nodesBusy.value = true
  nodesErr.value = ''
  api(`/llm-broker/nodes/${encodeURIComponent(n.node_id)}/${action}`, {
    method: 'POST',
    body: {},
  })
    .then(() => {
      toast(t(okKey), true)
      loadNodes()
    })
    .catch((e) => {
      nodesErr.value = errMsg(e)
    })
    .finally(() => {
      nodesBusy.value = false
    })
}

function rotateNode(n) {
  if (nodesBusy.value) return
  if (!window.confirm(t('broker.node_rotate_confirm').replace('{id}', n.node_id))) return
  nodesBusy.value = true
  nodesErr.value = ''
  api(`/llm-broker/nodes/${encodeURIComponent(n.node_id)}/rotate`, {
    method: 'POST',
    body: {},
  })
    .then((d) => {
      nodeSecret.value = (d && d.secret) || ''
      nodeSecretNodeId.value = n.node_id
      toast(t('broker.node_rotate_ok'), true)
      loadNodes()
    })
    .catch((e) => {
      nodesErr.value = errMsg(e)
    })
    .finally(() => {
      nodesBusy.value = false
    })
}

function revokeNode(n) {
  if (nodesBusy.value) return
  if (!window.confirm(t('broker.node_revoke_confirm').replace('{id}', n.node_id))) return
  nodeAction(n, 'revoke', 'broker.node_revoke_ok')
}

function enableNode(n) {
  nodeAction(n, 'enable', 'broker.node_enable_ok')
}

function markFpExempt(n) {
  if (nodesBusy.value || n.fp_exempt) return
  if (!window.confirm(t('broker.node_fp_exempt_confirm').replace('{id}', n.node_id))) return
  nodeAction(n, 'fp-exempt', 'broker.node_fp_exempt_ok')
}

function startFpEdit(n) {
  fpEditId.value = n.node_id
  fpEditValue.value = ''
  nodesErr.value = ''
}

function cancelFpEdit() {
  fpEditId.value = ''
  fpEditValue.value = ''
}

function bindFingerprint(n) {
  if (nodesBusy.value) return
  const fp = fpEditValue.value.trim()
  if (fp.length < 16) {
    nodesErr.value = t('broker.node_err_fp')
    return
  }
  nodesBusy.value = true
  nodesErr.value = ''
  api(`/llm-broker/nodes/${encodeURIComponent(n.node_id)}/bind-fingerprint`, {
    method: 'POST',
    body: { fp_sha256: fp },
  })
    .then(() => {
      toast(t('broker.node_bind_ok_toast'), true)
      cancelFpEdit()
      loadNodes()
    })
    .catch((e) => {
      nodesErr.value = errMsg(e)
    })
    .finally(() => {
      nodesBusy.value = false
    })
}

function adoptFingerprint(n) {
  if (nodesBusy.value) return
  const fp = (n.pending_fp_sha256 || '').trim()
  if (!fp) return
  nodesBusy.value = true
  nodesErr.value = ''
  api(`/llm-broker/nodes/${encodeURIComponent(n.node_id)}/bind-fingerprint`, {
    method: 'POST',
    body: { fp_sha256: fp },
  })
    .then(() => {
      toast(t('broker.node_adopt_ok'), true)
      loadNodes()
    })
    .catch((e) => {
      nodesErr.value = errMsg(e)
    })
    .finally(() => {
      nodesBusy.value = false
    })
}

function copyNodeSecret() {
  if (!nodeSecret.value) return
  copyWithFallback(nodeSecret.value, t('broker.node_copied'), t('broker.node_copy_fail'))
}

function issueGcred() {
  const name = gcredName.value.trim()
  if (!name || gcredBusy.value) return
  gcredBusy.value = true
  gcredErr.value = ''
  gcredToken.value = ''
  api('/runtime-credentials/global', { method: 'POST', body: { name } })
    .then((d) => {
      gcredToken.value = d.token || ''
      gcredName.value = ''
      toast(t('gcred.issue_ok'), true)
    })
    .catch((e) => {
      gcredErr.value = errMsg(e)
    })
    .finally(() => { gcredBusy.value = false })
}

// ---------- install hosts (machine pool, phase-2 12-05) ----------
const ihName = ref('')
const ihMax = ref(10)
const ihBusy = ref(false)
const ihErr = ref('')
const ihResult = ref(null)
const ihRows = ref([])

function showInstallHosts() {
  view.value = 'ih'
  ihResult.value = null
  ihErr.value = ''
  loadInstallHosts()
}

function loadInstallHosts() {
  api('/install-hosts')
    .then((d) => { ihRows.value = (d && d.hosts) || [] })
    .catch((e) => { ihErr.value = errMsg(e) })
}

function addInstallHost() {
  if (ihBusy.value) return
  ihBusy.value = true
  ihErr.value = ''
  ihResult.value = null
  api('/install-hosts', {
    method: 'POST',
    body: { name: ihName.value.trim(), max_instances: ihMax.value || 10 },
  })
    .then((d) => {
      ihResult.value = d || {}
      ihName.value = ''
      toast(t('ih.add_ok'), true)
      loadInstallHosts()
    })
    .catch((e) => { ihErr.value = errMsg(e) })
    .finally(() => { ihBusy.value = false })
}

function toggleInstallHost(r) {
  api('/install-hosts/' + r.id, { method: 'PUT', body: { enabled: r.enabled ? 0 : 1 } })
    .then(() => {
      toast(t(r.enabled ? 'ih.disabled_ok' : 'ih.enabled_ok', { name: r.name }), true)
      loadInstallHosts()
    })
    .catch((e) => { ihErr.value = errMsg(e) })
}

function revokeInstallHost(r) {
  if (!r || !r.id) return
  if (!G.confirm(t('ih.revoke_confirm', { name: r.name }))) return
  api('/install-hosts/' + r.id, { method: 'DELETE' })
    .then(() => {
      toast(t('ih.revoke_ok', { name: r.name }), true)
      loadInstallHosts()
    })
    .catch((e) => { ihErr.value = errMsg(e) })
}

// 复制：clipboard API 失败（非安全上下文/无焦点）→ textarea execCommand 回退
// （RuntimesView copyText 同款；admin 台裸 clipboard 只会回「手动复制」提示）
function copyWithFallback(txt, okMsg, failMsg) {
  const done = () => toast(okMsg, true)
  const fail = () => {
    // execCommand 兜底也失败才算真失败
    const ta = document.createElement('textarea')
    ta.value = txt
    document.body.appendChild(ta)
    ta.select()
    let ok = false
    try { ok = document.execCommand('copy') } catch (e) { ok = false }
    document.body.removeChild(ta)
    ok ? done() : toast(failMsg, false)
  }
  try {
    G.navigator.clipboard.writeText(txt).then(done, fail)
  } catch (e) {
    fail()
  }
}

function copyIhCommand() {
  const cmd = ihResult.value && (ihResult.value.bootstrap_command || ihResult.value.token)
  if (!cmd) return
  copyWithFallback(cmd, t('ih.copied'), t('ih.copy_fail'))
}

function copyGcredToken() {
  if (!gcredToken.value) return
  copyWithFallback(gcredToken.value, t('gcred.copied'), t('gcred.copy_fail'))
}

function showUsers(page) {
  userPage.value = page || 1
  view.value = 'users'
  openMenuId.value = null
  const q = userSearch.value || ''
  api('/users?page=' + userPage.value + '&per_page=' + PER_PAGE + '&q=' + encodeURIComponent(q))
    .then((d) => {
      users.value = d.users || []
      usersTotal.value = d.total
    })
    .catch((e) => {
      toast(t('users.load_failed') + ': ' + errMsg(e), false)
    })
}

function onRowClick(u, e) {
  if (!e.target.closest('.row-actions')) openUserModal('edit', u)
}
function toggleRowMenu(uid) {
  openMenuId.value = openMenuId.value === uid ? null : uid
}
function disableUser(u) {
  if (!G.confirm(t('users.disable_confirm'))) return
  api('/users/' + u.id + '/disable', { method: 'POST', body: { reason: 'admin_disabled' } })
    .then(() => {
      toast(t('users.disabled'), true)
      showUsers(userPage.value)
    })
    .catch((e) => {
      toast(t('users.disable_failed') + ': ' + errMsg(e), false)
    })
}
function restoreUser(u) {
  api('/users/' + u.id + '/restore', { method: 'POST' })
    .then(() => {
      toast(t('users.restored'), true)
      showUsers(userPage.value)
    })
    .catch((e) => {
      toast(t('users.restore_failed') + ': ' + errMsg(e), false)
    })
}

function openUserModal(mode, user) {
  userModal.mode = mode
  userModal.user = user || null
  um.username = ''
  um.email = (user && user.email) || ''
  um.password = ''
  um.nickname = (user && user.nickname) || ''
  userModal.open = true
  openMenuId.value = null
}

function submitUserModal() {
  if (userModal.mode === 'create') {
    const username = um.username.trim()
    const password = um.password.trim()
    if (!username) {
      toast(t('users.username_required'), false)
      return
    }
    if (isPwdTooShort(password)) {
      toast(t('users.password_required'), false)
      return
    }
    api('/users', {
      method: 'POST',
      body: { username, password, email: um.email.trim(), nickname: um.nickname.trim() },
    })
      .then(() => {
        toast(t('users.user_created'), true)
        userModal.open = false
        showUsers(1)
      })
      .catch((e) => {
        toast(t('users.user_create_failed') + ': ' + errMsg(e), false)
      })
  } else if (userModal.mode === 'reset') {
    const password = um.password.trim()
    if (isPwdTooShort(password)) {
      toast(t('users.password_required'), false)
      return
    }
    if (!um.adminPassword.trim()) {
      toast(t('users.admin_password_required'), false)
      return
    }
    api('/users/' + userModal.user.id + '/reset-password', {
      method: 'POST',
      body: { password, admin_password: um.adminPassword },
    })
      .then(() => {
        toast(t('users.password_reset'), true)
        um.adminPassword = ''
        userModal.open = false
      })
      .catch((e) => {
        toast(t('users.password_reset_failed') + ': ' + errMsg(e), false)
      })
  } else {
    api('/users/' + userModal.user.id, {
      method: 'PUT',
      body: { email: um.email.trim(), nickname: um.nickname.trim() },
    })
      .then(() => {
        toast(t('users.user_updated'), true)
        userModal.open = false
        showUsers(userPage.value)
      })
      .catch((e) => {
        toast(t('users.user_update_failed') + ': ' + errMsg(e), false)
      })
  }
}

// ---------- change password ----------
function openPwdModal(forced) {
  pwdModal.forced = !!forced
  pwdModal.open = true
}
function changePwd() {
  const o = pwdModal.old
  const newP = pwdModal.new_
  const c = pwdModal.confirm
  if (!o || !newP) {
    toast(t('pwd_modal.empty_fields'), false)
    return
  }
  if (isPwdTooShort(newP)) {
    toast(t('pwd_modal.too_short'), false)
    return
  }
  // P12b：弱口令预检（pwd-blocklist.js 提供 window.isWeakPassword），避免前端全绿后端 400
  if (typeof window !== 'undefined' && window.isWeakPassword && window.isWeakPassword(newP)) {
    toast(t('pwd_modal.too_common'), false)
    return
  }
  if (newP !== c) {
    toast(t('pwd_modal.mismatch'), false)
    return
  }
  api('/change-password', { method: 'POST', body: { old_password: o, new_password: newP } })
    .then(() => {
      toast(t('pwd_modal.changed'), true)
      setToken(null)
      pwdModal.forced = false
      pwdModal.open = false
      loggedIn.value = false
      loginPass.value = ''
      loginErr.value = ''
    })
    .catch((e) => {
      toast(errMsg(e), false)
    })
}

// ---------- whitelists ----------
function showWhitelist() {
  view.value = 'wl'
  loadWhitelist()
  loadAllowSignup()
}

// 登录白名单是独立页面（渠道维度）；注册白名单是邮箱/域名维度，两者语义不同不混排
function showLoginWhitelist() {
  view.value = 'lwl'
  loadLoginWhitelist()
}

function loadWhitelist() {
  api('/signup-whitelist')
    .then((d) => {
      signupWl.value = d.whitelist || []
      if (d.signup_mode) signupEffectiveMode.value = d.signup_mode
    })
    .catch((e) => {
      toast(t('whitelist.load_failed') + ': ' + errMsg(e), false)
    })
}
function addWhitelist() {
  if (!wl.value.trim()) {
    toast(t('whitelist.enter_value'), false)
    return
  }
  api('/signup-whitelist', {
    method: 'POST',
    body: { type: wl.type, value: wl.value.trim(), remark: wl.remark.trim() },
  })
    .then(() => {
      toast(t('whitelist.added'), true)
      wl.value = ''
      wl.remark = ''
      loadWhitelist()
    })
    .catch((e) => {
      toast(t('whitelist.add_failed') + ': ' + errMsg(e), false)
    })
}
function deleteWhitelist(w) {
  api('/signup-whitelist/' + w.id, { method: 'DELETE' })
    .then(() => {
      toast(t('whitelist.deleted'), true)
      loadWhitelist()
    })
    .catch((e) => {
      toast(t('whitelist.delete_failed') + ': ' + errMsg(e), false)
    })
}
function loadAllowSignup() {
  api('/config')
    .then((d) => {
      allowSignup.value = ((d.config || {}).allow_signup || '0') === '1' ? '1' : '0'
      if (d.signup_mode) signupEffectiveMode.value = d.signup_mode
    })
    .catch(() => {})
}
function saveAllowSignup() {
  api('/allow-signup', { method: 'PUT', body: { enabled: allowSignup.value === '1' } })
    .then(() => {
      toast(t('whitelist.updated'), true)
      loadAllowSignup()
    })
    .catch((e) => {
      toast(t('whitelist.update_failed') + ': ' + errMsg(e), false)
    })
}
function loadLoginWhitelist() {
  api('/whitelist')
    .then((d) => {
      loginWl.value = d.whitelist || []
      loginWlEnabled.value = d && d.enabled ? '1' : '0'
      lwProviders.value = d.providers || []
      // 默认选中第一个在册渠道；当前选中项已不在目录里（渠道下线）也要纠正，
      // 否则点"添加"必然 400 OAUTH_CHANNEL_NOT_CONFIGURED。
      const keys = lwProviders.value.map((p) => p.provider)
      if (!keys.includes(lw.provider)) lw.provider = keys[0] || ''
    })
    .catch((e) => {
      toast(t('login_whitelist.load_failed') + ': ' + errMsg(e), false)
    })
}
// provider key → 展示名（卡 name）；目录里没有就用 key 本身（存量列式条目的平台可能已下线）
// 渠道显示名：优先 i18n 专有名词（华为云 / Huawei Cloud），其次渠道目录里的 name，
// 最后回退 provider key。中文库里存的 name 是中文，英文界面直接用它会漏出中文。
function providerLabel(key) {
  const loc = t('provider_name.' + key, '')
  if (loc) return loc
  const hit = lwProviders.value.find((p) => p.provider === key)
  return (hit && hit.name) || key || '-'
}
function addLoginWhitelist() {
  if (!lw.provider) {
    toast(t('login_whitelist.no_providers'), false)
    return
  }
  if (!lw.username.trim()) {
    toast(t('login_whitelist.username_required'), false)
    return
  }
  api('/whitelist', {
    method: 'POST',
    body: { provider: lw.provider, username: lw.username.trim(), remark: lw.remark.trim() },
  })
    .then(() => {
      toast(t('login_whitelist.added'), true)
      lw.username = ''
      lw.remark = ''
      loadLoginWhitelist()
    })
    .catch((e) => {
      toast(t('login_whitelist.add_failed') + ': ' + errMsg(e), false)
    })
}
function deleteLoginWhitelist(w) {
  // 老列式行按 provider 定向清列（一人多平台老行互不误伤，与后端 S11 口径一致）；
  // 新模式行带 provider 也无副作用（按 (id, provider) 删）。
  const q = w.provider ? '?provider=' + encodeURIComponent(w.provider) : ''
  api('/whitelist/' + w.id + q, { method: 'DELETE' })
    .then(() => {
      toast(t('login_whitelist.deleted'), true)
      loadLoginWhitelist()
    })
    .catch((e) => {
      toast(t('login_whitelist.delete_failed') + ': ' + errMsg(e), false)
    })
}
function toggleLoginWhitelist() {
  api('/whitelist/toggle', { method: 'PUT', body: { enabled: loginWlEnabled.value === '1' } })
    .then(() => {
      toast(t('login_whitelist.toggle_updated'), true)
    })
    .catch((e) => {
      toast(t('login_whitelist.toggle_failed') + ': ' + errMsg(e), false)
    })
}

// ---------- init ----------
// already-logged-in path (legacy init(): showApp + showCfg)
if (getToken()) {
  api('/config')
    .then(() => {
      loggedIn.value = true
      // Issue #4224：已登录重载时先问 /status——仍是初始/默认口令就直接进强制改密弹窗，
      // 否则首屏一串 403 会先刷成“加载失败” toast（原 admin.js init 同款处理）。
      return api('/status')
        .then((s) => {
          if (s && s.pwd_initial) { openPwdModal(true); return false }
          return true
        })
        .catch(() => true)
    })
    .then((go) => {
      if (go === false) return
      applyAdminRoute()
      if (view.value === 'cfg') showCfg()
    })
    .catch(() => {})
}
</script>

<style>
/* migrated from admin.html inline styles (unscoped: page is standalone, admin.css tokens live in tokens.css) */
/* ── Auth 区（登录 / 二次校验）= 固定深色场景 ─────────────────────────
   判定（2026-11-11）：apple-design-suite 的 scene 例外——登录页自带深色地面
   （linear-gradient(180deg,#1d1d1f,#000)）+ 玻璃卡，两主题下都保持深色，不跟随
   主题翻转。所以这里的 --auth-* 是「场景局部 token」，不是主题 token：
   --auth-text/#f5f5f7、--auth-text-secondary/#86868b 是深色地面上的固定前景。
   新增 auth 样式时继续用这套，别改成 var(--t)/var(--t3)。 */
.admv-root {
  min-height: 100vh;
}
/* 登录面板是「固定深色场景」：把 auth 局部 token 钉死，不跟主题翻。
   admin.html 里的 :root 映射写成 var(--t)/var(--glass)，浅色档会把登录框变成
   白底深字（肉眼还行但跟深色地面冲突）。 */
.admv-login {
  --auth-text: #f5f5f7;
  --auth-text-secondary: rgba(235, 235, 245, 0.62);
  --auth-bg-surface: rgba(255, 255, 255, 0.06);
  --auth-border: rgba(255, 255, 255, 0.12);
  --auth-accent: var(--a);
  --auth-accent-hover: var(--ah);
  --auth-error: var(--r);
}
/* 可视觉隐藏但保留无障碍语义的 label（屏幕阅读器可读） */
.admv-login .visually-hidden {
  position: absolute;
  width: 1px;
  height: 1px;
  padding: 0;
  margin: -1px;
  overflow: hidden;
  clip: rect(0, 0, 0, 0);
  white-space: nowrap;
  border: 0;
}
/* 登录面板（固定深色场景）的输入框 */
.admv-login .ipt {
  width: 100%;
  padding: 12px 14px;
  border-radius: 12px;
  border: 1px solid var(--auth-border, rgba(255, 255, 255, 0.1));
  background: var(--auth-bg-surface, rgba(255, 255, 255, 0.05));
  color: var(--auth-text, #f5f5f7);
  font-size: 15px;
  outline: none;
  margin-bottom: 12px;
  transition:
    border-color 0.2s,
    box-shadow 0.2s;
}
.admv-login .ipt::placeholder {
  color: var(--auth-text-secondary, #86868b);
}
.admv-login .ipt:focus {
  border-color: var(--auth-accent, #0071e3);
}
/* 控制台内的输入框/下拉（白名单/弹窗/搜索）：跟随主题的紧凑尺寸。
   之前这里被 .admv-root .ipt（登录场景样式）通吃 → 15px 字号 + 半透明底，
   在 flex 行里又被三个 200px 标签挤成 30px 宽。 */
.ipt {
  width: 100%;
  flex: 1 1 200px;
  min-width: 0;
  padding: 9px 12px;
  border-radius: 10px;
  border: 1px solid var(--b, #e3e6ee);
  background: var(--c, #fff);
  color: var(--t, #101724);
  font-size: 13px;
  outline: none;
  transition:
    border-color 0.18s,
    box-shadow 0.18s;
}
.ipt::placeholder {
  color: var(--t3, #8d97a8);
}
.ipt:focus {
  border-color: var(--a, #3168e0);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--a, #3168e0) 14%, transparent);
}
.admv-root .lback {
  margin-top: 18px;
  font-size: 13px;
  color: var(--auth-text-secondary, #86868b);
}
.admv-root .lback a {
  color: var(--auth-text-secondary, #86868b);
  text-decoration: none;
}

/* Login */
.admv-login {
  position: fixed;
  inset: 0;
  z-index: 200;
  background: linear-gradient(180deg, #1d1d1f 0%, #000000 100%);
  display: flex;
  align-items: center;
  justify-content: center;
  overflow-y: auto;
  padding: 40px 20px;
}
.admv-login .lbox {
  width: 400px;
  max-width: 100%;
  text-align: center;
}
.lbox .logo {
  display: inline-block;
  width: 80px;
  height: 80px;
  border-radius: 20px;
  margin-bottom: 20px;
  object-fit: cover;
}
.lbox h1 {
  color: var(--auth-text, #f5f5f7);
  font-size: 24px;
  font-weight: 600;
  letter-spacing: -0.02em;
  margin-bottom: 4px;
}
.lbox .sub {
  color: var(--auth-text-secondary, #86868b);
  font-size: 14px;
  font-weight: 400;
  margin-bottom: 28px;
}
.lbtn {
  width: 100%;
  padding: 14px;
  border-radius: 10px;
  border: none;
  background: var(--auth-accent, #0071e3);
  color: var(--on-accent);
  font-size: 15px;
  font-weight: 500;
  cursor: pointer;
  transition: all 0.3s cubic-bezier(0.25, 0.1, 0.25, 1);
  margin-bottom: 16px;
  min-height: 44px;
}
.lbtn:hover {
  background: var(--ah, #0077ed);
}
.err {
  color: var(--auth-error, #ff3b30);
  font-size: 13px;
  margin-top: 10px;
  min-height: 18px;
}
.lang-switch {
  position: fixed;
  bottom: 16px;
  right: 16px;
  padding: 6px 14px;
  border-radius: 980px;
  background: rgba(255, 255, 255, 0.08);
  backdrop-filter: blur(10px);
  -webkit-backdrop-filter: blur(10px);
  font-size: 12px;
  font-weight: 500;
  color: var(--auth-text-secondary, #86868b);
  cursor: pointer;
  transition: all 0.2s ease;
  z-index: 210;
  user-select: none;
  border: 1px solid rgba(255, 255, 255, 0.06);
}
.lang-switch:hover {
  background: rgba(255, 255, 255, 0.12);
  color: var(--auth-text, #f5f5f7);
}
.lang-toggle {
  display: flex;
  align-items: center;
  gap: 2px;
  padding: 2px;
  border-radius: 999px;
  border: 1px solid rgba(255, 255, 255, 0.08);
  background: rgba(255, 255, 255, 0.04);
}
.lang-btn {
  padding: 3px 10px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 500;
  border: none;
  cursor: pointer;
  background: none;
  color: rgba(255, 255, 255, 0.4);
  transition: all 0.2s;
}
.lang-btn:hover {
  color: rgba(255, 255, 255, 0.7);
}
.lang-btn.active {
  background: var(--a, #3168e0);
  color: var(--on-accent);
}

/* Main frame */
.admv-main {
  display: flex;
  min-height: 100vh;
}
/* 汉堡按钮只在 ≤900px 出现；桌面端保持原固定侧栏（不改变现有布局）。 */
.sb-toggle {
  display: none;
  align-items: center;
  justify-content: center;
  width: 34px;
  height: 34px;
  flex: 0 0 34px;
  padding: 0;
  border: 1px solid transparent;
  border-radius: 9px;
  background: transparent;
  color: var(--t2, #5b667b);
  cursor: pointer;
  transition:
    background 0.18s,
    color 0.18s,
    border-color 0.18s;
}
.sb-toggle:hover {
  background: var(--bg, #f5f6f8);
  border-color: var(--b, #e3e6ee);
  color: var(--t, #101724);
}
.sb-toggle.on {
  color: var(--a, #3168e0);
  background: color-mix(in srgb, var(--a, #3168e0) 10%, transparent);
}
.sb-ov {
  display: none;
}
.sb {
  width: 232px;
  background: #0c1222;
  color: var(--on-accent);
  display: flex;
  flex-direction: column;
  flex-shrink: 0;
  position: sticky;
  top: 0;
  height: 100vh;
}
.sb-h {
  padding: 18px;
  border-bottom: 1px solid rgba(255, 255, 255, 0.06);
}
.sb-h .logo-s {
  display: flex;
  align-items: center;
  gap: 9px;
}
.sb-h .logo-s .sq {
  width: 26px;
  height: 26px;
  border-radius: 7px;
  object-fit: cover;
}
.sb-h h1 {
  font-size: 15px;
  font-weight: 700;
}
.sb-h .tagline {
  font-size: 10px;
  color: var(--t3, #8d97a8);
  text-transform: uppercase;
  letter-spacing: 0.8px;
}
.sb-nav {
  flex: 1;
  padding: 10px;
  overflow-y: auto;
}
.sb-nav a {
  display: flex;
  align-items: center;
  gap: 9px;
  padding: 7px 10px;
  border-radius: 7px;
  color: #c2cad6;
  text-decoration: none;
  font-size: 13px;
  cursor: pointer;
  margin-bottom: 2px;
}
.sb-nav a:hover {
  background: #161e30;
  color: var(--on-accent);
}
.sb-nav a.act {
  background: var(--a, #3168e0);
  color: var(--on-accent);
  font-weight: 500;
}
.sb-nav .grp {
  font-size: 10px;
  text-transform: uppercase;
  letter-spacing: 1.1px;
  color: var(--t3, #8d97a8);
  padding: 14px 10px 5px;
  font-weight: 600;
}
.sb-nav a .ic {
  width: 18px;
  text-align: center;
}
.sb-nav a .ic .gw-ic{width:16px;height:16px;margin:0;fill:none;stroke:currentColor;stroke-width:1.7;stroke-linecap:round;stroke-linejoin:round}
.search-wrap .search-ic .gw-ic,.empty-state .empty-ic .gw-ic{width:16px;height:16px;margin:0}
.sb-ft {
  padding: 14px;
  border-top: 1px solid rgba(255, 255, 255, 0.06);
  font-size: 12px;
  color: #c2cad6;
}
.sb-ft .ft-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.sb-ft .ft-user {
  display: flex;
  align-items: center;
  gap: 6px;
  color: #c2cad6;
}
.sb-ft .ft-user .badge {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20px;
  height: 20px;
  border-radius: 5px;
  background: rgba(255, 255, 255, 0.1);
  font-size: 10px;
  font-weight: 600;
  color: var(--on-accent);
}
.sb-ft .out {
  color: #ff6b6b;
  cursor: pointer;
  display: block;
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid rgba(255, 255, 255, 0.04);
}

.mn {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.tb {
  background: var(--c, #fff);
  border-bottom: 1px solid var(--b, #e3e6ee);
  padding: 0 clamp(24px, 3vw, 40px);
  height: 56px;
  display: flex;
  align-items: center;
  gap: 10px;
}
.tb .bc {
  font-size: 13px;
  color: var(--t2, #5b667b);
}
.tb .bc b {
  color: var(--t, #101724);
  font-weight: 600;
}
.tb .cnt {
  color: var(--t2, #5b667b);
  font-size: 12px;
  margin-left: 8px;
}
.tb-tools {
  margin-left: auto;
  display: flex;
  gap: 8px;
}
.ct {
  padding: 24px clamp(24px, 3vw, 40px) 40px;
  overflow-y: auto;
  flex: 1;
  width: 100%;
  max-width: none;
  box-sizing: border-box;
}

/* Card */
.card {
  background: var(--c, #fff);
  border: 1px solid var(--b, #e3e6ee);
  border-radius: var(--r2, 12px);
  padding: 20px 22px;
  margin-bottom: 14px;
  box-shadow:
    0 2px 8px rgba(0, 0, 0, 0.04),
    0 4px 16px rgba(0, 0, 0, 0.06);
}
.card.sub {
  margin-top: 8px;
  padding: 14px 18px;
}
/* 空表 fail-closed 警示（S6 语义）：红边浅底，视觉上必须比普通卡更"响"。
   底色用 color-mix 从 --r 派生而非写死 #fff5f4：暗色档下那层浅粉会整块发白。 */
.card.card-warn {
  border-color: color-mix(in srgb, var(--r) 35%, transparent);
  background: color-mix(in srgb, var(--r) 10%, var(--c));
  padding: 12px 18px;
}
.hint.warn {
  margin: 0;
  color: var(--r);
}
.inline-hint {
  font-size: 12px;
  color: var(--r);
}
.card-h {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 14px;
}
.card-h h2 {
  font-size: 15px;
  font-weight: 600;
}
.card-h h2 .tag {
  font-size: 11px;
  font-weight: 400;
  color: var(--t2, #5b667b);
  background: var(--bg, #f5f6f8);
  padding: 2px 8px;
  border-radius: 8px;
  margin-left: 6px;
}
.f-row {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  margin-bottom: 12px;
}
.f-row label {
  width: 200px;
  font-size: 13px;
  color: var(--t2, #5b667b);
  flex-shrink: 0;
}
.f-row input {
  flex: 1 1 200px;
  min-width: 180px;
  padding: 9px 12px;
  border-radius: var(--rd, 8px);
  border: 1px solid var(--b, #e3e6ee);
  font-size: 13px;
  outline: none;
  background: var(--c);
  color: var(--t, #101724);
}
.f-row input:focus {
  border-color: var(--a, #3168e0);
}
/* 次要操作（校验/刷新）：白底 + 细描边 + 墨字，hover 底色略灰。 */
.s-btn {
  padding: 4px 14px;
  border-radius: 10px;
  border: 1px solid var(--b, #e3e6ee);
  background: var(--c, #fff);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  color: var(--t, #101724);
  flex-shrink: 0;
  transition:
    background 0.18s,
    color 0.18s,
    border-color 0.18s;
}
.s-btn:hover {
  background: color-mix(in srgb, var(--t, #101724) 6%, var(--c, #fff));
  border-color: color-mix(in srgb, var(--t, #101724) 16%, var(--b, #e3e6ee));
}
.f-row .st {
  font-size: 12px;
  color: var(--g, #1ca44c);
  min-width: 90px;
}
.f-row select {
  flex: 0 0 auto;
  min-width: 120px;
  max-width: 240px;
  padding: 9px 12px;
  border-radius: var(--rd, 8px);
  border: 1px solid var(--b, #e3e6ee);
  font-size: 13px;
  outline: none;
  background: var(--c);
  color: var(--t, #101724);
}
.f-row select:focus {
  border-color: var(--a, #3168e0);
}
.hint {
  font-size: 12px;
  color: var(--t2, #5b667b);
  margin: -6px 0 12px 210px;
}
.save-bar {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-top: 8px;
}
.btn {
  padding: 7px 18px;
  border-radius: 10px;
  border: none;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  background: var(--t, #1d1d1f);
  color: var(--c, #fff);
  transition:
    background 0.18s,
    color 0.18s;
}
.btn:hover {
  background: color-mix(in srgb, var(--t, #1d1d1f) 82%, var(--c, #fff));
}
.btn-sm {
  padding: 4px 14px;
  font-size: 12px;
  border-radius: 10px;
}
.btn-p {
  background: var(--t, #1d1d1f);
  color: var(--c, #fff);
  border: 1px solid transparent;
  border-radius: 10px;
}
.btn-p:hover:not(:disabled) {
  background: color-mix(in srgb, var(--t, #1d1d1f) 82%, var(--c, #fff));
}
.btn-p:disabled {
  opacity: 0.5;
  cursor: default;
}
.btn-o {
  background: var(--c, #fff);
  color: var(--t, #101724);
  border: 1px solid var(--b, #e3e6ee);
  border-radius: 10px;
}
.btn-o:hover {
  background: color-mix(in srgb, var(--t, #101724) 6%, var(--c, #fff));
  border-color: color-mix(in srgb, var(--t, #101724) 16%, var(--b, #e3e6ee));
}
.btn-del-sm {
  padding: 4px 12px;
  border: 1px solid color-mix(in srgb, var(--r, #dc2828) 55%, transparent);
  border-radius: 10px;
  background: var(--c, #fff);
  font-size: 12px;
  font-weight: 600;
  color: var(--r, #dc2828);
  cursor: pointer;
}
.btn-del-sm:hover {
  background: var(--r, #dc2828);
  border-color: var(--r, #dc2828);
  color: #fff;
}

/* users view inputs */
.search-wrap {
  position: relative;
  display: flex;
  align-items: center;
}
.search-wrap .ipt {
  width: 220px;
  padding: 6px 10px 6px 32px;
  font-size: 13px;
  margin-bottom: 0;
  background: var(--c);
  color: var(--t, #101724);
  border: 1px solid var(--b, #e3e6ee);
  border-radius: 8px;
}
.search-wrap .ipt:focus {
  border-color: var(--a, #3168e0);
}
.search-wrap .search-ic {
  position: absolute;
  left: 10px;
  font-size: 13px;
  color: var(--t3, #8d97a8);
  pointer-events: none;
}
.tbl {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
}
.tbl th {
  padding: 10px 12px;
  text-align: left;
  border-bottom: 2px solid var(--b, #e3e6ee);
  color: var(--t2, #5b667b);
  font-weight: 600;
  white-space: nowrap;
}
.tbl td {
  padding: 10px 12px;
  border-bottom: 1px solid #f0f1f4;
  color: var(--t, #101724);
}
.tbl tr:hover td {
  background: var(--bg, #f5f6f8);
}
.tbl tr {
  cursor: pointer;
  transition: background 0.15s;
}
.td-sub {
  color: var(--t2, #5b667b);
}
.wlrow {
  cursor: default;
}
.user-name {
  font-weight: 500;
  color: var(--t, #101724);
}
.user-sub {
  font-size: 11px;
  color: var(--t3, #8d97a8);
  margin-top: 2px;
}
.status-dot {
  display: inline-block;
  width: 8px;
  height: 8px;
  border-radius: 50%;
  margin-right: 6px;
  vertical-align: middle;
}
.status-dot.s-on {
  background: var(--g, #1ca44c);
}
.status-dot.s-off {
  background: var(--r, #dc2828);
}
.status-dot.s-del {
  background: var(--t2, #5b667b);
}
.status-dot.s-cool {
  background: var(--y, #d49c0f);
}
.row-actions {
  position: relative;
}
.row-actions-btn {
  padding: 4px 10px;
  border: 1px solid var(--b, #e3e6ee);
  border-radius: 999px;
  background: transparent;
  cursor: pointer;
  font-size: 14px;
  color: var(--t2, #5b667b);
  line-height: 1;
  transition:
    background 0.18s,
    color 0.18s,
    border-color 0.18s;
}
.row-actions-btn:hover {
  background: color-mix(in srgb, var(--a, #3168e0) 10%, transparent);
  border-color: color-mix(in srgb, var(--a, #3168e0) 42%, transparent);
  color: var(--a, #3168e0);
}
.row-menu {
  position: absolute;
  right: 0;
  top: 100%;
  margin-top: 4px;
  background: var(--c);
  border: 1px solid var(--b, #e3e6ee);
  border-radius: 10px;
  box-shadow: 0 4px 16px rgba(0, 0, 0, 0.08);
  z-index: 10;
  min-width: 140px;
  display: none;
  overflow: hidden;
}
.row-menu.show {
  display: block;
}
.row-menu button {
  display: block;
  width: 100%;
  padding: 8px 14px;
  border: none;
  background: none;
  text-align: left;
  font-size: 13px;
  color: var(--t, #101724);
  cursor: pointer;
}
.row-menu button:hover {
  background: var(--bg, #f5f6f8);
}
.row-menu button.danger {
  color: var(--r, #dc2828);
}
.empty-state {
  text-align: center;
  padding: 48px 20px;
  color: var(--t3, #8d97a8);
}
.empty-state .empty-ic {
  font-size: 32px;
  margin-bottom: 8px;
  opacity: 0.4;
}
.empty-state .empty-tx {
  font-size: 14px;
}
.pager-bar {
  margin-top: 16px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.pager-info {
  font-size: 12px;
  color: var(--t2, #5b667b);
}
.pager-btns {
  display: flex;
  gap: 6px;
  align-items: center;
}
.pager-label {
  font-size: 12px;
  color: var(--t2, #5b667b);
  padding: 0 4px;
}
.pager-btn {
  padding: 4px 12px;
  border: 1px solid var(--b, #e3e6ee);
  border-radius: 10px;
  background: var(--c, #fff);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
  color: var(--t, #101724);
  transition:
    background 0.18s,
    color 0.18s,
    border-color 0.18s;
}
.pager-btn:hover {
  background: color-mix(in srgb, var(--t, #101724) 6%, var(--c, #fff));
  border-color: color-mix(in srgb, var(--t, #101724) 16%, var(--b, #e3e6ee));
}
.pager-btn:disabled {
  opacity: 0.4;
  cursor: default;
}
/* 状态标签三档：底与字都从语义色派生（暗色档下写死的浅底会发荧光） */
.tag-s {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 6px;
  font-size: 11px;
  font-weight: 500;
  background: color-mix(in srgb, var(--g) 15%, transparent);
  color: var(--g);
}
.tag-d {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 6px;
  font-size: 11px;
  font-weight: 500;
  background: color-mix(in srgb, var(--r) 12%, transparent);
  color: var(--r);
}
.tag-w {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 6px;
  font-size: 11px;
  font-weight: 500;
  background: color-mix(in srgb, var(--y) 15%, transparent);
  color: var(--y);
}

/* Modal */
.modal {
  position: fixed;
  inset: 0;
  z-index: 300;
  background: rgba(0, 0, 0, 0.35);
  backdrop-filter: blur(6px);
  display: flex;
  align-items: center;
  justify-content: center;
}
.mbox {
  width: 420px;
  max-width: 92vw;
  background: var(--c);
  border-radius: 18px;
  padding: 26px;
}
.mbox h3 {
  font-size: 17px;
  font-weight: 700;
  margin-bottom: 6px;
}
.mbox .msub {
  font-size: 13px;
  color: var(--t2, #5b667b);
  margin-bottom: 18px;
  line-height: 1.6;
}
.mbox .mbox-ipt {
  background: var(--chip-bg);
  color: var(--t, #1d1d1f);
}
.mbox .m-actions {
  display: flex;
  gap: 10px;
  justify-content: center;
  margin-top: 18px;
}
.mbox .m-actions button {
  flex: 1;
  padding: 9px;
  border-radius: 10px;
  border: 1px solid transparent;
  font-size: 13px;
  font-weight: 600;
  cursor: pointer;
  transition:
    background 0.18s,
    color 0.18s,
    border-color 0.18s;
}
/* `.mbox .m-actions button` 是组选择器，优先级高于单个类名，变体必须带同样前缀才能生效 */
.mbox .m-actions .m-btn-o {
  background: var(--c, #fff);
  color: var(--t, #101724);
  border-color: var(--b, #e3e6ee);
}
.mbox .m-actions .m-btn-o:hover {
  background: color-mix(in srgb, var(--t, #101724) 6%, var(--c, #fff));
  border-color: color-mix(in srgb, var(--t, #101724) 16%, var(--b, #e3e6ee));
}
.mbox .m-actions .m-btn-p {
  background: var(--t, #1d1d1f);
  color: var(--c, #fff);
}
.mbox .m-actions .m-btn-p:hover {
  background: color-mix(in srgb, var(--t, #1d1d1f) 82%, var(--c, #fff));
}
.admv-gcred { max-width: 640px; }
.admv-gcred-tip { font-size: 13px; color: var(--t2, #86868b); margin: 0 0 14px; line-height: 1.6; }
.admv-gcred-form { display: flex; gap: 10px; }
.admv-gcred-form .ipt { flex: 1; }
.admv-gcred-err { color: var(--r, #dc2828); font-size: 13px; margin: 10px 0 0; }
.admv-gcred-result { margin-top: 18px; padding: 14px; border: 1px solid var(--auth-border, rgba(0,0,0,.1)); border-radius: 10px; background: var(--auth-bg-surface, rgba(0,0,0,.02)); }
.admv-gcred-result .lbl { font-size: 12px; color: var(--t2, #86868b); margin: 0 0 8px; }
.admv-gcred-token-row { display: flex; gap: 10px; align-items: center; }
.admv-gcred-token { flex: 1; word-break: break-all; font-size: 12px; padding: 8px 10px; background: var(--bg, #f5f6f8); border-radius: 6px; white-space: nowrap; overflow-x: auto; }
.admv-gcred-once { font-size: 12px; color: var(--r, #dc2828); margin: 10px 0 0; }
.admv-gcred-list { margin-top: 24px; }
.admv-gcred-lt { font-size: 13px; font-weight: 600; margin: 0 0 10px; }
.admv-gcred-tbl { width: 100%; font-size: 13px; }
.admv-gcred-tbl td { vertical-align: middle; }
.admv-gcred-revoke { color: var(--r, #dc2828); border-color: var(--r, #dc2828); }
/* 危险次要按钮：`.btn-o` 的 hover 是中性灰，红字压在中性底上不像危险操作，hover 单独走实心红 */
.admv-gcred-revoke:hover { background: var(--r, #dc2828); border-color: var(--r, #dc2828); color: #fff; }
/* [机器池二期 12-05] 安装机列表在线态/启停小件 */
.admv-ih-form { align-items: center; }
.admv-ih-lbl { display: inline-flex; align-items: center; gap: 6px; font-size: 13px; color: var(--t2, #374151); white-space: nowrap; }
.admv-ih-lbl .ipt { width: 90px; }
.admv-ih-sched-tip { color: var(--t3, #6b7280); font-size: 12px; margin: 6px 0 0; line-height: 1.5; }
.admv-ih-on { color: var(--a, #16a34a); font-weight: 600; }
.admv-ih-off { color: var(--t3, #9ca3af); }
.admv-ih-toggle { cursor: pointer; text-decoration: underline dotted; }
.admv-ih-toggle.off { color: var(--t3, #9ca3af); }
.admv-gcred-empty { font-size: 13px; color: var(--t2, #86868b); margin: 0; }

/* ===== LLM Broker 形态（阶段 1）===== */
.admv-broker-tip { font-size: 13px; color: var(--t2, #86868b); margin: 0 0 18px; line-height: 1.6; }
.admv-broker .card { margin-bottom: 18px; }
.admv-broker-modes { display: flex; gap: 12px; flex-wrap: wrap; margin-bottom: 6px; }
.admv-broker-mode {
  flex: 1 1 200px; display: flex; flex-direction: column; gap: 4px;
  padding: 12px 14px; border: 1px solid var(--auth-border, rgba(0,0,0,.1));
  border-radius: 10px; cursor: pointer; transition: border-color .15s, background .15s;
}
.admv-broker-mode input { position: absolute; opacity: 0; pointer-events: none; }
.admv-broker-mode b { font-size: 13.5px; }
.admv-broker-mode span { font-size: 12px; color: var(--t2, #86868b); line-height: 1.5; }
.admv-broker-mode.act {
  border-color: var(--a, #2563eb); background: var(--auth-bg-surface, rgba(37,99,235,.05));
}
.admv-broker-url { margin-top: 14px; }
.admv-broker-url label { display: block; font-size: 12px; color: var(--t2, #86868b); margin-bottom: 6px; }
.admv-broker-url .ipt { width: 100%; }
.admv-broker-entry { display: flex; gap: 8px; }
.admv-broker-entry .ipt:first-child { flex: 1 1 auto; }
.admv-broker-entry-path { flex: 0 0 120px; width: 120px; }
.admv-broker-hint { font-size: 12px; color: var(--t2, #86868b); margin: 8px 0 0; line-height: 1.6; }
.admv-broker-ep { margin-top: 14px; }
.admv-broker-ep label { display: block; font-size: 12px; color: var(--t2, #86868b); margin-bottom: 6px; }
.admv-broker-ep-txt { width: 100%; min-height: 84px; font-family: inherit; line-height: 1.6; resize: vertical; }
.admv-broker-actions { display: flex; gap: 10px; align-items: center; margin-top: 18px; flex-wrap: wrap; }
.admv-broker-err { font-size: 13px; color: var(--r, #dc2828); }
.admv-broker-probe {
  margin: 14px 0 0; padding: 10px 12px; border-radius: 8px; font-size: 13px;
  background: rgba(220,40,40,.08); color: var(--r, #dc2828); word-break: break-all;
}
.admv-broker-probe.ok { background: rgba(22,163,74,.1); color: var(--g, #16a34a); }
.admv-broker-kv { display: grid; grid-template-columns: 1fr; gap: 0 22px; }
.admv-broker-sub { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--t-line, #e5e7eb); }
.admv-broker-subh { display: flex; align-items: center; gap: 8px; margin: 14px 0 8px; font-size: 13px; }
.admv-broker-kv > div { display: flex; justify-content: space-between; gap: 12px; font-size: 13px; padding: 6px 0; border-bottom: 1px dashed var(--auth-border, rgba(0,0,0,.08)); }
.admv-broker-kv span { color: var(--t2, #86868b); }
.admv-broker-kv b { font-weight: 600; word-break: break-all; text-align: right; }
.admv-broker-kv b.ok { color: var(--g, #16a34a); }
.admv-broker-kv b.bad { color: var(--r, #dc2828); }

/* ── AGModal：管理台独立文档只加载 admin-view.css + tokens.css，Vite 把
   AGModal.vue 的 scoped CSS 拆到了共享 AG 组件块（ag-ui.css），admin.html 未
   引入它 → 确认弹窗完全没有样式并落到视口外（UX 审计 P0-1）。这里补一份
   admin 兜底样式，admin.html 同时显式引入 ag-ui.css，双保险。 */
.a-modal__mask {
  position: fixed;
  inset: 0;
  z-index: 2000;
  background: rgba(0, 0, 0, 0.5);
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 16px;
}
.a-modal {
  width: min(92vw, 520px);
  min-width: 0;
  max-width: min(92vw, 520px);
  max-height: calc(100vh - 48px);
  display: flex;
  flex-direction: column;
  padding: 20px 22px;
  border: 1px solid var(--b, #e3e6ee);
  border-radius: var(--r2, 14px);
  background: var(--c, #fff);
  color: var(--t, #101724);
  box-shadow:
    0 24px 64px rgba(0, 0, 0, 0.26),
    0 4px 16px rgba(0, 0, 0, 0.12);
  overflow: hidden;
}
.a-modal__title {
  flex-shrink: 0;
  margin-bottom: 12px;
  font-size: 17px;
  font-weight: 600;
  overflow-wrap: anywhere;
}
.a-modal__body {
  min-height: 0;
  overflow-y: auto;
  font-size: 13px;
  line-height: 1.6;
}
.a-modal__footer {
  flex-shrink: 0;
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 16px;
}
/* AGModal.vue 自己的 scoped 规则是 `.a-modal__mask[data-v-*]`（0,2,0），
   会压过上面同优先级的兜底。重复写一个 class 把优先级提到同一档、靠加载
   顺序（admin-view.css 在 ag-ui.css 之后）确保遮罩足够深、z-index 压过
   .gw-pop（1400）和表格。 */
.a-modal__mask.a-modal__mask {
  z-index: 2000;
  background: rgba(0, 0, 0, 0.46);
}

/* P1-6：深色下蓝字/激活导航对比度（原 #0a84ff on #303033 = 3.61:1、
   白字 on #0a84ff = 3.65:1）。文本提亮、激活底压深到 ≥4.5:1。 */
:root {
  --admv-link-text: var(--a, #3168e0);
  --admv-link-bg: var(--a, #3168e0);
  --admv-nav-active: var(--a, #3168e0);
}
:root[data-theme-mode='dark'] {
  --admv-link-text: #4da3ff;
  --admv-link-bg: #005bbf;
  --admv-nav-active: #005bbf;
}
@media (prefers-color-scheme: dark) {
  :root[data-theme-mode='auto'] {
    --admv-link-text: #4da3ff;
    --admv-link-bg: #005bbf;
    --admv-nav-active: #005bbf;
  }
}
.btn-o {
  color: var(--admv-link-text);
  border-color: color-mix(in srgb, var(--admv-link-text) 42%, transparent);
}
.btn-o:hover {
  background: var(--admv-link-bg);
  border-color: var(--admv-link-bg);
  color: #fff;
}
.s-btn {
  color: var(--admv-link-text);
  border-color: color-mix(in srgb, var(--admv-link-text) 42%, transparent);
}
.s-btn:hover {
  background: var(--admv-link-bg);
  border-color: var(--admv-link-bg);
}
.m-btn-o {
  color: var(--admv-link-text);
  border-color: color-mix(in srgb, var(--admv-link-text) 42%, transparent);
}
.sb-nav a.act {
  background: var(--admv-nav-active);
  color: #fff;
}

/* ── P0-2：≤900px 侧栏抽屉 ────────────────────────────────────────────
   侧栏脱离文档流（fixed），内容区占满全宽；汉堡 + 遮罩 + body 滚动锁。 */
@media (max-width: 900px) {
  .sb-toggle {
    display: inline-flex;
  }
  .admv-main {
    min-width: 0;
  }
  .sb {
    position: fixed;
    top: 0;
    left: 0;
    z-index: 1099;
    width: 232px;
    height: 100vh;
    transform: translateX(-232px);
    transition: transform 0.28s cubic-bezier(0.25, 0.1, 0.25, 1);
    box-shadow: 4px 0 24px rgba(0, 0, 0, 0.18);
  }
  .sb.is-open {
    transform: translateX(0);
  }
  .sb-ov {
    display: block;
    position: fixed;
    inset: 0;
    z-index: 1098;
    background: rgba(0, 0, 0, 0.42);
    opacity: 0;
    pointer-events: none;
    transition: opacity 0.24s ease;
  }
  .sb-ov.is-open {
    opacity: 1;
    pointer-events: auto;
  }
  .mn {
    width: 100%;
    min-width: 0;
  }
  .tb {
    padding: 0 14px;
    gap: 8px;
  }
  .tb .bc {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
  .ct {
    max-width: none;
    padding: 16px 14px;
  }
}
body.admv-sb-lock {
  overflow: hidden;
}
/* [独立中转节点 2026-12-22] 二级页签 + 节点表单/列表 */
.admv-tabs { display: flex; gap: 6px; margin: 0 0 16px; border-bottom: 1px solid var(--t-line, #e5e7eb); }
.admv-tab {
  background: none; border: none; cursor: pointer; padding: 9px 14px;
  font-size: 13px; color: var(--t2, #86868b); border-bottom: 2px solid transparent;
  margin-bottom: -1px; font-family: inherit;
}
.admv-tab:hover { color: var(--t, #1f2937); }
.admv-tab.act { color: var(--a, #2563eb); border-bottom-color: var(--a, #2563eb); font-weight: 600; }
.admv-node-form { display: flex; flex-wrap: wrap; gap: 12px 16px; align-items: flex-end; margin-bottom: 4px; }
.admv-node-f { display: flex; flex-direction: column; gap: 6px; font-size: 12px; color: var(--t2, #86868b); flex: 1 1 180px; min-width: 160px; }
.admv-node-f .ipt { width: 100%; flex: 0 0 auto; }
.admv-node-f-wide { flex: 2 1 360px; }
.admv-node-exempt { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--t2, #86868b); padding-bottom: 10px; white-space: nowrap; }
.admv-node-tbl { width: 100%; border-collapse: collapse; }
.admv-node-tbl th, .admv-node-tbl td { padding: 8px 6px; font-size: 12.5px; text-align: left; vertical-align: middle; }
.admv-node-tbl code { font-size: 12px; }
.admv-node-acts { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
.admv-node-fp-ipt { width: 190px; }
.admv-node-pending { font-size: 12px; color: var(--t2, #86868b); margin-right: 4px; }
.admv-broker-gate { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; padding: 10px 12px; margin: 12px 0 4px; border-radius: 10px; background: var(--c, #fff); border: 1px solid var(--b, #e3e6ee); color: var(--t2, #5b667b); font-size: 12.5px; line-height: 1.5; }
.admv-broker-gate strong { color: var(--r, #dc2828); }
.admv-gate-strong { color: var(--r, #dc2828); font-weight: 600; }
.admv-broker-gate.ok { border-color: var(--a, #3168e0); color: var(--t, #1d1d1f); }
.admv-broker-gate.ok strong { color: var(--a, #3168e0); }
.admv-broker-gate.ok .admv-gate-strong { color: var(--t, #1d1d1f); }
</style>
