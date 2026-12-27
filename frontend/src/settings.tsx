import { useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, ChevronDown } from "lucide-react";
import { api, err, send } from "./api";
import { Button } from "./components/ui/button";
import { Fault } from "./ui";

const providers: Record<string, string> = {
  groq: "Groq", openai: "OpenAI", openrouter: "OpenRouter",
  jev: "Vercel AI Gateway", typesafe: "TypeSafe",
};
type KeyStatus = Record<string, boolean>;

type Models = {options: Record<string, string[]>; models: string[]};

function ModelPicker({label, choices, value, onChange}: {
  label: string; choices: Record<string, string>; value: string; onChange: (value: string) => void;
}) {
  const [open, setOpen] = useState(false);
  return <div className="provider-picker" onBlur={e => {
    if (!e.currentTarget.contains(e.relatedTarget)) setOpen(false);
  }} onKeyDown={e => {if (e.key === "Escape") setOpen(false);}}>
    <span>{label}</span>
    <button type="button" className="model-choice" aria-expanded={open} onClick={() => setOpen(!open)}>
      {choices[value] || "Choose a model"}<ChevronDown size={18}/>
    </button>
    {open && <div className="model-options" role="group" aria-label={label}>
      {Object.entries(choices).map(([id, name]) => <button type="button" key={id} aria-pressed={value === id}
        onClick={() => {onChange(id); setOpen(false);}}>{name}{value === id && <Check size={16}/>}</button>)}
    </div>}
  </div>;
}

function ChatModels() {
  const client = useQueryClient();
  const query = useQuery({queryKey: ["chatModels"], queryFn: () => api<Models>("/me/chat-models")});
  const [draft, setDraft] = useState<string[]>();
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  if (query.error) return <Fault message={err(query.error)}/>;
  if (!query.data) return null;
  const choices = Object.fromEntries(Object.entries(query.data.options).flatMap(([id, models]) =>
    models.map(model => [id + ":" + model, providers[id] + " · " + model])));
  const [primary = "", backup = ""] = draft ?? query.data.models;
  if (!Object.keys(choices).length) return <small>Save a chat provider key to choose models.</small>;
  return <fieldset className="form provider-access" disabled={busy}>
    <ModelPicker label="Chat model" choices={{"": "Automatic", ...choices}} value={primary}
      onChange={id => {setDraft(id ? [id] : []); setMessage("");}}/>
    {primary && <ModelPicker label="Fallback if unavailable" value={backup}
      choices={{"": "None", ...Object.fromEntries(Object.entries(choices).filter(([id]) => id !== primary))}}
      onChange={id => {setDraft(id ? [primary, id] : [primary]); setMessage("");}}/>}
    <div className="button-line"><Button type="button" disabled={!draft} onClick={async () => {
      setBusy(true);
      try {
        client.setQueryData(["chatModels"], await send<Models>("/me/chat-models", draft, "PUT"));
        setDraft(undefined); setMessage("Model preferences saved.");
        await client.invalidateQueries({queryKey: ["providerInfo"]});
      } catch (e) {setMessage(err(e));} finally {setBusy(false);}
    }}>Save models</Button><small role="status">{message}</small></div>
  </fieldset>;
}

export function DeveloperAccess() {
  const client = useQueryClient();
  const status = useQuery({queryKey: ["personalKeys"], queryFn: () => api<KeyStatus>("/me/keys")});
  const [provider, setProvider] = useState("groq");
  const [key, setKey] = useState("");
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const trigger = useRef<HTMLButtonElement>(null);
  const configured = !!status.data?.[provider];

  function reset(value: string) {
    setKey(value);
    setNotice("");
    setError("");
  }

  async function apply(action: "save" | "test" | "remove") {
    if (busy || !status.data) return;
    if (action === "remove" && !window.confirm("Remove your saved " + providers[provider] + " key?")) return;
    setBusy(true);
    setNotice("");
    setError("");
    try {
      if (action === "test") {
        await send("/me/keys/" + provider + "/test", {});
        setNotice("Connection verified.");
      } else {
        const result = await send<KeyStatus>("/me/keys", {
          [provider]: action === "remove" ? null : {key: key.trim()}
        }, "PUT");
        client.setQueryData(["personalKeys"], result);
        await client.invalidateQueries({queryKey: ["chatModels"]});
        setKey("");
        setNotice(action === "remove" ? "Key removed." : "Key saved.");
        await client.invalidateQueries({queryKey: ["providerInfo"]});
      }
    } catch (e) {setError(err(e));}
    finally {setBusy(false);}
  }

  return <><form className="form provider-access" onSubmit={e => {e.preventDefault(); void apply("save");}}>
    <div className="provider-picker" onBlur={e => {
      if (!e.currentTarget.contains(e.relatedTarget)) setOpen(false);
    }} onKeyDown={e => {
      if (e.key === "Escape") {setOpen(false); trigger.current?.focus();}
    }}>
      <label htmlFor="provider-choice">Provider</label>
      <button id="provider-choice" ref={trigger} type="button" aria-expanded={open}
        aria-controls={open ? "provider-options" : undefined} disabled={busy} onClick={() => setOpen(!open)}>
        {providers[provider]}<ChevronDown size={18}/>
      </button>
      {open && <div id="provider-options" role="group" aria-label="API providers">
        {Object.entries(providers).map(([id, label]) =>
          <button type="button" key={id} aria-pressed={provider === id} onClick={() => {
            if (provider !== id) {setProvider(id); reset("");}
            setOpen(false); trigger.current?.focus();
          }}>{label}{provider === id && <Check size={16}/>}</button>)}
      </div>}
    </div>
    <label>API key
      <input type="password" autoComplete="off" minLength={8} maxLength={1024} required
        disabled={busy || !status.data} value={key} onChange={e => reset(e.target.value)}
        placeholder={configured ? "Saved · enter a replacement key" : "Enter your API key"}/>
    </label>
    <Fault message={error || (status.error ? err(status.error) : "")} onDismiss={() => setError("")}/>
    <div className="button-line">
      <Button type="submit" disabled={busy || key.trim().length < 8}>Save key</Button>
      {configured && <>
        <Button type="button" variant="outline" disabled={busy || !!key} onClick={() => apply("test")}>Test key</Button>
        <button type="button" className="text-link" disabled={busy} onClick={() => apply("remove")}>Remove</button>
      </>}
      <small role="status">{busy ? "Please wait…" : notice}</small>
    </div>
  </form><ChatModels/> </>;
}
