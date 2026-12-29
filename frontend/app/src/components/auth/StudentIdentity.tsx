import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { BadgeCheck, UserRound } from "lucide-react";
import { useRef, useState } from "react";
import { getAPIErrorCode, getJSON, putJSON } from "@/api/client";
import { Button } from "@/components/ui/Button";
import { Field } from "@/components/ui/Field";
import { Input } from "@/components/ui/Input";
import { useI18n } from "@/i18n/I18nProvider";

interface Identity { real_name: string | null; student_number: string | null }
const path = "/auth/student-identity";

const queryKey = ["student-identity"];

export function StudentIdentity({ onConfirmClass, joining }: { onConfirmClass?: () => void; joining?: boolean }) {
  const zh = useI18n().locale === "zh-CN";
  const client = useQueryClient();
  const identity = useQuery({ queryKey, queryFn: () => getJSON<Identity>(path) });
  const dialog = useRef<HTMLDialogElement>(null);
  const [prompt, setPrompt] = useState(false);
  const [confirmed, setConfirmed] = useState(false);
  const profile = identity.data;
  const locked = Boolean(profile?.real_name);
  const save = useMutation({
    onMutate: () => client.cancelQueries({ queryKey }),
    mutationFn: (data: Identity) => putJSON<Identity>(path, data),
    onSuccess: data => {
      client.setQueryData(queryKey, data);
      if (onConfirmClass) dialog.current?.close();
    },
    onError: () => void identity.refetch(),
  });
  const close = () => dialog.current?.close();
  function open() {
    if (locked && onConfirmClass) return onConfirmClass();
    save.reset();
    setPrompt(Boolean(onConfirmClass));
    if (!profile) void identity.refetch();
    dialog.current?.showModal();
  }

  return <>
    {onConfirmClass ? <Button disabled={identity.isPending || joining} onClick={open}>
      {zh ? "确认课程" : "Confirm class"}
    </Button> : <div className="flex flex-wrap items-center justify-between gap-3 border-t px-5 py-4 sm:px-6">
      <div className="min-w-0">
        <h3 className="text-sm font-semibold">{zh ? "实名认证" : "Student identity"}</h3>
        <p className="mt-1 break-words text-xs leading-5 text-muted-foreground">
          {locked ? profile?.real_name + " · " + profile?.student_number
            : zh ? "确认课程前需填写姓名和学号，保存后无法修改。" : "Enter your name and student ID before joining a class. You cannot change them after saving."}
        </p>
      </div>
      <Button variant="secondary" disabled={identity.isPending} onClick={open}>
        {locked ? <BadgeCheck className="text-primary" /> : <UserRound />}
        {locked ? zh ? "查看实名信息" : "View identity" : zh ? "填写实名" : "Add name & ID"}
      </Button>
    </div>}
    <dialog ref={dialog} onClose={e => { setConfirmed(false); e.currentTarget.querySelector("form")?.reset(); }} aria-labelledby="identity-heading" className="m-auto w-[calc(100%-2rem)] max-w-md rounded-xl border bg-card p-6 text-foreground shadow-xl backdrop:bg-slate-950/35">
      <h2 id="identity-heading" className="text-lg font-semibold">
        {prompt && !locked ? zh ? "请先完成实名认证" : "Confirm your identity first" : zh ? "实名信息" : "Name and student ID"}
      </h2>
      {prompt && profile && !locked ? <>
        <p className="mt-4 text-sm leading-6 text-muted-foreground">
          {zh ? "请填写姓名和学号，方便老师核对你的作答。保存后可返回这里确认课程。" : "Enter your name and student ID so your teacher can identify your work. After saving, return here to confirm the class."}
        </p>
        <div className="mt-4 flex justify-end gap-2">
          <Button variant="secondary" onClick={close}>{zh ? "取消" : "Cancel"}</Button>
          <Button onClick={() => setPrompt(false)}>{zh ? "去实名" : "Enter details"}</Button>
        </div>
      </> : profile ? <form className="mt-4 grid gap-4" onInput={e => { if ((e.target as HTMLInputElement).type !== "checkbox") setConfirmed(false); }} onSubmit={(event) => {
        event.preventDefault();
        if (locked || !confirmed || save.isPending) return;
        const data = new FormData(event.currentTarget);
        save.mutate({ real_name: String(data.get("name")).trim(), student_number: String(data.get("number")).trim() });
      }}>
        <p className="text-sm leading-6 text-muted-foreground">{locked
          ? (zh ? "实名信息已确认，无法修改。" : "Your identity is confirmed and cannot be changed.")
          : (zh ? "老师将看到你的姓名和学号。请仔细核对，确认保存后无法修改。" : "Teachers will see your name and student ID. Once saved, neither can be changed.")}</p>
        <Field label={zh ? "姓名" : "Full name"}><Input autoFocus={!locked} key={profile.real_name} name="name" defaultValue={profile.real_name ?? ""} readOnly={locked} required maxLength={128} /></Field>
        <Field label={zh ? "学号" : "Student ID"}><Input key={profile.student_number} name="number" defaultValue={profile.student_number ?? ""} readOnly={locked} required maxLength={128} /></Field>
        {!locked && <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" checked={confirmed} onChange={e => setConfirmed(e.target.checked)} required />
          {zh ? "我已核对，知道保存后不能修改" : "I understand that saving is permanent"}
        </label>}
        {!locked && save.isError && <p role="alert" className="text-sm text-danger">
          {getAPIErrorCode(save.error) === "account_read_only"
            ? (zh ? "账号当前为只读，无法保存实名信息。请联系管理员。" : "Your account is read-only. Contact an administrator to save your identity details.")
            : (zh ? "未能保存，请检查填写内容后重试。" : "Check both fields and try again.")}
        </p>}
        <div className="flex justify-end gap-2">
          <Button variant="secondary" onClick={close}>{zh ? "关闭" : "Close"}</Button>
          {!locked && <Button type="submit" disabled={!confirmed || save.isPending}>{zh ? "确认保存" : "Confirm and save"}</Button>}
        </div>
      </form> : <Button variant="ghost" onClick={close}>{identity.isError ? (zh ? "读取失败，关闭后重试" : "Close and try again") : (zh ? "正在读取…" : "Loading…")}</Button>}
    </dialog>
  </>;
}
