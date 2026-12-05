<template>
  <div class="not-found-page">
    <header class="page-head reveal">
      <div>
        <h1>GitHub 404 Check</h1>
        <p class="text-muted">
          Manually scan imported GitHub repositories for HTTP 404 responses and review apps ready for manual deletion.
        </p>
      </div>
    </header>

    <div class="toolbar reveal" :style="{ animationDelay: '50ms' }">
      <button
        type="button"
        class="btn btn-primary btn-sm"
        :disabled="checking || deletingAll || pendingCount === 0"
        @click="run404Check('pending', 100)"
      >
        {{ checking && activeScope === 'pending' ? 'Checking batch…' : `Check next 100 (${pendingCount} pending)` }}
      </button>
      <button
        v-if="errorCount > 0"
        type="button"
        class="btn btn-ghost btn-sm"
        :disabled="checking || deletingAll"
        @click="run404Check('errors', 0)"
      >
        {{ checking && activeScope === 'errors' ? 'Retrying errors…' : `Retry errors (${errorCount})` }}
      </button>
      <button
        type="button"
        class="btn btn-ghost btn-sm"
        :disabled="checking || deletingAll"
        @click="run404Check('all', 0)"
      >
        {{ checking && activeScope === 'all' ? 'Scanning all…' : 'Full scan (all)' }}
      </button>
      <button
        v-if="checking"
        type="button"
        class="btn btn-danger btn-sm"
        @click="stopCheck"
      >
        Stop
      </button>
      <button
        v-else
        type="button"
        class="btn btn-ghost btn-sm"
        :disabled="loading"
        @click="loadNotFoundApps"
      >
        {{ loading ? 'Refreshing…' : 'Refresh' }}
      </button>
      <button
        v-if="notFoundApps.length > 0"
        type="button"
        class="btn btn-danger btn-sm"
        :disabled="deletingAll || checking"
        @click="deleteAllNotFound"
      >
        {{ deletingAll ? 'Deleting…' : `Delete all 404 (${notFoundApps.length})` }}
      </button>
    </div>

    <div class="summary-strip reveal" :style="{ animationDelay: '70ms' }">
      <span class="badge mono">Total: {{ totalGithubImports }}</span>
      <span class="badge badge-success mono">OK: {{ okCount }}</span>
      <span class="badge badge-danger-soft mono">404: {{ notFoundApps.length }}</span>
      <span class="badge badge-warning mono">Errors: {{ errorCount }}</span>
      <span class="badge mono">Unchecked: {{ uncheckedCount }}</span>
      <span v-if="lastCheckedAt" class="last-checked text-muted">
        Last check: {{ formatDate(lastCheckedAt) }}
      </span>
    </div>

    <div v-if="checking" class="progress-card reveal" aria-live="polite">
      <div class="progress-head">
        <div class="progress-title">
          <span class="pulse-dot" aria-hidden="true"></span>
          Scanning GitHub repositories…
        </div>
        <div class="progress-numbers mono">
          <strong>{{ progress.checked }}</strong> / {{ progress.total || totalGithubImports }}
          <span class="progress-pct">({{ progressPercent }}%)</span>
        </div>
      </div>

      <div
        class="progress-track"
        role="progressbar"
        :aria-valuenow="progress.checked"
        :aria-valuemin="0"
        :aria-valuemax="progress.total || totalGithubImports"
      >
        <div class="progress-fill" :style="{ width: `${progressPercent}%` }"></div>
      </div>

      <div class="progress-foot">
        <div class="progress-pills">
          <span class="badge badge-success mono">OK: {{ progress.ok }}</span>
          <span class="badge badge-danger-soft mono">404: {{ progress.notFound }}</span>
          <span class="badge badge-warning mono">Errors: {{ progress.errors }}</span>
        </div>
        <span class="progress-remaining mono">
          {{ remainingCount }} remaining
        </span>
      </div>
    </div>

    <div v-if="statusBanner" class="status-banner" :class="statusBanner.type">
      {{ statusBanner.message }}
    </div>

    <div v-if="notFoundApps.length" class="list-toolbar reveal">
      <div class="search-wrap">
        <svg class="search-icon" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round">
          <circle cx="11" cy="11" r="7" />
          <path d="m21 21-4.3-4.3" />
        </svg>
        <input
          v-model="searchQuery"
          type="search"
          class="search-input"
          placeholder="Search 404 apps by name, repo or URL…"
        />
      </div>
      <span class="list-count">{{ filteredApps.length }} of {{ notFoundApps.length }}</span>
    </div>

    <div v-if="loading" class="empty-state">Loading 404 report…</div>
    <div v-else-if="notFoundApps.length === 0" class="empty-state">
      No GitHub repositories currently flagged as 404 Not Found.
    </div>
    <div v-else-if="filteredApps.length === 0" class="empty-state">
      No 404 apps match your search.
    </div>

    <div v-else class="repos-list">
      <div v-for="app in filteredApps" :key="app.id" class="repo-item reveal">
        <div class="repo-info">
          <div class="repo-name">{{ app.title }}</div>
          <a
            :href="app.source_url"
            target="_blank"
            rel="noopener noreferrer"
            class="repo-url mono"
          >
            {{ app.source_url }}
          </a>
          <div class="repo-meta">
            <span class="badge badge-danger-soft">404 Not Found</span>
            <span class="badge">{{ app.repo_full_name }}</span>
            <span class="badge mono">{{ app.app_id }}</span>
            <span class="meta-date">Checked: {{ formatDate(app.last_checked_at) }}</span>
          </div>
        </div>
        <div class="repo-actions">
          <button
            type="button"
            class="btn btn-ghost btn-sm"
            :disabled="busyMap[app.id] || deletingAll"
            @click="recheckApp(app)"
          >
            {{ busyMap[app.id] === 'recheck' ? 'Checking…' : 'Re-check' }}
          </button>
          <button
            type="button"
            class="btn btn-danger btn-sm"
            :disabled="busyMap[app.id] || deletingAll"
            @click="deleteApp(app)"
          >
            {{ busyMap[app.id] === 'delete' ? 'Deleting…' : 'Delete' }}
          </button>
        </div>
      </div>
    </div>
  </div>
</template>

<script>
import axios from 'axios'

export default {
  name: 'GitHubNotFound',
  data() {
    return {
      notFoundApps: [],
      totalGithubImports: 0,
      okCount: 0,
      errorCount: 0,
      uncheckedCount: 0,
      lastCheckedAt: null,
      loading: false,
      checking: false,
      activeScope: null,
      abortController: null,
      deletingAll: false,
      searchQuery: '',
      statusBanner: null,
      busyMap: {},
      progress: {
        checked: 0,
        total: 0,
        ok: 0,
        notFound: 0,
        errors: 0
      }
    }
  },
  computed: {
    pendingCount() {
      return (this.uncheckedCount || 0) + (this.errorCount || 0)
    },
    progressPercent() {
      const total = this.progress.total
      if (!total) return 0
      return Math.min(100, Math.round((this.progress.checked / total) * 100))
    },
    remainingCount() {
      const total = this.progress.total
      return Math.max(0, total - this.progress.checked)
    },
    filteredApps() {
      const q = this.searchQuery.trim().toLowerCase()
      if (!q) return this.notFoundApps
      return this.notFoundApps.filter(app =>
        (app.title || '').toLowerCase().includes(q) ||
        (app.repo_full_name || '').toLowerCase().includes(q) ||
        (app.source_url || '').toLowerCase().includes(q) ||
        (app.app_id || '').toLowerCase().includes(q)
      )
    }
  },
  mounted() {
    this.loadNotFoundApps()
  },
  methods: {
    emitCountUpdate() {
      window.dispatchEvent(
        new CustomEvent('github-404-updated', {
          detail: { count: this.notFoundApps.length }
        })
      )
    },
    async loadNotFoundApps() {
      this.loading = true
      try {
        const { data } = await axios.get('/api/imports/github/not-found')
        this.notFoundApps = data.apps || []
        this.totalGithubImports = data.total_github_imports || 0
        this.okCount = data.ok_count || 0
        this.errorCount = data.error_count || 0
        this.uncheckedCount = data.unchecked_count || 0
        this.lastCheckedAt = data.last_checked_at || null
        this.emitCountUpdate()
      } catch (error) {
        console.error('Error loading 404 apps:', error)
        this.statusBanner = {
          type: 'error',
          message: error.response?.data?.detail || 'Failed to load 404 report.'
        }
      } finally {
        this.loading = false
      }
    },
    stopCheck() {
      if (this.abortController) {
        this.abortController.abort()
      }
    },
    async run404Check(scope = 'pending', limit = 100) {
      this.checking = true
      this.activeScope = scope
      this.statusBanner = null
      this.abortController = new AbortController()
      this.progress = {
        checked: 0,
        total: 0,
        ok: 0,
        notFound: 0,
        errors: 0
      }

      try {
        const params = new URLSearchParams({ scope, limit: String(limit) })
        const response = await fetch(`/api/imports/github/check-404/stream?${params.toString()}`, {
          method: 'POST',
          signal: this.abortController.signal
        })
        if (!response.ok || !response.body) {
          throw new Error(`HTTP ${response.status}`)
        }

        const reader = response.body.getReader()
        const decoder = new TextDecoder()
        let buffer = ''
        let finalPayload = null

        const processLine = (line) => {
          const trimmed = line.trim()
          if (!trimmed) return
          const event = JSON.parse(trimmed)
          if (event.type === 'start') {
            this.progress.total = event.total || 0
          } else if (event.type === 'progress') {
            this.progress = {
              checked: event.checked ?? this.progress.checked,
              total: event.total ?? this.progress.total,
              ok: event.ok ?? this.progress.ok,
              notFound: event.not_found ?? this.progress.notFound,
              errors: event.errors ?? this.progress.errors
            }
          } else if (event.type === 'done') {
            finalPayload = event
            this.progress = {
              checked: event.checked ?? this.progress.total,
              total: event.checked ?? this.progress.total,
              ok: event.ok ?? this.progress.ok,
              notFound: event.not_found ?? this.progress.notFound,
              errors: event.errors ?? this.progress.errors
            }
          }
        }

        while (true) {
          const { value, done } = await reader.read()
          if (done) break
          buffer += decoder.decode(value, { stream: true })
          const lines = buffer.split('\n')
          buffer = lines.pop() || ''
          for (const line of lines) {
            processLine(line)
          }
        }
        if (buffer.trim()) {
          processLine(buffer)
        }

        if (finalPayload) {
          this.notFoundApps = finalPayload.apps || []
          this.totalGithubImports = finalPayload.total_github_imports ?? this.totalGithubImports
          this.okCount = finalPayload.ok_count ?? this.okCount
          this.errorCount = finalPayload.error_count ?? this.errorCount
          this.uncheckedCount = finalPayload.unchecked_count ?? this.uncheckedCount
          this.lastCheckedAt = finalPayload.checked_at || new Date().toISOString()
          this.emitCountUpdate()

          if (finalPayload.rate_limited) {
            this.statusBanner = {
              type: 'warning',
              message: `Paused due to GitHub rate-limiting after ${finalPayload.checked} repositories (${finalPayload.ok} OK, ${finalPayload.not_found} returned 404). Progress was saved — wait a moment and click "Check next 100" to resume.`
            }
          } else {
            const type = finalPayload.not_found > 0 || finalPayload.errors > 0 ? 'warning' : 'success'
            this.statusBanner = {
              type,
              message: `Checked ${finalPayload.checked} repositories: ${finalPayload.ok} OK, ${finalPayload.not_found} returned 404, ${finalPayload.errors} errors.`
            }
          }
        }
      } catch (error) {
        if (error?.name === 'AbortError') {
          await this.loadNotFoundApps()
          this.statusBanner = {
            type: 'warning',
            message: 'Scan stopped. Progress saved so far has been preserved.'
          }
        } else {
          console.error('Error running 404 check:', error)
          this.statusBanner = {
            type: 'error',
            message: error.message || 'Failed to check GitHub repositories.'
          }
        }
      } finally {
        this.checking = false
        this.activeScope = null
        this.abortController = null
      }
    },
    async recheckApp(app) {
      this.busyMap = { ...this.busyMap, [app.id]: 'recheck' }
      try {
        const { data } = await axios.post(`/api/imports/github/${app.id}/check-404`)
        const updated = data.import
        if (updated.repo_status === 'not_found') {
          this.notFoundApps = this.notFoundApps.map(item =>
            item.id === app.id ? updated : item
          )
          this.statusBanner = {
            type: 'warning',
            message: `${app.repo_full_name} still returns 404 Not Found.`
          }
        } else if (updated.repo_status === 'ok') {
          this.notFoundApps = this.notFoundApps.filter(item => item.id !== app.id)
          this.emitCountUpdate()
          this.statusBanner = {
            type: 'success',
            message: `${app.repo_full_name} is now reachable (200 OK) and was removed from the 404 list.`
          }
        } else {
          this.notFoundApps = this.notFoundApps.filter(item => item.id !== app.id)
          this.emitCountUpdate()
          this.statusBanner = {
            type: 'warning',
            message: `${app.repo_full_name} check returned a transient error: ${updated.last_check_error || 'unknown error'}.`
          }
        }
      } catch (error) {
        console.error('Error rechecking app:', error)
        this.statusBanner = {
          type: 'error',
          message: error.response?.data?.detail || `Failed to re-check ${app.repo_full_name}.`
        }
      } finally {
        const next = { ...this.busyMap }
        delete next[app.id]
        this.busyMap = next
      }
    },
    async deleteApp(app) {
      if (!confirm(`Delete "${app.title}" (${app.repo_full_name}) from the catalog?`)) {
        return
      }
      this.busyMap = { ...this.busyMap, [app.id]: 'delete' }
      try {
        await axios.delete(`/api/imports/github/${app.id}`)
        this.notFoundApps = this.notFoundApps.filter(item => item.id !== app.id)
        this.totalGithubImports = Math.max(0, this.totalGithubImports - 1)
        this.emitCountUpdate()
        this.statusBanner = {
          type: 'success',
          message: `Deleted "${app.title}" (${app.repo_full_name}).`
        }
      } catch (error) {
        console.error('Error deleting app:', error)
        this.statusBanner = {
          type: 'error',
          message: error.response?.data?.detail || `Failed to delete ${app.repo_full_name}.`
        }
      } finally {
        const next = { ...this.busyMap }
        delete next[app.id]
        this.busyMap = next
      }
    },
    async deleteAllNotFound() {
      const count = this.notFoundApps.length
      if (!count) return
      if (!confirm(`Permanently delete all ${count} apps whose GitHub repository returned 404?`)) {
        return
      }
      this.deletingAll = true
      try {
        const { data } = await axios.delete('/api/imports/github/not-found')
        const deleted = data.deleted || 0
        this.notFoundApps = []
        this.totalGithubImports = Math.max(0, this.totalGithubImports - deleted)
        this.emitCountUpdate()
        this.statusBanner = {
          type: 'success',
          message: `Deleted ${deleted} app(s) with 404 repositories.`
        }
      } catch (error) {
        console.error('Error deleting all 404 apps:', error)
        this.statusBanner = {
          type: 'error',
          message: error.response?.data?.detail || 'Failed to delete all 404 apps.'
        }
      } finally {
        this.deletingAll = false
      }
    },
    formatDate(isoString) {
      if (!isoString) return 'Never'
      const date = new Date(isoString)
      return date.toLocaleString('it-IT', {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit'
      })
    }
  }
}
</script>

<style scoped>
.not-found-page {
  display: grid;
  gap: 1.25rem;
}

.page-head h1 {
  margin: 0 0 0.25rem 0;
  font-size: 1.6rem;
}

.toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 0.6rem;
  align-items: center;
}

.summary-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 0.5rem;
  align-items: center;
}

.last-checked {
  font-size: 0.85rem;
  margin-left: auto;
}

.progress-card {
  display: grid;
  gap: 0.75rem;
  padding: 1rem 1.25rem;
  background: var(--color-glass);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
}

.progress-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.75rem;
  flex-wrap: wrap;
}

.progress-title {
  display: inline-flex;
  align-items: center;
  gap: 0.5rem;
  font-weight: 700;
  font-size: 0.95rem;
}

.pulse-dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: var(--color-primary);
  box-shadow: 0 0 0 0 rgba(59, 130, 246, 0.6);
  animation: pulse-ring 1.3s ease-out infinite;
}

@keyframes pulse-ring {
  0% { box-shadow: 0 0 0 0 rgba(59, 130, 246, 0.55); }
  70% { box-shadow: 0 0 0 8px rgba(59, 130, 246, 0); }
  100% { box-shadow: 0 0 0 0 rgba(59, 130, 246, 0); }
}

.progress-numbers {
  font-size: 0.95rem;
  font-variant-numeric: tabular-nums;
  color: var(--color-text-primary);
}

.progress-pct {
  color: var(--color-text-secondary);
  margin-left: 0.25rem;
}

.progress-track {
  position: relative;
  height: 10px;
  border-radius: var(--radius-pill);
  background: var(--color-bg-tertiary, rgba(148, 163, 184, 0.2));
  overflow: hidden;
}

.progress-fill {
  height: 100%;
  border-radius: var(--radius-pill);
  background: linear-gradient(
    90deg,
    var(--color-primary),
    var(--color-primary-dark),
    var(--color-primary)
  );
  background-size: 200% 100%;
  transition: width 0.25s ease-out;
  animation: progress-shimmer 1.6s linear infinite;
}

@keyframes progress-shimmer {
  0% { background-position: 200% 0; }
  100% { background-position: -200% 0; }
}

.progress-foot {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 0.75rem;
  flex-wrap: wrap;
}

.progress-pills {
  display: flex;
  gap: 0.45rem;
  flex-wrap: wrap;
}

.progress-remaining {
  font-size: 0.82rem;
  font-variant-numeric: tabular-nums;
  color: var(--color-text-secondary);
}

.status-banner {
  padding: 0.85rem 1rem;
  border-radius: var(--radius-md);
  font-size: 0.92rem;
  font-weight: 600;
  border: 1px solid var(--color-border);
}

.status-banner.success {
  background: rgba(16, 185, 129, 0.12);
  border-color: rgba(16, 185, 129, 0.35);
  color: var(--color-success, #10b981);
}

.status-banner.warning {
  background: rgba(245, 158, 11, 0.12);
  border-color: rgba(245, 158, 11, 0.35);
  color: var(--color-warning, #f59e0b);
}

.status-banner.error {
  background: rgba(239, 68, 68, 0.12);
  border-color: rgba(239, 68, 68, 0.35);
  color: var(--color-danger, #ef4444);
}

.list-toolbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 1rem;
  flex-wrap: wrap;
}

.search-wrap {
  position: relative;
  flex: 1;
  min-width: 240px;
}

.search-icon {
  position: absolute;
  left: 0.85rem;
  top: 50%;
  transform: translateY(-50%);
  color: var(--color-text-secondary);
  pointer-events: none;
}

.search-input {
  width: 100%;
  padding: 0.55rem 0.9rem 0.55rem 2.35rem;
  border-radius: var(--radius-pill);
  border: 1px solid var(--color-border);
  background: var(--color-glass);
  color: var(--color-text-primary);
  font-size: 0.9rem;
}

.list-count {
  font-size: 0.85rem;
  color: var(--color-text-secondary);
  font-weight: 600;
}

.repos-list {
  display: grid;
  gap: 0.85rem;
}

.repo-item {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 1rem;
  padding: 1.1rem 1.25rem;
  background: var(--color-glass);
  border: 1px solid var(--color-border);
  border-radius: var(--radius-lg);
  flex-wrap: wrap;
}

.repo-info {
  display: grid;
  gap: 0.35rem;
  min-width: 0;
}

.repo-name {
  font-weight: 700;
  font-size: 1.05rem;
  color: var(--color-text-primary);
}

.repo-url {
  font-size: 0.85rem;
  color: var(--color-primary);
  word-break: break-all;
}

.repo-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 0.45rem;
  align-items: center;
  margin-top: 0.15rem;
}

.meta-date {
  font-size: 0.8rem;
  color: var(--color-text-secondary);
}

.badge-danger-soft {
  background: rgba(239, 68, 68, 0.14);
  border-color: rgba(239, 68, 68, 0.35);
  color: var(--color-danger, #ef4444);
}

.repo-actions {
  display: flex;
  gap: 0.5rem;
  align-items: center;
}

.empty-state {
  padding: 2.25rem;
  text-align: center;
  border: 1px dashed var(--color-border);
  border-radius: var(--radius-lg);
  color: var(--color-text-secondary);
}

.mono {
  font-family: var(--font-mono);
}
</style>
