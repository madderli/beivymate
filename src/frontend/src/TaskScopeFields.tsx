import type { Task } from "./model";

export function readTaskScope(data: FormData, suffix = "") {
  const read = (field: string) => {
    const key = field + suffix;
    const text = String(data.get(key) ?? "");
    data.delete(key);
    return [...new Set(text.split(/\r?\n/).map((item) => item.trim()).filter(Boolean))];
  };
  return { products: read("products"), projects: read("projects") };
}

export function TaskScopeFields({ task, suffix = "" }: { task?: Partial<Task>; suffix?: string }) {
  return (
    <div className="form-grid">
      <label>
        产品（选填）
        <textarea name={`products${suffix}`} rows={2} placeholder="每行一个产品" defaultValue={task?.products?.join("\n")} />
      </label>
      <label>
        项目（选填）
        <textarea name={`projects${suffix}`} rows={2} placeholder="每行一个项目" defaultValue={task?.projects?.join("\n")} />
      </label>
    </div>
  );
}
