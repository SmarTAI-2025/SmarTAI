import { describe, expect, it } from "vitest";
import { checkClassZip } from "./classZip";

// Only the directory and end record are read by the picker.
function directoryFile(entries: [string, number][]) {
  const pieces: Uint8Array<ArrayBuffer>[] = [];
  for (const [name, size] of entries) {
    const bytes = new TextEncoder().encode(name);
    const record = new Uint8Array(46 + bytes.length);
    const view = new DataView(record.buffer);
    view.setUint32(0, 0x02014b50, true);
    view.setUint32(24, size, true);
    view.setUint16(28, bytes.length, true);
    record.set(bytes, 46);
    pieces.push(record);
  }
  const end = new Uint8Array(22);
  const view = new DataView(end.buffer);
  view.setUint32(0, 0x06054b50, true);
  view.setUint16(10, entries.length, true);
  view.setUint32(12, pieces.reduce((n, record) => n + record.length, 0), true);
  return new File([...pieces, end], "class.zip");
}

describe("class ZIP directory preflight", () => {
  it("accepts the expanded boundary, skips OS metadata, and flags the first excess byte", async () => {
    const entries: [string, number][] = Array.from({length: 10}, (_, i) => [i + ".pdf", 20 * 1024 ** 2]);
    entries.push(["students/", 0], ["__MACOSX/meta", 100], [".DS_Store", 100]);
    expect(await checkClassZip(directoryFile(entries))).toBeUndefined();
    entries.push(["extra.txt", 1]);
    expect(await checkClassZip(directoryFile(entries))).toBe("size");
  });

  it("counts files inside folders", async () => {
    const entries: [string, number][] = Array.from({length: 500}, (_, i) => ["group/" + i + ".pdf", 1]);
    expect(await checkClassZip(directoryFile(entries))).toBeUndefined();
    entries.push(["group/last.pdf", 1]);
    expect(await checkClassZip(directoryFile(entries))).toBe("count");
  });
});
