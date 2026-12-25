// Derives the 11-digit manual pairing code from a Matter QR code ("MT:…"), as laid out
// in the Matter Core Specification, section 5.1 (Onboarding Payload).

const BASE38 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ-.";
const PAYLOAD_BITS = 88n;

function decodeBase38(text: string): bigint | null {
  let value = 0n;
  let bits = 0n;
  for (let at = 0; at < text.length; at += 5) {
    const chunk = text.slice(at, at + 5);
    const bytes = { 5: 3n, 4: 2n, 2: 1n }[chunk.length];
    if (!bytes) return null;
    let n = 0n;
    for (const char of Array.from(chunk).reverse()) {
      const digit = BASE38.indexOf(char);
      if (digit < 0) return null;
      n = n * 38n + BigInt(digit);
    }
    if (n >> (bytes * 8n)) return null;
    value |= n << bits;
    bits += bytes * 8n;
  }
  return bits >= PAYLOAD_BITS ? value : null;
}

/** Verhoeff check digit, using the dihedral group D5. */
function checkDigit(digits: string): number {
  const multiply = (a: number, b: number) =>
    a < 5 ? (b < 5 ? (a + b) % 5 : ((a + b) % 5) + 5) : b < 5 ? ((a - b) % 5) + 5 : (a - b + 5) % 5;
  const step = [1, 5, 7, 6, 2, 8, 3, 0, 9, 4];
  let sum = 0;
  Array.from(digits).reverse().forEach((char, i) => {
    let digit = Number(char);
    for (let n = 0; n < (i + 1) % 8; n++) digit = step[digit];
    sum = multiply(sum, digit);
  });
  return sum > 0 && sum < 5 ? 5 - sum : sum;
}

/** Returns the code as "1234-567-8901", or null if `text` isn't a plain Matter code. */
export function pairingCode(text: string): string | null {
  const value = text.trim();
  if (!value.startsWith("MT:")) return null;
  const payload = decodeBase38(value.slice(3));
  if (payload === null) return null;

  let at = 0n;
  const take = (bits: bigint) => {
    const field = Number((payload >> at) & ((1n << bits) - 1n));
    at += bits;
    return field;
  };
  const version = take(3n);
  take(16n); // vendor
  take(16n); // product
  const flow = take(2n);
  take(8n); // discovery capabilities
  const discriminator = take(12n) >> 8; // the manual code only holds the top 4 bits
  const passcode = take(27n);
  // Devices with a custom flow need the longer code that includes vendor and product.
  if (version !== 0 || flow !== 0 || passcode < 1 || passcode > 99999998) return null;

  const pad = (n: number, length: number) => String(n).padStart(length, "0");
  const digits =
    String(discriminator >> 2) +
    pad(((discriminator & 3) << 14) | (passcode & 0x3fff), 5) +
    pad(passcode >> 14, 4);
  const all = digits + checkDigit(digits);
  return all.slice(0, 4) + "-" + all.slice(4, 7) + "-" + all.slice(7);
}
