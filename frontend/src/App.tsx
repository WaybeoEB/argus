import {useCallback, useEffect, useState, useRef} from 'react'
import {api} from './api'
import Dashboard from './Dashboard'
import ConfirmModal from './ConfirmModal'

interface Queue {
  name: string
  url: string
  attributes: Record<string, string>
  dlqName?: string
  isDeadLetterQueue?: boolean
}

interface Message {
  MessageId: string
  Body: string
  ReceiptHandle: string
  Attributes?: Record<string, string>
  MessageAttributes?: Record<string, { DataType: string; StringValue?: string; BinaryValue?: string }>
  MD5OfBody?: string
}

interface EditMsgState {
  original: Message
  body: string
  groupId?: string
  dedupId?: string
}

interface ConfirmState {
  title: string
  message: string
  confirmText: string
  typeToConfirm?: string
  onConfirm: () => void
}

type View = 'dashboard' | 'queue'
type SortField = 'MessageId' | 'Body' | 'SentTimestamp' | 'MessageGroupId'
type SortDir = 'asc' | 'desc'

export default function App({ onLogout }: { onLogout?: () => void }) {
  const [view, setView] = useState<View>('dashboard')
  const [queues, setQueues] = useState<Queue[]>([])
  // Dashboard state to preserve filters/sorting when navigating
  const [dashPage, setDashPage] = useState(1)
  const [dashSearch, setDashSearch] = useState('')
  const [dashStagingFilter, setDashStagingFilter] = useState('all')
  const [dashDlqFilter, setDashDlqFilter] = useState('all')
  const [dashSortField, setDashSortField] = useState<'name' | 'available' | 'inflight'>('name')
  const [dashSortDir, setDashSortDir] = useState<'asc' | 'desc'>('asc')
  const [selected, setSelected] = useState<Queue | null>(null)
  const currentQueue = selected ? (queues.find(q => q.name === selected.name) || selected) : null
  const [messages, setMessages] = useState<Message[]>([])
  const [error, setError] = useState('')
  const [success, setSuccess] = useState('')
  const [newQueueName, setNewQueueName] = useState('')
  const [isCreateModalOpen, setIsCreateModalOpen] = useState(false)
  const [msgBody, setMsgBody] = useState('')
  const [msgGroupId, setMsgGroupId] = useState('')
  const [msgDedup, setMsgDedup] = useState('')
  const [delaySeconds, setDelaySeconds] = useState('')
  const [editAttrs, setEditAttrs] = useState<Record<string, string>>({})
  const [batchJson, setBatchJson] = useState('')
  const [moveTarget, setMoveTarget] = useState('')
  const [filterText, setFilterText] = useState('')
  const [confirmModal, setConfirmModal] = useState<ConfirmState | null>(null)
  const [editMsgModal, setEditMsgModal] = useState<EditMsgState | null>(null)
  const [moveMsgState, setMoveMsgState] = useState<{ msg: Message, targetQueue: string } | null>(null)
  const [peekLoading, setPeekLoading] = useState(false)
  const [sortField, setSortField] = useState<SortField>('SentTimestamp')
  const [sortDir, setSortDir] = useState<SortDir>('desc')
  const [viewMsgDetail, setViewMsgDetail] = useState<Message | null>(null)
  const [detailTab, setDetailTab] = useState<'body' | 'attributes' | 'details'>('body')
  const [copied, setCopied] = useState(false)
  const [exportLoading, setExportLoading] = useState(false)
  const [exportProgress, setExportProgress] = useState<{ exported: number; total: number } | null>(null)
  const exportCancelRef = useRef(false)

  const showSuccess = (msg: string) => { setSuccess(msg); setTimeout(() => setSuccess(''), 4000) }

  const queuesLoadingRef = useRef(false)
  const loadQueues = useCallback(async () => {
    if (queuesLoadingRef.current) return
    queuesLoadingRef.current = true
    try {
      const data = await api.listQueues(1, 1000)
      setQueues(data.queues); setError('')
    } catch (e: any) {
      setError(e.message)
    } finally {
      queuesLoadingRef.current = false
    }
  }, [])

  useEffect(() => { loadQueues() }, [loadQueues])

  useEffect(() => {
    const id = setInterval(() => {
      if (view !== 'dashboard') {
        loadQueues()
      }
    }, 15000)
    return () => clearInterval(id)
  }, [loadQueues, view])

  const selectQueue = (q: Queue) => {
    setSelected(q); setMessages([]); setView('queue'); setFilterText('')
    setSortField('SentTimestamp'); setSortDir('desc')
    setEditAttrs({
      VisibilityTimeout: q.attributes.VisibilityTimeout || '30',
      MessageRetentionPeriod: q.attributes.MessageRetentionPeriod || '345600',
      RedrivePolicy: q.attributes.RedrivePolicy || '',
    })
  }


  const handleCreate = async () => {
    const trimmed = newQueueName.trim()
    if (!trimmed) {
      setError('Queue name is required')
      return
    }
    setError('')
    try {
      await api.createQueue(trimmed);
      showSuccess(`Queue "${trimmed}" created successfully`)
      setNewQueueName('');
      setIsCreateModalOpen(false);
      await loadQueues()
    }
    catch (e: any) {
      setError(e.message)
    }
  }

  const openCreateModal = () => {
    setIsCreateModalOpen(true)
    setNewQueueName('')
  }

  const handleDelete = async (name: string) => {
    setConfirmModal({
      title: '🗑️ Delete Queue',
      message: `This will permanently delete the queue and all its messages. This action cannot be undone.`,
      confirmText: 'Delete Queue',
      typeToConfirm: name,
      onConfirm: async () => {
        setConfirmModal(null)
        try {
          await api.deleteQueue(name)
          if (selected?.name === name) { setSelected(null); setMessages([]) }
          await loadQueues()
        } catch (e: any) { setError(e.message) }
      },
    })
  }

  const handlePurge = async () => {
    if (!selected) return
    setConfirmModal({
      title: '🗑️ Purge Queue',
      message: `This will delete ALL messages from "${selected.name}". This action cannot be undone.`,
      confirmText: 'Purge Queue',
      typeToConfirm: selected.name,
      onConfirm: async () => {
        setConfirmModal(null)
        try { await api.purgeQueue(selected.name); setMessages([]); await loadQueues() }
        catch (e: any) { setError(e.message) }
      },
    })
  }

  const handleSaveAttrs = async () => {
    if (!selected) return
    try {
      const attrs = { ...editAttrs }
      if (!attrs.RedrivePolicy) delete attrs.RedrivePolicy
      await api.updateQueue(selected.name, attrs); await loadQueues()
      showSuccess('Attributes saved')
    } catch (e: any) { setError(e.message) }
  }

  const handleSend = async () => {
    if (!selected || !msgBody) return
    try {
      const opts: any = {}
      if (msgGroupId) opts.messageGroupId = msgGroupId
      if (msgDedup) opts.messageDeduplicationId = msgDedup
      if (delaySeconds) opts.delaySeconds = Number(delaySeconds)
      await api.sendMessage(selected.name, msgBody, opts)
      setMsgBody(''); await loadQueues(); showSuccess('Message sent')
    } catch (e: any) { setError(e.message) }
  }

  const handleReceive = async () => {
    if (!selected) return
    setPeekLoading(true)
    try {
      const fetched = await api.receiveMessages(selected.name, 100, 0, 10)
      setMessages(fetched)
    } catch (e: any) { setError(e.message) }
    finally { setPeekLoading(false) }
  }

  const handleDeleteMsg = (messageId: string) => {
    if (!selected) return
    setConfirmModal({
      title: '🗑️ Delete Message',
      message: `Are you sure you want to permanently delete message "${messageId}"? This action cannot be undone.`,
      confirmText: 'Delete Message',
      onConfirm: async () => {
        setConfirmModal(null)
        try {
          await api.deleteMessage(selected.name, messageId)
          setMessages(prev => prev.filter(m => m.MessageId !== messageId))
          await loadQueues()
        } catch (e: any) { setError(e.message) }
      }
    })
  }

  const handleLogout = () => {
    if (!onLogout) return
    setConfirmModal({
      title: '🚪 Logout',
      message: 'Are you sure you want to log out?',
      confirmText: 'Logout',
      onConfirm: () => {
        setConfirmModal(null)
        onLogout()
      }
    })
  }

  const handleEditMsg = async () => {
    if (!selected || !editMsgModal) return
    const { original, body, groupId, dedupId } = editMsgModal
    try {
      const opts: any = {}
      if (isFifo) {
        if (groupId) opts.messageGroupId = groupId
        if (dedupId) opts.messageDeduplicationId = dedupId
      }
      await api.editMessage(selected.name, body, original.MessageId, opts)

      setEditMsgModal(null)
      showSuccess('Message updated (old deleted and new sent)')
      await handleReceive() // refresh messages
      await loadQueues()
    } catch (e: any) { setError(e.message) }
  }

  const [redriveLoading, setRedriveLoading] = useState(false)
  const redriveCancelRef = useRef(false)

  const handleRedrive = async () => {
    if (!selected) return
    setConfirmModal({
      title: '🔄 Redrive Messages',
      message: `This will move ALL messages from "${selected.name}" back to the source queue. Messages are processed in batches — there is no upper limit.`,
      confirmText: 'Redrive All',
      onConfirm: async () => {
        setConfirmModal(null)
        setRedriveLoading(true)
        redriveCancelRef.current = false
        const startTimestamp = Date.now()
        try {
          let totalMoved = 0
          let totalFailed = 0
          let sourceQueue = ''
          const maxBatches = 1000 // Safety cap: 1000 × 100 = 100k messages max
          let batch = 0
          // Loop in batches of 100 until the backend reports 0 moved
          while (batch < maxBatches) {
            if (redriveCancelRef.current) break
            batch++
            const r = await api.redriveMessages(selected.name, 100, startTimestamp)
            sourceQueue = r.sourceQueue
            totalMoved += r.moved
            totalFailed += (r.failed || 0)
            if (r.moved === 0) break
          }
          const cancelled = redriveCancelRef.current
          setMessages([]); await loadQueues()
          const failMsg = totalFailed ? ` (${totalFailed} failed)` : ''
          if (cancelled) {
            setError(`Redrive cancelled by user — ${totalMoved} moved so far${failMsg}.`)
          } else if (batch >= maxBatches) {
            setError(`Redrive stopped after ${maxBatches} batches — ${totalMoved} moved so far${failMsg}. Run again to continue.`)
          } else {
            showSuccess(`${totalMoved} message(s) moved to "${sourceQueue}"${failMsg}`)
          }
        } catch (e: any) { setError(e.message) }
        finally { setRedriveLoading(false) }
      },
    })
  }

  // --- Feature 3: Batch Send ---
  const handleBatchSend = async () => {
    if (!selected || !batchJson.trim()) return
    try {
      let msgs: any[]
      try { msgs = JSON.parse(batchJson) } catch { setError('Invalid JSON — expected an array'); return }
      if (!Array.isArray(msgs)) { setError('Expected a JSON array'); return }
      // Support both [{messageBody:"..."}, ...] and ["string1", "string2"]
      const normalized = msgs.map(m => typeof m === 'string' ? { messageBody: m } : m)
      const r = await api.sendBatch(selected.name, normalized)
      setBatchJson(''); await loadQueues()
      showSuccess(`Batch: ${r.sent} sent, ${r.failed} failed`)
    } catch (e: any) { setError(e.message) }
  }

  // --- Feature 5: Export/Import ---
  const handleExport = async () => {
    if (!selected) return
    try {
      const data = await api.exportMessages(selected.name, 100)
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a'); a.href = url; a.download = `${selected.name}-export.json`; a.click()
      URL.revokeObjectURL(url)
      showSuccess(`Exported ${data.length} message(s)`)
    } catch (e: any) { setError(e.message) }
  }

  const handleExportAll = async () => {
    if (!selected || !currentQueue) return
    const isFifoQueue = currentQueue.attributes.FifoQueue === 'true'
    if (isFifoQueue) {
      setError('Export All is not supported for FIFO queues — use Move All to a standard queue first, then Export All from there.')
      return
    }
    setConfirmModal({
      title: '📤 Export All Messages',
      message: `This will export ALL messages from "${selected.name}" as a JSON file. Messages are read in batches — the queue is not modified. Messages may be temporarily invisible (up to 15 min) during export.`,
      confirmText: 'Export All',
      onConfirm: async () => {
        setConfirmModal(null)
        setExportLoading(true)
        exportCancelRef.current = false
        const startTimestamp = Date.now()
        const estimatedTotal = parseInt(currentQueue.attributes.ApproximateNumberOfMessages || '0', 10)
        setExportProgress({ exported: 0, total: estimatedTotal })
        try {
          const allMessages: any[] = []
          const seenIds = new Set<string>()
          const maxBatches = 1000 // Safety cap: 1000 × 100 = 100k messages max
          let batch = 0
          while (batch < maxBatches) {
            if (exportCancelRef.current) break
            batch++
            const data = await api.exportMessages(selected.name, 100, startTimestamp, true)
            let newCount = 0
            for (const msg of data) {
              if (!seenIds.has(msg.messageId)) {
                seenIds.add(msg.messageId)
                allMessages.push(msg)
                newCount++
              }
            }
            setExportProgress({ exported: allMessages.length, total: estimatedTotal })
            if (newCount === 0) break
          }

          // Download the accumulated JSON
          if (allMessages.length > 0) {
            const blob = new Blob([JSON.stringify(allMessages, null, 2)], { type: 'application/json' })
            const url = URL.createObjectURL(blob)
            const a = document.createElement('a')
            a.href = url
            a.download = `${selected.name}-export.json`
            a.click()
            URL.revokeObjectURL(url)
          }

          const cancelled = exportCancelRef.current
          if (cancelled) {
            showSuccess(`Export cancelled — ${allMessages.length} message(s) exported so far`)
          } else if (batch >= maxBatches) {
            setError(`Export stopped after ${maxBatches} batches — ${allMessages.length} exported so far. Run again to continue.`)
          } else {
            showSuccess(`Exported ${allMessages.length} message(s)`)
          }
        } catch (e: any) { setError(e.message) }
        finally { setExportLoading(false); setExportProgress(null) }
      },
    })
  }

  const handleImport = async () => {
    if (!selected) return
    const input = document.createElement('input'); input.type = 'file'; input.accept = '.json'
    input.onchange = async () => {
      const file = input.files?.[0]; if (!file) return
      try {
        const text = await file.text()
        const msgs = JSON.parse(text)
        if (!Array.isArray(msgs)) { setError('Expected a JSON array'); return }
        const r = await api.importMessages(selected.name, msgs)
        await loadQueues(); showSuccess(`Imported ${r.imported} message(s)`)
      } catch (e: any) { setError(e.message) }
    }
    input.click()
  }

  // --- Feature 1: Move Messages ---
  const [moveLoading, setMoveLoading] = useState(false)
  const [moveProgress, setMoveProgress] = useState<{ moved: number; failed: number; total: number } | null>(null)
  const moveCancelRef = useRef(false)

  const handleMove = async () => {
    if (!selected || !moveTarget || !currentQueue) return
    setConfirmModal({
      title: '🔀 Move Messages',
      message: `This will move ALL messages from "${selected.name}" to "${moveTarget}". Messages are processed in batches — there is no upper limit.`,
      confirmText: 'Move All',
      typeToConfirm: moveTarget,
      onConfirm: async () => {
        setConfirmModal(null)
        setMoveLoading(true)
        moveCancelRef.current = false
        const startTimestamp = Date.now()
        const estimatedTotal = parseInt(currentQueue.attributes.ApproximateNumberOfMessages || '0', 10)
        setMoveProgress({ moved: 0, failed: 0, total: estimatedTotal })
        try {
          let totalMoved = 0
          let totalFailed = 0
          const maxBatches = 1000
          let batch = 0
          while (batch < maxBatches) {
            if (moveCancelRef.current) break
            batch++
            const r = await api.moveMessages(selected.name, moveTarget, 100, undefined, startTimestamp)
            totalMoved += r.moved
            totalFailed += (r.failed || 0)
            setMoveProgress({ moved: totalMoved, failed: totalFailed, total: estimatedTotal })
            if (r.moved === 0) break
          }
          const cancelled = moveCancelRef.current
          setMessages([]); await loadQueues()
          const failMsg = totalFailed ? ` (${totalFailed} failed)` : ''
          if (cancelled) {
            setError(`Move cancelled by user — ${totalMoved} moved so far${failMsg}.`)
          } else if (batch >= maxBatches) {
            setError(`Move stopped after ${maxBatches} batches — ${totalMoved} moved so far${failMsg}. Run again to continue.`)
          } else {
            if (totalFailed > 0) {
              setError(`${totalMoved} message(s) moved to "${moveTarget}"${failMsg}`)
            } else {
              showSuccess(`${totalMoved} message(s) moved to "${moveTarget}"`)
            }
          }
        } catch (e: any) { setError(e.message) }
        finally { setMoveLoading(false); setMoveProgress(null) }
      },
    })
  }

  const handleMoveSingle = async () => {
    if (!selected || !moveMsgState || !moveMsgState.targetQueue) return
    const { msg, targetQueue } = moveMsgState
    try {
      const r = await api.moveMessages(selected.name, targetQueue, 1, msg.MessageId)
      setMoveMsgState(null)
      setMessages(prev => prev.filter(m => m.MessageId !== msg.MessageId))
      await loadQueues()
      showSuccess(`Message moved to "${targetQueue}"`)
    } catch (e: any) { setError(e.message) }
  }

  const isFifo = selected?.attributes.FifoQueue === 'true'

  const toggleSort = (field: SortField) => {
    if (sortField === field) setSortDir(d => d === 'asc' ? 'desc' : 'asc')
    else { setSortField(field); setSortDir(field === 'SentTimestamp' ? 'desc' : 'asc') }
  }
  const sortIndicator = (field: SortField) => sortField === field ? (sortDir === 'asc' ? ' ▲' : ' ▼') : ''

  const filteredMessages = (filterText
    ? messages.filter(m => m.Body.toLowerCase().includes(filterText.toLowerCase()) || m.MessageId.toLowerCase().includes(filterText.toLowerCase()))
    : [...messages]
  ).sort((a, b) => {
    let va: string, vb: string
    switch (sortField) {
      case 'MessageId': va = a.MessageId; vb = b.MessageId; break
      case 'Body': va = a.Body; vb = b.Body; break
      case 'MessageGroupId': va = a.Attributes?.MessageGroupId || ''; vb = b.Attributes?.MessageGroupId || ''; break
      case 'SentTimestamp': default: va = a.Attributes?.SentTimestamp || '0'; vb = b.Attributes?.SentTimestamp || '0'; break
    }
    const cmp = sortField === 'SentTimestamp' ? Number(va) - Number(vb) : va.localeCompare(vb)
    return sortDir === 'asc' ? cmp : -cmp
  })

  return (
    <div className="app">
      <aside className="sidebar">
        <h2>SQS Admin</h2>
        <button className={`btn sidebar-nav ${view === 'dashboard' ? 'active-nav' : ''}`}
          onClick={() => { setView('dashboard'); setSelected(null) }}>
          {view === 'dashboard' ? '📊 Dashboard' : '← Back to Dashboard'}
        </button>
        <button className="btn sidebar-nav" onClick={openCreateModal}>➕ Create Queue</button>
        <ul className="queue-list">
          {queues.map(q => (
            <li key={q.name} className={selected?.name === q.name ? 'active' : ''} onClick={() => selectQueue(q)}>
              <span className="queue-name">{q.name}</span>
              <span className="queue-stats">
                {q.attributes.ApproximateNumberOfMessages || 0} / {q.attributes.ApproximateNumberOfMessagesNotVisible || 0} / {q.attributes.ApproximateNumberOfMessagesDelayed || 0}
              </span>
              <button className="btn danger small" onClick={e => { e.stopPropagation(); handleDelete(q.name) }}>✕</button>
            </li>
          ))}
        </ul>
        <button className="btn" onClick={loadQueues} style={{ width: '100%', marginTop: 8 }}>↻ Refresh</button>
        {onLogout && <button className="btn danger" onClick={handleLogout} style={{ width: '100%', marginTop: 8 }}>Logout</button>}
      </aside>

      {isCreateModalOpen && (
        <div className="modal-overlay" onClick={() => setIsCreateModalOpen(false)}>
          <div className="modal" onClick={e => e.stopPropagation()}>
            <h3>➕ Create New Queue</h3>
            <p>Enter the name for the new SQS queue. Use <code>.fifo</code> suffix for FIFO queues.</p>
            <div style={{ marginBottom: 16 }}>
              <input 
                className="filter-input"
                value={newQueueName} 
                onChange={e => setNewQueueName(e.target.value)}
                placeholder="queue-name (or .fifo)" 
                autoFocus
                onKeyDown={e => e.key === 'Enter' && handleCreate()} 
              />
            </div>
            <div className="modal-actions">
              <button className="btn" onClick={() => { setIsCreateModalOpen(false); setError(''); }}>Cancel</button>
              <button className="btn primary" onClick={handleCreate}>Create</button>
            </div>
          </div>
        </div>
      )}

      {editMsgModal && (
        <div className="modal-overlay" onClick={() => setEditMsgModal(null)}>
          <div className="modal" onClick={e => e.stopPropagation()}>
            <h3>✏️ Edit Message</h3>
            <p>SQS messages cannot be modified in place. This will delete the current message and send a new one with the updated content.</p>
            <div className="send-form">
              <textarea 
                value={editMsgModal.body} 
                onChange={e => setEditMsgModal({ ...editMsgModal, body: e.target.value })} 
                placeholder="Message body" 
                rows={6} 
              />
              {isFifo && (
                <div className="fifo-fields">
                  <label>Group ID:
                    <input value={editMsgModal.groupId || ''} onChange={e => setEditMsgModal({ ...editMsgModal, groupId: e.target.value })} />
                  </label>
                  <label>Deduplication ID:
                    <input value={editMsgModal.dedupId || ''} onChange={e => setEditMsgModal({ ...editMsgModal, dedupId: e.target.value })} />
                  </label>
                </div>
              )}
            </div>
            <div className="modal-actions">
              <button className="btn" onClick={() => setEditMsgModal(null)}>Cancel</button>
              <button className="btn primary" onClick={handleEditMsg}>Save Changes</button>
            </div>
          </div>
        </div>
      )}

      {moveMsgState && (
        <div className="modal-overlay" onClick={() => setMoveMsgState(null)}>
          <div className="modal" onClick={e => e.stopPropagation()}>
            <h3>🔀 Move Message</h3>
            <p>Move this message to another queue. It will be deleted from the current queue.</p>
            <div className="move-form" style={{ marginBottom: 16 }}>
              <select 
                value={moveMsgState.targetQueue} 
                onChange={e => setMoveMsgState({ ...moveMsgState, targetQueue: e.target.value })}
                className="filter-input"
              >
                <option value="">Select target queue...</option>
                {queues.filter(q => q.name !== selected?.name).map(q => (
                  <option key={q.name} value={q.name}>{q.name}</option>
                ))}
              </select>
            </div>
            <div className="modal-actions">
              <button className="btn" onClick={() => setMoveMsgState(null)}>Cancel</button>
              <button className="btn warning" onClick={handleMoveSingle} disabled={!moveMsgState.targetQueue}>Move</button>
            </div>
          </div>
        </div>
      )}

      <main className="content">
        {error && <div className="error">{error} <button onClick={() => setError('')}>✕</button></div>}
        {success && <div className="success">{success}</div>}

        {view === 'dashboard' ? (
          <Dashboard
            onSelectQueue={selectQueue}
            onCreateQueue={openCreateModal}
            onRefresh={loadQueues}
            page={dashPage}
            setPage={setDashPage}
            search={dashSearch}
            setSearch={setDashSearch}
            stagingFilter={dashStagingFilter}
            setStagingFilter={setDashStagingFilter}
            dlqFilter={dashDlqFilter}
            setDlqFilter={setDashDlqFilter}
            sortField={dashSortField}
            setSortField={setDashSortField}
            sortDir={dashSortDir}
            setSortDir={setDashSortDir}
          />
        ) : !selected || !currentQueue ? (
          <div className="empty">Select a queue or create one to get started.</div>
        ) : (
          <>
            <h2>{currentQueue.name}</h2>
            <p className="queue-url">{currentQueue.url}</p>

            <div className="kpi-grid" style={{ marginBottom: 24, maxWidth: '600px' }}>
              <div className="kpi highlight-blue">
                <span className="kpi-value">{currentQueue.attributes.ApproximateNumberOfMessages || 0}</span>
                <span className="kpi-label">Available</span>
              </div>
              <div className="kpi highlight-orange">
                <span className="kpi-value">{currentQueue.attributes.ApproximateNumberOfMessagesNotVisible || 0}</span>
                <span className="kpi-label">In Flight</span>
              </div>
              <div className="kpi highlight-yellow">
                <span className="kpi-value">{currentQueue.attributes.ApproximateNumberOfMessagesDelayed || 0}</span>
                <span className="kpi-label">Delayed</span>
              </div>
            </div>

            {selected.isDeadLetterQueue && (
              <section className="redrive-section">
                <h3>⚠️ This is a Dead Letter Queue</h3>
                <p>Messages here failed processing from the source queue. Redrive will move all messages back in batches — no message limit.</p>
                <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
                  <button className="btn warning" onClick={handleRedrive} disabled={redriveLoading}>
                    {redriveLoading ? '⏳ Redriving…' : '🔄 Redrive all to source queue'}
                  </button>
                  {redriveLoading && (
                    <button
                      className="btn primary small"
                      onClick={() => { redriveCancelRef.current = true }}
                    >
                      Cancel
                    </button>
                  )}
                </div>
              </section>
            )}

            <section>
              <h3>Attributes</h3>
              <div className="attrs-form">
                <label>Visibility Timeout (s)
                  <input value={editAttrs.VisibilityTimeout || ''} onChange={e => setEditAttrs(p => ({ ...p, VisibilityTimeout: e.target.value }))} />
                </label>
                <label>Retention Period (s)
                  <input value={editAttrs.MessageRetentionPeriod || ''} onChange={e => setEditAttrs(p => ({ ...p, MessageRetentionPeriod: e.target.value }))} />
                </label>
                <label>Redrive Policy (JSON)
                  <input value={editAttrs.RedrivePolicy || ''} onChange={e => setEditAttrs(p => ({ ...p, RedrivePolicy: e.target.value }))} />
                </label>
                <div className="btn-row">
                  <button className="btn primary" onClick={handleSaveAttrs}>Save Attributes</button>
                  <button className="btn danger" onClick={handlePurge}>Purge Queue</button>
                </div>
              </div>
            </section>

            <section>
              <h3>Send Message</h3>
              <div className="send-form">
                <textarea value={msgBody} onChange={e => setMsgBody(e.target.value)} placeholder="Message body" rows={3} />
                {isFifo && (
                  <div className="fifo-fields">
                    <input value={msgGroupId} onChange={e => setMsgGroupId(e.target.value)} placeholder="Message Group ID" />
                    <input value={msgDedup} onChange={e => setMsgDedup(e.target.value)} placeholder="Deduplication ID" />
                  </div>
                )}
                <input value={delaySeconds} onChange={e => setDelaySeconds(e.target.value)} placeholder="Delay (seconds)" type="number" />
                <button className="btn primary" onClick={handleSend}>Send</button>
              </div>
            </section>

            <section>
              <h3>📦 Batch Send</h3>
              <div className="send-form">
                <textarea value={batchJson} onChange={e => setBatchJson(e.target.value)} rows={4}
                  placeholder={'["msg1", "msg2"] or [{"messageBody":"...","delaySeconds":5}]'} />
                <button className="btn primary" onClick={handleBatchSend}>Send Batch</button>
              </div>
            </section>

            <section>
              <h3>📤 Export / Import</h3>
              <div className="btn-row">
                <button className="btn primary" onClick={handleExport}>⬇ Export (up to 100)</button>
                <button className="btn warning" onClick={handleExportAll} disabled={exportLoading}>
                  {exportLoading ? '⏳ Exporting…' : '⬇ Export All'}
                </button>
                <button className="btn primary" onClick={handleImport}>⬆ Import Messages (JSON)</button>
              </div>
              {exportProgress && (
                <div className="move-progress">
                  <div
                    className="progress-bar"
                    role="progressbar"
                    aria-valuemin={0}
                    aria-valuemax={100}
                    aria-valuenow={exportProgress.total > 0 ? Math.min(100, Math.round((exportProgress.exported / exportProgress.total) * 100)) : undefined}
                    aria-busy={exportProgress.total === 0 ? true : undefined}
                    aria-labelledby="export-progress-text"
                  >
                    <div
                      className="progress-fill"
                      style={{ width: `${exportProgress.total > 0 ? Math.min(100, (exportProgress.exported / exportProgress.total) * 100) : 0}%` }}
                    />
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: '10px', marginTop: '10px' }}>
                    <span className="progress-text" id="export-progress-text">
                      {exportProgress.exported.toLocaleString()} / {exportProgress.total > 0 ? `~${exportProgress.total.toLocaleString()}` : '?'} messages
                      {exportProgress.total > 0 && ` (${Math.min(100, Math.round((exportProgress.exported / exportProgress.total) * 100))}%)`}
                    </span>
                    <button
                      className="btn primary small"
                      onClick={() => { exportCancelRef.current = true }}
                    >
                      Cancel
                    </button>
                  </div>
                </div>
              )}
            </section>

            <section>
              <h3>🔀 Move Messages</h3>
              <div className="move-form">
                <select value={moveTarget} onChange={e => setMoveTarget(e.target.value)}>
                  <option value="">Select target queue...</option>
                  {queues.filter(q => q.name !== selected.name).map(q => (
                    <option key={q.name} value={q.name}>{q.name}</option>
                  ))}
                </select>
                <button className="btn warning" onClick={handleMove} disabled={!moveTarget || moveLoading}>
                  {moveLoading ? '⏳ Moving…' : 'Move All'}
                </button>
              </div>
              {moveProgress && (
                <div className="move-progress">
                  <div
                    className="progress-bar"
                    role="progressbar"
                    aria-valuemin={0}
                    aria-valuemax={100}
                    aria-valuenow={moveProgress.total > 0 ? Math.min(100, Math.round((moveProgress.moved / moveProgress.total) * 100)) : undefined}
                    aria-busy={moveProgress.total === 0 ? true : undefined}
                    aria-labelledby="move-progress-text"
                  >
                    <div
                      className="progress-fill"
                      style={{ width: `${moveProgress.total > 0 ? Math.min(100, (moveProgress.moved / moveProgress.total) * 100) : 0}%` }}
                    />
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: '10px', marginTop: '10px' }}>
                    <span className="progress-text" id="move-progress-text">
                      {moveProgress.moved.toLocaleString()} / {moveProgress.total > 0 ? `~${moveProgress.total.toLocaleString()}` : '?'} messages
                      {moveProgress.total > 0 && ` (${Math.min(100, Math.round((moveProgress.moved / moveProgress.total) * 100))}%)`}
                      {moveProgress.failed > 0 && ` (${moveProgress.failed} failed)`}
                    </span>
                    <button
                      className="btn primary small"
                      onClick={() => { moveCancelRef.current = true }}
                    >
                      Cancel
                    </button>
                  </div>
                </div>
              )}
            </section>

            <section>
              <h3>Messages
                <button className="btn primary small" onClick={handleReceive} disabled={peekLoading}>
                  {peekLoading ? '⏳ Loading…' : 'Peek Messages'}
                </button>
                {messages.length > 0 && (
                  <span className="peek-total">{filteredMessages.length}{filterText ? ` of ${messages.length}` : ''} message(s)</span>
                )}
              </h3>
              {messages.length > 0 && (
                <>
                  <input className="filter-input" value={filterText} onChange={e => setFilterText(e.target.value)}
                    placeholder="🔍 Filter by body or message ID..." />
                  <div className="messages-scroll">
                    <table>
                      <thead><tr>
                        <th className="sortable" onClick={() => toggleSort('MessageId')}>ID{sortIndicator('MessageId')}</th>
                        <th className="sortable" onClick={() => toggleSort('Body')}>Body{sortIndicator('Body')}</th>
                        {isFifo && <th className="sortable" onClick={() => toggleSort('MessageGroupId')}>Group{sortIndicator('MessageGroupId')}</th>}
                        <th className="sortable" onClick={() => toggleSort('SentTimestamp')}>Sent{sortIndicator('SentTimestamp')}</th>
                        <th></th>
                      </tr></thead>
                      <tbody>
                        {filteredMessages.map(m => (
                          <tr key={m.MessageId}>
                            <td className="mono">
                              <a
                                href="#"
                                className="msg-id-link"
                                onClick={e => {
                                  e.preventDefault();
                                  setViewMsgDetail(m);
                                  setDetailTab('body');
                                }}
                                title="Click to view message details"
                              >
                                {m.MessageId.slice(0, 12)}…
                              </a>
                            </td>
                            <td 
                              className="mono body-cell"
                              onClick={() => {
                                setViewMsgDetail(m);
                                setDetailTab('body');
                              }}
                              title="Click to view message details"
                            >
                              {m.Body.length > 100 ? m.Body.slice(0, 100) + '…' : m.Body}
                            </td>
                            {isFifo && <td className="mono">{m.Attributes?.MessageGroupId || '-'}</td>}
                            <td>{m.Attributes?.SentTimestamp ? new Date(Number(m.Attributes.SentTimestamp)).toLocaleString() : '-'}</td>
                            <td>
                              <div className="btn-row">
                                <button className="btn small" onClick={() => { setViewMsgDetail(m); setDetailTab('body'); }}>View</button>
                                <button className="btn primary small" onClick={() => setEditMsgModal({
                                  original: m,
                                  body: m.Body,
                                  groupId: m.Attributes?.MessageGroupId,
                                  dedupId: m.Attributes?.MessageDeduplicationId
                                })}>Edit</button>
                                <button className="btn warning small" onClick={() => setMoveMsgState({ msg: m, targetQueue: '' })}>Move</button>
                                <button className="btn danger small" onClick={() => handleDeleteMsg(m.MessageId)}>Delete</button>
                              </div>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                  {isFifo && messages.length < Number(currentQueue.attributes.ApproximateNumberOfMessages || 0) && (
                    <p className="fifo-hint">
                      ⚠️ Showing {messages.length} of ~{currentQueue.attributes.ApproximateNumberOfMessages} — FIFO queues limit peek depth due to per-group in-flight constraints. Use <strong>Move All</strong> to a standard queue, then <strong>Export All</strong> from there.
                    </p>
                  )}
                </>
              )}
            </section>
          </>
        )}
      </main>

      {viewMsgDetail && (
        <div className="modal-overlay" onClick={() => setViewMsgDetail(null)}>
          <div className="modal msg-detail-modal" onClick={e => e.stopPropagation()}>
            <div className="modal-header">
              <h3>Received message: {viewMsgDetail.MessageId}</h3>
              <button className="close-btn" onClick={() => setViewMsgDetail(null)}>✕</button>
            </div>
            
            <div className="tab-bar">
              <button 
                className={`tab-btn ${detailTab === 'body' ? 'active' : ''}`}
                onClick={() => setDetailTab('body')}
              >
                Body
              </button>
              <button 
                className={`tab-btn ${detailTab === 'attributes' ? 'active' : ''}`}
                onClick={() => setDetailTab('attributes')}
              >
                Attributes ({Object.keys(viewMsgDetail.MessageAttributes || {}).length})
              </button>
              <button 
                className={`tab-btn ${detailTab === 'details' ? 'active' : ''}`}
                onClick={() => setDetailTab('details')}
              >
                Details
              </button>
            </div>

            <div className="tab-content">
              {detailTab === 'body' && (
                <div className="body-tab">
                  <div className="body-actions">
                    <button 
                      className={`btn small copy-btn ${copied ? 'copied' : ''}`}
                      onClick={() => {
                        navigator.clipboard.writeText(viewMsgDetail.Body);
                        setCopied(true);
                        setTimeout(() => setCopied(false), 2000);
                      }}
                    >
                      {copied ? '✅ Copied!' : '📋 Copy Content'}
                    </button>
                  </div>
                  <pre className="body-pre">
                    <code>
                      {(() => {
                        try {
                          const parsed = JSON.parse(viewMsgDetail.Body);
                          return JSON.stringify(parsed, null, 2);
                        } catch (e) {
                          return viewMsgDetail.Body;
                        }
                      })()}
                    </code>
                  </pre>
                </div>
              )}

              {detailTab === 'attributes' && (
                <div className="attributes-tab">
                  {viewMsgDetail.MessageAttributes && Object.keys(viewMsgDetail.MessageAttributes).length > 0 ? (
                    <div className="tab-table-wrapper">
                      <table className="attrs-table">
                        <thead>
                          <tr>
                            <th>Name</th>
                            <th>Type</th>
                            <th>Value</th>
                          </tr>
                        </thead>
                        <tbody>
                          {Object.entries(viewMsgDetail.MessageAttributes).map(([name, attr]) => (
                            <tr key={name}>
                              <td className="mono font-semibold">{name}</td>
                              <td className="mono">{attr.DataType}</td>
                              <td className="mono">{attr.StringValue ?? (attr.BinaryValue ? `[Binary] ${attr.BinaryValue}` : '-')}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <p className="no-data">No message attributes found.</p>
                  )}
                </div>
              )}

              {detailTab === 'details' && (
                <div className="details-tab">
                  {viewMsgDetail.Attributes && Object.keys(viewMsgDetail.Attributes).length > 0 ? (
                    <div className="tab-table-wrapper">
                      <table className="details-table">
                        <thead>
                          <tr>
                            <th>Name</th>
                            <th>Value</th>
                          </tr>
                        </thead>
                        <tbody>
                          {Object.entries(viewMsgDetail.Attributes).map(([name, val]) => {
                            let displayVal = val;
                            if (name === 'SentTimestamp' || name === 'ApproximateFirstReceiveTimestamp') {
                              try {
                                displayVal = `${val} (${new Date(Number(val)).toLocaleString()})`;
                              } catch (_) {}
                            }
                            return (
                              <tr key={name}>
                                <td className="mono">{name}</td>
                                <td className="mono">{displayVal}</td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <p className="no-data">No system attributes found.</p>
                  )}
                </div>
              )}
            </div>

            <div className="modal-actions" style={{ marginTop: 20 }}>
              <button className="btn primary" onClick={() => setViewMsgDetail(null)}>Done</button>
            </div>
          </div>
        </div>
      )}

      {confirmModal && (
        <ConfirmModal
          title={confirmModal.title}
          message={confirmModal.message}
          confirmText={confirmModal.confirmText}
          typeToConfirm={confirmModal.typeToConfirm}
          onConfirm={confirmModal.onConfirm}
          onCancel={() => setConfirmModal(null)}
        />
      )}
    </div>
  )
}
