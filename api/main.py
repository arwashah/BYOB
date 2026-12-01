"""BYOB (Bring Your Own Benefits) - the main server (Person 2).

Run from api/:   python -m uvicorn main:app --reload
Test page:       http://localhost:8000/docs
Screens:         web/.env.local  ->  NEXT_PUBLIC_API_URL=http://localhost:8000

Endpoints and shapes match web/lib/types.ts (camelCase) and api/CONTRACT.md:
  POST /profile   {description}                 -> Profile    (Gemini)
  POST /gaps      Profile                       -> Gap[]      (Gemini, grounded in rules.md)
  POST /forecast  Profile                       -> Forecast   (plain maths)
  POST /claim     form: policy, profile, item, repair_cost -> ClaimResult (Gemini reads the PDF)
  + Person 4's routers: /pool, /pool/request, /pool/whatif, /pool/join, /pool/reset, /nudge, /claim/plan

If Gemini fails, the endpoint returns an error and the screens fall back to their
offline stand-in data, so the demo never shows a blank page.
"""
import hashlib
import json
import os
import re
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

import claim_plan
import nudge
import pool
import forecast as forecast_maths  # Person 3's forecast.py

HERE = Path(__file__).parent
load_dotenv(HERE / ".env")  # GEMINI_API_KEY (and optional GEMINI_MODEL)

MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
RULES = (HERE / "rules.md").read_text(encoding="utf-8")
TIME_OFF_RATE = 0.04  # same as employer vacation pay
MONTHS = ["Nov", "Dec", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct"]

app = FastAPI(title="BYOB API")
app.add_middleware(
    CORSMiddleware,
    # localhost for testing + the deployed screens (FRONTEND_URL in .env / Render, comma-separated)
    allow_origins=["http://localhost:3000", "http://127.0.0.1:3000"]
    + [u.strip().rstrip("/") for u in os.getenv("FRONTEND_URL", "").split(",") if u.strip()],
    allow_methods=["*"],
    allow_headers=["*"],
)

# Person 4's endpoints (pool, nudge, claim plan)
for module in (pool, nudge, claim_plan):
    app.include_router(module.router)


# ---------------------------------------------------------------- Gemini helper

_client = None

# Bring your own key: a visitor can send their own Gemini key in the X-Gemini-Key
# header (the site's "Use your own Gemini API key" box). It's used for that request
# only and never stored or logged. Without it, the server's GEMINI_API_KEY is used.
USER_KEY: ContextVar[str] = ContextVar("user_gemini_key", default="")
_visitor_client: ContextVar = ContextVar("visitor_gemini_client", default=None)  # one per request


@app.middleware("http")
async def user_key(request: Request, call_next):
    token = USER_KEY.set(request.headers.get("x-gemini-key", "").strip()[:200])
    client_token = _visitor_client.set(None)
    try:
        return await call_next(request)
    finally:
        USER_KEY.reset(token)
        _visitor_client.reset(client_token)


def gemini():
    """Create the Gemini client the first time it's needed, so /pool etc. work without a key."""
    global _client
    visitor_key = USER_KEY.get()
    if visitor_key:
        client = _visitor_client.get()
        if client is None:
            from google import genai
            client = genai.Client(api_key=visitor_key)
            _visitor_client.set(client)  # kept for this request only, then dropped
        return client
    if _client is None:
        key = os.getenv("GEMINI_API_KEY")
        if not key or key.startswith("paste"):
            raise HTTPException(500, "GEMINI_API_KEY missing: put it in api/.env and restart the server")
        from google import genai
        _client = genai.Client(api_key=key)
    return _client


BUSY_SIGNS = ("503", "UNAVAILABLE", "overloaded", "high demand", "429", "RESOURCE_EXHAUSTED", "500", "INTERNAL")
# Wi-Fi drops / stale connections: reconnect and try again
NETWORK_SIGNS = ("10053", "10054", "10060", "aborted", "reset by peer", "forcibly closed", "timed out",
                 "timeout", "ConnectError", "RemoteProtocolError", "ReadError", "Connection", "EOF")


CACHE_DIR = HERE / "cache"  # saved Gemini answers (gitignored). Delete the folder to start fresh.


def cache_key(contents, file_bytes: bytes = b"") -> str:
    h = hashlib.sha256()
    h.update(MODEL.encode())
    for part in contents if isinstance(contents, list) else [contents]:
        if isinstance(part, str):
            h.update(part.encode("utf-8"))
    h.update(file_bytes)
    return h.hexdigest()[:32]


def ask(contents, schema, file_bytes: bytes = b""):
    """Send a prompt (and optionally a file) to Gemini; get JSON back in a fixed shape.

    The exact same question twice is answered instantly from api/cache (great for the
    live demo: run it once beforehand). Turn off with USE_CACHE=0 in .env.
    If Gemini is busy (503/429), wait and retry, then try the backup models in
    GEMINI_FALLBACK_MODELS (comma-separated, in api/.env) before giving up.
    """
    use_cache = os.getenv("USE_CACHE", "1") != "0"
    path = CACHE_DIR / f"{cache_key(contents, file_bytes)}.json"
    if use_cache and path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            pass  # broken cache file: ask Gemini again
    result = ask_gemini(contents, schema)
    if use_cache:
        try:
            CACHE_DIR.mkdir(exist_ok=True)
            (CACHE_DIR / ".gitignore").write_text("*\n")  # never upload saved answers
            path.write_text(json.dumps(result), encoding="utf-8")
        except OSError:
            pass
    return result


_backups = None
SKIP_WORDS = ("image", "tts", "live", "audio", "embed", "native", "vision", "exp", "preview", "thinking", "omni", "latest")


def backup_models() -> list:
    """Other Flash models this key can use, found automatically (newest first), so a busy
    model doesn't break the demo. GEMINI_FALLBACK_MODELS in .env overrides this."""
    global _backups
    configured = [m.strip() for m in os.getenv("GEMINI_FALLBACK_MODELS", "").split(",") if m.strip()]
    if configured:
        return configured
    if _backups is None:
        found = []
        try:
            for m in gemini().models.list():
                name = (m.name or "").replace("models/", "")
                actions = getattr(m, "supported_actions", None) or ["generateContent"]
                if ("flash" in name and name != MODEL and "generateContent" in actions
                        and not any(w in name for w in SKIP_WORDS)):
                    found.append(name)
        except Exception as err:
            print(f"Couldn't list backup models: {str(err)[:80]}")
        found.sort(reverse=True)  # newest version numbers first
        found.sort(key=lambda n: "lite" in n)  # full Flash before Flash-Lite (more accurate)
        _backups = found[:3]
        print(f"Backup models: {_backups or 'none found'}")
    return _backups


def ask_gemini(contents, schema):
    global _client
    from google.genai import types
    settings = dict(response_mime_type="application/json", response_schema=schema, temperature=0.2)
    # Less "thinking" = much faster answers. Set GEMINI_THINKING=medium in .env for more careful ones.
    thinking = os.getenv("GEMINI_THINKING", "low")
    try:
        fast_config = types.GenerateContentConfig(
            **settings, thinking_config=types.ThinkingConfig(thinking_level=thinking)
        )
    except Exception:  # older library without thinking levels
        fast_config = types.GenerateContentConfig(**settings)
    plain_config = types.GenerateContentConfig(**settings)

    last_err = None
    hit_quota = []  # models whose free limit is used up
    models = [MODEL]
    tried_backups = False
    while models:
        model = models.pop(0)
        config = fast_config
        waits = (0, 2, 5) if model == MODEL else (0, 3)
        attempt = 0
        while attempt < len(waits):
            if waits[attempt]:
                time.sleep(waits[attempt])
            attempt += 1
            try:
                response = gemini().models.generate_content(model=model, contents=contents, config=config)
                if model != MODEL:
                    print(f"Answered by backup model {model}")
                return json.loads(response.text)
            except HTTPException:
                raise
            except Exception as err:
                last_err = err
                text = str(err)
                if "thinking" in text.lower() and config is not plain_config:
                    config = plain_config  # this model doesn't take a thinking level: drop it
                    attempt -= 1  # doesn't count as a try
                    continue
                if any(sign.lower() in text.lower() for sign in NETWORK_SIGNS):
                    _client = None  # throw away the broken connection, make a fresh one
                    _visitor_client.set(None)
                    print(f"Connection to Gemini dropped, reconnecting... ({text[:80]})")
                    continue
                if "404" in text or "NOT_FOUND" in text:
                    print(f"Model {model} not available, skipping")
                    break
                if "quota" in text.lower() or "RESOURCE_EXHAUSTED" in text or "429" in text:
                    # free-tier limit for THIS model; each model has its own, so try the next one
                    hit_quota.append(model)
                    print(f"Free Gemini limit reached on {model}, trying another model...")
                    break
                if "API_KEY_INVALID" in text or "API key not valid" in text:
                    who = "Your" if USER_KEY.get() else "The server's"
                    raise HTTPException(401, f"{who} Gemini API key was rejected. Check it in Google AI Studio.")
                if not any(sign in text for sign in BUSY_SIGNS):
                    # not a "busy" error (bad key, unreadable file...): retrying won't help
                    raise HTTPException(502, f"Gemini call failed ({model}): {err}")
                print(f"Gemini busy on {model}, retrying... ({text[:80]})")
        if not models and not tried_backups:
            tried_backups = True
            models = [m for m in backup_models() if m != MODEL]
            if models:
                print(f"{MODEL} is busy, switching to backup: {models[0]}")
    if hit_quota:
        raise HTTPException(429, "Free Gemini limit reached on " + ", ".join(hit_quota) +
                            ". Per-minute limits reset in about a minute; daily limits reset at midnight "
                            "Pacific time. Use another key (the site's \"Use your own Gemini API key\" box) "
                            "or enable billing in AI Studio.")
    raise HTTPException(503, f"Gemini is busy right now, try again in a minute: {last_err}")


# ---------------------------------------------------------------- shapes for Gemini
# Plain fields only (no defaults), so Gemini always fills every one.

class AIEquipment(BaseModel):
    name: str
    ageYears: Optional[float]
    repairs: Optional[int]
    replacementCost: Optional[float]
    isOnlyOne: Optional[bool]


class AIProfile(BaseModel):
    name: Optional[str]
    business: str
    city: Optional[str]
    equipment: list[AIEquipment]
    yearlyIncome: Optional[float]
    monthlyIncome: list[float]  # 12 numbers Nov..Oct only if they gave month-by-month amounts
    busyMonths: list[str]  # e.g. ["May", "Jun", ...] if they said when they're busy
    slowMonths: list[str]
    insurance: str  # yes / no / not_sure
    hasHealthPlan: bool
    eiRegistered: bool
    lifeEvents: list[str]
    writtenIn: str  # the language the description is written in, e.g. "English", "Urdu"


class AIGap(BaseModel):
    id: str
    title: str
    severity: str  # high / medium / low
    why: str
    fixes: list[str]
    source: str
    sourceId: str  # one of the [source: ...] tags in rules.md


# Official sources behind rules.md. The AI only picks an id; the link and date come from here,
# so it can never invent a URL. Update "checked" whenever you re-verify a page.
SOURCES = {
    "ontario-esa": {"name": "Ontario: Your guide to the Employment Standards Act",
                    "url": "https://www.ontario.ca/document/your-guide-employment-standards-act-0/vacation",
                    "checked": "2026-10-17"},
    "ei-self-employed": {"name": "Canada.ca: EI special benefits for self-employed people",
                         "url": "https://www.canada.ca/en/employment-social-development/programs/ei/ei-list/reports/self-employed-special-benefits.html",
                         "checked": "2026-10-17"},
    "cpp": {"name": "Canada Revenue Agency: CPP for self-employed workers",
            "url": "https://www.canada.ca/en/revenue-agency/services/tax/canada-pension-plan-cpp-employment-insurance-ei-rulings/cpp-ei-explained/employees-self-employed-workers-responsibilities-benefits-entitlements.html",
            "checked": "2026-10-17"},
    "dental": {"name": "Canada.ca: Canadian Dental Care Plan, do you qualify",
               "url": "https://www.canada.ca/en/services/benefits/dental/dental-care-plan/qualify.html",
               "checked": "2026-10-17"},
    "wsib": {"name": "WSIB: Optional insurance",
             "url": "https://www.wsib.ca/en/businesses/registration-and-coverage/optional-insurance",
             "checked": "2026-10-17"},
    "byob": {"name": "BYOB guidance (general advice, not a government rule)", "url": None,
             "checked": "2026-10-17"},
}


def with_source(source_id: str) -> dict:
    src = SOURCES.get((source_id or "").strip()) or SOURCES["byob"]
    return {"sourceName": src["name"], "sourceUrl": src["url"], "checkedOn": src["checked"]}


class AIClause(BaseModel):
    section: str
    quote: str


class AIStep(BaseModel):
    label: str
    amount: float


class AIClaim(BaseModel):
    status: str  # covered / partial / not_covered
    summary: str
    covered: list[str]
    notCovered: list[str]
    documents: list[str]
    insurerPays: float
    draft: str
    sourceClauses: list[AIClause]
    calculation: list[AIStep]
    deadline: Optional[str]


# ---------------------------------------------------------------- small helpers

def pick(value, allowed, fallback):
    value = str(value or "").strip().lower().replace(" ", "_").replace("-", "_")
    return value if value in allowed else fallback


def money(x, fallback=0):
    try:
        return max(0, int(round(float(x))))
    except (TypeError, ValueError):
        return fallback


def seasonal_income(yearly: int, busy: list, slow: list) -> list:
    """Spread a yearly income over Nov..Oct: busy months weigh 1.5, slow 0.5, others 1.
    The 12 months always add up to the yearly amount."""
    busy = {str(m)[:3].title() for m in busy}
    slow = {str(m)[:3].title() for m in slow} - busy
    if busy and not slow:  # "busy May to Oct" means the other months are slow
        slow = set(MONTHS) - busy
    weights = [1.5 if m in busy else 0.5 if m in slow else 1.0 for m in MONTHS]
    total = sum(weights)
    return [round(yearly * w / total) for w in weights]


# ---------------------------------------------------------------- languages

def clean_language(lang) -> str:
    """'French', 'Français', 'fr' ... -> a safe language name for the prompt (default English)."""
    lang = re.sub(r"[^\w\s()-]", "", str(lang or "")).strip()
    lang = " ".join(lang.split()[:2])[:25]  # a language name, not instructions
    return lang or "English"


def language_rule(lang: str) -> str:
    """One prompt line so the user reads answers in their own language."""
    if lang.lower() in ("english", "en", "anglais"):
        return ""
    return (f"\nLANGUAGE: write every sentence meant for the user in {lang}. Keep numbers, dollar "
            "amounts, program names (EI, CPP, Canadian Dental Care Plan, WSIB) and exact quotes from "
            "documents unchanged.\n")


# ---------------------------------------------------------------- /profile

class ProfileIn(BaseModel):
    description: str
    language: Optional[str] = None  # e.g. "French", "Punjabi"; answers in that language


@app.post("/profile")
def profile(body: ProfileIn):
    """Any user's own description -> their Profile (web/lib/types.ts)."""
    prompt = (
        "A self-employed person in Canada described their business (in any language). "
        "Fill in their profile, writing the fields in English.\n"
        "Rules:\n"
        "- Use only what they said. Never invent numbers: use null when unknown.\n"
        "- equipment: every tool, machine or vehicle their income depends on. isOnlyOne is true "
        "unless they say they have a backup.\n"
        "- yearlyIncome: their yearly income if they gave one (convert monthly to yearly).\n"
        "- monthlyIncome: 12 amounts from November to October ONLY if they gave actual "
        "month-by-month numbers; otherwise an empty list.\n"
        "- busyMonths / slowMonths: three-letter month names (Jan, Feb, ...) they said are busy "
        "or slow. Expand ranges: 'May to October' = May, Jun, Jul, Aug, Sep, Oct. Empty if not said.\n"
        "- insurance: 'yes' if they have business insurance, 'no' if they don't (home or car "
        "insurance alone counts as no), 'not_sure' if unclear.\n"
        "- hasHealthPlan: true only if they say they have health or dental benefits.\n"
        "- eiRegistered: true only if they say they registered for EI.\n"
        "- lifeEvents: short words like 'baby', 'caregiving', 'surgery', 'moving' if mentioned.\n"
        "- writtenIn: the name in English of the language the description is written in "
        "(e.g. 'English', 'French', 'Urdu').\n\n"
        f"Description: {body.description}"
    )
    ai = ask(prompt, AIProfile)

    months = [money(v) for v in ai.get("monthlyIncome") or []]
    if len(months) != 12:
        months = seasonal_income(
            money(ai.get("yearlyIncome"), 48000),
            ai.get("busyMonths") or [],
            ai.get("slowMonths") or [],
        )

    equipment = [
        {
            "name": (e.get("name") or "Main tool").strip().capitalize(),
            "ageYears": money(e.get("ageYears"), 3),
            "repairs": money(e.get("repairs"), 0),
            "replacementCost": money(e.get("replacementCost"), 2000),
            "isOnlyOne": e.get("isOnlyOne") is not False,
        }
        for e in ai.get("equipment") or []
    ] or [{"name": "Main tool", "ageYears": 3, "repairs": 0, "replacementCost": 2000, "isOnlyOne": True}]

    return {
        "name": ai.get("name") or "You",
        "business": ai.get("business") or "Your business",
        "city": ai.get("city") or "Ontario",
        "description": body.description,
        "equipment": equipment,
        "monthlyIncome": months,
        "insurance": pick(ai.get("insurance"), {"yes", "no", "not_sure"}, "not_sure"),
        "hasHealthPlan": bool(ai.get("hasHealthPlan")),
        "eiRegistered": bool(ai.get("eiRegistered")),
        "lifeEvents": ai.get("lifeEvents") or [],
        # the user's pick wins; otherwise answer in the language they wrote in (auto-detect)
        "language": clean_language(
            body.language if (body.language or "").strip().lower() not in ("", "auto") else ai.get("writtenIn")
        ),  # sent back on /gaps and /claim
        # daysWorked and repairFundSaved are left out on purpose: the user didn't say them,
        # and the screens let them fill those in.
    }


# ---------------------------------------------------------------- /forecast
# The maths lives in Arwa's forecast.py (Person 3). We only add the pool's biggest gift.

def compute_forecast(p: dict) -> dict:
    with pool._lock:
        biggest_gift = pool.max_payout(pool._pool)
    return forecast_maths.compute_forecast(p, biggest_gift=biggest_gift)


@app.post("/forecast")
def forecast_route(p: dict):
    return compute_forecast(p)


# ---------------------------------------------------------------- /gaps

@app.post("/gaps")
def gaps(p: dict):
    """Profile -> what an employer would cover that this person is missing, and why."""
    numbers = compute_forecast(p)
    person = {k: v for k, v in p.items() if k != "description"}
    prompt = (
        "You help self-employed Canadians find what an employer would normally give them that "
        "they are missing. Use ONLY the RULES below; never invent programs, amounts or eligibility.\n"
        "Return 3 to 6 gaps, most urgent first. For each:\n"
        "- id: short kebab-case id (e.g. 'time-off', 'ei', 'insurance', 'health', 'equipment-oven')\n"
        "- title: short, plain words\n"
        "- severity: 'high', 'medium' or 'low'\n"
        "- why: 1-2 sentences that mention THIS person's own details and numbers. Only use facts "
        "that appear in PERSON or NUMBERS; never assume how many days they work or what they've saved\n"
        "- fixes: 2-3 concrete actions, cheapest or most urgent first; use the dollar amounts in "
        "NUMBERS where they fit; never tell them to buy a specific product\n"
        "- source: the rule you used, short (e.g. 'Ontario ESA: 4% vacation pay')\n"
        "- sourceId: the [source: ...] tag of the RULES section that rule comes from, exactly as "
        "written (one of: " + ", ".join(SOURCES) + ")\n"
        "Always include time off / sick income. Flag EI as high if they are not registered and "
        "have a life event coming. Flag equipment rated 'high' in NUMBERS. Flag insurance if it is "
        "'no' or 'not_sure', and health/dental if hasHealthPlan is false.\n\n"
        f"{language_rule(clean_language(p.get('language')))}"
        f"RULES:\n{RULES}\n\nPERSON:\n{json.dumps(person)}\n\nNUMBERS:\n{json.dumps(numbers)}"
    )
    result = ask(prompt, list[AIGap])
    rank = {"high": 0, "medium": 1, "low": 2}
    out = []
    for i, g in enumerate(result):
        out.append({
            "id": g.get("id") or f"gap-{i}",
            "title": g.get("title", ""),
            "severity": pick(g.get("severity"), {"high", "medium", "low"}, "medium"),
            "why": g.get("why", ""),
            "fixes": g.get("fixes") or [],
            "source": g.get("source") or None,
            **with_source(g.get("sourceId")),  # sourceName, sourceUrl, checkedOn
        })
    return sorted(out, key=lambda g: rank[g["severity"]])


# ---------------------------------------------------------------- /claim

@app.post("/claim")
async def claim(
    policy: UploadFile = File(...),
    profile: str = Form("{}"),
    item: str = Form("equipment"),
    repair_cost: str = Form("0"),
    language: str = Form(""),  # or taken from the profile
):
    """The user's own policy (PDF or photo) + what broke -> ClaimResult (web/lib/types.ts)."""
    from google.genai import types

    try:
        person = json.loads(profile)
    except json.JSONDecodeError:
        person = {}
    cost = money(repair_cost)
    data = await policy.read()
    if not data:
        raise HTTPException(400, "The policy file is empty")
    mime = policy.content_type or "application/pdf"
    if mime == "application/octet-stream":
        mime = "application/pdf"
    file_part = types.Part.from_bytes(data=data, mime_type=mime)

    equipment = next((e for e in person.get("equipment", [])
                      if str(e.get("name", "")).lower() == item.lower()), None)
    prompt = (
        "Read this insurance policy carefully. The policyholder says their "
        f"'{item}' broke down. Repair or replacement cost: ${cost:,}. "
        f"Equipment details: {json.dumps(equipment)}. "
        f"Policyholder: {person.get('name', 'the policyholder')}, "
        f"{person.get('business', '')}, {person.get('city', '')}.\n\n"
        "Fill in every field using ONLY what the policy says:\n"
        "- status: 'covered', 'partial' or 'not_covered'\n"
        "- summary: 1-3 plain sentences a non-expert understands\n"
        "- covered / notCovered: short items (include lost income if the policy excludes it)\n"
        "- documents: what the insurer needs for this claim\n"
        "- calculation: the steps from the cost to what the insurer pays, in order "
        "(cost, any age or depreciation rule, any limit, minus the deductible). Do the arithmetic carefully.\n"
        "- insurerPays: the final amount from calculation (0 if not covered)\n"
        "- sourceClauses: the EXACT sentences from the policy you relied on, with their section names\n"
        "- deadline: when the insurer must be notified, or null if the policy doesn't say\n"
        "- draft: a short, polite claim letter the policyholder can send, using the policy's own "
        "names and numbers; leave [date] and [phone/email] as placeholders. Format it as a real "
        "letter with line breaks (\\n) between parts, exactly in this layout:\n"
        "To: <insurer name>, Claims Department\\n"
        "Re: <coverage name> claim, Policy <policy number>\\n\\n"
        "<paragraph: what broke, when ([date]) and where, and the cost>\\n\\n"
        "<paragraph: which section of the policy applies and the payout they expect>\\n\\n"
        "Enclosed: <the documents, as one sentence>\\n\\n"
        "Please contact me at [phone/email] with any questions.\\n\\n"
        "Sincerely,\\n<policyholder name>\\n<business name>"
    )
    lang = clean_language(language or person.get("language"))
    if language_rule(lang):
        prompt += language_rule(lang) + (
            "The claim letter (draft) stays in English, since that's what the insurer reads; "
            "sourceClauses stay exactly as written in the policy.\n")
    ai = ask([prompt, file_part], AIClaim, file_bytes=data)

    insurer_pays = min(money(ai.get("insurerPays")), cost) if cost else money(ai.get("insurerPays"))
    clauses = [
        {"section": (c.get("section") or "").strip(),
         "quote": c["quote"].strip().lstrip("•·-*– ").strip()}  # drop bullet marks copied from the PDF
        for c in ai.get("sourceClauses") or [] if c.get("quote")
    ]
    draft = (ai.get("draft") or "").replace("\\n", "\n").strip()
    # "Enclosed: Enclosed are our ..." -> "Enclosed: our ..."
    draft = re.sub(r"Enclosed:\s*(Enclosed|Attached)\s+(are|is|please find)\s+", "Enclosed: ", draft, flags=re.I)
    first = clauses[0] if clauses else None
    return {
        "status": pick(ai.get("status"), {"covered", "partial", "not_covered"}, "partial"),
        "summary": ai.get("summary", ""),
        "covered": ai.get("covered") or [],
        "notCovered": ai.get("notCovered") or [],
        "documents": ai.get("documents") or [],
        "insurerPays": insurer_pays,
        "uncovered": max(0, cost - insurer_pays),
        "draft": draft,
        "source": f'{first["section"]}: "{first["quote"]}"' if first else None,
        "sourceClauses": clauses,
        "calculation": [
            {"label": s.get("label", ""), "amount": money(s.get("amount"))}
            for s in ai.get("calculation") or []
        ],
        "deadline": ai.get("deadline"),
    }


HOME_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>byob API</title>
<style>
  :root { --green: #2f5a45; --ink: #1d2420; --muted: #66706a; --line: #e4e8e5; }
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: #f7f8f7;
         font-family: system-ui, -apple-system, "Segoe UI", sans-serif; color: var(--ink); padding: 16px; }
  .card { background: #fff; border: 1px solid var(--line); border-radius: 20px; padding: 36px 32px;
          max-width: 460px; width: 100%; box-shadow: 0 8px 30px rgba(0,0,0,.05); }
  .logo { display: flex; align-items: center; gap: 10px; font-size: 26px; font-weight: 700; }
  .mark { width: 36px; height: 36px; border-radius: 10px; background: var(--green); color: #fff;
          display: grid; place-items: center; font-size: 18px; }
  .status { display: inline-flex; align-items: center; gap: 8px; margin: 18px 0 6px; font-size: 14px;
            color: var(--muted); }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: __DOT__; }
  p { line-height: 1.55; color: var(--ink); margin: 14px 0 22px; }
  .btns { display: flex; gap: 10px; flex-wrap: wrap; }
  a { text-decoration: none; padding: 11px 18px; border-radius: 12px; font-weight: 600; font-size: 15px; }
  .primary { background: var(--green); color: #fff; }
  .ghost { border: 1px solid var(--line); color: var(--ink); }
  small { display: block; margin-top: 26px; color: var(--muted); font-size: 13px; }
</style></head>
<body><main class="card">
  <div class="logo"><span class="mark">&#127793;</span>byob API</div>
  <div class="status"><span class="dot"></span>__STATUS__</div>
  <p>The AI behind BYOB (Bring Your Own Benefits): it reads any self-employed person's description
     and any insurance policy, and answers only from our rules, quoting its sources.</p>
  <div class="btns"><a class="primary" href="/docs">Try it (docs)</a><a class="ghost" href="/health">Status</a></div>
  <small>Informs, never sells. Not financial advice.</small>
</main></body></html>"""


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def home():
    """Friendly page for anyone who opens the bare server link."""
    import html
    key_set = bool(os.getenv("GEMINI_API_KEY"))
    status = f"Running · {html.escape(MODEL)}" if key_set else "Running · AI key missing"
    return (HOME_PAGE.replace("__STATUS__", status)
            .replace("__DOT__", "#2e9e5b" if key_set else "#d08a1f"))


@app.get("/health")
def health():
    return {"ok": True, "model": MODEL, "key_set": bool(os.getenv("GEMINI_API_KEY")), "own_keys": True}