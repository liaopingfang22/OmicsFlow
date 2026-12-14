import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { Activity, ArrowRight, CheckCircle2, GitBranch, XCircle } from "lucide-react";
import { pipelinesApi, tasksApi } from "@/api/client";
import { Card, EmptyState, ErrorNote, Loading, PageHeader, StatCard, StatusBadge } from "@/components/ui";

const statusOrder = ["running", "queued", "failed", "completed"];

export function DashboardPage() {
  const tasks = useQuery({
    queryKey: ["tasks"],
    queryFn: () => tasksApi.list().then((r) => r.data),
    refetchInterval: 8000,
  });

  const pipelines = useQuery({
    queryKey: ["pipelines", "available"],
    queryFn: () => pipelinesApi.listAvailable().then((r) => r.data),
  });

  const list: any[] = Array.isArray(tasks.data) ? tasks.data : [];
  const availablePipelines = Array.isArray(pipelines.data)
    ? pipelines.data
    : (pipelines.data as any)?.available ?? [];

  const running = list.filter((t) => t.status === "running" || t.status === "queued").length;
  const failed = list.filter((t) => t.status === "failed").length;
  const completed = list.filter((t) => t.status === "completed").length;

  // Show what needs attention first, not simply the newest rows: a failed run
  // that scrolled off the list is exactly what a dashboard must not hide.
  const sorted = [...list].sort(
    (a, b) => statusOrder.indexOf(a.status) - statusOrder.indexOf(b.status),
  );

  return (
    <div className="space-y-5">
      <PageHeader
        title="总览"
        description="任务运行状态与可用分析管线"
        actions={
          <Link to="/pipelines" className="btn-primary">
            <GitBranch size={15} /> 新建分析
          </Link>
        }
      />

      {tasks.isError && <ErrorNote message={`任务列表加载失败：${(tasks.error as Error).message}`} />}

      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <StatCard label="进行中" value={running} tone={running > 0 ? "warn" : "default"} hint="运行或排队" icon={<Activity size={16} className="text-blue-500" />} />
        <StatCard label="已完成" value={completed} tone="good" icon={<CheckCircle2 size={16} className="text-emerald-500" />} />
        <StatCard label="失败" value={failed} tone={failed > 0 ? "bad" : "default"} icon={<XCircle size={16} className="text-red-500" />} />
        <StatCard label="可用管线" value={availablePipelines.length} hint="有工作流文件" icon={<GitBranch size={16} className="text-slate-400" />} />
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-5 gap-4">
        <Card
          title="需要关注的任务"
          subtitle="按状态排序，失败与进行中优先"
          className="lg:col-span-3"
          actions={
            <Link to="/tasks" className="text-xs text-primary-600 hover:underline inline-flex items-center gap-1">
              全部 <ArrowRight size={12} />
            </Link>
          }
        >
          {tasks.isLoading ? (
            <Loading />
          ) : sorted.length === 0 ? (
            <EmptyState
              title="还没有任务"
              description="从「分析管线」选择一个管线并提交运行，这里会显示进度。"
              action={<Link to="/pipelines" className="btn-primary">选择管线</Link>}
            />
          ) : (
            <ul className="divide-y divide-surface-border">
              {sorted.slice(0, 6).map((t) => (
                <li key={t.id} className="px-5 py-3 flex items-center gap-3">
                  <div className="min-w-0 flex-1">
                    <p className="text-sm font-medium text-ink truncate">{t.name ?? t.id}</p>
                    <p className="text-xs text-ink-faint truncate">
                      {t.pipeline_type ?? t.pipeline_id ?? "—"}
                      {t.created_at ? ` · ${new Date(t.created_at).toLocaleString()}` : ""}
                    </p>
                  </div>
                  <StatusBadge status={t.status} />
                </li>
              ))}
            </ul>
          )}
        </Card>

        <Card title="可用管线" subtitle={`共 ${availablePipelines.length} 个`} className="lg:col-span-2">
          {pipelines.isLoading ? (
            <Loading />
          ) : availablePipelines.length === 0 ? (
            <EmptyState title="没有可用管线" description="工作流文件未随安装包分发，或目录未配置。" />
          ) : (
            <ul className="divide-y divide-surface-border max-h-[320px] overflow-auto">
              {availablePipelines.map((p: any) => (
                <li key={p.name ?? p} className="px-5 py-2.5 flex items-center justify-between gap-2">
                  <span className="text-sm text-ink truncate">{p.label ?? p.name ?? p}</span>
                  <span className="text-[11px] text-ink-faint font-mono shrink-0">{p.pipeline_type ?? ""}</span>
                </li>
              ))}
            </ul>
          )}
        </Card>
      </div>
    </div>
  );
}
