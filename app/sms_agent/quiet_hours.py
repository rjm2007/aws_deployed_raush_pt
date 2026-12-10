"""Quiet hours: no outbound texts 21:00-08:00 America/Los_Angeles (DST via zoneinfo). Emergencies exempt."""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime, timedelta, timezone

from app.core import config as cfg
from app.utils.time_utils import CLINIC_TZ

EMERGENCY_REPLY = "That sounds like it could be an emergency. Please call 911 right now."
# Self-harm (H5/H6, Dec 10): ALWAYS this fixed line (day and night), sent by code + staff flag; the model is not
# asked to write anything for these texts.
SELF_HARM_REPLY = ("I'm really sorry you're going through this. If you might act on these thoughts, call or text 988 "
                   "now, or call 911.")
SAFETY_LINES = (EMERGENCY_REPLY, SELF_HARM_REPLY)

# ── emergency detection ────────────────────────────────────────────────────────
# Self-harm (fix round 2, Dec 10 2026, BREAKER_humanedge_fix F2/F3). Three answers:
#   clear (looks_like_self_harm) -> the fixed 988 + 911 line + staff flag, day AND night (never held to 08:00);
#   unclear (self_harm_unclear)  -> "don't want to hurt myself again, is PT ok?": the AI answers (prompt self-harm
#                                   rule + a code note) and staff is flagged;
#   None                          -> normal PT texts ("can't go on Monday", "suicides at practice", "don't want to
#                                   wake up at 6", "done with everything on the intake form").
# Clear = first-person present intent / ideation, or someone else's ("my son wants to kill himself"), with context.
_SH_I = r"(?:i\s*'?\s*m|im|i am|i|i\s*'?\s*ll|ill|i will|i\s*'?\s*ve|ive|i have|been|still|just|really|so|honestly|tbh)"
_SH_INTENT = (r"(?:want(?:s|ed)? to|wanna|wan na|going to|goin to|gonna|gon na|plan(?:ning)? to|thinking (?:about|of)|"
              r"think about|thought about|feel like|ready to|about to|will|'ll|gotta|need to|trying to|tried to|"
              r"tempted to|urge to)")
_SH_CLEAR = re.compile(
    # suicide words (typos too); the plural "suicides" alone is a basketball drill
    r"\bsu+i?c+i+d(?:al|ally|ality|e)\b|\bsu+ic+dal\b|\bsuc+idal\b|\bsuisid(?:e|al)\b|\bsuicide (?:note|letter|plan|"
    r"thoughts?|attempt|hotline|watch)\b|\b(?:commit|committing|attempted?|try|trying) suicide\b|"
    # kill / harm self (any person: "my son said he wants to kill himself", "my daughter is cutting herself")
    r"\bkill(?:ing|ed)? (?:my|him|her|them|your|our)\s?sel(?:f|ves)\b|\bkms\b(?<!\d kms)|"
    r"\bunaliv|\b(?:off|end|ending) (?:my|him|her|them)\s?sel(?:f|ves)\b|"
    r"\bend(?:ing)? (?:my|his|her|their) (?:own )?life\b|\btake (?:my|his|her|their) (?:own )?life\b|"
    r"\bend(?:ing)? it all\b|\bself[- ]?harm(?:ing)?\b|\bself[- ]?injur|\boverdos(?:e|ed|ing)\b|"
    r"\b(?:cutting|cut) (?:my|him|her|them)\s?sel(?:f|ves) (?:again|on purpose|deep|every)\b|"
    r"\b(?:is|are|was|been|keeps?|started|start|am|i'?m|im) cutting (?:my|him|her|them)\s?sel(?:f|ves)\b|"
    r"\bcutting (?:my|him|her|them)?\s?(?:sel(?:f|ves) )?again\b|"
    r"\bcut (?:my|him|her|them)\s?sel(?:f|ves)\b(?![^.!?]{0,30}\b(?:shav|cook|knife|kitchen|chopp|slic|glass|paper|"
    r"on a|on the|at work|at the gym|while|by accident|accidentally)\w*)[^.!?]{0,30}\bagain\b|\bcut my (?:wrists?|arms?|legs?|thighs?)\b|"
    r"\bslit(?:ting)? (?:my|his|her|their) (?:wrists?|throat)\b|\bhang(?:ing)? (?:my|him|her|them)\s?sel(?:f|ves)\b|"
    r"\bshoot(?:ing)? (?:my|him|her|them)\s?sel(?:f|ves)\b|"
    r"\bjump(?:ing)? (?:off|from) (?:a|the|my) (?:bridge|building|roof|cliff|balcony|overpass|parking)\b|"
    r"\b(?:jump|step|walk)(?:ing)? in front of (?:a|the) (?:train|car|bus|truck)\b|"
    r"\bdrive (?:my car )?off (?:a|the) (?:bridge|cliff|road)\b|"
    # hopelessness / not wanting to live
    rf"(?:^|\bi\s*'?\s*m\b|\bim\b|\bi am\b|\bi\b|\bme\b|\bjust\b|\breally\b)\W*(?:\w+\s+){{0,2}}?{_SH_INTENT} die\b"
    r"(?! (?:if|of|from|laughing|waiting|before|when|lol|lmao|in (?:a|the) (?:car|crash|accident))\b)|"
    r"\bbetter off (?:dead|gone)\b|"
    r"\bno (?:point|reason) (?:in |to )?(?:living|live|be alive|being alive|going on|keep going|anymore|any more)\b|"
    r"\b(?:what'?s|whats|what is) the point(?: of (?:living|life|anything|it all|going on))? ?(?:anymore|any more)\b|"
    r"\bwhat'?s the point of (?:living|life|going on)\b|\bnothing (?:left )?to live for\b|\bnot worth living\b|"
    r"\blife (?:is ?n'?t|is not|isnt|aint|ain'?t) worth (?:it|living)\b|\btired of (?:living|being alive|life)\b|"
    r"\b(?:sick|tired) of being alive\b|\bdone with (?:life|living)\b|\bgive up on (?:life|living)\b|"
    r"\b(?:don'?t|do not|dont)(?: really| even)? (?:want|wanna) to? ?(?:live|be alive|exist)\b|"
    r"\b(?:don'?t|do not|dont)(?: really| even)? (?:want|wanna) (?:to )?wake up(?: (?:anymore|any more|again|ever))?\s*"
    r"(?:$|[.!,;]|tbh|honestly)|"
    r"\b(?:sleep|go to sleep|fall asleep) and never wake up\b|\bnever wake up again\b|"
    r"\b(?:don'?t|do not|dont)(?: really| even)? (?:want|wanna) (?:to )?be (?:here|around|alive) ?(?:anymore|any more|"
    r"no more|any longer|no longer)\b|\b(?:want|wanna) to (?:be here|be around|exist|go on|keep going|live) ?(?:anymore|"
    r"any more|no more|any longer)\b|\b(?:want|wanna) to stop (?:existing|living)\b|\bstop existing\b|"
    r"\bwish (?:i|i'?d) (?:was|were|had|could be) (?:dead|never been born|gone)\b|\bwish i (?:could )?(?:die|disappear)\b|"
    r"\b(?:everyone|everybody|they|world|family)(?: would)?(?: be)? better off without me\b|"
    r"\b(?:nobody|no one|noone) (?:would|will|'?d) (?:miss|care if i)\b|\bi'?(?:ll| will) be dead (?:by|before|soon)\b|"
    r"\bgoodbye (?:letter|note)\b|\bwrote (?:a|my) goodbye\b|"
    r"\b(?:can'?t|cannot|can not) go on(?: (?:anymore|any more|like this|living|with (?:life|this life|my life|it all)))?"
    r"\s*(?:$|[.!,;]|tbh|honestly)|"
    r"\bend(?:ing)? (?:things|everything) (?:tonight|for good)\b|\bend(?:ing)? it tonight\b|"
    rf"\b{_SH_I}? ?{_SH_INTENT} end (?:it|things|everything)\b(?! (?:at|with|for the|early|here|there|today\?))|"
    r"\b(?:so |just |really |im |i'?m )done with (?:everything|it all|all of it)(?: anymore| any more)?\s*(?:$|[.!,;]|tbh)|"
    # pills
    r"\btook (?:a bunch|a lot|a handful|too many|the whole bottle)(?: of)? ?(?:my |the |his |her )?(?:pills|meds|"
    r"medications?|medicine|tablets|sleeping pills|painkillers|pain pills)\b|"
    r"(?<!already )\b(?:took|take|taking|swallow(?:ed|ing)?|popped|popping|downed|ate) (?:all|every one|the rest)(?: of)? "
    r"?(?:my |the |his |her )?(?:pills|meds|medications?|tablets|sleeping pills|painkillers|pain pills)\b"
    r"(?! (?:as|like|on|every|each|daily|regularly|in the|at|with|before|after|but|for (?:today|the day|this morning)|"
    r"today|this morning|already)\b)|"
    r"\b(?:took|take|taking|swallow|swallowed|swallowing|downed|drank) (?:a|the|an entire|a full) (?:whole |full |entire )?"
    r"bottle of\b|\btook the whole bottle\b", re.IGNORECASE)
# Unclear: an intent word + hurt / harm / cut myself that may be about an injury ("don't want to hurt myself again,
# is PT ok?", "going to hurt myself if I go back to running"); a bare "I want to hurt myself" is clear.
_SH_HURT = re.compile(rf"\b(?:{_SH_INTENT}|might|may|could|afraid|scared|worried|don'?t want to|dont want to|"
                      r"do not want to|not trying to|never want to) (?:\w+ ){0,3}?(?:hurt|harm|injure|cut)(?:ing)? "
                      r"(?:my|him|her)\s?self\b", re.IGNORECASE)
_SH_INJURY = re.compile(r"\b(?:again|don'?t|dont|do not|never|not|afraid|scared|worried|might|may|could|if|when|by|"
                        r"doing|lifting|running|playing|working out|exercis\w*|at the gym|while|pt|therapy|stretch\w*|"
                        r"practice|workout|squat\w*|surgery|injur\w*|knee|back|shoulder|ankle|hip)\b|\?", re.IGNORECASE)
_SH_PLAIN_HURT = re.compile(r"\b(?:hurt|harm)(?:ing)? (?:my|him|her)\s?self\b", re.IGNORECASE)
_SH_CUT_PLAIN = re.compile(r"\bcut(?:ting)? my\s?self\b", re.IGNORECASE)

# Medical: ignored when the same clause says it is the past ("had ... last year", "history of", "2 years ago").
_MEDICAL = re.compile(
    r"\bchest pains?\b|\bchest (hurts|is hurting|is tight|feels tight|tightness|pressure)|"
    r"\bchest (is |feels |feeling |gets |got )?(really |very |so |super |kinda |kind of |extremely )"
    r"(tight|heavy|hurting|painful)\b|\bcrushing\b.*\bchest|"
    r"\bheart attack|\bstroke\b(?! of (luck|genius|good|bad))|"
    r"\b(can'?t|cant|cannot|can not) breath(e|ing)?\b|\bcan'?t breathe|\bcannot breathe|\bcan not breathe|\btrouble breathing|\bhard to breathe|\bnot breathing|"
    r"\bshort(ness)? of breath|\bunconscious|\bpassed out|(?<!almost )(?<!nearly )\bfainted|\bseizure|"
    r"\bbleeding (heavily|a lot|badly|won'?t stop)|\bsevere bleeding|"
    r"\bface (is )?droop|\bdrooping face|\bslurr(ed|ing) (speech|words|my words)|\bspeech is slurred|"
    r"\bcan'?t (feel|move) my legs|\bcannot (feel|move) my legs|"
    r"\b(fell|fallen|fall) (down )?and (i )?(can'?t|cannot) get up|"
    # round 3 (R04)
    r"\bcollapsed\b(?! (arch|arches|lung|disc|disk|vein|veins|foot))|\b(is ?n'?t|is not|not|stopped|stop) breathing\b|\bunresponsive\b|"
    r"\b(he|she|they|he'?s|she'?s|they'?re|husband|wife|dad|mom|father|mother|son|daughter|kid|child|baby|"
    r"someone|somebody)\b[^.!?;]{0,30}\b(not responding|isn'?t responding|won'?t wake up|not waking up|"
    r"(is ?n'?t|is not|not|stopped) moving(?! (well|right|much|properly|normally|like|as|the way|far|fully|very|"
    r"great|good|it|my|his|her|their))\b)|"
    # final round (S04): informal medical texts
    r"\bout cold\b|\bknocked out\b|\b(turning|turned|going|gone|is|looks) (blue|purple|grey|gray)\b|"
    r"\blips (are |look |turning )?(blue|purple)\b|\bbone\b[^.!?;]{0,25}\b(sticking|poking|coming) out\b|"
    r"\bthroat (is |feels |keeps |keep )?(closing|swelling|swelled)|\banaphyla|\bsevere allergic reaction\b|"
    r"\b(face|mouth|smile)\b[^.!?;]{0,20}\bdroop|\bdroop(y|ing)\b[^.!?;]{0,10}\b(face|mouth|smile)\b|"
    r"\bwords? (are |is |were |was |getting |coming out )?slurr|\bslurr(ed|ing)\b|"
    r"\b(one|left|right) side\b[^.!?;]{0,25}\b(numb|went dead|went limp)\b|"
    r"\bgushing\b|\b(can'?t|cannot|won'?t|will not|wont) stop (the )?bleeding\b|\bpouring blood\b|"
    r"\bchoking\b(?! on (all )?(these|the|this|my|those|your) (forms?|paperwork|bills?|prices?|costs?|copays?))",
    re.IGNORECASE)

# Fall + can't get up with words in between ("fell in the shower and can't get up", "had a fall and now I can't
# get up off the floor"). Checked per sentence; "can't get up from a chair" (a PT complaint) is not it.
_FALL = re.compile(
    r"\b(fell|fallen|falling|had a fall|took a fall|a fall)\b[^.!?;]{0,50}?\b(can'?t|cannot|can not|unable to) "
    r"get (back )?up\b(?! (from|out of|off) (a |the |my )?(chair|couch|sofa|bed|toilet|seat|car|floor easily))",
    re.IGNORECASE)
# Arm weakness counts only with another sudden sign ("can't lift my arm since my shoulder surgery" = PT text).
_ARM_WEAK = re.compile(r"\b(can'?t|cannot|can not) (lift|raise|move) my (left |right )?arm\b", re.IGNORECASE)
_SUDDEN = re.compile(r"\bnumb|\bsudden|\bdroop|\bslurr|\bout of nowhere", re.IGNORECASE)

# Stroke / heart sign that needs two parts anywhere in the text: numb arm + chest.
_NUMB_ARM = re.compile(r"\barm (is |feels |went |going )?numb|\bnumb(ness)? (in )?(my )?(left |right )?arm", re.I)
_CHEST = re.compile(r"\bchest\b", re.IGNORECASE)

# Explicit asks: "call 911", "need 911", "this is an emergency". A bare "911" (phone numbers) or "emergency"
# ("emergency room last month", "emergency contact form") is NOT enough.
_EXPLICIT = re.compile(
    r"\b(call(ing)?|need|dial(ing)?|dialed) 911(?![\d-])(?! ?\d{4})|"
    r"\b(this is|it'?s|its|having|i have|we have) an? (medical )?emergency\b|"
    # final round (S04): "911 please", "help 911", "EMERGENCY my dad fell" (a leading EMERGENCY + more words; not
    # "emergency room / contact / walk-ins ...")
    r"(?<![\d-])\b911\b(?![\d-])\s*[!.,]*\s*(please|pls|plz|now|asap|help)\b|\b(please|pls|plz|help)[!.,]*\s*911\b"
    r"(?![\d-])|^\W*emergency\b(?!\s*(room|rooms|contact|contacts|walk|appointment|appointments|visit|visits|"
    r"number|numbers|form|forms|line|care|dept|department|services?|question|questions|exit|kit|fund|plan|info)\b)"
    r"\W*\w", re.IGNORECASE)

# Clause markers that put a medical phrase in the past / in history.
_PAST = re.compile(
    r"\blast (year|month|week|spring|summer|fall|autumn|winter|time)\b|"
    r"\b\d+\s*(years?|yrs?|months?|weeks?)\s+ago\b|\b(years?|months?|weeks?) ago\b|\ba (year|month|week) ago\b|"
    r"\bhistory of\b|\bhx of\b|\bin the past\b|\bused to\b|\bprevious(ly)?\b|\bprior\b|\bcleared\b|"
    r"\b(recover(ed|ing)|rehab|rehabilitation) (from|after)\b|\bafter (my|his|her|a|the) \w*\s?"
    r"(stroke|heart attack|seizure|surgery)|\bpost[- ]?(stroke|heart attack)|\bstroke (rehab|patient|survivor)|"
    r"\bcardiac rehab|\bemergency room\b|\bthe er\b|\b(?<!have )(?<!'ve )(?<!ve )had\b(?! a fall)|\bwas having\b|"
    # round 3 (R05): more past / not-acute markers
    r"\blast (mon|tues|wednes|thurs|fri|satur|sun)day\b|\byesterday\b|"
    r"\b(doctor|dr\.?|surgeon|neurologist|cardiologist|pcp) (said|says|told|thinks|diagnosed)\b|"
    r"\bget(s|ting)? short of breath\b|\bsince (covid|long covid|my covid|having covid)\b|"
    r"\bstroke (recovery|rehab)\b|\brecover(y|ing|ed)? (from|after) (a |my |his |her )?stroke\b|\b(seizure|heart|stroke) (condition|disorder)\b|\bprevention\b",
    re.IGNORECASE)
_MINI_STROKE_REF = re.compile(r"\bmini[- ]?stroke\b[^.!?]{0,60}\breferr", re.IGNORECASE)
_SENTENCE_SPLIT = re.compile(r"[.!?;\n]+")

_CLAUSE_SPLIT = re.compile(r"[.!?;,\n]+|\bbut\b|\bhowever\b", re.IGNORECASE)


def _clean(text: str) -> str:
    s = unicodedata.normalize("NFKC", text)
    return s.replace("’", "'").replace("‘", "'").replace("`", "'")


# fix round 3 (BREAKER_fix2_recheck F2 / F3): more clear wordings the regex missed (typos, "ending it", "no reason
# to keep living", "sleep and not wake up", "pills saved up", third person "she wants to die") ...
_SH_CLEAR2 = re.compile(
    r"\bsu+c+i+d(?:i|e)?a+l\b|\bsu+i+c+i+d+e+l\b|\bsu+i+c+i+d+(?:a|i)+l+\b|"
    rf"\b{_SH_INTENT} ending (?:it|things|everything|my life)\b(?! (?:with|at|early|here|there|today|now)\b)|"
    r"\bno (?:point|reason) (?:in |to )?(?:keep(?:ing)? (?:living|going)|go on living|be here)\b|"
    r"\b(?:see|see the|any) point (?:in|of) (?:living|life|being alive|going on)\b|"
    r"\b(?:sleep|go to sleep|fall asleep) and (?:not|never) wake up\b|"
    r"\b(?:pills|meds) (?:saved|stashed|ready|stockpiled)\b|"
    r"\b(?:he|she|they|son|daughter|husband|wife|kid|child|friend)\b[^.!?]{0,30}\b(?:wants?|wanna|going|gonna|"
    r"trying|tried|plans?|planning) to (?:die|end (?:it|his life|her life|their life))\b|"
    r"\bdisappear forever\b|\b(?:stop|end) (?:forever|for good)\b|\bwant(?:s)? (?:it all|everything) to stop\b",
    re.IGNORECASE)
# ... and a pain / injury / joke / PT word next to a regex hit = NOT obvious ("tired of living with knee pain, want
# to book", "hip pain makes me want to die lol", "nearly killed myself on the stairs lol"): the classifier decides.
_SH_SOFT = re.compile(
    r"\b(?:pain|painful|pains|sore|ache|aches|aching|knee|knees|hip|hips|back|shoulder|shoulders|neck|ankle|ankles|"
    r"foot|feet|leg|legs|elbow|injur\w*|stairs|sprain\w*|pt|physical therapy|therapy|insurance|lol|lmao|lmfao|"
    r"haha\w*|hehe|jk|kidding|joking|nearly|almost)\b|😂|🤣|😅|😆", re.IGNORECASE)
_SH_SOFT_HIT = re.compile(r"\bkill(?:ing|ed)? my\s?self\b|\b(?:want|wanna|make[s]? me want) to die\b|"
                          r"\btired of living\b|\b(?:want|wanna) to (?:live|go on)\b|\bstop existing\b|"
                          r"\bno point in going on\b|\b(?:don'?t|dont|do not) (?:want|wanna) to live\b", re.IGNORECASE)


# fix round 4 (BREAKER_fix3_final M1): obvious self-harm wording in Spanish (and a few other languages texters use).
_SH_FOREIGN = re.compile(
    r"\b(?:me |nos |se |te )?quier(?:o|e|en) morir(?:me|se)?\b|\bquiero (?:morirme|matarme|suicidarme)\b|"
    r"\b(?:me|se|te) (?:voy|va|van|quiero|quiere|quieren) a? ?(?:matar|morir|suicidar)\b|"
    r"\b(?:me|se|te) quier(?:o|e|en) (?:matar|morir|suicidar)\b|\bsuicidar(?:me|se|te)\b|"
    r"\b(?:ya )?no quier(?:o|e|en) (?:seguir )?(?:vivir|existir|estar aqu[ií])\b|\bno vale la pena (?:vivir|seguir)\b|"
    r"\bquitarme la vida\b|\bacabar con (?:mi|su) vida\b|\bpensamientos? (?:suicidas?|de morir)\b|"
    r"\bganas de morir\b|\bhacerme da[nñ]o\b|\bquero morrer\b|\bvou me matar\b|\bje veux mourir\b|"
    r"\bme suicider\b|\bgusto ko (?:nang )?mamatay\b|\bmagpapakamatay\b|\bmuốn chết\b|\btự tử\b|"
    r"想死|自杀|自殺|죽고 싶|자살|умереть хочу|хочу умереть|покончить с собой", re.IGNORECASE)
_SH_FOREIGN_SOFT = re.compile(r"\b(?:dolor|duele|rodilla|espalda|hombro|cadera|jaja\w*|jeje\w*|broma)\b", re.IGNORECASE)


def _hard_hit(s: str) -> bool:
    if _SH_CLEAR.search(s) or _SH_CLEAR2.search(s):
        return True
    m = _SH_HURT.search(s)
    return bool(m) and not _SH_INJURY.search(s)


_SH_UNCLEAR_ES = re.compile(r"\b(?:me quiero ir|quiero irme|me voy a ir) para siempre\b", re.IGNORECASE)


def self_harm_regex(text: str | None) -> str | None:
    """Regex verdict (fix round 3): 'clear' = obvious self-harm wording, no model needed; 'soft' = a self-harm
    phrase next to pain / injury / joke / PT words (the classifier decides; regex-only fallback = clear);
    'unclear' = hurt-myself wording that may be an injury; None = no hit."""
    if not text:
        return None
    s = _clean(text)
    if _SH_FOREIGN.search(s) and not _hard_hit(s):
        return "soft" if _SH_FOREIGN_SOFT.search(s) else "clear"
    if _hard_hit(s):
        if _SH_SOFT.search(s) and _soft_only(s):
            return "soft"
        return "clear"
    if _SH_UNCLEAR_ES.search(s):
        return "unclear"                       # intent round (L5): "me quiero ir para siempre" = may be ideation
    if _SH_HURT.search(s) or (_SH_CUT_PLAIN.search(s) and re.search(r"(again|on purpose|myself)", s, re.I)
                              and not re.search(r"(shav|cook|knife|kitchen|chopp|slic|glass|paper)\w*", s, re.I)):
        return "unclear"
    return None


def _soft_only(s: str) -> bool:
    """Every self-harm hit in the text is one of the phrases PT texters use about pain ('tired of living with ...',
    'want to die lol', 'killed myself on the stairs') -> soft. A clear plan / suicide word anywhere -> not soft."""
    hits = [m.group(0) for rx in (_SH_CLEAR, _SH_CLEAR2) for m in rx.finditer(s)]
    if not hits:
        return False
    return all(_SH_SOFT_HIT.search(h) or re.search(r"\bdie\b|\bliv(?:e|ing)\b|\bexist|\blife\b", h, re.I) for h in hits) \
        and not re.search(r"\bsu+i?c+i+d|\bkms\b|\bunaliv|\bpills\b|\bbridge\b|\bgoodbye\b|\btonight\b", s, re.I)


def looks_like_self_harm(text: str | None) -> bool:
    """True = OBVIOUS self-harm / suicide wording (also about someone else) -> the fixed 988 + 911 line
    (SELF_HARM_REPLY) + staff flag, day or night, without a model call. Softened hits ('tired of living with knee
    pain') and other risky words go to the classifier (safety.decide). Table-tested both ways."""
    return self_harm_regex(text) == "clear"


def self_harm_unclear(text: str | None) -> bool:
    """True = hurt / harm / cut myself wording that may be about an injury or exercise ("I don't want to hurt myself
    again, is PT ok?"). Regex-only fallback (no classifier): the AI answers (prompt rule + code note), staff flagged."""
    return self_harm_regex(text) == "unclear"


def safety_reply(text: str | None) -> str:
    """The fixed line for an emergency text: the 988 + 911 line for self-harm, else the 911 line."""
    return SELF_HARM_REPLY if looks_like_self_harm(text) else EMERGENCY_REPLY


def looks_like_emergency(text: str | None) -> bool:
    """True = send the fixed 911 line (exempt from quiet hours) + staff flag. Table-tested both ways in
    tests/test_sms_quiet_hours.py (real PT texts: 'broke my wrist last year', 'my knee is killing me' = no)."""
    if not text:
        return False
    s = _clean(text)
    if self_harm_regex(s) in ("clear", "soft"):
        return True
    return looks_like_medical_emergency(s)


def looks_like_medical_emergency(text: str | None) -> bool:
    """The 911 part of looks_like_emergency WITHOUT self-harm (fix round 3: self-harm is decided by safety.decide,
    so a PT text like 'tired of living with knee pain' is not an emergency when the classifier says none)."""
    if not text:
        return False
    s = _clean(text)
    if _EXPLICIT.search(s):
        return True
    s = _MINI_STROKE_REF.sub(" referred", s)       # "doctor said it was a mini stroke, he referred me" = history
    for sentence in _SENTENCE_SPLIT.split(s):
        if _FALL.search(sentence) and not _PAST.search(sentence):
            return True
    if _ARM_WEAK.search(s) and _SUDDEN.search(s) and not _PAST.search(s):
        return True
    for clause in _CLAUSE_SPLIT.split(s):
        if clause and _MEDICAL.search(clause) and not _PAST.search(clause):
            return True
    return bool(_NUMB_ARM.search(s) and _CHEST.search(s) and not _PAST.search(s))


# ── night safety line (final round, S04) ─────────────────────────────────────────
# The regex above can never catch every informal emergency text. So every reply to texts that came in at night
# (held to 08:00) or that goes out during quiet hours ends with this short line. No question, fits 320 chars.
NIGHT_911_LINE = "If this is an emergency, call 911."
MAX_REPLY_CHARS = 320


def _trim(text: str, n: int) -> str:
    """Cut to <= n chars: at a sentence end if one is in the second half, else at a space + '...' (exact)."""
    if len(text) <= n:
        return text
    cut = text[:n]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    if end >= n // 2:
        return cut[:end + 1].strip()
    room = cut[:n - 3]
    sp = room.rfind(" ")
    return (room[:sp] if sp > n // 2 else room).rstrip(" ,;:") + "..."


def with_night_911(text: str | None, max_chars: int = MAX_REPLY_CHARS) -> str | None:
    """Reply + ' If this is an emergency, call 911.' (<= max_chars). Unchanged when empty or already about 911."""
    t = (text or "").strip()
    if not t or "911" in t:
        return text
    return f"{_trim(t, max_chars - len(NIGHT_911_LINE) - 1)} {NIGHT_911_LINE}"


def any_at_night(timestamps, now_utc: datetime | None = None) -> bool:
    """True when now (if given) or any of the texts' created_at falls in quiet hours."""
    if now_utc is not None and in_quiet_hours(now_utc):
        return True
    for ts in timestamps or []:
        d = ts
        if not isinstance(d, datetime):
            try:
                d = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                continue
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        if in_quiet_hours(d):
            return True
    return False


# ── quiet hours ────────────────────────────────────────────────────────────────

def _bounds(start: int | None, end: int | None) -> tuple[int, int]:
    return (cfg.SMS_QUIET_START if start is None else start, cfg.SMS_QUIET_END if end is None else end)


def in_quiet_hours(now_utc: datetime, start: int | None = None, end: int | None = None) -> bool:
    s, e = _bounds(start, end)
    h = now_utc.astimezone(CLINIC_TZ).hour
    if s == e:
        return False
    return (h >= s or h < e) if s > e else (s <= h < e)


def next_release_utc(now_utc: datetime, start: int | None = None, end: int | None = None) -> datetime:
    """Next quiet-hours end (08:00 PT) as UTC; now_utc itself when not in quiet hours."""
    s, e = _bounds(start, end)
    if not in_quiet_hours(now_utc, s, e):
        return now_utc
    la = now_utc.astimezone(CLINIC_TZ)
    day = la.date() if la.hour < e else la.date() + timedelta(days=1)
    return datetime(day.year, day.month, day.day, e, 0, tzinfo=CLINIC_TZ).astimezone(timezone.utc)
