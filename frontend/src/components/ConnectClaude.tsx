import { Link } from "react-router-dom";
import { Icon } from "./Icon";

/**
 * In place of an action that only works through Claude (alphaXiv, AI answers, interest suggestions) while the
 * server's Claude Code is missing or signed out (useClaudeBlocked): says why, and links to Settings →
 * Connections → Claude, which has the steps. `link={false}` where that card is already on screen.
 */
export function ConnectClaude({
  state,
  what,
  link = true,
}: {
  state: "missing" | "signed_out";
  what: string;
  link?: boolean;
}) {
  return (
    <p className="muted small connect-claude">
      <Icon name="info" size={14} /> {what} through Claude, which{" "}
      {state === "missing" ? "isn't installed on this server" : "isn't signed in on this server"} yet.{" "}
      {link ? <Link to="/settings#connections">Connect Claude in Settings</Link> : "Connect it above."}
    </p>
  );
}
