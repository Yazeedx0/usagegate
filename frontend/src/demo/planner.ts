// Demo stand-in for the server's metered planner: maps a question to the same bounded tool
// plan schema (`Plan` in backend/agent.py). It never produces numbers; tools do.

import type { AgentTool } from "@/api/types";

export interface DemoPlan {
  language: "ar" | "en";
  steps: { tool: AgentTool; percent: number }[];
}

const has = (text: string, words: string[]) => words.some((w) => text.includes(w));

export function planFor(question: string): DemoPlan {
  const text = question.toLowerCase();
  const language = /[\u0600-\u06ff]/.test(question) ? "ar" : "en";
  const step = (tool: AgentTool, percent = 100) => ({ tool, percent });
  const percentMatch = /(\d{1,3})\s*%/.exec(question);
  const pct = percentMatch ? Number(percentMatch[1]) : 20;

  if (has(text, ["why", "increase", "spike", "jump", "ليش", "ارتفع", "زاد", "زيادة"])) {
    return { language, steps: [step("compare"), step("model"), step("project"), step("customer"), step("retry"), step("budget_change")] };
  }
  if (has(text, ["what if", "reduce", "cut", "simulate", "خفض", "شو بصير", "لو "])) {
    const down = has(text, ["reduce", "cut", "خفض", "نقص"]);
    return { language, steps: [step("budget"), step("simulate", down ? 100 - pct : 100 + pct), step("forecast")] };
  }
  if (has(text, ["remaining", "left", "budget", "ضايل", "باقي", "ميزانية"])) {
    return { language, steps: [step("budget"), step("forecast")] };
  }
  if (has(text, ["who", "customer", "user", "most", "مين", "مستخدم", "عميل", "أكثر"])) {
    return { language, steps: [step("customer"), step("project")] };
  }
  if (has(text, ["model", "موديل", "نموذج"])) {
    return { language, steps: [step("model"), step("provider")] };
  }
  if (has(text, ["retry", "retries", "إعادة"])) {
    return { language, steps: [step("retry"), step("model")] };
  }
  if (has(text, ["uncertain", "مؤكد", "معلق"])) {
    return { language, steps: [step("uncertain")] };
  }
  return { language, steps: [step("summary"), step("project")] };
}
