# Vendored code

## CodeMirror 5

`static/vendor/codemirror/` — MIT licensed, licence file included in the tree.

It backs the JSON script editor. It is vendored deliberately: the app is used on
lab machines that may not have outbound internet, and pulling the editor from a
CDN would leave that pane broken with no obvious error.

**Don't move it to a CDN.** If you update it, replace the directory in place and
keep the `LICENSE` file next to it.
