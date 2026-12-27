/* Security & audit logs viewer (Alpine.js). */

document.addEventListener('alpine:init', () => {
  Alpine.data('logsView', () => ({
    loading: false,
    logs: [],
    level: '',
    q: '',

    fmtUtc(ts) {
      return ts ? new Date(ts * 1000).toISOString().slice(0, 19).replace('T', ' ') : '—';
    },

    async load() {
      this.loading = true;
      try {
        const params = new URLSearchParams({ limit: '150' });
        if (this.level) params.set('level', this.level);
        if (this.q.trim()) params.set('q', this.q.trim());
        const d = await api('/api/logs?' + params.toString());
        this.logs = d.logs;
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      } finally {
        this.loading = false;
      }
    },

    async clear() {
      if (!confirm('Clear all stored panel logs?')) return;
      try {
        const r = await api('/api/logs/clear', { method: 'POST' });
        this.$store.app.toast(`Cleared ${r.deleted} log entry(ies)`);
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },
  }));
});
