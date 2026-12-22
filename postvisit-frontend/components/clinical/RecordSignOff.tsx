"use client";

import React, { useMemo, useState } from "react";
import { AlertTriangle, CheckCircle2, RefreshCw, ShieldCheck, Trash2 } from "lucide-react";
import { toast } from "sonner";
import { consultationsApi, UnsupportedItem } from "@/lib/api/consultations";

interface SignOffMedication {
  name?: string | null;
  strength?: string | null;
  frequency?: string | null;
  timing?: string | null;
  duration?: string | null;
  source_text?: string | null;
}

interface SignOffRecord {
  medications?: SignOffMedication[];
  unsupported_items?: UnsupportedItem[];
  doctor_confirmed_items?: UnsupportedItem[];
  doctor_review?: { reviewed_by?: string };
  extraction_provenance?: { method: string; provider?: string | null; model?: string | null };
}

interface ApiError {
  status?: number;
  message?: string;
  originalError?: { response?: { data?: { error?: { unsupported_items?: UnsupportedItem[] } } } };
}

interface RecordSignOffProps {
  consultationId: string;
  status?: string;
  medicalRecord?: SignOffRecord | null;
  onSignedOff?: () => void;
}

const CHECK_LABEL: Record<UnsupportedItem["check"], string> = {
  evidence: "No supporting sentence in the transcript",
  name: "Drug name not heard in the transcript",
  strength: "Strength not heard in the transcript",
  spelling: "Not a known medicine name",
};

// Same id rule as the server (src/guardrails/grounding_guardrail.py).
const flagKey = (name: string) => name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");

/**
 * Doctor sign-off of the extracted clinical record.
 *
 * Medications the server could not ground in the transcript (unsupported_items)
 * block sign-off: the doctor removes each one, or ticks "I checked the recording"
 * for each flag. For a misheard name ("spelling") the doctor can pick the
 * suggested medicine instead; the name is never changed without that click.
 * The server re-checks the final record and returns 409 with the open flags if
 * anything is still unresolved.
 */
export function RecordSignOff({ consultationId, status, medicalRecord, onSignedOff }: RecordSignOffProps) {
  const [removed, setRemoved] = useState<Set<number>>(new Set());
  const [renamed, setRenamed] = useState<Map<number, string>>(new Map());
  const [confirmed, setConfirmed] = useState<Set<string>>(new Set());
  const [serverFlags, setServerFlags] = useState<UnsupportedItem[] | null>(null);
  const [notes, setNotes] = useState("");
  const [busy, setBusy] = useState(false);

  const medications: SignOffMedication[] = medicalRecord?.medications || [];
  const flags = useMemo<UnsupportedItem[]>(
    () => serverFlags ?? medicalRecord?.unsupported_items ?? [],
    [serverFlags, medicalRecord]
  );
  const provenance = medicalRecord?.extraction_provenance;
  const openFlags = flags.filter(
    (f) =>
      !removed.has(f.medication_index) &&
      !confirmed.has(f.id) &&
      !(f.check === "spelling" && renamed.has(f.medication_index))
  );

  const flagsByMed = useMemo(() => {
    const m = new Map<number, UnsupportedItem[]>();
    for (const f of flags) m.set(f.medication_index, [...(m.get(f.medication_index) || []), f]);
    return m;
  }, [flags]);

  if (status === "completed" || status === "approved") {
    return (
      <div className="rounded-2xl border border-[#BBF7D0] bg-[#F0FDF4] p-4 flex items-center gap-2 text-xs text-[#166534]">
        <CheckCircle2 className="h-4 w-4" />
        Clinical record signed off{medicalRecord?.doctor_review?.reviewed_by ? ` by ${medicalRecord.doctor_review.reviewed_by}` : ""}.
        {medicalRecord?.doctor_confirmed_items?.length ? ` ${medicalRecord.doctor_confirmed_items.length} flagged item(s) confirmed.` : ""}
      </div>
    );
  }
  if (status !== "pending_doctor_review") return null;

  const toggle = <T,>(set: Set<T>, value: T, update: (s: Set<T>) => void) => {
    const next = new Set(set);
    if (next.has(value)) next.delete(value);
    else next.add(value);
    update(next);
  };

  const applySuggestion = (index: number, name: string) => {
    const next = new Map(renamed);
    if (next.get(index) === name) next.delete(index);
    else next.set(index, name);
    setRenamed(next);
  };

  const signOff = async () => {
    setBusy(true);
    try {
      const changed = removed.size > 0 || renamed.size > 0;
      const corrected = changed
        ? {
            ...medicalRecord,
            medications: medications
              .map((m, i) => (renamed.has(i) ? { ...m, name: renamed.get(i) } : m))
              .filter((_, i) => !removed.has(i)),
          }
          : undefined;
      // Picking a suggestion is the doctor's decision that the misheard word was
      // that medicine, so the server's "name not in the sentence" check for the
      // new name is confirmed with it (and recorded as confirmed by this doctor).
      const nameConfirmations = Array.from(renamed.entries())
        .filter(([i]) => !removed.has(i))
        .map(([, name]) => `${flagKey(name)}:name`);
      await consultationsApi.review(consultationId, {
        decision: changed ? "amended" : "approved",
        notes: notes || undefined,
        corrected_medical_record: corrected,
        confirmed_unsupported_item_ids: [...Array.from(confirmed), ...nameConfirmations],
      });
      toast.success("Clinical record signed off. You can now generate the patient summary.");
      onSignedOff?.();
    } catch (caught: unknown) {
      const err = caught as ApiError;
      // lib/api/axios.ts rejects with { status, code, message, originalError }.
      const open = err?.originalError?.response?.data?.error?.unsupported_items;
      if (err?.status === 409 && Array.isArray(open)) {
        // Indexes refer to the record we sent; show the server's view of what is still open.
        setServerFlags(open);
        setRemoved(new Set());
        setRenamed(new Map());
        toast.error(`${open.length} flagged item(s) still need a decision.`);
      } else {
        toast.error(err?.message || "Sign-off failed.");
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="rounded-2xl border border-[#E3ECE9] bg-white p-4 space-y-4">
      <div className="flex items-center justify-between gap-3">
        <h3 className="text-xs font-bold text-[#172B28] uppercase tracking-wider flex items-center gap-1.5">
          <ShieldCheck className="h-4 w-4 text-[#0D9488]" /> Sign off clinical record
        </h3>
        {provenance && (
          <span
            className={`rounded-full px-2 py-0.5 text-[10px] font-semibold ${
              provenance.method === "llm" ? "bg-[#E7F5F1] text-[#123B35]" : "bg-[#FEE2E2] text-[#991B1B]"
            }`}
          >
            {provenance.method === "llm"
              ? `Extracted by ${provenance.provider}/${provenance.model}`
              : "Rule-based fallback: check every item"}
          </span>
        )}
      </div>

      {medications.length === 0 && <p className="text-xs text-[#5F736F]">No medications were extracted.</p>}

      <ul className="space-y-2">
        {medications.map((med, i) => {
          const medFlags = flagsByMed.get(i) || [];
          const isRemoved = removed.has(i);
          return (
            <li
              key={i}
              className={`rounded-xl border p-3 text-xs ${
                medFlags.length && !isRemoved ? "border-[#FCA5A5] bg-[#FEF2F2]" : "border-[#E3ECE9]"
              } ${isRemoved ? "opacity-50 line-through" : ""}`}
            >
              <div className="flex items-start justify-between gap-2">
                <div>
                  <span className="font-semibold text-[#172B28]">{renamed.get(i) || med.name || "Unnamed medication"}</span>{" "}
                  {renamed.has(i) && <span className="text-[11px] text-[#5F736F]">(heard as “{med.name}”) </span>}
                  <span className="text-[#5F736F]">
                    {[med.strength, med.frequency, med.timing, med.duration].filter(Boolean).join(" · ")}
                  </span>
                  {med.source_text && <p className="mt-1 text-[11px] text-[#5F736F]">“{med.source_text}”</p>}
                </div>
                <button
                  onClick={() => toggle(removed, i, setRemoved)}
                  className="shrink-0 flex items-center gap-1 rounded-lg border border-[#E3ECE9] bg-white px-2 py-1 text-[11px] text-[#5F736F] hover:bg-[#F7F9F8]"
                  aria-label={isRemoved ? "Keep medication" : "Remove medication"}
                >
                  <Trash2 className="h-3 w-3" /> {isRemoved ? "Keep" : "Remove"}
                </button>
              </div>
              {!isRemoved &&
                medFlags.map((f) =>
                  f.check === "spelling" && f.suggestions?.length ? (
                    <div key={f.id} className="mt-2 text-[11px] text-[#991B1B]">
                      <AlertTriangle className="inline h-3 w-3 mr-1" />
                      <strong>{CHECK_LABEL.spelling}.</strong> {f.reason}
                      <div className="mt-1.5 flex flex-wrap items-center gap-2">
                        {f.suggestions.map((s) => (
                          <button
                            key={s}
                            onClick={() => applySuggestion(i, s)}
                            className={`rounded-lg border px-2 py-0.5 font-semibold ${
                              renamed.get(i) === s
                                ? "border-[#0D9488] bg-[#0D9488] text-white"
                                : "border-[#0D9488] bg-white text-[#0D9488] hover:bg-[#E7F5F1]"
                            }`}
                          >
                            {renamed.get(i) === s ? `Using ${s}` : `Use ${s}`}
                          </button>
                        ))}
                        <label className="flex items-center gap-1">
                          <input
                            type="checkbox"
                            checked={confirmed.has(f.id)}
                            disabled={renamed.has(i)}
                            onChange={() => toggle(confirmed, f.id, setConfirmed)}
                          />
                          Keep “{med.name}” as heard
                        </label>
                      </div>
                    </div>
                  ) : (
                  <label key={f.id} className="mt-2 flex items-start gap-2 text-[11px] text-[#991B1B]">
                    <input
                      type="checkbox"
                      checked={confirmed.has(f.id)}
                      onChange={() => toggle(confirmed, f.id, setConfirmed)}
                      className="mt-0.5"
                    />
                    <span>
                      <AlertTriangle className="inline h-3 w-3 mr-1" />
                      <strong>{CHECK_LABEL[f.check] || f.check}.</strong> {f.reason} I checked the recording and this is
                      correct.
                    </span>
                  </label>
                  )
                )}
            </li>
          );
        })}
      </ul>

      <textarea
        value={notes}
        onChange={(e) => setNotes(e.target.value)}
        placeholder="Review notes (optional)"
        className="w-full rounded-xl border border-[#E3ECE9] p-2 text-xs"
        rows={2}
      />

      <div className="flex items-center justify-between gap-3">
        <span className={`text-[11px] ${openFlags.length ? "text-[#991B1B]" : "text-[#166534]"}`}>
          {openFlags.length
            ? `${openFlags.length} flagged item(s) need a decision before sign-off.`
            : "All items resolved."}
        </span>
        <button
          onClick={signOff}
          disabled={busy || openFlags.length > 0}
          className="flex items-center gap-1.5 rounded-full bg-[#0D9488] px-4 py-1.5 text-xs font-semibold text-white disabled:opacity-40"
        >
          {busy ? <RefreshCw className="h-3.5 w-3.5 animate-spin" /> : <CheckCircle2 className="h-3.5 w-3.5" />}
          Sign off record
        </button>
      </div>
    </div>
  );
}
