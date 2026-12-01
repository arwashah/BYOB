// Saved answers for the three example users (Maya, Dev, Priya), so trying an
// example never waits on Gemini or a sleeping server. They're real answers,
// captured once from the live API (see demoData.json).
//
// Only used while the profile is still exactly the example: if someone edits the
// equipment, income, insurance or language, it's their own profile and goes to the API.

import type { ClaimResult, Forecast, Gap, Profile } from "./types";
import { EXAMPLES } from "./examples";
import data from "./demoData.json";

type DemoKey = keyof typeof EXAMPLES;
interface DemoAnswers {
  gaps: Gap[];
  forecast: Forecast;
  claims: Record<string, ClaimResult>;
}
const DEMO = data as unknown as Record<string, DemoAnswers>;

// The fields the AI and the maths actually read.
const COMPARED = ["equipment", "monthlyIncome", "insurance", "hasHealthPlan", "eiRegistered", "lifeEvents", "repairFundSaved"] as const;

export function demoKeyFor(profile: Profile): DemoKey | null {
  const key = profile.example as DemoKey | undefined;
  const ex = key ? EXAMPLES[key] : undefined;
  if (!key || !ex || !DEMO[key]) return null;
  if (profile.language && profile.language !== "English") return null;
  const same = COMPARED.every((f) => JSON.stringify(profile[f] ?? null) === JSON.stringify(ex[f] ?? null));
  return same ? key : null;
}

export const demoGaps = (p: Profile) => {
  const k = demoKeyFor(p);
  return k ? structuredClone(DEMO[k].gaps) : null;
};

export const demoForecast = (p: Profile) => {
  const k = demoKeyFor(p);
  return k ? structuredClone(DEMO[k].forecast) : null;
};

// ---- the sample policy (web/public/demo/sample_policy.pdf) ----
export const SAMPLE_POLICY_URL = "/demo/sample_policy.pdf";
const sampleFiles = new WeakSet<File>();

export async function loadSamplePolicy(): Promise<File> {
  const blob = await (await fetch(SAMPLE_POLICY_URL)).blob();
  const file = new File([blob], "Sample bakery policy.pdf", { type: "application/pdf" });
  sampleFiles.add(file);
  return file;
}

// A saved claim answer only for: an example profile + the sample policy + the
// example's own repair estimate. Anything else is read by the AI for real.
export function demoClaim(p: Profile, item: string, repairCost: number, policy: File): ClaimResult | null {
  const k = demoKeyFor(p);
  if (!k || !sampleFiles.has(policy)) return null;
  const equipment = EXAMPLES[k].equipment.find((e) => e.name === item);
  const saved = DEMO[k].claims[item];
  if (!equipment || !saved || equipment.replacementCost !== repairCost) return null;
  return structuredClone(saved);
}

// ---- a short, believable wait the first time each answer is shown ----
// Instant answers feel fake; a ~3 second "thinking" pause the first time
// (per browser tab) shows the loading steps, then repeats are instant.
const SEEN_KEY = "byob-demo-seen";

export async function demoPause(name: string, ms: number) {
  let seen: string[] = [];
  try {
    seen = JSON.parse(sessionStorage.getItem(SEEN_KEY) ?? "[]");
  } catch {}
  if (seen.includes(name)) return;
  await new Promise((r) => setTimeout(r, ms * (0.85 + Math.random() * 0.3)));
  try {
    sessionStorage.setItem(SEEN_KEY, JSON.stringify([...seen, name]));
  } catch {}
}
