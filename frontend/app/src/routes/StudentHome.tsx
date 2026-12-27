import { useMutation, useQuery } from "@tanstack/react-query";
import { BadgeCheck, Settings2, LogOut, UserRound } from "lucide-react";
import { useRef, useState } from "react";
import { StudentWork } from "./StudentWork";
import { OriginalStorage } from "@/components/tasks/OriginalStorage";
import { Link, useNavigate } from "react-router-dom";
import { getJSON, putJSON } from "@/api/client";
import { useCurrentUser, useLogout } from "@/api/hooks";
import { SmarTAIWordmark } from "@/components/brand/SmarTAIBrand";
import { LanguageToggle } from "@/components/layout/LanguageToggle";
import { Button } from "@/components/ui/Button";
import { Field } from "@/components/ui/Field";
import { Input } from "@/components/ui/Input";
import { useI18n } from "@/i18n/I18nProvider";

interface Identity { real_name: string | null; student_number: string | null }
const path = "/auth/student-identity";

function IdentityButton({ zh }: { zh: boolean }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const identity = useQuery({ queryKey: ["student-identity"], queryFn: () => getJSON<Identity>(path) });
  const [confirmed, setConfirmed] = useState(false);
  const save = useMutation({
    mutationFn: (data: Identity) => putJSON<Identity>(path, data),
    onSettled: () => identity.refetch(),
  });
  const profile = identity.data;
  const locked = Boolean(profile?.real_name);
  return <>
    <Button variant="secondary" onClick={() => { void identity.refetch(); dialog.current?.showModal(); }}>
      {locked ? <BadgeCheck size={16} className="text-primary" /> : <UserRound size={16} />}
      <span className="max-w-32 truncate">{profile?.real_name || (zh ? "填写实名" : "Add name & ID")}</span>
    </Button>
    <dialog ref={dialog} onClose={() => setConfirmed(false)} aria-labelledby="identity-heading" className="m-auto w-[calc(100%-2rem)] max-w-md rounded-xl border bg-card p-6 text-foreground shadow-xl backdrop:bg-slate-950/35">
      <h2 id="identity-heading" className="text-lg font-semibold">{zh ? "实名信息" : "Name and student ID"}</h2>
      {profile ? <form className="mt-4 grid gap-4" onInput={e => { if ((e.target as HTMLInputElement).type !== "checkbox") setConfirmed(false); }} onSubmit={(event) => {
        event.preventDefault();
        if (locked || !confirmed || save.isPending) return;
        const data = new FormData(event.currentTarget);
        save.mutate({ real_name: String(data.get("name")).trim(), student_number: String(data.get("number")).trim() });
      }}>
        <p className="text-sm leading-6 text-muted-foreground">{locked
          ? (zh ? "实名信息已确认，无法修改。" : "Your identity is confirmed and cannot be changed.")
          : (zh ? "老师将看到你的姓名和学号。请仔细核对，确认保存后无法修改。" : "Teachers will see your name and student ID. Once saved, neither can be changed.")}</p>
        <Field label={zh ? "姓名" : "Full name"}><Input key={profile.real_name} name="name" defaultValue={profile.real_name ?? ""} readOnly={locked} required maxLength={128} /></Field>
        <Field label={zh ? "学号" : "Student ID"}><Input key={profile.student_number} name="number" defaultValue={profile.student_number ?? ""} readOnly={locked} required maxLength={128} /></Field>
        {!locked && <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} required />
          {zh ? "我已核对，知道保存后不能修改" : "I understand that saving is permanent"}
        </label>}
        {!locked && save.isError && <p role="alert" className="text-sm text-danger">{zh ? "未能保存，请检查填写内容后重试。" : "Check both fields and try again."}</p>}
        <div className="flex justify-end gap-2">
          <Button variant="secondary" onClick={() => dialog.current?.close()}>{zh ? "关闭" : "Close"}</Button>
          {!locked && <Button type="submit" disabled={!confirmed || save.isPending}>{zh ? "确认保存" : "Confirm and save"}</Button>}
        </div>
      </form> : <Button variant="ghost" onClick={() => dialog.current?.close()}>{identity.isError ? (zh ? "读取失败，关闭后重试" : "Close and try again") : (zh ? "正在读取…" : "Loading…")}</Button>}
    </dialog>
  </>;
}

export default function StudentHome() {
  const zh = useI18n().locale === "zh-CN";
  const user = useCurrentUser().data;
  const identity = useQuery({ queryKey: ["student-identity"], queryFn: () => getJSON<Identity>(path) });
  const logout = useLogout();
  const navigate = useNavigate();
  return <div className="min-h-screen bg-muted/40">
    <header className="border-b bg-card">
      <div className="mx-auto flex max-w-7xl flex-wrap items-center gap-2 px-4 py-3 max-sm:gap-1 max-sm:[&>button]:px-2 md:px-8">
        <SmarTAIWordmark alt="SmarTAI" className="mr-auto w-20 sm:w-28 md:w-36" />
        <span className="mr-2 hidden max-w-44 truncate text-sm text-muted-foreground sm:block">{user?.username}</span>
        <Link title={zh ? "模型设置" : "Models"} aria-label={zh ? "模型设置" : "Models"} className="rounded-lg border p-2" to="?models=1"><Settings2 size={16}/></Link>
        <OriginalStorage compact/>
        <IdentityButton zh={zh} />
        <LanguageToggle />
        <Button variant="ghost" aria-label={zh ? "退出登录" : "Sign out"} onClick={() => logout.mutate(undefined, { onSettled: () => navigate("/student/login", { replace: true }) })}><LogOut size={16} /></Button>
      </div>
    </header>
    <main className="mx-auto max-w-7xl px-4 py-8 md:px-8">
      <StudentWork identified={!!identity.data?.real_name}/>
    </main>
  </div>;
}
