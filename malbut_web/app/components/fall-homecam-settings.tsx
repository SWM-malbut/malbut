"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { ReactNode } from "react";
import type { FallSettingsView } from "../fall-settings-contract";
import { demoIncidentFetch } from "./fall-incidents-demo";

// 홈캠 설정 block from the reviewed mockup (Settings.dc.html). Only the owner
// changes settings; shared users see the current state.

type Request = (url: string, init?: RequestInit) => Promise<Response>;
function Switch({ checked, disabled, label, onChange }: {
  checked: boolean; disabled: boolean; label: string; onChange: () => void;
}) {
  return (
    <button type="button" role="switch" aria-checked={checked} aria-label={label} disabled={disabled}
      className={`fall-switch ${checked ? "is-on" : ""}`} onClick={onChange}><span /></button>
  );
}

function useFallSettings(deviceId: string, demo = false) {
  const base = `/api/devices/${encodeURIComponent(deviceId)}`;
  const request = useCallback<Request>((url, init) =>
    demo ? demoIncidentFetch(url, init) : fetch(url, init), [demo]);
  const [fall, setFall] = useState<FallSettingsView | null>(null);
  const [busy, setBusy] = useState("");
  const [message, setMessage] = useState("");
  const [saveError, setSaveError] = useState(false);

  const reads = useRef({ issued: 0, applied: 0 });
  const load = useCallback(async () => {
    const sequence = ++reads.current.issued;
    const fallResponse = await request(`${base}/fall-settings`, { cache: "no-store" }).catch(() => null);
    if (!fallResponse?.ok) return;
    const view: FallSettingsView | null = await fallResponse.json().catch(() => null);
    if (view && sequence > reads.current.applied) {
      reads.current.applied = sequence;
      setFall(view);
    }
  }, [base, request]);

  useEffect(() => {
    const order = reads.current;
    window.queueMicrotask(() => void load());
    const timer = window.setInterval(() => void load(), 5_000);
    return () => {
      window.clearInterval(timer);
      order.applied = order.issued;
    };
  }, [load]);

  const updateFall = async (field: "enabled" | "cloudConsent", value: boolean) => {
    if (!fall || busy) return;
    setBusy(field);
    setSaveError(false);
    setMessage("");
    try {
      const response = await request(`${base}/fall-settings`, {
        method: "PATCH", headers: { "content-type": "application/json" },
        body: JSON.stringify({ expectedRevision: fall.settings.settingsRevision, [field]: value }),
      });
      const body = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(body.error ?? "설정을 저장하지 못했어요.");
      setMessage("저장했어요. 말벗이 적용하면 상태가 바뀌어요.");
    } catch (reason) {
      setSaveError(true);
      setMessage(reason instanceof Error ? reason.message : "설정을 저장하지 못했어요.");
    } finally {
      await load();
      setBusy("");
    }
  };

  return { fall, busy, message, saveError, updateFall };
}

export function BringupFallToggle({ deviceId, disabled }: { deviceId: string; disabled: boolean }) {
  const { fall, busy, message, saveError, updateFall } = useFallSettings(deviceId);
  const report = fall?.reports?.[0];
  const enabled = fall?.settings.enabled ?? false;
  const applied = report?.applied && report.appliedRevision === fall?.settings.settingsRevision
    && report.enabled === enabled;
  let status = "설정 확인 중";
  if (fall) {
    if (busy) status = "저장 중";
    else if (applied) status = enabled ? "켜기 설정 적용 기록 있음" : "끄기 설정 적용 기록 있음";
    else if (fall.receiptState === "waiting") status = "로봇 적용 확인 중";
    else status = "로봇 적용 미확인";
  }
  return <div className="fall-settings-row">
    <span><strong>낙상 감지</strong><small role="status">{status}</small>
      {saveError && <small>{message}</small>}
    </span>
    <Switch label="낙상 감지" checked={enabled}
      disabled={disabled || !fall || !!busy || (!enabled && !fall.settings.cameraEnabled)}
      onChange={() => void updateFall("enabled", !enabled)} />
  </div>;
}

export function FallHomecamSettings({ deviceId, isOwner, cameraEnabled, recordingEnabled, microphoneEnabled,
  settingBusy, onUpdateSetting, demo = false, lastRow = null }: {
  deviceId: string;
  isOwner: boolean;
  cameraEnabled: boolean;
  recordingEnabled: boolean;
  microphoneEnabled: boolean;
  settingBusy: boolean;
  onUpdateSetting: (key: "cameraEnabled" | "monitoringEnabled" | "microphoneEnabled", value: boolean) => void;
  demo?: boolean;
  /** 목록 마지막 줄(음성으로 홈캠 사용, 목업 51번). */
  lastRow?: ReactNode;
}) {
  const { fall, busy, message, updateFall } = useFallSettings(deviceId, demo);

  const rows: Array<{ title: string; desc: string; checked: boolean; needsCamera: boolean; onChange: () => void; busy: boolean }> = [
    { title: "카메라 사용", desc: "끄면 실시간 보기·연속 녹화·영상 분석이 모두 멈춰요.", checked: cameraEnabled,
      needsCamera: false, busy: settingBusy, onChange: () => onUpdateSetting("cameraEnabled", !cameraEnabled) },
    { title: "연속 녹화", desc: "집 안 영상을 계속 저장해 7일 동안 다시 볼 수 있어요. 끄면 새 녹화만 멈춰요.",
      checked: recordingEnabled, needsCamera: true, busy: settingBusy,
      onChange: () => onUpdateSetting("monitoringEnabled", !recordingEnabled) },
    { title: "낙상 감지", desc: "말벗이 낙상을 살펴요. 끄면 녹화와 실시간 보기는 그대로예요.",
      checked: fall?.settings.enabled ?? false, needsCamera: true, busy: !fall || busy === "enabled",
      onChange: () => void updateFall("enabled", !fall?.settings.enabled) },
    { title: "클라우드 AI 확인 동의", desc: "낙상이 의심될 때·직접 신고한 순간의 AI 확인과 말벗 음성 대화 중 현재 화면(앞에 보기) 전송에 필요해요.",
      checked: fall?.settings.cloudConsent ?? false, needsCamera: true, busy: !fall || busy === "cloudConsent",
      onChange: () => void updateFall("cloudConsent", !fall?.settings.cloudConsent) },
    // Not in the mockup: the existing live microphone switch is kept so the feature does not disappear.
    // 영상 소리(목업 52번, 예전 "말벗 마이크")는 실시간 보기에서만 소리를 보내고, 카메라가 꺼지면 실시간 보기를 열 수 없다.
    { title: "영상 소리", desc: "실시간 보기에서 집 안 소리도 함께 들려요.", checked: microphoneEnabled,
      needsCamera: true, busy: settingBusy, onChange: () => onUpdateSetting("microphoneEnabled", !microphoneEnabled) },
  ];

  return (
    <div className="fall-page fall-settings">
      <div className="fall-list-head"><div><h2>홈캠 설정</h2></div></div>
      <div className="fall-tl-body">
        {!isOwner && <div className="fall-settings-banner">설정은 소유자만 바꿀 수 있어요. 지금 상태만 보여요.</div>}
        {message && <p className="fall-notice" role="status">{message}</p>}

        <div className="fall-card fall-settings-list">
          {rows.map((row) => {
            const blocked = row.needsCamera && !cameraEnabled;
            const disabled = !isOwner || blocked || row.busy;
            return (
              <div key={row.title} className={`fall-settings-row ${!isOwner || blocked ? "is-dim" : ""}`}>
                <span>
                  <strong>{row.title}</strong>
                  <small>{blocked ? "카메라가 꺼져 있어 동작하지 않아요." : row.desc}</small>
                  {row.title === "낙상 감지" && fall?.receiptState === "waiting" && <small>저장됨 · 말벗 적용 확인 중</small>}
                  {row.title === "낙상 감지" && fall?.receiptState === "no_response" && <small>말벗이 아직 적용했다고 알려 오지 않았어요</small>}
                </span>
                <Switch checked={row.checked && !blocked} disabled={disabled} label={row.title} onChange={row.onChange} />
              </div>
            );
          })}
          {lastRow}
        </div>

        <div className="fall-card is-flat">
          <h2>저장된 영상</h2>
          <div className="fall-sub">녹화 영상은 7일 동안 보관되고, 그 뒤에는 자동으로 지워져요. &quot;연속 녹화&quot;를 끄면 앞으로의 저장만 멈추고, 이미 저장된 영상은 7일이 지나면 지워져요.</div>
        </div>
      </div>
    </div>
  );
}
