"""
Usual-dose check for extracted medicines (output guardrail).

Speech recognition mishears numbers: "5 mg" came out as "500 mg" for Amlodipine in
a test recording, and every other check passed because "500 mg" really is in the
transcript. This check compares each strength with the usual adult single-dose
range of the medicine and flags values outside it, with the in-range value the
number most likely was (500 -> 5 mg) as a suggestion.

It is a screening check that asks the doctor to look, not a prescribing rule:
ranges are deliberately wide (they include extended-release tablets and common
loading doses) so that ordinary prescriptions are not flagged; what it is meant to
catch is a strength that is 10, 100 or 1000 times off. Doses below the range are
flagged only when far below it (a fifth of the minimum or less), since small doses
for children and older people are normal.

Only single-medicine names in the table are checked. Combination products
("Telmisartan + Amlodipine 40/5"), strengths without a weight unit ("1 tablet",
"10 units", "60,000 IU", "5 ml") and medicines not in the table are skipped.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

# Usual adult single dose, in mg: (lowest, highest). Sources: standard product
# information for each medicine; wide on purpose, see the module docstring.
USUAL_SINGLE_DOSE_MG: Dict[str, Tuple[float, float]] = {
    # pain, fever, inflammation
    "paracetamol": (250, 1000), "acetaminophen": (250, 1000), "ibuprofen": (100, 800),
    "diclofenac": (25, 150), "aceclofenac": (100, 200), "naproxen": (125, 1000),
    "mefenamic acid": (100, 500), "ketorolac": (10, 30), "etoricoxib": (30, 120),
    "celecoxib": (100, 400), "tramadol": (25, 300), "aspirin": (75, 1000), "piroxicam": (10, 40),
    "nimesulide": (50, 100), "indomethacin": (25, 75),
    # allergy, cough, asthma
    "cetirizine": (2.5, 20), "levocetirizine": (1.25, 20), "fexofenadine": (30, 360),
    "loratadine": (5, 40), "desloratadine": (1.25, 20), "chlorpheniramine": (2, 12),
    "diphenhydramine": (12.5, 100), "hydroxyzine": (10, 100), "promethazine": (5, 50),
    "montelukast": (4, 10), "bilastine": (10, 80), "ebastine": (5, 20), "dextromethorphan": (5, 60),
    "ambroxol": (15, 75), "bromhexine": (4, 16), "guaifenesin": (100, 1200), "codeine": (10, 60),
    "theophylline": (100, 600), "doxofylline": (200, 400),
    # infections
    "amoxicillin": (125, 1000), "ampicillin": (250, 2000), "cloxacillin": (250, 1000),
    "azithromycin": (100, 2000), "clarithromycin": (125, 1000), "erythromycin": (125, 1000),
    "doxycycline": (50, 200), "minocycline": (50, 200), "ciprofloxacin": (100, 750),
    "levofloxacin": (250, 750), "ofloxacin": (100, 400), "norfloxacin": (200, 400),
    "moxifloxacin": (400, 400), "cefixime": (50, 400), "cefuroxime": (125, 500),
    "cefpodoxime": (50, 400), "cefadroxil": (125, 1000), "cephalexin": (125, 1000),
    "ceftriaxone": (250, 2000), "cefdinir": (125, 600), "metronidazole": (200, 2000),
    "tinidazole": (300, 2000), "ornidazole": (250, 1500), "nitrofurantoin": (50, 100),
    "linezolid": (100, 600), "clindamycin": (150, 600), "rifampicin": (150, 900),
    "isoniazid": (50, 900), "pyrazinamide": (250, 2500), "ethambutol": (200, 2000),
    "fluconazole": (50, 800), "itraconazole": (100, 400), "terbinafine": (125, 500),
    "ketoconazole": (200, 400), "acyclovir": (200, 800), "valacyclovir": (500, 2000),
    "oseltamivir": (30, 150), "albendazole": (200, 400), "mebendazole": (100, 500),
    "ivermectin": (3, 36), "hydroxychloroquine": (100, 800), "chloroquine": (150, 1000),
    # stomach and gut
    "pantoprazole": (20, 80), "omeprazole": (10, 80), "rabeprazole": (10, 40),
    "esomeprazole": (10, 40), "lansoprazole": (15, 60), "famotidine": (10, 40),
    "ranitidine": (75, 300), "domperidone": (5, 30), "ondansetron": (2, 24),
    "metoclopramide": (5, 20), "itopride": (50, 150), "sucralfate": (500, 2000),
    "bisacodyl": (5, 20), "loperamide": (1, 4), "racecadotril": (10, 100), "dicyclomine": (10, 40),
    "hyoscine": (10, 20), "mesalamine": (400, 4800), "ursodeoxycholic acid": (150, 1000),
    # diabetes
    "metformin": (250, 2000), "glimepiride": (0.5, 8), "gliclazide": (20, 160),
    "glipizide": (2.5, 20), "glibenclamide": (1.25, 20), "sitagliptin": (25, 100),
    "vildagliptin": (50, 100), "teneligliptin": (20, 40), "linagliptin": (5, 5),
    "saxagliptin": (2.5, 5), "dapagliflozin": (5, 10), "empagliflozin": (10, 25),
    "canagliflozin": (100, 300), "pioglitazone": (7.5, 45), "voglibose": (0.1, 0.3),
    "acarbose": (25, 100),
    # heart and blood pressure
    "amlodipine": (1.25, 10), "telmisartan": (20, 80), "losartan": (12.5, 100),
    "olmesartan": (5, 40), "valsartan": (20, 320), "irbesartan": (75, 300), "candesartan": (2, 32),
    "ramipril": (1.25, 10), "enalapril": (2.5, 40), "lisinopril": (2.5, 80), "perindopril": (2, 16),
    "atenolol": (12.5, 100), "metoprolol": (12.5, 400), "bisoprolol": (1.25, 20),
    "carvedilol": (3.125, 50), "nebivolol": (1.25, 40), "propranolol": (10, 320),
    "hydrochlorothiazide": (6.25, 50), "chlorthalidone": (6.25, 50), "indapamide": (1.25, 5),
    "furosemide": (10, 500), "torsemide": (2.5, 200), "spironolactone": (12.5, 400),
    "eplerenone": (25, 100), "cilnidipine": (5, 20), "nifedipine": (5, 120), "diltiazem": (30, 480),
    "verapamil": (40, 480), "prazosin": (0.5, 20), "clonidine": (0.025, 0.6),
    "methyldopa": (125, 1000), "labetalol": (50, 800), "hydralazine": (10, 100),
    "atorvastatin": (10, 80), "rosuvastatin": (5, 40), "simvastatin": (5, 80),
    "pravastatin": (10, 80), "fenofibrate": (40, 300), "ezetimibe": (10, 10),
    "clopidogrel": (75, 600), "prasugrel": (5, 60), "ticagrelor": (60, 180), "warfarin": (0.5, 15),
    "acenocoumarol": (0.5, 8), "apixaban": (2.5, 10), "rivaroxaban": (2.5, 20),
    "dabigatran": (75, 150), "digoxin": (0.0625, 0.5), "amiodarone": (100, 800),
    "isosorbide mononitrate": (10, 120), "isosorbide dinitrate": (5, 40),
    "nitroglycerin": (0.3, 6.4), "ivabradine": (2.5, 7.5), "ranolazine": (375, 1000),
    "trimetazidine": (20, 80),
    # thyroid and steroids
    "levothyroxine": (0.0125, 0.3), "thyroxine": (0.0125, 0.3), "carbimazole": (2.5, 60),
    "methimazole": (2.5, 40), "propylthiouracil": (50, 300), "prednisolone": (1, 100),
    "prednisone": (1, 100), "dexamethasone": (0.25, 40), "hydrocortisone": (2.5, 200),
    "deflazacort": (6, 120), "methylprednisolone": (2, 1000),
    # brain and mental health
    "amitriptyline": (5, 150), "nortriptyline": (10, 150), "sertraline": (25, 200),
    "escitalopram": (2.5, 20), "fluoxetine": (10, 80), "paroxetine": (10, 60), "citalopram": (10, 40),
    "duloxetine": (20, 120), "venlafaxine": (37.5, 375), "mirtazapine": (7.5, 45),
    "trazodone": (25, 300), "alprazolam": (0.125, 3), "clonazepam": (0.125, 4),
    "lorazepam": (0.5, 4), "diazepam": (1, 20), "etizolam": (0.25, 1), "zolpidem": (5, 12.5),
    "olanzapine": (2.5, 30), "quetiapine": (12.5, 800), "risperidone": (0.25, 8),
    "aripiprazole": (1, 30), "haloperidol": (0.25, 20), "lithium": (150, 1200),
    "sodium valproate": (100, 2000), "valproic acid": (100, 2000), "divalproex": (100, 2000),
    "levetiracetam": (125, 1500), "phenytoin": (25, 600), "carbamazepine": (100, 800),
    "oxcarbazepine": (150, 1200), "lamotrigine": (5, 300), "topiramate": (12.5, 200),
    "gabapentin": (100, 1200), "pregabalin": (25, 300), "donepezil": (2.5, 23),
    "memantine": (5, 28), "trihexyphenidyl": (0.5, 5), "betahistine": (8, 48),
    "cinnarizine": (15, 75), "flunarizine": (5, 10), "sumatriptan": (25, 100),
    # urology
    "tamsulosin": (0.2, 0.8), "silodosin": (4, 8), "alfuzosin": (2.5, 10), "finasteride": (1, 5),
    "dutasteride": (0.5, 0.5), "sildenafil": (20, 100), "tadalafil": (2.5, 40),
    "solifenacin": (5, 10), "mirabegron": (25, 50), "oxybutynin": (2.5, 30),
    # joints, bones, other
    "allopurinol": (50, 600), "febuxostat": (20, 120), "colchicine": (0.25, 1.2),
    "alendronate": (5, 70), "methotrexate": (2.5, 25), "sulfasalazine": (250, 1500),
    "leflunomide": (10, 100), "tranexamic acid": (250, 1500), "dydrogesterone": (5, 40),
    "norethisterone": (0.35, 15), "letrozole": (2.5, 7.5), "clomiphene": (25, 150),
    "misoprostol": (0.1, 0.8), "folic acid": (0.4, 5),
}

# Brand names (India) that are one medicine; combination brands are left out.
BRANDS: Dict[str, str] = {
    "dolo": "paracetamol", "crocin": "paracetamol", "calpol": "paracetamol",
    "meftal": "mefenamic acid", "zerodol": "aceclofenac", "voveran": "diclofenac",
    "pan": "pantoprazole", "pantocid": "pantoprazole", "razo": "rabeprazole", "omez": "omeprazole",
    "rantac": "ranitidine", "aciloc": "ranitidine", "ondem": "ondansetron", "emeset": "ondansetron",
    "domstal": "domperidone", "moxikind": "amoxicillin", "azee": "azithromycin",
    "azithral": "azithromycin", "zifi": "cefixime", "taxim o": "cefixime", "monocef": "ceftriaxone",
    "ciplox": "ciprofloxacin", "oflox": "ofloxacin", "norflox": "norfloxacin",
    "metrogyl": "metronidazole", "flagyl": "metronidazole", "allegra": "fexofenadine",
    "okacet": "cetirizine", "cetzine": "cetirizine", "levocet": "levocetirizine",
    "glycomet": "metformin", "galvus": "vildagliptin", "amaryl": "glimepiride",
    "telma": "telmisartan", "amlong": "amlodipine", "stamlo": "amlodipine", "ecosprin": "aspirin",
    "atorva": "atorvastatin", "rosuvas": "rosuvastatin", "thyronorm": "levothyroxine",
    "eltroxin": "levothyroxine",
}

_FORM_WORDS = re.compile(
    r"\b(tablets?|tabs?|capsules?|caps?|syrup|suspension|drops?|injection|inj|sr|er|xr|xl|mr|cr|od|"
    r"retard|forte|plus|ds)\b")
_COMBINATION = re.compile(r"[+/&,]|\band\b|\bwith\b")
_STRENGTH = re.compile(r"(\d+(?:\.\d+)?)\s*(mg|milligrams?|mcg|µg|ug|micrograms?|g|gm|grams?)\b", re.I)
_UNIT_TO_MG = {"mg": 1.0, "milligram": 1.0, "milligrams": 1.0, "mcg": 0.001, "µg": 0.001, "ug": 0.001,
               "microgram": 0.001, "micrograms": 0.001, "g": 1000.0, "gm": 1000.0, "gram": 1000.0,
               "grams": 1000.0}
# A strength this far below the range is treated as a likely error, not a small dose.
FAR_BELOW_FACTOR = 5.0

_DAILY = re.compile(r"\b(daily|every day|each day|a day|per day|od|bd|tds|bid|tid|once|twice|thrice|"
                    r"morning|night|bedtime)\b", re.I)
_WEEKLY = re.compile(r"\b(week|weekly)\b", re.I)


def _drugs_in(name: str) -> List[str]:
    """Table entries named in a medicine name; empty for unknown names."""
    text = _FORM_WORDS.sub(" ", name.lower().replace("-", " "))
    text = re.sub(r"[^a-z0-9+/&, ]+", " ", text)
    found = []
    for drug in list(USUAL_SINGLE_DOSE_MG) + list(BRANDS):
        if re.search(rf"(?<![a-z]){re.escape(drug)}(?![a-z])", text):
            generic = BRANDS.get(drug, drug)
            # "sodium valproate" also contains no other entry; "pan" must not match "pantoprazole"
            if generic not in found:
                found.append(generic)
    # Keep the longest names only ("valproic acid" over a shorter overlapping entry).
    return [d for d in found if not any(d != o and d in o for o in found)]


def table_drug(name: Optional[str]) -> Optional[str]:
    """The one table medicine a name stands for, or None (unknown or a combination)."""
    if not name:
        return None
    if _COMBINATION.search(name.lower()):
        return None
    drugs = _drugs_in(name)
    return drugs[0] if len(drugs) == 1 else None


def strength_mg(strength: Optional[str]) -> Optional[Tuple[float, str]]:
    """(value in mg, the text it came from), or None when there is no weight unit."""
    if not strength:
        return None
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", str(strength))
    m = _STRENGTH.search(text)
    if not m:
        return None
    unit = m.group(2).lower()
    return float(m.group(1)) * _UNIT_TO_MG[unit], m.group(0)


def _fmt(mg: float) -> str:
    if mg < 1:
        mcg = mg * 1000
        return f"{mcg:g} mcg"
    return f"{mg:g} mg"


def _range_text(low: float, high: float) -> str:
    return _fmt(low) if low == high else f"{_fmt(low)} to {_fmt(high)}"


def _suggestions(mg: float, low: float, high: float) -> List[str]:
    """In-range values the number may have been: a factor of 10, 100 or 1000 off."""
    out = []
    for factor in (10, 100, 1000, 0.1, 0.01, 0.001):
        candidate = round(mg / factor, 6)
        if low <= candidate <= high:
            text = _fmt(candidate)
            if text not in out:
                out.append(text)
    return out


def dose_range_flags(medications: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One flag per medicine whose strength is outside its usual single-dose range,
    plus a frequency flag for methotrexate taken daily (usually weekly)."""
    flags: List[Dict[str, Any]] = []
    for idx, med in enumerate(medications or []):
        name = (med.get("name") or "").strip()
        drug = table_drug(name)
        if not drug:
            continue
        key = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        low, high = USUAL_SINGLE_DOSE_MG[drug]
        parsed = strength_mg(med.get("strength"))
        if parsed:
            mg, said = parsed
            too_high = mg > high * 1.0001
            too_low = mg < low / FAR_BELOW_FACTOR
            if too_high or too_low:
                suggestions = _suggestions(mg, low, high)
                hint = f" Did the doctor say {' or '.join(suggestions)}?" if suggestions else ""
                flags.append({
                    "id": f"{key}:dose_range", "medication_index": idx, "medication_name": name,
                    "check": "dose_range", "value": med.get("strength"),
                    "usual_range": _range_text(low, high), "suggestions": suggestions,
                    "reason": (f"{name} {said} is {'above' if too_high else 'far below'} the usual adult "
                               f"single dose of {_range_text(low, high)}. Speech recognition may have "
                               f"misheard the number.{hint} Check the recording."),
                })
        if drug == "methotrexate":
            freq = " ".join(str(med.get(k) or "") for k in ("frequency", "timing", "duration"))
            if _DAILY.search(freq) and not _WEEKLY.search(freq):
                flags.append({
                    "id": f"{key}:frequency", "medication_index": idx, "medication_name": name,
                    "check": "frequency", "value": med.get("frequency"),
                    "reason": ("Methotrexate for arthritis or psoriasis is usually taken once a week; taking "
                               "it every day is a known cause of serious harm. Check the recording."),
                })
    return flags
