// One place where the screens talk to the FastAPI server.
//
// Set NEXT_PUBLIC_API_URL=http://localhost:8000 in web/.env.local and restart
// `npm run dev`. If the server is missing or unreachable, calls fall back to the
// stand-in answers in fake.ts so the demo never shows a blank page, and
// useOffline() turns true so the screens can say so.

import { useSyncExternalStore } from "react";
import type {
  ClaimPlan,
  ClaimPlanInput,
  ClaimResult,
  Forecast,
  Gap,
  Nudge,
  Pool,
  PoolRequestInput,
  PoolRequestResult,
  PoolWhatIf,
  Profile,
} from "./types";
import {
  fakeClaimPlan,
  fakeForecast,
  fakeGaps,
  fakeNudge,
  fakePool,
  fakePoolRequest,
  fakeProfile,
  fakeWhatIf,
} from "./fake";
import {
  toClaimPlan,
  toNudge,
  toPool,
  toPoolRequest,
  toWhatIf,
  type RawClaimPlan,
  type RawNudge,
  type RawPool,
  type RawPoolRequest,
  type RawWhatIf,
} from "./adapters";
import { demoClaim, demoForecast, demoGaps, demoPause } from "./demo";
import { aiKeyHeaders } from "./aiKey";

// The live AI server. Used when NEXT_PUBLIC_API_URL is missing, and on the
// live site when it points at localhost (which only exists on a laptop).
const RENDER_API = "https://byob-api-b9cn.onrender.com";
const isLocal = (s: string) => /localhost|127\.0\.0\.1/.test(s);

function pickApiUrl(): string {
  // Trailing slashes removed so paths never become "//profile".
  const set = (process.env.NEXT_PUBLIC_API_URL || RENDER_API).trim().replace(/\/+$/, "");
  if (typeof window !== "undefined" && isLocal(set) && !isLocal(window.location.hostname)) return RENDER_API;
  return set;
}

const API_URL = pickApiUrl();

// The free server sleeps after a quiet spell and takes ~50s to wake. Knock once
// as soon as the site opens, so it's awake by the time anyone needs it.
if (typeof window !== "undefined" && API_URL) {
  fetch(`${API_URL}/health`, { cache: "no-store" }).catch(() => {});
}

// ---- stand-in flag: true while any endpoint on this screen answered with fake data ----
// Tracked per endpoint, so a later call that works can't hide one that didn't.
const standIn = new Set<string>();
let offline = false;
const listeners = new Set<() => void>();
function mark(path: string, usedFake: boolean) {
  const key = path.split("?")[0];
  if (usedFake) standIn.add(key);
  else standIn.delete(key);
  const next = standIn.size > 0;
  if (offline === next) return;
  offline = next;
  listeners.forEach((l) => l());
}
// Called on every page change: the new screen starts with a clean slate.
// True if this endpoint's last answer was stand-in data (so it shouldn't be saved as the user's own).
export const usedStandIn = (path: string) => standIn.has(path.split("?")[0]);

export function clearOffline() {
  standIn.clear();
  if (!offline) return;
  offline = false;
  listeners.forEach((l) => l());
}
const subscribe = (l: () => void) => {
  listeners.add(l);
  return () => listeners.delete(l);
};
export const useOffline = () => useSyncExternalStore(subscribe, () => offline, () => false);

const isAbort = (err: unknown) => err instanceof DOMException && err.name === "AbortError";

// Aborted calls reject with AbortError so callers can ignore stale answers.
async function call<R, T>(path: string, init: RequestInit, map: (raw: R) => T, fallback: () => T): Promise<T> {
  if (!API_URL) {
    mark(path, true);
    return fallback();
  }
  try {
    const res = await fetch(`${API_URL}${path}`, init);
    if (!res.ok) throw new Error(`${path} returned ${res.status}`);
    const out = map((await res.json()) as R);
    mark(path, false);
    return out;
  } catch (err) {
    if (isAbort(err)) throw err;
    console.warn(`API ${path} failed, using stand-in data:`, err);
    mark(path, true);
    return fallback();
  }
}

const same = <T,>(raw: T) => raw;

const post = (body: unknown, signal?: AbortSignal): RequestInit => ({
  method: "POST",
  headers: { "Content-Type": "application/json", ...aiKeyHeaders() },
  body: JSON.stringify(body),
  signal,
});

export const api = {
  profile: (description: string, language = "English") =>
    call<Profile, Profile>("/profile", post({ description, language }), same, () => fakeProfile(description)),

  // Example users get saved answers (lib/demo.ts): no Gemini call, no waiting on the server.
  gaps: async (profile: Profile) => {
    const saved = demoGaps(profile);
    if (saved) {
      await demoPause(`gaps:${profile.example}`, 3200);
      mark("/gaps", false);
      return saved;
    }
    return call<Gap[], Gap[]>("/gaps", post(profile), same, () => fakeGaps(profile));
  },

  forecast: async (profile: Profile) => {
    const saved = demoForecast(profile);
    if (saved) {
      await demoPause(`forecast:${profile.example}`, 900);
      mark("/forecast", false);
      return saved;
    }
    return call<Forecast, Forecast>("/forecast", post(profile), same, () => fakeForecast(profile));
  },

  // No stand-in here: a made-up payout would be a wrong money number. If the
  // policy can't be read, this throws and the Claim page asks the user to retry.
  claim: async (profile: Profile, item: string, repairCost: number, policy: File): Promise<ClaimResult> => {
    const saved = demoClaim(profile, item, repairCost, policy);
    if (saved) {
      await demoPause(`claim:${profile.example}:${item}`, 4200);
      return saved;
    }
    if (!API_URL) throw new Error("No server configured (NEXT_PUBLIC_API_URL)");
    const form = new FormData();
    form.append("policy", policy);
    form.append("profile", JSON.stringify(profile));
    form.append("item", item);
    form.append("repair_cost", String(repairCost));
    form.append("language", profile.language ?? "English");
    const res = await fetch(`${API_URL}/claim`, { method: "POST", body: form, headers: aiKeyHeaders() });
    if (!res.ok) throw new Error(`/claim returned ${res.status}`);
    return (await res.json()) as ClaimResult;
  },

  claimPlan: (input: ClaimPlanInput, signal?: AbortSignal) =>
    call<RawClaimPlan, ClaimPlan>(
      "/claim/plan",
      post(
        {
          has_insurance: input.insurance,
          repair_cost: input.repairCost,
          insurer_pays: input.insurerPays,
          fund_balance: input.fundBalance,
          equipment: input.equipment,
          weekly_expenses: input.weeklyExpenses,
        },
        signal,
      ),
      toClaimPlan,
      () => fakeClaimPlan(input),
    ),

  pool: () => call<RawPool, Pool>("/pool", { method: "GET" }, toPool, fakePool),

  poolRequest: (input: PoolRequestInput) =>
    call<RawPoolRequest, PoolRequestResult>(
      "/pool/request",
      post({
        amount: input.amount,
        months_in_group: input.monthsInGroup,
        uncovered_gap: input.uncoveredGap,
        name: input.name,
        trade: input.trade,
        reason: input.reason,
      }),
      toPoolRequest,
      () => fakePoolRequest(input.amount, input.monthsInGroup),
    ),

  poolWhatIf: (claims: number, signal?: AbortSignal) =>
    call<RawWhatIf, PoolWhatIf>(`/pool/whatif?claims=${claims}`, { method: "GET", signal }, toWhatIf, () =>
      fakeWhatIf(claims),
    ),

  poolReset: () => call<RawPool, Pool>("/pool/reset", { method: "POST" }, toPool, fakePool),

  nudge: (daysWorked: number[], fundWeeksCovered: number, name?: string, signal?: AbortSignal) =>
    call<RawNudge, Nudge>(
      "/nudge",
      post(
        {
          name,
          fund_weeks_covered: fundWeeksCovered,
          work_log: daysWorked.map((d) => ({ days_worked: d })),
        },
        signal,
      ),
      toNudge,
      () => fakeNudge(daysWorked, fundWeeksCovered, name),
    ),
};