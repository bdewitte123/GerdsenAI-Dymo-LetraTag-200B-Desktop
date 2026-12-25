import ReactDOM from "react-dom/client";
import App from "./App";
import "./styles.css";

// Bundled label typefaces (local @fontsource — no CDN, identical output offline).
import "@fontsource/oswald/400.css";
import "@fontsource/oswald/500.css";
import "@fontsource/oswald/600.css";
import "@fontsource/oswald/700.css";
import "@fontsource/space-grotesk/400.css";
import "@fontsource/space-grotesk/500.css";
import "@fontsource/space-grotesk/600.css";
import "@fontsource/space-grotesk/700.css";
import "@fontsource/jetbrains-mono/400.css";
import "@fontsource/jetbrains-mono/500.css";
import "@fontsource/jetbrains-mono/700.css";
import "@fontsource/anton/400.css";
import "@fontsource/caveat/500.css";
import "@fontsource/caveat/700.css";
// Monochrome glyphs for the "Extras" row. Without it, systems whose fallback is a
// colour emoji font (most Linux desktops) lose ⚡ in the 1-bit raster.
import "@fontsource/noto-sans-symbols-2/symbols-400.css";

// StrictMode intentionally omitted: it double-invokes effects in dev, which would
// fire duplicate sidecar calls (scan/connect/print) against real hardware.
ReactDOM.createRoot(document.getElementById("root") as HTMLElement).render(<App />);
