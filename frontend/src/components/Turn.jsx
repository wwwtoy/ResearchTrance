import { useEffect } from "react";
import { useWebSocket } from "../hooks/useWebSocket";
import { isTerminal, useReportProgress } from "../hooks/useReportProgress";
import AgentFeed from "./AgentFeed";
import RunningStatus from "./RunningStatus";
import ReportView from "./ReportView";

export default function Turn({ report, onDrillDown, onDone, onRetry }) {
  const { progress, logs, error, wake } = useReportProgress(
    report.id, isTerminal(report.status) ? null : onDone
  );
  const status = progress?.status ?? report.status;
  const finished = isTerminal(status);
  const { events, done, connected } = useWebSocket(
    progress?.queued === false && !finished && !error?.permanent ? report.id : null
  );

  useEffect(() => {
    if (done) wake();
  }, [done, wake]);

  const mergedLogs = Array.from(new Map(
    [...events, ...logs].map((event) => [event.id, event])
  ).values()).sort((a, b) => a.id - b.id);

  return (
    <div className="space-y-4">
      <div className="flex justify-end">
        <div className="max-w-[85%] rounded-2xl rounded-tr-sm border border-white/10 bg-white/[0.05] px-4 py-2.5 text-[14px] text-white/90">
          {report.query}
        </div>
      </div>

      {error?.permanent ? (
        <p role="alert" className="text-sm text-rose-200">{error.message}</p>
      ) : finished ? (
        <>
          <p role="status" className="text-sm font-medium text-white/70">
            {status === "completed" ? "已完成" : "失败"}
          </p>
          <ReportView reportId={report.id} onDrillDown={onDrillDown} onRetry={onRetry} />
          {mergedLogs.length > 0 && (
            <details className="mt-4">
              <summary className="cursor-pointer text-sm text-white/60">执行记录</summary>
              <AgentFeed events={mergedLogs} done />
            </details>
          )}
        </>
      ) : (
        <RunningStatus
          events={mergedLogs}
          status={status}
          connected={connected}
          error={error?.message}
        />
      )}
    </div>
  );
}
