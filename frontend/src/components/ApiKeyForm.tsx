import { useState } from "react";
import { saveApiKey } from "../api";

export function ApiKeyForm({ onSaved }: { onSaved: () => void }) {
  const [key, setKey] = useState("");
  const [tried, setTried] = useState(false);
  return (
    <form
      className="key-form"
      onSubmit={(event) => {
        event.preventDefault();
        saveApiKey(key.trim());
        setTried(true);
        onSaved();
      }}
    >
      <h1>OpsPilot</h1>
      <label htmlFor="key">API key</label>
      <input
        id="key"
        type="password"
        autoComplete="off"
        autoFocus
        value={key}
        onChange={(event) => setKey(event.target.value)}
      />
      <p className="hint">{tried ? "The server did not accept this key." : "It is OPSPILOT_API_KEY in the server's .env."}</p>
      <button className="primary" disabled={!key.trim()}>
        Open OpsPilot
      </button>
    </form>
  );
}
