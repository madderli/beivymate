import { useEffect, useState } from "react";
import { FolderOpen } from "lucide-react";
import { ApiError, request } from "./api";
import { Dialog } from "./components";
import { formatModifiedTime } from "./features/formatModifiedTime";

type PathCheck = { accessible: boolean; message?: string | null; checkedAt?: string };
type KnowledgeDetails = {
  sources: { id: string; name: string; paths: string[]; checks: Record<string, PathCheck> }[];
  supplementalPaths: string[];
  supplementalChecks: Record<string, PathCheck>;
  missingCount: number;
};

function Paths({ paths, checks = {} }: { paths: string[]; checks?: Record<string, PathCheck> }) {
  return (
    <ul className="ks-path-list ks-reference-list workspace-knowledge-paths">
      {paths.map((path) => {
        const check = checks[path];
        return (
          <li key={path}>
            <span className="ks-path-icon"><FolderOpen size={17} aria-hidden="true" /></span>
            <div className="workspace-knowledge-path">
              <div className="ks-path">{path}</div>
              {check?.message && <small className="workspace-knowledge-reason">{check.message}</small>}
            </div>
            <small className="workspace-knowledge-result">
              <span className={check?.accessible === false ? "ks-error" : undefined}>
                {check ? check.accessible ? "可访问" : "不可访问" : "待验证"}
              </span>
              {check?.checkedAt && <time dateTime={check.checkedAt}>{formatModifiedTime(check.checkedAt)}</time>}
            </small>
          </li>
        );
      })}
    </ul>
  );
}

export default function WorkspaceKnowledgeDialog({ id, name, canCheck, savedWithWarnings, close }: {
  id: string;
  name: string;
  canCheck: boolean;
  savedWithWarnings?: boolean;
  close: () => void;
}) {
  const [data, setData] = useState<KnowledgeDetails>();
  const [error, setError] = useState("");
  const [checking, setChecking] = useState(false);
  const [notice, setNotice] = useState(savedWithWarnings ? "工作空间已保存。部分补充知识路径不可访问，请查看原因。" : "");
  const url = `/workspaces/${encodeURIComponent(id)}/knowledge`;
  useEffect(() => {
    const controller = new AbortController();
    void request<KnowledgeDetails>(url, { signal: controller.signal })
      .then((result) => { if (!controller.signal.aborted) setData(result); })
      .catch((error) => { if (!controller.signal.aborted) setError(error.message); });
    return () => controller.abort();
  }, [url]);

  async function verify() {
    setChecking(true);
    setError("");
    setNotice("");
    try {
      const result = await request<KnowledgeDetails>(url + "/access", { method: "POST" });
      setData(result);
      setNotice("知识来源访问验证完成。");
    } catch (error) {
      setError(error instanceof ApiError && error.status === 404 && error.message === "请求失败（404）"
        ? "当前后端未提供访问验证，请更新并重启应用后重试。"
        : error instanceof Error ? error.message : "访问验证失败，请重试。");
    } finally {
      setChecking(false);
    }
  }

  return (
    <div className="skill-center-demo">
      <Dialog title={`${name} · 知识来源`} className="mr-dialog" close={close}>
        <div className="mr-dialog-body ks-detail-groups">
          {error && <p role="alert" className="ks-error">{error}</p>}
          {notice && <p role="status" className="ks-access-result">{notice}</p>}
          {data ? (
            <>
              {data.sources.map((source) => (
                <section key={source.id}>
                  <div className="ks-detail-heading"><strong>{source.name}</strong></div>
                  <Paths paths={source.paths} checks={source.checks} />
                </section>
              ))}
              {data.supplementalPaths.length > 0 && (
                <section>
                  <div className="ks-detail-heading"><strong>补充知识</strong></div>
                  <Paths paths={data.supplementalPaths} checks={data.supplementalChecks} />
                </section>
              )}
              {data.missingCount > 0 && <p className="ks-error">有 {data.missingCount} 项知识引用已不可用。</p>}
              {!data.sources.length && !data.supplementalPaths.length && !data.missingCount && (
                <p className="ks-empty">此工作空间暂无知识来源。</p>
              )}
            </>
          ) : !error && <p role="status">正在读取知识来源…</p>}
        </div>
        <footer className="mr-footer">
          {canCheck && data && (data.supplementalPaths.length > 0 || data.sources.some(({ paths }) => paths.length > 0)) && (
            <button disabled={checking} onClick={() => void verify()}>{checking ? "验证中…" : "访问验证"}</button>
          )}
          <button onClick={close}>关闭</button>
        </footer>
      </Dialog>
    </div>
  );
}
