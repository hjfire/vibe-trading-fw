import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { NAVIGATION_ITEMS } from "@/components/layout/navigation";
import { SUPPORTED_LANGUAGES } from "@/i18n";

/**
 * Completeness guard for sidebar copy (local custom, upstream sync round).
 *
 * The sidebar label, its tooltip, and the expandable "How to use …" block under
 * PageHelp are three separate locale lookups keyed by the same navigation item
 * id. A missing key renders as the literal dotted path in every language — a
 * visible defect no behavioural test of a page would notice. Upstream owns the
 * item list (components/layout/navigation.ts) and eleven locale files; the five
 * fork entries live in i18n/fork/, so the pair can drift on either side.
 *
 * The expected key set is derived from NAVIGATION_ITEMS rather than written
 * out, so adding an entry without its copy fails here.
 */

const localesDir = resolve(__dirname, "../i18n/locales");
const overlayDir = resolve(__dirname, "../i18n/fork");

function readJson(path: string): Record<string, any> {
  return JSON.parse(readFileSync(path, "utf-8"));
}

// Mirrors i18next's addResourceBundle(code, "translation", fork, true, true):
// recurse while both sides are branch objects, overlay wins at leaves, keys on
// only one side survive. Reading a single file would call a missing overlay green.
function deepMerge(base: Record<string, any>, overlay: Record<string, any>): Record<string, any> {
  const out: Record<string, any> = { ...base };
  for (const [key, value] of Object.entries(overlay)) {
    const existing = out[key];
    const bothBranches =
      value !== null && typeof value === "object" && !Array.isArray(value) &&
      existing !== null && typeof existing === "object" && !Array.isArray(existing);
    out[key] = bothBranches ? deepMerge(existing, value) : value;
  }
  return out;
}

function readLocale(code: string): Record<string, any> {
  return deepMerge(
    readJson(resolve(localesDir, `${code}.json`)),
    readJson(resolve(overlayDir, `${code}.json`)),
  );
}

const navItems = NAVIGATION_ITEMS;
// The desk entry predates the flat item list and takes its copy from the
// desk namespace; every other entry uses the layout/navigation namespaces.
function copyPath(id: string, family: "label" | "description" | "instruction"): string[] {
  if (family === "label") return id === "desk" ? ["desk", "title"] : ["layout", id];
  if (family === "description") return id === "desk" ? ["desk", "description"] : ["navigation", "descriptions", id];
  return id === "desk" ? ["desk", "choose"] : ["navigation", "instructions", id];
}
function copyAt(locale: Record<string, any>, path: string[]): unknown {
  let value: any = locale;
  for (const key of path) value = value?.[key];
  return value;
}
function pathLabel(path: string[]): string {
  return path.length === 2 ? path.join(".") : `${path[0]}.${path[1]}.${path[2]}`;
}
const codes = SUPPORTED_LANGUAGES.map((language) => language.code);

describe("the locale registry and the locale files agree", () => {
  it("has a parseable locale file per supported language", () => {
    // i18n/index.ts imports ./locales/<code>.json, so a code without a file
    // only fails when that language is selected — long after the merge that
    // dropped it. The reverse direction is not asserted: upstream also keeps a
    // stray tsconfig.json in this directory.
    for (const code of codes) {
      expect(() => readLocale(code), `${code}.json`).not.toThrow();
    }
  });
});

describe.each(codes)("sidebar copy for %s", (code) => {
  const locale = readLocale(code);

  it("labels every navigation entry", () => {
    for (const { id } of navItems) {
      const path = copyPath(id, "label");
      const label = copyAt(locale, path);
      expect(label, pathLabel(path)).toBeTypeOf("string");
      expect(label, pathLabel(path)).not.toHaveLength(0);
    }
  });

  it("tooltips every navigation entry", () => {
    for (const { id } of navItems) {
      // The compact sidebar renders these as the link title, and the expanded
      // one as the line under the label, so they are not optional.
      const path = copyPath(id, "description");
      expect(copyAt(locale, path), pathLabel(path)).not.toHaveLength(0);
    }
  });

  it("explains every page that has a help block", () => {
    for (const { id } of navItems) {
      // PageHelp returns early for the agent entry, so only the others need
      // the long instruction paragraph.
      if (id === "agent") continue;
      const path = copyPath(id, "instruction");
      expect(copyAt(locale, path), pathLabel(path)).not.toHaveLength(0);
    }
  });

  it("interpolates the feature name into the help heading", () => {
    // t("navigation.howTo", { feature }) — without the placeholder every help
    // block claims to explain nothing.
    expect(locale.navigation?.howTo).toContain("{{feature}}");
  });

  it("never ships a key path as its own value", () => {
    const flat = [
      ...navItems.map(({ id }) => {
        const path = copyPath(id, "label");
        return [pathLabel(path), copyAt(locale, path)] as [string, unknown];
      }),
      ...navItems.map(({ id }) => {
        const path = copyPath(id, "description");
        return [pathLabel(path), copyAt(locale, path)] as [string, unknown];
      }),
    ];
    for (const [keyPath, value] of flat) {
      if (typeof value !== "string") continue;
      expect(value, keyPath).not.toBe(keyPath);
    }
  });
});
