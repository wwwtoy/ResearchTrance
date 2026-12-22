import { useState } from "react";
import AgentFeed from "./AgentFeed";

export default function RunningStatus({ events, status, connected, error }) {
  const [showDetails, setShowDetails] = useState(false);
  const latest = events.at(-1)?.message;
  return (
    <div className="glass overflow-hidden rounded-2xl">
      <div className="px-6 py-5">
        <p role="status" className="text-[15px] font-semibold text-white">
          {status === "pending" ? "排队中" : "执行中"}
        </p>
        {status === "pending" && (
          <p className="mt-1 text-sm text-white/55">等待执行研究任务。</p>
        )}
        {latest && <p className="mt-1 text-sm text-white/60">{latest}</p>}
        {error && <p role="alert" className="mt-2 text-sm text-amber-200">{error}</p>}
        <button
          type="button"
          aria-expanded={showDetails}
          onClick={() => setShowDetails((visible) => !visible)}
          className="mt-4 rounded-lg border border-white/10 px-2.5 py-1.5 text-[11px] text-white/55 hover:text-white"
        >
          {showDetails ? "收起执行详情" : "展开执行详情"}
        </button>
      </div>
      {showDetails && (
        <div className="border-t border-white/8 px-3 pb-3 pt-1">
          <AgentFeed events={events} connected={connected} />
        </div>
      )}
    </div>
  );
}
