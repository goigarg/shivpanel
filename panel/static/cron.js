/* Cron Jobs manager (Alpine.js). */

document.addEventListener('alpine:init', () => {
  Alpine.data('cronView', () => ({
    presets: [
      ['', 'Custom schedule'],
      ['* * * * *', 'Every minute'],
      ['*/5 * * * *', 'Every 5 minutes'],
      ['0 * * * *', 'Hourly'],
      ['0 3 * * *', 'Daily at 03:00'],
      ['0 3 * * 0', 'Weekly (Sun 03:00)'],
      ['0 3 1 * *', 'Monthly (1st 03:00)'],
      ['@reboot', 'On reboot'],
    ],
    loading: false,
    jobs: [],
    cronService: 'unknown',
    crontabAvailable: true,
    form: { name: '', schedule: '0 3 * * *', command: '' },
    editModal: false,
    editForm: { id: 0, name: '', schedule: '', command: '', enabled: true },
    runModal: { open: false, running: false, title: '', ok: false, status: '', duration: 0, output: '', error: '' },

    async load() {
      this.loading = true;
      try {
        const d = await api('/api/cron');
        this.jobs = d.jobs;
        this.cronService = d.cron_service;
        this.crontabAvailable = d.crontab_available;
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      } finally {
        this.loading = false;
      }
    },

    async add() {
      try {
        const r = await api('/api/cron', { method: 'POST', body: { ...this.form, enabled: true } });
        this.$store.app.toast(r.synced ? 'Cron job added' : ('Saved (sync warning: ' + r.sync_warning + ')'), r.synced ? 'ok' : 'err');
        this.form = { name: '', schedule: '0 3 * * *', command: '' };
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async toggle(job) {
      const enable = !job.enabled;
      try {
        const r = await api('/api/cron/' + job.id + '/toggle', { method: 'POST', body: { enabled: enable } });
        this.$store.app.toast(r.synced ? (enable ? 'Job enabled' : 'Job paused') : ('Sync warning: ' + r.sync_warning), r.synced ? 'ok' : 'err');
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async run(job) {
      this.runModal = { open: true, running: true, title: 'Running Cron Job…', ok: false, status: '', duration: 0, output: '', error: '' };
      try {
        const r = await api('/api/cron/' + job.id + '/run', { method: 'POST' });
        this.runModal = {
          open: true,
          running: false,
          title: `Cron Result — ${r.status} (${r.duration_ms} ms)`,
          ok: r.ok,
          status: r.status,
          duration: r.duration_ms,
          output: r.output || '',
          error: '',
        };
        await this.load();
      } catch (err) {
        this.runModal.running = false;
        this.runModal.error = err.message;
      }
    },

    openEdit(job) {
      this.editForm = { id: job.id, name: job.name, schedule: job.schedule, command: job.command, enabled: Boolean(job.enabled) };
      this.editModal = true;
    },

    async saveEdit() {
      try {
        const r = await api('/api/cron/' + this.editForm.id, {
          method: 'PUT',
          body: { name: this.editForm.name, schedule: this.editForm.schedule, command: this.editForm.command, enabled: this.editForm.enabled },
        });
        this.editModal = false;
        this.$store.app.toast(r.synced ? 'Cron job updated' : ('Sync warning: ' + r.sync_warning), r.synced ? 'ok' : 'err');
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async remove(job) {
      if (!confirm('Delete this cron job?')) return;
      try {
        const r = await api('/api/cron/' + job.id, { method: 'DELETE' });
        this.$store.app.toast(r.synced ? 'Cron job deleted' : ('Sync warning: ' + r.sync_warning), r.synced ? 'ok' : 'err');
        await this.load();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },
  }));
});
