"""
PostVisit AI - medicine-name list and sound-alike suggestions.

Speech recognition can turn a drug name into a word that is not a medicine
("cetirizine" was transcribed as "KeteriZen" in our English test). The LLM then
copies the misheard word into the record. This module tells whether a name is a
known medicine and, if not, which known medicines it sounds like.

It never changes a name. A suggestion becomes a flag that blocks sign-off until
the doctor picks the suggested name, keeps the name as heard, or removes the
medication: a wrong automatic correction would put a different, real drug in
the record (drug-name confusion is a known medication-error source; see the
pharmacovigilance guardrail paper, arXiv 2407.18322).

The list holds common outpatient generic names (largely from India's National
List of Essential Medicines 2022) and widely used Indian brand names. It is not
complete, so a name that is not on it blocks sign-off until the doctor confirms
or corrects it: a real medicine missing from the list costs one click, a
misheard name ("Keterize") reaching the patient costs far more. Suggestions are
offered only when one medicine clearly sounds closest.

Two sound measures are used. The first compares consonant keys and catches most
misspellings ("KeteriZen"). When it finds nothing, a feature-weighted phonetic
distance in the spirit of ALINE (Kondrak and Dorr, "Automatic identification of
confusable drug names", Artificial Intelligence in Medicine 2006; the method
behind the FDA's name-confusion tool) is tried: similar sounds (l/r, t/d, p/b,
k/g, m/n) and vowels cost little, other changes cost a full step. It catches
endings the key misses ("paracetamon" -> Paracetamol), and is used only with a
high score and a clear lead, so sound-alike pairs are never offered side by side.
"""

import re
from difflib import SequenceMatcher
from typing import List, Optional

GENERIC_NAMES = """
paracetamol acetaminophen ibuprofen diclofenac aceclofenac naproxen mefenamic-acid ketorolac
etoricoxib celecoxib tramadol aspirin piroxicam nimesulide indomethacin
cetirizine levocetirizine fexofenadine loratadine desloratadine chlorpheniramine diphenhydramine
hydroxyzine promethazine montelukast bilastine ebastine
dextromethorphan ambroxol bromhexine guaifenesin phenylephrine pseudoephedrine codeine salbutamol
levosalbutamol terbutaline theophylline doxofylline budesonide formoterol salmeterol fluticasone
ipratropium tiotropium beclomethasone
amoxicillin clavulanic-acid clavulanate ampicillin cloxacillin penicillin azithromycin clarithromycin
erythromycin doxycycline minocycline ciprofloxacin levofloxacin ofloxacin norfloxacin moxifloxacin
cefixime cefuroxime cefpodoxime cefadroxil cephalexin ceftriaxone cefdinir metronidazole tinidazole
ornidazole nitrofurantoin cotrimoxazole trimethoprim sulfamethoxazole linezolid clindamycin
rifampicin isoniazid pyrazinamide ethambutol vancomycin gentamicin amikacin fosfomycin rifaximin
fluconazole itraconazole terbinafine clotrimazole ketoconazole miconazole nystatin acyclovir
valacyclovir oseltamivir albendazole mebendazole ivermectin praziquantel hydroxychloroquine
chloroquine artemether lumefantrine primaquine permethrin
pantoprazole omeprazole rabeprazole esomeprazole lansoprazole famotidine ranitidine domperidone
ondansetron metoclopramide itopride sucralfate lactulose bisacodyl loperamide racecadotril
simethicone dicyclomine hyoscine mesalamine ursodeoxycholic-acid oral-rehydration-salts antacid
metformin glimepiride gliclazide glipizide glibenclamide sitagliptin vildagliptin teneligliptin
linagliptin saxagliptin dapagliflozin empagliflozin canagliflozin pioglitazone voglibose acarbose
insulin insulin-glargine insulin-aspart insulin-lispro
amlodipine telmisartan losartan olmesartan valsartan irbesartan candesartan ramipril enalapril
lisinopril perindopril atenolol metoprolol bisoprolol carvedilol nebivolol propranolol
hydrochlorothiazide chlorthalidone indapamide furosemide torsemide spironolactone eplerenone
cilnidipine nifedipine diltiazem verapamil prazosin clonidine atorvastatin rosuvastatin simvastatin
pravastatin fenofibrate ezetimibe clopidogrel prasugrel ticagrelor warfarin acenocoumarol apixaban
rivaroxaban dabigatran heparin enoxaparin digoxin amiodarone isosorbide-mononitrate
isosorbide-dinitrate nitroglycerin ivabradine ranolazine trimetazidine sacubitril hydralazine
methyldopa labetalol
levothyroxine thyroxine carbimazole methimazole propylthiouracil prednisolone prednisone
methylprednisolone dexamethasone hydrocortisone deflazacort betamethasone
amitriptyline nortriptyline sertraline escitalopram fluoxetine paroxetine citalopram duloxetine
venlafaxine mirtazapine trazodone alprazolam clonazepam lorazepam diazepam etizolam zolpidem
olanzapine quetiapine risperidone aripiprazole haloperidol lithium sodium-valproate valproic-acid
divalproex levetiracetam phenytoin carbamazepine oxcarbazepine lamotrigine topiramate gabapentin
pregabalin donepezil memantine levodopa carbidopa trihexyphenidyl betahistine cinnarizine
flunarizine sumatriptan
tamsulosin silodosin alfuzosin finasteride dutasteride sildenafil tadalafil solifenacin mirabegron
oxybutynin
vitamin-d vitamin-d3 cholecalciferol calcium calcium-carbonate vitamin-b12 methylcobalamin
folic-acid iron ferrous-sulphate ferrous-ascorbate vitamin-c ascorbic-acid zinc multivitamin
vitamin-b-complex b-complex magnesium potassium-chloride vitamin-e thiamine pyridoxine
allopurinol febuxostat colchicine alendronate methotrexate sulfasalazine leflunomide
mupirocin fusidic-acid silver-sulfadiazine clobetasol mometasone tobramycin
carboxymethylcellulose timolol latanoprost ketotifen olopatadine
progesterone dydrogesterone norethisterone clomiphene letrozole tranexamic-acid misoprostol
cough-syrup
"""

BRAND_NAMES = """
dolo crocin calpol combiflam meftal zerodol voveran pan pan-d pantocid razo omez rantac aciloc
digene gelusil ondem emeset domstal cremaffin duphalac augmentin moxikind azee azithral taxim
taxim-o zifi monocef ciplox oflox norflox metrogyl flagyl allegra okacet cetzine levocet montair
montek glycomet janumet galvus amaryl telma amlong stamlo ecosprin atorva rosuvas thyronorm
eltroxin shelcal becosules zincovit limcee asthalin budecort foracort ascoril benadryl sinarest
neurobion evion calcirol uprise
"""

KNOWN_NAMES = sorted(
    {w.replace("-", " ") for w in GENERIC_NAMES.split()} | {w.replace("-", " ") for w in BRAND_NAMES.split()}
)
_KNOWN_SET = set(KNOWN_NAMES)

# Words that describe the form or amount, not the medicine.
_FORM_WORDS = r"\b(tablets?|tabs?|capsules?|caps?|syrup|suspension|drops?|injection|inj|cream|ointment|gel|" \
              r"inhaler|sachet|mg|mcg|ml|g|iu|units?|sr|er|xr|cr|od|forte|plus|ds)\b"

SUGGESTION_THRESHOLD = 0.95  # sound-alike key similarity; most misspellings score 1.0
TIE_MARGIN = 0.03            # candidates this close to the best are all suggested
# A weaker sound match is suggested only with similar spelling and a clear lead:
# "Keterize" -> Cetirizine (0.89, next 0.75). "Amoxi" (amikacin 0.89, spelling
# 0.46) and "Paracet" (paroxetine = paracetamol = 0.80) get no suggestion.
WEAK_THRESHOLD = 0.85
WEAK_MIN_SPELLING = 0.6
WEAK_MIN_LEAD = 0.1
MIN_NAME_LENGTH = 5          # shorter words are too ambiguous to suggest for
# Weighted phonetic fallback: on 30 typical misspellings it adds "paracetamon"
# with no wrong suggestion; "Ambertai pin" (amlodipine heard in Tamil) scores
# 0.60 against Amlodipine and 0.59 against Ampicillin, so it gets none.
PHONETIC_THRESHOLD = 0.8
PHONETIC_MIN_LEAD = 0.08


def normalize_name(name: str) -> str:
    """'Dolo 650 Tablet' -> 'dolo'; 'Amoxicillin + Clavulanic Acid' -> 'amoxicillin + clavulanic acid'."""
    s = (name or "").lower()
    s = re.sub(r"\d+(\.\d+)?", " ", s)
    s = re.sub(_FORM_WORDS, " ", s)
    s = re.sub(r"[^a-z+/,&\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _parts(name: str) -> List[str]:
    """Combination products are checked part by part."""
    return [p.strip() for p in re.split(r"\s*(?:\+|/|,|&|\band\b|\bwith\b)\s*", normalize_name(name)) if p.strip()]


def _is_known_part(part: str) -> bool:
    if part in _KNOWN_SET:
        return True
    words = part.split()
    # "Pan D", "Taxim O": brand plus a letter; "Vitamin D3 sachet" already normalised.
    return bool(words) and (words[0] in _KNOWN_SET or " ".join(words[:2]) in _KNOWN_SET)


def is_known(name: str) -> bool:
    parts = _parts(name)
    return bool(parts) and all(_is_known_part(p) for p in parts)


def _sound_key(word: str, soft_c: str) -> str:
    w = word.lower().replace(" ", "")
    w = w.replace("ph", "f")
    w = re.sub(r"c(?=[eiy])", soft_c, w)
    w = w.replace("c", "k").replace("q", "k").replace("z", "s").replace("x", "ks").replace("y", "i")
    w = re.sub(r"(.)\1+", r"\1", w)
    return (w[0] + re.sub(r"[aeiou]", "", w[1:])) if w else w


def sound_similarity(a: str, b: str) -> float:
    """Similarity of sound-alike keys; tries soft c as both 'k' and 's' on each side."""
    return max(SequenceMatcher(None, _sound_key(a, x), _sound_key(b, y)).ratio() for x in "ks" for y in "ks")


_VOWELS = set("aeiou")
_SOUND_CLASS = {ch: cls for cls, letters in {"lab": "pb", "cor": "td", "vel": "kg", "liq": "lr", "nas": "mn",
                                              "sib": "sjz", "fri": "fv"}.items() for ch in letters}
_NEAR_CLASSES = {frozenset(("lab", "fri")), frozenset(("cor", "sib"))}


def _phones(word: str) -> str:
    """Rough phone string of a Latin-script name: one letter per sound."""
    w = re.sub(r"[^a-z]", "", (word or "").lower())
    w = re.sub(r"c(?=[eiy])", "s", w)
    for a, b in (("ph", "f"), ("th", "t"), ("sh", "s"), ("ch", "s"), ("ck", "k"), ("x", "ks"),
                 ("q", "k"), ("c", "k"), ("y", "i"), ("w", "v"), ("h", "")):
        w = w.replace(a, b)
    return re.sub(r"(.)\1+", r"\1", w)


def _weight(p: str) -> float:
    return sum(0.4 if ch in _VOWELS else 1.0 for ch in p)


def _substitution_cost(a: str, b: str) -> float:
    if a == b:
        return 0.0
    if a in _VOWELS and b in _VOWELS:
        return 0.25
    if a in _VOWELS or b in _VOWELS:
        return 1.4
    ca, cb = _SOUND_CLASS.get(a), _SOUND_CLASS.get(b)
    if ca and ca == cb:
        return 0.3
    if ca and cb and frozenset((ca, cb)) in _NEAR_CLASSES:
        return 0.6
    return 1.0


def phonetic_similarity(a: str, b: str) -> float:
    """1.0 for the same sounds, falling with the weighted edit distance of the phone strings."""
    pa, pb = _phones(a), _phones(b)
    if not pa or not pb:
        return 0.0
    prev = [0.0]
    for ch in pb:
        prev.append(prev[-1] + (0.4 if ch in _VOWELS else 1.0))
    for ca in pa:
        cur = [prev[0] + (0.4 if ca in _VOWELS else 1.0)]
        for j, cb in enumerate(pb, 1):
            cur.append(min(prev[j] + (0.4 if ca in _VOWELS else 1.0),
                           cur[j - 1] + (0.4 if cb in _VOWELS else 1.0),
                           prev[j - 1] + _substitution_cost(ca, cb)))
        prev = cur
    return max(0.0, 1.0 - prev[-1] / max(_weight(pa), _weight(pb)))


def _phonetic_suggestion(part: str) -> Optional[str]:
    scored = sorted(((phonetic_similarity(part, k), k) for k in KNOWN_NAMES), reverse=True)
    (best, best_name), (second, _) = scored[0], scored[1]
    if best >= PHONETIC_THRESHOLD and best - second >= PHONETIC_MIN_LEAD:
        return best_name
    return None


def suggest(name: str) -> Optional[List[str]]:
    """
    None when the name is a known medicine (or empty). Otherwise a list, possibly
    empty, of known medicines it clearly sounds like, best first.
    """
    if not normalize_name(name) or is_known(name):
        return None
    suggestions: List[str] = []
    for part in (p for p in _parts(name) if not _is_known_part(p)):
        if len(part.replace(" ", "")) < MIN_NAME_LENGTH:
            continue
        scored = sorted(((sound_similarity(part, k), k) for k in KNOWN_NAMES), reverse=True)
        best, best_name = scored[0]
        if best >= SUGGESTION_THRESHOLD:
            suggestions += [k.title() for s, k in scored if s >= best - TIE_MARGIN][:2]
        elif (best >= WEAK_THRESHOLD
              and SequenceMatcher(None, part, best_name).ratio() >= WEAK_MIN_SPELLING
              and best - scored[1][0] >= WEAK_MIN_LEAD):
            suggestions.append(best_name.title())
        else:
            fallback = _phonetic_suggestion(part)
            if fallback:
                suggestions.append(fallback.title())
    return suggestions
