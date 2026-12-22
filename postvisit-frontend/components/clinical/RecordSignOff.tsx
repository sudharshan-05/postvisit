"use client";

import React, { useState } from "react";
import { AlertTriangle, CheckCircle2, Pencil, RefreshCw, ShieldCheck, Trash2, Undo2 } from "lucide-react";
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
  duration: "Duration may belong to another medicine",
};

const MAX_NAME_LENGTH = 80;

// Same id rule as the server (src/guardrails/grounding_guardrail.py).
const flagKey = (name: string) => name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");

// A confirmation is kept per medication and check, and turned into the server's
// id ("<name>:<check>") with the medication's final name when sending.
const localKey = (index: number, check: string) => `${index}:${check}`;

interface WorkingState {
  sourceKey: string;
  meds: SignOffMedication[];
  /** Name as extracted, for medications the doctor renamed; null otherwise. */
  heardAs: (string | null)[];
  removed: Set<number>;
  /** Flags; medication_index refers to `meds`. */
  flags: UnsupportedItem[];
  confirmed: Set<string>;
}

const contentKey = (record: SignOffRecord | null | undefined) =>
  JSON.stringify([record?.medications ?? [], record?.unsupported_items ?? []]);

const initialState = (record: SignOffRecord | null | undefined): WorkingState => ({
  sourceKey: contentKey(record),
  meds: (record?.medications || []).map((m) => ({ ...m })),
  heardAs: (record?.medications || []).map(() => null),
  removed: new Set(),
  flags: record?.unsupported_items || [],
  confirmed: new Set(),
});

/**
 * Doctor sign-off of the extracted clinical record.
 *
 * The doctor works on a copy of the medication list: remove a medication, pick a
 * suggested name, or type the correct name for a misheard one ("Ambertai" ->
 * Amlodipine). Correcting a name answers that medication's spelling and name
 * flags; every other flag needs "I checked the recording". The server re-checks
 * the list as sent (a typed name that is not a known medicine comes back flagged,
 * with suggestions) and answers 409 with the flags still open.
 */
export function RecordSignOff({ consultationId, status, medicalRecord, onSignedOff }: RecordSignOffProps) {
  const [state, setState] = useState<WorkingState>(() => initialState(medicalRecord));
  const [editing, setEditing] = useState<number | null>(null);
  const [draft, setDraft] = useState("");
  const [notes, setNotes] = useState("");
  const [busy, setBusy] = useState(false);

  // A refetch with the same content (e.g. on window focus) keeps the doctor's
  // edits; a record with different content replaces the working copy.
  const sourceKey = contentKey(medicalRecord);
  if (state.sourceKey !== sourceKey) {
    setState(initialState(medicalRecord));
    setEditing(null);
  }

  const { meds, heardAs, removed, flags, confirmed } = state;
  const provenance = medicalRecord?.extraction_provenance;

  // A rename answers the spelling/name flags raised for the name it replaced.
  const resolvedByRename = (f: UnsupportedItem) =>
    heardAs[f.medication_index] != null &&
    (f.check === "spelling" || f.check === "name") &&
    f.medication_name !== meds[f.medication_index]?.name;
  const isOpen = (f: UnsupportedItem) =>
    !removed.has(f.medication_index) && !confirmed.has(localKey(f.medication_index, f.check)) && !resolvedByRename(f);
  const openFlags = flags.filter(isOpen);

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

  const toggleConfirmed = (index: number, check: string) =>
    setState((s) => {
      const next = new Set(s.confirmed);
      const key = localKey(index, check);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return { ...s, confirmed: next };
    });

  const toggleRemoved = (index: number) =>
    setState((s) => {
      const next = new Set(s.removed);
      if (next.has(index)) next.delete(index);
      else next.add(index);
      return { ...s, removed: next };
    });

  const rename = (index: number, rawName: string) => {
    const name = rawName.trim().slice(0, MAX_NAME_LENGTH);
    if (!name) return;
    setState((s) => {
      const current = s.meds[index]?.name || "";
      if (name === current) return s;
      const original = s.heardAs[index] ?? current;
      return {
        ...s,
        meds: s.meds.map((m, i) => (i === index ? { ...m, name } : m)),
        // Back to the heard name is an undo, not a correction.
        heardAs: s.heardAs.map((h, i) => (i === index ? (name === original ? null : original) : h)),
      };
    });
    setEditing(null);
    setDraft("");
  };

  const undoRename = (index: number) => {
    const original = heardAs[index];
    if (original != null) rename(index, original);
  };

  const startEditing = (index: number) => {
    setEditing(index);
    setDraft("");
  };

  const signOff = async () => {
    setBusy(true);
    // Indexes of `meds` in the order they are sent; the server's 409 flags use these positions.
    const sentIndexes = meds.map((_, i) => i).filter((i) => !removed.has(i));
    const renamedSent = sentIndexes.filter((i) => heardAs[i] != null);
    const changed = removed.size > 0 || renamedSent.length > 0;
    const nameOf = (i: number) => flagKey(meds[i]?.name || "");
    const confirmations = new Set<string>();
    for (const key of Array.from(confirmed)) {
      const [index, check] = key.split(":");
      const i = Number(index);
      if (!removed.has(i)) confirmations.add(`${nameOf(i)}:${check}`);
    }
    // Correcting a name is the doctor's decision that the misheard word was this
    // medicine; the server's "name not in the sentence" check for the new name is
    // confirmed with it and recorded as confirmed by this doctor.
    for (const i of renamedSent) confirmations.add(`${nameOf(i)}:name`);
    try {
      await consultationsApi.review(consultationId, {
        decision: changed ? "amended" : "approved",
        notes: notes || undefined,
        corrected_medical_record: changed
          ? { ...medicalRecord, medications: sentIndexes.map((i) => meds[i]) }
          : undefined,
        confirmed_unsupported_item_ids: Array.from(confirmations),
      });
      toast.success("Clinical record signed off. You can now generate the patient summary.");
      onSignedOff?.();
    } catch (caught: unknown) {
      const err = caught as ApiError;
      // lib/api/axios.ts rejects with { status, code, message, originalError }.
      const open = err?.originalError?.response?.data?.error?.unsupported_items;
      if (err?.status === 409 && Array.isArray(open)) {
        const mapped = open
          .filter((f) => sentIndexes[f.medication_index] !== undefined)
          .map((f) => ({ ...f, medication_index: sentIndexes[f.medication_index] }));
        setState((s) => ({ ...s, flags: mapped }));
        toast.error(`${mapped.length} flagged item(s) still need a decision.`);
      } else {
        toast.error(err?.message || "Sign-off failed.");
      }
    } finally {
      setBusy(false);
    }
  };

  const nameEditor = (i: number, placeholder: string) => (
    <span className="flex items-center gap-1">
      <input
        value={editing === i ? draft : ""}
        onFocus={() => editing !== i && startEditing(i)}
        onChange={(e) => {
          setEditing(i);
          setDraft(e.target.value);
        }}
        onKeyDown={(e) => {
          if (e.key === "Enter") rename(i, draft);
          if (e.key === "Escape") setEditing(null);
        }}
        maxLength={MAX_NAME_LENGTH}
        placeholder={placeholder}
        aria-label={`Correct name for ${meds[i]?.name || "this medication"}`}
        className="w-40 rounded-lg border border-[#E3ECE9] bg-white px-2 py-0.5 text-[11px] text-[#172B28]"
      />
      <button
        onClick={() => rename(i, draft)}
        disabled={editing !== i || !draft.trim()}
        className="rounded-lg border border-[#0D9488] bg-white px-2 py-0.5 text-[11px] font-semibold text-[#0D9488] hover:bg-[#E7F5F1] disabled:opacity-40"
      >
        Change name
      </button>
    </span>
  );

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

      {meds.length === 0 && <p className="text-xs text-[#5F736F]">No medications were extracted.</p>}

      <ul className="space-y-2">
        {meds.map((med, i) => {
          const medFlags = flags.filter((f) => f.medication_index === i && !resolvedByRename(f));
          const isRemoved = removed.has(i);
          const hasOpen = medFlags.some(isOpen);
          const spellingFlag = medFlags.find((f) => f.check === "spelling");
          return (
            <li
              key={i}
              className={`rounded-xl border p-3 text-xs ${
                hasOpen ? "border-[#FCA5A5] bg-[#FEF2F2]" : "border-[#E3ECE9]"
              } ${isRemoved ? "opacity-50" : ""}`}
            >
              <div className="flex items-start justify-between gap-2">
                <div className={isRemoved ? "line-through" : ""}>
                  <span className="font-semibold text-[#172B28]">{med.name || "Unnamed medication"}</span>{" "}
                  {heardAs[i] != null && (
                    <span className="text-[11px] text-[#5F736F]">
                      (corrected by you; heard as “{heardAs[i]}”){" "}
                      {!isRemoved && (
                        <button
                          onClick={() => undoRename(i)}
                          className="inline-flex items-center gap-0.5 underline hover:text-[#172B28]"
                        >
                          <Undo2 className="h-3 w-3" /> Undo
                        </button>
                      )}{" "}
                    </span>
                  )}
                  <span className="text-[#5F736F]">
                    {[med.strength, med.frequency, med.timing, med.duration].filter(Boolean).join(" · ")}
                  </span>
                  {med.source_text && <p className="mt-1 text-[11px] text-[#5F736F]">“{med.source_text}”</p>}
                </div>
                <div className="shrink-0 flex items-center gap-1">
                  {!isRemoved && !spellingFlag && editing !== i && (
                    <button
                      onClick={() => startEditing(i)}
                      className="flex items-center gap-1 rounded-lg border border-[#E3ECE9] bg-white px-2 py-1 text-[11px] text-[#5F736F] hover:bg-[#F7F9F8]"
                      aria-label={`Edit name of ${med.name || "medication"}`}
                    >
                      <Pencil className="h-3 w-3" /> Edit name
                    </button>
                  )}
                  <button
                    onClick={() => toggleRemoved(i)}
                    className="flex items-center gap-1 rounded-lg border border-[#E3ECE9] bg-white px-2 py-1 text-[11px] text-[#5F736F] hover:bg-[#F7F9F8]"
                    aria-label={isRemoved ? "Keep medication" : "Remove medication"}
                  >
                    <Trash2 className="h-3 w-3" /> {isRemoved ? "Keep" : "Remove"}
                  </button>
                </div>
              </div>

              {!isRemoved && !spellingFlag && editing === i && (
                <div className="mt-2 flex items-center gap-2 text-[11px]">
                  {nameEditor(i, "Correct medicine name")}
                  <button onClick={() => setEditing(null)} className="text-[#5F736F] underline">
                    Cancel
                  </button>
                </div>
              )}

              {!isRemoved &&
                medFlags.map((f) =>
                  f.check === "spelling" ? (
                    <div key={f.id} className="mt-2 text-[11px] text-[#991B1B]">
                      <AlertTriangle className="inline h-3 w-3 mr-1" />
                      <strong>{CHECK_LABEL.spelling}.</strong> {f.reason}
                      <div className="mt-1.5 flex flex-wrap items-center gap-2">
                        {(f.suggestions || []).map((s) => (
                          <button
                            key={s}
                            onClick={() => rename(i, s)}
                            className="rounded-lg border border-[#0D9488] bg-white px-2 py-0.5 font-semibold text-[#0D9488] hover:bg-[#E7F5F1]"
                          >
                            Use {s}
                          </button>
                        ))}
                        {nameEditor(i, f.suggestions?.length ? "or type the name" : "Type the correct name")}
                        {med.name && (
                          <label className="flex items-center gap-1">
                            <input
                              type="checkbox"
                              checked={confirmed.has(localKey(i, f.check))}
                              onChange={() => toggleConfirmed(i, f.check)}
                            />
                            Keep “{med.name}” as heard
                          </label>
                        )}
                      </div>
                    </div>
                  ) : (
                    <label key={f.id} className="mt-2 flex items-start gap-2 text-[11px] text-[#991B1B]">
                      <input
                        type="checkbox"
                        checked={confirmed.has(localKey(i, f.check))}
                        onChange={() => toggleConfirmed(i, f.check)}
                        className="mt-0.5"
                      />
                      <span>
                        <AlertTriangle className="inline h-3 w-3 mr-1" />
                        <strong>{CHECK_LABEL[f.check] || f.check}.</strong> {f.reason} I checked the recording and this
                        is correct.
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
