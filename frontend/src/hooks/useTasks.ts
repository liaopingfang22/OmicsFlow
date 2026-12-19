import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { tasksApi } from '@/api/client';

export interface Task {
  id: string;
  name: string;
  status: string;
  progress: number;
  started_at?: string | null;
  outcome_unconfirmed?: boolean;
  // Mirrors backend TaskResponse (src/omicsflow/models/schemas.py).
  pipeline_id?: string | null;
  dataset_id?: string | null;
  error_message?: string | null;
  completed_at?: string | null;
  created_at?: string | null;
}

// A single bounded poll for the list, not one timer per task.
const TASKS_POLL_INTERVAL_MS = 8000;

export function useTasks() {
  return useQuery<Task[]>({
    queryKey: ['tasks'],
    queryFn: () => tasksApi.list().then(res => res.data),
    refetchInterval: (query) =>
      query.state.status === 'error' || query.state.data?.some(task =>
        task.status === 'queued' || task.status === 'running' || task.outcome_unconfirmed === true
      )
        ? TASKS_POLL_INTERVAL_MS
        : false,
    refetchIntervalInBackground: false,
  });
}

export function useTask(id: string) {
  return useQuery({
    queryKey: ['tasks', id],
    queryFn: () => tasksApi.get(id).then(res => res.data),
    enabled: !!id,
  });
}

export function useCreateTask() {
  const queryClient = useQueryClient();
  
  return useMutation({
    mutationFn: (data: { name: string; pipeline_id: string; dataset_id?: string; input_params?: object }) =>
      tasksApi.create(data),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ['tasks'] });
    },
  });
}

export function useRunTask() {
  const queryClient = useQueryClient();
  
  return useMutation({
    mutationFn: (taskId: string) => tasksApi.run(taskId),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ['tasks'] });
    },
  });
}

// DELETE /tasks/{id} is the backend's cancel endpoint: it marks
// pending/queued/running tasks as cancelled and rejects finished ones (409),
// so the UI must present it as Cancel, never as delete.
export function useCancelTask() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: (taskId: string) => tasksApi.delete(taskId),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: ['tasks'] });
    },
  });
}
