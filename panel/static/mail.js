/* Mail administration UI (Alpine.js). */

document.addEventListener('alpine:init', () => {
  Alpine.data('mailView', () => ({
    subTab: 'overview',
    subTabs: [
      ['overview', 'Domains & Accounts'],
      ['aliases', 'Aliases / Lists'],
      ['queue', 'Queue'],
      ['suppressions', 'Suppressions'],
      ['server', 'Server'],
    ],
    domains: [],
    accounts: [],
    primaryDomain: '',
    aliases: [],
    queue: { items: [], raw: '' },
    suppressions: [],
    server: { config_ok: true, version: '', output: '' },

    domainForm: { domain: '', account: '' },
    accForm: { account: '', email: '', password: '' },
    addrForm: { address: '', account: '' },
    aliasForm: { alias: '', addresses: '' },
    supForm: { account: '', address: '', reason: '' },

    dnsModal: { open: false, loading: false, domain: '', records: '', check: '', parsed: [], status: 'ok', issues: [], warnings: [], error: '' },
    infoModal: { open: false, kind: 'pre', title: '', text: '', email: '', password: '' },

    get dnsRequired() {
      return this.dnsModal.parsed.filter((r) => !r.optional);
    },
    get dnsOptional() {
      return this.dnsModal.parsed.filter((r) => r.optional);
    },
    get dnsStatusClass() {
      return this.dnsModal.status === 'ok' ? 'ok' : (this.dnsModal.status === 'error' ? 'bad' : 'accent');
    },
    get dnsStatusText() {
      if (this.dnsModal.status === 'ok') return '✓ All DNS checks look good';
      if (this.dnsModal.status === 'error') return `✗ ${this.dnsModal.issues.length} issue(s) found`;
      return `⚠ ${this.dnsModal.warnings.length} warning(s)`;
    },

    primaryEmail(acc) {
      return (acc.addresses || []).find((ad) => ad.includes('@') && !ad.startsWith('@')) || '';
    },

    async load() {
      try {
        if (this.subTab === 'aliases') {
          const d = await api('/api/mail/aliases');
          this.aliases = d.aliases;
          return;
        }
        if (this.subTab === 'queue') {
          const d = await api('/api/mail/queue');
          this.queue = { items: d.items, raw: d.raw };
          return;
        }
        if (this.subTab === 'suppressions') {
          const [d, mail] = await Promise.all([api('/api/mail/suppressions'), api('/api/mail')]);
          this.suppressions = d.items;
          this.accounts = mail.accounts;
          if (!this.supForm.account && this.accounts.length) this.supForm.account = this.accounts[0].name;
          return;
        }
        if (this.subTab === 'server') {
          const d = await api('/api/mail/server');
          this.server = { config_ok: d.config_ok, version: d.version, output: d.config_output };
          return;
        }
        const d = await api('/api/mail');
        this.domains = d.domains;
        this.accounts = d.accounts;
        this.primaryDomain = d.primary_domain;
        const firstAcc = this.accounts[0]?.name || '';
        if (!this.domainForm.account) this.domainForm.account = firstAcc;
        if (!this.addrForm.account) this.addrForm.account = firstAcc;
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async addDomain() {
      try {
        const res = await api('/api/mail/domains', { method: 'POST', body: { ...this.domainForm } });
        this.domainForm.domain = '';
        this.$store.app.toast('Domain added: ' + res.domain);
        this.infoModal = { open: true, kind: 'pre', title: 'DNS Records for ' + res.domain, text: res.dns_records, email: '', password: '' };
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async toggleDomain(dm) {
      const enable = dm.disabled;
      try {
        await api('/api/mail/domains/' + encodeURIComponent(dm.name) + '/toggle', { method: 'POST', body: { enabled: enable } });
        this.$store.app.toast(dm.name + (enable ? ' enabled' : ' disabled'));
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async removeDomain(dom) {
      if (!confirm('Remove mail domain ' + dom + ' from Mox?')) return;
      try {
        await api('/api/mail/domains/' + encodeURIComponent(dom), { method: 'DELETE' });
        this.$store.app.toast('Removed ' + dom);
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async openDns(dom) {
      this.dnsModal = { open: true, loading: true, domain: dom, records: '', check: '', parsed: [], status: 'ok', issues: [], warnings: [], error: '' };
      try {
        const d = await api('/api/mail/domains/' + encodeURIComponent(dom) + '/dns');
        const sum = d.check_summary || { status: 'ok', issues: [], warnings: [] };
        this.dnsModal = {
          open: true,
          loading: false,
          domain: dom,
          records: d.records || '',
          check: d.check || '',
          parsed: d.parsed_records || [],
          status: sum.status,
          issues: sum.issues || [],
          warnings: sum.warnings || [],
          error: '',
        };
      } catch (err) {
        this.dnsModal.loading = false;
        this.dnsModal.error = err.message;
      }
    },

    async addAccount() {
      const pw = this.accForm.password;
      try {
        const r = await api('/api/mail/accounts', { method: 'POST', body: { ...this.accForm } });
        this.accForm = { account: '', email: '', password: '' };
        this.$store.app.toast('Created ' + r.email);
        this.infoModal = { open: true, kind: 'account', title: 'Account Created', email: r.email, password: pw, text: '' };
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async changePw(acc) {
      const pw = prompt('New password for account "' + acc + '" (min 8 chars):', randPw());
      if (!pw) return;
      try {
        await api('/api/mail/accounts/' + encodeURIComponent(acc) + '/password', { method: 'POST', body: { password: pw } });
        this.$store.app.toast('Password updated for ' + acc);
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async toggleAccount(acc, enable) {
      const reason = enable ? '' : (prompt('Reason for disabling "' + acc + '":', 'Disabled by administrator') || '');
      if (!enable && !reason) return;
      try {
        await api('/api/mail/accounts/' + encodeURIComponent(acc) + '/toggle', { method: 'POST', body: { enabled: enable, reason } });
        this.$store.app.toast(acc + (enable ? ' enabled' : ' disabled'));
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async removeAccount(acc) {
      if (!confirm('Delete mail account "' + acc + '"?')) return;
      try {
        await api('/api/mail/accounts/' + encodeURIComponent(acc), { method: 'DELETE' });
        this.$store.app.toast('Deleted ' + acc);
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async addAddr() {
      try {
        await api('/api/mail/addresses', { method: 'POST', body: { ...this.addrForm } });
        this.addrForm.address = '';
        this.$store.app.toast('Address added');
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async removeAddr(addr) {
      if (!confirm('Remove address ' + addr + '?')) return;
      try {
        await api('/api/mail/addresses', { method: 'DELETE', body: { address: addr } });
        this.$store.app.toast('Removed ' + addr);
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async createAlias() {
      try {
        await api('/api/mail/aliases', { method: 'POST', body: { ...this.aliasForm } });
        this.aliasForm = { alias: '', addresses: '' };
        this.$store.app.toast('Alias added');
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async removeAlias(alias) {
      if (!confirm('Delete alias ' + alias + '?')) return;
      try {
        await api('/api/mail/aliases', { method: 'DELETE', body: { alias } });
        this.$store.app.toast('Deleted ' + alias);
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async addAliasMember(alias) {
      const m = prompt('Member email to add to ' + alias + ':');
      if (!m) return;
      try {
        await api('/api/mail/aliases/members', { method: 'POST', body: { alias, address: m } });
        this.$store.app.toast('Member added');
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async removeAliasMember(alias, address) {
      if (!confirm(`Remove ${address} from ${alias}?`)) return;
      try {
        await api('/api/mail/aliases/members', { method: 'DELETE', body: { alias, address } });
        this.$store.app.toast('Member removed');
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async queueAct(action, id) {
      if (action === 'drop' && !confirm('Drop queued message ' + id + '?')) return;
      try {
        await api('/api/mail/queue/action', { method: 'POST', body: { action, id } });
        this.$store.app.toast('Queue action done: ' + action);
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async dumpQueue(id) {
      this.infoModal = { open: true, kind: 'pre', title: 'Queue Message #' + id, text: 'Loading…', email: '', password: '' };
      try {
        const r = await api('/api/mail/queue/' + encodeURIComponent(id) + '/dump');
        this.infoModal.text = r.dump;
      } catch (err) {
        this.infoModal.kind = 'error';
        this.infoModal.text = err.message;
      }
    },

    async addSuppression() {
      try {
        await api('/api/mail/suppressions', { method: 'POST', body: { ...this.supForm } });
        this.supForm.address = '';
        this.supForm.reason = '';
        this.$store.app.toast('Suppression added');
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async removeSuppression(account, address) {
      if (!confirm(`Remove suppression for ${address}?`)) return;
      try {
        await api('/api/mail/suppressions', { method: 'DELETE', body: { account, address } });
        this.$store.app.toast('Suppression removed');
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async serverAct(action) {
      this.server.output = 'Running ' + action + '…';
      try {
        const r = await api('/api/mail/server/action', { method: 'POST', body: { action } });
        this.server.output = r.output || (r.ok ? 'OK' : 'Failed');
        this.$store.app.toast(action + (r.ok ? ' completed' : ' returned warnings'), r.ok ? 'ok' : 'err');
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },
  }));
});
