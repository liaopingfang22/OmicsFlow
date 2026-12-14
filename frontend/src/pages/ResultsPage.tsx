import { useState } from "react";
import { BarChart3, Download, FileText, Share2, Table2 } from "lucide-react";
import { Card, EmptyState, ErrorNote, Loading, PageHeader } from "@/components/ui";

interface FileItem {
  name: string;
  size: number;
  size_human: string;
  modified: string;
}

type Tab = "files" | "volcano" | "cnv" | "report";

const TABS: { id: Tab; label: string; icon: typeof FileText }[] = [
  { id: "files", label: "文件列表", icon: FileText },
  { id: "volcano", label: "差异表达", icon: BarChart3 },
  { id: "cnv", label: "CNV", icon: Table2 },
  { id: "report", label: "报告", icon: FileText },
];

function authHeaders(extra: Record<string, string> = {}) {
  const token = localStorage.getItem("access_token");
  return { ...(token ? { Authorization: `Bearer ${token}` } : {}), ...extra };
}

export default function ResultsPage() {
  const [taskId, setTaskId] = useState("");
  const [outputDir, setOutputDir] = useState("");
  const [files, setFiles] = useState<FileItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [tab, setTab] = useState<Tab>("files");
  const [shareLink, setShareLink] = useState("");
  const [deRows, setDeRows] = useState<{ gene: string; log2fc: number; pval: number }[]>([]);
  const [cnvRows, setCnvRows] = useState<{ chrom: string; value: number }[]>([]);
  const [loaded, setLoaded] = useState(false);

  const fetchFiles = async () => {
    if (!taskId.trim() || !outputDir.trim()) {
      setError("请同时填写任务 ID 与输出目录。");
      return;
    }
    setLoading(true);
    setError("");
    try {
      const resp = await fetch(
        `/api/v1/results/files/${encodeURIComponent(taskId)}?output_dir=${encodeURIComponent(outputDir)}`,
        { headers: authHeaders() },
      );
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      setFiles(data.files ?? []);
      setLoaded(true);
    } catch (e) {
      setError(`加载结果失败：${(e as Error).message}`);
      setFiles([]);
    } finally {
      setLoading(false);
    }
  };

  /**
   * Fetch a result artifact as text and parse it in the browser.
   *
   * Previously the "CNV 图谱" tab rendered a Plotly chart with a literal empty
   * data array — it drew axes and nothing else, which reads as "your CNV is
   * flat" rather than "this is a placeholder". Parsing the real file and
   * showing an explicit empty-state is the only honest option.
   */
  const loadCsv = async (path: string, kind: "de" | "cnv") => {
    setLoading(true);
    setError("");
    try {
      const resp = await fetch(`/api/v1/datasets/download?path=${encodeURIComponent(path)}`, {
        headers: authHeaders(),
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const text = await resp.text();
      const lines = text.trim().split(/\r?\n/);
      if (lines.length < 2) throw new Error("文件没有数据行");
      const header = lines[0].split(/[,\t]/).map((h) => h.trim().toLowerCase());
      const idx = (names: string[]) => header.findIndex((h) => names.some((n) => h === n || h.includes(n)));

      if (kind === "de") {
        const gi = idx(["gene", "gene_id", "symbol"]);
        const fi = idx(["log2foldchange", "log2fc", "logfc"]);
        const pi = idx(["padj", "pvalue", "p_value", "pval"]);
        if (gi < 0 || fi < 0) throw new Error(`找不到 gene / log2FC 列，实际表头：${header.join(", ")}`);
        const rows = lines.slice(1).map((l) => {
          const c = l.split(/[,\t]/);
          return {
            gene: c[gi],
            log2fc: Number(c[fi]),
            pval: pi >= 0 ? Number(c[pi]) : NaN,
          };
        }).filter((r) => Number.isFinite(r.log2fc));
        setDeRows(rows);
        setCnvRows([]);
      } else {
        const ci = idx(["chrom", "chromosome", "chr"]);
        const vi = idx(["log2", "value", "ratio", "cn"]);
        if (ci < 0 || vi < 0) throw new Error(`找不到 chromosome / log2 列，实际表头：${header.join(", ")}`);
        const rows = lines.slice(1).map((l) => {
          const c = l.split(/[,\t]/);
          return { chrom: c[ci], value: Number(c[vi]) };
        }).filter((r) => Number.isFinite(r.value));
        setCnvRows(rows);
        setDeRows([]);
      }
    } catch (e) {
      setError(`解析失败：${(e as Error).message}`);
    } finally {
      setLoading(false);
    }
  };

  const packageDownload = async (format: "tar.gz" | "zip") => {
    setLoading(true);
    setError("");
    try {
      const resp = await fetch("/api/v1/results/download/package", {
        method: "POST",
        headers: authHeaders({ "Content-Type": "application/json" }),
        body: JSON.stringify({ task_id: taskId, output_dir: outputDir, format, expires_hours: 72 }),
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      if (data.share_link?.url) setShareLink(data.share_link.url);
    } catch (e) {
      setError(`打包失败：${(e as Error).message}`);
    } finally {
      setLoading(false);
    }
  };

  const csvCandidates = files.filter((f) => /\.(csv|tsv|txt)$/i.test(f.name));
  const cnvCandidates = files.filter((f) => /\.(cnr|cns|bed)$/i.test(f.name));

  return (
    <div className="space-y-4">
      <PageHeader title="分析结果" description="按任务 ID 与输出目录查看产物" />

      <Card>
        <div className="p-4 grid gap-3 sm:grid-cols-[1fr_1.4fr_auto]">
          <input className="input" placeholder="任务 ID" value={taskId} onChange={(e) => setTaskId(e.target.value)} />
          <input className="input" placeholder="输出目录（绝对路径）" value={outputDir} onChange={(e) => setOutputDir(e.target.value)} />
          <button className="btn-primary" onClick={fetchFiles} disabled={loading}>
            加载
          </button>
        </div>
      </Card>

      {error && <ErrorNote message={error} />}

      {loading && <Loading label="读取中" />}

      {loaded && files.length === 0 && !loading && (
        <Card>
          <EmptyState title="该目录下没有产物" description="任务可能尚未完成，或输出目录填写有误。" />
        </Card>
      )}

      {files.length > 0 && (
        <>
          <div className="flex gap-1 border-b border-surface-border">
            {TABS.map(({ id, label, icon: Icon }) => (
              <button
                key={id}
                onClick={() => setTab(id)}
                className={`inline-flex items-center gap-1.5 px-3.5 py-2 text-sm border-b-2 -mb-px transition-colors ${
                  tab === id
                    ? "border-primary-600 text-primary-700 font-medium"
                    : "border-transparent text-ink-muted hover:text-ink"
                }`}
              >
                <Icon size={14} /> {label}
              </button>
            ))}
          </div>

          {tab === "files" && (
            <Card
              title={`输出文件（${files.length}）`}
              actions={
                <div className="flex gap-2">
                  <button className="btn-ghost" onClick={() => packageDownload("tar.gz")}>
                    <Download size={14} /> tar.gz
                  </button>
                  <button className="btn-ghost" onClick={() => packageDownload("zip")}>
                    <Download size={14} /> zip
                  </button>
                  {shareLink && (
                    <a href={shareLink} className="btn-ghost text-emerald-700">
                      <Share2 size={14} /> 分享
                    </a>
                  )}
                </div>
              }
            >
              <div className="overflow-x-auto">
                <table className="w-full">
                  <thead className="bg-surface-muted">
                    <tr>
                      <th className="th">文件名</th>
                      <th className="th">大小</th>
                      <th className="th">修改时间</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-surface-border">
                    {files.map((f) => (
                      <tr key={f.name} className="hover:bg-surface-muted/60">
                        <td className="td font-mono text-xs">{f.name}</td>
                        <td className="td tabular text-ink-muted">{f.size_human}</td>
                        <td className="td text-ink-faint">{new Date(f.modified).toLocaleString()}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </Card>
          )}

          {tab === "volcano" && (
            <Card title="差异表达结果" subtitle="从产物目录选择一个 DE 表">
              {csvCandidates.length === 0 ? (
                <EmptyState title="没有可解析的表格" description="目录中未找到 .csv/.tsv 文件。" />
              ) : (
                <div className="p-4 space-y-3">
                  <div className="flex flex-wrap gap-2">
                    {csvCandidates.map((f) => (
                      <button
                        key={f.name}
                        className="btn-ghost border border-surface-border"
                        onClick={() => loadCsv(`${outputDir.replace(/\/$/, "")}/${f.name}`, "de")}
                      >
                        <FileText size={13} /> {f.name}
                      </button>
                    ))}
                  </div>
                  {deRows.length > 0 ? (
                    <div className="overflow-x-auto rounded-lg border border-surface-border max-h-[420px]">
                      <table className="w-full">
                        <thead className="bg-surface-muted sticky top-0">
                          <tr>
                            <th className="th">基因</th>
                            <th className="th">log2FC</th>
                            <th className="th">p / padj</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-surface-border">
                          {[...deRows]
                            .sort((a, b) => Math.abs(b.log2fc) - Math.abs(a.log2fc))
                            .slice(0, 200)
                            .map((r, i) => (
                              <tr key={`${r.gene}-${i}`}>
                                <td className="td font-mono text-xs">{r.gene}</td>
                                <td className={`td tabular ${r.log2fc > 0 ? "text-red-600" : "text-blue-600"}`}>
                                  {r.log2fc.toFixed(2)}
                                </td>
                                <td className="td tabular text-ink-muted">
                                  {Number.isFinite(r.pval) ? r.pval.toExponential(2) : "—"}
                                </td>
                              </tr>
                            ))}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <p className="text-xs text-ink-faint">选择文件后按 |log2FC| 排序显示前 200 行。</p>
                  )}
                </div>
              )}
            </Card>
          )}

          {tab === "cnv" && (
            <Card title="拷贝数" subtitle="从 CNVkit .cnr/.cns 读取">
              {cnvCandidates.length === 0 ? (
                <EmptyState title="没有 CNV 结果文件" description="未找到 .cnr / .cns / .bed。" />
              ) : (
                <div className="p-4 space-y-3">
                  <div className="flex flex-wrap gap-2">
                    {cnvCandidates.map((f) => (
                      <button
                        key={f.name}
                        className="btn-ghost border border-surface-border"
                        onClick={() => loadCsv(`${outputDir.replace(/\/$/, "")}/${f.name}`, "cnv")}
                      >
                        <Table2 size={13} /> {f.name}
                      </button>
                    ))}
                  </div>
                  {cnvRows.length > 0 ? (
                    <div className="space-y-1">
                      {cnvRows.slice(0, 60).map((r, i) => {
                        const abs = Math.min(Math.abs(r.value), 2);
                        const pct = (abs / 2) * 50;
                        return (
                          <div key={i} className="flex items-center gap-2 text-xs">
                            <span className="w-16 font-mono text-ink-muted shrink-0">{r.chrom}</span>
                            <div className="flex-1 h-3 bg-surface-muted rounded relative overflow-hidden">
                              <div className="absolute inset-y-0 left-1/2 w-px bg-surface-border" />
                              <div
                                className={`absolute inset-y-0 ${r.value >= 0 ? "bg-red-500" : "bg-blue-500"}`}
                                style={
                                  r.value >= 0
                                    ? { left: "50%", width: `${pct}%` }
                                    : { right: "50%", width: `${pct}%` }
                                }
                              />
                            </div>
                            <span className="w-12 text-right tabular text-ink">{r.value.toFixed(2)}</span>
                          </div>
                        );
                      })}
                      <p className="pt-2 text-xs text-ink-faint">
                        显示前 {Math.min(cnvRows.length, 60)} / {cnvRows.length} 段；红=扩增，蓝=缺失。
                      </p>
                    </div>
                  ) : (
                    <p className="text-xs text-ink-faint">选择文件以加载拷贝数谱。</p>
                  )}
                </div>
              )}
            </Card>
          )}

          {tab === "report" && (
            <Card title="分析报告">
              {files.filter((f) => /(report|\.md$|\.html$)/i.test(f.name)).length === 0 ? (
                <EmptyState title="未找到报告文件" description=".md / .html / report* 均未出现在产物目录。" />
              ) : (
                <ul className="divide-y divide-surface-border">
                  {files
                    .filter((f) => /(report|\.md$|\.html$)/i.test(f.name))
                    .map((f) => (
                      <li key={f.name} className="px-5 py-3 flex items-center gap-2">
                        <FileText size={15} className="text-primary-600 shrink-0" />
                        <span className="font-mono text-xs text-ink">{f.name}</span>
                        <span className="flex-1" />
                        <span className="text-xs text-ink-faint tabular">{f.size_human}</span>
                      </li>
                    ))}
                </ul>
              )}
            </Card>
          )}
        </>
      )}
    </div>
  );
}
