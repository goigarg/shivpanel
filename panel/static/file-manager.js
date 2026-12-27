/* File Manager: browsing, editor, image preview, streaming uploads, zip & unzip (Alpine.js). */

document.addEventListener('alpine:init', () => {
  Alpine.data('fileManagerView', () => ({
    loading: false,
    error: '',
    domain: '',
    dir: 'public',
    entries: [],
    selected: [],
    filter: '',
    dragOver: false,

    progress: { show: false, label: '', pct: 0, pctText: '' },
    newFileModal: { open: false, name: '' },
    newFolderModal: { open: false, name: '' },
    editor: { open: false, path: '', dir: '', content: '' },
    preview: { open: false, name: '', url: '' },
    unzipModal: { open: false, path: '', name: '', parent: '', folderName: '', subDest: '', dest: '', deleteAfter: false },
    upZipModal: { open: false, file: null, name: '', size: 0, folderName: '', subDest: '', dest: '', deleteZip: true },

    get breadcrumbs() {
      const segs = this.dir.split('/').filter(Boolean);
      return segs.map((name, i) => ({ name, path: segs.slice(0, i + 1).join('/') }));
    },
    get parentDir() {
      const segs = this.dir.split('/').filter(Boolean);
      return segs.length > 1 ? segs.slice(0, -1).join('/') : '';
    },
    get filteredEntries() {
      const q = this.filter.trim().toLowerCase();
      return q ? this.entries.filter((e) => e.name.toLowerCase().includes(q)) : this.entries;
    },
    get allSelected() {
      return this.entries.length > 0 && this.selected.length === this.entries.length;
    },
    get editorStats() {
      const lines = this.editor.content.split('\n').length;
      return `${lines} lines · ${fmtBytes(new Blob([this.editor.content]).size)}`;
    },

    icon(en) {
      if (en.is_dir) return '📁';
      const ext = (en.name.split('.').pop() || '').toLowerCase();
      if (ext === 'php') return '🐘';
      if (['html', 'htm'].includes(ext)) return '🌐';
      if (['css', 'scss'].includes(ext)) return '🎨';
      if (['js', 'mjs', 'ts'].includes(ext)) return '⚡';
      if (en.is_image) return '🖼';
      if (en.is_zip) return '🗜';
      if (['json', 'xml', 'yml', 'yaml', 'sql', 'env', 'conf', 'ini'].includes(ext)) return '⚙️';
      return '📄';
    },

    fmtTime(ts) {
      return ts ? new Date(ts * 1000).toISOString().slice(0, 16).replace('T', ' ') : '—';
    },

    toggleOne(path, on) {
      if (on && !this.selected.includes(path)) this.selected.push(path);
      if (!on) this.selected = this.selected.filter((p) => p !== path);
    },

    toggleAll(on) {
      this.selected = on ? this.entries.map((e) => e.path) : [];
    },

    async open(domain, rel = 'public') {
      if (!domain) return;
      this.loading = true;
      this.error = '';
      this.domain = domain;
      this.selected = [];
      try {
        const d = await api(`/api/sites/${encodeURIComponent(domain)}/files?path=${encodeURIComponent(rel)}`);
        this.dir = d.path;
        this.entries = d.entries;
        this.filter = '';
      } catch (err) {
        this.error = err.message;
      } finally {
        this.loading = false;
      }
    },

    createNewFile() {
      const name = this.newFileModal.name.trim();
      if (!name) return;
      this.newFileModal.open = false;
      const rel = (this.dir ? this.dir + '/' : '') + name;
      this.openEditor(rel, true);
    },

    async createNewFolder() {
      const name = this.newFolderModal.name.trim();
      if (!name) return;
      try {
        await api(`/api/sites/${encodeURIComponent(this.domain)}/mkdir`, {
          method: 'POST',
          body: { path: (this.dir ? this.dir + '/' : '') + name },
        });
        this.newFolderModal.open = false;
        this.$store.app.toast('Folder created: ' + name);
        await this.open(this.domain, this.dir);
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async openEditor(rel, isNew) {
      if (!rel || rel.endsWith('/')) return;
      let content = '';
      if (!isNew) {
        try {
          content = (await api(`/api/sites/${encodeURIComponent(this.domain)}/file?path=${encodeURIComponent(rel)}`)).content;
        } catch (err) {
          return this.$store.app.toast(err.message, 'err');
        }
      }
      const dir = rel.includes('/') ? rel.split('/').slice(0, -1).join('/') : '';
      this.editor = { open: true, path: rel, dir, content };
    },

    insertTab(e) {
      const ta = e.target;
      const s = ta.selectionStart;
      const end = ta.selectionEnd;
      this.editor.content = this.editor.content.slice(0, s) + '  ' + this.editor.content.slice(end);
      this.$nextTick(() => { ta.selectionStart = ta.selectionEnd = s + 2; });
    },

    async saveEditor(shouldClose) {
      try {
        await api(`/api/sites/${encodeURIComponent(this.domain)}/file`, {
          method: 'PUT',
          body: { path: this.editor.path, content: this.editor.content },
        });
        this.$store.app.toast('Saved ' + this.editor.path);
        if (shouldClose) {
          this.editor.open = false;
          await this.open(this.domain, this.editor.dir);
        }
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    openPreview(rel, name) {
      this.preview = {
        open: true,
        name,
        url: `/panel/api/sites/${encodeURIComponent(this.domain)}/download?path=${encodeURIComponent(rel)}&inline=1`,
      };
    },

    async rename(en) {
      const parent = en.path.includes('/') ? en.path.split('/').slice(0, -1).join('/') : '';
      const to = prompt('New name / relative path:', en.name);
      if (!to || to === en.name) return;
      const dst = to.includes('/') ? to : (parent ? parent + '/' + to : to);
      try {
        await api(`/api/sites/${encodeURIComponent(this.domain)}/rename`, { method: 'POST', body: { from: en.path, to: dst } });
        this.$store.app.toast('Renamed to ' + dst);
        await this.open(this.domain, this.dir);
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async copy(en) {
      const parent = en.path.includes('/') ? en.path.split('/').slice(0, -1).join('/') : '';
      const suggested = en.name.includes('.') ? en.name.replace(/(\.[^.]+)$/, '-copy$1') : en.name + '-copy';
      const to = prompt('Copy destination name / relative path:', suggested);
      if (!to) return;
      const dst = to.includes('/') ? to : (parent ? parent + '/' + to : to);
      try {
        await api(`/api/sites/${encodeURIComponent(this.domain)}/copy`, { method: 'POST', body: { from: en.path, to: dst } });
        this.$store.app.toast('Copied to ' + dst);
        await this.open(this.domain, this.dir);
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async chmod(en) {
      const m = prompt('Permissions (octal, e.g. 644 for files, 755 for dirs/scripts):', en.mode.replace(/^0/, ''));
      if (!m) return;
      try {
        const r = await api(`/api/sites/${encodeURIComponent(this.domain)}/chmod`, { method: 'POST', body: { path: en.path, mode: m.trim() } });
        this.$store.app.toast('Permissions updated to ' + r.mode);
        await this.open(this.domain, this.dir);
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async remove(path) {
      if (!confirm('Delete ' + path + '?')) return;
      try {
        await api(`/api/sites/${encodeURIComponent(this.domain)}/file?path=${encodeURIComponent(path)}`, { method: 'DELETE' });
        this.$store.app.toast('Deleted');
        await this.open(this.domain, this.dir);
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    openUnzip(en) {
      const parent = en.path.includes('/') ? en.path.split('/').slice(0, -1).join('/') : '';
      const folderName = en.name.replace(/\.zip$/i, '') || 'extracted';
      const subDest = parent ? `${parent}/${folderName}` : folderName;
      this.unzipModal = { open: true, path: en.path, name: en.name, parent, folderName, subDest, dest: parent, deleteAfter: false };
    },

    async submitUnzip() {
      try {
        const r = await api(`/api/sites/${encodeURIComponent(this.domain)}/unzip`, {
          method: 'POST',
          body: { path: this.unzipModal.path, dest: this.unzipModal.dest.trim(), delete_after: this.unzipModal.deleteAfter },
        });
        this.unzipModal.open = false;
        this.$store.app.toast(`Extracted ${r.extracted} file(s)` + (r.deleted_zip ? ' & removed zip' : ''));
        await this.open(this.domain, r.dest || this.dir);
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    openUploadZip(file) {
      if (!file) return;
      if (!file.name.toLowerCase().endsWith('.zip')) return this.$store.app.toast('Please choose a .zip file', 'err');
      if (file.size > 50 * 1024 * 1024) return this.$store.app.toast(`${file.name} exceeds 50 MB limit`, 'err');
      const folderName = file.name.replace(/\.zip$/i, '') || 'extracted';
      const subDest = this.dir ? `${this.dir}/${folderName}` : folderName;
      this.upZipModal = { open: true, file, name: file.name, size: file.size, folderName, subDest, dest: this.dir, deleteZip: true };
    },

    async submitUploadZip() {
      const { file, dest, deleteZip } = this.upZipModal;
      this.upZipModal.open = false;
      try {
        const targetPath = (this.dir ? this.dir + '/' : '') + file.name;
        const r = await this.streamUpload(targetPath, file, { unzip: true, delete_zip: deleteZip, dest: dest.trim() });
        this.$store.app.toast(`Uploaded & extracted ${r.extracted} file(s)` + (r.deleted_zip ? '' : ' (kept zip)'));
        await this.open(this.domain, dest.trim() || this.dir);
      } catch (err) {
        this.$store.app.toast(`${file.name}: ${err.message}`, 'err');
        await this.open(this.domain, this.dir);
      }
    },

    streamUpload(relPath, file, opts = {}) {
      const params = new URLSearchParams({ path: relPath });
      if (opts.unzip) params.set('unzip', '1');
      if (opts.delete_zip) params.set('delete_zip', '1');
      if (opts.dest) params.set('dest', opts.dest);
      return new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open('POST', `/panel/api/sites/${encodeURIComponent(this.domain)}/upload?${params.toString()}`);
        xhr.withCredentials = true;
        xhr.setRequestHeader('X-Panel-CSRF', '1');
        xhr.setRequestHeader('Content-Type', 'application/octet-stream');
        xhr.upload.onprogress = (e) => {
          if (e.lengthComputable && e.total > 0) {
            const pct = Math.min(100, Math.round((e.loaded / e.total) * 100));
            this.progress = { show: true, label: `Uploading ${file.name} (${fmtBytes(e.loaded)} / ${fmtBytes(e.total)})`, pct, pctText: pct + '%' };
          } else {
            this.progress = { show: true, label: `Uploading ${file.name}…`, pct: 100, pctText: '…' };
          }
        };
        xhr.upload.onload = () => {
          if (opts.unzip) this.progress = { show: true, label: `Extracting ${file.name}…`, pct: 100, pctText: 'unzip' };
        };
        xhr.onload = () => {
          this.progress.show = false;
          let data = {};
          try { data = JSON.parse(xhr.responseText || '{}'); } catch { data = { error: xhr.statusText }; }
          if (xhr.status === 401) { this.$store.app.view = 'login'; return reject(new Error('Unauthorized')); }
          if (xhr.status >= 200 && xhr.status < 300) return resolve(data);
          reject(new Error(data.error || ('HTTP ' + xhr.status)));
        };
        xhr.onerror = () => { this.progress.show = false; reject(new Error('Network error during upload')); };
        xhr.send(file);
      });
    },

    async uploadFiles(fileList) {
      const files = Array.from(fileList || []);
      if (!files.length) return;
      let ok = 0;
      for (const file of files) {
        if (file.size > 50 * 1024 * 1024) {
          this.$store.app.toast(`${file.name} exceeds 50 MB limit`, 'err');
          continue;
        }
        try {
          await this.streamUpload((this.dir ? this.dir + '/' : '') + file.name, file);
          ok++;
        } catch (err) {
          this.$store.app.toast(`${file.name}: ${err.message}`, 'err');
        }
      }
      if (ok) this.$store.app.toast(`Uploaded ${ok} file(s)`);
      await this.open(this.domain, this.dir);
    },

    async zipSelected() {
      if (!this.selected.length) return;
      const name = prompt('Archive filename:', 'archive.zip');
      if (!name) return;
      try {
        const r = await api(`/api/sites/${encodeURIComponent(this.domain)}/zip`, {
          method: 'POST',
          body: { dir: this.dir, name, paths: this.selected },
        });
        this.$store.app.toast('Created ' + r.name);
        await this.open(this.domain, this.dir);
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async deleteSelected() {
      if (!this.selected.length) return;
      if (!confirm(`Delete ${this.selected.length} selected item(s)?`)) return;
      try {
        const r = await api(`/api/sites/${encodeURIComponent(this.domain)}/delete-batch`, {
          method: 'POST',
          body: { paths: this.selected },
        });
        this.$store.app.toast(`Deleted ${r.deleted} item(s)`);
        await this.open(this.domain, this.dir);
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },
  }));
});
