# Pedacito ACP for VS Code

This is a thin editor-side stdio client. The Pedacito core remains a Python
package; the editor extension is separately packaged and is not included in the
Python wheel.

Install Pedacito in the editor host environment and ensure `pedacito` is on
`PATH`. The extension starts `pedacito acp` for the open workspace, asks for
permissions with a Quick Pick, exposes **Pedacito: /tree** and
**Pedacito: Send Prompt**, and opens `diff_preview` notifications in a
read-only virtual diff document.

Set `pedacito.executable` when the executable is not named `pedacito`.
Development compilation (`npm run compile`) is only for building this VS Code
extension and is not required by `pip install pedacito`.
