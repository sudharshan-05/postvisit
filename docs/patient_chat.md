# Patient chat: answers from the doctor-approved summary

The patient portal's assistant (`/patient/assistant`, `POST /api/v1/patient/chat`) answers the
patient's questions about their own visit. Code: [src/services/summary_chat.py](../src/services/summary_chat.py),
called from `handle_chat_query` in [src/services/patient_service.py](../src/services/patient_service.py).

## What the chat may use

Only what the doctor released:

- the **signed-off record** (decision `approved` or `amended`): medicines with the doctor's corrections
  (for example 500 mg corrected to 5 mg at sign-off), tests, instructions, follow-up;
- the **approved patient summary**: the doctor's amended text when the doctor amended it
  (`reviewed_summary`), otherwise the generated text.

A consultation that is not signed off is never sent to the language model and never quoted.

Before this change, every patient view read `generated_summary` and ignored `reviewed_summary`, so a
doctor's amendment to the summary never reached the patient. The portal's summary, visit page and
chat now all read the summary as the doctor released it.

## How a reply is made

| Order | Case | Reply |
|---|---|---|
| 1 | Emergency words (chest pain, breathlessness, மார்பு வலி, ...) | Emergency advice, 108/112. No language model. |
| 2 | Asks to change, stop or skip a medicine | Only the doctor can decide. No language model. |
| 3 | Anything else | The language model answers from the record above, in the patient's language (Tamil or English), plain text, at most 120 words, and lists the record sections it used. |
| 4 | Answer fails a check, or the model is unavailable (25 s budget) | The fixed answers used before (medicines, follow-up, visit summary). |
| 5 | Model says the record does not cover a blood-pressure or lab question | The fixed answers, which read the portal's readings and reports. |

## Checks on every model answer

An answer is shown only if all of these hold. Otherwise it is withheld and the fixed answer is used,
and the reasons are logged and returned in `context_used.answer_withheld_by_checks`.

- Every amount with a unit (`650 mg`, `10 ml`, `2 tablets`) appears in the approved record.
- Every medicine it names (283 names from the usual-dose table, generic and Indian brands) appears in
  the approved record.
- No direction about a medicine (stop, skip, double, increase, reduce, switch, நிறுத்த, ...) unless the
  record says it; "do not stop" and "நிறுத்த வேண்டாம்" are allowed.
- A Tamil question gets an answer in Tamil script.

The reply carries `cited_sections` (for example "Your medicines", "Next visit"), shown under the
answer as "Based on: ...", and `context_used.answered_by` (`language_model` or `fixed_answers`).

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `PATIENT_CHAT_LLM` | `on` | `off` keeps the chat on fixed answers (the test suite sets it). |
| `PATIENT_CHAT_LLM_BUDGET_SECONDS` | `25` | Time for the whole provider chain before the fixed answer is used. |

## Tests

[tests/test_patient_chat_summary.py](../tests/test_patient_chat_summary.py): answers from the amended
summary and the corrected record; a wrong dose, another medicine, or "you can stop" is withheld;
the model being down; emergencies and dose changes never reaching the model; Tamil; an uncovered
question; an unreviewed record never sent to the model.
