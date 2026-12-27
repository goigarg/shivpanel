/* ShivPanel core: shared Alpine store, API helper, formatting utils, auth, overview, and settings. */

const fmtBytes = (b) => {
  if (!b) return '0 B';
  const u = ['B', 'KB', 'MB', 'GB', 'TB'];
  const i = Math.min(u.length - 1, Math.floor(Math.log(b) / Math.log(1024)));
  return (b / Math.pow(1024, i)).toFixed(i ? 1 : 0) + ' ' + u[i];
};

const fmtTimeAgo = (ts) => {
  if (!ts) return 'never';
  const diff = Math.max(0, Math.floor(Date.now() / 1000) - ts);
  if (diff < 60) return diff + 's ago';
  if (diff < 3600) return Math.floor(diff / 60) + 'm ago';
  if (diff < 86400) return Math.floor(diff / 3600) + 'h ago';
  return Math.floor(diff / 86400) + 'd ago';
};

const randPw = () => {
  const chars = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789!@#$%^&*-';
  const arr = new Uint8Array(18);
  crypto.getRandomValues(arr);
  return Array.from(arr, (x) => chars[x % chars.length]).join('');
};

async function copyText(text, btn) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const ta = document.createElement('textarea');
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    ta.remove();
  }
  if (btn) {
    const orig = btn.textContent;
    btn.textContent = 'Copied!';
    setTimeout(() => { btn.textContent = orig; }, 1400);
  }
  window.Alpine?.store('app')?.toast('Copied to clipboard');
}

async function api(path, opts = {}) {
  const headers = { 'X-Panel-CSRF': '1', ...(opts.headers || {}) };
  const init = { ...opts, headers, credentials: 'same-origin' };
  if (init.body && typeof init.body !== 'string') {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(init.body);
  }
  const r = await fetch('/panel' + path, init);
  const text = await r.text();
  let data;
  try { data = JSON.parse(text); } catch { data = { error: text || r.statusText }; }
  if (!r.ok) {
    if (r.status === 401 && path !== '/api/login') {
      const store = window.Alpine?.store('app');
      if (store) store.view = 'login';
    }
    throw new Error(data.error || ('HTTP ' + r.status));
  }
  return data;
}

document.addEventListener('alpine:init', () => {
  let toastTimer;

  Alpine.store('app', {
    view: 'loading',
    tab: 'overview',
    cfg: {
      panel_name: 'ShivPanel',
      panel_domain: location.hostname,
      mail_host: location.hostname,
      server_ip: '127.0.0.1',
      php_version: '8.3',
      db_dir: '/srv/databases',
      nginx_port: 8088,
      web_user: 'www-data',
      version: '',
    },
    toastMsg: '',
    toastKind: 'ok',
    modal: { open: false, title: '', html: '' },
    targetWebmailAddress: '',
    targetFilesDomain: '',
    targetFilesDir: 'public',

    toast(msg, kind = 'ok') {
      this.toastMsg = msg;
      this.toastKind = kind;
      clearTimeout(toastTimer);
      toastTimer = setTimeout(() => { this.toastMsg = ''; }, 3600);
    },

    openModal(title, html) {
      this.modal = { open: true, title, html };
    },

    closeModal() {
      this.modal.open = false;
    },

    go(tab) {
      this.tab = tab;
      window.dispatchEvent(new CustomEvent('sp:tab', { detail: { tab } }));
    },

    openWebmail(address) {
      this.targetWebmailAddress = address;
      this.go('webmail');
    },

    openFiles(domain, dir = 'public') {
      this.targetFilesDomain = domain;
      this.targetFilesDir = dir;
      this.go('files');
    },
  });

  Alpine.data('panelShell', () => ({
    password: '',
    error: '',
    busy: false,

    async init() {
      const store = this.$store.app;
      try {
        store.cfg = await api('/api/config');
        document.title = store.cfg.panel_name;
      } catch {}
      try {
        const me = await api('/api/me');
        if (me.authenticated) {
          store.view = 'app';
          store.go('overview');
        } else {
          store.view = 'login';
        }
      } catch {
        store.view = 'login';
      }
    },

    async login() {
      this.error = '';
      this.busy = true;
      try {
        await api('/api/login', { method: 'POST', body: { password: this.password } });
        this.password = '';
        this.$store.app.cfg = await api('/api/config');
        this.$store.app.view = 'app';
        this.$store.app.go('overview');
      } catch (err) {
        this.error = err.message;
      } finally {
        this.busy = false;
      }
    },

    async logout() {
      await api('/api/logout', { method: 'POST' });
      this.$store.app.view = 'login';
    },
  }));

  Alpine.data('overviewView', () => ({
    loading: false,
    s: null,

    get memPct() {
      return this.s?.mem_total ? Math.round((this.s.mem_used / this.s.mem_total) * 100) : 0;
    },
    get dskPct() {
      return this.s?.disk_total ? Math.round((this.s.disk_used / this.s.disk_total) * 100) : 0;
    },
    get uptimeText() {
      if (!this.s) return '';
      const hrs = Math.floor(this.s.uptime / 3600);
      return `up ${Math.floor(hrs / 24)}d ${hrs % 24}h`;
    },

    async load() {
      this.loading = true;
      try {
        this.s = await api('/api/status');
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      } finally {
        this.loading = false;
      }
    },
  }));

  Alpine.data('settingsView', () => ({
    prefix: '',
    newKey: '',
    curPw: '',
    newPw: '',

    get apiBase() {
      return `https://${this.$store.app.cfg.panel_domain}/panel/api`;
    },

    async load() {
      try {
        const k = await api('/api/settings/api-key');
        this.prefix = k.prefix;
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async rotateKey() {
      if (!confirm('Generate a new API key? The old key will immediately stop working.')) return;
      try {
        const r = await api('/api/settings/api-key/rotate', { method: 'POST' });
        this.newKey = r.api_key;
        this.$store.app.toast('API key rotated');
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async changePw() {
      try {
        await api('/api/settings/password', {
          method: 'POST',
          body: { current: this.curPw, new_password: this.newPw },
        });
        this.curPw = '';
        this.newPw = '';
        this.$store.app.toast('Panel password updated');
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },
  }));
});
