---
name: web-responsive
description: Build and verify a layout that works from phone to desktop
triggers: responsive, mobile, breakpoint, layout shift, viewport
---
1. Start from the mobile layout: one column, readable body text, no horizontal scroll at 360px.
2. Use fluid units (`rem`, `%`, `clamp()`), not fixed pixel widths for containers.
3. Add a breakpoint only where the content breaks, not for device names.
4. Reserve media space with `aspect-ratio` or width and height to avoid layout shift.
5. Check 360px, 768px and 1280px in the browser; report the widths you saw.
