import type { AgentTool } from "@/api/types";

export type Lang = "en" | "ar";

export function detectLang(text: string): Lang {
  return /[\u0600-\u06ff]/.test(text) ? "ar" : "en";
}

export const TOOL_ACTIVITY: Record<AgentTool, Record<Lang, string>> = {
  summary: { en: "Reviewing confirmed spending", ar: "مراجعة المصروف المؤكد" },
  compare: { en: "Comparing with the previous period", ar: "مقارنة مع الفترة السابقة" },
  budget: { en: "Checking remaining budget capacity", ar: "فحص المتبقي من الميزانية" },
  provider: { en: "Reviewing spending by provider", ar: "مراجعة المصروف حسب المزوّد" },
  model: { en: "Investigating model-level costs", ar: "تحليل التكلفة حسب الموديل" },
  customer: { en: "Reviewing spending by customer", ar: "مراجعة المصروف حسب العميل" },
  project: { en: "Reviewing spending by project", ar: "مراجعة المصروف حسب المشروع" },
  retry: { en: "Checking retry-related charges", ar: "فحص تكلفة إعادة المحاولات" },
  dimension: { en: "Reviewing billable usage dimensions", ar: "مراجعة أبعاد الاستخدام المفوترة" },
  uncertain: { en: "Checking uncertain exposure", ar: "فحص التكاليف غير المؤكدة" },
  forecast: { en: "Projecting budget runway", ar: "تقدير المدة المتبقية للميزانية" },
  simulate: { en: "Simulating a volume change", ar: "محاكاة تغيّر حجم الاستخدام" },
  invoice: { en: "Reviewing provider billing imports", ar: "مراجعة فواتير المزوّدين" },
  threshold: { en: "Preparing an alert threshold recommendation", ar: "تحضير توصية لحد التنبيه" },
  budget_change: { en: "Preparing a budget recommendation", ar: "تحضير توصية للميزانية" },
  notifications: { en: "Reviewing notification diagnostics", ar: "مراجعة تشخيص الإشعارات" },
  reconciliation: { en: "Reviewing provider reconciliation runs", ar: "مراجعة تسويات المزوّد" },
  estimates: { en: "Reviewing client estimate evidence", ar: "مراجعة تقديرات العميل" },
};

export const SUGGESTIONS: { text: string; lang: Lang }[] = [
  { text: "Why did our AI spending increase yesterday?", lang: "en" },
  { text: "Which customer costs us the most this month?", lang: "en" },
  { text: "How much budget is left for AI Tutor?", lang: "en" },
  { text: "Show me the cost of each model over the last week.", lang: "en" },
  { text: "قديش صرفنا اليوم؟", lang: "ar" },
  { text: "ليش ارتفعت الفاتورة مبارح؟", lang: "ar" },
  { text: "مين أكثر مستخدم بكلفنا؟", lang: "ar" },
  { text: "قديش ضايل من ميزانية المشروع؟", lang: "ar" },
  { text: "شو بصير لو خفضنا الميزانية 20%؟", lang: "ar" },
  { text: "ورجيني تكلفة كل موديل خلال آخر أسبوع.", lang: "ar" },
];

export const T = {
  en: {
    placeholder: "Ask about spending, budgets, models or customers…",
    stop: "Stop",
    retry: "Retry",
    failed: "The investigation could not be completed.",
    cancelled: "Stopped.",
    causality: "Attribution shows where cost was recorded, not a verified root cause.",
    evidence: "Evidence",
    period: "Period",
    previous: "Previous period",
    current: "This period",
    change: "Change",
    requests: "Requests",
    denied: "Denied",
    uncertain: "Uncertain exposure",
    provisional: "Provisional",
    confirmed: "Confirmed spend",
    remaining: "Remaining budget",
    share: "Share",
    openAnalytics: "Open in Analytics",
    viewRequests: "View requests",
    prepare: "Prepare a proposal",
    noData: "No recorded spend matched this question and period.",
  },
  ar: {
    placeholder: "اسأل عن المصروف أو الميزانيات أو الموديلات أو العملاء…",
    stop: "إيقاف",
    retry: "إعادة المحاولة",
    failed: "ما قدرنا نكمّل التحليل.",
    cancelled: "تم الإيقاف.",
    causality: "التوزيع بيوضح وين انسجلت التكلفة، مش سبب جذري مؤكد.",
    evidence: "الأدلة",
    period: "الفترة",
    previous: "الفترة السابقة",
    current: "هالفترة",
    change: "التغيّر",
    requests: "الطلبات",
    denied: "مرفوضة",
    uncertain: "تكلفة غير مؤكدة",
    provisional: "مؤقتة",
    confirmed: "المصروف المؤكد",
    remaining: "المتبقي من الميزانية",
    share: "النسبة",
    openAnalytics: "افتح بالتحليلات",
    viewRequests: "اعرض الطلبات",
    prepare: "حضّر اقتراح",
    noData: "ما في مصروف مسجّل بيطابق السؤال والفترة.",
  },
} as const;
