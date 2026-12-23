"use client";

import React, { useState } from "react";
import { AlertTriangle, CheckCircle2, FileWarning, Info, Pencil, RefreshCw, ShieldCheck, Trash2, Undo2 } from "lucide-react";
import { toast } from "sonner";
import { consultationsApi, TranscriptCheck, UnsupportedItem } from "@/lib/api/consultations";

interface SignOffMedication {
  name?: string | null;
  strength?: string | null;
  frequency?: string | null;
  timing?: string | null;
  duration?: string | null;
  source_text?: string | null;
  doctor_edits?: Record<string, { from: string | null; to: string | null }>;
}

interface SignOffRecord {
  medications?: SignOffMedication[];
  unsupported_items?: UnsupportedItem[];
  doctor_confirmed_items?: UnsupportedItem[];
  doctor_corrections?: { field: string }[];
  transcript_checks?: TranscriptCheck[];
  doctor_review?: { reviewed_by?: string };
  extraction_provenance?: { method: string; provider?: string | null; model?: string | null };
}

interface ApiError {
  status?: number;
  message?: string;
  originalError?: {
    response?: { data?: { error?: { unsupported_items?: UnsupportedItem[]; transcript_checks?: TranscriptCheck[] } } };
  };
}

interface RecordSignOffProps {
  consultationId: string;
  status?: string;
  medicalRecord?: SignOffRecord | null;
  onSignedOff?: () => void;
}

type Field = "name" | "strength" | "frequency" | "timing" | "duration";
const DOSE_FIELDS: Field[] = ["strength", "frequency", "timing", "duration"];
const FIELD_LABEL: Record<Field, string> = {
  name: "Name",
  strength: "Strength",
  frequency: "How often",
  timing: "When",
  duration: "For how long",
};
const FIELD_PLACEHOLDER: Record<Field, string> = {
  name: "e.g. Amlodipine",
  strength: "e.g. 5 mg",
  frequency: "e.g. once daily",
  timing: "e.g. before breakfast",
  duration: "e.g. 30 days",
};

const CHECK_LABEL: Record<UnsupportedItem["check"], string> = {
  evidence: "No supporting sentence in the transcript",
  name: "Drug name not heard in the transcript",
  strength: "Strength not heard in the transcript",
  spelling: "Not a known medicine name",
  duration: "Duration may belong to another medicine",
  dose_range: "Dose outside the usual range",
  frequency: "Unusual frequency",
};

/** The field a flag is about: editing that field answers the flag (the server re-checks it). */
const FLAG_FIELD: Partial<Record<UnsupportedItem["check"], Field>> = {
  strength: "strength",
  dose_range: "strength",
  duration: "duration",
  frequency: "frequency",
};

const MAX_FIELD_LENGTH = 80;

// Same id rule as the server (src/guardrails/grounding_guardrail.py).
const flagKey = (name: string) => name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");

// A confirmation is kept per medication and check, and turned into the server's
// id ("<name>:<check>") with the medication's final name when sending.
const localKey = (index: number, check: string) => `${index}:${check}`;
const value = (v?: string | null) => (v || "").trim();

interface WorkingState {
  sourceKey: string;
  meds: SignOffMedication[];
  /** The medications as extracted, to show and record what the doctor changed. */
  original: SignOffMedication[];
  removed: Set<number>;
  /** Flags; medication_index refers to `meds`. */
  flags: UnsupportedItem[];
  confirmed: Set<string>;
  /** Transcript warnings the doctor has checked. */
  acknowledged: Set<string>;
}

const contentKey = (record: SignOffRecord | null | undefined) =>
  JSON.stringify([record?.medications ?? [], record?.unsupported_items ?? [], record?.transcript_checks ?? []]);

const initialState = (record: SignOffRecord | null | undefined): WorkingState => ({
  sourceKey: contentKey(record),
  meds: (record?.medications || []).map((m) => ({ ...m })),
  original: (record?.medications || []).map((m) => ({ ...m })),
  removed: new Set(),
  flags: record?.unsupported_items || [],
  confirmed: new Set(),
  acknowledged: new Set(),
});

/**
 * Doctor sign-off of the extracted clinical record.
 *
 * The doctor works on a copy of the medication list: remove a medication, pick a
 * suggested name or strength, or correct any field (name, strength, how often,
 * when, how long). A corrected field answers the flags about that field; every
 * other flag needs "I checked the recording". Transcript warnings found after
 * speech recognition need the same acknowledgement. The server re-checks the list
 * as sent (a typed 500 mg Amlodipine still comes back flagged) and answers 409 with
 * what is still open. What is signed off is what the patient portal shows.
 */
export function RecordSignOff({ consultationId, status, medicalRecord, onSignedOff }: RecordSignOffProps) {
  const [state, setState] = useState<WorkingState>(() => initialState(medicalRecord));
  const [editing, setEditing] = useState<number | null>(null);
  const [draft, setDraft] = useState("");
  const [formIndex, setFormIndex] = useState<number | null>(null);
  const [form, setForm] = useState<Record<Field, string>>({ name: "", strength: "", frequency: "", timing: "", duration: "" });
  const [notes, setNotes] = useState("");
  const [busy, setBusy] = useState(false);

  // A refetch with the same content (e.g. on window focus) keeps the doctor's
  // edits; a record with different content replaces the working copy.
  const sourceKey = contentKey(medicalRecord);
  if (state.sourceKey !== sourceKey) {
    setState(initialState(medicalRecord));
    setEditing(null);
    setFormIndex(null);
  }

  const { meds, original, removed, flags, confirmed, acknowledged } = state;
  const provenance = medicalRecord?.extraction_provenance;
  const transcriptChecks = medicalRecord?.transcript_checks || [];

  const changedFields = (i: number): Field[] =>
    (["name", ...DOSE_FIELDS] as Field[]).filter((f) => value(meds[i]?.[f]) !== value(original[i]?.[f]));
  const heardAs = (i: number) => (changedFields(i).includes("name") ? original[i]?.name || "" : null);

  // A corrected field answers the flags raised about its previous value.
  const resolvedByEdit = (f: UnsupportedItem) => {
    const med = meds[f.medication_index];
    if (!med) return false;
    if (f.check === "spelling" || f.check === "name") return value(f.medication_name) !== value(med.name);
    const field = FLAG_FIELD[f.check];
    return !!field && f.value !== undefined && value(f.value) !== value(med[field]);
  };
  const isOpen = (f: UnsupportedItem) =>
    !removed.has(f.medication_index) && !confirmed.has(localKey(f.medication_index, f.check)) && !resolvedByEdit(f);
  const openFlags = flags.filter(isOpen);
  const openChecks = transcriptChecks.filter((c) => c.severity === "warning" && !acknowledged.has(c.id));
  const openCount = openFlags.length + openChecks.length;

  if (status === "completed" || status === "approved") {
    const corrections = medicalRecord?.doctor_corrections?.length || 0;
    return (
      <div className="rounded-2xl border border-[#BBF7D0] bg-[#F0FDF4] p-4 flex items-center gap-2 text-xs text-[#166534]">
        <CheckCircle2 className="h-4 w-4" />
        Clinical record signed off{medicalRecord?.doctor_review?.reviewed_by ? ` by ${medicalRecord.doctor_review.reviewed_by}` : ""}.
        {medicalRecord?.doctor_confirmed_items?.length ? ` ${medicalRecord.doctor_confirmed_items.length} flagged item(s) confirmed.` : ""}
        {corrections ? ` ${corrections} correction(s) made; the patient sees the corrected values.` : ""}
      </div>
    );
  }
  if (status !== "pending_doctor_review") return null;

  const toggle = (which: "confirmed" | "acknowledged", key: string) =>
    setState((s) => {
      const next = new Set(s[which]);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return { ...s, [which]: next };
    });

  const toggleRemoved = (index: number) =>
    setState((s) => {
      const next = new Set(s.removed);
      if (next.has(index)) next.delete(index);
      else next.add(index);
      return { ...s, removed: next };
    });

  const setFields = (index: number, changes: Partial<Record<Field, string>>) =>
    setState((s) => ({
      ...s,
      meds: s.meds.map((m, i) => {
        if (i !== index) return m;
        const next = { ...m };
        for (const [field, raw] of Object.entries(changes) as [Field, string][]) {
          const v = raw.trim().slice(0, MAX_FIELD_LENGTH);
          // A medicine keeps a name: an empty name box is ignored.
          if (field === "name" && !v) continue;
          next[field] = v || null;
        }
        return next;
      }),
    }));

  const rename = (index: number, rawName: string) => {
    if (!rawName.trim()) return;
    setFields(index, { name: rawName });
    setEditing(null);
    setDraft("");
  };

  const undoField = (index: number, field: Field) => setFields(index, { [field]: value(original[index]?.[field]) });

  const openForm = (index: number) => {
    const m = meds[index] || {};
    setForm({
      name: value(m.name),
      strength: value(m.strength),
      frequency: value(m.frequency),
      timing: value(m.timing),
      duration: value(m.duration),
    });
    setFormIndex(index);
    setEditing(null);
  };

  const saveForm = () => {
    if (formIndex === null) return;
    setFields(formIndex, form);
    setFormIndex(null);
  };

  const signOff = async () => {
    setBusy(true);
    // Indexes of `meds` in the order they are sent; the server's 409 flags use these positions.
    const sentIndexes = meds.map((_, i) => i).filter((i) => !removed.has(i));
    const changed = removed.size > 0 || sentIndexes.some((i) => changedFields(i).length > 0);
    const nameOf = (i: number) => flagKey(meds[i]?.name || "");
    const confirmations = new Set<string>();
    for (const key of Array.from(confirmed)) {
      const [index, check] = key.split(":");
      const i = Number(index);
      if (!removed.has(i)) confirmations.add(`${nameOf(i)}:${check}`);
    }
    for (const i of sentIndexes) {
      const fields = changedFields(i);
      // A typed value is the doctor's own: "not heard in the transcript" is confirmed
      // with it. The usual-dose check is not: the server checks the typed strength again.
      if (fields.includes("name")) confirmations.add(`${nameOf(i)}:name`);
      if (fields.includes("strength")) confirmations.add(`${nameOf(i)}:strength`);
      if (fields.includes("duration")) confirmations.add(`${nameOf(i)}:duration`);
    }
    for (const id of Array.from(acknowledged)) confirmations.add(id);
    const sentMeds = sentIndexes.map((i) => {
      const fields = changedFields(i);
      const med = { ...meds[i] };
      if (fields.length) {
        med.doctor_edits = Object.fromEntries(
          fields.map((f) => [f, { from: original[i]?.[f] ?? null, to: meds[i]?.[f] ?? null }])
        );
      }
      return med;
    });
    try {
      await consultationsApi.review(consultationId, {
        decision: changed ? "amended" : "approved",
        notes: notes || undefined,
        corrected_medical_record: changed ? { ...medicalRecord, medications: sentMeds } : undefined,
        confirmed_unsupported_item_ids: Array.from(confirmations),
      });
      toast.success("Clinical record signed off. The patient portal will show this version.");
      onSignedOff?.();
    } catch (caught: unknown) {
      const err = caught as ApiError;
      // lib/api/axios.ts rejects with { status, code, message, originalError }.
      const body = err?.originalError?.response?.data?.error;
      const open = body?.unsupported_items;
      if (err?.status === 409 && Array.isArray(open)) {
        const mapped = open
          .filter((f) => sentIndexes[f.medication_index] !== undefined)
          .map((f) => ({ ...f, medication_index: sentIndexes[f.medication_index] }));
        setState((s) => ({ ...s, flags: mapped }));
        const checks = body?.transcript_checks?.length || 0;
        toast.error(`${mapped.length + checks} item(s) still need a decision.`);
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
        onFocus={() => {
          if (editing !== i) {
            setEditing(i);
            setDraft("");
          }
        }}
        onChange={(e) => {
          setEditing(i);
          setDraft(e.target.value);
        }}
        onKeyDown={(e) => {
          if (e.key === "Enter") rename(i, draft);
          if (e.key === "Escape") setEditing(null);
        }}
        maxLength={MAX_FIELD_LENGTH}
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

  const fieldForm = () => (
    <div className="mt-2 rounded-xl border border-[#E3ECE9] bg-[#F7F9F8] p-2.5 space-y-2">
      <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
        {(["name", ...DOSE_FIELDS] as Field[]).map((f) => (
          <label key={f} className="flex flex-col gap-0.5 text-[11px] text-[#5F736F]">
            {FIELD_LABEL[f]}
            <input
              value={form[f]}
              onChange={(e) => setForm((prev) => ({ ...prev, [f]: e.target.value }))}
              onKeyDown={(e) => {
                if (e.key === "Enter") saveForm();
                if (e.key === "Escape") setFormIndex(null);
              }}
              maxLength={MAX_FIELD_LENGTH}
              placeholder={FIELD_PLACEHOLDER[f]}
              className="rounded-lg border border-[#E3ECE9] bg-white px-2 py-1 text-[11px] text-[#172B28]"
            />
          </label>
        ))}
      </div>
      <div className="flex items-center gap-2">
        <button
          onClick={saveForm}
          className="rounded-lg border border-[#0D9488] bg-white px-2.5 py-0.5 text-[11px] font-semibold text-[#0D9488] hover:bg-[#E7F5F1]"
        >
          Save changes
        </button>
        <button onClick={() => setFormIndex(null)} className="text-[11px] text-[#5F736F] underline">
          Cancel
        </button>
        <span className="text-[10px] text-[#5F736F]">Leave a box empty if the doctor did not say it.</span>
      </div>
    </div>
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

      {transcriptChecks.length > 0 && (
        <div className="rounded-xl border border-[#FDE68A] bg-[#FFFBEB] p-3 space-y-1.5">
          <p className="text-[11px] font-bold text-[#92400E] flex items-center gap-1">
            <FileWarning className="h-3.5 w-3.5" /> Transcript checks
          </p>
          {transcriptChecks.map((c) =>
            c.severity === "warning" ? (
              <label key={c.id} className="flex items-start gap-2 text-[11px] text-[#92400E]">
                <input
                  type="checkbox"
                  checked={acknowledged.has(c.id)}
                  onChange={() => toggle("acknowledged", c.id)}
                  className="mt-0.5"
                />
                <span>
                  {c.message} <strong>I checked the recording.</strong>
                </span>
              </label>
            ) : (
              <p key={c.id} className="flex items-start gap-2 text-[11px] text-[#5F736F]">
                <Info className="h-3 w-3 mt-0.5 shrink-0" /> {c.message}
              </p>
            )
          )}
        </div>
      )}

      {meds.length === 0 && <p className="text-xs text-[#5F736F]">No medications were extracted.</p>}

      <ul className="space-y-2">
        {meds.map((med, i) => {
          const medFlags = flags.filter((f) => f.medication_index === i && !resolvedByEdit(f));
          const isRemoved = removed.has(i);
          const hasOpen = medFlags.some(isOpen);
          const was = heardAs(i);
          const doseChanges = changedFields(i).filter((f) => f !== "name");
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
                  {was != null && (
                    <span className="text-[11px] text-[#5F736F]">
                      (corrected by you; heard as “{was || "no name"}”){" "}
                      {!isRemoved && (
                        <button
                          onClick={() => undoField(i, "name")}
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
                  {!isRemoved &&
                    doseChanges.map((f) => (
                      <p key={f} className="mt-0.5 text-[11px] text-[#0F766E]">
                        {FIELD_LABEL[f]} changed by you: “{value(original[i]?.[f]) || "not said"}” → “
                        {value(med[f]) || "not said"}”{" "}
                        <button
                          onClick={() => undoField(i, f)}
                          className="inline-flex items-center gap-0.5 underline hover:text-[#172B28]"
                        >
                          <Undo2 className="h-3 w-3" /> Undo
                        </button>
                      </p>
                    ))}
                  {med.source_text && <p className="mt-1 text-[11px] text-[#5F736F]">“{med.source_text}”</p>}
                </div>
                <div className="shrink-0 flex items-center gap-1">
                  {!isRemoved && formIndex !== i && (
                    <button
                      onClick={() => openForm(i)}
                      className="flex items-center gap-1 rounded-lg border border-[#E3ECE9] bg-white px-2 py-1 text-[11px] text-[#5F736F] hover:bg-[#F7F9F8]"
                      aria-label={`Edit ${med.name || "medication"}`}
                    >
                      <Pencil className="h-3 w-3" /> Edit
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

              {!isRemoved && formIndex === i && fieldForm()}

              {!isRemoved &&
                medFlags.map((f) => {
                  if (f.check === "spelling") {
                    return (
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
                                onChange={() => toggle("confirmed", localKey(i, f.check))}
                              />
                              Keep “{med.name}” as heard
                            </label>
                          )}
                        </div>
                      </div>
                    );
                  }
                  const field = FLAG_FIELD[f.check];
                  return (
                    <div key={f.id} className="mt-2 text-[11px] text-[#991B1B]">
                      <label className="flex items-start gap-2">
                        <input
                          type="checkbox"
                          checked={confirmed.has(localKey(i, f.check))}
                          onChange={() => toggle("confirmed", localKey(i, f.check))}
                          className="mt-0.5"
                        />
                        <span>
                          <AlertTriangle className="inline h-3 w-3 mr-1" />
                          <strong>{CHECK_LABEL[f.check] || f.check}.</strong> {f.reason} I checked the recording
                          and this is correct.
                        </span>
                      </label>
                      {field && (
                        <div className="mt-1.5 ml-5 flex flex-wrap items-center gap-2">
                          {f.check === "dose_range" &&
                            (f.suggestions || []).map((s) => (
                              <button
                                key={s}
                                onClick={() => setFields(i, { strength: s })}
                                className="rounded-lg border border-[#0D9488] bg-white px-2 py-0.5 font-semibold text-[#0D9488] hover:bg-[#E7F5F1]"
                              >
                                Use {s}
                              </button>
                            ))}
                          {formIndex !== i && (
                            <button onClick={() => openForm(i)} className="text-[#0F766E] underline">
                              or correct the {FIELD_LABEL[field].toLowerCase()}
                            </button>
                          )}
                        </div>
                      )}
                    </div>
                  );
                })}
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
        <span className={`text-[11px] ${openCount ? "text-[#991B1B]" : "text-[#166534]"}`}>
          {openCount ? `${openCount} item(s) need a decision before sign-off.` : "All items resolved."}
        </span>
        <button
          onClick={signOff}
          disabled={busy || openCount > 0 || formIndex !== null}
          className="flex items-center gap-1.5 rounded-full bg-[#0D9488] px-4 py-1.5 text-xs font-semibold text-white disabled:opacity-40"
        >
          {busy ? <RefreshCw className="h-3.5 w-3.5 animate-spin" /> : <CheckCircle2 className="h-3.5 w-3.5" />}
          Sign off record
        </button>
      </div>
    </div>
  );
}
