// Workspace helper (not shipped): ESLint rules for the UI sources (ui-src/start.js, ui-src/js), run by
// tools/dev/check.sh through "npx --yes eslint@<version>" (pinned there, like esbuild).
// Only eslint itself is fetched: the recommended rules and the browser globals are listed
// here instead of loading @eslint/js and globals. Every rule is an error: the sources pass
// without findings. Line length (160 for new and changed lines) is not checked here, the
// existing longer lines stay as they are.

// Rules of ESLint's "recommended" set (eslint 10)
const RECOMMENDED = [
  "constructor-super", "for-direction", "getter-return", "no-async-promise-executor", "no-case-declarations", "no-class-assign",
  "no-compare-neg-zero", "no-cond-assign", "no-const-assign", "no-constant-binary-expression", "no-constant-condition",
  "no-control-regex", "no-debugger", "no-delete-var", "no-dupe-args", "no-dupe-class-members", "no-dupe-else-if", "no-dupe-keys",
  "no-duplicate-case", "no-empty", "no-empty-character-class", "no-empty-pattern", "no-empty-static-block", "no-ex-assign",
  "no-extra-boolean-cast", "no-fallthrough", "no-func-assign", "no-global-assign", "no-import-assign", "no-invalid-regexp",
  "no-irregular-whitespace", "no-loss-of-precision", "no-misleading-character-class", "no-new-native-nonconstructor",
  "no-nonoctal-decimal-escape", "no-obj-calls", "no-octal", "no-prototype-builtins", "no-redeclare", "no-regex-spaces",
  "no-self-assign", "no-setter-return", "no-shadow-restricted-names", "no-sparse-arrays", "no-this-before-super",
  "no-unassigned-vars", "no-undef", "no-unexpected-multiline", "no-unreachable", "no-unsafe-finally", "no-unsafe-negation",
  "no-unsafe-optional-chaining", "no-unused-labels", "no-unused-private-class-members", "no-unused-vars", "no-useless-assignment",
  "no-useless-backreference", "no-useless-catch", "no-useless-escape", "no-with", "require-yield", "use-isnan", "valid-typeof",
];
// Browser globals the UI uses (an unknown name is a no-undef error: add it here on purpose)
const BROWSER = [
  "Blob", "Element", "Event", "File", "HTMLElement", "Intl", "MutationObserver", "NodeFilter", "Response", "URL", "addEventListener",
  "clearTimeout", "crypto", "document", "encodeURIComponent", "fetch", "getComputedStyle", "history", "innerHeight", "innerWidth",
  "localStorage", "location", "matchMedia", "navigator", "parent", "screen", "setTimeout", "window",
];
// HTML as text and code from text are never used: the DOM is built with el/box/textContent
const NO_HTML = ["innerHTML", "outerHTML", "srcdoc"].map(property => ({property, message: "Build the DOM with el/box and textContent."}));

export default [{
  files: ["ui-src/start.js", "ui-src/js/**/*.js"],
  languageOptions: {
    ecmaVersion: 2022,
    sourceType: "module",
    globals: Object.fromEntries(BROWSER.map(name => [name, "readonly"])),
  },
  linterOptions: {reportUnusedDisableDirectives: "error"},
  rules: {
    ...Object.fromEntries(RECOMMENDED.map(rule => [rule, "error"])),
    "no-unused-vars": ["error", {caughtErrors: "none"}],   // "catch (e)" without using e stays allowed
    eqeqeq: ["error", "always", {null: "ignore"}],   // "x == null" covers undefined on purpose
    "no-eval": "error",
    "no-implied-eval": "error",
    "no-new-func": "error",
    "no-var": "error",
    "prefer-const": "error",
    "no-restricted-properties": ["error", ...NO_HTML],
    "no-restricted-syntax": ["error",
      {selector: "Identifier[name='DOMParser']", message: "Build the DOM with el/box and textContent."},
      {selector: "CallExpression[callee.property.name='setAttribute'][arguments.0.value=/^(href|srcdoc)$/i]",
        message: "Set the property href (a link to a fixed or checked address); never srcdoc."},
      {selector: "MemberExpression[property.name='insertAdjacentHTML']", message: "Build the DOM with el/box and textContent."},
      {selector: "MemberExpression[object.name='document'][property.name=/^write(ln)?$/]", message: "No document.write."}],
  },
}];
