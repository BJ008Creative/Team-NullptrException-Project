import { lazy, Suspense } from "react";
import { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter, Link, NavLink, Navigate, Route, Routes, useLocation, useNavigate, useSearchParams } from "react-router-dom";
import { QueryClient, QueryClientProvider, useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronDown, History, SquarePen, ArrowRight, Bell, ChartNoAxesColumnIncreasing, CircleCheck, ClipboardList, Clock3, Flag,
  House, Menu, BellRing, CircleUserRound, Eye, EyeOff, Layers3, ListChecks, LogOut, Map, MapPin, MessageSquareText, Plus, Settings, ShieldCheck, Sparkles, UsersRound } from "lucide-react";
import { api, categories, date, err, send, statusLabels, type Page, type Account, type Invitation, type Issue, type Notice, type PublicIssue, type Status } from "./api";
import { Button } from "./components/ui/button";
import { CategoryIcon, Empty, Fault, IssueRows, Metric, SectionHead, Pager, QueryState } from "./ui";
import { ChatPage } from "./chat";
import { IssueDetail } from "./issues";
import { DeveloperAccess } from "./settings";
import "@fontsource/poppins/latin-400.css";
import "@fontsource/poppins/latin-500.css";
import "@fontsource/poppins/latin-700.css";
import "./styles.css";
import "./amal.css";

const IssueMap = lazy(() => import("./issue-map"));
const queryClient = new QueryClient({defaultOptions: {queries: {retry: false, staleTime: 15000}}});
const devEmails = {citizen: "citizen@civicdesk.test", admin: "roads@civicdesk.test", volunteer: "volunteer@civicdesk.test"};
function home(role: Account["role"]) {
  return role === "admin" ? "/admin/dashboard" : "/citizen/chat";
}

const citizenNav = [
  {path: "chat", text: "Assistant", icon: MessageSquareText},
  {path: "settings", text: "Settings", icon: Settings},
  {path: "complaints", text: "My complaints", icon: ClipboardList},
  {path: "map", text: "Issue map", icon: Map},
  {path: "verification", text: "Verification", icon: ShieldCheck},
];
const adminNav = [
  {path: "settings", text: "Settings", icon: Settings},
  {path: "dashboard", text: "Overview", icon: House}, {path: "complaints", text: "Department queue", icon: ClipboardList},
  {path: "chat", text: "Department assistant", icon: MessageSquareText}, {path: "verification", text: "Verification", icon: ShieldCheck},
  {path: "analytics", text: "Analytics", icon: ChartNoAxesColumnIncreasing},
];

function WelcomeTitle() {
  const title = "JanSetu is here to let your voice be heard.";
  const [count, setCount] = useState(0);
  useEffect(() => {
    const reduced = matchMedia("(prefers-reduced-motion: reduce)");
    let index = 0;
    const timer = window.setInterval(() => {
      setCount(++index);
      if (index >= title.length) clearInterval(timer);
    }, 58);
    function finish() {
      if (reduced.matches) { clearInterval(timer); setCount(title.length); }
    }
    finish();
    reduced.addEventListener("change", finish);
    return () => { clearInterval(timer); reduced.removeEventListener("change", finish); };
  }, []);
  return <h1 aria-label={title}><span aria-hidden="true">{title.slice(0, count)}
    {count < title.length && <span className="untyped">{title.slice(count)}</span>}</span></h1>;
}

function Login() {
  const client = useQueryClient();
  const navigate = useNavigate();
  const meta = useQuery({queryKey: ["meta"], queryFn: () => api<{demo: boolean}>("/meta")});
  const [authParams, setAuthParams] = useSearchParams();
  const authView = authParams.get("view");
  const register = authView === "register";
  function setRegister(value: boolean) {setAuthParams({view: value ? "register" : "signin"}, {replace: true});}
  const [identity, setIdentity] = useState<"citizen" | "admin">("citizen");
  const admin = identity === "admin";
  const [invitation, setInvitation] = useState("");
  const [email, setEmail] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [password, setPassword] = useState("");
  const [name, setName] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  async function submit() {
    setBusy(true); setError("");
    try {
      const route = !register ? "login" : admin ? "register-admin" : "register";
      const account = await send<Account>(`/auth/${route}`, {
        email, password, ...(register ? {name} : {}), ...(register && admin ? {invitation: invitation.trim()} : {})
      });
      if (account.role === "citizen" && window.isSecureContext && navigator.geolocation) {
        const locationKey = `jansetu-auto-location:${account.email}`;
        if (localStorage.getItem(locationKey) === null) {
          navigator.geolocation.getCurrentPosition(() => {
            if (localStorage.getItem(locationKey) === null) localStorage.setItem(locationKey, "true");
          }, () => undefined, {timeout: 20000, maximumAge: 30000});
        }
      }
      client.removeQueries({predicate: query => query.queryKey[0] !== "account"});
      client.setQueryData(["account"], account);
      navigate(home(account.role), {replace: true});
    } catch (error) {setError(err(error));}
    finally {setBusy(false);}
  }
  function switchRole(role: "citizen" | "admin") {
    setPassword(""); setShowPassword(false); setInvitation(""); setIdentity(role); setRegister(false); setEmail(current => !current || Object.values(devEmails).includes(current) ? (meta.data?.demo ? devEmails[role] : "") : current); setError("");
  }
  return <main className="login-shell">
    <header className="login-header">
      <Link to="/login"><img className="jansetu-mark" src="/jansetu-logo.png" alt=""/>JanSetu</Link>
    </header>
    <div className="login-waves" aria-hidden="true"/>
    {!authView ? <section className="login-welcome">
      <WelcomeTitle/>
      <p>Make your first query today</p>
      <Button asChild className="login-start"><Link to="?view=signin">Sign in</Link></Button>
      <Link className="login-create" to="?view=register">Create a citizen account</Link>
    </section> : <section className="login-side">
      <div className="login-form">
        <h2>{register ? (admin ? "Create an admin account" : "Create an account") : "Welcome to JanSetu"}</h2>
        <p>{register ? (admin ? "Use the one-time invite code from your department." : "Create a citizen account to report and track issues.") : "Sign in to your workspace."}</p>
        <div className="role-switch" aria-label="Sign-in experience">
          <button type="button" aria-pressed={identity === "citizen"} className={identity === "citizen" ? "active" : ""} onClick={() => switchRole("citizen")}><UsersRound size={17}/>Citizen</button>
          <button type="button" aria-pressed={identity === "admin"} className={identity === "admin" ? "active" : ""} onClick={() => switchRole("admin")}><ShieldCheck size={17}/>Administrator</button>
        </div>
        <form className="form" onSubmit={e => {e.preventDefault(); void submit();}}>
          {register && <label>Full name<input value={name} onChange={e => setName(e.target.value)} placeholder="Your name" maxLength={100} required autoComplete="name"/></label>}
          <label>Email address<input value={email} type="email" autoComplete="username" onChange={e => setEmail(e.target.value)} placeholder="you@example.com" required/></label>
          {register && admin && <label>Department invite code
            <input value={invitation} onChange={e => setInvitation(e.target.value)} autoComplete="off"
              placeholder="Enter your one-time code" required maxLength={128} spellCheck={false}/>
          </label>}
          <div className="login-password">
            <label htmlFor="login-password">Password</label>
            <div className="password-field">
              <input id="login-password" value={password} type={showPassword ? "text" : "password"}
                autoComplete={register ? "new-password" : "current-password"} autoCapitalize="none" spellCheck={false}
                onChange={e => setPassword(e.target.value)} placeholder={register ? "At least 12 characters" : "Enter your password"}
                minLength={register ? 12 : 1} required/>
              <button type="button" aria-label={showPassword ? "Hide password" : "Show password"}
                aria-controls="login-password" onClick={() => setShowPassword(current => !current)}>
                {showPassword ? <EyeOff size={19}/> : <Eye size={19}/>}
              </button>
            </div>
          </div>
          <Fault message={error}/>
          <Button type="submit" disabled={busy}>{busy ? "Please wait…" : register ? "Create account" : "Sign in"}<ArrowRight size={18}/></Button>
        </form>
        <div className="login-register">{register ? "Already have an account?" : "New to JanSetu?"}
          <button className="text-link" onClick={() => {setPassword(""); setShowPassword(false); setInvitation(""); setRegister(!register); setError("");}}>{register ? "Sign in" : admin ? "Create an admin account" : "Create a citizen account"}</button></div>
        {meta.data?.demo && !register && <div className="demo-help"><strong>Try a synthetic account</strong><p>Use the password supplied during demo setup.</p>
          <div>{Object.entries(devEmails).map(([label, account]) => <button key={label} onClick={() => {setPassword(""); setShowPassword(false); setInvitation(""); setEmail(account); setIdentity(label === "admin" ? "admin" : "citizen");}}>{label}</button>)}</div></div>}
      </div>
    </section>}
  </main>;
}

function Shell({user}: {user: Account}) {
  const client = useQueryClient();
  const location = useLocation();
  const navigate = useNavigate();
  const admin = user.role === "admin", prefix = `/${user.role}`;
  const nav = admin ? adminNav : citizenNav;
  const threads = useQuery({queryKey: ["threads", user.email],
    queryFn: () => api<{id: string; title: string}[]>("/chat/threads")});
  const [selected, setSelected] = useState<string>();
  const urlThread = new URLSearchParams(location.search).get("thread");
  const active = urlThread || selected || threads.data?.[0]?.id || "main";
  useEffect(() => {
    if (urlThread) setSelected(urlThread);
    drawer.current?.close();
  }, [location.pathname, urlThread]);
  const [recentOpen, setRecentOpen] = useState(true);
  const drawer = useRef<HTMLDialogElement>(null);
  const [mobile, setMobile] = useState(() => matchMedia("(max-width:680px)").matches);
  useEffect(() => {
    const query = matchMedia("(max-width:680px)");
    const update = () => setMobile(query.matches);
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);
  const [creating, setCreating] = useState(false);
  const [chatError, setChatError] = useState("");
  function openChat(id: string) {
    setSelected(id);
    drawer.current?.close();
    setChatError("");
    navigate(prefix + "/chat?thread=" + encodeURIComponent(id));
  }
  async function newChat() {
    if (creating) return;
    setCreating(true);
    try {
      const row = await send<{id: string}>("/chat/threads", {});
      openChat(row.id);
      setRecentOpen(true);
    } catch (e) {setChatError(err(e));}
    finally {setCreating(false);}
  }
  const [noticePage, setNoticePage] = useState(1);
  const notifications = useQuery({queryKey: ["notifications", noticePage],
    queryFn: () => api<Page<Notice> & {unread: number}>(`/notifications?page=${noticePage}`), refetchInterval: 30000});
  const unread = notifications.data?.unread ?? 0;
  const [logoutError, setLogoutError] = useState("");
  async function logout() {
    try {
      await send("/auth/logout", {});
      client.removeQueries({predicate: query => query.queryKey[0] !== "account"});
      client.setQueryData(["account"], null);
      navigate("/login", {replace: true});
    } catch (error) {setLogoutError(err(error));}
  }
  const [collapsed, setCollapsed] = useState(false);
  const chatMenu = <div className="chat-menu">
    <button type="button" title="New chat" aria-label="New chat" disabled={creating} onClick={newChat}>
      <SquarePen/><span>New chat</span>
    </button>
    <button type="button" title="Chat history" aria-label="Chat history" aria-expanded={recentOpen}
      onClick={() => {
        if (collapsed && !mobile) {setCollapsed(false); setRecentOpen(true);}
        else setRecentOpen(!recentOpen);
      }}>
      <History/><span>Chat history</span><ChevronDown className="history-chevron"/>
    </button>
    {recentOpen && <div className="chat-list">
      <QueryState query={threads}/>
      {!threads.isPending && !threads.error && !threads.data?.length && <small>No chats yet</small>}
      {threads.data?.map(row => <button type="button" key={row.id} title={row.title}
        aria-current={row.id === active && location.pathname.endsWith("/chat") ? "page" : undefined}
        onClick={() => openChat(row.id)}>{row.title}</button>)}
    </div>}
  </div>;
  const sidebar = (
    <aside className="sidebar" id="sidebar">
      <Link className="amal-brand" to={home(user.role)}><img className="jansetu-mark" src="/jansetu-logo.png" alt=""/>JanSetu</Link>
      <button className="sidebar-toggle" aria-controls="sidebar" aria-expanded={mobile || !collapsed}
        aria-label={mobile || !collapsed ? "Hide sidebar" : "Show sidebar"}
        onClick={() => mobile ? drawer.current?.close() : setCollapsed(!collapsed)}>
        <Menu size={24} strokeWidth={1.5}/>
      </button>
      <nav aria-label="Workspace navigation">{nav.map(({path, text, icon: Icon}) =>
        <NavLink className={({isActive}) => isActive ? "active" : ""} title={text} aria-label={text} to={`${prefix}/${path}`} key={path}><Icon size={19}/><span>{text}</span></NavLink>)}
        {chatMenu}
      </nav>
      <div className="amal-account">
        <CircleUserRound size={27}/><span title={user.name}>{user.name.split(" ")[0]}</span>
        <button aria-label="Sign out" title="Sign out" onClick={logout}><LogOut size={21}/></button>
      </div>
    </aside>
  );
  return <div className={`shell ${admin ? "department" : "resident"} ${!mobile && collapsed ? "collapsed" : ""}`}>
    {mobile ? <dialog className="mobile-drawer" ref={drawer} aria-label="Workspace menu"
      onClick={event => {
        if (event.target === event.currentTarget || (event.target as Element).closest("a")) drawer.current?.close();
      }}>{sidebar}</dialog> : sidebar}
    <div className="main-area">
      <header className="topbar">
        {mobile && <button className="drawer-open" aria-label="Show sidebar" aria-haspopup="dialog"
          onClick={() => drawer.current?.showModal()}><Menu size={24}/></button>}
        <Link className="amal-brand mobile-brand" to={home(user.role)}><img className="jansetu-mark" src="/jansetu-logo.png" alt=""/>JanSetu</Link>
        <Link className="bell" aria-label={notifications.data ? `Notifications, ${unread} unread` : "Notifications"} aria-current={location.pathname.endsWith("/notifications") ? "page" : undefined} to={`${prefix}/notifications`}>
          <BellRing size={31} fill="white"/>{unread > 0 && <b>{unread}</b>}
        </Link>
      </header>
      <main className={`content ${location.pathname.endsWith("/chat") ? "chat-content" : ""}`}>
        <Fault message={logoutError}/><Fault message={chatError} onDismiss={() => setChatError("")}/>
        <Routes>
          {admin && <Route path="dashboard" element={<Dashboard/>}/>}
          <Route path="settings" element={<ResidentSettings user={user}/>}/>
          <Route path="chat" element={threads.isPending ? <QueryState query={threads}/> : <ChatPage key={active} user={user} threadId={active}/>}/>
          <Route path="complaints" element={<Complaints user={user}/>}/>
          <Route path="notifications" element={<><QueryState query={notifications}/>{notifications.data && !notifications.error &&
            <Notifications user={user} rows={notifications.data.items} unread={unread} page={noticePage}
              total={notifications.data.total} change={setNoticePage}/>}</>}/>
          <Route path="verification" element={<VerificationPage user={user}/>}/>
          {!admin && <Route path="map" element={<PublicMap/>}/>}
          {admin && <Route path="analytics" element={<Analytics/>}/>}
          <Route path="developer-settings" element={<Navigate replace to={prefix + "/settings?keys=1"}/>}/>
          <Route path="*" element={<Navigate to={home(user.role)} replace/>}/>
        </Routes>
      </main>
    </div>
  </div>;
}

function ResidentSettings({user}: {user: Account}) {
  const [params] = useSearchParams();
  const locationKey = `jansetu-auto-location:${user.email}`;
  const [autoLocation, setAutoLocation] = useState(() => localStorage.getItem(locationKey) === "true");
  const [locationNotice, setLocationNotice] = useState("");
  function setLocation(enabled: boolean) {
    if (!enabled) {
      localStorage.setItem(locationKey, "false"); setAutoLocation(false); setLocationNotice(""); return;
    }
    if (!window.isSecureContext || !navigator.geolocation) {
      setLocationNotice("Location access requires HTTPS or localhost in a compatible browser."); return;
    }
    navigator.geolocation.getCurrentPosition(() => {
      localStorage.setItem(locationKey, "true"); setAutoLocation(true); setLocationNotice("Automatic location is enabled on this browser.");
    }, () => setLocationNotice("Allow this site to access your location in your browser settings, then try again."), {timeout: 20000});
  }
  return <section className="amal-settings">
    <h1>Settings</h1>
    {user.role === "citizen" && <details>
      <summary>Community preferences</summary>
      <CommunityPreferences/>
      <div className="settings-links">
        <label className="check"><input type="checkbox" checked={autoLocation} onChange={event => setLocation(event.target.checked)}/>
          Use my current location for complaints when a location is needed</label>
        <p role="status">{locationNotice}</p>
      </div>
    </details>}
    <details open={user.role === "admin" || params.has("keys")}>
      <summary>Developer Tools</summary>
      <DeveloperAccess/>
    </details>
  </section>;
}

function useSummary() {
  return useQuery({queryKey: ["issues", "summary"], queryFn: () => api<Record<string, number>>("/complaint-summary")});
}

function Dashboard() {
  const navigate = useNavigate();
  const issues = useQuery({queryKey: ["issues"], queryFn: () => api<Issue[]>("/complaints")});
  const notifications = useQuery({queryKey: ["notifications"], queryFn: () => api<Notice[]>("/notifications")});
  const rows = issues.data || [];
  const summary = useSummary();
  function open(id: string) {navigate(`/admin/complaints?issue=${id}`);}
  return <div className="department-overview">
    <div className="page-heading">
      <h1>Department overview</h1>
      <Button asChild><Link to="/admin/chat"><MessageSquareText size={17}/>Open assistant</Link></Button>
    </div>
    <QueryState query={summary}/>
    {summary.data && !summary.error &&
    <div className="metrics">
      <Metric label="Department complaints" value={summary.data.total} tone="violet" icon={<ClipboardList size={20}/>}/>
      <Metric label="Active" value={summary.data.NotResolved + summary.data.WorkInProgress} tone="blue" icon={<Clock3 size={20}/>}/>
      <Metric label="Awaiting verification" value={summary.data.AdminVerified} tone="amber" icon={<ShieldCheck size={20}/>}/>
      <Metric label="Completed" value={summary.data.Completed} tone="green" icon={<CircleCheck size={20}/>}/>
    </div>}
    <div className="dashboard-grid">
      <section className="panel"><SectionHead title="Priority queue">
        <Link className="text-link" to="/admin/complaints">View all <ArrowRight size={15}/></Link></SectionHead>
        <QueryState query={issues}/>
        {issues.data && !issues.error && <IssueRows issues={rows.slice(0,5)} admin onOpen={open}/>}
      </section>
      <section className="panel">
        <SectionHead title="Recent updates"><Link className="text-link" to="/admin/notifications">View all</Link></SectionHead>
        <QueryState query={notifications}/>
        {notifications.data && !notifications.error && <NoticeRows rows={notifications.data.slice(0,4)} onOpen={row => open(row.complaint_id)}/>}
      </section>
    </div>
  </div>;
}

function Complaints({user}: {user: Account}) {
  const [params, set] = useSearchParams();
  const selected = params.get("issue");
  const status = params.get("status") || "", category = params.get("category") || "";
  const sort = params.get("sort") || "priority", days = params.get("days") || "0";
  const page = Math.max(1, Number(params.get("page")) || 1);
  function change(name: string, value: string) {
    const next = new URLSearchParams(params);
    if (value) next.set(name, value); else next.delete(name);
    if (name !== "issue" && name !== "page") next.delete("page");
    set(next);
  }
  const admin = user.role === "admin";
  const filters = new URLSearchParams({status, category, sort, days, page:String(page)});
  const issues = useQuery({queryKey: ["issues", filters.toString()], queryFn: () => api<Page<Issue>>(`/complaints?${filters}`)});
  return <>
    <div className="page-heading"><div><h1>{admin ? "Department queue" : "My complaints"}</h1>
      <p>{admin ? "Track and prioritize work assigned to your department." : "Follow your reports from submission through verification."}</p></div>
      {!admin && <Button asChild><Link to="/citizen/chat"><Plus size={18}/>Report an issue</Link></Button>}</div>

    <div className="filters">
      <label>Status<select value={status} onChange={e => change("status", e.target.value)}><option value="">All statuses</option>
        {Object.entries(statusLabels).map(([key,label]) => <option key={key} value={key}>{label}</option>)}</select></label>
      <label>Category<select value={category} onChange={e => change("category", e.target.value)}><option value="">All categories</option>
        {Object.entries(categories).map(([key,label]) => <option key={key} value={key}>{label}</option>)}</select></label>
      <label>Submitted<select value={days} onChange={e => change("days", e.target.value)}><option value="0">Any time</option><option value="7">Past week</option><option value="30">Past month</option></select></label>
      {admin && <label>Sort by<select value={sort} onChange={e => change("sort", e.target.value)}><option value="priority">Highest priority</option><option value="recent">Recent updates</option></select></label>}
    </div>
    <QueryState query={issues}/>
    {issues.data && !issues.error && <section className="panel"><SectionHead title={`${issues.data.total} complaints`}/>
      <IssueRows issues={issues.data.items} admin={admin} onOpen={id => change("issue", id)}/>
      <Pager page={page} total={issues.data.total} change={n => change("page", String(n))}/></section>}
    {selected && <IssueDetail id={selected} admin={admin} readOnly={!admin} onClose={() => change("issue", "")}/>}
  </>;
}

function PublicMap() {
  const [params] = useSearchParams();
  const focus = params.get("focus") || "";
  const query = useQuery({queryKey: ["public", focus], queryFn: () => api<PublicIssue[]>("/public?focus=" + encodeURIComponent(focus)), refetchInterval: 15000});
  return <>
    <div className="page-heading"><div><h1>Issue map</h1><p>Explore reported issues that residents chose to share.</p></div></div>
    <Button asChild variant="outline"><Link to="/citizen/complaints">Back to My complaints</Link></Button>
    <QueryState query={query}/>
    {focus && query.data && !query.data.some(row => row.id === focus) && <p>This issue is no longer on the public map.</p>}
    <section className="panel map-panel"><Suspense fallback={<p role="status">Loading street map…</p>}><IssueMap focus={focus} issues={query.data || []}/></Suspense>
      <div className="map-legend">{Object.entries(categories).map(([key, label]) => <span key={key}><CategoryIcon category={key}/>{label}</span>)}</div></section>
  </>;
}

function NoticeRows({rows, onOpen}: {rows?: Notice[]; onOpen: (row: Notice) => void}) {
  if (!rows?.length) return <Empty title="You’re up to date" text="Complaint and verification updates will appear here."/>;
  return <div className="notice-rows">{rows.map(row => <button key={row.id} onClick={() => onOpen(row)}>
    <span className="notice-icon"><Bell size={16}/></span><span>{row.message}<small>{date(row.at)} · {row.delivery}</small></span>
    {!row.read && <i aria-label="Unread"/>}</button>)}</div>;
}

function Notifications({user, rows, unread, page, total, change}: {user: Account; rows: Notice[];
  unread: number; page: number; total: number; change: (page: number) => void}) {
  const client = useQueryClient();
  const navigate = useNavigate();
  const [fault, setFault] = useState("");
  return <>
    <div className="page-heading"><div><h1>Notifications</h1><p>Updates about your reports, assignments, and verification requests.</p></div>
      <Button className="mark-read" disabled={!unread} onClick={async () => {
        try {await send("/notifications/read", {}); await client.invalidateQueries({queryKey: ["notifications"]});}
        catch (error) {setFault(err(error));}
      }}><ListChecks size={17}/>Mark all read</Button></div>
    <Fault message={fault} onDismiss={() => setFault("")}/>
    <p className="notice-count">{unread} unread across {total} notifications. Mark all read applies to every page.</p>
    <section className="panel"><NoticeRows rows={rows} onOpen={row => {
      const id = row.complaint_id;
      if (row.target === "verification") navigate(`/citizen/chat?verify=${row.invitation}`);
      else if (row.target === "map") navigate(`/citizen/map?focus=${id}`);
      else if (id) navigate(`/${user.role}/${user.role === "admin" ? "complaints" : "chat"}?issue=${id}`);
    }}/><Pager page={page} total={total} change={change}/></section>
  </>;
}

function CommunityPreferences() {
  const client = useQueryClient();
  const prefs = useQuery({queryKey: ["preferences"], queryFn: () => api<{verify: boolean; nearby: boolean; lat: number; lng: number} | null>("/preferences")});
  const [verify, setVerify] = useState(false);
  const [nearby, setNearby] = useState(false);
  const [lat, setLat] = useState("");
  const [lng, setLng] = useState("");
  const [problem, setProblem] = useState("");
  const [saved, setSaved] = useState(false);
  useEffect(() => {if (prefs.data) {
    setVerify(prefs.data.verify); setNearby(prefs.data.nearby); setLat(String(prefs.data.lat)); setLng(String(prefs.data.lng));
  }}, [prefs.data]);
  return <section className="panel">
        <QueryState query={prefs}/>
        {!prefs.isPending && !prefs.error && <form className="form panel-body" onChange={() => setSaved(false)} onSubmit={async e => {
          e.preventDefault(); setProblem(""); setSaved(false);
          try {
            if ((verify || nearby) && (!lat || !lng)) return setProblem("Use approximate location before saving.");
            await send("/preferences", verify || nearby ? {verify, nearby, lat: +lat, lng: +lng} : {verify, nearby}, "PUT");
            if (!verify && !nearby) {setLat(""); setLng("");}
            await client.invalidateQueries({queryKey: ["preferences"]});
            setSaved(true);
          }
          catch (error) {setProblem(err(error));}
        }}>
          <label className="check"><input type="checkbox" checked={verify} onChange={e => setVerify(e.target.checked)}/>Invite me to verify nearby repairs</label>
          <label className="check"><input type="checkbox" checked={nearby} onChange={e => setNearby(e.target.checked)}/>Notify me of nearby high-priority issues</label>
          {verify || nearby ? <><p>{lat && lng ? "Approximate location set." : "Share your approximate location to find nearby issues."}</p>
          <Button variant="outline" type="button" onClick={() => {
            if (!navigator.geolocation) return setProblem("Location access is unavailable in this browser.");
            navigator.geolocation.getCurrentPosition(result => {setProblem(""); setSaved(false); setLat(result.coords.latitude.toFixed(2)); setLng(result.coords.longitude.toFixed(2));},
              failure => setProblem(failure.message), {timeout: 12000});
          }}><MapPin size={16}/>Use approximate location</Button></> : <p>Saving with both options off removes your saved location.</p>}
          <Fault message={problem}/><Button>Save preferences</Button>{saved && <span className="text-success">Preferences saved</span>}
        </form>}</section>;
}

function VerificationPage({user}: {user: Account}) {
  const isAdmin = user.role === "admin";
  const inbox = useQuery({queryKey: ["verification"], queryFn: () => api<Invitation[]>("/verification")});
  const [page, setPage] = useState(1);
  const issues = useQuery({queryKey: ["issues", "verification", page],
    queryFn: () => api<Page<Issue>>(`/complaints?status=AdminVerified&page=${page}`)});
  const pending = issues.data?.items || [];
  const navigate = useNavigate();
  return <>
    <div className="page-heading"><div><h1>{isAdmin ? "Verification queue" : "Verification"}</h1>
      <p>{isAdmin ? "Review complaints awaiting confirmation and community outcomes." : "Review department repairs and help verify issues near you."}</p></div></div>
    {!isAdmin && <Button asChild variant="outline"><Link to="/citizen/complaints">Back to My complaints</Link></Button>}
    <div className="dashboard-grid verification-grid">
      <div className="stack">
        <section className="panel"><SectionHead title="Awaiting confirmation"/><QueryState query={issues}/>{issues.data && !issues.error && <><IssueRows issues={pending} admin={isAdmin}
          onOpen={id => navigate(`/${user.role}/${isAdmin ? "complaints" : "chat"}?issue=${id}`)}/><Pager total={issues.data.total} page={page} change={setPage}/></>}</section>
        <section className="panel"><SectionHead title="Community invitations"/>
          {inbox.error || inbox.isPending ? <QueryState query={inbox}/> : !inbox.data?.length ? <Empty title="No invitations yet" text="Community verification invitations will appear here."/> :
            <div className="invite-rows">{inbox.data.map(row => <div key={row.id}><CategoryIcon category={row.category}/>
              <div><strong>{categories[row.category]}</strong><small>{row.complaint_id} · {row.state} · {date(row.expires_at)}</small></div>
              {!isAdmin && row.state === "pending" && <Button asChild variant="outline"><Link to={`/citizen/chat?verify=${row.id}`}>Respond in chat</Link></Button>}</div>)}</div>}
        </section>
      </div>

    </div>
  </>;
}

function Analytics() {
  const query = useSummary();
  if (query.isPending || query.error || !query.data) return <QueryState query={query}/>;
  const summary = query.data;
  const groups = Object.keys(statusLabels) as Status[];
  const counts = groups.map(status => summary[status]);
  return <>
    <div className="page-heading"><div><h1>Department analytics</h1><p>Complaint status and service targets for your department.</p></div></div>

    <div className="metrics three"><Metric label="Department complaints" value={summary.total} detail="Current queue and resolved reports" tone="violet" icon={<ClipboardList size={19}/>}/>
      <Metric label="High priority" value={summary.high} detail="Priority score 65 or higher" tone="amber" icon={<Flag size={19}/>}/>
      <Metric label="Response target exceeded" value={summary.overdue}
        detail="Active complaints past target" tone="blue" icon={<Clock3 size={19}/>}/></div>
    <section className="panel chart"><SectionHead title="Complaints by status"/>
      <div className="panel-body">{groups.map((status, index) => <div className="chart-row" key={status}>
        <span>{statusLabels[status]}</span><progress max={Math.max(1, ...counts)} value={counts[index]}/><strong>{counts[index]}</strong>
      </div>)}</div></section>
  </>;
}

function App() {
  const account = useQuery({queryKey: ["account"], queryFn: () => api<Account>("/me"), staleTime: 5 * 60 * 1000});
  if (account.isPending) return <main className="app-loading"><img className="jansetu-mark" src="/jansetu-logo.png" alt=""/><span>Loading JanSetu…</span></main>;
  return <Routes>
    <Route path="/developer-tools" element={<Navigate replace to={!account.data ? "/login" :
      "/" + account.data.role + "/settings?keys=1"}/>}/>
    <Route path="/login" element={account.data ? <Navigate to={home(account.data.role)} replace/> : <Login/>}/>
    <Route path="/citizen/*" element={account.data?.role === "citizen" ? <Shell key={account.data.email} user={account.data}/> :
      <Navigate to={account.data ? "/admin/dashboard" : "/login"} replace/>}/>
    <Route path="/admin/*" element={account.data?.role === "admin" ? <Shell key={account.data.email} user={account.data}/> :
      <Navigate to={account.data ? "/citizen/chat" : "/login"} replace/>}/>
    <Route path="*" element={<Navigate to={account.data ? home(account.data.role) : "/login"} replace/>}/>
  </Routes>;
}

createRoot(document.getElementById("root")!).render(<QueryClientProvider client={queryClient}>
  <BrowserRouter><App/></BrowserRouter>
</QueryClientProvider>);
