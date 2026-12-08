/**
 * Composer shorthand, mirroring backend/app/chat_directives.py:
 *  - an ALL-CAPS first or last line such as "PLAN MAX" or "RUN AUTO" sets the message's mode and effort;
 *  - "/name" at the start of a line is a command or a skill;
 *  - "@plugin.id" after white space attaches a staged plugin's reference text.
 * The service is the authority; this module only previews and autocompletes.
 */

const MODE_WORDS = { PLAN: "plan", ASK: "ask", AUTO: "auto" };
const DIRECTIVE_WORDS = new Set([...Object.keys(MODE_WORDS), "RUN", "MAX"]);
const DIRECTIVE_LINE = /^(?:[A-Z][A-Z\s+\-/,·]*[A-Z]|[A-Z]+)$/;
const SEPARATORS = /[\s+\-/,·]+/;
export const MENTION_PATTERN = /(?:^|\s)@([a-z][a-z0-9-]*(?:\.[a-z][a-z0-9-]*)+)\b/;
const MODE_LABEL = { plan: "Plan", ask: "Ask first", auto: "Auto" };

/** The directive a line states, { error } for contradicting words, or null for ordinary text. */
export function parseDirectiveLine(line) {
  const stripped = String(line ?? "").trim();
  if (!stripped || stripped.length > 40 || !DIRECTIVE_LINE.test(stripped)) return null;
  const words = stripped.split(SEPARATORS).filter(Boolean);
  if (!words.length || words.some((word) => !DIRECTIVE_WORDS.has(word))) return null;
  const modes = new Set(words.filter((word) => word in MODE_WORDS).map((word) => MODE_WORDS[word]));
  if (words.includes("RUN")) {
    if (modes.has("plan")) return { error: "RUN and PLAN cannot be combined." };
    if (!modes.size) modes.add("ask");
  }
  if (modes.size > 1) return { error: "Choose one of PLAN, ASK or AUTO." };
  return { text: words.join(" "), mode: modes.size ? [...modes][0] : null, effort: words.includes("MAX") ? "max" : null };
}

/** The directive on the draft's first or last non-empty line, as the service will read it. */
export function draftDirective(text) {
  const lines = String(text ?? "").split(/\r\n|[\n\r]/).filter((line) => line.trim());
  if (!lines.length) return null;
  const candidates = lines.length === 1 ? [lines[0]] : [lines[0], lines[lines.length - 1]];
  for (const line of candidates) {
    const directive = parseDirectiveLine(line);
    if (directive) return directive;
  }
  return null;
}

/** A short human label for a directive chip, e.g. "PLAN MAX → Plan · max effort". */
export function directiveLabel(directive, composerMode) {
  if (!directive) return null;
  if (directive.error) return `Directive ignored: ${directive.error}`;
  const mode = MODE_LABEL[directive.mode || composerMode] || directive.mode || composerMode;
  return `${directive.text} → ${mode}${directive.effort === "max" ? " · max effort" : ""}`;
}

/**
 * The "/" or "@" token the caret is in, or null. "/" counts only at the start of a line (where the
 * service reads commands); "@" only at the start or after white space (so e-mail addresses are ignored).
 */
export function activeToken(text, caret) {
  const value = String(text ?? "");
  const end = Math.max(0, Math.min(caret ?? value.length, value.length));
  const lineStart = value.lastIndexOf("\n", end - 1) + 1;
  const before = value.slice(lineStart, end);
  const slash = /^(\s*)(\/[^\s]*)$/.exec(before);
  if (slash) return { trigger: "/", query: slash[2].slice(1).toLowerCase(), start: lineStart + slash[1].length, end };
  const at = /(^|\s)(@[a-z0-9.-]*)$/i.exec(before);
  if (at) return { trigger: "@", query: at[2].slice(1).toLowerCase(), start: end - at[2].length, end };
  return null;
}

/** Palette rows matching a token, commands and skills for "/", plugins for "@". */
export function suggestionsFor(palette, token, limit = 8) {
  if (!palette || !token) return [];
  const rows = token.trigger === "/"
    ? [
        ...(palette.commands || []).map((row) => ({ kind: "command", value: row.command, insert: row.usage?.includes("<") ? `${row.command} ` : row.command, detail: row.usage !== row.command ? row.usage : row.tool })),
        ...(palette.skills || []).map((row) => ({ kind: "skill", value: row.command, insert: row.command, detail: row.description })),
      ]
    : (palette.plugins || []).map((row) => ({ kind: "plugin", value: row.mention, insert: `${row.mention} `, detail: row.description || row.name }));
  const query = token.query;
  const starts = rows.filter((row) => row.value.slice(1).toLowerCase().startsWith(query));
  const contains = rows.filter((row) => !starts.includes(row) && row.value.slice(1).toLowerCase().includes(query));
  return [...starts, ...contains].slice(0, limit);
}

/** Replace the active token with a suggestion; returns the new text and caret. */
export function applySuggestion(text, token, suggestion) {
  const value = String(text ?? "");
  const insert = suggestion.insert ?? suggestion.value;
  const next = value.slice(0, token.start) + insert + value.slice(token.end);
  return { text: next, caret: token.start + insert.length };
}

/** True when any line would be read as shorthand by the service (used to refuse model-suggested relays). */
export function linesCarryShorthand(lines) {
  return lines.some((line) => line.trimStart().startsWith("/") || parseDirectiveLine(line) !== null || MENTION_PATTERN.test(line));
}
