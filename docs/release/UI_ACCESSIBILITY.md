# GUI interaction and accessibility declaration

This page records the keyboard and accessibility behaviour the release
declares for TGT-036, and the rendered evidence behind it. The checks are
concrete, not subjective. They are exercised by `qa/rendered/rendered_qa.mjs`
at 1440×900 and 390×844.

| Behaviour | How it is verified |
|---|---|
| **Send from the keyboard.** With a hardware keyboard, Enter sends and Shift+Enter inserts a new line. On a touch screen, whose keyboard has no Shift+Enter, Return inserts a new line and the Send button (or Ctrl/Cmd+Enter) sends. An IME composition never submits. | The rendered checks "Shift+Enter keeps composing", "with a hardware keyboard Return sends (M4)", "on a touch keyboard Return adds a line and sends nothing (M4)" and "Ctrl+Enter still sends from a touch device (M4)". IME behaviour is verified in code only (`isComposing`, keyCode 229). |
| **No empty send.** Send stays disabled while the message is empty. | The rendered check "empty send is disabled". |
| **Sheets behave as modal dialogs.** Tool activity, Evidence, Rename, Delete, and the confirmations for removing a source, deleting a memory and revoking folder access use `role="dialog"` and `aria-modal`. Focus is trapped inside and starts on the field or the safe choice (Keep it). It is not reset while the app re-renders. Escape closes the sheet and focus returns to the control that opened it. | The rendered checks "Escape closes the sheet and returns focus", "Rename takes keystroke-by-keystroke typing and keeps focus (M1)", "focus inside an open sheet is not reset in the background (M1)" and the three "asks first" checks (M5). |
| **Mucarito Agent sections are tabs.** The six sections use `role="tablist"`, `tab` and `tabpanel`. Left and Right move between tabs and select them, Home and End jump to the first and last, only the selected tab is in the tab order, and the panel is named by its tab. The sidebar entry's count has a text alternative ("2 items need you"). | The rendered checks "agent tabs work from the keyboard", "the tab panel is named by its tab", "the agent entry shows how many items need the person, with a text alternative" and the axe scans of the agent overview, tasks, approvals and projects. |
| **Settings categories are a labelled navigation.** One category shows at a time; each is a button in "Settings categories", the open one carries `aria-current`, and each pane is a region with the same name. A search that finds nothing says so in a status region. Focus stays on the button used. | The rendered settings checks in the base scenario, with an axe scan of every category at both widths, and `frontend/tests/settingsCategories.test.mjs`. |
| **Skip link.** A "Skip to content" link is the first focusable element. | Source (`App.jsx`) and axe scans. |
| **Visible focus.** Focus shows a 3px `:focus-visible` outline in both light and dark themes. | `styles.css`. |
| **Live announcements.** A `role="status"` `aria-live="polite"` region announces sent, queued, approval-needed, question and completion states. | `App.jsx`, `ChatView.jsx`. |
| **Labelled controls.** Every control has an accessible name. The rendered QA drives the UI through roles and labels only. | axe (WCAG 2.0/2.1 A and AA): zero violations across the empty, answer, sources and settings views at both widths. |
| **Reduced motion.** Animations are disabled when the user asks for reduced motion. Mucarito then moves with one 240 ms straight glide: no arc, no wing beats. The large owl on Home and the small one do not fly into each other; the page changes and the owl is in its place. | The `prefers-reduced-motion` rule in `styles.css`, and the rendered check "with reduced motion the owl makes a short straight glide". |
| **Mucarito (the companion).** One owl button, named "Mucarito", after the page content in the tab order. Enter or Space greets, D dances, H sleeps, the arrow keys move it, Home returns it to its perch and Shift+F10 opens its menu. At rest it covers no control; in flight it takes no pointer events. "Hide companion" is undone with Settings, "Show Mucarito". | The rendered `companion` checks "the owl covers no control", "a click on the owl still greets", "Hide companion hides the owl" and "Settings … shows the owl on its perch again". The single-key and arrow controls are the original companion's and have no rendered check here. |
| **Home.** The Múcaro AI brand in the sidebar and in the top bar is a button named "Múcaro AI, Home". Opening Home moves focus to its title. | The rendered check "the brand opens Home and moves focus to its title", and an axe scan of Home at both widths. |
| **Colour scheme.** Light and dark themes follow the system preference. | The `prefers-color-scheme` tokens in `styles.css`. |
| **Phone widths.** Navigation opens off-canvas. Top and bottom safe-area insets are honoured; left and right insets are not yet, which matters in landscape on a notched iPhone (finding M9 in `docs/UX_SETUP_IOS_AUDIT.md`). Sheets open from the bottom. The page never overflows horizontally. | The rendered checks "no horizontal page overflow" and "iphone-12-nav-open". |

## Not yet verified

These items remain PROVISIONAL.

- **VoiceOver.** Behaviour with VoiceOver and native WKWebView rendering inside
  the packaged macOS app needs a macOS runner or device (see M7). The QA
  renders in Chromium.
- **iOS keyboard.** Keyboard avoidance with the iOS software keyboard cannot be
  exercised in Chromium emulation.
- **Phone access.** Signing in from a physical iPhone over a real network is not
  observed (see `docs/PHONE_ACCESS.md`, "What is verified").
