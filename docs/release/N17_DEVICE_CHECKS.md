# N17 device checks

Three N17 rows stay PROVISIONAL because automated QA cannot reach them: they need a Mac running
VoiceOver, or a physical iPhone on a real network. Each row closes only with a record of the
checks below. For each check, write down: date, device and OS version, Mucaro commit, and pass or
fail with a note. Add screenshots where a step says so. Do not mark a row PASS if any check in it
failed.

Start Mucaro from a terminal at a known commit: `git rev-parse HEAD` gives the commit to record.

## TGT-036: VoiceOver in the macOS app

Device: a Mac running the packaged `Mucaro AI.app` (WKWebView), with VoiceOver on (Cmd+F5).

1. Launch the app. Expected: VoiceOver reads the window title, then the message field named
   "Message Mucaro".
2. Type a question and press Return. Expected: the answer is announced when it completes, and the
   status line announces each change of state without moving focus.
3. Move with VO+Right through the answer. Expected: each citation is reached and read as a button
   that opens its evidence. Open one with VO+Space. Expected: focus moves into the Evidence sheet,
   and its title is read.
4. Press Escape. Expected: the sheet closes, and focus returns to the citation that opened it.
5. Reach the message actions. Expected: Copy, Edit, Read aloud, Save and Share are each read by name.
6. Open the navigation and choose Settings. Expected: the heading "Settings" is read, and each
   control has a name.
7. Ask a question that needs a tool. Expected: the permission card is reached, its tool and
   arguments are read, and Allow and Deny are buttons.

Record: a VoiceOver caption-panel screenshot for steps 1, 3 and 7.

## MOB-F01: on-screen keyboard on an iPhone

Device: an iPhone in Safari, connected through phone access (see SD-012, step 1).

1. Tap the message field. Expected: the keyboard opens, and the field and Send button stay visible
   above it. The page does not zoom.
2. Type three lines (Return adds a line on a touch keyboard). Expected: the field grows, and the
   last line stays visible.
3. Scroll the conversation up with the keyboard open, then tap the field again. Expected: the
   field is still visible and nothing is hidden behind the keyboard or the home indicator.
4. Send. Expected: the keyboard closes or stays open without covering the newest message.
5. Rotate to landscape and back with the keyboard open. Expected: the field stays visible.

Record: a screenshot at steps 1 and 3.

## SD-012: phone sign-in over a real network

Devices: the Mac running Mucaro, and an iPhone on the same network (or the same VPN).

1. On the Mac: `python scripts/launch_app.py --phone`. Expected: `PHONE_ACCESS_ENABLED` and a
   `PHONE_URL` line. If macOS asks whether to allow incoming connections, record the prompt
   and allow it.
2. Send the link to the phone (AirDrop, Messages or Notes) and open it in Safari. Expected: Mucaro
   opens signed in. Ask a question, and the cited answer appears.
3. Open the plain address without the `#token=` part in a private tab. Expected: the "Enter the
   access token" screen appears. A wrong token is refused. The right token (pasted, with the
   password field and the keyboard working) signs in.
4. Lock the phone for two minutes, then unlock it. Expected: Mucaro reconnects without asking for
   the token again, and a run started before the lock shows its final state.
5. Quit Mucaro on the Mac and launch it again with the same `MUCARO_AI_OPERATOR_TOKEN`. Expected:
   the phone reconnects with the remembered token.
6. Over plain http, expected: the cleartext notice is shown. With `--tls-cert`/`--tls-key`,
   expected: no cleartext notice.
7. On a network that isolates clients (many guest Wi-Fi networks), expected: the phone cannot
   reach the Mac. Record what Safari shows. This is a network limit, not a Mucaro failure; the
   documented answer is a VPN (`docs/PHONE_ACCESS.md`).

Record: the launcher output with the token removed, and screenshots of steps 2, 3 and 6.
