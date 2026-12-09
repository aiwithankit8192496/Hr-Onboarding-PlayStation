"""
Light / dark / default colour theme shared by both frontends (the onboarding portal in
employee_portal.py and the HR portal in hr_portal.py), and the one ActionButton every button that does work uses.

Default follows the device setting (prefers-color-scheme); Light and Dark are the user's own
choice, kept in localStorage. The head script puts the result on <html data-theme="light|dark">
before the first paint, so there is no flash; each page defines its own dark colours under
:root[data-theme="dark"]. inject() adds the pieces to a page, like policies.inject().
"""

HEAD = r"""<script>
(function () {
  var KEY = "hr-theme", root = document.documentElement;
  var query = window.matchMedia("(prefers-color-scheme: dark)");
  function mode() {
    try { var saved = localStorage.getItem(KEY); } catch (e) {}
    return saved === "light" || saved === "dark" ? saved : "system";
  }
  function apply() {
    var chosen = mode();
    root.setAttribute("data-theme-mode", chosen);
    root.setAttribute("data-theme", chosen === "system" ? (query.matches ? "dark" : "light") : chosen);
  }
  window.getThemeMode = mode;
  window.setThemeMode = function (chosen) {
    try { chosen === "system" ? localStorage.removeItem(KEY) : localStorage.setItem(KEY, chosen); } catch (e) {}
    apply();
  };
  if (query.addEventListener) query.addEventListener("change", apply); else query.addListener(apply);
  apply();
})();
</script>"""

CSS = r"""
/* ---------- Theme toggle (Default / Light / Dark) ---------- */
:root[data-theme="dark"] { color-scheme: dark; }
:root[data-theme="light"] { color-scheme: light; }
.theme-toggle { display: inline-flex; gap: 2px; padding: 3px; flex: none; border-radius: 10px; border: 1px solid var(--line-strong, var(--field-line, #cbd5e1)); background: var(--surface, var(--card, #fff)); }
.theme-toggle button { border: 0; background: transparent; color: var(--muted); font: inherit; font-size: 12.5px; font-weight: 600; padding: 4px 10px; border-radius: 7px; cursor: pointer; white-space: nowrap; }
.theme-toggle button:hover { color: var(--ink); }
.theme-toggle button.on { background: var(--brand, var(--primary, #4f46e5)); color: #fff; }
.theme-toggle button:focus-visible { outline: 2px solid var(--brand, var(--primary, #4f46e5)); outline-offset: 1px; }
.theme-toggle.on-dark { background: rgba(255, 255, 255, 0.12); border-color: rgba(255, 255, 255, 0.35); }
.theme-toggle.on-dark button { color: rgba(255, 255, 255, 0.85); }
.theme-toggle.on-dark button:hover { color: #fff; }
.theme-toggle.on-dark button.on { background: #fff; color: #142d59; }
@media (max-width: 640px) { .theme-toggle button { padding: 4px 7px; font-size: 12px; } }

/* ---------- ActionButton: the same small spinner and working text on every button that does work ---------- */
.action-button.is-busy, .action-button.is-busy:disabled { cursor: progress; }
.action-spinner { display: inline-block; width: 12px; height: 12px; margin-right: 6px; vertical-align: -2px; border: 2px solid currentColor;
  border-top-color: transparent; border-radius: 50%; opacity: 0.85; animation: action-spin 0.7s linear infinite; }
.action-error { display: inline-block; margin-left: 8px; color: var(--error, #c0392b); font-size: 13.5px; align-self: center; }
@keyframes action-spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { .action-spinner { animation-duration: 1.6s; } }
"""

SCRIPT = r"""
// The one button for anything that takes time (save, approve, send, download ...), the same in both portals:
// while it works a small spinner and the working text ("Saving…"), disabled so a second click does nothing; afterwards back to normal,
// and a short error next to it if the work failed. onClick may return a Promise (the button tracks it); `busy` shows the parent's own
// working state (a form's submit button). The same component as in the HR assistant (rag-query-frontend/src/components/ActionButton.tsx).
function actionErrorText(error) {
  const text = String((error && error.message) || error || "").replace(/\s+/g, " ").trim();
  if (!text) return "Something went wrong. Please try again.";
  return text.length > 160 ? text.slice(0, 159) + "…" : text;
}

function ActionButton({ busyText, onClick, busy = false, disabled = false, className = "", type = "button", children, ...rest }) {
  const [own, setOwn] = useState(false);
  const [error, setError] = useState(null);
  const running = useRef(false);
  const working = own || busy;

  async function press(event) {
    if (!onClick || running.current || working) return;
    running.current = true;
    setOwn(true);
    setError(null);
    try {
      await onClick(event);
    } catch (problem) {
      setError(actionErrorText(problem));
    } finally {
      running.current = false;
      setOwn(false);
    }
  }

  return (
    <>
      <button {...rest} type={type} className={["action-button", working ? "is-busy working" : "", className].filter(Boolean).join(" ")}
              disabled={disabled || working} aria-busy={working || undefined} onClick={onClick ? press : undefined}>
        {working ? <><span className="action-spinner" aria-hidden="true" />{busyText}</> : children}
      </button>
      {error && !working && <span className="action-error" role="alert">{error}</span>}
    </>
  );
}

const THEME_CHOICES = [
  ["system", "Default", "Follow your device's light or dark setting"],
  ["light", "Light", "Always light"],
  ["dark", "Dark", "Always dark"],
];

function ThemeToggle({ onDark = false }) {
  const [mode, setMode] = useState(window.getThemeMode());

  function choose(value) {
    window.setThemeMode(value);
    setMode(value);
  }

  return (
    <div className={`theme-toggle${onDark ? " on-dark" : ""}`} role="group" aria-label="Colour theme">
      {THEME_CHOICES.map(([value, label, hint]) => (
        <button
          key={value}
          type="button"
          className={mode === value ? "on" : ""}
          aria-pressed={mode === value}
          title={hint}
          onClick={() => choose(value)}
        >
          {label}
        </button>
      ))}
    </div>
  );
}
"""


def inject(page):
    """Add the theme script, styles and toggle component to a frontend page."""

    return (
        page.replace("<!-- __THEME_HEAD__ -->", HEAD)
        .replace("/* __THEME_CSS__ */", CSS)
        .replace("// __THEME_SCRIPT__", SCRIPT)
    )
