const MIB = 1024 * 1024;
export const CLASS_ZIP_UPLOAD_LIMIT = 150 * MIB;

async function readSlice(blob: Blob): Promise<ArrayBuffer> {
  if (typeof blob.arrayBuffer === "function") return blob.arrayBuffer();
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result as ArrayBuffer);
    reader.onerror = () => reject(reader.error);
    reader.readAsArrayBuffer(blob);
  });
}

// Read only the end record and central directory. ZIP64 and unusual layouts
// are checked by the server before the job is created.
export async function checkClassZip(file: File): Promise<"size" | "count" | "directory" | undefined> {
  const tail = file.slice(-65557);
  const end = new DataView(await readSlice(tail));
  for (let offset = end.byteLength - 22; offset >= 0; offset--) {
    if (end.getUint32(offset, true) !== 0x06054b50 ||
        offset + 22 + end.getUint16(offset + 20, true) !== end.byteLength) continue;
    if (end.getUint32(offset + 4, true) !== 0 || end.getUint16(offset + 10, true) === 0xffff) return;
    const length = end.getUint32(offset + 12, true);
    const start = end.getUint32(offset + 16, true);
    if (length === 0xffffffff || start === 0xffffffff) return;
    if (length > 2 * MIB) return "directory";
    if (start + length !== file.size - end.byteLength + offset) return;
    const directory = new DataView(await readSlice(file.slice(start, start + length)));
    let count = 0, total = 0;
    for (let i = 0; i + 46 <= length;) {
      if (directory.getUint32(i, true) !== 0x02014b50) return;
      const size = directory.getUint32(i + 24, true);
      const nameLength = directory.getUint16(i + 28, true);
      const next = i + 46 + nameLength + directory.getUint16(i + 30, true) + directory.getUint16(i + 32, true);
      if (next > length || size === 0xffffffff) return;
      const name = new TextDecoder().decode(new Uint8Array(directory.buffer, i + 46, nameLength));
      if (!name.endsWith("/") && !name.startsWith("__MACOSX") && !name.includes(".DS_Store")) {
        count++;
        total += size;
        if (count > 500) return "count";
        if (total > 200 * MIB) return "size";
      }
      i = next;
    }
    return;
  }
}
