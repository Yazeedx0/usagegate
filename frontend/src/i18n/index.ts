import { createElement, Fragment, type ReactNode } from "react";
import { useUi, type LanguagePref } from "@/state/ui";
import { AR } from "./ar";

/**
 * Interface text is looked up by its English wording. English is the source language, so a string
 * without an Arabic entry shows in English instead of breaking the page. `scripts` in i18n.test.ts
 * checks that every literal passed to `t()` has an entry and that placeholders survive.
 *
 * Amounts, identifiers and times are never translated: they keep Latin digits and are isolated from
 * the surrounding right-to-left text by the `.num` class.
 */
export function translate(language: LanguagePref, text: string, vars?: Record<string, string | number>): string {
  const base = language === "ar" ? (AR[text] ?? text) : text;
  if (!vars) return base;
  return base.replace(/\{(\w+)\}/g, (whole, key: string) => (key in vars ? String(vars[key]) : whole));
}

/** Hook form for components. Re-renders when the language changes. */
export function useT(): (text: string, vars?: Record<string, string | number>) => string {
  const language = useUi((s) => s.language);
  return (text, vars) => translate(language, text, vars);
}

/** Translates a child when it is a plain string and leaves rich content untouched. */
export function Tx({ children }: { children: ReactNode }): ReactNode {
  const language = useUi((s) => s.language);
  return typeof children === "string" ? translate(language, children) : createElement(Fragment, null, children);
}

/** For props that must stay strings (aria-label, placeholder). */
export function useTx(): (value: string | undefined) => string | undefined {
  const language = useUi((s) => s.language);
  return (value) => (value === undefined ? undefined : translate(language, value));
}
