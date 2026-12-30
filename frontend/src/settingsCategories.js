// The Settings page's categories, in rail order. `settings` names what each one holds, in the words shown on the page:
// search matches those names, and frontend/tests/settingsCategories.test.mjs checks each is really in its category.
// `keywords` are other words people use for the same things.
export const SETTINGS_CATEGORIES = Object.freeze([
  { id: "models", label: "Models", settings: ["Default model for new chats", "Models on this device", "Other applications on this computer"], keywords: "local remote server claude engine download api key address port" },
  { id: "connectors", label: "Connectors", settings: ["Connectors"], keywords: "mcp server tools plugins" },
  { id: "voice", label: "Voice input", settings: ["Voice input"], keywords: "microphone speech dictation transcription" },
  { id: "notifications", label: "Notifications", settings: ["Notifications"], keywords: "alerts background browser" },
  { id: "retrieval", label: "Retrieval", settings: ["Strategy"], keywords: "sources search hybrid bm25 semantic lexical vector persistent" },
  { id: "companion", label: "Mucarito", settings: ["Show Mucarito"], keywords: "owl companion hide" },
  { id: "access", label: "Access and offline", settings: ["Local access token", "What works offline"], keywords: "security privacy password network capabilities" },
]);

const fold = (text) => String(text || "").toLocaleLowerCase().normalize("NFD").replace(/\p{Diacritic}/gu, "");

/** The categories where every word of the query appears, in rail order; all of them for an empty query. */
export function searchSettings(query) {
  const words = fold(query).split(/\s+/).filter(Boolean);
  return SETTINGS_CATEGORIES.filter((row) => {
    const text = fold([row.label, ...row.settings, row.keywords].join(" "));
    return words.every((word) => text.includes(word));
  });
}
