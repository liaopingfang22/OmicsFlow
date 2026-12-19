import { useState } from 'react';
import axios from 'axios';
import { useTasks, usePipelines, useCreateTask, useRunTask, useCancelTask } from '@/hooks';
import { Plus, Play, Ban, Clock, CheckCircle, XCircle, Loader, AlertTriangle, Hourglass } from 'lucide-react';
import type { Task } from '@/hooks/useTasks';

function errorMessage(error: unknown): string {
  if (axios.isAxiosError(error)) {
    const detail = error.response?.data?.detail;
    if (typeof detail === 'string') return detail;
    if (error.message) return error.message;
  }
  return error instanceof Error ? error.message : 'Unknown error';
}

// One entry per backend TaskStatus (task_queue.py): pending, queued, running,
// completed, failed, cancelled. Unknown statuses fall back to a neutral badge
// instead of disappearing.
const STATUS_META: Record<string, { label: string; icon: JSX.Element; badge: string }> = {
  pending: { label: 'Pending', icon: <Clock size={14} />, badge: 'bg-gray-100 text-gray-600' },
  queued: { label: 'Queued', icon: <Hourglass size={14} />, badge: 'bg-blue-50 text-blue-700' },
  running: { label: 'Running', icon: <Loader size={14} className="animate-spin" />, badge: 'bg-yellow-50 text-yellow-700' },
  completed: { label: 'Completed', icon: <CheckCircle size={14} />, badge: 'bg-green-50 text-green-700' },
  failed: { label: 'Failed', icon: <XCircle size={14} />, badge: 'bg-red-50 text-red-700' },
  cancelled: { label: 'Cancelled', icon: <Ban size={14} />, badge: 'bg-gray-100 text-gray-400' },
};

const STATUS_FALLBACK = { label: 'Unknown', icon: <Clock size={14} />, badge: 'bg-gray-100 text-gray-600' };

// Backend contract: DELETE /tasks/{id} cancels pending/queued/running tasks
// and rejects finished ones (409), so terminal tasks get no cancel button.
const CANCELLABLE_STATUSES = new Set(['pending', 'queued', 'running']);

function formatTime(value: string): string {
  return new Date(value).toLocaleString();
}

export default function TasksPage() {
  const { data: tasks, isLoading, isError, error } = useTasks();
  const { data: pipelines } = usePipelines();
  const createTask = useCreateTask();
  const runTask = useRunTask();
  const cancelTask = useCancelTask();

  const [showForm, setShowForm] = useState(false);
  const [formData, setFormData] = useState({
    name: '',
    pipeline_id: '',
    dataset_id: '',
    input_params: {} as Record<string, any>,
  });

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      // No dataset picker exists yet; never send an empty-string dataset_id,
      // which the backend would store as a dangling foreign key.
      await createTask.mutateAsync({ ...formData, dataset_id: formData.dataset_id || undefined });
      setShowForm(false);
      setFormData({ name: '', pipeline_id: '', dataset_id: '', input_params: {} });
    } catch {
    }
  };

  const handleRun = async (taskId: string) => {
    try {
      await runTask.mutateAsync(taskId);
    } catch {
      // The mutation error is displayed below; the list is refreshed on settlement.
    }
  };

  const handleCancel = async (taskId: string) => {
    if (confirm('Cancel this task? It will be marked as cancelled and cannot be resumed.')) {
      try {
        await cancelTask.mutateAsync(taskId);
      } catch {
        // The mutation error is displayed below; the list is refreshed on settlement.
      }
    }
  };

  const statusMeta = (task: Task) => STATUS_META[task.status] ?? STATUS_FALLBACK;

  return (
    <div>
      <div className="flex items-center justify-between mb-6">
        <h1 className="text-2xl font-bold">Tasks</h1>
        <button
          onClick={() => setShowForm(!showForm)}
          className="btn btn-primary flex items-center gap-2"
        >
          <Plus size={20} />
          New Task
        </button>
      </div>

      {showForm && (
        <div className="card mb-6">
          <h2 className="text-lg font-semibold mb-4">Create New Task</h2>
          <form onSubmit={handleCreate} className="space-y-4">
            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Task Name
                </label>
                <input
                  type="text"
                  className="input"
                  value={formData.name}
                  onChange={(e) => setFormData({ ...formData, name: e.target.value })}
                  required
                />
              </div>
              <div>
                <label className="block text-sm font-medium text-gray-700 mb-1">
                  Pipeline
                </label>
                <select
                  className="input"
                  value={formData.pipeline_id}
                  onChange={(e) => setFormData({ ...formData, pipeline_id: e.target.value })}
                  required
                >
                  <option value="">Select a pipeline</option>
                  {pipelines?.map((p: any) => (
                    <option key={p.id} value={p.id}>
                      {p.name}
                    </option>
                  ))}
                </select>
              </div>
            </div>
            {createTask.isError && (
              <p role="alert" className="text-sm text-red-600">
                Failed to create task: {errorMessage(createTask.error)}. The task list is being refreshed; the server may have accepted the request.
              </p>
            )}
            <div className="flex gap-2">
              <button type="submit" className="btn btn-primary" disabled={createTask.isPending}>
                Create
              </button>
              <button
                type="button"
                onClick={() => setShowForm(false)}
                className="btn btn-ghost"
              >
                Cancel
              </button>
            </div>
          </form>
        </div>
      )}

      {runTask.isError && (
        <div role="alert" className="card mb-4 text-red-600">
          Failed to submit task: {errorMessage(runTask.error)}. The task list is being refreshed; the server may have accepted the request.
        </div>
      )}
      {cancelTask.isError && (
        <div role="alert" className="card mb-4 text-red-600">
          Failed to cancel task: {errorMessage(cancelTask.error)}. The task list is being refreshed; the task may have already finished.
        </div>
      )}
      {isError && (
        <div role="alert" className="card mb-4 text-red-600">
          Failed to load tasks: {errorMessage(error)}. {tasks !== undefined ? 'Showing the last available list; it may be outdated. ' : ''}Retrying automatically.
        </div>
      )}
      {isLoading ? (
        <div className="animate-pulse space-y-4">
          {[1, 2, 3, 4, 5].map((i) => (
            <div key={i} className="h-16 bg-gray-100 rounded-lg"></div>
          ))}
        </div>
      ) : tasks && tasks.length > 0 ? (
        <div className="space-y-3">
          {tasks.map((task) => {
            const meta = statusMeta(task);
            const pipelineName = task.pipeline_id
              ? pipelines?.find((p: any) => p.id === task.pipeline_id)?.name
              : undefined;
            return (
              <div key={task.id} className="card flex items-center justify-between">
                <div className="flex items-center gap-4 min-w-0">
                  <div className="flex flex-col items-start gap-1.5 shrink-0">
                    <span className={`badge ${meta.badge}`} title={`Status: ${task.status}`}>
                      {meta.icon}
                      {meta.label}
                    </span>
                    {task.outcome_unconfirmed === true && (
                      <span
                        className="badge bg-amber-50 text-amber-700"
                        title="The task finished but its outcome could not be confirmed"
                      >
                        <AlertTriangle size={14} />
                        Outcome unconfirmed
                      </span>
                    )}
                  </div>
                  <div className="min-w-0">
                    <h3 className="font-semibold truncate">{task.name}</h3>
                    <p className="text-sm text-gray-500">
                      {pipelineName && `Pipeline: ${pipelineName} • `}
                      {typeof task.progress === 'number' && Number.isFinite(task.progress) && `Progress: ${task.progress}%`}
                      {task.created_at && ` • Created: ${formatTime(task.created_at)}`}
                      {task.started_at && ` • Started: ${formatTime(task.started_at)}`}
                      {task.completed_at && ` • Finished: ${formatTime(task.completed_at)}`}
                    </p>
                    {task.status === 'failed' && task.error_message && (
                      <p
                        className="mt-1 text-sm text-red-600 line-clamp-2"
                        title={task.error_message}
                      >
                        Error: {task.error_message}
                      </p>
                    )}
                  </div>
                </div>
                <div className="flex items-center gap-2 shrink-0">
                  {task.status === 'pending' && (
                    <button
                      onClick={() => handleRun(task.id)}
                      className="btn btn-primary flex items-center gap-1 text-sm"
                      disabled={runTask.isPending}
                    >
                      <Play size={16} />
                      Run
                    </button>
                  )}
                  {CANCELLABLE_STATUSES.has(task.status) && (
                    <button
                      onClick={() => handleCancel(task.id)}
                      className="btn btn-danger flex items-center gap-1 text-sm"
                      disabled={cancelTask.isPending}
                    >
                      <Ban size={16} />
                      Cancel
                    </button>
                  )}
                </div>
              </div>
            );
          })}
        </div>
      ) : !isError && tasks?.length === 0 ? (
        <div className="card text-center py-12">
          <Clock size={48} className="mx-auto text-gray-300 mb-4" />
          <p className="text-gray-500">No tasks yet. Create your first task!</p>
        </div>
      ) : null}
    </div>
  );
}
