/* Websites list, CRUD, DNS, and Let's Encrypt SSL modals (Alpine.js). */

document.addEventListener('alpine:init', () => {
  Alpine.data('websitesView', () => ({
    loading: false,
    sites: [],
    form: { domain: '', type: 'php', proxy_url: '' },
    dnsModal: { open: false, loading: false, domain: '', expected: '', pointsHere: false, rows: [], resolvedText: '', error: '' },
    sslModal: { open: false, loading: false, trigger: false, domain: '', data: null, error: '' },

    sslClass(ssl) {
      const st = ssl?.status || 'pending';
      return st === 'active' ? 'ok' : (st === 'expired' || st === 'error' ? 'bad' : 'accent');
    },

    sslLabel(ssl) {
      const st = ssl?.status || 'pending';
      const days = ssl?.days_left;
      if (st === 'active') return 'TLS' + (days != null ? ' · ' + days + 'd' : '');
      if (st === 'expiring') return `exp ${days}d`;
      return st;
    },

    async load() {
      this.loading = true;
      try {
        const d = await api('/api/sites');
        this.sites = d.sites;
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      } finally {
        this.loading = false;
      }
    },

    async addSite() {
      try {
        const r = await api('/api/sites', { method: 'POST', body: { ...this.form } });
        this.form = { domain: '', type: 'php', proxy_url: '' };
        this.$store.app.toast('Website ready: https://' + r.domain + '/');
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async toggle(site) {
      try {
        await api('/api/sites/' + encodeURIComponent(site.domain) + '/toggle', {
          method: 'POST',
          body: { enabled: !site.enabled },
        });
        this.$store.app.toast('Updated ' + site.domain);
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async remove(domain) {
      if (!confirm('Delete website ' + domain + '?')) return;
      const delFiles = confirm('Also DELETE all files in /var/www/' + domain + ' ?');
      try {
        await api('/api/sites/' + encodeURIComponent(domain) + '?delete_files=' + (delFiles ? '1' : '0'), { method: 'DELETE' });
        this.$store.app.toast('Deleted ' + domain);
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async openDns(domain) {
      this.dnsModal = { open: true, loading: true, domain, expected: '', pointsHere: false, rows: [], resolvedText: '', error: '' };
      try {
        const d = await api('/api/sites/' + encodeURIComponent(domain) + '/ssl');
        const dns = d.dns || {};
        const expected = dns.expected_ip || this.$store.app.cfg.server_ip || '';
        const parts = domain.split('.');
        const isApex = parts.length === 2;
        const host = isApex ? '@' : parts.slice(0, -2).join('.');
        const rows = [
          { type: 'A', host, value: expected, purpose: 'Points website traffic to this server (required)', opt: false },
          ...(isApex ? [{ type: 'CNAME', host: 'www', value: domain, purpose: 'Optional alias for www.' + domain, opt: true }] : []),
        ];
        this.dnsModal = {
          open: true,
          loading: false,
          domain,
          expected,
          pointsHere: Boolean(dns.points_here),
          rows,
          resolvedText: (dns.ips || []).join(', ') || dns.error || 'none',
          error: '',
        };
      } catch (err) {
        this.dnsModal.loading = false;
        this.dnsModal.error = err.message;
      }
    },

    async openSsl(domain, trigger = false) {
      this.sslModal = { open: true, loading: true, trigger, domain, data: null, error: '' };
      try {
        const data = trigger
          ? await api('/api/sites/' + encodeURIComponent(domain) + '/ssl/check', { method: 'POST' })
          : await api('/api/sites/' + encodeURIComponent(domain) + '/ssl');
        this.sslModal = { open: true, loading: false, trigger, domain, data, error: '' };
        if (trigger) {
          const st = data.ssl?.status || 'pending';
          this.$store.app.toast(st === 'active' ? 'SSL certificate is active for ' + domain : 'SSL status: ' + st, st === 'active' ? 'ok' : 'err');
          await this.load();
        }
      } catch (err) {
        this.sslModal.loading = false;
        this.sslModal.error = err.message;
      }
    },
  }));
});
