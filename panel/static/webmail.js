/* Native 3-pane webmail UI (Alpine.js). */

document.addEventListener('alpine:init', () => {
  Alpine.data('webmailView', () => ({
    loading: false,
    error: '',
    accounts: [],
    address: '',
    folders: [],
    folder: 'Inbox',
    messages: [],
    total: 0,
    offset: 0,
    search: '',
    uid: '',
    msg: null,
    mode: 'html',
    pwCache: {},
    compose: { open: false, to: '', cc: '', subject: '', body: '', password: '', inReplyTo: '', refs: '' },

    fmtDate(d) {
      if (!d) return '';
      const dt = new Date(d);
      if (isNaN(dt)) return d.slice(0, 16);
      const now = new Date();
      if (dt.toDateString() === now.toDateString()) return dt.toTimeString().slice(0, 5);
      return dt.toISOString().slice(5, 10);
    },

    attachmentUrl(idx) {
      return `/panel/api/webmail/attachment?address=${encodeURIComponent(this.address)}&folder=${encodeURIComponent(this.folder)}&uid=${encodeURIComponent(this.msg?.uid || '')}&idx=${idx}`;
    },

    async open(preferredAddr = '') {
      this.loading = true;
      this.error = '';
      this.folder = 'Inbox';
      this.offset = 0;
      this.search = '';
      this.uid = '';
      this.msg = null;
      try {
        const accRes = await api('/api/webmail/accounts');
        this.accounts = accRes.accounts;
        if (!this.accounts.length) return;
        if (preferredAddr && this.accounts.some((a) => a.address === preferredAddr)) {
          this.address = preferredAddr;
        } else if (!this.address || !this.accounts.some((a) => a.address === this.address)) {
          this.address = this.accounts[0].address;
        }
        await this.loadFoldersAndList(false);
      } catch (err) {
        this.error = err.message;
      } finally {
        this.loading = false;
      }
    },

    async loadFoldersAndList(preserveMsg = false) {
      if (!this.address) return;
      try {
        const [fRes, mRes] = await Promise.all([
          api(`/api/webmail/folders?address=${encodeURIComponent(this.address)}`),
          api(`/api/webmail/messages?address=${encodeURIComponent(this.address)}&folder=${encodeURIComponent(this.folder)}&offset=${this.offset}&search=${encodeURIComponent(this.search)}`),
        ]);
        this.folders = fRes.folders;
        this.messages = mRes.messages;
        this.total = mRes.total;
        if (!preserveMsg) {
          this.uid = '';
          this.msg = null;
        }
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    switchFolder(name) {
      this.folder = name;
      this.offset = 0;
      this.loadFoldersAndList(false);
    },

    async openMsg(uid) {
      this.uid = uid;
      try {
        const m = await api(`/api/webmail/message?address=${encodeURIComponent(this.address)}&folder=${encodeURIComponent(this.folder)}&uid=${encodeURIComponent(uid)}`);
        this.msg = m;
        this.mode = m.html_body ? 'html' : 'text';
        const found = this.messages.find((x) => x.uid === uid);
        if (found && !found.seen) {
          found.seen = true;
          const fl = this.folders.find((f) => f.name === this.folder);
          if (fl && fl.unread > 0) fl.unread--;
        }
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async toggleFlag(uid, flag, value) {
      try {
        await api('/api/webmail/flags', {
          method: 'POST',
          body: { address: this.address, folder: this.folder, uid, flag, value },
        });
        await this.loadFoldersAndList(flag === '\\Flagged');
        if (this.msg && this.msg.uid === uid) {
          if (value && !this.msg.flags.includes(flag)) this.msg.flags.push(flag);
          if (!value) this.msg.flags = this.msg.flags.filter((f) => f !== flag);
        }
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async moveMsg(uid, dest) {
      try {
        await api('/api/webmail/move', {
          method: 'POST',
          body: { address: this.address, folder: this.folder, uid, dest },
        });
        this.$store.app.toast('Moved to ' + dest);
        await this.loadFoldersAndList(false);
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async deleteMsg(uid) {
      const permanent = this.folder === 'Trash';
      if (permanent && !confirm('Permanently delete this message?')) return;
      try {
        await api('/api/webmail/delete', {
          method: 'POST',
          body: { address: this.address, folder: this.folder, uid },
        });
        this.$store.app.toast(permanent ? 'Deleted permanently' : 'Moved to Trash');
        await this.loadFoldersAndList(false);
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    openCompose(kind = 'new') {
      const m = this.msg;
      let to = '';
      let subject = '';
      let body = '';
      let inReplyTo = '';
      let refs = '';
      if (kind === 'reply' && m) {
        to = m.from;
        subject = /^re:/i.test(m.subject) ? m.subject : 'Re: ' + m.subject;
        inReplyTo = m.message_id || '';
        refs = [m.references, m.message_id].filter(Boolean).join(' ');
        body = `\n\n--- On ${m.date}, ${m.from} wrote ---\n` + (m.text_body || '').split('\n').map((l) => '> ' + l).join('\n');
      } else if (kind === 'forward' && m) {
        subject = /^fwd:/i.test(m.subject) ? m.subject : 'Fwd: ' + m.subject;
        body = `\n\n--- Forwarded message ---\nFrom: ${m.from}\nDate: ${m.date}\nSubject: ${m.subject}\n\n${m.text_body || ''}`;
      }
      this.compose = {
        open: true,
        to,
        cc: '',
        subject,
        body,
        password: this.pwCache[this.address] || '',
        inReplyTo,
        refs,
      };
    },

    async saveDraft() {
      try {
        await api('/api/webmail/draft', {
          method: 'POST',
          body: {
            address: this.address,
            to: this.compose.to,
            cc: this.compose.cc,
            subject: this.compose.subject,
            body: this.compose.body,
          },
        });
        this.compose.open = false;
        this.$store.app.toast('Saved to Drafts');
        await this.loadFoldersAndList(true);
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async send() {
      if (!this.compose.password) return this.$store.app.toast('Enter the mailbox password to send', 'err');
      try {
        await api('/api/webmail/send', {
          method: 'POST',
          body: {
            address: this.address,
            password: this.compose.password,
            to: this.compose.to,
            cc: this.compose.cc,
            subject: this.compose.subject,
            body: this.compose.body,
            in_reply_to: this.compose.inReplyTo,
            references: this.compose.refs,
          },
        });
        this.pwCache[this.address] = this.compose.password;
        this.compose.open = false;
        this.$store.app.toast('Email sent!');
        await this.loadFoldersAndList(true);
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },
  }));
});
