/* SQLite Databases list & phpMyAdmin-style editor (Alpine.js). */

document.addEventListener('alpine:init', () => {
  Alpine.data('databasesView', () => ({
    loading: false,
    dbDir: '/srv/databases',
    databases: [],
    newDbName: '',

    activeDb: '',
    dbSize: 0,
    tables: [],
    table: '',
    view: 'browse',
    paneError: '',

    columns: [],
    rows: [],
    total: 0,
    limit: 50,
    offset: 0,
    search: '',
    sort: '',
    dir: 'asc',

    schema: null,
    newCol: { name: '', type: 'TEXT', default: '' },

    sqlText: '',
    sqlResult: { ran: false, columns: [], rows: [], changes: 0, ms: 0, truncated: false, error: '' },

    rowModal: { open: false, mode: 'insert', rowid: -1, fields: [] },
    tableModal: { open: false, name: '', columns: [] },

    get sampleTable() {
      return this.table || this.tables[0]?.name || '';
    },
    get rangeText() {
      const from = this.total ? this.offset + 1 : 0;
      const to = Math.min(this.total, this.offset + this.rows.length);
      return `${from}–${to} of ${this.total}`;
    },

    async loadList() {
      this.loading = true;
      try {
        const d = await api('/api/dbs');
        this.databases = d.databases;
        this.dbDir = d.dir;
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      } finally {
        this.loading = false;
      }
    },

    async createDb() {
      try {
        await api('/api/dbs', { method: 'POST', body: { name: this.newDbName } });
        this.newDbName = '';
        this.$store.app.toast('Created database');
        await this.loadList();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async removeDb(name) {
      if (!confirm('Permanently delete SQLite database "' + name + '"?')) return;
      try {
        await api('/api/dbs/' + encodeURIComponent(name), { method: 'DELETE' });
        this.$store.app.toast('Deleted ' + name);
        await this.loadList();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async openDb(name, table = '', view = 'browse') {
      this.paneError = '';
      this.rowModal.open = false;
      this.tableModal.open = false;
      try {
        const d = await api('/api/dbs/' + encodeURIComponent(name) + '/tables');
        const chosen = table && d.tables.some((t) => t.name === table)
          ? table
          : (d.tables[0]?.name || '');
        this.activeDb = d.name;
        this.dbSize = d.size || 0;
        this.tables = d.tables;
        this.table = chosen;
        this.view = chosen ? view : 'sql';
        this.offset = 0;
        this.search = '';
        this.sort = '';
        this.dir = 'asc';
        if (!this.sqlText || !this.sqlText.includes(this.sampleTable)) {
          this.sqlText = this.sampleTable
            ? `SELECT * FROM "${this.sampleTable}" LIMIT 50;`
            : 'CREATE TABLE users (\n  id INTEGER PRIMARY KEY AUTOINCREMENT,\n  name TEXT NOT NULL,\n  email TEXT UNIQUE\n);';
        }
        await this.loadPane();
      } catch (err) {
        this.paneError = err.message;
        this.$store.app.toast(err.message, 'err');
      }
    },

    selectTable(name) {
      this.table = name;
      this.offset = 0;
      this.search = '';
      this.sort = '';
      this.dir = 'asc';
      if (this.view === 'sql' && !name) this.view = 'browse';
      this.loadPane();
    },

    switchView(view) {
      this.view = view;
      this.loadPane();
    },

    async loadPane() {
      this.paneError = '';
      if (this.view === 'browse' && this.table) return this.loadBrowse();
      if (this.view === 'structure' && this.table) return this.loadStructure();
    },

    async loadBrowse() {
      try {
        const qs = new URLSearchParams({
          limit: String(this.limit),
          offset: String(this.offset),
          search: this.search,
          sort: this.sort,
          dir: this.dir,
        });
        const r = await api(`/api/dbs/${encodeURIComponent(this.activeDb)}/table/${encodeURIComponent(this.table)}/rows?${qs}`);
        this.columns = r.columns;
        this.rows = r.rows;
        this.total = r.total;
      } catch (err) {
        this.paneError = err.message;
      }
    },

    async loadStructure() {
      try {
        const s = await api(`/api/dbs/${encodeURIComponent(this.activeDb)}/table/${encodeURIComponent(this.table)}/schema`);
        this.schema = s;
        this.columns = s.columns;
      } catch (err) {
        this.paneError = err.message;
      }
    },

    sortBy(col) {
      if (this.sort === col) this.dir = this.dir === 'asc' ? 'desc' : 'asc';
      else { this.sort = col; this.dir = 'asc'; }
      this.offset = 0;
      this.loadBrowse();
    },

    async runSql() {
      const t0 = performance.now();
      this.sqlResult = { ran: false, columns: [], rows: [], changes: 0, ms: 0, truncated: false, error: '' };
      try {
        const r = await api('/api/dbs/' + encodeURIComponent(this.activeDb) + '/query', {
          method: 'POST',
          body: { sql: this.sqlText },
        });
        const ms = Math.round(performance.now() - t0);
        this.sqlResult = { ran: true, columns: r.columns, rows: r.rows, changes: r.changes, ms, truncated: r.truncated, error: '' };
        if (!r.columns.length) {
          const refreshed = await api('/api/dbs/' + encodeURIComponent(this.activeDb) + '/tables');
          this.tables = refreshed.tables;
          this.dbSize = refreshed.size || this.dbSize;
        }
      } catch (err) {
        this.sqlResult = { ran: true, columns: [], rows: [], changes: 0, ms: 0, truncated: false, error: err.message };
      }
    },

    openRowModal(mode, rowIdx = -1) {
      const isEdit = mode === 'edit';
      const existing = isEdit ? this.rows[rowIdx] : null;
      this.rowModal = {
        open: true,
        mode,
        rowid: isEdit ? existing.rowid : -1,
        fields: this.columns.map((col, i) => {
          const raw = isEdit ? existing.values[i] : (col.default !== null ? col.default : '');
          const isNull = isEdit && existing.values[i] === null;
          const isBlob = typeof raw === 'string' && raw.startsWith('<BLOB ');
          return {
            name: col.name,
            type: col.type || 'ANY',
            pk: col.pk,
            isNull,
            isBlob,
            value: isNull ? '' : raw,
            autoHint: col.pk && (col.type || '').toUpperCase() === 'INTEGER' && !isEdit ? '(auto)' : '',
          };
        }),
      };
    },

    async submitRow() {
      const values = {};
      for (const f of this.rowModal.fields) {
        if (f.isBlob) continue;
        if (f.isNull) values[f.name] = null;
        else if (this.rowModal.mode === 'insert' && f.pk && f.type.toUpperCase() === 'INTEGER' && f.value === '') continue;
        else values[f.name] = f.value;
      }
      try {
        const url = `/api/dbs/${encodeURIComponent(this.activeDb)}/table/${encodeURIComponent(this.table)}/rows`;
        if (this.rowModal.mode === 'edit') {
          await api(url, { method: 'PUT', body: { rowid: this.rowModal.rowid, values } });
          this.$store.app.toast('Row updated');
        } else {
          await api(url, { method: 'POST', body: { values } });
          this.$store.app.toast('Row inserted');
        }
        this.rowModal.open = false;
        await this.openDb(this.activeDb, this.table, 'browse');
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async deleteRow(rowid) {
      if (!confirm('Delete this row?')) return;
      try {
        await api(`/api/dbs/${encodeURIComponent(this.activeDb)}/table/${encodeURIComponent(this.table)}/rows`, {
          method: 'DELETE',
          body: { rowid },
        });
        this.$store.app.toast('Row deleted');
        await this.openDb(this.activeDb, this.table, 'browse');
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    openNewTable() {
      this.tableModal = {
        open: true,
        name: '',
        columns: [
          { name: 'id', type: 'INTEGER', pk: true, autoincrement: true, notnull: false },
          { name: 'name', type: 'TEXT', pk: false, autoincrement: false, notnull: true },
        ],
      };
    },

    async submitNewTable() {
      try {
        await api(`/api/dbs/${encodeURIComponent(this.activeDb)}/tables`, {
          method: 'POST',
          body: { name: this.tableModal.name.trim(), columns: this.tableModal.columns },
        });
        const name = this.tableModal.name.trim();
        this.tableModal.open = false;
        this.$store.app.toast('Created table ' + name);
        await this.openDb(this.activeDb, name, 'structure');
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async addColumn() {
      try {
        await api(`/api/dbs/${encodeURIComponent(this.activeDb)}/table/${encodeURIComponent(this.table)}/column`, {
          method: 'POST',
          body: { name: this.newCol.name.trim(), type: this.newCol.type, default: this.newCol.default.trim() },
        });
        this.newCol = { name: '', type: 'TEXT', default: '' };
        this.$store.app.toast('Column added');
        await this.loadStructure();
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async dropTable(table) {
      if (!confirm(`Permanently DROP table "${table}" and all its rows?`)) return;
      try {
        await api(`/api/dbs/${encodeURIComponent(this.activeDb)}/table/${encodeURIComponent(table)}`, { method: 'DELETE' });
        this.$store.app.toast('Dropped table ' + table);
        await this.openDb(this.activeDb, '', 'browse');
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },

    async importSql(file) {
      if (!file) return;
      if (file.size > 5 * 1024 * 1024) return this.$store.app.toast('SQL import exceeds 5 MB limit', 'err');
      if (!confirm(`Execute SQL script "${file.name}" against ${this.activeDb}.db?`)) return;
      try {
        const sql = await file.text();
        await api(`/api/dbs/${encodeURIComponent(this.activeDb)}/import`, { method: 'POST', body: { sql } });
        this.$store.app.toast('Imported ' + file.name);
        await this.openDb(this.activeDb, this.table, 'browse');
      } catch (err) {
        this.$store.app.toast(err.message, 'err');
      }
    },
  }));
});
