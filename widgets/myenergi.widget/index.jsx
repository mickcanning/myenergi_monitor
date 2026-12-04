// Übersicht desktop widget: the myenergi monitor's Overview at a glance.
// Setup (see README "Desktop widget"): put URL and TOKEN in ~/.config/myenergi-widget/config, then link this
// folder into Übersicht's widgets folder. The key stays in that config file, not in this one.
import { css } from "uebersicht";

export const refreshFrequency = 15000; // ms; matches the app's default refresh

// Prints the response body, then the HTTP status on its own last line (000 when the server can't be reached).
export const command = `
CONF="$HOME/.config/myenergi-widget/config"
[ -r "$CONF" ] || { printf 'config\\n'; exit 0; }
. "$CONF"
curl -s -m 10 -H "Authorization: Bearer $TOKEN" -w '\\n%{http_code}' "\${URL%/}/api/overview"
`;

const COLOURS = { "src-solar": "#3ddc97", "src-grid": "#ff9b5c", load: "#6aa8ff", idle: "rgba(255,255,255,.45)" };

function parse(output) {
  const text = (output || "").trimEnd();
  const cut = text.lastIndexOf("\n");
  const code = cut < 0 ? text : text.slice(cut + 1);
  if (code === "config") return { problem: "Add URL and TOKEN to ~/.config/myenergi-widget/config" };
  if (code === "000") return { problem: "Can't reach the monitor" };
  if (code === "401") return { problem: "The widget key wasn't accepted (check TOKEN and WIDGET_TOKEN)" };
  try {
    const data = JSON.parse(text.slice(0, cut));
    if (data.error) return { problem: data.error };
    return { data };
  } catch (e) {
    return { problem: `Unexpected reply (HTTP ${code})` };
  }
}

function ago(s) {
  if (s == null) return "";
  if (s < 3600) return `${Math.round(s / 60)} min`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min`;
  return `${Math.round(s / 86400)} days`;
}

const Warning = ({ children }) => (
  <div className={warn}>
    <svg viewBox="0 0 24 24" width="15" height="15"><path d="M12 3 2 20h20L12 3z" /><path d="M12 10v4.5M12 17.2v.1" /></svg>
    <span>{children}</span>
  </div>
);

const Node = ({ n }) => {
  const colour = COLOURS[n.state] || COLOURS.idle;
  return (
    <div className={row}>
      <div className={icon} style={{ borderColor: colour }}>
        <svg viewBox="0 0 24 24" dangerouslySetInnerHTML={{ __html: n.icon }} />
      </div>
      <div className={body}>
        <div className={line}>
          <span className={label}>{n.label}{n.soc != null && <span className={soc}> {Math.round(n.soc)}%</span>}</span>
          <span className={power} style={{ color: n.state === "idle" ? COLOURS.idle : "#fff" }}>{n.power}</span>
        </div>
        {n.soc != null && <div className={bar}><div style={{ width: `${n.soc}%` }} /></div>}
        {n.caption.length > 0 && <div className={caption}>{n.caption.join(" · ")}</div>}
      </div>
    </div>
  );
};

export const render = ({ output, error }) => {
  const { data, problem } = error ? { problem: "Can't run the widget command" } : parse(output);
  return (
    <div className={card}>
      <div className={head}>
        <span>Home energy</span>
        {data && data.self_pct != null && <span className={pct}>{data.self_pct}% <small>self-powered</small></span>}
      </div>
      {problem && <Warning>{problem}</Warning>}
      {data && data.stale && <Warning>No new readings for {ago(data.reading_age_s)}</Warning>}
      {data && data.nodes.map((n) => <Node key={n.key} n={n} />)}
    </div>
  );
};

// Top-right of the desktop; change top/right (or use left/bottom) to move it.
export const className = css`
  top: 24px;
  right: 24px;
  font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", sans-serif;
  color: #fff;
`;

const card = css`
  width: 280px;
  padding: 14px 16px 10px;
  border-radius: 16px;
  background: rgba(22, 22, 24, 0.62);
  backdrop-filter: blur(18px) saturate(1.4);
  -webkit-backdrop-filter: blur(18px) saturate(1.4);
  border: 1px solid rgba(255, 255, 255, 0.12);
  box-shadow: 0 8px 30px rgba(0, 0, 0, 0.25);
`;
const head = css`
  display: flex; justify-content: space-between; align-items: baseline;
  font-size: 12px; font-weight: 600; letter-spacing: .04em; text-transform: uppercase;
  color: rgba(255, 255, 255, .6); margin-bottom: 8px;
`;
const pct = css`
  font-size: 18px; font-weight: 700; color: #3ddc97; text-transform: none; letter-spacing: 0;
  font-variant-numeric: tabular-nums;
  small { font-size: 11px; font-weight: 500; color: rgba(255, 255, 255, .6); }
`;
const warn = css`
  display: flex; gap: 6px; align-items: center; margin: 4px 0 8px; padding: 6px 8px; border-radius: 8px;
  background: rgba(255, 176, 32, .16); color: #ffc65c; font-size: 12px;
  svg { flex: none; fill: none; stroke: currentColor; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; }
`;
const row = css`
  display: flex; gap: 10px; align-items: center; padding: 7px 0;
  & + & { border-top: 1px solid rgba(255, 255, 255, .08); }
`;
const icon = css`
  flex: none; width: 34px; height: 34px; border-radius: 50%; border: 2px solid; display: grid; place-items: center;
  svg { width: 20px; height: 20px; fill: none; stroke: #fff; stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; }
  svg .tyre { fill: #fff; stroke: none; }
`;
const body = css`flex: 1; min-width: 0;`;
const line = css`display: flex; justify-content: space-between; align-items: baseline; gap: 8px;`;
const label = css`font-size: 13px; font-weight: 600;`;
const soc = css`font-weight: 500; color: rgba(255, 255, 255, .7);`;
const power = css`font-size: 17px; font-weight: 650; font-variant-numeric: tabular-nums; white-space: nowrap;`;
const caption = css`
  font-size: 12px; color: rgba(255, 255, 255, .72); margin-top: 1px;
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
`;
const bar = css`
  height: 4px; border-radius: 2px; background: rgba(255, 255, 255, .15); margin: 4px 0 2px; overflow: hidden;
  div { height: 100%; background: #8f9cf7; border-radius: 2px; }
`;
