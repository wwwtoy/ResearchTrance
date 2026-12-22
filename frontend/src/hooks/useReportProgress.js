import { useCallback, useEffect, useRef, useState } from "react";
import { getReportProgress } from "../api";

const INTERVAL = 2000;
const MAX_RETRY = 15000;

export function isTerminal(status) {
  return status === "completed" || status === "failed";
}

export function useReportProgress(reportId, onDone) {
  const [progress, setProgress] = useState(null);
  const [logs, setLogs] = useState([]);
  const [error, setError] = useState(null);
  const wakeRef = useRef(null);
  const callback = useRef(onDone);
  callback.current = onDone;
  const wake = useCallback(() => wakeRef.current?.(), []);

  useEffect(() => {
    let cursor = 0;
    let timer;
    let request;
    let stopped = false;
    let wakePending = false;
    let delay = INTERVAL;
    setProgress(null);
    setLogs([]);
    setError(null);

    function schedule(ms) {
      clearTimeout(timer);
      if (!stopped) timer = setTimeout(poll, ms);
    }

    async function poll() {
      if (stopped || request) return;
      request = new AbortController();
      const deadline = setTimeout(() => request?.abort(), 10000);
      let nextDelay = INTERVAL;
      try {
        const result = await getReportProgress(reportId, cursor, request.signal);
        if (stopped) return;
        cursor = result.next_cursor;
        setProgress(result);
        setLogs((previous) => [...previous, ...result.logs]);
        setError(null);
        delay = INTERVAL;
        if (result.has_more) {
          nextDelay = 0;
        } else if (isTerminal(result.status)) {
          stopped = true;
          callback.current?.(reportId, result.status);
        }
      } catch (err) {
        if (stopped) return;
        const permanent = [401, 403, 404].includes(err.code);
        setError({
          permanent,
          message: permanent ? err.message : "暂时无法读取进度，正在重试…",
        });
        stopped = permanent;
        nextDelay = delay;
        delay = Math.min(delay * 2, MAX_RETRY);
      } finally {
        clearTimeout(deadline);
        request = null;
        schedule(wakePending ? 0 : nextDelay);
        wakePending = false;
      }
    }

    wakeRef.current = () => {
      if (request) wakePending = true;
      else schedule(0);
    };
    schedule(0);
    return () => {
      stopped = true;
      clearTimeout(timer);
      request?.abort();
      wakeRef.current = null;
    };
  }, [reportId]);

  return { progress, logs, error, wake };
}
