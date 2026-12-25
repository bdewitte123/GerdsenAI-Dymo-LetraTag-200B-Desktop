// QR codes for the 30-dot print head. A module (the smallest square) can only be one
// dot, so just the three smallest QR versions fit: 21, 25 and 29 modules high.

import qrcode from "qrcode-generator";
import { FONTS } from "./data";
import { pairingCode } from "./matter";
import type { Bitmap, LabelState } from "./types";

const VERSIONS = [1, 2, 3] as const;
const QUIET = 4; // blank modules that a scanner expects around the code

/** One dot is about 0.127 mm along the tape and twice that across it. */
export const QR_STRETCH = 2;

type Qr = ReturnType<typeof qrcode>;

function make(text: string, version: 1 | 2 | 3, level: "L" | "M" | "Q" | "H"): Qr | null {
  try {
    const qr = qrcode(version, level);
    // The compact mode for capitals, digits and a few signs; everything else as UTF-8.
    if (/^[0-9A-Z $%*+\-./:]+$/.test(text)) qr.addData(text, "Alphanumeric");
    else qr.addData(String.fromCharCode(...new TextEncoder().encode(text)), "Byte");
    qr.make();
    return qr;
  } catch {
    return null; // too long for this version and level
  }
}

/** Encodes `text`, or returns null if it is empty or doesn't fit on the label. */
export function encodeQr(text: string): Qr | null {
  const value = text.trim();
  if (!value) return null;
  // Dots this small are easily damaged, so take a larger code with good error
  // correction over a smaller one with hardly any.
  for (const levels of [["H", "Q", "M"], ["L"]] as const) {
    for (const version of VERSIONS) {
      for (const level of levels) {
        const qr = make(value, version, level);
        if (qr) return qr;
      }
    }
  }
  return null;
}

/** The QR code, followed by up to two lines of text. */
export function qrBitmap(s: LabelState, H: number): Bitmap {
  const qr = encodeQr(s.qr);
  if (!qr) return { w: 8, h: H, data: new Uint8Array(8 * H) };

  const size = qr.getModuleCount();
  const code = s.qrPairing ? pairingCode(s.qr) : null;
  const lines = [s.qrText.trim(), code || ""].filter(Boolean);
  const px = lines.length > 1 ? 13 : 18;
  const font = "700 " + px + "px " + FONTS.condensed.stack;

  const measure = document.createElement("canvas").getContext("2d")!;
  measure.font = font;
  const textW = Math.ceil(Math.max(0, ...lines.map((l) => measure.measureText(l).width)));
  const textX = QUIET + size + QUIET;
  const W = textX + (lines.length ? textW + QUIET : 0);

  const cv = document.createElement("canvas");
  cv.width = W;
  cv.height = H;
  const c = cv.getContext("2d")!;
  c.fillStyle = "#fff";
  c.fillRect(0, 0, W, H);
  c.fillStyle = "#000";
  c.font = font;
  c.textBaseline = "middle";
  lines.forEach((line, i) => c.fillText(line, textX, H * (lines.length > 1 ? 0.27 + i * 0.47 : 0.5)));

  const pixels = c.getImageData(0, 0, W, H).data;
  const data = new Uint8Array(W * H);
  for (let i = 0; i < W * H; i++) data[i] = pixels[i * 4] < 140 ? 1 : 0;

  const top = Math.floor((H - size) / 2);
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) data[(top + y) * W + QUIET + x] = qr.isDark(y, x) ? 1 : 0;
  }
  return { w: W, h: H, data };
}
