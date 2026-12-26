import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { KeyRound, Settings2, Activity, Cpu } from "lucide-react";
import { api, date, err, send } from "./api";
import { Button } from "./components/ui/button";
import { Fault, SectionHead } from "./ui";

type Route = {provider: string; model: string; fallback_provider: string; fallback_model: string; fallback_enabled: boolean;
  timeout: number; retries: number; temperature: number; max_tokens: number};
type General = {consistency: number; priority_threshold: number; verification_km: number; verification_hours: number;
  sla_hours: number; image_mb: number; audio_mb: number; languages: string};
type Credential = {configured: boolean; stored: boolean; base_url: string};
type Health = {capability: string; provider: string; model: string; at: string; success: boolean; error: string | null; fallback: boolean; ms: number};
type DeveloperData = {general: General; models: Record<string, Record<string, string[]>>; capabilities: Record<string, string>;
  routes: Record<string, Route>; credentials: Record<string, Credential>; health: Health[]};

const capabilityNames: Record<string, string> = {"planner": "Central planner", "conversation": "General conversation", "jev": "Jev classification",
  "classifier": "Structured fallback classifier", "asr": "Speech transcription", "vision": "Image understanding",
  "comparison": "Evidence comparison", "embedding": "Embeddings", "summary": "Text normalization"};
const generalLabels: Record<keyof General, string> = {consistency:"Evidence consistency threshold", priority_threshold:"Nearby notification priority",
  verification_km:"Verification radius (km)", verification_hours:"Invitation expiry (hours)", sla_hours:"Response target (hours)",
  image_mb:"Image size limit (MB)", audio_mb:"Audio size limit (MB)", languages:"Transcription languages"};

export function SettingsPage() {
  const query = useQuery({queryKey: ["developer"], queryFn: () => api<DeveloperData>("/developer")});
  const [tab, setTab] = useState("Credentials");
  const [result, setResult] = useState("");
  return <>
    <div className="page-heading"><div><h1>Developer settings</h1><p>Configure AI providers, model capabilities, and workflow limits.</p></div></div>
    <div className="tabs">{["Credentials", "Models", "Health", "General"].map(tabName => <button key={tabName}
      className={tab === tabName ? "active" : ""} onClick={() => {setTab(tabName); setResult("");}}>{tabName}</button>)}</div>
    {query.isPending && <p className="loading">Loading settings…</p>}
    {query.isError && <Fault message={err(query.error)}/>}
    {query.data && <div className="settings-list">
      {tab === "Credentials" && Object.entries(query.data.credentials).map(([name, values]) =>
        <CredentialCard key={name} name={name} values={values} onModels={models => setResult(models)}/>)}
      {tab === "Credentials" && result && <div className="notice-box" role="status">{result}</div>}
      {tab === "Models" && Object.entries(query.data.routes).map(([key, route]) =>
        <ModelCard key={key} capability={key} original={route} data={query.data!}/>)}
      {tab === "Health" && <article className="panel"><SectionHead title="Recent provider requests"><Activity size={18}/></SectionHead>
        {query.data.health.length ? <div className="health-list">{query.data.health.map((row, i) => <div key={i}>
          <strong>{capabilityNames[row.capability] || row.capability}</strong><span>{row.provider} · {row.model}</span>
          <small>{row.success ? "Success" : row.error} · {row.ms} ms · {date(row.at)}{row.fallback && " · Fallback"}</small></div>)}</div>
          : <p className="panel-body">No configured model has handled a request yet.</p>}</article>}
      {tab === "General" && <GeneralCard original={query.data.general}/>}
    </div>}
  </>;
}

function CredentialCard({name, values, onModels}: {name: string; values: Credential; onModels: (value: string) => void}) {
  const client = useQueryClient();
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function action(kind: "save" | "test" | "remove") {
    setBusy(true); setError("");
    try {
      if (kind === "save") {
        await send(`/developer/credentials/${name}`, {key}, "PUT");
        setKey("");
      } else if (kind === "remove") {
        await api(`/developer/credentials/${name}`, {method: "DELETE"});
      } else {
        const result = await send<{models: string[]; verified: string[]}>(`/developer/test/${name}`, {});
        onModels(`${name} connection successful. ${result.models.length} models available. Verified capability entries: ${result.verified.join(", ") || "none"}.`);
      }
      await client.invalidateQueries({queryKey: ["developer"]});
    } catch (error) {setError(err(error));}
    finally {setBusy(false);}
  }
  return <article className="panel settings-card">
    <div className="settings-title"><span className="metric-icon violet"><KeyRound size={19}/></span>
      <div><h2>{name === "jev" ? "Jev · Vercel AI Gateway" : name === "groq" ? "Groq" : "OpenAI"}</h2><small>{values.base_url}</small></div>
      <span className={`status ${values.configured ? "Completed" : "NotResolved"}`}><i/>{values.configured ? "Configured" : "Configuration required"}</span>
    </div>
    <form className="form" onSubmit={e => {e.preventDefault(); void action("save");}}>
      <label>API key<input type="password" autoComplete="off" minLength={8} value={key} onChange={e => setKey(e.target.value)}
        placeholder={values.configured ? "••••••••" : "Enter provider key"} required/></label>
      <div className="button-line"><Button disabled={busy || !key}>Save key</Button>
        <Button variant="outline" disabled={busy || !values.configured} type="button" onClick={() => action("test")}>Test connection</Button>
        {values.stored && <Button variant="ghost" disabled={busy} type="button" onClick={() => action("remove")}>Remove key</Button>}</div>
    </form>
    <Fault message={error}/>
  </article>;
}

function ModelCard({capability, original, data}: {capability: string; original: Route; data: DeveloperData}) {
  const client = useQueryClient();
  const [route, setRoute] = useState(original);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");
  const [busy, setBusy] = useState(false);
  const models = (provider: string, fallback = false) => Object.entries(data.models[provider] || {}).filter(([, caps]) =>
    caps.includes(capability === "jev" && fallback && provider !== "jev" ? "json" : data.capabilities[capability]));
  function choose(provider: string, fallback = false) {
    const model = models(provider, fallback)[0]?.[0] || "";
    setRoute(current => fallback ? {...current, fallback_provider: provider, fallback_model: model} : {...current, provider, model});
  }
  async function save() {
    setError(""); setStatus(""); setBusy(true);
    try {
      await send(`/developer/routes/${capability}`, route, "PUT");
      setStatus("Saved");
      await client.invalidateQueries({queryKey: ["developer"]});
    } catch (error) {setError(err(error));}
    finally {setBusy(false);}
  }
  return <article className="panel settings-card">
    <div className="settings-title"><span className="metric-icon violet"><Cpu size={19}/></span><div>
      <h2>{capabilityNames[capability]}</h2><small>{(data.models[route.provider]?.[route.model] || []).join(" · ") || "Capability unverified"}</small></div></div>
    <form className="form" onSubmit={e => {e.preventDefault(); void save();}}>
      <div className="two-fields"><label>Provider<select value={route.provider} onChange={e => choose(e.target.value)}>
        {Object.keys(data.models).filter(p => models(p).length).map(p => <option key={p}>{p}</option>)}</select></label>
        <label>Primary model<select value={route.model} onChange={e => setRoute({...route, model: e.target.value})}>
          {models(route.provider).map(([m]) => <option key={m}>{m}</option>)}</select></label></div>
      <label className="check"><input type="checkbox" checked={route.fallback_enabled} onChange={e => setRoute({...route, fallback_enabled: e.target.checked})}/>Enable compatible fallback</label>
      {route.fallback_enabled && <div className="two-fields"><label>Fallback provider<select value={route.fallback_provider}
        required onChange={e => choose(e.target.value, true)}><option value="">Choose provider</option>
        {Object.keys(data.models).filter(p => models(p, true).length).map(p => <option key={p}>{p}</option>)}</select></label>
        <label>Fallback model<select value={route.fallback_model} required onChange={e => setRoute({...route, fallback_model: e.target.value})}>
          {models(route.fallback_provider, true).map(([m]) => <option key={m}>{m}</option>)}</select></label></div>}
      <details><summary>Request limits</summary><div className="two-fields">
        {([["timeout","Timeout (s)",3,60,1],["retries","Retries",0,2,1],["temperature","Temperature",0,1,.1],["max_tokens","Max tokens",128,3200,1]] as const).map(([key,label,min,max,step]) =>
          <label key={key}>{label}<input type="number" min={min} max={max} step={step} required value={route[key]} onChange={e => setRoute({...route, [key]: +e.target.value})}/></label>)}
      </div></details>
      <div className="button-line"><Button disabled={busy}>Save model settings</Button>{status && <span className="text-success">{status}</span>}</div>
      <Fault message={error}/>
    </form>
  </article>;
}

function GeneralCard({original}: {original: General}) {
  const client = useQueryClient();
  const [value, setValue] = useState(original);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState(false);
  return <article className="panel settings-card"><div className="settings-title"><span className="metric-icon violet"><Settings2 size={19}/></span><h2>Workflow limits</h2></div>
    <form className="form" onSubmit={async e => {e.preventDefault(); setError(""); setSaved(false);
      try {await send("/developer/general", value, "PUT"); setSaved(true); await client.invalidateQueries({queryKey: ["developer"]});}
      catch (error) {setError(err(error));}}}>
      <div className="two-fields">{Object.entries(generalLabels).map(([key, label]) => {
        const field = key as keyof General;
        return <label key={key}>{label}<input required type={field === "languages" ? "text" : "number"} step="any" value={value[field]}
          onChange={e => setValue({...value, [field]: field === "languages" ? e.target.value : +e.target.value})}/></label>;
      })}</div><Button>Save workflow settings</Button>{saved && <p className="text-success">Saved</p>}<Fault message={error}/>
    </form>
  </article>;
}
