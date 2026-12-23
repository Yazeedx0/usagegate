const NAMES: Record<string, string> = { openai: "OpenAI", anthropic: "Anthropic", google: "Google", gemini: "Gemini" };

/** Display name of a provider id. Unknown ids are shown exactly as recorded. */
export function providerName(id: string): string {
  return NAMES[id.toLowerCase()] ?? id;
}
