import { useEffect, useId, useState } from "react";
import { request } from "./api";
import { loadModelLibrary, type Catalog } from "./features/skills/model-api";
export default function ChatModelPicker({
  context,
  busy,
  ready,
  onError,
  configure,
}: {
  context: string;
  busy: boolean;
  ready: (value: boolean) => void;
  onError: (error: string) => void;
  configure: () => void;
}) {
  const [doc, setDoc] = useState<Catalog>();
  const [selected, setSelected] = useState("");
  const [saving, setSaving] = useState(false);
  const pickerId = useId();
  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const [catalog, preference] = await Promise.all([
          loadModelLibrary(),
          request<{ model: string }>(
            `/conversations/${encodeURIComponent(context)}/model`,
          ),
        ]);
        if (active) {
          setDoc(catalog);
          setSelected(preference.model);
          const id =
            preference.model ||
            catalog.defaults.chat ||
            catalog.defaults.general;
          const m = catalog.models.find((m) => m.id === id);
          ready(
            !!m?.enabled &&
              !m.unavailableReason &&
              !!catalog.services.find(
                (s) => s.id === m.serviceId && s.enabled && s.configured,
              ),
          );
        }
      } catch (e) {
        if (active) {
          ready(false);
          onError((e as Error).message);
        }
      }
    };
    void load();
    window.addEventListener("focus", load);
    window.addEventListener("beivymate-models-changed", load);
    return () => {
      active = false;
      window.removeEventListener("focus", load);
      window.removeEventListener("beivymate-models-changed", load);
    };
  }, [context]);
  const defaultId = doc?.defaults.chat || doc?.defaults.general;
  const defaultName = doc?.models.find((m) => m.id === defaultId)?.name;
  return (
    <div className="chat-model-choice">
      <label htmlFor={pickerId}>模型</label>
      <select
        id={pickerId}
        value={selected}
        disabled={busy || saving || !doc}
        onChange={async (e) => {
          const value = e.target.value;
          setSaving(true);
          try {
            await request(
              `/conversations/${encodeURIComponent(context)}/model`,
              { method: "PUT", body: JSON.stringify({ model: value }) },
            );
            setSelected(value);
            const id = value || defaultId;
            const m = doc?.models.find((m) => m.id === id);
            ready(
              !!m?.enabled &&
                !m.unavailableReason &&
                !!doc?.services.find(
                  (s) => s.id === m.serviceId && s.enabled && s.configured,
                ),
            );
            onError("");
          } catch (e) {
            onError((e as Error).message);
          } finally {
            setSaving(false);
          }
        }}
      >
        <option value="">
          默认{defaultName ? `：${defaultName}` : "（未配置）"}
        </option>
        {doc?.services.map((s) => (
          <optgroup key={s.id} label={s.name}>
            {doc.models
              .filter((m) => m.serviceId === s.id)
              .map((m) => (
                <option
                  key={m.id}
                  value={m.id}
                  disabled={
                    !m.enabled ||
                    !!m.unavailableReason ||
                    !s.enabled ||
                    !s.configured
                  }
                >
                  {m.name}
                </option>
              ))}
          </optgroup>
        ))}
      </select>
      {(!defaultName || !doc?.models.length) && (
        <button type="button" onClick={configure}>
          配置模型
        </button>
      )}
    </div>
  );
}
