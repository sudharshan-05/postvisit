"use client";

import React, { useState } from "react";
import type { ConsultationLanguage, UploadOptions } from "@/lib/api/consultations";

/** Language and patient for a new consultation upload, shared by the upload buttons and the recorder. */
export function useUploadOptions() {
  const [language, setLanguage] = useState<ConsultationLanguage>("ta");
  const [patientId, setPatientId] = useState("");
  const options: UploadOptions = { language, patientId };
  return { language, setLanguage, patientId, setPatientId, options };
}

export function UploadOptionsFields({
  language,
  setLanguage,
  patientId,
  setPatientId,
}: ReturnType<typeof useUploadOptions>) {
  return (
    <div className="flex items-center gap-2">
      <label className="sr-only" htmlFor="upload-language">Consultation language</label>
      <select
        id="upload-language"
        value={language}
        onChange={(e) => setLanguage(e.target.value as ConsultationLanguage)}
        className="rounded-xl border border-[#CBD5E1] bg-white px-2.5 py-2 text-xs font-semibold text-[#172B28]"
        title="Spoken language of the consultation"
      >
        <option value="ta">Tamil</option>
        <option value="en">English</option>
      </select>
      <label className="sr-only" htmlFor="upload-patient">Patient ID</label>
      <input
        id="upload-patient"
        value={patientId}
        onChange={(e) => setPatientId(e.target.value)}
        placeholder="Patient ID"
        className="w-28 rounded-xl border border-[#CBD5E1] bg-white px-2.5 py-2 text-xs text-[#172B28]"
        title="The patient who will see this consultation in their portal"
      />
    </div>
  );
}
