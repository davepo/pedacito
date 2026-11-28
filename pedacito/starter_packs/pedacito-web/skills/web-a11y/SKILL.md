---
name: web-a11y
description: Check and fix accessibility basics on a page
triggers: accessibility, a11y, aria, alt text, keyboard, contrast
---
1. Interactive controls are real `button` or `a` elements with an accessible name; no clickable divs.
2. Every image has `alt` (empty for decoration); every form input has a `label`.
3. Keep one `h1` and a sensible heading order; dialogs use `role="dialog"` and trap focus.
4. Check contrast for text and focus outlines; never remove `:focus-visible` without a replacement.
5. Verify by keyboard: Tab reaches every control, Enter or Space activates, Escape closes overlays.
