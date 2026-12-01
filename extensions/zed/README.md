# Pedacito ACP for Zed

This manifest registers Pedacito as an ACP agent. Install the pure-Python
Pedacito CLI in the environment used by Zed, then make `pedacito` available on
`PATH`. Zed launches `pedacito acp` over stdio; the adapter contains no agent
runtime and is maintained outside the Pedacito Python package.

The ACP server advertises the experimental `session/tree`, `session/fork`,
`session/rewind`, `session/list`, and bounded `diff_preview` capabilities.
